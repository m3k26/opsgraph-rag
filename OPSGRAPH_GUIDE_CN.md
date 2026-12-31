# OpsGraph-RAG — 基于 LightRAG 的云原生故障因果图谱与多跳根因诊断引擎

当值班工程师只拿到 HTTP 504 时，哪份复盘能解释超时，哪版预案还有效？在 StarSea 的秒杀场景，入口网关等待结算，结算等待库存，库存查询因缺少索引发生锁竞争。诊断返回的根因资源是 `db:mysql-inventory`。缺索引这一机制要从复盘证据核实，执行索引变更前仍需人工审查。

[源码](lightrag/opsgraph/) · [路由](lightrag/api/routers/opsgraph_routes.py) · [报告](docs/OPSGRAPH_BENCHMARK_REPORT.md) · [逐例结果](docs/OPSGRAPH_BENCHMARK_REPORT.json)

## 与上游的关系

基于 HKUDS/LightRAG 扩展独立的运维诊断模块。两条检索路径可以分别运行。

| 维度 | LightRAG 通用路径 | OpsGraph 诊断路径 |
|---|---|---|
| 数据入口 | 文档切块、模型抽取或自定义图谱 | 逐行解析复盘、拓扑和预案，保留证据行号 |
| 实体 | 通用实体与关系 | 类型前缀、双语词典、部署名归一、原始别名 |
| 查询 | local、global、hybrid、mix、naive | 日志种子、有向 PPR、反向束搜索与三路融合 |
| 存储 | 可插拔图、向量、KV 与文档状态 | workspace 隔离的 SQLite，按来源删除 |
| 互通 | 接收 `ainsert_custom_kg` | `LightRAGCustomKGBridge.push_to_lightrag` 单向写入快照 |

### 从文档到证据

```mermaid
flowchart LR
  D[复盘 / 拓扑 / 预案] --> X[OpsExtractor 按行抽取]
  X --> E[CanonicalEntityResolver 类型与别名]
  E --> S[(SQLite 图与来源锚点)]
  Q[日志 / 告警 / 问题] --> A[AlertCorrelator]
  A --> R[TriModalHybridRetriever]
  S --> R
  R --> F[图排序 + BM25 + 本地向量 RRF]
  F --> T[拓扑加分与时间衰减]
  T --> O[根因 / 路径 / 证据 / 建议]
  S --> B[LightRAGCustomKGBridge]
  B --> L[LightRAG]
```

### 因果方向与个性化 PageRank

```mermaid
flowchart TD
  Q[HTTP 504] -->|反向 EMITS_ERROR| G[api-gateway]
  G -->|DEPENDS_ON| C[checkout-svc]
  C -->|DEPENDS_ON| I[inventory-svc]
  I -->|CAUSED_BY| M[mysql-inventory]
  M -->|MITIGATED_BY| A[在线索引方案]
  Q --> S[归一化种子分布]
  S --> P[按方向和边权传播 85% 并回跳 15%]
  P --> V{收敛或达到 40 轮}
  V -->|否| P
  V -->|是| R[节点概率映射到证据块]
  S --> H[束宽 8 的无环路径搜索]
  H --> R
```

PPR 衡量种子附近的结构相关性。束搜索独立追踪显式路径。两者共享上游方向，`TRIGGERS` 也反向走。图中的依赖只提供故障假设，生产排障还要比对时间线、调用链和变更记录。

### 更新与删除

```mermaid
flowchart LR
  D[更新或删除] --> T[BEGIN IMMEDIATE]
  T --> V{校验来源锚点与图}
  V -->|不一致| E[回滚并抛出 AnchorIntegrityError]
  V -->|一致| P[移除本文件的证据 ID]
  P --> C{还有来源}
  C -->|有| K[保留共享节点并重算边权]
  C -->|无| X[删除无主贡献]
  K --> F[更新时写入新版并提交]
  X --> F
```

## 零配置复现

在仓库根目录使用 Python 3.12+，离线部分仅依赖标准库。以下命令不需要 API Key、模型、数据库服务或手动设置 PYTHONPATH。

```sh
python -m unittest discover -s tests/opsgraph
python benchmarks/opsgraph_bench/test_opsgraph_bench.py
python benchmarks/opsgraph_bench/run_benchmark.py
```

将下面的代码保存为仓库根目录的 `demo.py` 后运行 `python demo.py`。它会创建供 MCP 复用的独立演示库。

```python
from contextlib import closing
from benchmarks.opsgraph_bench.corpus import corpus
from lightrag.opsgraph.incremental_index import OpsGraphEngine

with closing(OpsGraphEngine("starsea.sqlite3", workspace="demo")) as engine:
    for document in corpus():
        engine.ingest_document(document)
    result = engine.diagnose("HTTP 504")
    print(result.root_causes, result.chains[0].nodes)
    print(result.recommendations, result.warnings)
    print([hit.chunk.chunk_id for hit in result.hits])
```

### MCP stdio

让客户端在仓库根目录启动 `python -m lightrag.opsgraph.mcp_server --db starsea.sqlite3 --workspace demo`。客户端完成初始化后可逐行发送以下 JSON-RPC 消息。服务也支持 Content-Length 分帧。

```jsonl
{"jsonrpc":"2.0","id":1,"method":"tools/list"}
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"opsgraph_diagnose_incident","arguments":{"query":"HTTP 504","top_k":5}}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"opsgraph_trace_causal_chain","arguments":{"seed":"err:http_504"}}}
```

写入工具 `opsgraph_ingest_doc` 接收 doc_id、content 和可选版本信息。`opsgraph_delete_doc` 接收 doc_id。客户端应限制写入和删除权限。

### FastAPI

