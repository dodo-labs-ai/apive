"""The seam between Source sync and what a deployment derives from Source Units.

Sync fetches, normalizes, stores and projects each Source Unit. A
:class:`DerivationConsumer` derives from the projected revision and commits it
with its own plan; with no consumer, or one that does not derive from the
run's Source, sync records the projection alone, which makes the revision
current and replaces its Source Passages. The composition
root decides whether a consumer exists (OSS ADR 0062).

The consumer reports failures with :class:`DerivationError`, and a commit
that waits on another Unit of the same run with :class:`DerivationDeferred`,
so that sync classifies and retries them without importing the consumer.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from apive.llm.structured import failure_retryable
from apive.sources.item_failures import RunItemFailure

if TYPE_CHECKING:
    from apive.models import ContentItem, DocumentRecord, SourceUnitInput
    from apive.pipeline.document_update import DocumentUpdatePlan
    from apive.sources.activity import SourceActivityLease
    from apive.sources.projection import ProjectionScopeTransition, SourceProjection

__all__ = [
    "DeferredCommit",
    "DerivationConsumer",
    "DerivationDeferred",
    "DerivationError",
    "DerivationFailed",
    "DerivationInspector",
    "DocumentDeletion",
    "RemovalOutcome",
    "ResumeOutcome",
    "StagedRevision",
    "SyncRunContext",
    "UnitDiagnostics",
    "UnitEstimate",
    "UnitOutcome",
    "UnitSummary",
    "retained_error",
    "run_item_failure",
]

MAX_RETAINED_ERROR_CHARS = 512


class DerivationError(RuntimeError):
    """A failed derivation or commit, carrying its content-free runtime bundle.

    ``retryable`` classifies the failure it wraps, ``commit_attempted`` says
    whether a commit ran, and ``stage`` names the step that failed when the
    consumer knows it. The failure it wraps is its ``__cause__``.
    """

    def __init__(
        self,
        message: str,
        runtime_bundle: Any = None,
        *,
        retryable: bool = True,
        commit_attempted: bool = True,
        stage: str | None = None,
    ) -> None:
        super().__init__(message)
        self.runtime_bundle = runtime_bundle
        self.retryable = retryable
        self.commit_attempted = commit_attempted
        self.stage = stage


class DeferredCommit(Protocol):
    """A prepared commit that waits on other Source Units; opaque to sync."""

    @property
    def source_unit_id(self) -> str: ...

    @property
    def blocking_source_unit_ids(self) -> tuple[str, ...]: ...


class DerivationDeferred(DerivationError):
    """A commit that waits on other Units of the same run; not a failure.

    Sync retries it through :meth:`DerivationConsumer.retry_deferred` once the
    Units in ``handle.blocking_source_unit_ids`` have committed or been
    removed in the same run.
    """

    def __init__(
        self,
        message: str,
        runtime_bundle: Any = None,
        *,
        handle: DeferredCommit,
        stage: str | None = None,
    ) -> None:
        super().__init__(message, runtime_bundle, retryable=False, stage=stage)
        self.handle = handle


class DerivationFailed(RuntimeError):
    """Derivation exhausted its own retry policy; the run does not process the Document again.

    ``error_code`` is the content-free code of the failure, when derivation
    reported one.
    """

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


def retained_error(exc: BaseException) -> str:
    """Project an exception into bounded state without retaining its traceback."""

    if len(exc.args) == 1 and isinstance(exc.args[0], str):
        detail = exc.args[0]
        if 0 < len(detail) <= MAX_RETAINED_ERROR_CHARS:
            stripped = detail.strip()
            if stripped:
                return stripped
    return f"{type(exc).__name__}: error details omitted"


def _failure_stage(exc: BaseException, stage: str) -> str:
    """The step at which a Document failed: the consumer's own stage when it reports one."""

    if isinstance(exc, DerivationError) and exc.stage is not None:
        return exc.stage
    return stage


def _failure_class(exc: BaseException) -> str:
    """The qualified class of a failure.

    It is the class of the failure a derivation error wraps, and the class a
    failure names as its own ``failure_class``, as an error an acquisition
    record answers with names the error acquisition raised.
    """

    if isinstance(exc, DerivationError) and exc.__cause__ is not None:
        exc = exc.__cause__
    declared = getattr(exc, "failure_class", None)
    if isinstance(declared, str) and declared:
        return declared
    return f"{type(exc).__module__}.{type(exc).__qualname__}"


