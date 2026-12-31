"""Transactional workspace-local OpsGraph lifecycle and diagnosis."""

import json
import math
import sqlite3
import time
from datetime import datetime, timezone
from hashlib import sha256

from .causal_graph import SQLiteCausalGraphStore
from .extractor import OpsExtractor
from .hybrid_retriever import TriModalHybridRetriever
from .log_correlator import AlertCorrelator
from .models import CausalEdge, OpsDocument, OpsEntity


class AnchorIntegrityError(ValueError):
    """The durable document inventory and graph no longer agree."""


def _anchors(chunks, entities, edges):
    refs = {c.chunk_id: {"entities": [], "edges": []} for c in chunks}
    for entity in entities:
        for key in entity.source_chunk_ids:
            refs[key]["entities"].append(entity.entity_id)
    for edge in edges:
        for key in edge.source_chunk_ids:
            refs[key]["edges"].append(edge.key)
    for ref in refs.values():
        ref["entities"].sort()
        ref["edges"].sort()
    return refs


def _timestamp(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.timestamp()
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("Invalid incident_timestamp")
    return value


class OpsGraphEngine:
    def __init__(self, path=":memory:", workspace="default", *, decay_lambda=0.01):
        if not isinstance(workspace, str):
            raise ValueError("Workspace must be a string")
        if not math.isfinite(decay_lambda) or decay_lambda < 0:
            raise ValueError("Invalid decay rate")
        self.store = SQLiteCausalGraphStore(path, workspace)
        self.workspace = workspace
        self.db = self.store.db
        self.decay_lambda = decay_lambda
        self.db.execute("""CREATE TABLE IF NOT EXISTS ops_documents(
            workspace TEXT, doc_id TEXT, content_hash TEXT, incident_timestamp REAL,
            status TEXT, anchor_hash TEXT, PRIMARY KEY(workspace,doc_id),
            UNIQUE(workspace,content_hash))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS ops_anchors(
            workspace TEXT, doc_id TEXT, payload TEXT NOT NULL,
            PRIMARY KEY(workspace,doc_id))""")

    def close(self):
        self.store.close()

    def _documents(self):
        return {
            key: (digest, stamp, status, checksum)
            for key, digest, stamp, status, checksum in self.db.execute(
                "SELECT doc_id,content_hash,incident_timestamp,status,anchor_hash FROM ops_documents WHERE workspace=?",
                (self.workspace,),
            )
        }

    def _verified(self, docs):
        """Check both directions before allowing even a partial purge."""
        try:
            chunks, entities, edges = self.store.snapshot()
            refs = _anchors(chunks.values(), entities.values(), edges)
            anchors = {}
            for doc_id, payload in self.db.execute(
                "SELECT doc_id,payload FROM ops_anchors WHERE workspace=?",
                (self.workspace,),
            ):
                if sha256(payload.encode()).hexdigest() != docs[doc_id][3]:
                    raise AnchorIntegrityError("Anchor checksum mismatch")
                anchors[doc_id] = json.loads(payload)
            actual = {key: {} for key in docs}
            for key, chunk in chunks.items():
                actual[chunk.doc_id][key] = refs[key]
            if set(anchors) != set(docs) or any(
                json.dumps(actual[k], sort_keys=True)
                != json.dumps(anchors[k]["refs"], sort_keys=True)
                for k in docs
            ):
                raise AnchorIntegrityError("Missing or inconsistent provenance anchors")
            for entity in entities.values():
                if not entity.doc_ids or entity.doc_ids != {
                    chunks[k].doc_id for k in entity.source_chunk_ids
                }:
                    raise AnchorIntegrityError("Invalid entity ownership")
            return anchors, entities, {e.key: e for e in edges}
        except AnchorIntegrityError:
            raise
        except sqlite3.OperationalError as exc:
            if "no such table: ops_anchors" not in str(exc):
                raise
            raise AnchorIntegrityError("Missing provenance table") from exc
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise AnchorIntegrityError("Corrupt provenance") from exc

    def _purge(self, doc_id, verified):
        anchors, entities, edges = verified
        refs = anchors[doc_id]["refs"]
        removed = set(refs)

        def drop(kind, key):
            self.db.execute(
                "DELETE FROM opsgraph WHERE workspace=? AND kind=? AND id=?",
                (self.workspace, kind, key),
            )

        surviving_edges = []
        for key in {tuple(e) for ref in refs.values() for e in ref["edges"]}:
            edge = edges[key]
            drop("edge", json.dumps(key))
            if sources := edge.source_chunk_ids - removed:
                surviving_edges.append(CausalEdge(*key, sources))
        surviving_entities = []
        for key in {k for ref in refs.values() for k in ref["entities"]}:
            entity = entities[key]
            drop("entity", key)
            owners = entity.doc_ids - {doc_id}
            if owners:
                aliases = set().union(*(anchors[d]["aliases"][key] for d in owners))
                surviving_entities.append(
                    OpsEntity(
                        key,
                        min(aliases),
                        entity.entity_type,
                        aliases,
                        entity.source_chunk_ids - removed,
                        owners,
                    )
                )
        self.store._upsert([], surviving_entities, surviving_edges)
        for key in removed:
            drop("chunk", key)
        identity = self.workspace, doc_id
        self.db.execute(
            "DELETE FROM ops_anchors WHERE workspace=? AND doc_id=?", identity
        )
        self.db.execute(
            "DELETE FROM ops_documents WHERE workspace=? AND doc_id=?", identity
        )

    def delete_document(self, doc_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            docs = self._documents()
            verified = self._verified(docs)
            if doc_id not in docs:
                return False
            self._purge(doc_id, verified)
            return True

    def update_document(self, doc_id, new_content, **metadata):
        return self._write(doc_id, new_content, require_existing=True, **metadata)

    def ingest_document(self, doc_id, content=None, **metadata):
        if isinstance(doc_id, OpsDocument):
            doc = doc_id
            metadata.setdefault("incident_timestamp", doc.incident_timestamp)
            metadata.setdefault("status", doc.status)
            metadata.setdefault("title", doc.title)
            metadata.setdefault("doc_type", doc.doc_type)
            doc_id, content = doc.doc_id, doc.content
        return self._write(doc_id, content, **metadata)

    def _write(
        self,
        doc_id,
        content,
        *,
        status=None,
        incident_timestamp=None,
        title="",
        doc_type="markdown",
        require_existing=False,
    ):
        if (
            not isinstance(doc_id, str)
            or not doc_id.strip()
            or doc_id != doc_id.strip()
            or "<SEP>" in doc_id
        ):
            raise ValueError("Invalid document ID")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Missing content")
        digest = sha256(content.encode()).hexdigest()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            docs = self._documents()
            verified = self._verified(docs)
            old = docs.get(doc_id)
            if require_existing and not old:
                raise KeyError(doc_id)
            if status is None:
                status = old[2] if old else "active"
            if status not in ("active", "deprecated"):
                raise ValueError("Invalid status")
            stamp = (
                old[1]
                if old and incident_timestamp is None
                else _timestamp(incident_timestamp)
            )
            for owner, row in docs.items():
                if row[0] != digest:
                    continue
                if owner != doc_id and old:
                    raise ValueError("Content already belongs to another document")
                if owner == doc_id and (stamp, status) != row[1:3]:
                    self.db.execute(
                        "UPDATE ops_documents SET incident_timestamp=?,status=? WHERE workspace=? AND doc_id=?",
                        (stamp, status, self.workspace, doc_id),
                    )
                return owner
            chunks, entities, edges = OpsExtractor().extract(
                OpsDocument(doc_id, content, title, doc_type)
            )
            if not chunks:
                raise ValueError("No indexable content")
            payload = json.dumps(
                {
                    "refs": _anchors(chunks, entities, edges),
                    "aliases": {e.entity_id: sorted(e.aliases) for e in entities},
                }
            )
            if old:
                self._purge(doc_id, verified)
            self.db.execute(
                "INSERT INTO ops_documents VALUES(?,?,?,?,?,?)",
                (
                    self.workspace,
                    doc_id,
                    digest,
                    stamp,
                    status,
                    sha256(payload.encode()).hexdigest(),
                ),
            )
            self.db.execute(
                "INSERT INTO ops_anchors VALUES(?,?,?)",
                (self.workspace, doc_id, payload),
            )
            self.store._upsert(chunks, entities, edges)
            return doc_id

    def stats(self):
        with self.db:
            self.db.execute("BEGIN")
            chunks, nodes, edges = self.store.snapshot()
            return dict(
                documents=len(self._documents()),
                chunks=len(chunks),
                entities=len(nodes),
                edges=len(edges),
            )

    def diagnose(self, query, top_k=5, mode="opsgraph_full"):
        if not isinstance(mode, str):
            raise ValueError("Invalid retrieval mode")
        if not isinstance(top_k, int) or top_k < 1:
            raise ValueError("top_k must be positive")
        signal = AlertCorrelator().correlate(query)
        with self.db:
            self.db.execute("BEGIN")
            docs = self._documents()
            chunks, nodes, edges = self.store.snapshot()
            if any(c.doc_id not in docs for c in chunks.values()):
                raise AnchorIntegrityError("Missing document inventory")
        if isinstance(query, str) and query in nodes:
            signal.seed_entities = [query]
            signal.normalized_query = nodes[query].name
        now = time.time()
        active = {k for k, c in chunks.items() if docs[c.doc_id][2] == "active"}

        def evidence_weight(key):
            stamp = docs[chunks[key].doc_id][1]
            return (1.0 if key in active else 0.1) * (
                math.exp(-self.decay_lambda * max(0, now - stamp) / 86400)
                if stamp is not None
                else 1
            )

        retriever = TriModalHybridRetriever(self.store)

        def retrieve(ids):
            subset = {k: chunks[k] for k in sorted(ids)}
            graph = [
                CausalEdge(*e.key, s) for e in edges if (s := e.source_chunk_ids & ids)
            ]
            entities = {k: e for k, e in nodes.items() if e.source_chunk_ids & ids}
            return retriever.retrieve(
                signal.normalized_query,
                mode,
                len(subset),
                seed_entities=signal.seed_entities,
                snapshot=(subset, entities, graph),
            )

        report = retrieve(active)
        if active != chunks.keys() and not any(c.mitigation for c in report.chains):
            fallback = retrieve(chunks.keys())
            if (
                any(c.mitigation for c in fallback.chains)
                or (not report.seeds and fallback.seeds)
                or (not report.hits and fallback.hits)
            ):
                report = fallback
                report.warnings.append(
                    "Only deprecated guidance matched. Verify before use."
                )
        for hit in report.hits:
            hit.score *= evidence_weight(hit.chunk.chunk_id)
        report.hits.sort(key=lambda hit: -hit.score)
        report.hits = report.hits[:top_k]
        for chain in report.chains:
            chain.confidence *= min(
                max(map(evidence_weight, e.source_chunk_ids)) for e in chain.edges
            )
        report.chains.sort(key=lambda c: -c.confidence)
        report.root_causes = list(dict.fromkeys(c.root_cause for c in report.chains))
        report.recommendations = list(
            dict.fromkeys(
                nodes[c.mitigation].name for c in report.chains if c.mitigation
            )
        )
        return report


IncrementalOpsEngine = OpsGraphEngine
