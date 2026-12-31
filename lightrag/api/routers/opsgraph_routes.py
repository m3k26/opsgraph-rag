"""Optional FastAPI integration. Each worker opens its own SQLite connection."""

from contextlib import contextmanager
from pathlib import Path

from lightrag.opsgraph.bridge import LightRAGCustomKGBridge
from lightrag.opsgraph.incremental_index import AnchorIntegrityError, OpsGraphEngine


def create_opsgraph_routes(rag=None, api_key=None, working_dir=None):
    from fastapi import APIRouter, Body, Depends, HTTPException
    from ..utils_api import get_combined_auth_dependency

    router = APIRouter(
        prefix="/opsgraph",
        tags=["OpsGraph"],
        dependencies=[Depends(get_combined_auth_dependency(api_key))],
    )
    workspace = getattr(rag, "workspace", "default")
    directory = Path(working_dir or getattr(rag, "working_dir", "./rag_storage"))
    directory.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def engine():
        instance = OpsGraphEngine(directory / "opsgraph.sqlite3", workspace)
        try:
            yield instance
        except AnchorIntegrityError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        finally:
            instance.close()

    @router.get("/health")
    def health():
        return {"status": "ok", "workspace": workspace}

    @router.get("/stats")
    def stats():
        with engine() as index:
            return index.stats()

    @router.post("/documents")
    def ingest(payload: dict):
        metadata = {
            k: payload[k]
            for k in ("incident_timestamp", "status", "title", "doc_type")
            if k in payload
        }
        with engine() as index:
            return {
                "doc_id": index.ingest_document(
                    payload.get("doc_id"), payload.get("content"), **metadata
                )
            }

    @router.delete("/documents/{doc_id}")
    def delete(doc_id: str):
        with engine() as index:
            if not index.delete_document(doc_id):
                raise HTTPException(404, "Unknown document")
            return {"deleted": doc_id}

    @router.post("/diagnose")
    def diagnose(payload: dict | str | list = Body(...)):
        if not isinstance(payload, dict):
            payload = {"query": payload}
        query = payload.get(
            "query", payload.get("raw_log", payload.get("alert", payload))
        )
        with engine() as index:
            return index.diagnose(
                query, payload.get("top_k", 5), payload.get("mode", "opsgraph_full")
            )

    @router.get("/subgraph")
    def subgraph(seed: str = "", hops: int = 2):
        with engine() as index:
            _, nodes, edges = index.store.snapshot()
            ids = set(nodes)
            if seed:
                ids = (
                    {seed}
                    if seed in nodes
                    else nodes.keys() & index.diagnose(seed).seeds.keys()
                )
                for _ in range(hops):
                    expanded = {
                        k
                        for e in edges
                        if e.source in ids or e.target in ids
                        for k in (e.source, e.target)
                    }
                    if expanded <= ids:
                        break
                    ids.update(expanded)
            return {
                "nodes": [nodes[k] for k in sorted(ids)],
                "edges": [e for e in edges if e.source in ids and e.target in ids],
            }

    @router.post("/sync-custom-kg")
    async def sync():
        """Upsert the workspace snapshot. Joined chunk aliases resolve before
        validating the distinct-source weight floor. Local deletions do not
        remove previously exported objects from LightRAG.
        """
        if rag is None:
            raise HTTPException(503, "No LightRAG instance attached")
        with engine() as index:
            await LightRAGCustomKGBridge(index).push_to_lightrag(rag, workspace)
        return {"status": "synced"}

    return router