def run_item_failure(
    exc: BaseException,
    *,
    document_id: str,
    title: str | None,
    stage: str,
    store: Any,
    source_unit_id: str | None = None,
    item: ContentItem | None = None,
) -> RunItemFailure:
    """One Document's failure, classified for the failure ledger."""

    error_code = getattr(exc, "error_code", None)
    return RunItemFailure(
        document_id=document_id,
        stage=_failure_stage(exc, stage),
        error_class=_failure_class(exc),
        message=retained_error(exc),
        retryable=failure_retryable(exc, store=store),
        title=title,
        error_code=error_code if isinstance(error_code, str) else None,
        source_unit_id=source_unit_id,
        item=item,
    )


@dataclass
class UnitDiagnostics:
    """Result of one Source Unit's diagnostic scope, never a durable lifecycle state."""

    source_unit_id: str | None = None
    status: str = "failed"
    error_class: str | None = None
    # The content-free code of the failure, when the failing step reported one.
    error_code: str | None = None
    # The step of the Document's work that ran last: ``fetch``, ``normalize``,
    # ``projection``, ``derivation`` or ``lifecycle``.
    stage: str = "derivation"
    # The ReadingGroups the derivation left unread: the model's answer for the
    # group was rejected, or the group does not fit the model.
    skipped_reading_group_count: int = 0

    def bind_source_unit(self, source_unit_id: str) -> None:
        if self.source_unit_id is not None and self.source_unit_id != source_unit_id:
            raise ValueError("a diagnostic scope cannot span different Source Units")
        self.source_unit_id = source_unit_id


@dataclass(frozen=True)
class SyncRunContext:
    """The run a consumer works in, and the run's bounds it works under.

    ``unit_slot(doc_id)`` admits one Document's work and yields the queue wait
    in milliseconds; ``unit_scope(diagnostics, doc_id)`` records one Source
    Unit's diagnostics and model calls; ``sample(stage, doc_id=..., **fields)``
    records a process memory sample.
    """

    source_id: str
    run_id: str | None
    unit_slot: Callable[[str], AbstractAsyncContextManager[int]]
    unit_scope: Callable[[UnitDiagnostics, str], AbstractAsyncContextManager[UnitDiagnostics]]
    sample: Callable[..., None]
    source_activity: SourceActivityLease | None = None
    lifecycle_execution_owner_id: str | None = None
    progress_callback: Callable[[dict], None] | None = None
    member_transition: ProjectionScopeTransition | None = None


@dataclass(frozen=True)
class StagedRevision:
    """One projected Source Unit revision whose input is stored and not yet committed.

    ``document`` and ``unit_input`` are what the commit records with the
    revision. ``content`` is the normalized content, and ``empty`` says that
    the provider attested an empty Unit without Artifacts. ``update_plan`` is
    how the content changed against ``previous_content_hash``, when the Unit
    had stored input; ``previous_version`` is that input's provider version.
    ``reprocess`` reads the whole revision again, and ``without_baseline``
    reads it without trusting what the previous revision derived.
    """

    run: SyncRunContext
    projection: SourceProjection
    document: DocumentRecord
    unit_input: SourceUnitInput
    source_type: str
    content: str
    empty: bool
    project_key: str | None
    repo_identifier: str | None
    source_updated_at: datetime | None
    update_plan: DocumentUpdatePlan | None
    previous_version: str | None
    previous_content_hash: str | None
    reprocess: bool
    without_baseline: bool
    lifecycle_attempt_count: int
    scope_transition_id: str | None
    diagnostics: UnitDiagnostics


@dataclass(frozen=True)
class UnitOutcome:
    """The counts one committed Unit adds to the run report."""

    memories_extracted: int = 0
    memory_supports_removed: int = 0


@dataclass(frozen=True)
class ResumeOutcome:
    """Per-Unit results of the derivations a run resumed before it read the provider.

    Each result is the run's per-Document result record: ``doc_id``,
    ``title``, ``source_unit_id``, ``target_unit_revision_id``,
    ``derivation_id``, ``processed``, ``updated``, ``memories_extracted``,
    ``skipped_reading_group_count``, ``failed`` (with ``error`` and
    ``failure``), ``runtime_bundle`` and ``deferred_lifecycle``, the
    :class:`DerivationDeferred` of a commit that waits on another Unit.
    """

    results: tuple[dict[str, Any], ...] = ()

    @property
    def completed_results(self) -> tuple[dict[str, Any], ...]:
        return tuple(
            result
            for result in self.results
            if result.get("deferred_lifecycle") is None and not result["failed"]
        )

    @property
    def failed_results(self) -> tuple[dict[str, Any], ...]:
        return tuple(result for result in self.results if result["failed"])

    @property
    def deferred_results(self) -> tuple[dict[str, Any], ...]:
        return tuple(result for result in self.results if result.get("deferred_lifecycle") is not None)

    @property
    def processed(self) -> int:
        return sum(bool(result["processed"]) for result in self.results)

    @property
    def updated(self) -> int:
        return sum(bool(result["updated"]) for result in self.results)

    @property
    def memories_extracted(self) -> int:
        return sum(int(result["memories_extracted"]) for result in self.results)


