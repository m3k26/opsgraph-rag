from unittest import TestCase

from lightrag.opsgraph import (
    CanonicalEntityResolver,
    CausalEdge,
    OpsDocument,
    OpsExtractor,
    SQLiteCausalGraphStore,
)

try:
    import pytest
except ModuleNotFoundError:
    pass
else:
    pytestmark = pytest.mark.offline


class EntityResolutionTests(TestCase):
    def test_bilingual_identity_and_provenance(self):
        resolver = CanonicalEntityResolver()
        aliases = [
            "deploy/checkout-svc-prod",
            "CheckoutService",
            "checkout-svc",
            "结算服务",
        ]
        for i, name in enumerate(aliases):
            resolver.resolve(name, "SERVICE", f"c{i}", f"d{i}")
        self.assertEqual(list(resolver.entities), ["svc:checkout"])
        entity = resolver.entities["svc:checkout"]
        self.assertEqual(entity.aliases, set(aliases))
        self.assertEqual(entity.source_chunk_ids, {"c0", "c1", "c2", "c3"})
        self.assertEqual(entity.doc_ids, {"d0", "d1", "d2", "d3"})
        for name in ["OOMKilled", "ExitCode 137", "内存溢出强杀", "容器内存溢出终止"]:
            with self.subTest(name=name):
                self.assertEqual(
                    resolver.resolve(name, "ERROR_SIGNAL").entity_id, "err:oom_killed"
                )

    def test_component_guard(self):
        resolver = CanonicalEntityResolver()
        for kind, a, b in [
            ("SERVICE", "orders-svc", "order-svc"),
            ("MIDDLEWARE", "redis-order-cache", "redis-session-cache"),
            ("DATABASE", "mysql-payment", "mysql-inventory"),
            ("DATABASE", "payment-mysql", "inventory-mysql"),
            ("ERROR_SIGNAL", "HTTP 502", "HTTP 504"),
        ]:
            with self.subTest(kind=kind, a=a, b=b):
                left = resolver.resolve(a, kind)
                self.assertNotEqual(left.entity_id, resolver.resolve(b, kind).entity_id)
                self.assertEqual(resolver.confidence(b, left), 0)
        self.assertNotEqual(
            resolver.resolve("order", "SERVICE").entity_id,
            resolver.resolve("order", "DATABASE").entity_id,
        )

    def test_weight_union_and_replay(self):
        store = SQLiteCausalGraphStore()
        self.addCleanup(store.close)
        key = ("A", "DEPENDS_ON", "B")
        edge = CausalEdge(*key, {"UNKNOWN", "manual_creation", ""}, 0.4)
        self.assertEqual(edge.weight, 0.4)
        store.upsert(edges=[edge, CausalEdge(*key, {"one", "two"}, 2.5)])
        self.assertEqual(store.snapshot()[2][0].weight, 2.5)
        more = CausalEdge(*key, {"two", "three"})
        store.upsert(edges=[more, more])
        (stored,) = store.snapshot()[2]
        self.assertEqual(stored.weight, 3)
        self.assertEqual(stored.source_chunk_ids, {"one", "two", "three"})

    def test_markdown_fields_and_table(self):
        _, entities, edges = OpsExtractor().extract(
            OpsDocument(
                "incident",
                """# CheckoutService
**Symptom**: OOMKilled
## Root Cause
- redis-order-cache
## Mitigation
1. kubectl rollout restart deploy/checkout-svc-prod
## Topology
| Service | Depends on |
| --- | --- |
| 结算服务 | mysql-inventory |
**Infra**: k8s-worker-pool
Metric: http_requests_total""",
            )
        )
        self.assertEqual(
            {e.entity_type for e in entities},
            {
                "SERVICE",
                "DATABASE",
                "MIDDLEWARE",
                "INFRA",
                "ERROR_SIGNAL",
                "METRIC",
                "RUNBOOK_ACTION",
            },
        )
        self.assertEqual(
            {e.key: e.source_chunk_ids for e in edges},
            {
                ("svc:checkout", "EMITS_ERROR", "err:oom_killed"): {"incident:2"},
                ("err:oom_killed", "CAUSED_BY", "mw:redis-order-cache"): {"incident:4"},
                (
                    "mw:redis-order-cache",
                    "MITIGATED_BY",
                    "action:kubectl rollout restart deploy/checkout-svc-prod",
                ): {"incident:6"},
                ("svc:checkout", "DEPENDS_ON", "db:mysql-inventory"): {"incident:10"},
            },
        )

    def test_labeled_arrows_preserve_raw_endpoints(self):
        store = SQLiteCausalGraphStore()
        self.addCleanup(store.close)
        store.ingest(
            OpsDocument(
                "topology",
                """# CheckoutService
checkout-svc --DEPENDS_ON--> redis-order-cache""",
            )
        )
        store.ingest(OpsDocument("incident", "结算服务依赖redis-order-cache"))
        chunks, entities, edges = store.snapshot()
        self.assertEqual(
            chunks["topology:2"].raw_edges,
            [("checkout-svc", "DEPENDS_ON", "redis-order-cache")],
        )
        self.assertEqual(entities["svc:checkout"].doc_ids, {"topology", "incident"})
        (edge,) = edges
        self.assertEqual(edge.source_chunk_ids, {"topology:2", "incident:1"})
        self.assertEqual(edge.weight, 2)
