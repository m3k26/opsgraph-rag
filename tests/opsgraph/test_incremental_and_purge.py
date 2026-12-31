from unittest import TestCase
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path
from lightrag.opsgraph import AnchorIntegrityError, OpsGraphEngine, OpsDocument

try:
    import pytest
except ModuleNotFoundError:
    pass
else:
    pytestmark = pytest.mark.offline


class LifecycleTests(TestCase):
    def setUp(self):
        self.engine = OpsGraphEngine()
        self.addCleanup(self.engine.close)

    def test_shared_and_orphan(self):
        e = self.engine
        e.ingest_document(
            OpsDocument(
                "a", "CheckoutService emits HTTP 504\npayment-svc emits HTTP 502"
            )
        )
        e.ingest_document("b", "checkout-svc emits HTTP 504")
        self.assertEqual(max(edge.weight for edge in e.store.snapshot()[2]), 2)
        self.assertTrue(e.delete_document("a"))
        chunks, nodes, edges = e.store.snapshot()
        self.assertEqual(set(chunks), {"b:1"})
        self.assertEqual(set(nodes), {"svc:checkout", "err:http_504"})
        self.assertEqual(nodes["svc:checkout"].aliases, {"checkout-svc"})
        self.assertEqual(nodes["err:http_504"].doc_ids, {"b"})
        self.assertEqual(
            [(edge.weight, edge.source_chunk_ids) for edge in edges], [(1, {"b:1"})]
        )
        e.delete_document("b")
        self.assertEqual(e.store.snapshot(), ({}, {}, []))

    def test_replacement_and_governance(self):
        e = self.engine
        e.ingest_document("incident", "api-gateway emits HTTP 504")
        old = "HTTP 504 mitigated by restart old"
        e.ingest_document("old", old, status="deprecated")
        self.assertIn("deprecated", e.diagnose("504").warnings[0])
        e.ingest_document("live", "HTTP 504 mitigated by restart new")
        e.update_document("live", "HTTP 504 mitigated by scale replicas")
        report = e.diagnose("504")
        self.assertEqual(report.recommendations, ["scale replicas"])
        self.assertFalse(report.warnings)
        self.assertEqual({h.chunk.doc_id for h in report.hits}, {"live", "incident"})
        self.assertNotIn("action:restart new", e.store.snapshot()[1])

    def test_decay(self):
        e = self.engine
        e.ingest_document("a", "order-svc old", incident_timestamp="2001-01-01")
        e.ingest_document("z", "order-svc recent")
        self.assertEqual(e.diagnose("order-svc", top_k=1).hits[0].chunk.doc_id, "z")

    def test_reopen_and_dedup(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "graph.sqlite"
            for workspace in ("one", "two"):
                e = OpsGraphEngine(path, workspace)
                try:
                    e.ingest_document("doc", "HTTP 503")
                    self.assertEqual(e.ingest_document("clone", "HTTP 503"), "doc")
                    self.assertEqual(e.stats()["documents"], 1)
                finally:
                    e.close()
            e = OpsGraphEngine(path, "one")
            try:
                self.assertTrue(e.delete_document("doc"))
            finally:
                e.close()
            e = OpsGraphEngine(path, "two")
            try:
                self.assertIn("err:http_503", e.store.snapshot()[1])
            finally:
                e.close()

    def test_failed_replacement_rolls_back_anchors_and_graph(self):
        e = self.engine
        e.ingest_document("a", "order-svc emits HTTP 503")
        before = e.store.snapshot()
        original = e.store._upsert

        def fail_on_new_chunks(chunks, entities, edges):
            original(chunks, entities, edges)
            if chunks:
                raise RuntimeError("failed after replacement")

        with patch.object(e.store, "_upsert", side_effect=fail_on_new_chunks):
            with self.assertRaisesRegex(RuntimeError, "after replacement"):
                e.update_document("a", "HTTP 504")
        self.assertEqual(e.store.snapshot(), before)
        self.assertTrue(e.delete_document("a"))

    def test_anchor_damage(self):
        e = self.engine
        e.ingest_document("a", "order-svc emits OOMKilled")
        before = e.store.snapshot()
        with e.db:
            e.db.execute("UPDATE ops_anchors SET payload='{}'")
        with self.assertRaises(AnchorIntegrityError):
            e.update_document("a", "HTTP 504")
        with e.db:
            e.db.execute("DELETE FROM ops_anchors")
        with self.assertRaises(AnchorIntegrityError):
            e.delete_document("a")
        self.assertEqual(e.store.snapshot(), before)
        self.assertEqual(e.stats()["documents"], 1)
