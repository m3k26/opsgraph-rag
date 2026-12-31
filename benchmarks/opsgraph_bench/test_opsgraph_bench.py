"""Run directly from the checkout without installing any dependencies."""

import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from benchmarks.opsgraph_bench.run_benchmark import MODES, benchmark, corpus, cases
from lightrag.opsgraph.incremental_index import OpsGraphEngine

try:
    import pytest
except ImportError:
    pass
else:
    pytestmark = pytest.mark.offline


class BenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = benchmark()

    def test_replay(self):
        self.assertEqual(len(corpus()), 24)
        self.assertEqual(Counter(c.category for c in cases()), dict(A=12, B=12, C=12))
        self.assertEqual(len({c.query for c in cases()}), 36)
        replay = benchmark()
        for mode in MODES:
            a, b = self.results[mode], replay[mode]
            self.assertEqual(a["cases"], b["cases"])
            self.assertEqual(a["categories"], b["categories"])
            for key, value in a["metrics"].items():
                if key.endswith("LatencyMs"):
                    self.assertGreater(value, 0)
                else:
                    self.assertEqual(value, b["metrics"][key])

    def test_multihop_evidence(self):
        coverage = [
            self.results[m]["categories"]["B"]["CausalChainCompleteness"] for m in MODES
        ]
        for low, high in zip(coverage, coverage[1:]):
            self.assertLess(low, high)
        for case in cases():
            if case.category == "B":
                self.assertIn(len(case.path) - 1, (3, 4))
                self.assertNotIn(case.path[-1].split(":")[1], case.query.lower())

    def test_full_diagnosis(self):
        full = self.results["opsgraph_full"]
        self.assertGreater(full["metrics"]["EntityNodeReductionRate"], 0)
        self.assertEqual(full["metrics"]["FalseEntityMergeRate"], 0)
        self.assertEqual(full["metrics"]["DeprecatedRunbookLeakRate"], 0)
        for case, row in zip(cases(), full["cases"], strict=True):
            with self.subTest(query=case.query):
                self.assertEqual(row["roots"][0], case.path[-1])
                self.assertIn(list(case.path), [c[:-1] for c in row["chains"]])
                self.assertEqual(row["remedy"], f"runbook-{case.incident}:2")

    def test_purge_shared_edge(self):
        engine = OpsGraphEngine()
        self.addCleanup(engine.close)
        for d in corpus():
            engine.ingest_document(d)

        def sources():
            return next(
                e.source_chunk_ids
                for e in engine.store.snapshot()[2]
                if e.source == "svc:checkout" and e.target == "svc:inventory"
            )

        self.assertEqual(sources(), {"topology-1:4", "incident-1:2"})
        self.assertTrue(engine.delete_document("incident-1"))
        self.assertEqual(sources(), {"topology-1:4"})
        chunks, nodes, edges = engine.store.snapshot()
        self.assertFalse(any(c.doc_id == "incident-1" for c in chunks.values()))
        self.assertIn("db:mysql-inventory", nodes)
        self.assertFalse(any(e.target == "db:mysql-inventory" for e in edges))
        self.assertTrue(all(e.weight >= len(e.source_chunk_ids) for e in edges))


if __name__ == "__main__":
    unittest.main()