REST 服务需要额外安装 `uv sync --extra api`，按 [上游服务说明](docs/LightRAG-API-Server.md) 配置 .env 后启动 `uv run lightrag-server`。以下 Bash 示例假设已设置 API_KEY，使用服务自身工作目录下的 opsgraph.sqlite3 和服务器的 workspace。

```bash
base=http://localhost:9621/opsgraph
ops() { curl -fsS -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' "$@"; }
ops "$base/health"
ops -d '{"doc_id":"demo-504","status":"active","content":"api-gateway EMITS_ERROR HTTP 504\napi-gateway DEPENDS_ON checkout-svc\ncheckout-svc DEPENDS_ON inventory-svc\ninventory-svc CAUSED_BY mysql-inventory\nmysql-inventory MITIGATED_BY review index plan"}' "$base/documents"
ops "$base/stats"
ops -d '{"raw_log":"HTTP 504 upstream timed out","top_k":5}' "$base/diagnose"
ops "$base/subgraph?seed=err%3Ahttp_504&hops=4"
ops -X DELETE "$base/documents/demo-504"
```

如需持久导入主图，在删除前调用 `ops -X POST "$base/sync-custom-kg"`。这会写入整个工作区，后续本地删除不会级联到 LightRAG。锚点损坏返回 409，参数错误返回 422。

## 四组离线消融

Python 3.14.0，24 篇合成文档，16 个微服务，6 个故障族。A 类考别名与资源区分，B 类只给三至四跳链路的表面症状，C 类输入堆栈、K8s 事件和 Alertmanager JSON。每类 12 题。下表摘自本次生成的报告，比例范围为 0 到 1。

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

**如何读表**

- B 类的逐级改善指标是前五条证据覆盖的标注路径边比例。Hit@3 没有逐级提升。旧预案可能提到正确资源，同时给出过时建议。单跳模式没有返回首选有效预案，零泄漏需结合有效命中率解读。
- 完整模式按引擎返回的根因 ID 排名。前三组只返回块，评分器按命中顺序从块内关系读取上游名称，复合关系从最深一条开始，去重后计算 Hit 和 MRR。Recall 和 NDCG 使用标注的主要证据块。逐例 JSON 可核查路径和候选。
- 节点减少率按原始名称数与规范节点数比较。误合并率以合并的别名对为分母，按独立标注核查。两套 Redis 分别承接订单和认证故障。零误合并仅适用于这组词表。
- 本地向量是 384 维特征哈希。单跳组是无向邻域代理。完整组同时加入日志归一、图推理、版本治理和衰减，因此组间差值不能单独归功于 PPR。仅旧版匹配时引擎可能回退并警告。
- 评估时钟固定在 2026-01-01 UTC。诊断用真实单调时钟计时，清理耗时是共享内存 SQLite 索引顺序删除六篇旧文档的均值。重跑会覆盖报告，延迟会波动。
- 36 题复用六条主链，关系有显式标记，开发时用这批样例检查过语料与排名。没有独立留出集，不能据此推算线上准确率、吞吐量或 MTTR。

## 校招简历 STAR 模板

**项目：OpsGraph-RAG｜Python、SQLite、GraphRAG、FastAPI、MCP**

- **S**　同一服务在部署清单和复盘中名称不同，值班人员还需从多个版本的预案中筛选处置步骤。
- **T**　从网关错误或告警定位上游资源，给出可核查的路径、证据行和有效预案。
- **A**　[按实际贡献填写] 实现类型约束的别名归一、有向 PPR 和反向束搜索，通过 RRF 融合三路证据，用 SQLite 来源锚点保护共享关系。
- **R**　在 24 篇合成文档的 36 题离线基准上，B 类路径覆盖率由单跳的 50.00% 提升至 91.67%，完整组首选预案命中 36/36，未选中旧版。附上可复现脚本与逐例报告。

## 六个面试深挖问题

1. **为什么相近的 Redis 名称不会被合并？** `CanonicalEntityResolver.canonical_id` 先按类型选前缀，再由 `slug` 规范名称。两个缓存仍保留 order 和 session。`confidence` 先要求规范 ID 一致，之后才用 Jaccard 和编辑相似度打分。新别名若不在规则内可能漏合并。
2. **PPR 如何避免根因权重流到处置动作？** `CausalReasoner.personalized_pagerank` 在有处置边的节点保留相当于处置边权四倍的自留权重，终点保留质量。默认阻尼 0.85，L1 变化小于 1e-6 或达到 40 轮就停止。
3. **为什么还需要束搜索？** `CausalReasoner.trace_root_causes` 按局部归一化边权累乘，跳过已访问节点，默认最多五跳、束宽八。它记录边及来源，能把终点资源和动作拆开。束宽有限会剪掉低分路径。
4. **如何融合不同量纲？** `TriModalHybridRetriever.retrieve` 对每路正分命中按名次累加 `1/(60+rank)`。`CausalTopologyReranker.bonuses` 给直接证明根因的边更高加分。检查命中的 ranks 可以定位是哪一路召回。
5. **删掉复盘会误删库存服务吗？** `OpsGraphEngine._verified` 核对锚点摘要和实际引用，`_purge` 只扣除当前文档来源，按剩余来源重建边。测试删除 incident-1 后，checkout 到 inventory 仍有 topology-1:4 支持。全量校验成本会随图增长。
6. **粘贴告警后如何选预案？** `AlertCorrelator.correlate` 调用 `LogSignatureParser.parse` 提取服务、异常和错误码。`OpsGraphEngine.diagnose` 优先检索有效证据，按 `exp(-λ × 天数)` 衰减，回退到旧版时附警告。客户端应展示 warnings 和来源，保留人工审批。

