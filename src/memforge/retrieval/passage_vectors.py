"""Deliver Source Passage vectors: drain the passage vector outbox into the passage collection.

Every write that changes what a passage's vector is made from, or what a
vector query filters it on, queues the passage in ``passage_vector_outbox``.
The drain reads the current relational state of each queued passage, not
what the write queued, and makes the passage's vector match it:

- a passage that is no longer stored has its vector deleted;
- a passage whose embedding text is the one its vector was made from keeps
  that vector, and only its metadata is rewritten;
- any other passage is embedded and its vector written.

A slice embeds the texts of all its passages in one background Embedding
Runtime call, which sends them as parallel requests under the endpoint's
adaptive in-flight limit, and writes their vectors together. A failure
then falls in one of three kinds:

- one text can cause it, such as the provider refusing an input, or the
  slice's deadline, which fewer texts at a time may meet: the slice is
  delivered again one passage at a time, so each passage fails only its own
  work;
- the endpoint takes no request now: it is unreachable, throttling, or
  refuses the credential or the model. The work waits, with no attempt
  counted against it, since no passage is at fault;
- any other failure of the provider, such as a server error, fails the
  slice's work as a whole, with no request per passage.

Met while delivering one passage at a time, a failure of either of the last
two kinds ends the slice the same way for the passages left. A single
passage's deadline counts as the last kind there: one text cannot be split
further.

The work of a passage that a write queues again while the drain works on it
stays pending, so the next slice delivers the newer state. While no index can
take the embedding model's vectors, the work waits without an attempt counted
against it, as the Memory vector work does.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, TypeGuard

from memforge.llm.embedding import (
    EmbeddingDeadlineExceeded,
    EmbeddingError,
    EmbeddingIndexMismatch,
    EmbeddingProviderError,
    EmbeddingRuntime,
    InvalidEmbeddingResponse,
    embed_documents_for_index,
)
from memforge.retrieval.vector_metadata import embedding_text_hash
from memforge.storage.adapters.protocols import PassageVectorItem, PassageVectorOutbox, PassageVectorTask
from memforge.vector_index_errors import NoVectorIndex

if TYPE_CHECKING:
    from memforge.storage.adapters.protocols import VectorStore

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
# Statuses with which a provider refuses one input: a malformed, too large or
# unprocessable text.
_TEXT_REFUSED_STATUSES = frozenset({400, 413, 422})
# Statuses with which an endpoint takes no request now, whatever its texts:
# the credential or the model is refused, or the endpoint is throttling.
_ENDPOINT_REFUSED_STATUSES = frozenset({401, 403, 404, 429, 503})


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
        outbox: PassageVectorOutbox,
        vector: "VectorStore",
        embedding: EmbeddingRuntime,
    ) -> None:
        self._outbox = outbox
        self._vector = vector
        self._embedding = embedding

    async def deliver_once(self) -> PassageVectorDeliveryResult:
        """Deliver up to ``PASSAGE_VECTOR_BATCH_SIZE`` passages' due vector work."""
        tasks = await self._outbox.ready_vector_tasks(
            limit=PASSAGE_VECTOR_BATCH_SIZE,
            max_attempts=PASSAGE_VECTOR_MAX_ATTEMPTS,
        )
        if not tasks:
            return PassageVectorDeliveryResult()
        read_at = self._outbox.read_time()
        items = {item.passage_id: item for item in await self._outbox.vector_items([t.passage_id for t in tasks])}
        try:
            await self._deliver_together([task.passage_id for task in tasks], items)
        except (EmbeddingIndexMismatch, NoVectorIndex) as exc:
            # No index can take this model's vectors until one is rebuilt.
            # The slice waits, with no attempt counted.
            return PassageVectorDeliveryResult(error_types=(type(exc).__name__,))
        except Exception as exc:
            if _endpoint_takes_no_request(exc):
                logger.warning(
                    "Passage vector slice waits for the embedding endpoint error_type=%s status=%s tasks=%d",
                    type(exc).__name__, exc.status_code, len(tasks),
                )
                return PassageVectorDeliveryResult(error_types=(type(exc).__name__,))
            if _one_text_can_cause(exc) or isinstance(exc, EmbeddingDeadlineExceeded):
                return await self._deliver_each(tasks, items, read_at=read_at)
            logger.warning("Passage vector slice failed error_type=%s tasks=%d", type(exc).__name__, len(tasks))
            for task in tasks:
                await self._fail(task, exc, read_at=read_at)
            return PassageVectorDeliveryResult(
                attempted_tasks=len(tasks), failed_tasks=len(tasks), error_types=(type(exc).__name__,),
            )
        await self._outbox.complete_vector_tasks([task.passage_id for task in tasks], read_at=read_at)
        return PassageVectorDeliveryResult(attempted_tasks=len(tasks), delivered_tasks=len(tasks))

    async def _deliver_together(self, passage_ids: list[str], items: dict[str, PassageVectorItem]) -> None:
        """Bring every passage's vector in step, with one embed call and one write of each kind."""
        removed = [passage_id for passage_id in passage_ids if passage_id not in items]
        kept: list[tuple[str, dict[str, str], Any]] = []
        to_embed: list[tuple[str, PassageVectorItem, dict[str, str]]] = []
        for passage_id in passage_ids:
            item = items.get(passage_id)
            if item is None:
                continue
            metadata = passage_vector_metadata(item)
            stored = _stored_embedding(await self._vector.get_record(passage_id), metadata["embedding_text_hash"])
            if stored is None:
                to_embed.append((passage_id, item, metadata))
            else:
                kept.append((passage_id, metadata, stored))
        embedded = await embed_documents_for_index(
            self._embedding, self._vector, [item.text for _, item, _ in to_embed], background=True,
        ) if to_embed else []
        written = kept + [
            (passage_id, metadata, vector)
            for (passage_id, _, metadata), vector in zip(to_embed, embedded, strict=True)
        ]
        if written:
            await self._vector.upsert(
                [passage_id for passage_id, _, _ in written],
                [vector for _, _, vector in written],
                [metadata for _, metadata, _ in written],
            )
        if removed:
            await self._vector.delete(removed)

    async def _fail(self, task: PassageVectorTask, exc: Exception, *, read_at: str) -> None:
        retry_delay = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * 2 ** task.attempts)
        await self._outbox.fail_vector_task(
            task.passage_id,
            error=str(exc),
            next_attempt_at=(datetime.now(timezone.utc) + timedelta(seconds=retry_delay)).isoformat(),
            read_at=read_at,
        )

    async def _deliver_each(
        self, tasks: list[PassageVectorTask], items: dict[str, PassageVectorItem], *, read_at: str,
    ) -> PassageVectorDeliveryResult:
        """Deliver each passage on its own, failing only the work whose passage fails."""
        delivered: list[str] = []
        failed = 0
        error_types: list[str] = []
        for index, task in enumerate(tasks):
            try:
                await self._deliver_together([task.passage_id], items)
            except (EmbeddingIndexMismatch, NoVectorIndex) as exc:
                error_types.append(type(exc).__name__)
                break
            except Exception as exc:
                error_types.append(type(exc).__name__)
                logger.warning(
                    "Passage vector work failed passage=%s error_type=%s",
                    task.passage_id,
                    type(exc).__name__,
                )
                if _one_text_can_cause(exc):
                    failed += 1
                    await self._fail(task, exc, read_at=read_at)
                    continue
                if _endpoint_takes_no_request(exc):
                    # The passages left wait for the endpoint, as a slice does.
                    break
                # The provider itself failed, for one text too: the passages
                # left would fail alike, so they fail without a request each.
                for left in tasks[index:]:
                    await self._fail(left, exc, read_at=read_at)
                failed += len(tasks) - index
                break
            else:
                delivered.append(task.passage_id)
        if delivered:
            await self._outbox.complete_vector_tasks(delivered, read_at=read_at)
        return PassageVectorDeliveryResult(
            attempted_tasks=len(delivered) + failed,
            delivered_tasks=len(delivered),
            failed_tasks=failed,
            error_types=tuple(dict.fromkeys(error_types)),
        )


def _one_text_can_cause(exc: Exception) -> bool:
    """Whether a failure may come from one passage's text or write, so that the other passages can succeed."""
    if isinstance(exc, EmbeddingProviderError):
        return exc.status_code in _TEXT_REFUSED_STATUSES
    if isinstance(exc, InvalidEmbeddingResponse):
        return True
    # A failure outside the embedding model, such as writing a vector, may be
    # one passage's too; no embedding model at all is none of them.
    return not isinstance(exc, EmbeddingError)


def _endpoint_takes_no_request(exc: Exception) -> TypeGuard[EmbeddingProviderError]:
    """Whether the embedding endpoint refuses every request now, so that no passage is at fault."""
    return isinstance(exc, EmbeddingProviderError) and (
        exc.unreachable or exc.status_code in _ENDPOINT_REFUSED_STATUSES
    )


def _stored_embedding(stored: dict[str, Any] | None, text_hash: str) -> Any | None:
    """The stored vector when it was made from the text hashed as ``text_hash``."""
    if stored is None or stored.get("embedding") is None:
        return None
    if (stored.get("metadata") or {}).get("embedding_text_hash") != text_hash:
        return None
    return stored["embedding"]
