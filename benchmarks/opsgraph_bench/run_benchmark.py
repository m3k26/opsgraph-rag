"""Run from any directory with Python 3.12+."""

import json
import math
import sys
from contextlib import closing
from itertools import combinations
from pathlib import Path
from statistics import mean
from time import perf_counter_ns
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from benchmarks.opsgraph_bench.corpus import corpus
from benchmarks.opsgraph_bench.dataset import ALIASES, cases
from lightrag.opsgraph.incremental_index import OpsGraphEngine
from lightrag.opsgraph.hybrid_retriever import TriModalHybridRetriever

ROOT = Path(__file__).resolve().parents[2]
MODES = ("naive_dense", "local_1hop_no_er", "opsgraph_hybrid_no_ppr", "opsgraph_full")


def audit(nodes, resolved):
    labels = {a: group[0] for group in ALIASES for a in group}
    names = {name for node in nodes.values() for name in node.aliases}
    pairs = (
        [
            (a, b)
            for node in nodes.values()
            for a, b in combinations(sorted(node.aliases), 2)
        ]
        if resolved
        else []
    )
    wrong = sum(labels.get(a, a) != labels.get(b, b) for a, b in pairs)
    return {
        "EntityNodeReductionRate": 1
        - (len(nodes) if resolved else len(names)) / len(names),
        "FalseEntityMergeRate": wrong / max(1, len(pairs)),
    }


def evaluate(case, report, edges, docs):
    hits = [h.chunk.chunk_id for h in report.hits]
    # Decode only edges cited by retrieved chunks. Never expand the graph
    # or consult gold labels when forming the baseline candidate list.
    candidates = list(report.root_causes)
    if report.mode != "opsgraph_full":
        for hit in report.hits:
            for left, relation, right in reversed(hit.chunk.raw_edges):
                name = (
                    left
                    if relation in {"TRIGGERS", "EMITS_ERROR", "MITIGATED_BY"}
                    else right
                )
                if name not in candidates:
                    candidates.append(name)
    target = (
        case.path[-1]
        if report.mode == "opsgraph_full"
        else case.path[-1].split(":", 1)[1]
    )
    rank = candidates.index(target) + 1 if target in candidates else None
    relevant = set(case.evidence)

    def dcg(bits):
        return sum(v / math.log2(i + 2) for i, v in enumerate(bits))

    covered = sum(
        bool(edges.get(pair, set()).intersection(hits))
        for pair in zip(case.path, case.path[1:])
    )
    action = next((c for c in report.chains if c.mitigation), None)
    remedy = (
        sorted(action.edges[-1].source_chunk_ids)[0]
        if action
        else next(
            (
                k
                for k in hits
                if docs[k.split(":")[0]].doc_type == "runbook" and k.endswith(":2")
            ),
            None,
        )
    )
    scores = {
        "RootCauseHit@1": int(rank == 1),
        "RootCauseHit@3": int(bool(rank and rank <= 3)),
        "Recall@5": len(relevant.intersection(hits)) / len(relevant),
        "MRR": 1 / rank if rank else 0,
        "NDCG@5": dcg([int(k in relevant) for k in hits]) / dcg([1] * len(relevant)),
        "CausalChainCompleteness": covered / (len(case.path) - 1),
        "DeprecatedRunbookLeakRate": int(
            bool(remedy and docs[remedy.split(":")[0]].status == "deprecated")
        ),
        "ActiveRunbookHit@1": int(remedy == f"runbook-{case.incident}:2"),
    }
    return dict(
        category=case.category,
        query=case.query,
        gold=list(case.path),
        hits=hits,
        roots=report.root_causes,
        candidates=candidates,
        chains=[c.nodes for c in report.chains],
        remedy=remedy,
        scores=scores,
    )


def average(rows):
    return {key: mean(r["scores"][key] for r in rows) for key in rows[0]["scores"]}


def purge_latency(engine, docs):
    durations = []
    for doc in docs.values():
        if doc.status != "deprecated":
            continue
        start = perf_counter_ns()
        deleted = engine.delete_document(doc.doc_id)
        durations.append((perf_counter_ns() - start) / 1e6)
        if not deleted:
            raise RuntimeError(doc.doc_id)
    return mean(durations)


