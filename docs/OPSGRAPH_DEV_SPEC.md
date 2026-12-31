# OpsGraph-RAG Secondary Development Specification (on HKUDS/LightRAG)

## 1. Project Positioning & Architectural Goal

**OpsGraph-RAG** is a deep secondary development ("二编") built on top of `HKUDS/LightRAG` (`v1.5.9`), targeting **Cloud-Native Distributed Microservices Incident Root-Cause Analysis (RCA), Causal Subgraph Reasoning & Runbook GraphRAG**.

While stock LightRAG excels at general entity-relation extraction and undirected 1-hop dual-level (`local` / `global`) retrieval, enterprise AIOps / SRE knowledge bases (incident postmortems, Kubernetes runbooks, topology manifests, and live alert/error logs) expose three severe bottlenecks:

1. **Multi-Alias Entity Fragmentation (异名同义图谱碎片化)**:
   - The same microservice, middleware, or failure signal appears under many aliases across incident postmortems, K8s manifests, and Chinese SRE runbooks (e.g., `order-service`, `OrderService`, `deploy/order-svc-prod`, `订单服务`; or `OOMKilled`, `ExitCode 137`, `容器内存溢出终止`). Without domain-aware **Canonical Entity Resolution**, stock GraphRAG splits them into disconnected islands, breaking multi-document multi-hop traversal.
2. **Undirected Neighborhood Noise vs. Directed Causal Chain & Personalized PageRank (无向邻居噪声 vs 有向因果传播与 PPR 多跳根因追溯)**:
   - Cascading failures propagate across 3–4 hops (`API Gateway 504` ← `checkout-svc thread pool exhaustion` ← `inventory-svc slow RPC` ← `mysql-inventory missing composite index row-lock contention`). Undirected 1-hop neighbor expansion floods context with downstream avalanche symptoms while missing the upstream root cause 3 hops away.
   - OpsGraph-RAG introduces a **Directed Causal Knowledge Graph** (`CAUSED_BY`, `TRIGGERS`, `DEPENDS_ON`, `MITIGATED_BY`, `EMITS_ERROR`), **Teleport-Seeded Personalized PageRank (PPR)** with causal edge-direction weighting, **Backward Causal Beam Search** (reconstructing explicit symptom → intermediate propagation → root-cause → runbook remediation chains), and **Tri-Modal Hybrid Retrieval (`Graph PPR/Causal + Okapi BM25 + Dense Vector` fused via RRF + Topology Reranker)**.
