"""The Memory module's background work: lifecycle and Review vector delivery, and Relation discovery."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from apive.llm.embedding import EmbeddingIndexMismatch
from apive.memory.relation_discovery import (
    DEFAULT_RELATION_DISCOVERY_BUDGET,
    rerun_relation_discovery_failed_by_another_release,
)
from apive.memory.store import LIFECYCLE_VECTOR_DELIVERY_MAX_ATTEMPTS
from apive.module_work import ModuleWorker, SliceResult

if TYPE_CHECKING:
    from apive.runtime import SyncRuntime

logger = logging.getLogger(__name__)

__all__ = [
    "LifecycleVectorDeliveryWorker",
    "RelationDiscoveryWorker",
    "ReviewVectorDeliveryWorker",
    "memory_workers",
]


def _stale(result: Any) -> bool:
    return EmbeddingIndexMismatch.__name__ in result.error_types


class LifecycleVectorDeliveryWorker:
    """Delivers the vector work that committed Lifecycle Plans left in their durable outbox."""

    name = "lifecycle vector"

    async def has_ready_work(self, db: Any) -> bool:
        return bool(
            await db.list_ready_lifecycle_vector_tasks(limit=1, max_attempts=LIFECYCLE_VECTOR_DELIVERY_MAX_ATTEMPTS)
        )

    async def process_slice(self, runtime: SyncRuntime, *, worker_id: str) -> SliceResult:
        result = await runtime.memory_store.attempt_lifecycle_vector_delivery()
        if result.attempted_tasks:
            logger.info(
                "Lifecycle vector slice attempted=%d delivered=%d failed=%d pending=%s",
                result.attempted_tasks,
                result.delivered_tasks,
                result.failed_tasks,
                result.pending,
            )
        return SliceResult(attempted=bool(result.attempted_tasks), runtime_stale=_stale(result))


class ReviewVectorDeliveryWorker:
    """Delivers the vector work that Review decisions left in their durable outbox."""

    name = "Review vector"

    async def has_ready_work(self, db: Any) -> bool:
        return bool(
            await db.list_ready_review_vector_tasks(limit=1, max_attempts=LIFECYCLE_VECTOR_DELIVERY_MAX_ATTEMPTS)
        )

    async def process_slice(self, runtime: SyncRuntime, *, worker_id: str) -> SliceResult:
        result = await runtime.memory_store.attempt_review_vector_delivery()
        if result.attempted_tasks:
            logger.info(
                "Review vector slice attempted=%d delivered=%d failed=%d pending=%s",
                result.attempted_tasks,
                result.delivered_tasks,
                result.failed_tasks,
                result.pending,
            )
        return SliceResult(attempted=bool(result.attempted_tasks), runtime_stale=_stale(result))


class RelationDiscoveryWorker:
    """Judges the Relations between committed Memories that their discovery work queued.

    The first check of each worker re-runs, once, the work an earlier release
    exhausted, so a fix in this release reaches it without an operator.
    """

    name = "Relation discovery"

    def __init__(self) -> None:
        self._earlier_release_rerun = False

    async def has_ready_work(self, db: Any) -> bool:
        if not self._earlier_release_rerun:
            self._earlier_release_rerun = True
            try:
                await rerun_relation_discovery_failed_by_another_release(db)
            except Exception:
                logger.exception("Could not re-run the relation discovery work an earlier release exhausted")
        return bool(
            await db.has_ready_relation_discovery_work(max_attempts=DEFAULT_RELATION_DISCOVERY_BUDGET.max_attempts)
        )

    async def process_slice(self, runtime: SyncRuntime, *, worker_id: str) -> SliceResult:
        processor = runtime.relation_discovery
        if processor is None:
            return SliceResult(attempted=False)
        result = await processor.process_slice(worker_id=f"{worker_id}:relation")
        if result.attempted_work:
            logger.info(
                "Relation discovery slice attempted=%d completed=%d failed=%d "
                "obsolete=%d pairs=%d llm_calls=%d elapsed_ms=%d exhausted_total=%d",
                result.attempted_work,
                result.completed_work,
                result.failed_work,
                result.obsolete_work,
                result.checked_candidate_pairs,
                result.llm_calls,
                result.elapsed_ms,
                result.exhausted_work,
            )
        return SliceResult(attempted=bool(result.attempted_work))


def memory_workers() -> tuple[ModuleWorker, ...]:
    """The Memory module's background work, in the order the worker runs it."""

    return (LifecycleVectorDeliveryWorker(), ReviewVectorDeliveryWorker(), RelationDiscoveryWorker())
