"""Deliver Source Passage vectors: drain the passage vector outbox into the passage collection.

Every write that changes what a passage's vector is made from, or what a
vector query filters it on, queues the passage in ``passage_vector_outbox``.
The drain reads the current relational state of each queued passage, not
what the write queued, and makes the passage's vector match it:

- a passage that is no longer stored has its vector deleted;
- a passage whose embedding text is the one its vector was made from keeps
  that vector, and only its metadata is rewritten;
- any other passage is embedded, one text per call, and its vector written.

The work of a passage that a write queues again while the drain works on it
stays pending, so the next slice delivers the newer state. While no index can
take the embedding model's vectors, the work waits without an attempt counted
against it, as the Memory vector work does.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from memforge.llm.embedding import EmbeddingIndexMismatch, EmbeddingRuntime, embed_documents_for_index
from memforge.retrieval.vector_metadata import embedding_text_hash
from memforge.storage.adapters.sqlite.passages import PassageVectorItem, SqlitePassageStore
from memforge.vector_index_errors import NoVectorIndex

if TYPE_CHECKING:
    from memforge.storage.adapters.protocols import VectorStore
    from memforge.storage.database import Database

logger = logging.getLogger(__name__)

__all__ = [
    "PASSAGE_VECTOR_BATCH_SIZE",
    "PASSAGE_VECTOR_MAX_ATTEMPTS",
    "PassageVectorDelivery",
    "PassageVectorDeliveryResult",
    "passage_vector_metadata",
]

PASSAGE_VECTOR_BATCH_SIZE = 100
PASSAGE_VECTOR_MAX_ATTEMPTS = 5
_RETRY_BASE_SECONDS = 5
_RETRY_MAX_SECONDS = 300


def passage_vector_metadata(item: PassageVectorItem) -> dict[str, str]:
    """The metadata a passage's vector carries: what a query filters on, and the hash of its embedding text."""
    return {**item.metadata, "embedding_text_hash": embedding_text_hash(item.text)}


@dataclass(frozen=True)
class PassageVectorDeliveryResult:
    """What one slice of passage vector work did."""

    attempted_tasks: int = 0
    delivered_tasks: int = 0
    failed_tasks: int = 0
    # The type names of the errors met, the index's refusal included.
    error_types: tuple[str, ...] = ()


class PassageVectorDelivery:
    """Deliver the due passage vector work, a bounded slice at a time."""

    def __init__(
        self,
        db: "Database",
        passages: SqlitePassageStore,
        vector: "VectorStore",
        embedding: EmbeddingRuntime,
    ) -> None:
        self._db = db
        self._passages = passages
        self._vector = vector
        self._embedding = embedding

    async def deliver_once(self) -> PassageVectorDeliveryResult:
        """Deliver up to ``PASSAGE_VECTOR_BATCH_SIZE`` passages' due vector work."""
        tasks = await self._passages.ready_vector_tasks(
            limit=PASSAGE_VECTOR_BATCH_SIZE,
            max_attempts=PASSAGE_VECTOR_MAX_ATTEMPTS,
        )
        if not tasks:
            return PassageVectorDeliveryResult()
        read_at = self._passages.read_time()
        items = {item.passage_id: item for item in await self._passages.vector_items([t.passage_id for t in tasks])}
        delivered: list[str] = []
        failed = 0
        error_types: list[str] = []
        for task in tasks:
            try:
                await self._deliver(task.passage_id, items.get(task.passage_id))
            except (EmbeddingIndexMismatch, NoVectorIndex) as exc:
                # No index can take this model's vectors until one is rebuilt.
                # The rest of the slice waits, with no attempt counted.
                error_types.append(type(exc).__name__)
                break
            except Exception as exc:
                failed += 1
                error_types.append(type(exc).__name__)
                logger.warning(
                    "Passage vector work failed passage=%s error_type=%s",
                    task.passage_id,
                    type(exc).__name__,
                )
                retry_delay = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * 2 ** task.attempts)
                await self._db.fail_passage_vector_task(
                    task.passage_id,
                    error=str(exc),
                    next_attempt_at=(datetime.now(timezone.utc) + timedelta(seconds=retry_delay)).isoformat(),
                    read_at=read_at,
                )
            else:
                delivered.append(task.passage_id)
        if delivered:
            await self._db.complete_passage_vector_tasks(delivered, read_at=read_at)
        return PassageVectorDeliveryResult(
            attempted_tasks=len(delivered) + failed,
            delivered_tasks=len(delivered),
            failed_tasks=failed,
            error_types=tuple(dict.fromkeys(error_types)),
        )

    async def _deliver(self, passage_id: str, item: PassageVectorItem | None) -> None:
        if item is None:
            await self._vector.delete([passage_id])
            return
        metadata = passage_vector_metadata(item)
        stored = await self._vector.get_record(passage_id)
        embedding = _stored_embedding(stored, metadata["embedding_text_hash"])
        if embedding is None:
            embedding = (await embed_documents_for_index(self._embedding, self._vector, [item.text]))[0]
        await self._vector.upsert([passage_id], [embedding], [metadata])


def _stored_embedding(stored: dict[str, Any] | None, text_hash: str) -> Any | None:
    """The stored vector when it was made from the text hashed as ``text_hash``."""
    if stored is None or stored.get("embedding") is None:
        return None
    if (stored.get("metadata") or {}).get("embedding_text_hash") != text_hash:
        return None
    return stored["embedding"]
