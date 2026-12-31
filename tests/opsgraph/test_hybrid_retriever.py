import math
from unittest import TestCase

from lightrag.opsgraph import (
    LocalOpsDenseEmbedder,
    OkapiBM25,
    OpsDocument,
    SQLiteCausalGraphStore,
    TriModalHybridRetriever,
)

try:
    import pytest
except ModuleNotFoundError:
    pass
else:
    pytestmark = pytest.mark.offline


class HybridTests(TestCase):
    def test_exact_sparse_terms(self):
        for token in (
            "ORA-00060",
            "ERR_REDIS_POOL_TIMEOUT",
            "ExitCode 137",
            "--max-retries",
            "redis.pool.timeout",
        ):
            with self.subTest(token=token):
                scores = OkapiBM25({"exact": token, "other": token + "9"}).score(token)
                self.assertEqual(set(scores), {"exact"})
                self.assertGreater(scores["exact"], 0)

    def test_dense_bilingual_alignment(self):
        embedder = LocalOpsDenseEmbedder()
        vector = embedder.embed("连接池超时")
        self.assertEqual(len(vector), 384)
        self.assertAlmostEqual(math.hypot(*vector), 1)
        self.assertEqual(
            vector, LocalOpsDenseEmbedder().embed("connection pool timeout")
        )
        self.assertGreater(
            math.sumprod(vector, embedder.embed("connection timeout")),
            math.sumprod(vector, embedder.embed("deadlock")),
        )

    def test_rrf_and_ablation_channels(self):
        store = SQLiteCausalGraphStore()
        self.addCleanup(store.close)
        store.ingest(OpsDocument("alert", "checkout-svc emits ERR_REDIS_POOL_TIMEOUT"))
        store.ingest(
            OpsDocument("topology", "CheckoutService depends on inventory-svc")
        )
        store.ingest(OpsDocument("rca", "inventory-svc caused by mysql-inventory"))
        store.ingest(OpsDocument("fix", "mysql-inventory mitigated by add index"))
        retriever = TriModalHybridRetriever(store)
        query = "ERR_REDIS_POOL_TIMEOUT"
        dense = retriever.retrieve(query, "naive_dense")
        self.assertEqual(dense.hits[0].chunk.doc_id, "alert")
        self.assertEqual(dense.hits[0].ranks, {"dense": 1})
        local = retriever.retrieve(query, "local_1hop_no_er")
        self.assertEqual([h.chunk.doc_id for h in local.hits], ["alert"])
        self.assertFalse(retriever.retrieve("结算服务", "local_1hop_no_er").hits)
        hybrid = retriever.retrieve("结算服务", "hybrid_no_ppr")
        self.assertEqual(set(hybrid.seeds), {"svc:checkout"})
        self.assertFalse(hybrid.pagerank)
        self.assertFalse(hybrid.chains)
        fused = retriever.retrieve(query, "hybrid_no_ppr").hits[0]
        self.assertEqual(fused.ranks, {"bm25": 1, "dense": 1})
        self.assertAlmostEqual(fused.score, 2 / 61)
        full = retriever.retrieve(query)
        self.assertEqual(full.hits[0].chunk.doc_id, "rca")
        self.assertEqual(full.chains[0].mitigation, "action:add index")
        self.assertGreater(full.pagerank["db:mysql-inventory"], 0)
        self.assertEqual(
            {h.chunk.doc_id for h in full.hits if "graph" in h.ranks},
            {"alert", "topology", "rca", "fix"},
        )
