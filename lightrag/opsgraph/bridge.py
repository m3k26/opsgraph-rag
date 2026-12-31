"""Export an OpsGraph snapshot. Sync is an upsert and never deletes core data."""


class LightRAGCustomKGBridge:
    def __init__(self, source):
        self.store = getattr(source, "store", source)

    def export_to_custom_kg(self, workspace=None):
        if workspace is not None and workspace != self.store.workspace:
            raise ValueError("Workspace mismatch")
        chunks, nodes, edges = self.store.snapshot()
        return {
            "chunks": [
                dict(
                    content=c.text,
                    source_id=k,
                    chunk_order_index=index,
                )
                for index, (k, c) in enumerate(chunks.items())
            ],
            "entities": [
                dict(
                    entity_name=k,
                    entity_type=n.entity_type,
                    description=", ".join(sorted(n.aliases)),
                    source_id="<SEP>".join(sorted(n.source_chunk_ids)),
                )
                for k, n in nodes.items()
            ],
            "relationships": [
                dict(
                    src_id=e.source,
                    tgt_id=e.target,
                    description=" ".join(e.key),
                    keywords=e.relation,
                    source_id="<SEP>".join(sorted(e.source_chunk_ids)),
                    weight=max(e.weight, len(e.source_chunk_ids)),
                )
                for e in edges
            ],
        }

    async def push_to_lightrag(self, rag_instance, workspace=None):
        target = getattr(rag_instance, "workspace", None)
        if isinstance(target, str) and target != self.store.workspace:
            raise ValueError("Workspace mismatch")
        return await rag_instance.ainsert_custom_kg(self.export_to_custom_kg(workspace))
