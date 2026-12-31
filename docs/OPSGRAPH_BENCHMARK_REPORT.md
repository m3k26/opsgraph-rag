# StarSea Commerce K8s Platform · Offline RCA

Run `python benchmarks/opsgraph_bench/run_benchmark.py` from the checkout (Python 3.12+).
24 synthetic documents, six incident families, 12 queries each for aliases (A), surface symptoms (B) and logs/alerts (C). All means are per query. JSON includes rankings, explicit roots and individual scores.

| Metric | naive_dense | local_1hop_no_er | opsgraph_hybrid_no_ppr | opsgraph_full |
|---|---:|---:|---:|---:|
| RootCauseHit@1 | 0.333333 | 0.000000 | 0.444444 | 1.000000 |
| RootCauseHit@3 | 0.638889 | 0.166667 | 0.805556 | 1.000000 |
| Recall@5 | 0.314815 | 0.333333 | 0.465278 | 0.861111 |
| MRR | 0.483796 | 0.055556 | 0.613426 | 1.000000 |
| NDCG@5 | 0.277038 | 0.376697 | 0.416591 | 0.882222 |
| CausalChainCompleteness | 0.462963 | 0.381944 | 0.671296 | 0.937500 |
| DeprecatedRunbookLeakRate | 0.444444 | 0.000000 | 0.333333 | 0.000000 |
| ActiveRunbookHit@1 | 0.000000 | 0.000000 | 0.000000 | 1.000000 |
| EntityNodeReductionRate | 0.000000 | 0.000000 | 0.283333 | 0.283333 |
| FalseEntityMergeRate | 0.000000 | 0.000000 | 0.000000 | 0.000000 |
| AvgDiagnoseLatencyMs | 10.423350 | 1.273300 | 11.102514 | 10.005986 |
| AvgIncrementalPurgeLatencyMs | 1.407500 | 1.407500 | 1.407500 | 1.407500 |
| B · RootCauseHit@3 | 0.666667 | 0.250000 | 0.750000 | 1.000000 |
| B · CausalChainCompleteness | 0.444444 | 0.500000 | 0.590278 | 0.916667 |

## Reading these measurements

* Hit and MRR score the gold resource in the distinct candidate list (zero for a miss). Full supplies ranked canonical roots. For retrieval-only modes, decode raw upstream names from the five returned chunks in hit order and read compound relations from the deepest edge first. A mitigation names its subject. This scoring adapter does no further search. Resource spellings in these documents match the gold IDs without type prefixes.
* The progressive ablation check uses B path completeness. Root hits need not be monotonic. For example, matching a retired runbook can expose the correct resource while recommending an obsolete action.
* Recall and binary discounted gain use the annotated primary chunks for the path and current remedy. Completeness credits each directed path edge supported anywhere in five hits, including alternate evidence. It does not require ordered generation.
* Remedy is the first beam recommendation or, without one, the first retrieved runbook action. Missing recommendations count as neither leaks nor successful selections. Version status comes from source metadata.
* Node reduction compares distinct surface names with stored canonical nodes for ER modes. False merges count incorrectly coalesced alias pairs among merged pairs against hand labels (unlisted names are distinct). Modes without ER retain raw names by convention and have no merge pairs.
* Full uses OpsGraphEngine.diagnose at 2026-01-01 UTC. Other modes use TriModalHybridRetriever directly on the same unfiltered snapshot, so differences include log normalization and version governance. Dense uses local feature hashing. Local is a one-hop proxy for graph retrieval.
* Diagnosis time includes snapshot reads, excluding evaluation. Purge is one shared mean over six sequential deprecated document deletions in SQLite memory. Timings vary by run. This synthetic set reuses incident families and does not estimate production accuracy.
