from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from lightrag.opsgraph import (
    CausalEdge,
    CausalReasoner,
    OpsDocument,
    SQLiteCausalGraphStore,
)

try:
    import pytest
except ModuleNotFoundError:
    pass
else:
    pytestmark = pytest.mark.offline


class CausalGraphTests(TestCase):
    def test_four_hops_and_action(self):
        store = SQLiteCausalGraphStore()
        self.addCleanup(store.close)
        store.ingest(
            OpsDocument(
                "cascade",
                """api-gateway EMITS_ERROR HTTP 504
api-gateway DEPENDS_ON checkout-svc
inventory-svc TRIGGERS CheckoutService
inventory-svc CAUSED_BY mysql-inventory
mysql-inventory MITIGATED_BY add index""",
            )
        )
        graph = CausalReasoner(store)
        seeds = {"err:http_504": 0.9, "unrelated": 0.1}
        one = graph.personalized_pagerank(seeds, max_iter=1)
        self.assertEqual(set(one), {*seeds, "svc:api-gateway"})
        self.assertAlmostEqual(one["unrelated"], 0.1)
        scores = graph.personalized_pagerank(seeds)
        self.assertAlmostEqual(sum(scores.values()), 1)
        self.assertGreater(scores["db:mysql-inventory"], scores["svc:api-gateway"])
        (chain,) = graph.trace_root_causes(seeds)
        self.assertEqual(
            chain.nodes,
            [
                "err:http_504",
                "svc:api-gateway",
                "svc:checkout",
                "svc:inventory",
                "db:mysql-inventory",
                "action:add index",
            ],
        )
        self.assertEqual(chain.root_cause, "db:mysql-inventory")
        self.assertEqual(chain.mitigation, "action:add index")
        self.assertEqual(chain.chunk_ids, {f"cascade:{i}" for i in range(1, 6)})
        self.assertAlmostEqual(chain.confidence, 0.9)

    def test_cycle_and_beam_pruning(self):
        graph = CausalReasoner(
            [
                CausalEdge("a", "CAUSED_BY", "b", weight=4),
                CausalEdge("a", "CAUSED_BY", "noise"),
                CausalEdge("b", "CAUSED_BY", "a"),
                CausalEdge("b", "CAUSED_BY", "root"),
            ]
        )
        (chain,) = graph.trace_root_causes(["a"], beam_width=1)
        self.assertEqual(chain.nodes, ["a", "b", "root"])
        self.assertAlmostEqual(chain.confidence, 0.8)
        self.assertEqual(graph.trace_root_causes(["a"], beam_width=1, max_hops=1), [])

    def test_persistent_workspace_isolation(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "graph.db"
        a = SQLiteCausalGraphStore(path)
        self.addCleanup(a.close)
        b = SQLiteCausalGraphStore(path, workspace="other")
        self.addCleanup(b.close)
        a.ingest(OpsDocument("same", "order-svc depends on mysql-payment"))
        b.ingest(OpsDocument("same", "order-svc depends on mysql-inventory"))
        reopened = SQLiteCausalGraphStore(path)
        self.addCleanup(reopened.close)
        self.assertEqual(a.snapshot(), reopened.snapshot())
        chunks, entities, edges = reopened.snapshot()
        self.assertEqual(chunks["same:1"].text, "order-svc depends on mysql-payment")
        self.assertNotIn("db:mysql-inventory", entities)
        self.assertEqual([e.target for e in edges], ["db:mysql-payment"])
        self.assertEqual(b.snapshot()[2][0].target, "db:mysql-inventory")
