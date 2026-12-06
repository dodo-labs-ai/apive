"""The searchable Memories of one SQLite database, as a corpus of the vector index.

The composition root registers this corpus with ``VectorIndexes`` where the
edition has Memories (OSS ADR 0062): a rebuild then embeds every searchable
Memory from its relational row, as the Memory vector work does.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from apive.storage.memory_records.lifecycle_plan import LifecycleVectorOperation
from apive.models import Memory
from apive.memory.store import canonical_memory_embedding_text, memory_vector_projection
from apive.retrieval.vector_indexes import VectorItem
from apive.storage.adapters.sqlite import SqliteRelationalStore
from apive.vector_corpora import MEMORY_CORPUS

if TYPE_CHECKING:
    from apive.storage.database import Database

__all__ = ["MemoryVectorCorpus"]


class MemoryVectorCorpus:
    """Every searchable Memory, embedded from its canonical embedding text."""

    name = MEMORY_CORPUS

    def __init__(self, db: "Database") -> None:
        self._db = db
        self._relational = SqliteRelationalStore(db)

    async def count(self) -> int:
        return await self._db.count_searchable_memories()

    async def list_ids(self, *, after: str, limit: int) -> list[str]:
        return await self._db.list_searchable_memory_ids(after=after, limit=limit)

    async def vector_items(self, ids: Sequence[str]) -> list[VectorItem]:
        items: list[VectorItem] = []
        for memory_id in ids:
            operation, text, metadata = await memory_vector_projection(
                self._relational, memory_id, self._embedding_text,
            )
            if operation != LifecycleVectorOperation.UPSERT.value:
                continue
            assert text is not None and metadata is not None
            items.append(VectorItem(id=memory_id, text=text, metadata=metadata))
        return items

    async def _embedding_text(self, memory: Memory) -> str:
        return await canonical_memory_embedding_text(self._db, memory)

    async def awaits_rebuild(self) -> bool:
        """Whether Memories were kept without vectors while no embedding model was configured.

        No vector work embeds them, so the first index is built by a rebuild.
        """
        return await self._db.count_memories_kept_without_vectors() > 0