3. **High-Frequency Runbook Churn, Stale Knowledge Pollution & Raw Log Diagnosis (高频预案变更增量清理与原始报错日志实时关联诊断)**:
   - When an architecture or runbook updates, deleting or replacing a document must safely decrement entity/edge provenance anchors without deleting shared microservice nodes (honoring LightRAG's **Purge Recovery Contract** & **Relation Weight Contract**: `weight >= len(distinct real source IDs)`), while applying **Time-Decay Scoring** so recent postmortems/runbooks outrank obsolete ones.
   - SREs frequently paste raw StackTraces, K8s `kubectl describe pod` events, or Prometheus alert JSON payloads rather than clean natural-language questions. OpsGraph-RAG adds a **Log & Alert Signature Correlator** that extracts structured fault signatures, error codes, and service identifiers directly into graph teleport seeds.

---

## 2. Environment & Engineering Constraints

- **Offline Verification Python Interpreter**:
  `C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe`
  - Notice `lightrag/__init__.py` uses `_LAZY_EXPORTS`, so `import lightrag` works in bare Python 3.14 with zero third-party wheels!
  - All modules under `lightrag/opsgraph/` MUST run 100% offline using Python 3.12+ standard library (`sqlite3`, `math`, `re`, `json`, `hashlib`, `dataclasses`, `collections`, `heapq`, `datetime`, `unittest`, etc.) + optional `httpx`/`PyYAML`, with lazy/conditional adapters for `fastapi` and `LightRAG.ainsert_custom_kg`.
  - Respect LightRAG's **Relation Weight Contract** (`AGENTS.md` line 154): every exported/stored graph edge with real `source_ids` MUST satisfy `weight >= len(distinct_real_source_ids)`.
  - Respect LightRAG's **Workspace Isolation**: `SQLiteCausalGraphStore` and `OpsGraphEngine` must accept a `workspace: str = "default"` parameter isolating multi-tenant data cleanly.
  - All unit and benchmark tests MUST use `unittest.TestCase` (compatible with both `python -m unittest` offline and `pytest` in CI), reading/writing files explicitly with `encoding="utf-8"`.

---

## 3. Three-Phase Implementation Roadmap

### Phase 1: AIOps Entity Resolution, Directed Causal Graph Store, Personalized PageRank & Tri-Modal Hybrid Retriever

Create `lightrag/opsgraph/` and `tests/opsgraph/`:

```text
lightrag/opsgraph/
├── __init__.py
├── models.py              # Entities: OpsDocument, OpsChunk, OpsEntity, CausalEdge, CausalChain, DiagnosisHit, DiagnosisReport
├── extractor.py           # Rule+Pattern+Structured Markdown/Runbook/Postmortem parser extracting Services, Components, ErrorCodes, Metrics, RunbookActions & typed directed causal edges
├── entity_resolution.py   # CanonicalEntityResolver: multi-signal alias disambiguation (normalized slug, bilingual alias lexicon, token Jaccard/edit similarity, strict resource-type & service-prefix anti-collision guard so order-db != payment-db!)
├── causal_graph.py        # SQLiteCausalGraphStore + Directed Personalized PageRank (PPR) + Backward Causal Beam Search + LightRAG Relation Weight Contract enforcement
└── hybrid_retriever.py    # OpsTokenizer, OkapiBM25, LocalOpsDenseEmbedder, Tri-Modal RRF (Graph PPR + BM25 + Dense) + CausalTopologyReranker
```

#### Phase 1 Key Requirements:
1. **`entity_resolution.py` (`CanonicalEntityResolver`)**:
   - Entity types: `SERVICE`, `MIDDLEWARE`, `DATABASE`, `INFRA`, `ERROR_SIGNAL`, `METRIC`, `RUNBOOK_ACTION`.
   - Resolves bilingual & Kubernetes naming variants into a single canonical entity ID while preserving an `aliases` set (e.g., `deploy/checkout-svc-prod`, `CheckoutService`, `checkout-svc`, `结算服务` → canonical `svc:checkout`; `OOMKilled`, `ExitCode 137`, `内存溢出强杀` → canonical `err:oom_killed`).
   - **Strict Anti-Collision Guard**: Two distinct microservices or databases sharing generic suffixes (`order-redis` vs `user-redis`, `payment-mysql` vs `inventory-mysql`, `HTTP 502` vs `HTTP 504`) MUST NEVER be falsely merged even though edit distance is small!
   - When merging duplicate entities across documents, union `aliases`, union `source_chunk_ids` / `doc_ids`, and enforce `edge.weight >= max(base_weight, len(distinct_real_source_ids))`.
2. **`causal_graph.py` (`SQLiteCausalGraphStore` & `CausalReasoner`)**:
   - Directed relation types:
     - `CAUSED_BY` (`symptom --CAUSED_BY--> cause`)
     - `TRIGGERS` (`cause --TRIGGERS--> downstream_symptom`, normalized consistently for backward root-cause traversal!)
     - `DEPENDS_ON` (`caller_svc --DEPENDS_ON--> callee_svc_or_db`: fault propagation flows upstream from callee to caller!)
     - `EMITS_ERROR` (`svc --EMITS_ERROR--> error_signal`)
     - `MITIGATED_BY` (`cause_or_error --MITIGATED_BY--> runbook_action`)
   - **Personalized PageRank (`personalized_pagerank`)**:
     - Power-iteration PPR (`alpha=0.85`, `max_iter=40`, `tol=1e-6`) with seed teleport distribution weighted by entity match confidence, traversing causal upstream directions (`CAUSED_BY`, reverse `TRIGGERS`, `DEPENDS_ON` target, `MITIGATED_BY`) with higher transition weight than generic undirected edges so root-cause nodes 2–4 hops upstream receive strong probability mass!
   - **Backward Causal Beam Search (`trace_root_causes`)**:
     - Starting from observed symptom/service seeds, performs cycle-safe beam search (`max_hops=5`, `beam_width=8`) reconstructing complete `CausalChain` paths: `[Observed Symptom] -> [Intermediate Hop(s)] -> [Root Cause] -> [Mitigation Action]`, each annotated with supporting `chunk_ids` and chain confidence score.
3. **`hybrid_retriever.py` (`TriModalHybridRetriever`)**:
   - Combines 3 retrieval channels via **Reciprocal Rank Fusion (`RRF`, `k=60`)**:
     1. **Sparse `OkapiBM25`** (exact error codes `ORA-00060`, `ERR_REDIS_POOL_TIMEOUT`, `ExitCode 137`, K8s flags, config keys)
     2. **Dense `LocalOpsDenseEmbedder`** (384-dim deterministic L2-normalized n-gram/term vector with bilingual AIOps synonym alignment)
     3. **Graph `PPR + Causal Path Chunk Projection`** (mapping high-PPR nodes & traced causal-chain edges back to their provenance chunks!)
   - Also supports ablation modes (`mode="naive_dense"`, `mode="local_1hop_no_er"`, `mode="hybrid_no_ppr"`, `mode="opsgraph_full"`) for apples-to-apples benchmarking!

---

### Phase 2: Log/Alert Correlator, Reference-Counted Incremental Graph Purge, LightRAG `ainsert_custom_kg` Bridge, FastAPI Router & MCP Server

Extend `lightrag/opsgraph/` and integrate into `lightrag/api/`:

1. **`lightrag/opsgraph/log_correlator.py` (`LogSignatureParser` & `AlertCorrelator`)**:
   - Parses raw unstructured inputs:
     - Java/Python/Go stack traces & exception logs
     - Kubernetes pod/node events (`OOMKilled`, `CrashLoopBackOff`, `ImagePullBackOff`, `Readiness probe failed`, `Evicted`)
     - Nginx/Envoy gateway access/error logs (`502`, `503`, `504 upstream timed out`)
     - Prometheus Alertmanager JSON / YAML payloads (`labels.service`, `labels.alertname`, `annotations.summary`)
   - Outputs structured `IncidentSignal` (`services`, `error_codes`, `exceptions`, `metrics`, `normalized_query`, `seed_entities`) feeding directly into `OpsGraphEngine.diagnose()`.
2. **`lightrag/opsgraph/incremental_index.py` (`IncrementalOpsEngine` & Time-Decay Scoring)**:
   - Manages document lifecycle (`ingest_document`, `update_document`, `delete_document`) with SHA-256 content-hash deduplication.
   - **Reference-Counted Provenance Purge (following LightRAG's PurgeRecoveryContract)**:
     - Tracks exact `doc_id -> chunk_ids -> contributed_entities & contributed_edges` write-ahead anchors in SQLite.
     - When `delete_document(doc_id)` or `update_document(doc_id, new_content)` runs: removes that `doc_id` / `chunk_id` from every entity and edge's provenance set, recomputes edge `weight` to maintain `weight >= len(surviving_source_ids)`, deletes edges/entities whose surviving provenance count drops to `0`, and **preserves shared entities/edges** still backed by other surviving documents!
     - Fails closed (`ValueError` / `AnchorIntegrityError`) if provenance anchors are corrupted rather than silently leaving orphaned attributions.
   - **Time-Decay & Deprecation Governance**:
     - Supports `incident_timestamp` and `status` (`active` / `deprecated`); applies exponential recency boost `exp(-lambda * age_days)` and down-weights or filters `deprecated` runbooks while surfacing a deprecation warning if an old runbook matches.
3. **`lightrag/opsgraph/bridge.py` (`LightRAGCustomKGBridge`)**:
   - Bi-directional integration with core `LightRAG`:
     - `export_to_custom_kg(workspace)` -> produces the exact dictionary schema expected by `LightRAG.ainsert_custom_kg(custom_kg)` (`{"chunks": [...], "entities": [...], "relationships": [...]}` with `source_id` joined by `<SEP>` and `weight >= distinct_sources`).
     - `async push_to_lightrag(rag_instance, workspace)` -> directly calls `await rag_instance.ainsert_custom_kg(...)` when attached to a live `LightRAG` instance!
4. **`lightrag/api/routers/opsgraph_routes.py` & `lightrag/api/lightrag_server.py`**:
   - Follows `query_routes.py` / `graph_routes.py` pattern (`create_opsgraph_routes(rag, api_key=None, working_dir=None)`), protected by `get_combined_auth_dependency(api_key)` when `fastapi` is loaded!
   - Exposes REST endpoints under `/opsgraph`:
     - `GET /opsgraph/health` & `GET /opsgraph/stats`
     - `POST /opsgraph/documents` (ingest/update postmortem or runbook)
     - `DELETE /opsgraph/documents/{doc_id}` (reference-counted provenance purge)
     - `POST /opsgraph/diagnose` (accepts natural-language query, raw error log, or Prometheus alert JSON; returns ranked root causes, traced multi-hop `CausalChain`s, cited evidence chunks, and recommended runbook remediation steps!)
     - `GET /opsgraph/subgraph` (returns visualizable nodes & directed causal edges for a seed entity/incident)
     - `POST /opsgraph/sync-custom-kg` (pushes canonical resolved causal graph into `rag.ainsert_custom_kg`)
   - Wire `app.include_router(create_opsgraph_routes(rag, api_key, working_dir=args.working_dir))` cleanly in `lightrag/api/lightrag_server.py` (with safe import).
5. **`lightrag/opsgraph/mcp_server.py`**:
   - Standard JSON-RPC 2.0 `stdio` MCP server (supporting both newline-delimited JSON-RPC and `Content-Length` framing) exposing:
     - `opsgraph_ingest_doc`
     - `opsgraph_diagnose_incident`
     - `opsgraph_trace_causal_chain`
     - `opsgraph_delete_doc`

---

### Phase 3: 36-Case Cloud-Native Microservices Multi-Hop RCA Benchmark & Portfolio Docs

1. **Reproducible Benchmark Suite (`benchmarks/opsgraph_bench/`)**:
   - `corpus.py`: Deterministically generates a rich **24-document Cloud-Native Microservices Corpus** ("StarSea Commerce K8s Platform" — 16 microservices & infra components: `api-gateway`, `auth-svc`, `order-svc`, `checkout-svc`, `payment-svc`, `inventory-svc`, `coupon-svc`, `recommend-svc`, `kafka-cluster`, `redis-order-cache`, `redis-session-cache`, `mysql-inventory`, `tidb-ledger`, `coredns`, `istio-ingress`, `k8s-worker-pool`), comprising Postmortems, SRE Runbooks, and Topology Docs filled with realistic bilingual aliases, K8s/Java/Go error codes, 3–4 hop cascading failure chains, and deprecated vs active runbooks!
   - `dataset.py`: **36 golden diagnostic benchmark cases** across 3 categories:
     - **Category A (12 cases — Cross-Alias Entity Resolution)**: Queries using colloquial Chinese names, K8s deployment names, or raw exit codes while target runbooks use camelCase/kebab-case aliases (and anti-collision traps like `redis-order-cache` vs `redis-session-cache`).
     - **Category B (12 cases — 3-to-4 Hop Cascading Avalanche RCA)**: Queries describing only the surface downstream symptom (e.g., gateway 504 or checkout timeout) where the true root cause lies 3–4 hops upstream across multiple documents.
     - **Category C (12 cases — Raw Log / Prometheus Alert Diagnosis & Safe Runbook Remediation)**: Raw stack traces, K8s events, and Alertmanager JSON payloads requiring log signature extraction, root-cause identification, and active (non-deprecated) runbook selection.
   - `run_benchmark.py`:
     - Deterministically evaluates **4 ablation configurations** offline:
       1. `naive_dense` (Chunk vector search only, no graph)
       2. `local_1hop_no_er` (1-hop undirected graph neighborhood without Entity Resolution — baseline raw GraphRAG behavior)
       3. `opsgraph_hybrid_no_ppr` (Entity Resolution + BM25 + Dense RRF, without directed PPR / causal beam search)
       4. `opsgraph_full` (Full OpsGraph-RAG: Entity Resolution + Directed Causal PPR + Backward Causal Beam Search + BM25/Dense/Graph Tri-Modal RRF + Time-Decay & Deprecation Filter)
     - Computes exact metrics:
       - `RootCauseHit@1`, `RootCauseHit@3`
       - `Recall@5`, `MRR`, `NDCG@5`
       - `CausalChainCompleteness` (fraction of full multi-hop causal path recovered in top-5)
       - `EntityNodeReductionRate` (duplicate graph node reduction achieved by `CanonicalEntityResolver` with 0% false merges!)
       - `DeprecatedRunbookLeakRate` (how often obsolete runbooks pollute top-1 remediation)
       - `AvgDiagnoseLatencyMs` & `AvgIncrementalPurgeLatencyMs`
     - Writes `docs/OPSGRAPH_BENCHMARK_REPORT.json` and `docs/OPSGRAPH_BENCHMARK_REPORT.md`.
   - `test_opsgraph_bench.py`: Offline `unittest.TestCase` verifying determinism, progressive ablation gains (`opsgraph_full > opsgraph_hybrid_no_ppr > local_1hop_no_er > naive_dense` on multi-hop RCA!), zero false entity merges, and incremental document purge correctness.
2. **Portfolio & Interview Documentation**:
   - Create `OPSGRAPH_GUIDE_CN.md` at repository root (architecture comparison vs upstream LightRAG, Mermaid diagrams of Entity Resolution + Directed Causal PPR + Reference-Counted Purge, real measured benchmark numbers from `docs/OPSGRAPH_BENCHMARK_REPORT.md`, quickstart commands, campus recruitment STAR resume template, and 6 deep-dive technical interview Q&As referencing exact classes/methods!).
   - Customize the top of `README.md` and `README-zh.md` into a clean portfolio showcase for **OpsGraph-RAG — 基于 LightRAG 的云原生故障因果图谱与多跳根因诊断引擎** (folding original LightRAG README neatly inside `<details>` while keeping MIT License & original acknowledgments intact).
