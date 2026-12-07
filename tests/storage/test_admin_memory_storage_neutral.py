from __future__ import annotations



from apive.models import MemorySourceRef


class RelationFreeReader:
    """The Source and relation reads of a store whose Memories have no relations."""

    source_refs: dict[str, tuple[MemorySourceRef, ...]] = {}

    async def get_memory_source_refs_many(self, memory_ids, scope):
        return {memory_id: self.source_refs.get(memory_id, ()) for memory_id in memory_ids}

    async def list_memory_relations(self, memory_ids, scope):
        return {}

    async def list_memories_by_ids(self, memory_ids):
        return []


