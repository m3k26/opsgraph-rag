"""Workspace-scoped SQLite snapshots and upstream causal inference."""

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from math import isfinite

from .extractor import OpsExtractor
from .models import CausalChain, CausalEdge, OpsChunk, OpsDocument, OpsEntity


class SQLiteCausalGraphStore:
    def __init__(self, path: str = ":memory:", workspace: str = "default") -> None:
        self.workspace = workspace
        self.db = sqlite3.connect(path)
        self.db.execute("""CREATE TABLE IF NOT EXISTS opsgraph (
            workspace TEXT, kind TEXT, id TEXT, payload TEXT NOT NULL,
            PRIMARY KEY (workspace, kind, id))""")

    def close(self) -> None:
        self.db.close()

    def ingest(self, document: OpsDocument) -> None:
        self.upsert(*OpsExtractor().extract(document))

    def upsert(
        self,
        chunks: Iterable[OpsChunk] = (),
        entities: Iterable[OpsEntity] = (),
        edges: Iterable[CausalEdge] = (),
    ) -> None:
        """Add evidence atomically. Reusing a chunk ID requires identical content."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._upsert(chunks, entities, edges)

    def _upsert(self, chunks, entities, edges):
        """Caller holds the write transaction, including any provenance changes."""
        for kind, rows in (
            ("chunk", chunks),
            ("entity", entities),
            ("edge", edges),
        ):
            for item in rows:
                if kind == "chunk":
                    key = item.chunk_id
                elif kind == "entity":
                    key = item.entity_id
                else:
                    key = json.dumps(item.key)
                identity = self.workspace, kind, key
                old = self.db.execute(
                    "SELECT payload FROM opsgraph WHERE workspace=? AND kind=? AND id=?",
                    identity,
                ).fetchone()
                if old:
                    data = json.loads(old[0])
                    if kind == "entity":
                        merged = OpsEntity(**data)
                        merged.merge(item)
                        item = merged
                    elif kind == "edge":
                        item = CausalEdge(**data).merge(item)
                    elif data != json.loads(json.dumps(asdict(item))):
                        raise ValueError(f"Conflicting chunk {key}")
                self.db.execute(
                    "INSERT OR REPLACE INTO opsgraph VALUES (?,?,?,?)",
                    (*identity, json.dumps(asdict(item), default=sorted)),
                )

    def snapshot(
        self,
    ) -> tuple[dict[str, OpsChunk], dict[str, OpsEntity], list[CausalEdge]]:
        chunks, entities, edges = {}, {}, []
        for kind, key, payload in self.db.execute(
            "SELECT kind,id,payload FROM opsgraph WHERE workspace=? ORDER BY kind,id",
            (self.workspace,),
        ):
            data = json.loads(payload)
            if kind == "chunk":
                data["raw_edges"] = list(map(tuple, data["raw_edges"]))
                chunks[key] = OpsChunk(**data)
            elif kind == "entity":
                entities[key] = OpsEntity(**data)
            else:
                edges.append(CausalEdge(**data))
        return chunks, entities, edges


def _distribution(seeds: Mapping[str, float] | Iterable[str]) -> dict[str, float]:
    if isinstance(seeds, str):
        seeds = [seeds]
    weights = seeds if isinstance(seeds, Mapping) else dict.fromkeys(seeds, 1.0)
    if any(not isfinite(v) or v < 0 for v in weights.values()):
        raise ValueError("Invalid seed confidence")
    total = sum(weights.values())
    return {k: v / total for k, v in weights.items() if v}


class CausalReasoner:
    """A stable graph snapshot. Construct a fresh reasoner after ingestion."""

    def __init__(self, graph: SQLiteCausalGraphStore | Iterable[CausalEdge]) -> None:
        edges = (
            graph.snapshot()[2] if isinstance(graph, SQLiteCausalGraphStore) else graph
        )
        self.upstream = defaultdict(list)
        factors = dict(
            CAUSED_BY=1,
            TRIGGERS=1,
            EMITS_ERROR=0.85,
            DEPENDS_ON=0.75,
            MITIGATED_BY=0.35,
        )
        for edge in edges:
            a, rel, b = edge.key
            if rel in {"TRIGGERS", "EMITS_ERROR"}:
                a, b = b, a
            if edge.weight:
                self.upstream[a].append((b, edge, edge.weight * factors[rel]))

    def personalized_pagerank(
        self,
        seeds: Mapping[str, float] | Iterable[str],
        alpha: float = 0.85,
        max_iter: int = 40,
        tol: float = 1e-6,
    ) -> dict[str, float]:
        """Keep dangling mass at terminal causes and actions until teleport."""
        if not 0 <= alpha < 1:
            raise ValueError("alpha must be in [0, 1)")
        teleport = _distribution(seeds)
        scores = teleport.copy()
        for _ in range(max_iter):
            updated = defaultdict(
                float, {k: (1 - alpha) * v for k, v in teleport.items()}
            )
            for node, mass in scores.items():
                links = self.upstream.get(node, ())
                # Retain evidence at a cause even when an action is attached.
                hold = sum(w for _, e, w in links if e.relation == "MITIGATED_BY") * 4
                total = sum(w for _, _, w in links) + hold
                if not total:
                    updated[node] += alpha * mass
                    continue
                updated[node] += alpha * mass * hold / total
                for target, _, weight in links:
                    updated[target] += alpha * mass * weight / total
            delta = sum(
                abs(updated.get(k, 0) - scores.get(k, 0))
                for k in updated.keys() | scores.keys()
            )
            scores = dict(updated)
            if delta < tol:
                break
        return scores

    def trace_root_causes(
        self,
        seeds: Mapping[str, float] | Iterable[str],
        max_hops: int = 5,
        beam_width: int = 8,
    ) -> list[CausalChain]:
        def best(paths: list[CausalChain]) -> list[CausalChain]:
            return sorted(paths, key=lambda p: (-p.confidence, p.nodes))[:beam_width]

        beam = best([CausalChain([n], [], p) for n, p in _distribution(seeds).items()])
        finished = []
        for depth in range(max_hops + 1):
            candidates = []
            for path in beam:
                links = self.upstream.get(path.nodes[-1], ())
                possible = [(n, e, w) for n, e, w in links if n not in path.nodes]
                causes = [
                    (n, e, w) for n, e, w in possible if e.relation != "MITIGATED_BY"
                ]
                actions = [
                    (n, e, w) for n, e, w in possible if e.relation == "MITIGATED_BY"
                ]
                # A symptom can have both an immediate remedy and an upstream cause.
                choices = actions + (causes if depth < max_hops else [])
                if path.edges and not links:
                    finished.append(path)
                total = sum(w for _, _, w in choices)
                for node, edge, weight in choices:
                    output = finished if edge.relation == "MITIGATED_BY" else candidates
                    output.append(
                        CausalChain(
                            path.nodes + [node],
                            path.edges + [edge],
                            path.confidence * weight / total,
                        )
                    )
            beam = best(candidates)
            if not beam:
                break
        return best(finished)
