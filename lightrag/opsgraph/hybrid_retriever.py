"""Offline sparse, feature-hashed dense and directed graph retrieval."""

import hashlib
import math
import re
from collections import Counter
from collections.abc import Collection, Iterable, Mapping

from .causal_graph import CausalReasoner, SQLiteCausalGraphStore
from .entity_resolution import CanonicalEntityResolver, OOM, SERVICES
from .extractor import mentions
from .models import CausalChain, DiagnosisHit, DiagnosisReport, OpsChunk, OpsEntity


class OpsTokenizer:
    def tokenize(self, text: str) -> list[str]:
        return re.findall(
            r"(?:http|exitcode)\s+\d+|(?:--?)?[a-z0-9_]+(?:[./:-][a-z0-9_]+)*|"
            r"[\u3400-\u9fff]",
            text.casefold(),
        )


class OkapiBM25:
    def __init__(self, documents: Mapping[str, str], k1: float = 1.5, b: float = 0.75):
        self.tokenizer = OpsTokenizer()
        self.k1, self.b = k1, b
        self.tf = {k: Counter(self.tokenizer.tokenize(v)) for k, v in documents.items()}
        self.df = Counter(t for row in self.tf.values() for t in row)
        self.avg = sum(row.total() for row in self.tf.values()) / max(1, len(self.tf))

    def score(self, query: str) -> dict[str, float]:
        scores = Counter()
        for token in dict.fromkeys(self.tokenizer.tokenize(query)):
            df = self.df[token]
            idf = math.log1p((len(self.tf) - df + 0.5) / (df + 0.5))
            for key, row in self.tf.items():
                if freq := row[token]:
                    norm = 1 - self.b + self.b * row.total() / self.avg
                    scores[key] += idf * freq * (self.k1 + 1) / (freq + self.k1 * norm)
        return dict(scores)


class LocalOpsDenseEmbedder:
    dimension = 384
    synonyms = {
        OOM + r"|out of memory|内存溢出": "oom_killed",
        r"超时|timed out": "timeout",
        r"连接池": "connection pool",
        r"连接": "connection",
        r"延迟": "latency",
        r"死锁": "deadlock",
        r"行锁争用": "row lock contention",
        r"线程池耗尽": "thread pool exhaustion",
        r"重启": "restart",
        r"回滚": "rollback",
        r"扩容": "scale",
        **SERVICES,
    }

    def embed(self, text: str) -> list[float]:
        for pattern, replacement in self.synonyms.items():
            text = re.sub(pattern, f" {replacement} ", text, flags=re.I)
        vector = [0.0] * self.dimension

        def add(term: str, weight: float) -> None:
            h = int.from_bytes(hashlib.blake2b(term.encode(), digest_size=8).digest())
            vector[h % self.dimension] += weight if h >> 63 else -weight

        for token in OpsTokenizer().tokenize(text):
            add(token, 1)
            for i in range(len(token) - 2):
                add("~" + token[i : i + 3], 0.2)
        norm = math.hypot(*vector) or 1
        return [x / norm for x in vector]


def _literal(text: str, name: str) -> bool:
    return bool(
        re.search(r"(?<![a-z0-9_-])" + re.escape(name) + r"(?![a-z0-9_-])", text, re.I)
    )


def _seeds(query: str, entities: Mapping[str, OpsEntity]) -> dict[str, float]:
    result = {}
    for key, entity in entities.items():
        if any(_literal(query, name) for name in sorted(entity.aliases)):
            result[key] = 1.0
    for name, kind in mentions(query):
        key = CanonicalEntityResolver.canonical_id(name, kind)
        if key in entities and key not in result:
            result[key] = CanonicalEntityResolver.confidence(name, entities[key])
    return result


def _local(query: str, chunks: Collection[OpsChunk]) -> dict[str, float]:
    # Expand from the original names only, so edge order cannot add more hops.
    seeds = {
        name for chunk in chunks for name in chunk.mentions if _literal(query, name)
    }
    neighbors = set()
    scores = Counter()
    for chunk in chunks:
        for a, _, b in chunk.raw_edges:
            if a in seeds or b in seeds:
                scores[chunk.chunk_id] += 2
                neighbors.update((a, b))
    for chunk in chunks:
        if seeds.intersection(chunk.mentions):
            scores[chunk.chunk_id] += 2
        elif neighbors.intersection(chunk.mentions):
            scores[chunk.chunk_id] += 1
    return dict(scores)


class CausalTopologyReranker:
    def bonuses(self, chains: Iterable[CausalChain]) -> dict[str, float]:
        """Prioritize evidence immediately establishing a root and its remedy."""
        bonus = {}
        for chain in chains:
            last = len(chain.edges) - 1 - int(bool(chain.mitigation))
            for i, edge in enumerate(chain.edges):
                factor = 3 if i == last else 2 if i > last else 0.5
                for key in edge.source_chunk_ids:
                    bonus[key] = max(bonus.get(key, 0), factor * chain.confidence / 61)
        return bonus


class TriModalHybridRetriever:
    def __init__(self, store: SQLiteCausalGraphStore):
        self.store = store
        self.embedder = LocalOpsDenseEmbedder()
        self.reranker = CausalTopologyReranker()

    def retrieve(
        self,
        query: str,
        mode: str = "opsgraph_full",
        top_k: int = 5,
        *,
        seed_entities=(),
        snapshot=None,
    ) -> DiagnosisReport:
        chunks, entities, edges = snapshot or self.store.snapshot()
        texts = {k: f"{v.heading} {v.text}" for k, v in chunks.items()}
        channels = {}
        seeds, ppr, chains = {}, {}, []
        if mode == "local_1hop_no_er":
            channels["local"] = _local(query, chunks.values())
        elif mode in {"naive_dense", "hybrid_no_ppr", "opsgraph_full"}:
            if mode != "naive_dense":
                seeds = _seeds(query, entities)
                seeds.update({k: 1.0 for k in seed_entities if k in entities})
                aliases = {a for key in seeds for a in entities[key].aliases}
                expanded = " ".join([query, *sorted(aliases)])
                channels["bm25"] = OkapiBM25(texts).score(expanded)
            vector = self.embedder.embed(query)
            channels["dense"] = {
                k: math.sumprod(vector, self.embedder.embed(t))
                for k, t in texts.items()
            }
            if mode == "opsgraph_full":
                reasoner = CausalReasoner(edges)
                ppr = reasoner.personalized_pagerank(seeds)
                chains = reasoner.trace_root_causes(seeds)
                graph = Counter()
                for node, mass in ppr.items():
                    if node in entities:
                        for key in entities[node].source_chunk_ids:
                            graph[key] += mass
                for chain in chains:
                    for key in chain.chunk_ids:
                        graph[key] += chain.confidence
                channels["graph"] = graph
        else:
            raise ValueError(f"Unknown retrieval mode {mode}")

        ranks = {}
        for name, scores in channels.items():
            keys = sorted(
                (k for k in scores if scores[k] > 0 and k in chunks),
                key=lambda k: (-scores[k], k),
            )
            for rank, key in enumerate(keys, 1):
                ranks.setdefault(key, {})[name] = rank
        bonus = self.reranker.bonuses(chains)
        hits = []
        for key, positions in ranks.items():
            rrf = sum(1 / (60 + r) for r in positions.values())
            hits.append(DiagnosisHit(chunks[key], rrf + bonus.get(key, 0), positions))
        hits.sort(key=lambda hit: (-hit.score, hit.chunk.chunk_id))
        return DiagnosisReport(query, mode, hits[:top_k], chains, ppr, seeds)