def benchmark():
    docs = {d.doc_id: d for d in corpus()}
    results = {}
    # Freeze engine age only. perf_counter_ns remains a real monotonic clock.
    with (
        closing(OpsGraphEngine()) as engine,
        patch("lightrag.opsgraph.incremental_index.time") as clock,
    ):
        clock.time.return_value = 1767225600
        for doc in docs.values():
            engine.ingest_document(doc)
        _, nodes, links = engine.store.snapshot()
        edges = {}
        for edge in links:
            a, b = edge.source, edge.target
            if edge.relation in ("EMITS_ERROR", "TRIGGERS"):
                a, b = b, a
            edges.setdefault((a, b), set()).update(edge.source_chunk_ids)
        retriever = TriModalHybridRetriever(engine.store)
        for mode in MODES:
            rows = []
            elapsed = []
            for case in cases():
                start = perf_counter_ns()
                if mode == "opsgraph_full":
                    report = engine.diagnose(case.query)
                else:
                    report = retriever.retrieve(
                        case.query, mode.removeprefix("opsgraph_")
                    )
                elapsed.append((perf_counter_ns() - start) / 1e6)
                rows.append(evaluate(case, report, edges, docs))
            metrics = average(rows) | audit(nodes, mode.startswith("opsgraph"))
            metrics["AvgDiagnoseLatencyMs"] = mean(elapsed)
            results[mode] = dict(
                metrics=metrics,
                categories={
                    g: average([r for r in rows if r["category"] == g]) for g in "ABC"
                },
                cases=rows,
            )
        latency = purge_latency(engine, docs)
        for result in results.values():
            result["metrics"]["AvgIncrementalPurgeLatencyMs"] = latency
    return results


def table(results):
    lines = [
        "| Metric | " + " | ".join(results) + " |",
        "|---|" + "---:|" * len(results),
    ]
    for key in results[MODES[0]]["metrics"]:
        lines.append(
            f"| {key} | "
            + " | ".join(f"{r['metrics'][key]:.6f}" for r in results.values())
            + " |"
        )
    for key in ("RootCauseHit@3", "CausalChainCompleteness"):
        lines.append(
            f"| B · {key} | "
            + " | ".join(f"{r['categories']['B'][key]:.6f}" for r in results.values())
            + " |"
        )
    return "\n".join(lines)


def main():
    results = benchmark()
    base = ROOT / "docs" / "OPSGRAPH_BENCHMARK_REPORT"
    base.with_suffix(".json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    body = table(results)
    base.with_suffix(".md").write_text(
        f"""# StarSea Commerce K8s Platform · Offline RCA

Run `python benchmarks/opsgraph_bench/run_benchmark.py` from the checkout (Python 3.12+).
24 synthetic documents, six incident families, 12 queries each for aliases (A), surface symptoms (B) and logs/alerts (C). All means are per query. JSON includes rankings, explicit roots and individual scores.

{body}

## Reading these measurements

* Hit and MRR score the gold resource in the distinct candidate list (zero for a miss). Full supplies ranked canonical roots. For retrieval-only modes, decode raw upstream names from the five returned chunks in hit order and read compound relations from the deepest edge first. A mitigation names its subject. This scoring adapter does no further search. Resource spellings in these documents match the gold IDs without type prefixes.
* The progressive ablation check uses B path completeness. Root hits need not be monotonic. For example, matching a retired runbook can expose the correct resource while recommending an obsolete action.
* Recall and binary discounted gain use the annotated primary chunks for the path and current remedy. Completeness credits each directed path edge supported anywhere in five hits, including alternate evidence. It does not require ordered generation.
* Remedy is the first beam recommendation or, without one, the first retrieved runbook action. Missing recommendations count as neither leaks nor successful selections. Version status comes from source metadata.
* Node reduction compares distinct surface names with stored canonical nodes for ER modes. False merges count incorrectly coalesced alias pairs among merged pairs against hand labels (unlisted names are distinct). Modes without ER retain raw names by convention and have no merge pairs.
* Full uses OpsGraphEngine.diagnose at 2026-01-01 UTC. Other modes use TriModalHybridRetriever directly on the same unfiltered snapshot, so differences include log normalization and version governance. Dense uses local feature hashing. Local is a one-hop proxy for graph retrieval.
* Diagnosis time includes snapshot reads, excluding evaluation. Purge is one shared mean over six sequential deprecated document deletions in SQLite memory. Timings vary by run. This synthetic set reuses incident families and does not estimate production accuracy.
""",
        encoding="utf-8",
    )
    print(body)


if __name__ == "__main__":
    main()