@dataclass(frozen=True)
class RemovalOutcome:
    """Whether the Document of a removed Unit may go: nothing the consumer keeps still needs it."""

    can_delete_document: bool


@dataclass(frozen=True)
class DocumentDeletion:
    """Why one Source's copy of a Document is removed.

    ``kind`` is ``source_unit_move``, when the Unit moved to
    ``successor_doc_id``, or ``source_removal``. ``context`` is the audit
    record of the deletion.
    """

    source_id: str
    kind: str
    source_unit_id: str
    context: Mapping[str, Any] = field(default_factory=dict)
    successor_doc_id: str | None = None
    source_activity: SourceActivityLease | None = None


@dataclass(frozen=True)
class UnitSummary:
    """The content-free model-call aggregate of one Source Unit's work."""

    source_id: str
    source_unit_id: str
    run_id: str | None
    doc_id: str
    status: str
    error_class: str | None
    error_code: str | None
    payload: Mapping[str, Any]


class DerivationConsumer(Protocol):
    """What sync calls to derive from Source Units and keep the result.

    Every method runs inside the Source's activity lease that its context
    carries. Failures are :class:`DerivationError`; a commit that waits on
    another Unit raises :class:`DerivationDeferred`.
    """

    async def derives(self, run: SyncRunContext) -> bool:
        """Whether the consumer derives from the revisions of this run's Source.

        When it does not, sync commits each revision as it does with no
        consumer, and the consumer's other methods still run, so what it
        already keeps for the Source follows removals and moves. The answer
        holds for the whole run.
        """

    async def resume(self, run: SyncRunContext) -> ResumeOutcome:
        """Finish derivations that an earlier run staged and did not commit."""

    async def commit_revision(self, staged: StagedRevision) -> UnitOutcome:
        """Derive from one staged revision and commit it with the consumer's plan.

        The commit records the projection, the Document and the Unit's
        stored input in one transaction with the consumer's plan.
        """

    async def retry_deferred(
        self,
        deferred: DerivationDeferred,
        *,
        eligible_source_unit_ids: set[str],
    ) -> UnitOutcome:
        """Retry a commit that waited on Units of the same run, all in ``eligible_source_unit_ids``."""

    async def supersede_resumed(self, derivation_id: str) -> None:
        """Drop a resumed derivation whose Unit the run then processed again from the provider."""

    async def remove_unit(
        self,
        tombstone: SourceProjection,
        *,
        doc_id: str,
        lifecycle_cycle_id: str,
        source_activity: SourceActivityLease | None,
    ) -> RemovalOutcome:
        """Apply an absence-proving tombstone; says whether the Document may go.

        Sync records the tombstone projection after this returns.
        """

    async def delete_document(self, doc_id: str, deletion: DocumentDeletion) -> None:
        """Remove one Source's copy of a Document that is gone or moved, with what the consumer keeps for it."""

    async def record_unit_summary(self, summary: UnitSummary) -> None:
        """Record the model-call aggregate of one Source Unit's work."""

    async def finish_run(self, source_id: str) -> None:
        """Deliver what the run left in the consumer's outboxes; a failure leaves it for the next run."""


@dataclass(frozen=True)
class UnitEstimate:
    """What reprocessing one Unit's committed revision would ask of the consumer: an estimate for approval, not a bound.

    ``kept_count`` counts what the consumer keeps for the Unit, such as active
    Memories; ``reading_count`` the readings of it that a reprocess repeats.
    """

    kept_count: int
    reading_count: int
    reading_group_count: int
    extraction_item_count: int
    reading_chars: int
    estimated_model_calls: int


class DerivationInspector(Protocol):
    """Reads a consumer's derivation state for the core's plans, without writing anything.

    The reprocess preview asks it to ``estimate`` a Unit's model work; device
    acquisition asks which Documents have ``staged_documents`` whose recovery
    the next run may end, so that the device collects them again.
    """

    async def estimate(self, db: Any, committed: SourceProjection, *, document_id: str) -> UnitEstimate:
        """Estimate from the Unit's committed revision.

        Raises :class:`~apive.pipeline.stored_document.StoredDocumentUnavailable`
        when the revision cannot be read for derivation.
        """

    async def staged_documents(self, db: Any, source_id: str) -> Mapping[str, ContentItem]:
        """The Documents with staged derivations an earlier run left, each by the item that asks for it again."""
