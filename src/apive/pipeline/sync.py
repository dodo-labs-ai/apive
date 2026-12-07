"""Gene Sync Orchestrator — the heart of Apive's data pipeline.

Coordinates the full lifecycle of syncing data from a gene (external source):

    authenticate -> discover -> fetch -> normalize -> store -> project ->
    commit (through the derivation consumer, when there is one) -> detect deletions

What a deployment derives from each projected revision belongs to its
:class:`~apive.pipeline.derivation.DerivationConsumer`; without one, the
projection alone commits the revision.

Concurrency is bounded per Source and by the process-wide document lifecycle
admission, and an asyncio.Lock serializes SQLite writes. Each content item is processed
independently with retry logic and per-item error isolation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import threading
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any

import tiktoken

from apive.evals.agent_evaluation import (
    assessment_sink_for_runtime_sink,
    publish_agent_assessments,
    publish_runtime_events,
)
from apive.genes import gene_exports_pdf, source_rediscovers_documents
from apive.genes.conversation_gene import CollectionAttempt
from apive.genes.recorded import AcquisitionFailed, AcquisitionRecordMismatch
from apive.llm.structured import (
    StructuredLlmMetricsCollector,
    structured_llm_metrics_scope,
)
from apive.llm.structured import failure_retryable as retries_failure
from apive.models import (
    AbsenceCheckSkippedReason,
    ChangelogEntry,
    ContentItem,
    DocumentRecord,
    FailedDoc,
    NormalizedContent,
    RawContent,
    SourceUnitInput,
    SyncState,
    content_hash as compute_content_hash,
    require_attested_content,
)
from apive.pipeline.process_memory import ProcessMemoryReclaimer, SyncProcessMemoryObserver

from apive.pipeline.document_update import (
    DocumentUpdatePlan,
    plan_document_update,
)
from apive.pipeline.source_projection_adapters import (
    DEFAULT_SOURCE_PROJECTION_ADAPTER,
    project_source_unit_tombstone,
)
from apive.pipeline.derivation import (
    DerivationConsumer,
    DerivationDeferred,
    DerivationFailed,
    DocumentDeletion,
    ResumeOutcome,
    StagedRevision,
    SyncRunContext,
    UnitDiagnostics,
    UnitSummary,
    retained_error,
    run_item_failure,
)
from apive.sources.project_binding import resolve_project_key
from apive.sources.projection import (
    ProjectionEnvelope,
    ProjectionRequest,
    ProjectionRunMode,
    ProjectionScopeTransition,
    SourceProjection,
    SourceProjectionAdapter,
    SourceRemoval,
)
from apive.sources.artifacts import (
    StoredSourceArtifact,
    materialize_source_artifacts,
)
from apive.pipeline.collection_family import (
    ExcludedScopeGeneFactory,
    collection_family,
)
from apive.pipeline.stored_document import (
    StoredDocumentUnavailable,
    StoredDocumentUnavailableReason,
    StoredSourceDocument,
    project_stored_input,
    stored_unit_input,
)
from apive.release import current_release
from apive.sources.activity import SourceActivityLease
from apive.sources.item_failures import (
    REMOVAL_STAGE,
    FailedItemRetry,
    RunItemFailure,
    SourceItemFailure,
    with_inherited_rename,
)
from apive.sources.projection_config import (
    canonical_projection_scope,
    canonical_scope_transition,
    source_access_context,
)
from apive.sources.time import SOURCE_UPDATED_AT_KEY, parse_source_time, reported_source_time

if TYPE_CHECKING:
    from apive.evals.agent_evaluation import RuntimeEventTraceSink
    from apive.genes.base import Gene
    from apive.models import ContentItem
    from apive.storage.database import Database
    from apive.storage.document_store import DocumentStore

logger = logging.getLogger(__name__)

__all__ = [
    "DocumentLifecycleAdmission",
    "ExtractionWorkPool",
    "GeneSyncOrchestrator",
    "SourceSyncMode",
    "SyncProcessMemoryObserver",
    "get_process_document_lifecycle_admission",
]



class SourceSyncMode(str, Enum):
    """What one Source sync run reads.

    NORMAL discovers and fetches from the provider, and retries the Documents
    of the Source's failure ledger that its ``FailedItemRetry`` selects.
    REPROCESS processes the Source Units of named Documents with the current
    adapter and compiler: extraction reads every ReadingGroup and every
    Support is read over the whole Unit. It reads each Document's current
    state from the provider when the Source can ask for one Document by id,
    and its stored input otherwise (see
    :mod:`apive.pipeline.stored_document`). A NORMAL run processes each
    Document it retries from the ledger the same way. REPLAY processes every
    item its Gene discovers, as NORMAL processes a discovered item: the
    projection delta decides extraction. Its Gene is a recorded Gene whose
    record holds stored inputs a recoverable migration rewrote to the Gene's
    own form (:mod:`apive.pipeline.package_migration`), so it lists no
    scope and retries no ledger row. REPROCESS and REPLAY never advance the
    sync cursor or infer removals.
    """

    NORMAL = "normal"
    REPROCESS = "reprocess"
    REPLAY = "replay"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExtractionAdmission:
    """Content-free observation of one admitted extraction work item."""

    queue_wait_ms: int
    multimodal: bool
    active_multimodal: int


class ExtractionWorkPool:
    """Work-conserving fair pool for app-wide heavy extraction work."""

    def __init__(self, max_workers: int) -> None:
        self.max_workers = max(1, int(max_workers))
        self._condition = asyncio.Condition()
        self._multimodal_semaphore = asyncio.Semaphore(1)
        self._active_by_source: dict[str, int] = defaultdict(int)
        self._waiting_by_source: dict[str, int] = defaultdict(int)
        self._total_active = 0
        self._active_multimodal = 0

    @asynccontextmanager
    async def slot(self, source_id: str, *, multimodal: bool = False):
        started_at = asyncio.get_running_loop().time()
        multimodal_acquired = False
        multimodal_active = False
        worker_acquired = False
        try:
            if multimodal:
                await self._multimodal_semaphore.acquire()
                multimodal_acquired = True
            await self.acquire(source_id)
            worker_acquired = True
            if multimodal:
                self._active_multimodal += 1
                multimodal_active = True
            yield ExtractionAdmission(
                queue_wait_ms=max(
                    0,
                    round((asyncio.get_running_loop().time() - started_at) * 1000),
                ),
                multimodal=multimodal,
                active_multimodal=self._active_multimodal,
            )
        finally:
            if worker_acquired:
                await self.release(source_id)
            if multimodal_active:
                self._active_multimodal -= 1
            if multimodal_acquired:
                self._multimodal_semaphore.release()

    async def acquire(self, source_id: str) -> None:
        async with self._condition:
            self._waiting_by_source[source_id] += 1
            try:
                while not self._can_acquire(source_id):
                    await self._condition.wait()
                self._waiting_by_source[source_id] -= 1
                if self._waiting_by_source[source_id] <= 0:
                    self._waiting_by_source.pop(source_id, None)
                self._active_by_source[source_id] += 1
                self._total_active += 1
            except BaseException:
                self._waiting_by_source[source_id] -= 1
                if self._waiting_by_source[source_id] <= 0:
                    self._waiting_by_source.pop(source_id, None)
                self._condition.notify_all()
                raise

    async def release(self, source_id: str) -> None:
        async with self._condition:
            if self._active_by_source[source_id] <= 0:
                raise RuntimeError(f"Extraction work slot was not held by {source_id}")
            self._active_by_source[source_id] -= 1
            if self._active_by_source[source_id] <= 0:
                self._active_by_source.pop(source_id, None)
            self._total_active -= 1
            self._condition.notify_all()

    def _can_acquire(self, source_id: str) -> bool:
        if self._total_active >= self.max_workers:
            return False

        source_count = len(
            {source for source, count in self._active_by_source.items() if count > 0}
            | {source for source, count in self._waiting_by_source.items() if count > 0}
        )
        fair_share = max(1, math.ceil(self.max_workers / max(1, source_count)))

        if self._active_by_source[source_id] < fair_share:
            return True

        for waiting_source, waiting_count in self._waiting_by_source.items():
            if waiting_source == source_id or waiting_count <= 0:
                continue
            if self._active_by_source[waiting_source] < fair_share:
                return False
        return True


_PROCESS_EXTRACTION_POOL_LOCK = threading.Lock()
_PROCESS_EXTRACTION_POOL: ExtractionWorkPool | None = None
_PROCESS_EXTRACTION_POOL_LIMIT: int | None = None


def get_process_extraction_work_pool(max_workers: int) -> ExtractionWorkPool:
    """Return the one process-wide pool for heavy extraction work."""
    global _PROCESS_EXTRACTION_POOL, _PROCESS_EXTRACTION_POOL_LIMIT

    requested_limit = max(1, int(max_workers))
    with _PROCESS_EXTRACTION_POOL_LOCK:
        if _PROCESS_EXTRACTION_POOL is None:
            _PROCESS_EXTRACTION_POOL = ExtractionWorkPool(requested_limit)
            _PROCESS_EXTRACTION_POOL_LIMIT = requested_limit
            return _PROCESS_EXTRACTION_POOL

        if requested_limit != _PROCESS_EXTRACTION_POOL_LIMIT:
            logger.warning(
                "Ignoring sync extraction worker limit %d because process-wide limit %d is already active",
                requested_limit,
                _PROCESS_EXTRACTION_POOL_LIMIT,
            )

        return _PROCESS_EXTRACTION_POOL


class DocumentLifecycleAdmission:
    """Process-wide admission control for memory-heavy document lifecycles."""

    def __init__(self, max_active: int) -> None:
        self.max_active = max(1, int(max_active))
        self._semaphore = asyncio.Semaphore(self.max_active)
        self._lock = asyncio.Lock()
        self._active = 0
        self._max_active_seen = 0

    @asynccontextmanager
    async def slot(self, source_id: str, doc_id: str):
        del source_id, doc_id
        started_at = asyncio.get_running_loop().time()
        await self._semaphore.acquire()
        queue_wait_ms = max(
            0,
            round((asyncio.get_running_loop().time() - started_at) * 1000),
        )
        async with self._lock:
            self._active += 1
            self._max_active_seen = max(self._max_active_seen, self._active)
        try:
            yield queue_wait_ms
        finally:
            async with self._lock:
                self._active -= 1
            self._semaphore.release()

    @property
    def active_count(self) -> int:
        return self._active

    @property
    def max_active_seen(self) -> int:
        return self._max_active_seen


_PROCESS_DOCUMENT_LIFECYCLE_LOCK = threading.Lock()
_PROCESS_DOCUMENT_LIFECYCLE_ADMISSION: DocumentLifecycleAdmission | None = None
_PROCESS_DOCUMENT_LIFECYCLE_LIMIT: int | None = None


def get_process_document_lifecycle_admission(max_active: int) -> DocumentLifecycleAdmission | None:
    """Return the process-wide admission controller for memory-heavy sync work."""
    global _PROCESS_DOCUMENT_LIFECYCLE_ADMISSION, _PROCESS_DOCUMENT_LIFECYCLE_LIMIT

    if max_active <= 0:
        return None

    requested_limit = max(1, int(max_active))
    with _PROCESS_DOCUMENT_LIFECYCLE_LOCK:
        if _PROCESS_DOCUMENT_LIFECYCLE_ADMISSION is None:
            _PROCESS_DOCUMENT_LIFECYCLE_ADMISSION = DocumentLifecycleAdmission(requested_limit)
            _PROCESS_DOCUMENT_LIFECYCLE_LIMIT = requested_limit
            return _PROCESS_DOCUMENT_LIFECYCLE_ADMISSION

        if requested_limit < (_PROCESS_DOCUMENT_LIFECYCLE_LIMIT or requested_limit) and (
            _PROCESS_DOCUMENT_LIFECYCLE_ADMISSION.active_count == 0
        ):
            _PROCESS_DOCUMENT_LIFECYCLE_ADMISSION = DocumentLifecycleAdmission(requested_limit)
            _PROCESS_DOCUMENT_LIFECYCLE_LIMIT = requested_limit
            return _PROCESS_DOCUMENT_LIFECYCLE_ADMISSION

        if requested_limit != _PROCESS_DOCUMENT_LIFECYCLE_LIMIT:
            logger.warning(
                "Ignoring sync document lifecycle limit %d because process-wide limit %d is already active",
                requested_limit,
                _PROCESS_DOCUMENT_LIFECYCLE_LIMIT,
            )

        return _PROCESS_DOCUMENT_LIFECYCLE_ADMISSION


MAX_RETRIES = 3
MAX_LIFECYCLE_CONVERGENCE_ROUNDS = 3
MAX_LIFECYCLE_CONVERGENCE_ATTEMPTS = 128
"""Number of retry attempts per content item before marking as failed."""


def _count_tokens(text: str) -> int:
    """Count tokens using tiktoken (GPT-4 encoding). Falls back to char/4."""
    try:
        enc = tiktoken.encoding_for_model("gpt-4")
        return len(enc.encode(text))
    except Exception:
        return len(text) // 4


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _source_updated_at(source_semantics: dict[str, Any]) -> datetime | None:
    """The source time of a Unit's content as its Gene reports it (design 0.9).

    ``ContentItem.last_modified`` is a discovery marker and may be a fetch or
    submission time, so it is never read as the content's time.
    """

    return parse_source_time(reported_source_time(source_semantics.get(SOURCE_UPDATED_AT_KEY)))


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else plural or singular + 's'}"


def _is_provider_unreachable(error: str) -> bool:
    normalized = error.lower()
    return any(
        marker in normalized
        for marker in (
            "all connection attempts failed",
            "cannot connect to host",
            "connect call failed",
            "connect timeout",
            "connection refused",
            "connection timed out",
            "failed to connect",
            "name or service not known",
            "network is unreachable",
            "no route to host",
            "nodename nor servname",
            "temporary failure in name resolution",
        )
    )


# How rate-limit failures read: Atlassian's rate-limit error, an HTTP "429 Too Many Requests",
# or a LiteLLM RateLimitError. A bare status number is not matched, because identifiers
# and ranges quoted in other errors contain the same digits.
_RATE_LIMIT_MARKERS = ("rate limit", "ratelimit", "too many requests")


def _failure_category(error: str) -> str:
    normalized = error.lower()
    if "embedding provider unreachable" in normalized:
        return "embedding_provider_unreachable"
    if "llm provider unreachable" in normalized:
        return "llm_provider_unreachable"
    if _is_provider_unreachable(error) and (
        "litellm" in normalized or "anthropicexception" in normalized or "openaiexception" in normalized
    ):
        return "llm_provider_unreachable"
    if any(marker in normalized for marker in _RATE_LIMIT_MARKERS):
        return "rate_limit"
    if "pdf export" in normalized or "did not produce a pdf" in normalized:
        return "pdf_export"
    if "certificate_verify_failed" in normalized or "certificate verify" in normalized:
        return "certificate"
    return "other"


def summarize_unreadable_conversations(names: Sequence[str]) -> str:
    return (
        f"{_plural(len(names), 'conversation')} could not be read: {', '.join(names)}. "
        "Their memories are kept. Restore access, or deselect a conversation that is no longer used."
    )


def summarize_failed_documents(docs_failed: int, failed_docs: list[FailedDoc]) -> str:
    if docs_failed <= 0:
        return "Sync failed"

    counts: dict[str, int] = {}
    for failed_doc in failed_docs:
        category = _failure_category(failed_doc.error)
        counts[category] = counts.get(category, 0) + 1

    if counts.get("embedding_provider_unreachable") or counts.get("llm_provider_unreachable"):
        parts = [f"{_plural(docs_failed, 'document')} could not be synced."]
        details: list[str] = []
        if counts.get("embedding_provider_unreachable"):
            details.append(
                f"Embedding provider was unreachable for "
                f"{_plural(counts['embedding_provider_unreachable'], 'document')}"
            )
        if counts.get("llm_provider_unreachable"):
            details.append(
                f"LLM provider was unreachable for {_plural(counts['llm_provider_unreachable'], 'document')}"
            )
        if counts.get("pdf_export"):
            details.append(f"PDF export was unavailable for {_plural(counts['pdf_export'], 'document')}")
        if counts.get("rate_limit"):
            details.append(f"Source rate limit was reached for {_plural(counts['rate_limit'], 'document')}")
        if counts.get("certificate"):
            details.append(f"certificate verification failed for {_plural(counts['certificate'], 'document')}")
        if counts.get("other"):
            details.append(f"{_plural(counts['other'], 'document')} failed for other reasons")
        if details:
            parts.append("; ".join(details) + ".")
        if counts.get("rate_limit"):
            parts.append("Wait a few minutes, then retry the sync.")
        parts.append("Check the provider endpoint, network access, and service status, then retry the sync.")
        return " ".join(parts)

    if counts.get("pdf_export") or counts.get("rate_limit") or counts.get("certificate"):
        parts = [f"{_plural(docs_failed, 'document')} could not be imported."]
        details: list[str] = []
        if counts.get("pdf_export"):
            details.append(f"PDF export was unavailable for {_plural(counts['pdf_export'], 'document')}")
        if counts.get("rate_limit"):
            details.append(f"Source rate limit was reached for {_plural(counts['rate_limit'], 'document')}")
        if counts.get("certificate"):
            details.append(f"certificate verification failed for {_plural(counts['certificate'], 'document')}")
        if counts.get("other"):
            details.append(f"{_plural(counts['other'], 'document')} failed for other reasons")
        if details:
            parts.append("; ".join(details) + ".")
        if counts.get("rate_limit"):
            parts.append("Wait a few minutes, then retry the sync.")
        return " ".join(parts)

    return f"{_plural(docs_failed, 'document')} could not be synced. Review the failed document details."


def _fail_deferred_commits_nothing_can_unblock(
    results: list[dict[str, Any]], run_source_unit_ids: set[str],
) -> None:
    """Fail every deferred intent that no Unit outside ``run_source_unit_ids`` holds up.

    Such an intent already had every chance to commit; an intent that waits on
    an outside Unit, directly or through another deferred intent, stays deferred.
    """
    deferred = {
        str(result["source_unit_id"]): result
        for result in results
        if result.get("deferred_lifecycle") is not None and result.get("source_unit_id")
    }
    blockers = {
        unit_id: set(result["deferred_lifecycle"].handle.blocking_source_unit_ids)
        for unit_id, result in deferred.items()
    }
    waiting = {unit_id for unit_id, blocked_by in blockers.items() if not blocked_by <= run_source_unit_ids}
    while newly_waiting := {
        unit_id for unit_id, blocked_by in blockers.items() if unit_id not in waiting and blocked_by & waiting
    }:
        waiting |= newly_waiting
    for unit_id, result in deferred.items():
        if unit_id not in waiting:
            result["terminal_error"] = retained_error(result["deferred_lifecycle"])
            result["terminal_failure"] = result["deferred_lifecycle"]
            result["deferred_lifecycle"] = None


def _answered_by_acquisition_record(exc: BaseException) -> bool:
    """Whether the error, or an error it was raised from, is one the run's acquisition record answered with.

    Such an error stands for the provider's own: a Document step may raise
    its error from it, as the PDF export does, and asking the record again
    gives the same answer.
    """

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, AcquisitionFailed):
            return True
        seen.add(id(current))
        current = current.__cause__
    return False




def select_failed_items(
    ledger: Mapping[str, SourceItemFailure],
    *,
    retry: FailedItemRetry,
    release: str,
    recovered_doc_ids: set[str],
    ended: Mapping[str, ContentItem | None],
) -> tuple[set[str], dict[str, ContentItem | None]]:
    """The ledger Documents a NORMAL run processes again, and those it leaves alone while the provider keeps them unchanged.

    Recovery has already processed the Documents of the derivations it
    resumed. Of those, a Document whose staged derivation recovery ended is
    processed again by a requested sync and left alone by a scheduled one, as
    a deterministic failure of this release is. A failed removal is retried
    by the run's own absence check, not by processing the Document. Each
    Document left alone maps to the item that failed, when one was recorded.
    """

    retried: set[str] = set()
    left_alone: dict[str, ContentItem | None] = {}
    for failure in ledger.values():
        if failure.stage == REMOVAL_STAGE or failure.document_id in recovered_doc_ids:
            continue
        if failure.retried_by(retry, release=release):
            retried.add(failure.document_id)
        else:
            left_alone[failure.document_id] = failure.item
    if retry is FailedItemRetry.ALL:
        retried.update(ended)
    else:
        left_alone.update(ended)
    return retried, left_alone


def _same_provider_revision(item: ContentItem, failed: ContentItem | None) -> bool:
    """Whether discovery returned the provider revision that failed: the same version and change time."""

    return failed is not None and (item.version, item.last_modified) == (failed.version, failed.last_modified)


# ---------------------------------------------------------------------------
# GeneSyncOrchestrator
# ---------------------------------------------------------------------------


class GeneSyncOrchestrator:
    """Orchestrates the full sync pipeline for a single gene (data source).

    Lifecycle per sync run::

        orchestrator = GeneSyncOrchestrator(db, doc_store, derivation=consumer)
        state = await orchestrator.sync_gene(gene, source_name, source_id)

    Each content item discovered by the Gene flows through one provider-neutral
    Source Projection, which ``derivation`` derives from and commits with its
    own plan; with no consumer the projection alone commits the revision.
    Provider-specific semantics stop at the injected Source Projection Adapter.

    Concurrency is bounded per Source and by the process-wide document
    lifecycle admission, and a lock serializes SQLite writes.
    """

    def __init__(
        self,
        db: Database,
        doc_store: DocumentStore,
        derivation: DerivationConsumer | None = None,
        max_concurrent: int = 3,
        document_lifecycle_admission: DocumentLifecycleAdmission | None = None,
        process_memory_observer: SyncProcessMemoryObserver | None = None,
        process_memory_reclaimer: ProcessMemoryReclaimer | None = None,
        source_projection_adapter: SourceProjectionAdapter | None = None,
        retry_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        runtime_event_trace_sink: RuntimeEventTraceSink | None = None,
    ) -> None:
        self.db = db
        self.doc_store = doc_store
        self.derivation = derivation
        self.max_concurrent = max(1, max_concurrent)
        self.document_lifecycle_admission = document_lifecycle_admission
        self.process_memory_observer = process_memory_observer
        self.process_memory_reclaimer = process_memory_reclaimer or ProcessMemoryReclaimer()
        self.source_projection_adapter = source_projection_adapter or DEFAULT_SOURCE_PROJECTION_ADAPTER
        self._retry_sleep = retry_sleep
        self.runtime_event_trace_sink = runtime_event_trace_sink

        self._db_lock = asyncio.Lock()

    def _document_parallelism_limit(self) -> int:
        if self.document_lifecycle_admission is None:
            return self.max_concurrent
        return min(self.max_concurrent, self.document_lifecycle_admission.max_active)

    @asynccontextmanager
    async def _document_lifecycle_slot(self, source_id: str, doc_id: str):
        if self.document_lifecycle_admission is None:
            yield 0
            return
        async with self.document_lifecycle_admission.slot(source_id, doc_id) as queue_wait_ms:
            yield queue_wait_ms

    def _process_memory_sample(
        self,
        stage: str,
        *,
        source_id: str,
        run_id: str | None,
        doc_id: str | None = None,
        ok: bool = True,
        error: Exception | None = None,
        **fields: Any,
    ) -> None:
        if self.process_memory_observer is None:
            return
        active = None
        max_seen = None
        if self.document_lifecycle_admission is not None:
            active = self.document_lifecycle_admission.active_count
            max_seen = self.document_lifecycle_admission.max_active_seen
        self.process_memory_observer.sample(
            stage,
            source_id=source_id,
            run_id=run_id or "",
            doc_id=doc_id,
            ok=ok,
            error_class=type(error).__name__ if error is not None else None,
            active_lifecycles=active,
            max_active_seen=max_seen,
            **fields,
        )

    def _run_context(
        self,
        *,
        source_id: str,
        run_id: str | None,
        source_activity: SourceActivityLease | None = None,
        lifecycle_execution_owner_id: str | None = None,
        progress_callback: Callable[[dict], None] | None = None,
        member_transition: ProjectionScopeTransition | None = None,
    ) -> SyncRunContext:
        """The run a derivation consumer works in, with this orchestrator's bounds."""

        return SyncRunContext(
            source_id=source_id,
            run_id=run_id,
            unit_slot=lambda doc_id: self._document_lifecycle_slot(source_id, doc_id),
            unit_scope=lambda diagnostics, doc_id: self._source_unit_diagnostics(
                diagnostics, source_id=source_id, run_id=run_id, doc_id=doc_id
            ),
            sample=self._process_memory_sample,
            source_activity=source_activity,
            lifecycle_execution_owner_id=lifecycle_execution_owner_id,
            progress_callback=progress_callback,
            member_transition=member_transition,
        )

    # ==================================================================
    # Public: sync_gene
    # ==================================================================

    async def sync_gene(
        self,
        gene: Gene,
        source_name: str,
        source_id: str,
        progress_callback: Callable[[dict], None] | None = None,
        force_full_sync: bool = False,
        reprocess_doc_ids: frozenset[str] | None = None,
        execution_mode: SourceSyncMode = SourceSyncMode.NORMAL,
        source_activity: SourceActivityLease | None = None,
        lifecycle_cycle_id: str | None = None,
        scope_transition_run_id: str | None = None,
        record_terminal_result: bool = True,
        failed_item_retry: FailedItemRetry = FailedItemRetry.ALL,
        collection_attempt: CollectionAttempt | None = None,
        excluded_scope_gene: ExcludedScopeGeneFactory | None = None,
        started_at: datetime | None = None,
    ) -> SyncState:
        """Run the full sync pipeline for a gene.

        Parameters
        ----------
        gene:
            The Source's configured gene; the run calls ``authenticate()``
            before it reads the provider, and a reprocess of stored input
            never does.
        source_name:
            Human-readable name of this source (e.g. "Confluence - Engineering").
        source_id:
            Unique identifier for the source (FK in documents table).
        progress_callback:
            Optional callback invoked with ``{phase, current, total, title}``
            at each processing step.
        force_full_sync:
            When true, ignore the incremental cursor and reprocess discovered
            documents even when their content hash is unchanged.
        reprocess_doc_ids:
            The Documents a REPROCESS run processes; required by and only
            accepted with that mode.
        execution_mode:
            NORMAL discovers from the provider; REPROCESS processes
            ``reprocess_doc_ids``; REPLAY processes what its recorded Gene
            discovers (see :class:`SourceSyncMode`). Discovery options apply
            only to NORMAL.
        record_terminal_result:
            Persist the terminal SyncState and history here. Durable workers
            disable this so their lease-fenced completion transaction owns the
            complete terminal read model.
        failed_item_retry:
            Which rows of the Source's failure ledger a NORMAL run retries:
            ``ALL`` for a sync a person requested, ``RETRYABLE`` for a
            scheduled one (see :mod:`apive.sources.item_failures`).
        collection_attempt:
            The collection attempt a conversation Source's run processes;
            required for, and only read by, the conversation family.
        excluded_scope_gene:
            Builds an authenticated Gene for a scope the Source's open
            transition excluded, so a document Source with a query listing
            can list it to complete the transition.
        started_at:
            When the run's acquisition began reading the provider: the run's
            start for the incremental cursor. A device run passes the time
            its job attempt was leased; a run that reads the provider itself
            starts now.

        Every per-Document failure is recorded in the failure ledger, which
        owns its retry, so a run whose failures are all per-Document ones
        advances the incremental cursor; its status is ``partial``. A
        conversation the Source cannot read also makes the run ``partial``,
        without a ledger row: it keeps its Support until the user restores
        access or deselects it. A failure of the run itself keeps the cursor.

        Returns
        -------
        SyncState
            Final sync result with counts and error details.
        """
        reprocessing = execution_mode is SourceSyncMode.REPROCESS
        replaying = execution_mode is SourceSyncMode.REPLAY
        if reprocessing != bool(reprocess_doc_ids):
            raise ValueError("reprocess_doc_ids name the Documents of a REPROCESS run")
        if replaying and force_full_sync:
            raise ValueError("a REPLAY run processes only what its recorded Gene discovers")
        if source_activity is not None:
            if source_activity.source_id != source_id:
                raise ValueError("source activity does not belong to the synced Source")
        run_id = uuid.uuid4().hex[:12]
        durable_cycle_id = lifecycle_cycle_id or run_id
        transition_run_id = scope_transition_run_id or durable_cycle_id
        started_at = started_at or datetime.now(timezone.utc)
        bind_document_store = getattr(gene, "bind_document_store", None)
        if callable(bind_document_store):
            bind_document_store(self.doc_store)
        family = collection_family(gene, db=self.db, doc_store=self.doc_store, source_id=source_id)
        family.prepare(
            collection_attempt=collection_attempt,
            excluded_scope_gene=excluded_scope_gene,
        )

        logger.info(
            "Sync started for %s (source_id=%s, run_id=%s)",
            source_name,
            source_id,
            run_id,
        )
        self._process_memory_sample("sync_run_start", source_id=source_id, run_id=run_id)

        docs_processed = 0
        docs_updated = 0
        docs_failed = 0
        memories_extracted = 0
        skipped_reading_group_count = 0
        failed_docs: list[FailedDoc] = []
        # The ledger record of each failed Document, and the Documents that
        # committed or were removed, which leave the ledger.
        item_failures: dict[str, RunItemFailure] = {}
        settled_doc_ids: set[str] = set()
        release = current_release()
        runtime_bundles = []
        error_message: str | None = None
        crawled_doc_ids: set[str] = set()
        existing_state = await self.db.get_sync_state(source_id)
        configured_source = await self.db.get_source(source_id)
        configured_source_type = str((configured_source or {}).get("type") or "unknown")
        configured_projection_scope = canonical_projection_scope(
            configured_source_type,
            (configured_source or {}).get("config") or {},
        )
        configured_access_context = source_access_context(configured_source or {})
        # A stored transition's scopes are read canonicalized again, so one
        # opened before a scope field was added matches the configured scope.
        scope_transition = await self.db.get_open_projection_scope_transition(source_id)
        if scope_transition is not None:
            scope_transition = canonical_scope_transition(
                configured_source_type, scope_transition, configured_projection_scope
            )
        # Each Document that commits during an open transition of a document
        # Source becomes one of the transition's members, in its commit.
        member_transition = scope_transition if family.records_transition_members else None
        member_transition_id = member_transition.id if member_transition is not None else None
        transition_started = False
        transition_completed = False
        total_item_count = 0
        failure_retryable = True
        acquisition_failed = False
        absence_check_skipped_reason: AbsenceCheckSkippedReason | None = None
        unlisted_present_count: int | None = None
        recovered_completed_results: tuple[dict[str, Any], ...] = ()
        recovered_deferred_results: tuple[dict[str, Any], ...] = ()
        recovered_failed_results: tuple[dict[str, Any], ...] = ()
        unreadable_conversations: tuple[str, ...] = ()

        def fail_document(failure: RunItemFailure, *, error: str | None = None) -> None:
            failed_docs.append(
                FailedDoc(
                    doc_id=failure.document_id,
                    title=failure.title or failure.document_id,
                    error=error if error is not None else failure.message,
                )
            )
            item_failures[failure.document_id] = failure

        async def read_undiscovered(doc_ids: Collection[str], *, rediscovering: bool) -> tuple[list[ContentItem], int]:
            """Read each Document the run processes without discovering it, as the family reads it.

            In a sync, a Document the provider no longer returns leaves
            nothing to retry: its ledger row settles, and the run's absence
            check accounts for a held one. A reprocess checks no absence, so
            it reports such a Document as failed and keeps its Unit until a
            sync removes it. Any other Document that cannot be read fails at
            ``fetch``. Returns the items read and how many Documents failed.
            """

            items: list[ContentItem] = []
            failed = 0
            for doc_id in sorted(doc_ids):
                failure = ledger.get(doc_id)
                try:
                    item, stored = await family.document_input(doc_id, rediscovering=rediscovering, failure=failure)
                except StoredDocumentUnavailable as exc:
                    if not reprocessing and exc.reason is StoredDocumentUnavailableReason.PROVIDER_DOCUMENT_MISSING:
                        settled_doc_ids.add(doc_id)
                        continue
                    failed += 1
                    fail_document(
                        run_item_failure(
                            exc,
                            document_id=doc_id,
                            title=failure.title if failure is not None else doc_id,
                            stage="fetch",
                            store=self.db,
                        ),
                        error=str(exc),
                    )
                    continue
                if stored is not None:
                    stored_documents[doc_id] = stored
                items.append(item)
            return items, failed

        try:
            recovered = (
                await self.derivation.resume(
                    self._run_context(
                        source_id=source_id,
                        run_id=run_id,
                        source_activity=source_activity,
                        lifecycle_execution_owner_id=durable_cycle_id,
                        progress_callback=progress_callback,
                        member_transition=member_transition,
                    )
                )
                if self.derivation is not None
                else ResumeOutcome()
            )
            recovered_completed_results = recovered.completed_results
            recovered_deferred_results = recovered.deferred_results
            recovered_failed_results = recovered.failed_results

            # The failure ledger decides which failed Documents a NORMAL run
            # processes again, and which a scheduled run leaves alone when
            # discovery returns them.
            ledger = {
                failure.document_id: failure
                for failure in await self.db.list_source_item_failures(source_id=source_id)
            }
            retried_doc_ids: set[str] = set()
            left_alone: dict[str, ContentItem | None] = {}
            if execution_mode is SourceSyncMode.NORMAL and scope_transition is None:
                retried_doc_ids, left_alone = select_failed_items(
                    ledger,
                    retry=failed_item_retry,
                    release=release,
                    recovered_doc_ids={str(result["doc_id"]) for result in recovered.results},
                    ended={str(result["doc_id"]): result["failure"].item for result in recovered_failed_results},
                )
            skipped_doc_ids: set[str] = set()
            rediscovering = source_rediscovers_documents(
                configured_source_type,
                (configured_source or {}).get("config") or {},
            )

            stored_documents: dict[str, StoredSourceDocument] = {}
            if reprocessing:
                if scope_transition is not None:
                    raise RuntimeError(
                        "reprocess waits for the open Projection Scope transition to complete"
                    )
                # A reprocess reads stored input, and connects to the provider
                # only to rediscover its Documents or to fetch an item no
                # stored input holds, such as one a failure recorded.
                if rediscovering:
                    await gene.authenticate()
                items, unread = await read_undiscovered(reprocess_doc_ids or (), rediscovering=rediscovering)
                docs_failed += unread
                if not rediscovering and any(item.item_id not in stored_documents for item in items):
                    await gene.authenticate()
                indexed_doc_ids: set[str] = set()
                last_sync_time = None
                total_item_count = len(items)
            elif replaying:
                if scope_transition is not None:
                    raise RuntimeError("a replay waits for the open Projection Scope transition to complete")
                # The record holds the inputs to replay; it lists no scope
                # and answers no failed Document.
                await gene.authenticate()
                items = [item async for item in gene.discover(since=None)]
                indexed_doc_ids = set()
                last_sync_time = None
                total_item_count = len(items)
            else:
                # ----------------------------------------------------------
                # Step 0: Authenticate
                # ----------------------------------------------------------
                await gene.authenticate()
                logger.info("Gene %s authenticated successfully", source_name)
                if scope_transition is not None:
                    if dict(scope_transition.target_scope) != configured_projection_scope:
                        raise RuntimeError("open Projection Scope transition does not match configured target scope")
                    scope_transition = canonical_scope_transition(
                        configured_source_type,
                        await self.db.start_projection_scope_transition(
                            scope_transition.id,
                            run_id=transition_run_id,
                        ),
                        configured_projection_scope,
                    )
                    transition_started = True
                    family.begin_scope_transition(scope_transition)

                # ----------------------------------------------------------
                # Step 1: Get indexed doc_ids for deletion detection
                # ----------------------------------------------------------
                indexed_doc_ids = await self._get_indexed_doc_ids(source_id)
                logger.info(
                    "Found %d previously indexed documents for %s",
                    len(indexed_doc_ids),
                    source_id,
                )

                # ----------------------------------------------------------
                # Step 2: Get last sync time for incremental discovery
                # ----------------------------------------------------------
                last_sync_time = await family.since(
                    existing_state=existing_state,
                    indexed_doc_ids=indexed_doc_ids,
                    full_discovery=force_full_sync or scope_transition is not None,
                )

                # ----------------------------------------------------------
                # Step 3: Discover content items
                # ----------------------------------------------------------
                items: list[ContentItem] = []
                if progress_callback:
                    progress_callback(
                        {
                            "phase": "discovering",
                            "current": 0,
                            "total": 0,
                            "title": None,
                        }
                    )

                async for item in gene.discover(since=last_sync_time):
                    crawled_doc_ids.add(item.item_id)
                    if item.item_id in left_alone:
                        if _same_provider_revision(item, left_alone[item.item_id]):
                            # A deterministic failure of this release waits for
                            # a requested sync, the next release or a change.
                            skipped_doc_ids.add(item.item_id)
                            continue
                        # The provider changed the Document since it failed.
                        retried_doc_ids.add(item.item_id)
                    items.append(item)
                    if progress_callback:
                        progress_callback(
                            {
                                "phase": "discovering",
                                "current": len(items),
                                "total": 0,
                                "title": None,
                            }
                        )

                logger.info(
                    "Discovered %d content items from %s (since=%s)",
                    len(crawled_doc_ids),
                    source_name,
                    last_sync_time.isoformat() if last_sync_time else "full sync",
                )
                if skipped_doc_ids:
                    logger.info(
                        "Left %d unchanged discovered Documents of %s alone: each failed deterministically "
                        "in this release",
                        len(skipped_doc_ids),
                        source_id,
                    )
                # The run's one scope listing, taken before any failed
                # Document is retried, decides the ledger rows it does not
                # name: settled when their item is gone, or kept untried. In a
                # scope transition it is the listing of the new scope.
                await family.take_scope_listing()
                ledger_partition = family.partition_ledger(ledger, rediscovering=rediscovering)
                settled_doc_ids.update(ledger_partition.settled)
                # A failed Document that discovery did not return is read the
                # way a reprocess reads it.
                retried_items, unread = await read_undiscovered(
                    retried_doc_ids - crawled_doc_ids - ledger_partition.settled - ledger_partition.untried,
                    rediscovering=rediscovering,
                )
                items.extend(retried_items)
                docs_failed += unread
                if member_transition_id is not None and not force_full_sync:
                    # A Document already committed under the transition is not
                    # fetched again; one that changed since is discovered by
                    # the first run after the transition completes.
                    members = set(await self.db.list_projection_scope_transition_member_doc_ids(member_transition_id))
                    member_count = len(items)
                    items = [item for item in items if item.item_id not in members]
                    if member_count > len(items):
                        logger.info(
                            "Skipped %d Documents of %s already committed under scope transition %s",
                            member_count - len(items),
                            source_id,
                            member_transition_id,
                        )
                total_item_count = len(items)
                self._process_memory_sample(
                    "after_discovery",
                    source_id=source_id,
                    run_id=run_id,
                    item_count=total_item_count,
                    indexed_doc_count=len(indexed_doc_ids),
                    full_sync=last_sync_time is None,
                )

            # A failed Document keeps the rename its ledger row recorded,
            # because its provider may have reported the rename only once.
            items = [with_inherited_rename(item, ledger.get(item.item_id)) for item in items]

            if progress_callback:
                progress_callback(
                    {
                        "phase": "processing",
                        "current": 0,
                        "total": total_item_count,
                        "title": None,
                    }
                )

            # ----------------------------------------------------------
            # Step 4: Process items concurrently (with retry + error isolation)
            # ----------------------------------------------------------
            progress_counter = 0
            docs_updated_counter = 0
            memories_extracted_counter = 0
            item_semaphore = asyncio.Semaphore(self._document_parallelism_limit())
            recovered_targets_by_doc_id: dict[str, frozenset[tuple[str, str]]] = {}
            for recovered_result in recovered_deferred_results:
                recovered_doc_id = str(recovered_result["doc_id"])
                existing_targets = recovered_targets_by_doc_id.get(
                    recovered_doc_id,
                    frozenset(),
                )
                recovered_targets_by_doc_id[recovered_doc_id] = existing_targets | {
                    (
                        str(recovered_result["source_unit_id"]),
                        str(recovered_result["target_unit_revision_id"]),
                    )
                }

            # Each item as discovery returned it. ``fetch`` may extend an
            # item's version with what it read, such as a Markdown file's
            # images, while the failure ledger compares the next discovery
            # with the revision that failed, so it records this one.
            discovered_items: dict[str, ContentItem] = {}

            async def _process_one(item: ContentItem) -> dict:
                """Process a single item with retry logic and error isolation."""
                nonlocal docs_updated_counter, failure_retryable
                nonlocal memories_extracted_counter, progress_counter
                discovered_items[item.item_id] = replace(item, extra=dict(item.extra))
                stats = {
                    "processed": False,
                    "updated": False,
                    "memories_extracted": 0,
                    "skipped_reading_group_count": 0,
                    "failed": False,
                    "runtime_bundle": None,
                    "source_unit_id": None,
                    "provider_target_unit_revision_id": None,
                    "deferred_lifecycle": None,
                    "recovered_deferred_target": None,
                    "doc_id": item.item_id,
                    "title": item.title,
                }
                document_completed = False

                def on_item_target(
                    source_unit_id: str,
                    target_unit_revision_id: str,
                ) -> None:
                    stats["source_unit_id"] = source_unit_id
                    stats["provider_target_unit_revision_id"] = (
                        target_unit_revision_id
                    )

                def on_item_progress(progress: dict) -> None:
                    nonlocal document_completed, progress_counter
                    if progress.get("event") == "document_processed":
                        if document_completed:
                            return
                        document_completed = True
                        progress_counter += 1
                        if progress_callback:
                            progress_callback(
                                {
                                    "phase": "processing",
                                    "current": progress_counter,
                                    "total": total_item_count,
                                    "title": progress.get("title"),
                                    "docs_updated": docs_updated_counter,
                                    "memories_extracted": memories_extracted_counter,
                                }
                            )
                        return
                    if progress_callback:
                        progress_callback(progress)

                last_error: str | None = None
                last_failure: RunItemFailure | None = None
                # A Document retried from the failure ledger is processed as a
                # reprocess, so it is derived again under a new identity.
                reprocess_item = reprocessing or item.item_id in retried_doc_ids
                async with item_semaphore:
                    for attempt in range(1, MAX_RETRIES + 1):
                        attempt_error: str | None = None
                        retry_document = True
                        diagnostics = UnitDiagnostics(stage="fetch")
                        try:
                            item_stats = await self._process_item(
                                gene=gene,
                                item=item,
                                source_name=source_name,
                                source_id=source_id,
                                run_id=run_id,
                                progress_callback=on_item_progress,
                                force_reprocess=force_full_sync or reprocess_item,
                                reprocessing=reprocess_item,
                                stored_document=stored_documents.get(item.item_id),
                                diagnostics=diagnostics,
                                projection_scope=configured_projection_scope,
                                scope_transition=(
                                    {
                                        "id": scope_transition.id,
                                        "previous_scope": dict(scope_transition.previous_scope),
                                        "target_scope": dict(scope_transition.target_scope),
                                    }
                                    if scope_transition is not None
                                    else None
                                ),
                                projection_access_context=configured_access_context,
                                scope_transition_id=member_transition_id,
                                source_activity=source_activity,
                                lifecycle_execution_owner_id=durable_cycle_id,
                                lifecycle_attempt_count=attempt,
                                source_unit_target_callback=on_item_target,
                                recovered_deferred_targets=(
                                    recovered_targets_by_doc_id.get(
                                        item.item_id,
                                        frozenset(),
                                    )
                                ),
                            )
                            recovered_target = item_stats.get(
                                "recovered_deferred_target"
                            )
                            stats["processed"] = recovered_target is None
                            stats["updated"] = item_stats.get("updated", False)
                            stats["memories_extracted"] = item_stats.get(
                                "memories_extracted",
                                0,
                            )
                            stats["skipped_reading_group_count"] = (
                                diagnostics.skipped_reading_group_count
                            )
                            stats["source_unit_id"] = item_stats.get(
                                "source_unit_id"
                            )
                            stats["recovered_deferred_target"] = (
                                recovered_target
                            )
                            last_error = None
                        except DerivationDeferred as exc:
                            stats["deferred_lifecycle"] = exc
                            stats["skipped_reading_group_count"] = (
                                diagnostics.skipped_reading_group_count
                            )
                            stats["source_unit_id"] = (
                                exc.handle.source_unit_id
                            )
                            stats["runtime_bundle"] = exc.runtime_bundle
                            attempt_error = None
                            retry_document = False
                        except AcquisitionRecordMismatch:
                            # The run and its acquisition record disagree, so
                            # the whole run fails rather than this Document.
                            raise
                        except Exception as exc:
                            attempt_error = retained_error(exc)
                            last_failure = run_item_failure(
                                exc,
                                document_id=item.item_id,
                                title=item.title,
                                stage=diagnostics.stage,
                                store=self.db,
                                source_unit_id=diagnostics.source_unit_id,
                                item=discovered_items[item.item_id],
                            )
                            stats["runtime_bundle"] = getattr(exc, "runtime_bundle", None)
                            explicitly_retryable = bool(
                                getattr(exc, "retryable", True)
                            )
                            # An error the run's acquisition record answers
                            # with gives the same answer when asked again: the
                            # device already tried the provider again.
                            retry_document = (
                                not isinstance(exc, DerivationFailed)
                                and not _answered_by_acquisition_record(exc)
                                and explicitly_retryable
                            )
                            if not explicitly_retryable:
                                failure_retryable = False
                        if stats["deferred_lifecycle"] is not None:
                            break
                        if attempt_error is None:
                            stats["runtime_bundle"] = None
                            break
                        last_error = attempt_error
                        if not retry_document:
                            logger.error(
                                "Failed to process %s; the error is not retried within the run: %s",
                                item.item_id,
                                attempt_error,
                            )
                            break
                        if attempt < MAX_RETRIES:
                            delay = 2**attempt
                            logger.warning(
                                "Retry %d/%d for %s after error: %s",
                                attempt,
                                MAX_RETRIES,
                                item.item_id,
                                attempt_error,
                            )
                            await self._retry_sleep(delay)
                        else:
                            logger.error(
                                "Failed to process %s after %d attempts: %s",
                                item.item_id,
                                MAX_RETRIES,
                                attempt_error,
                            )

                if last_error is not None and last_failure is not None:
                    stats["failed"] = True
                    fail_document(last_failure, error=last_error)
                elif stats["processed"]:
                    if item.item_id in ledger and stats.get("deferred_lifecycle") is None:
                        # The Document committed; its row leaves the ledger
                        # at once, so a run that stops before it ends keeps none.
                        await self.db.delete_source_item_failures(
                            source_id, (item.item_id,), source_activity=source_activity,
                        )
                    if stats["updated"]:
                        docs_updated_counter += 1
                    memories_extracted_counter += stats["memories_extracted"]
                    if progress_callback:
                        progress_callback(
                            {
                                "phase": "processing",
                                "current": progress_counter,
                                "total": total_item_count,
                                "title": item.title,
                                "docs_updated": docs_updated_counter,
                                "memories_extracted": memories_extracted_counter,
                            }
                        )

                # Update progress if the item failed before it reached completion.
                if not document_completed and progress_callback:
                    progress_counter += 1
                    progress_callback(
                        {
                            "phase": "processing",
                            "current": progress_counter,
                            "total": total_item_count,
                            "title": item.title,
                            "docs_updated": docs_updated_counter,
                            "memories_extracted": memories_extracted_counter,
                        }
                    )

                return stats

            item_tasks = [asyncio.create_task(_process_one(item)) for item in items]
            try:
                results = await asyncio.gather(*item_tasks)
            except BaseException:
                # The sync run owns every per-item task.  A child cancellation
                # is propagated by gather without cancelling its siblings, so
                # drain them explicitly before the caller may release runtime
                # resources such as the source database bundle.
                for task in item_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*item_tasks, return_exceptions=True)
                raise

            # A successful recovery has already applied this target, so exact
            # provider rediscovery follows the projected no-op path without
            # semantic work. Retain the recovery outcome as the single source
            # of terminal counts instead of replacing it with that no-op.
            completed_recovery_targets = {
                (
                    str(result["source_unit_id"]),
                    str(result["target_unit_revision_id"]),
                )
                for result in recovered_completed_results
            }
            provider_results = [
                result
                for result in results
                if result.get("recovered_deferred_target") is None
                and (
                    str(result.get("source_unit_id") or ""),
                    str(
                        result.get("provider_target_unit_revision_id")
                        or ""
                    ),
                )
                not in completed_recovery_targets
            ]
            provider_source_unit_ids = {
                str(result["source_unit_id"])
                for result in provider_results
                if result.get("source_unit_id")
            }
            # A recovery that failed counts only when this run's provider
            # pass did not process the same Unit again.
            recovered_results = [
                *recovered_completed_results,
                *recovered_deferred_results,
                *recovered_failed_results,
            ]
            recovered_results_for_run = [
                result
                for result in recovered_results
                if str(result["source_unit_id"])
                not in provider_source_unit_ids
            ]
            for recovered_result in recovered_deferred_results:
                if (
                    str(recovered_result["source_unit_id"])
                    not in provider_source_unit_ids
                ):
                    continue
                assert self.derivation is not None
                await self.derivation.supersede_resumed(str(recovered_result["derivation_id"]))
            effective_results = [
                *recovered_results_for_run,
                *provider_results,
            ]
            deferred_results = [
                result
                for result in effective_results
                if result.get("deferred_lifecycle") is not None
            ]
            deferred_result_ids = {id(result) for result in deferred_results}

            # Aggregate completed work after recovery/provider selection. Deferred work is not a
            # failure and must not prevent authoritative tombstones that may
            # heal its blocker later in this same Source run.
            for r in effective_results:
                if id(r) in deferred_result_ids:
                    continue
                if r["processed"]:
                    docs_processed += 1
                if r["updated"]:
                    docs_updated += 1
                if r["failed"]:
                    docs_failed += 1
                elif r["processed"]:
                    settled_doc_ids.add(str(r["doc_id"]))
                if r.get("failure") is not None:
                    # A recovery that failed deterministically; retrying the run cannot apply it.
                    fail_document(r["failure"])
                    failure_retryable = False
                memories_extracted += r["memories_extracted"]
                skipped_reading_group_count += r["skipped_reading_group_count"]
                if r.get("runtime_bundle") is not None:
                    runtime_bundles.append(r["runtime_bundle"])

            # ----------------------------------------------------------
            # Step 5: Remove Documents the provider no longer has
            # ----------------------------------------------------------
            # The family decides what the run removes. Deferred commits
            # blocked only by this run's Units converge first. A Document
            # that has not committed by then keeps the Unit its renamed item
            # names; it holds back nothing else. In a scope transition,
            # removal waits for the run that completes it.
            await self._converge_deferred_projected_lifecycle(effective_results)
            deleted_count = 0
            removals_failed = 0
            tombstoned_source_unit_ids: set[str] = set()
            committed_doc_ids = {
                str(result["doc_id"])
                for result in effective_results
                if result.get("processed")
                and not result.get("failed")
                and result.get("deferred_lifecycle") is None
                and result.get("terminal_error") is None
            }
            left_ledger_doc_ids = committed_doc_ids | settled_doc_ids
            # Deferred convergence after removal may retry a commit blocked by
            # any of these Units, as it does before removal.
            run_source_unit_ids = {
                str(result["source_unit_id"]) for result in effective_results if result.get("source_unit_id")
            }
            absence = await family.absence(
                reprocessing=reprocessing or replaying,
                transition=scope_transition,
                indexed_doc_ids=indexed_doc_ids,
                deferred_blockers={
                    str(result["doc_id"]): frozenset(result["deferred_lifecycle"].handle.blocking_source_unit_ids)
                    - run_source_unit_ids
                    for result in deferred_results
                    if result.get("deferred_lifecycle") is not None
                },
                uncommitted=[
                    *(item for item in items if item.item_id not in committed_doc_ids),
                    *(
                        failure.item
                        for failure in ledger.values()
                        if failure.item is not None and failure.document_id not in left_ledger_doc_ids
                    ),
                ],
            )
            removals = absence.removals
            absence_check_skipped_reason = absence.skipped_reason
            unlisted_present_count = absence.unlisted_present_count

            if removals is not None:
                if progress_callback:
                    progress_callback(
                        {
                            "phase": "detecting_deletions",
                            "current": 0,
                            "total": 0,
                            "title": None,
                        }
                    )

                (
                    deleted_count,
                    deletion_failures,
                    tombstoned_source_unit_ids,
                ) = await self._detect_deletions(
                    source_id=source_id,
                    source_type=configured_source_type,
                    source_name=source_name,
                    run_id=run_id,
                    lifecycle_cycle_id=(scope_transition.id if scope_transition is not None else durable_cycle_id),
                    removals=removals,
                    source_filter_summary=gene.filter_summary(last_sync_time),
                    source_activity=source_activity,
                )
                for deletion_failure in deletion_failures:
                    fail_document(deletion_failure)
                removals_failed = len(deletion_failures)
                docs_failed += removals_failed
                removed_doc_ids = set(removals) - {failure.document_id for failure in deletion_failures}
                # A removed Document has nothing left to retry, whatever
                # failed for it earlier in this run.
                for removed_doc_id in removed_doc_ids:
                    item_failures.pop(removed_doc_id, None)
                settled_doc_ids.update(removed_doc_ids)
                if deleted_count > 0:
                    logger.info(
                        "Reconciled %d removed documents",
                        deleted_count,
                    )
            else:
                logger.debug(
                    "No Document of %s is proven absent: no listing, or its check was skipped (%s)",
                    source_id,
                    absence_check_skipped_reason or "nothing to check",
                )

            # A removed Unit may have blocked a deferred commit of this run.
            if tombstoned_source_unit_ids:
                await self._converge_deferred_projected_lifecycle(
                    effective_results,
                    additional_source_unit_ids=tombstoned_source_unit_ids,
                )
            for result in deferred_results:
                if result.get("deferred_lifecycle") is not None:
                    result["terminal_error"] = retained_error(result["deferred_lifecycle"])
                    result["terminal_failure"] = result["deferred_lifecycle"]
                terminal_error = result.get("terminal_error")
                if terminal_error is not None:
                    result["failed"] = True
                    failure_retryable = False
                    docs_failed += 1
                    fail_document(
                        run_item_failure(
                            result["terminal_failure"],
                            document_id=str(result["doc_id"]),
                            title=str(result["title"]),
                            stage="lifecycle_commit",
                            store=self.db,
                            source_unit_id=result.get("source_unit_id"),
                            item=discovered_items.get(str(result["doc_id"])),
                        ),
                        error=str(terminal_error),
                    )
                    if result.get("runtime_bundle") is not None:
                        runtime_bundles.append(result["runtime_bundle"])
                    continue
                if result["processed"]:
                    settled_doc_ids.add(str(result["doc_id"]))
                    docs_processed += 1
                if result["updated"]:
                    docs_updated += 1
                memories_extracted += result["memories_extracted"]
                skipped_reading_group_count += result["skipped_reading_group_count"]

            if scope_transition is not None:
                outstanding = await family.transition_outstanding(
                    docs_failed=docs_failed,
                    removals_failed=removals_failed,
                )
                if outstanding is None:
                    scope_transition = await self.db.complete_projection_scope_transition(
                        scope_transition.id,
                        run_id=transition_run_id,
                    )
                    transition_completed = True
                else:
                    # The transition stays open; the next run continues it.
                    scope_transition = await self.db.fail_projection_scope_transition(
                        scope_transition.id,
                        run_id=transition_run_id,
                        error=outstanding,
                        excluded_scopes_due=family.excluded_scopes_due,
                        listed_count=family.transition_listed_count,
                    )
                transition_started = False

            # ----------------------------------------------------------
            # Step 6: Update source doc_count
            # ----------------------------------------------------------
            total_docs = await self.db.count_documents(source=source_id)
            await self.db.update_source_doc_count(source_id, total_docs)

            # ----------------------------------------------------------
            # Record failed Documents and determine final status
            # ----------------------------------------------------------
            # Every Document failure left is in the ledger, which retries it,
            # so the run is partial and its cursor advances.
            await self._record_failed_items(
                source_id,
                release=release,
                failures=item_failures,
                settled_doc_ids=settled_doc_ids,
                source_activity=source_activity,
            )
            # A conversation the Source cannot read keeps its Support and
            # fails nothing; the run is partial until the user restores
            # access or deselects it.
            unreadable_conversations = family.unreadable_conversations(reprocessing=reprocessing)
            status = "success" if docs_failed == 0 and not unreadable_conversations else "partial"

        except Exception as e:
            logger.error(
                "Sync failed for %s (run_id=%s): %s",
                source_name,
                run_id,
                e,
                exc_info=True,
            )
            status = "failed"
            error_message = str(e)
            try:
                await self._record_failed_items(
                    source_id,
                    release=release,
                    failures=item_failures,
                    settled_doc_ids=settled_doc_ids,
                    source_activity=source_activity,
                )
            except Exception:
                logger.exception("Failed to record the failed Documents of %s", source_id)
            failure_retryable = retries_failure(e, store=self.db)
            acquisition_failed = isinstance(e, (AcquisitionRecordMismatch, AcquisitionFailed))
            if (runtime_bundle := getattr(e, "runtime_bundle", None)) is not None:
                runtime_bundles.append(runtime_bundle)
            if scope_transition is not None and transition_started:
                try:
                    await self.db.fail_projection_scope_transition(
                        scope_transition.id,
                        run_id=transition_run_id,
                        error=error_message,
                    )
                except Exception:
                    logger.exception(
                        "Failed to persist Projection Scope transition failure for %s",
                        scope_transition.id,
                    )

        if self.derivation is not None:
            try:
                await self.derivation.finish_run(source_id)
            except Exception:
                # What the consumer committed and its durable outbox are
                # authoritative. Delivery is run-level and independent of
                # whether later source work completed successfully.
                logger.exception(
                    "Source sync completed with derivation delivery still pending for source %s",
                    source_id,
                )

        # ------------------------------------------------------------------
        # Step 7: Record SyncState and sync_history
        # ------------------------------------------------------------------
        finished_at = datetime.now(timezone.utc)

        if docs_failed > 0 and error_message is None:
            error_message = summarize_failed_documents(docs_failed, failed_docs)
        if unreadable_conversations:
            error_message = " ".join(
                part for part in (error_message, summarize_unreadable_conversations(unreadable_conversations)) if part
            )

        # The family moves the incremental cursor (see
        # CollectionFamily.cursor). A reprocess or a replay reads nothing new
        # from the provider, so the cursor stays where the last sync left it.
        previous_sync_at = existing_state.last_sync_at if existing_state else None
        if reprocessing or replaying:
            sync_at = previous_sync_at
        else:
            sync_at = family.cursor(
                status=status,
                started_at=started_at,
                previous=previous_sync_at,
                transition=scope_transition,
                transition_completed=transition_completed,
            )

        sync_state = SyncState(
            source=source_id,
            last_sync_at=sync_at,
            last_sync_status=status,
            docs_processed=docs_processed,
            docs_updated=docs_updated,
            docs_failed=docs_failed,
            memories_extracted=memories_extracted,
            skipped_reading_group_count=skipped_reading_group_count,
            error_message=error_message,
            failed_docs=failed_docs,
            failure_retryable=failure_retryable,
            acquisition_failed=acquisition_failed,
            absence_check_skipped_reason=absence_check_skipped_reason,
            unlisted_present_count=unlisted_present_count,
            runtime_bundles=tuple(runtime_bundles),
        )

        if record_terminal_result:
            await self.db.record_source_sync_result(
                sync_state,
                started_at=started_at,
                finished_at=finished_at,
                run_id=run_id,
            )
            if self.runtime_event_trace_sink is not None:
                assessment_sink = assessment_sink_for_runtime_sink(
                    self.runtime_event_trace_sink
                )
                for bundle in sync_state.runtime_bundles:
                    publish_runtime_events(self.runtime_event_trace_sink, bundle.events)
                    publish_agent_assessments(
                        assessment_sink,
                        bundle.assessments,
                        bundle.events,
                    )

        if progress_callback:
            progress_callback(
                {
                    "phase": "complete",
                    "current": total_item_count,
                    "total": total_item_count,
                    "title": None,
                }
            )

        materialized_item_count = len(items) if "items" in locals() else 0
        self._process_memory_sample(
            "sync_run_end",
            source_id=source_id,
            run_id=run_id,
            status=status,
            docs_processed=docs_processed,
            docs_updated=docs_updated,
            docs_failed=docs_failed,
            memories_extracted=memories_extracted,
            item_count=total_item_count,
            materialized_item_count=materialized_item_count,
        )

        logger.info(
            "Sync complete for %s (run_id=%s): "
            "%d processed, %d updated, %d failed, "
            "%d memories extracted, %d document parts unread, status=%s",
            source_name,
            run_id,
            docs_processed,
            docs_updated,
            docs_failed,
            memories_extracted,
            skipped_reading_group_count,
            status,
        )

        return sync_state

    async def _record_failed_items(
        self,
        source_id: str,
        *,
        release: str,
        failures: Mapping[str, RunItemFailure],
        settled_doc_ids: set[str],
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        """Record this run's failed Documents in the failure ledger and drop the settled ones.

        A Document that committed, or that left the Source, leaves the ledger;
        a failed Document's row records this failure and its release. Each
        write commits only while the run holds its Source activity lease.
        """

        ledger = {
            failure.document_id: failure
            for failure in await self.db.list_source_item_failures(source_id=source_id)
        }
        failed_at = datetime.now(timezone.utc)
        for document_id, failure in sorted(failures.items()):
            await self.db.upsert_source_item_failure(
                SourceItemFailure.recorded(
                    ledger.get(document_id),
                    failure,
                    source_id=source_id,
                    release=release,
                    failed_at=failed_at,
                ),
                source_activity=source_activity,
            )
        settled = (settled_doc_ids - set(failures)) & set(ledger)
        if settled:
            await self.db.delete_source_item_failures(source_id, settled, source_activity=source_activity)
            logger.info("%d failed Document(s) of %s committed or left the Source", len(settled), source_id)

    async def _converge_deferred_projected_lifecycle(
        self,
        results: list[dict[str, Any]],
        *,
        additional_source_unit_ids: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        """Commit same-run deferred intents without repeating semantic work.

        Only an intent whose blockers are all Units of this run, or Units this
        run removed, is retried. An intent still deferred afterwards has failed
        for good unless it waits, directly or through another deferred intent,
        on a Unit outside that set: only the caller's later removal of such a
        Unit can still unblock it, so that intent is left pending.
        """

        run_source_unit_ids = {
            str(result["source_unit_id"])
            for result in results
            if result.get("source_unit_id")
        } | set(additional_source_unit_ids)
        pending = {
            str(result["source_unit_id"]): result
            for result in results
            if result.get("deferred_lifecycle") is not None
            and result.get("source_unit_id")
            and set(result["deferred_lifecycle"].handle.blocking_source_unit_ids).issubset(run_source_unit_ids)
        }
        if not pending:
            return

        await self._retry_deferred_projected_lifecycle(pending, run_source_unit_ids)
        _fail_deferred_commits_nothing_can_unblock(results, run_source_unit_ids)

    async def _retry_deferred_projected_lifecycle(
        self, pending: dict[str, dict[str, Any]], run_source_unit_ids: set[str],
    ) -> None:
        """Retry eligible intents in rounds while each round commits at least one."""
        attempt_budget = min(
            MAX_LIFECYCLE_CONVERGENCE_ROUNDS * len(pending),
            MAX_LIFECYCLE_CONVERGENCE_ATTEMPTS,
        )
        attempts = 0
        for round_index in range(MAX_LIFECYCLE_CONVERGENCE_ROUNDS):
            if not pending or attempts >= attempt_budget:
                break
            successful = 0
            for source_unit_id in sorted(tuple(pending)):
                if attempts >= attempt_budget:
                    break
                result = pending[source_unit_id]
                deferred = result["deferred_lifecycle"]
                try:
                    assert self.derivation is not None
                    outcome = await self.derivation.retry_deferred(
                        deferred,
                        eligible_source_unit_ids=run_source_unit_ids,
                    )
                except DerivationDeferred as exc:
                    attempts += 1
                    result["deferred_lifecycle"] = exc
                    result["runtime_bundle"] = exc.runtime_bundle
                    continue
                except Exception as exc:
                    if bool(getattr(exc, "commit_attempted", True)):
                        attempts += 1
                    result["deferred_lifecycle"] = None
                    result["terminal_error"] = retained_error(exc)
                    result["terminal_failure"] = exc
                    result["runtime_bundle"] = getattr(
                        exc,
                        "runtime_bundle",
                        result.get("runtime_bundle"),
                    )
                    pending.pop(source_unit_id)
                    continue

                attempts += 1
                result["processed"] = True
                result["updated"] = True
                result["memories_extracted"] = outcome.memories_extracted
                result["failed"] = False
                result["deferred_lifecycle"] = None
                result["runtime_bundle"] = None
                pending.pop(source_unit_id)
                successful += 1
            if successful == 0:
                break

    # ==================================================================
    # Private: _process_item
    # ==================================================================

    @asynccontextmanager
    async def _source_unit_diagnostics(
        self,
        diagnostics: UnitDiagnostics,
        *,
        source_id: str,
        run_id: str | None,
        doc_id: str,
    ):
        collector = StructuredLlmMetricsCollector()
        started = asyncio.get_running_loop().time()
        try:
            with structured_llm_metrics_scope(collector):
                yield diagnostics
        except DerivationDeferred:
            diagnostics.status = "prepared"
            raise
        except BaseException as exc:
            diagnostics.status = "failed"
            diagnostics.error_class = type(exc).__name__
            error_code = getattr(exc, "error_code", None)
            diagnostics.error_code = error_code if isinstance(error_code, str) else None
            raise
        finally:
            if diagnostics.source_unit_id is not None:
                try:
                    await self._record_source_unit_llm_summary(
                        collector=collector,
                        source_unit_id=diagnostics.source_unit_id,
                        source_id=source_id,
                        run_id=run_id,
                        doc_id=doc_id,
                        source_unit_elapsed_ms=max(0, round((asyncio.get_running_loop().time() - started) * 1000)),
                        ok=diagnostics.status != "failed",
                        error_class=diagnostics.error_class,
                        error_code=diagnostics.error_code,
                        status=diagnostics.status,
                    )
                except Exception:
                    logger.warning("Failed to record Source Unit LLM summary", exc_info=True)

    async def _process_item(
        self,
        gene: Gene,
        item: ContentItem,
        source_name: str,
        source_id: str,
        run_id: str | None = None,
        progress_callback: Callable[[dict], None] | None = None,
        force_reprocess: bool = False,
        projection_scope: dict[str, object] | None = None,
        scope_transition: dict[str, object] | None = None,
        projection_access_context: dict[str, object] | None = None,
        scope_transition_id: str | None = None,
        source_activity: SourceActivityLease | None = None,
        lifecycle_execution_owner_id: str | None = None,
        lifecycle_attempt_count: int = 1,
        source_unit_target_callback: Callable[[str, str], None] | None = None,
        recovered_deferred_targets: frozenset[tuple[str, str]] = frozenset(),
        reprocessing: bool = False,
        stored_document: StoredSourceDocument | None = None,
        diagnostics: UnitDiagnostics | None = None,
    ) -> dict:
        """Process one Document; ``diagnostics`` records its Source Unit and the step that ran last.

        ``scope_transition_id`` names the open scope transition whose member
        the Document becomes when it commits.
        """

        doc_id = item.item_id
        self._process_memory_sample("document_wait_start", source_id=source_id, run_id=run_id, doc_id=doc_id)
        lifecycle_error: Exception | None = None
        diagnostics = diagnostics or UnitDiagnostics(stage="fetch")

        async with self._document_lifecycle_slot(source_id, doc_id) as document_queue_wait_ms:
            self._process_memory_sample(
                "document_lifecycle_enter",
                source_id=source_id,
                run_id=run_id,
                doc_id=doc_id,
                document_queue_wait_ms=document_queue_wait_ms,
            )
            try:
                async with self._source_unit_diagnostics(
                    diagnostics,
                    source_id=source_id,
                    run_id=run_id,
                    doc_id=doc_id,
                ):
                    result = await self._process_item_admitted(
                        gene=gene,
                        item=item,
                        source_name=source_name,
                        source_id=source_id,
                        run_id=run_id,
                        progress_callback=progress_callback,
                        force_reprocess=force_reprocess,
                        projection_scope=projection_scope,
                        scope_transition=scope_transition,
                        projection_access_context=projection_access_context,
                        scope_transition_id=scope_transition_id,
                        source_activity=source_activity,
                        lifecycle_execution_owner_id=lifecycle_execution_owner_id,
                        lifecycle_attempt_count=lifecycle_attempt_count,
                        source_unit_target_callback=source_unit_target_callback,
                        recovered_deferred_targets=recovered_deferred_targets,
                        source_unit_id_callback=diagnostics.bind_source_unit,
                        reprocessing=reprocessing,
                        stored_document=stored_document,
                        diagnostics=diagnostics,
                    )
                    if result.get("recovered_deferred_target") is not None:
                        diagnostics.status = "prepared"
                    else:
                        diagnostics.status = "committed"
                return result
            except Exception as exc:
                lifecycle_error = exc
                raise
            finally:
                lifecycle_ok = diagnostics.status != "failed"
                self._process_memory_sample(
                    "document_lifecycle_exit",
                    source_id=source_id,
                    run_id=run_id,
                    doc_id=doc_id,
                    ok=lifecycle_ok,
                    error=lifecycle_error,
                )
                reclaim_result = self.process_memory_reclaimer.reclaim()
                self._process_memory_sample(
                    "document_memory_reclaimed",
                    source_id=source_id,
                    run_id=run_id,
                    doc_id=doc_id,
                    ok=lifecycle_ok,
                    error=lifecycle_error,
                    **reclaim_result,
                )

    async def _project_fetched_item(
        self,
        *,
        gene: Gene,
        item: ContentItem,
        raw: RawContent,
        normalized: NormalizedContent,
        source_id: str,
        source_type: str,
        projection_scope: dict[str, object] | None,
        scope_transition: dict[str, object] | None,
        projection_access_context: dict[str, object] | None,
    ) -> tuple[SourceProjection, tuple[StoredSourceArtifact, ...]]:
        """Project fetched content onto its Source Unit and store the Artifacts it returned.

        The Unit is the Document's current Unit, a historical Unit it returns
        to during a scope transition, or the predecessor of an attested rename.
        """

        stored_source_artifacts: tuple[StoredSourceArtifact, ...] = ()
        async with self._db_lock:
            persisted_source_unit = await self.db.find_source_unit_by_document_id(
                source_id,
                item.item_id,
                current_only=True,
            )
            historical_source_unit = (
                None
                if persisted_source_unit is not None
                else await self.db.find_source_unit_by_document_id(
                    source_id,
                    item.item_id,
                )
            )
        probe_scope: dict[str, object] = {
            "configured_scope": dict(projection_scope or {}),
            "document_id": item.item_id,
        }
        if persisted_source_unit is not None:
            # Document lineage is the durable identity bridge after an
            # attested rename: later items of the Document, which no longer
            # name their predecessor, reuse the Unit's id and provider key.
            probe_scope.update(
                {
                    "source_unit_id": persisted_source_unit.id,
                    "source_unit_provider_key": persisted_source_unit.provider_key,
                }
            )
        elif historical_source_unit is not None:
            scope_identity_probe = (
                await self.source_projection_adapter.project(
                    ProjectionEnvelope(
                        request=ProjectionRequest(
                            run_id="projection-scope-identity-probe",
                            source_id=source_id,
                            source_type=source_type,
                            scope=probe_scope,
                            run_mode=ProjectionRunMode.FULL_SNAPSHOT,
                            scope_transition=scope_transition,
                            access_context=dict(projection_access_context or {}),
                        ),
                        item=item,
                        raw=raw,
                        normalized=normalized,
                    )
                )
                if scope_transition is not None
                else None
            )
            if (
                scope_identity_probe is not None
                and scope_identity_probe.source_units[0].provider_key == historical_source_unit.provider_key
            ):
                # Re-entry during an explicit selector transition keeps the
                # provider's stable identity. This includes ref A -> B -> A;
                # absence/reappearance in an unchanged scope remains a new
                # incarnation unless the provider attests a rename.
                persisted_source_unit = historical_source_unit
                probe_scope.update(
                    {
                        "source_unit_id": historical_source_unit.id,
                        "source_unit_provider_key": historical_source_unit.provider_key,
                    }
                )
            else:
                # Reusing a historical locator after its former Unit moved is
                # a new incarnation, not a move back. Seed a distinct identity
                # once; subsequent snapshots bind through the current row.
                probe_scope["source_unit_incarnation"] = f"{historical_source_unit.id}:{item.version}"
        projection_probe = await self.source_projection_adapter.project(
            ProjectionEnvelope(
                request=ProjectionRequest(
                    run_id="projection-probe",
                    source_id=source_id,
                    source_type=source_type,
                    scope=probe_scope,
                    run_mode=ProjectionRunMode.FULL_SNAPSHOT,
                    scope_transition=scope_transition,
                    access_context=dict(projection_access_context or {}),
                ),
                item=item,
                raw=raw,
                normalized=normalized,
            )
        )
        if persisted_source_unit is None and item.renamed_from is not None:
            async with self._db_lock:
                predecessor_unit = await self.db.find_source_unit_by_document_id(
                    source_id,
                    item.renamed_from,
                    current_only=True,
                )
            if predecessor_unit is not None:
                # An attested rename continues the predecessor's Unit.
                persisted_source_unit = predecessor_unit
                probe_scope.update(
                    {
                        "source_unit_id": predecessor_unit.id,
                        "source_unit_provider_key": predecessor_unit.provider_key,
                    }
                )
                projection_probe = await self.source_projection_adapter.project(
                    ProjectionEnvelope(
                        request=ProjectionRequest(
                            run_id="projection-probe",
                            source_id=source_id,
                            source_type=source_type,
                            scope=probe_scope,
                            run_mode=ProjectionRunMode.FULL_SNAPSHOT,
                            scope_transition=scope_transition,
                            access_context=dict(projection_access_context or {}),
                        ),
                        item=item,
                        raw=raw,
                        normalized=normalized,
                    )
                )
        source_unit = projection_probe.source_units[0]

        # Artifact identity belongs to the immutable Source Unit, not to its
        # current document locator. Jira issue keys and repository paths can
        # change while the provider-native unit remains the same. Materialize
        # only after the identity probe, then rebuild the authoritative probe
        # with the revision-pinned Artifact observations.
        if raw.artifacts:
            stored_source_artifacts = await materialize_source_artifacts(
                source_id=source_id,
                source_unit_key=source_unit.id,
                artifacts=raw.artifacts,
                store=self.doc_store,
                open_artifact=gene.open_source_artifact,
            )
        if stored_source_artifacts:
            probe_scope.update(
                {
                    "source_unit_id": source_unit.id,
                    "source_unit_provider_key": source_unit.provider_key,
                }
            )
            projection_probe = await self.source_projection_adapter.project(
                ProjectionEnvelope(
                    request=ProjectionRequest(
                        run_id="projection-probe",
                        source_id=source_id,
                        source_type=source_type,
                        scope=probe_scope,
                        run_mode=ProjectionRunMode.FULL_SNAPSHOT,
                        scope_transition=scope_transition,
                        access_context=dict(projection_access_context or {}),
                    ),
                    item=item,
                    raw=raw,
                    normalized=normalized,
                    artifacts=stored_source_artifacts,
                )
            )
            source_unit = projection_probe.source_units[0]

        return projection_probe, stored_source_artifacts

    async def _process_item_admitted(
        self,
        gene: Gene,
        item: ContentItem,
        source_name: str,
        source_id: str,
        run_id: str | None = None,
        progress_callback: Callable[[dict], None] | None = None,
        force_reprocess: bool = False,
        projection_scope: dict[str, object] | None = None,
        scope_transition: dict[str, object] | None = None,
        projection_access_context: dict[str, object] | None = None,
        scope_transition_id: str | None = None,
        source_activity: SourceActivityLease | None = None,
        source_unit_id_callback: Callable[[str], None] | None = None,
        lifecycle_execution_owner_id: str | None = None,
        lifecycle_attempt_count: int = 1,
        source_unit_target_callback: Callable[[str, str], None] | None = None,
        recovered_deferred_targets: frozenset[tuple[str, str]] = frozenset(),
        reprocessing: bool = False,
        stored_document: StoredSourceDocument | None = None,
        diagnostics: UnitDiagnostics | None = None,
    ) -> dict:
        """Process a single content item through the full pipeline.

        ``reprocessing`` processes the Unit as an operator reprocess (see
        :class:`SourceSyncMode`). A ``stored_document`` replaces the provider:
        its stored raw content and committed Artifacts are the input, and
        nothing is fetched or exported. ``diagnostics`` records each step as
        it starts, so a failure names the step it ended.

        Steps:
            1. Fetch raw content
            2. Normalize to markdown
            3. Compare the content hash and inspect stored artifacts
            4. Store new or missing artifacts
            5. Count tokens
            6. Commit the revision: the derivation consumer derives from it and
               commits it with its plan, or the projection alone commits it
            7. Record the changelog

        Returns
        -------
        dict
            Stats: ``{updated, memories_extracted}``.
        """
        doc_id = item.item_id
        diagnostics = diagnostics or UnitDiagnostics()
        stats = {
            "updated": False,
            "memories_extracted": 0,
            "memory_supports_added": 0,
            "memory_supports_updated": 0,
            "memory_supports_removed": 0,
            "source_unit_id": None,
            "recovered_deferred_target": None,
        }

        # ------------------------------------------------------------------
        # 1. Fetch raw content
        # ------------------------------------------------------------------
        diagnostics.stage = "fetch"
        if stored_document is None:
            previous_input = await stored_unit_input(self.db, source_id=source_id, document_id=doc_id)
            item.stored_extra = dict(previous_input.item.extra) if previous_input is not None else {}
        raw = stored_document.raw if stored_document is not None else await gene.fetch(item)
        logger.debug("Fetched %s (%d bytes)", doc_id, len(raw.body))
        self._process_memory_sample(
            "after_fetch",
            source_id=source_id,
            run_id=run_id,
            doc_id=doc_id,
            raw_bytes=len(raw.body),
        )

        # ------------------------------------------------------------------
        # 2. Normalize to markdown, and
        # 3. project provider-native content into stable source lineage.
        #
        # A first in-memory projection gives us the stable Source Unit ID. We
        # then load that unit's current revisions and build the authoritative
        # delta before persisting the projection. No lifecycle decision is
        # allowed to infer deletion from the enclosing sync's item list. A
        # stored input is checked against its committed revision before
        # anything is written, the same check the reprocess preview runs.
        # ------------------------------------------------------------------
        source_metadata = gene.metadata()
        source_type = source_metadata.name
        source_shape = source_metadata.data_shape
        exports_pdf = gene_exports_pdf(gene)
        product_name = source_metadata.display_name
        diagnostics.stage = "normalize"
        if stored_document is not None:
            stored_projection = await project_stored_input(
                stored_document,
                gene=gene,
                projection_adapter=self.source_projection_adapter,
                projection_scope=dict(projection_scope or {}),
                access_context=dict(projection_access_context or {}),
            )
            normalized = stored_projection.normalized
            projection_probe = stored_projection.projection
            stored_source_artifacts = stored_document.artifacts
        else:
            normalized = await gene.normalize(raw)
            require_attested_content(raw, normalized)
            diagnostics.stage = "projection"
            projection_probe, stored_source_artifacts = await self._project_fetched_item(
                gene=gene,
                item=item,
                raw=raw,
                normalized=normalized,
                source_id=source_id,
                source_type=source_type,
                projection_scope=projection_scope,
                scope_transition=scope_transition,
                projection_access_context=projection_access_context,
            )
        source_unit = projection_probe.source_units[0]
        markdown_body = normalized.markdown_body
        empty_content = not markdown_body.strip()
        self._process_memory_sample(
            "after_normalize",
            source_id=source_id,
            run_id=run_id,
            doc_id=doc_id,
            content_chars=len(markdown_body),
        )

        if source_unit_id_callback is not None:
            source_unit_id_callback(source_unit.id)
        stats["source_unit_id"] = source_unit.id

        current_target = (
            source_unit.id,
            projection_probe.source_unit_revisions[0].id,
        )
        if source_unit_target_callback is not None:
            source_unit_target_callback(*current_target)
        if current_target in recovered_deferred_targets:
            stats["recovered_deferred_target"] = current_target
            if progress_callback:
                progress_callback(
                    {
                        "phase": "processing",
                        "event": "document_processed",
                        "title": item.title,
                    }
                )
            logger.info(
                "Reused prepared lifecycle intent for unchanged Source Unit target %s (%s)",
                source_unit.id,
                current_target[1],
            )
            return stats
        if recovered_deferred_targets:
            logger.info(
                "Provider target %s supersedes prepared lifecycle target(s) %s",
                current_target,
                sorted(recovered_deferred_targets),
            )

        projection_run_id = f"{run_id or 'direct'}:{source_unit.id}:{projection_probe.source_unit_revisions[0].id}"
        diagnostics.stage = "projection"
        async with self._db_lock:
            projection = await self.db.get_source_projection(projection_run_id)
            if projection is None:
                prior_unit_revision = await self.db.get_current_source_unit_revision(source_unit.id)
                prior_observation_revisions = await self.db.get_current_source_observation_revisions(source_unit.id)
                stored_observation_revisions = await self.db.get_source_observation_revisions(
                    tuple(revision.id for revision in projection_probe.observation_revisions)
                )
                projection = await self.source_projection_adapter.project(
                    ProjectionEnvelope(
                        request=ProjectionRequest(
                            run_id=projection_run_id,
                            source_id=source_id,
                            source_type=source_type,
                            scope={
                                "configured_scope": dict(projection_scope or {}),
                                "source_unit_id": source_unit.id,
                                "source_unit_provider_key": source_unit.provider_key,
                            },
                            run_mode=(
                                ProjectionRunMode.FULL_SNAPSHOT
                                if prior_unit_revision is None
                                else ProjectionRunMode.DELTA
                            ),
                            scope_transition=scope_transition,
                            access_context=dict(projection_access_context or {}),
                        ),
                        item=item,
                        raw=raw,
                        normalized=normalized,
                        artifacts=stored_source_artifacts,
                        prior_unit_revision=prior_unit_revision,
                        prior_observation_revisions=prior_observation_revisions,
                        stored_observation_revisions=stored_observation_revisions,
                    )
                )

            projection_requires_extraction = projection.deltas[0].requires_extraction
            # Location/access-only and idempotent observations carry no
            # derivation, so their lineage advances without semantic work.
            # Semantic work plans against the committed base. Either way the
            # projection is recorded only after its raw content is stored.
            skip_semantic_work = not projection_requires_extraction and not force_reprocess

            lineage_document_ids = await self.db.list_source_unit_document_ids(source_unit.id)

        lineage_predecessor_docs: list[DocumentRecord] = []
        for lineage_doc_id in lineage_document_ids:
            if lineage_doc_id == doc_id:
                continue
            predecessor = await self.db.get_document(lineage_doc_id)
            if predecessor is not None:
                lineage_predecessor_docs.append(predecessor)

        # The Unit's stored input is what this Source stored when it recorded
        # the committed revision, wherever the Unit's Document was then. Its
        # normalized-content hash decides whether the content changed; the
        # projection delta independently controls semantic work, so a
        # provider revision or location-only move does not trigger extraction.
        new_hash = compute_content_hash(markdown_body)
        async with self._db_lock:
            stored_input = await self.db.get_source_unit_input(source_unit.id)
        existing_hash = stored_input.normalized_content_hash if stored_input is not None else None
        content_unchanged = existing_hash == new_hash
        previous_markdown = (
            self._read_previous_normalized_content(stored_input)
            if existing_hash is not None and existing_hash != new_hash
            else None
        )

        requires_pdf_uri = not raw.authoritative_empty and gene.requires_pdf_artifact(
            item=item,
            stored_input=stored_input,
            existing_hash=existing_hash,
            new_hash=(existing_hash if not projection_requires_extraction else new_hash),
        )

        # ------------------------------------------------------------------
        # 3. Store raw + normalized on disk
        # ------------------------------------------------------------------
        # The stored raw content is the input of the committed Unit revision:
        # a projection that moves the Unit to a new revision stores the raw
        # content it was projected from, even when the normalized markdown is
        # unchanged. Every path stores it under this Source's object keys
        # before the revision is recorded with it, so a failed save fails the
        # Document before anything commits. A reprocess from stored input
        # reads its raw content from storage and keeps the provider exports it
        # cannot repeat; only a changed normalization is stored again. An
        # unchanged revision keeps its stored raw object only while that
        # object holds the bytes this run read, so the stored input is always
        # what the Gene reads today.
        # A stored object is reused only when it is this Document's own
        # object in this Source; any other URI a stored input carries is
        # written again under this Document's keys.
        def own_object(uri: str | None) -> str | None:
            return uri if self.doc_store.belongs_to_document(uri, source_id=source_id, doc_id=doc_id) else None

        reuse_content_artifacts = content_unchanged and (stored_document is not None or not force_reprocess)
        unit_revision_unchanged = (
            projection.deltas[0].previous_unit_revision_id == projection.source_unit_revisions[0].id
        )
        reused_raw: SourceUnitInput | None = None
        raw_sha256 = hashlib.sha256(raw.body).hexdigest()
        if stored_document is not None:
            # A reprocess read these bytes from the stored object.
            reused_raw = stored_document.unit_input
        elif (
            reuse_content_artifacts
            and unit_revision_unchanged
            and stored_input is not None
            and stored_input.raw_content_sha256 == raw_sha256
        ):
            reused_raw = stored_input
        raw_uri = own_object(reused_raw.raw_content_uri) if reused_raw is not None else None
        raw_content_type = reused_raw.raw_content_type if raw_uri and reused_raw is not None else raw.content_type
        norm_uri = (
            own_object(stored_input.normalized_content_uri)
            if reuse_content_artifacts and stored_input is not None
            else None
        )
        stored_content_artifact = False
        if not raw_uri:
            raw_uri = self.doc_store.store_raw(
                source_id=source_id,
                doc_id=doc_id,
                title=item.title,
                content=raw.body,
                content_type=raw.content_type,
            )
            stored_content_artifact = True
        if not norm_uri:
            norm_uri = self.doc_store.store_normalized(
                source_id=source_id,
                doc_id=doc_id,
                title=item.title,
                markdown=markdown_body,
            )
            stored_content_artifact = True
        if stored_content_artifact:
            self._process_memory_sample(
                "after_raw_store",
                source_id=source_id,
                run_id=run_id,
                doc_id=doc_id,
                raw_bytes=len(raw.body),
                content_chars=len(markdown_body),
            )

        # ------------------------------------------------------------------
        # 3b. Export PDF (if gene supports it)
        # ------------------------------------------------------------------
        pdf_uri = (
            own_object(stored_input.pdf_content_uri)
            if (reuse_content_artifacts or stored_document is not None) and stored_input is not None
            else None
        )
        should_export_pdf = (
            stored_document is None
            and not raw.authoritative_empty
            and exports_pdf
            and (force_reprocess or requires_pdf_uri or not pdf_uri)
        )
        if should_export_pdf:
            try:
                pdf_material = await gene.fetch_pdf_material(item)
            except Exception as e:
                if requires_pdf_uri:
                    raise RuntimeError(f"{product_name} PDF export failed for {item.title}: {e}") from e
                logger.warning("PDF export failed for %s: %s", item.title, e)
                pdf_material = None
            pdf_bytes = await gene.render_pdf(pdf_material) if pdf_material is not None else None
            if pdf_bytes and len(pdf_bytes) > 100:
                pdf_uri = self.doc_store.store_raw(
                    source_id=source_id,
                    doc_id=doc_id,
                    title=item.title,
                    content=pdf_bytes,
                    content_type="application/pdf",
                    extension=".pdf",
                )
                logger.info("Stored PDF for %s (%d bytes)", item.title, len(pdf_bytes))
            elif requires_pdf_uri:
                raise RuntimeError(f"{product_name} PDF export did not produce a PDF for {item.title}")
            self._process_memory_sample(
                "after_pdf_export",
                source_id=source_id,
                run_id=run_id,
                doc_id=doc_id,
                pdf_bytes=len(pdf_bytes) if pdf_bytes else 0,
            )

        token_count = _count_tokens(markdown_body)
        now = datetime.now(timezone.utc)
        source_row = await self.db.get_source(source_id)
        binding = source_row.get("project_binding") if source_row else None
        project_key = resolve_project_key(
            binding,
            item_field_value=item.space_or_project,
            repo=None,
            workspace=None,
        )
        doc_record = DocumentRecord(
            doc_id=doc_id,
            source=source_id,
            source_url=item.source_url,
            title=item.title,
            space_or_project=item.space_or_project,
            author=item.author,
            last_modified=item.last_modified,
            labels=item.labels,
            version=item.version,
            content_hash=new_hash,
            token_count=token_count,
            last_synced=now,
            client=normalized.source_semantics.get("client") or None,
            item_extra=dict(item.extra),
        )
        unit_input = SourceUnitInput(
            source_unit_id=source_unit.id,
            unit_revision_id=projection.source_unit_revisions[0].id,
            source_id=source_id,
            document_id=doc_id,
            item=item,
            raw_content_uri=raw_uri,
            raw_content_type=raw_content_type,
            raw_content_sha256=raw_sha256,
            normalized_content_uri=norm_uri,
            normalized_content_hash=new_hash,
            pdf_content_uri=pdf_uri,
        )

        if skip_semantic_work:
            stats["updated"] = not content_unchanged
            await self._record_projection(
                projection,
                document=doc_record,
                unit_input=unit_input,
                source_activity=source_activity,
                scope_transition_id=scope_transition_id,
            )
            await self._finalize_projected_document_moves(
                predecessor_docs=lineage_predecessor_docs,
                current_doc_id=doc_id,
                source_id=source_id,
                source_unit_id=source_unit.id,
                source_activity=source_activity,
            )

            if progress_callback:
                progress_callback(
                    {
                        "phase": "processing",
                        "event": "document_processed",
                        "title": item.title,
                    }
                )
            logger.debug("Skipping semantic work for projected no-op %s (%s)", item.title, doc_id)
            return stats

        stats["updated"] = True

        # Determine change type for changelog
        change_type = "updated" if existing_hash is not None else "created"
        previous_version = stored_input.item.version if stored_input is not None else None
        update_plan: DocumentUpdatePlan | None = None
        if change_type == "updated":
            update_plan = plan_document_update(
                previous_content=previous_markdown,
                updated_content=markdown_body,
                data_shape=source_shape,
            )
        empty = empty_content and not stored_source_artifacts

        if self.derivation is None:
            # With no consumer, the projection alone commits the revision:
            # it becomes current and its Source Passages are replaced.
            await self._record_projection(
                projection,
                document=doc_record,
                unit_input=unit_input,
                source_activity=source_activity,
                scope_transition_id=scope_transition_id,
            )
        else:
            repo_identifier = normalized.source_semantics.get("repo_identifier")
            outcome = await self.derivation.commit_revision(
                StagedRevision(
                    run=self._run_context(
                        source_id=source_id,
                        run_id=run_id,
                        source_activity=source_activity,
                        lifecycle_execution_owner_id=lifecycle_execution_owner_id,
                    ),
                    projection=projection,
                    document=doc_record,
                    unit_input=unit_input,
                    source_type=source_type,
                    content=markdown_body,
                    empty=empty,
                    project_key=project_key,
                    repo_identifier=(str(repo_identifier) if repo_identifier is not None else None),
                    source_updated_at=_source_updated_at(normalized.source_semantics),
                    update_plan=update_plan,
                    previous_version=previous_version,
                    previous_content_hash=existing_hash,
                    reprocess=force_reprocess,
                    without_baseline=reprocessing,
                    lifecycle_attempt_count=lifecycle_attempt_count,
                    scope_transition_id=scope_transition_id,
                    diagnostics=diagnostics,
                )
            )
            stats["memories_extracted"] = outcome.memories_extracted
            stats["memory_supports_removed"] = outcome.memory_supports_removed

        if empty:
            change_summary = f"Document '{item.title}' is now empty."
        elif change_type == "created":
            change_summary = f"New document: {item.title}"
        else:
            change_summary = f"Updated: {item.title}"
        changelog_entry = ChangelogEntry(
            id=None,
            doc_id=doc_id,
            change_type=change_type,
            previous_version=previous_version,
            current_version=item.version,
            content_diff=None,
            ai_change_summary=change_summary,
            detected_at=now,
            title=item.title,
            source=source_id,
        )

        async with self._db_lock:
            await self._insert_changelog(changelog_entry)

        await self._finalize_projected_document_moves(
            predecessor_docs=lineage_predecessor_docs,
            current_doc_id=doc_id,
            source_id=source_id,
            source_unit_id=source_unit.id,
            source_activity=source_activity,
        )

        if progress_callback:
            progress_callback(
                {
                    "phase": "processing",
                    "event": "document_processed",
                    "title": item.title,
                }
            )

        if empty:
            logger.info(
                "Reconciled explicit empty Source Observation for %s (%s)",
                item.title,
                doc_id,
            )
        else:
            logger.info(
                "Processed %s (%s): %s, %d memories inserted, %d source supports added",
                item.title,
                doc_id,
                change_type,
                stats["memories_extracted"],
                stats["memory_supports_added"],
            )

        return stats

    async def _record_projection(
        self,
        projection: SourceProjection,
        *,
        document: DocumentRecord,
        unit_input: SourceUnitInput,
        source_activity: SourceActivityLease | None,
        scope_transition_id: str | None,
    ) -> None:
        """Commit a revision with no derivation: the projection, then its Document."""

        async with self._db_lock:
            await self.db.record_source_projection(
                projection,
                unit_input=unit_input,
                source_activity=source_activity,
                scope_transition_id=scope_transition_id,
            )
            await self.db.upsert_document(
                document,
                require_configured_source=True,
                source_activity=source_activity,
            )

    def _read_previous_normalized_content(self, stored_input: SourceUnitInput | None) -> str | None:
        """Read the normalized markdown of the Unit's stored input before this sync overwrites it.

        Only an object stored under the input's own Source and Document keys
        holds this Unit's previous content; for any other URI the update has
        no previous content to compare against.
        """
        if stored_input is None or not self.doc_store.belongs_to_document(
            stored_input.normalized_content_uri,
            source_id=stored_input.source_id,
            doc_id=stored_input.document_id,
        ):
            return None

        try:
            return self.doc_store.read_normalized(str(stored_input.normalized_content_uri))
        except Exception as e:
            logger.warning("Failed to read previous normalized content via document store: %s", e)
            return None

    async def _record_source_unit_llm_summary(
        self,
        *,
        collector: StructuredLlmMetricsCollector,
        source_unit_id: str,
        source_id: str,
        run_id: str | None,
        doc_id: str,
        source_unit_elapsed_ms: int,
        ok: bool,
        error_class: str | None,
        error_code: str | None = None,
        status: str | None = None,
    ) -> None:
        """Emit one content-free LLM aggregate for a completed Source Unit scope."""

        summary = collector.summary(
            source_unit_elapsed_ms=source_unit_elapsed_ms,
        )
        outcome = status or ("committed" if ok else "failed")
        payload = {
            "event": "source_unit_llm_summary",
            "source_id": source_id,
            "source_unit_id": source_unit_id,
            "run_id": run_id,
            "doc_id": doc_id,
            "ok": ok,
            "status": outcome,
            "error_class": error_class,
            "error_code": error_code,
            **summary.to_payload(),
        }
        logger.info(
            "source_unit_llm_summary %s",
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
        )
        if self.derivation is not None:
            await self.derivation.record_unit_summary(
                UnitSummary(
                    source_id=source_id,
                    source_unit_id=source_unit_id,
                    run_id=run_id,
                    doc_id=doc_id,
                    status=outcome,
                    error_class=error_class,
                    error_code=error_code,
                    payload=summary.to_payload(),
                )
            )

    async def _finalize_projected_document_moves(
        self,
        *,
        predecessor_docs: list[DocumentRecord],
        current_doc_id: str,
        source_id: str,
        source_unit_id: str,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        """Atomically rebind this Source's provenance, then remove its obsolete document aliases."""
        if not predecessor_docs:
            return
        for predecessor in predecessor_docs:
            if predecessor.doc_id == current_doc_id:
                continue
            await self._delete_document(
                predecessor.doc_id,
                DocumentDeletion(
                    source_id=source_id,
                    kind="source_unit_move",
                    source_unit_id=source_unit_id,
                    successor_doc_id=current_doc_id,
                    context={
                        "deletion_kind": "source_unit_move",
                        "reason": "stable Source Unit moved to a new document locator",
                        "source_unit_id": source_unit_id,
                        "successor_doc_id": current_doc_id,
                    },
                    source_activity=source_activity,
                ),
            )

    async def _delete_document(self, doc_id: str, deletion: DocumentDeletion) -> None:
        """Remove one Source's copy of a Document, through the consumer when there is one."""

        if self.derivation is not None:
            await self.derivation.delete_document(doc_id, deletion)
            return
        # Without a consumer the Memories an earlier release derived stay as
        # dormant rows (ADR 0062 §3), and this Source transaction keeps them
        # consistent, as Source removal does: a move rebinds their provenance
        # to the successor, and a removal releases the Unit's Support.
        if deletion.successor_doc_id is not None:
            await self.db.rebind_projected_document_support(
                doc_id,
                deletion.successor_doc_id,
                source_id=deletion.source_id,
                source_activity=deletion.source_activity,
            )
        else:
            # Each step converges when retried: a removal whose deletion failed
            # finds no Support left to release on the next run.
            retired = await self.db.release_removed_unit_memory_support(
                source_id=deletion.source_id,
                source_unit_id=deletion.source_unit_id,
                doc_id=doc_id,
                source_activity=deletion.source_activity,
            )
            if retired:
                logger.info(
                    "Retired %d dormant Memories that only removed document %s supported: %s",
                    len(retired),
                    doc_id,
                    ", ".join(retired),
                )
        await self.db.delete_projected_document(
            doc_id,
            source_id=deletion.source_id,
            source_activity=deletion.source_activity,
        )

    # ==================================================================
    # Private: deletion detection
    # ==================================================================

    async def _detect_deletions(
        self,
        source_id: str,
        source_type: str,
        source_name: str,
        run_id: str,
        lifecycle_cycle_id: str,
        removals: Mapping[str, SourceRemoval],
        source_filter_summary: str | None,
        source_activity: SourceActivityLease | None = None,
    ) -> tuple[int, list[RunItemFailure], set[str]]:
        """Remove the held Documents this run proved removable.

        For each document, build an explicit Source Unit tombstone carrying its
        removal reason, let the derivation consumer apply it, when there is
        one, record the tombstone, and then remove document storage unless the
        consumer still needs the Document. The deletion context records the
        reason and the evidence that allowed it.

        Returns the count, failures, and Source Units whose tombstones committed.
        """
        if not removals:
            return 0, [], set()

        logger.info(
            "Detected %d deletions for source %s",
            len(removals),
            source_id,
        )

        deleted_count = 0
        failed_deletions: list[RunItemFailure] = []
        tombstoned_source_unit_ids: set[str] = set()
        for doc_id in sorted(removals):
            title = doc_id
            try:
                # Get existing document info before deletion
                existing_doc = await self.db.get_document(doc_id)
                if existing_doc is None:
                    logger.info(
                        "Document %s was already removed by a completed Source Unit move",
                        doc_id,
                    )
                    deleted_count += 1
                    continue

                source_unit = await self.db.find_source_unit_by_document_id(source_id, doc_id)
                if source_unit is None:
                    raise RuntimeError("source absence cannot be reconciled without persisted Source Unit lineage")
                lineage_document_ids = await self.db.list_source_unit_document_ids(source_unit.id)
                current_document_id = lineage_document_ids[0] if lineage_document_ids else doc_id
                if current_document_id != doc_id:
                    current_document = await self.db.get_document(current_document_id)
                    if current_document is not None:
                        await self._delete_document(
                            doc_id,
                            DocumentDeletion(
                                source_id=source_id,
                                kind="source_unit_move",
                                source_unit_id=source_unit.id,
                                successor_doc_id=current_document_id,
                                context={
                                    "deletion_kind": "source_unit_move",
                                    "reason": "historical document locator is no longer current",
                                    "source_unit_id": source_unit.id,
                                    "successor_doc_id": current_document_id,
                                },
                                source_activity=source_activity,
                            ),
                        )
                        logger.info(
                            "Removed historical document locator %s after move to %s",
                            doc_id,
                            current_document_id,
                        )
                        deleted_count += 1
                        continue

                # Record deletion in changelog
                now = datetime.now(timezone.utc)
                title = existing_doc.title if existing_doc else doc_id
                changelog_entry = ChangelogEntry(
                    id=None,
                    doc_id=doc_id,
                    change_type="deleted",
                    previous_version=(existing_doc.version if existing_doc else None),
                    current_version=None,
                    content_diff=None,
                    ai_change_summary=(f"Document '{title}' was deleted from source."),
                    detected_at=now,
                    title=title,
                    source=source_id,
                )
                async with self._db_lock:
                    await self._insert_changelog(changelog_entry)

                prior_unit_revision = await self.db.get_current_source_unit_revision(source_unit.id)
                if prior_unit_revision is None:
                    raise RuntimeError("source absence cannot be reconciled without a current Source Unit revision")
                prior_observation_revisions = await self.db.get_current_source_observation_revisions(source_unit.id)
                removal = removals[doc_id]
                tombstone = project_source_unit_tombstone(
                    source_type=source_type,
                    run_id=(f"{run_id}:tombstone:{uuid.uuid5(uuid.NAMESPACE_URL, f'{source_id}:{doc_id}').hex}"),
                    source_unit=source_unit,
                    prior_unit_revision=prior_unit_revision,
                    prior_observation_revisions=prior_observation_revisions,
                    reason=removal.reason.value,
                )
                target_revision = tombstone.source_unit_revisions[0]
                can_delete_document = (
                    (
                        await self.derivation.remove_unit(
                            tombstone,
                            doc_id=doc_id,
                            lifecycle_cycle_id=lifecycle_cycle_id,
                            source_activity=source_activity,
                        )
                    ).can_delete_document
                    if self.derivation is not None
                    else True
                )
                await self.db.record_source_projection(
                    tombstone,
                    source_activity=source_activity,
                )
                tombstoned_source_unit_ids.add(source_unit.id)
                if can_delete_document:
                    await self._delete_document(
                        doc_id,
                        DocumentDeletion(
                            source_id=source_id,
                            kind="source_removal",
                            source_unit_id=source_unit.id,
                            context={
                                "deletion_kind": "source_removal",
                                "reason": removal.reason.value,
                                "evidence": removal.evidence,
                                "source_filter_summary": source_filter_summary,
                                "source_unit_id": source_unit.id,
                                "target_unit_revision_id": target_revision.id,
                            },
                            source_activity=source_activity,
                        ),
                    )
                else:
                    logger.warning(
                        "Retained removed document %s while other document support remains",
                        doc_id,
                    )

                logger.info("Reconciled removed document %s (%s)", doc_id, title)
                deleted_count += 1

            except Exception as e:
                logger.error(
                    "Error handling deletion of %s: %s",
                    doc_id,
                    e,
                )
                failed_deletions.append(
                    run_item_failure(e, document_id=doc_id, title=title, stage=REMOVAL_STAGE, store=self.db)
                )

        return deleted_count, failed_deletions, tombstoned_source_unit_ids

    # ==================================================================
    # Private: helpers
    # ==================================================================

    async def _get_indexed_doc_ids(self, source_id: str) -> set[str]:
        """The Documents the Source holds: those with a current Source Unit."""
        return await self.db.list_indexed_doc_ids(source_id)

    async def _insert_changelog(self, entry: ChangelogEntry) -> None:
        """Record a Document change; the changelog is an audit trail, so a failure does not fail the sync."""
        try:
            await self.db.insert_changelog(entry)
        except Exception as e:
            logger.error(
                "Failed to insert changelog for %s: %s",
                entry.doc_id,
                e,
            )
