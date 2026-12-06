"""Memory derivation: the :class:`~apive.pipeline.derivation.DerivationConsumer` of the Memory module.

Sync hands each projected Source Unit revision to this consumer. It extracts
Memory candidates from the revision's changed Observations, stages the
extraction as a Source derivation, and commits the projection with one
complete Lifecycle Plan. It resumes the derivations an earlier run staged,
retries commits that waited on another Unit of the run, applies tombstones,
removes the Memory provenance of a Document that left, and delivers the
lifecycle vector outbox when a run ends.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from apive.llm.structured import LiteLlmStructuredClient, StructuredLlmImage
from apive.memory.engine import SourceUnitLifecycleDeferred
from apive.memory.lifecycle_planner import lifecycle_access_context_hash, lifecycle_plan_id
from apive.models import ContentItem
from apive.storage.memory_records.extraction import (
    MemoryExtractionResult,
    PROJECTION_EXTRACTION_CONTRACT_VERSION,
)
from apive.pipeline.derivation import (
    DerivationDeferred,
    DerivationFailed,
    DocumentDeletion,
    RemovalOutcome,
    ResumeOutcome,
    StagedRevision,
    SyncRunContext,
    UnitDiagnostics,
    UnitOutcome,
    UnitSummary,
    MAX_RETAINED_ERROR_CHARS,
    run_item_failure,
)
from apive.pipeline.document_update import DocumentUpdatePlan
from apive.pipeline.extraction_contract import CONTRACT_SUPERSEDED
from apive.pipeline.projection_context import CommittedSourceUnitSnapshot
from apive.pipeline.projection_images import load_projection_images
from apive.pipeline.stored_document import document_content_item
from apive.pipeline.sync import ExtractionWorkPool
from apive.release import current_release
from apive.source_access import memory_visibility_for_source_id
from apive.source_activity import SourceActivityLease
from apive.source_derivation import (
    SourceUnitDerivationRequest,
    SourceUnitDeriver,
    plan_source_derivation_recovery_commit,
)
from apive.storage.memory_records.source_derivation import (
    STAGED_DERIVATION_STATUSES,
    DERIVATION_DETERMINISTIC_FAILURE,
    DERIVATION_INPUT_SUPERSEDED,
    DERIVATION_RELEASE_SUPERSEDED,
    SourceDerivationAttempt,
    SourceUnitDerivationContext,
    safe_derivation_error,
)
from apive.source_item_failures import UNRECORDED_RELEASE, SourceItemFailure
from apive.source_projection import SourceProjection, utc_datetime
from apive.storage.memory_records.lifecycle_plan import (
    AUTHORITATIVE_SOURCE_UNIT_REMOVAL_REASON,
    ReconciliationScope,
)

if TYPE_CHECKING:
    from apive.evals.agent_evaluation import RuntimeEventTraceSink
    from apive.memory.engine import MemoryEngine
    from apive.memory.store import MemoryStore
    from apive.pipeline.memory_extractor import MemoryExtractor
    from apive.runtime import SyncRuntime
    from apive.storage.database import Database
    from apive.storage.document_store import DocumentStore

logger = logging.getLogger(__name__)

__all__ = [
    "MemoryDerivationConsumer",
    "MemoryExtractionFailure",
    "memory_derivation_consumer",
    "memory_extraction_error",
]


class MemoryExtractionFailure(DerivationFailed):
    """Extraction exhausted its own retry policy; do not replay the document."""


def memory_extraction_error(
    *,
    doc_id: str,
    extraction: MemoryExtractionResult,
) -> MemoryExtractionFailure:
    """The failure of an extraction that reported an error, with its content-free code."""

    _error_type, error_code, _fields = safe_derivation_error(extraction)
    message = f"memory extraction failed for {doc_id}: {extraction.error_type}"
    detail = extraction.error or ""
    if detail and len(detail) <= MAX_RETAINED_ERROR_CHARS:
        stripped = detail.strip()
        if stripped:
            message = f"{message}: {stripped}"
    return MemoryExtractionFailure(message, error_code=error_code)


def _skipped_reading_group_count(extraction: MemoryExtractionResult) -> int:
    """The ReadingGroups a successful extraction left unread."""

    return int((extraction.metadata or {}).get("skipped_reading_group_count", 0) or 0)


def _derivation_item(context: SourceUnitDerivationContext) -> ContentItem:
    """The item that asks for a staged derivation's Document again."""

    if context.unit_input is not None:
        return context.unit_input.item
    return document_content_item(context.document)


class MemoryDerivationConsumer:
    """Derives Memories from Source Unit revisions and commits them with their Lifecycle Plan.

    ``extraction_pool`` bounds the model calls of every Source in the process;
    ``max_concurrent`` bounds the extraction requests of one Unit.
    """

    def __init__(
        self,
        db: Database,
        doc_store: DocumentStore,
        memory_extractor: MemoryExtractor,
        memory_engine: MemoryEngine,
        memory_store: MemoryStore,
        *,
        max_concurrent: int = 3,
        extraction_pool: ExtractionWorkPool | None = None,
        structured_llm_client: LiteLlmStructuredClient | None = None,
        runtime_event_trace_sink: RuntimeEventTraceSink | None = None,
    ) -> None:
        self.db = db
        self.doc_store = doc_store
        self.memory_extractor = memory_extractor
        self.memory_engine = memory_engine
        self.memory_store = memory_store
        self.max_concurrent = max(1, max_concurrent)
        self.extraction_pool = extraction_pool or ExtractionWorkPool(self.max_concurrent)
        self.structured_llm_client = structured_llm_client
        self.runtime_event_trace_sink = runtime_event_trace_sink

    # ==================================================================
    # DerivationConsumer
    # ==================================================================

    async def commit_revision(self, staged: StagedRevision) -> UnitOutcome:
        """Extract from the revision's changed Observations and commit it with one Lifecycle Plan.

        An attested empty Unit commits its plan without extraction. A failed
        extraction raises :class:`MemoryExtractionFailure`, and the Unit keeps
        its previous revision.
        """

        run = staged.run
        projection = staged.projection
        document = staged.document
        doc_id = document.doc_id
        source_id = run.source_id
        update_plan = staged.update_plan
        diagnostics = staged.diagnostics
        if update_plan is not None:
            await self._record_document_update_strategy(
                plan=update_plan,
                doc_id=doc_id,
                source_id=source_id,
                run_id=run.run_id,
                previous_version=staged.previous_version,
                current_version=document.version,
                previous_hash=staged.previous_content_hash,
                current_hash=document.content_hash,
            )
        update_plan_stats = self._document_update_plan_stats(update_plan)
        if staged.empty:
            diagnostics.stage = "lifecycle"
            memory_stats = await self.memory_engine.prepare_and_commit_projected_lifecycle(
                projection=projection,
                doc_id=doc_id,
                raw_memories=[],
                doc_type=f"{staged.source_type}_empty",
                project_key=staged.project_key,
                repo_identifier=staged.repo_identifier,
                document_content="",
                update_mode=(update_plan.mode if update_plan else "full_document"),
                changed_hunks=(update_plan.changed_hunks if update_plan else None),
                update_plan_stats=update_plan_stats,
                source_updated_at=staged.source_updated_at,
                document=document,
                unit_input=staged.unit_input,
                source_activity=run.source_activity,
                lifecycle_execution_owner_id=run.lifecycle_execution_owner_id,
                lifecycle_attempt_count=staged.lifecycle_attempt_count,
                scope_transition_id=staged.scope_transition_id,
            )
            return UnitOutcome(
                memories_extracted=memory_stats.get("added", 0),
                memory_supports_removed=memory_stats.get("deleted", 0),
            )

        derivation_context = SourceUnitDerivationContext(
            document=document,
            doc_type=staged.source_type,
            project_key=staged.project_key,
            repo_identifier=staged.repo_identifier,
            document_content=staged.content,
            update_mode=(update_plan.mode if update_plan else "full_document"),
            changed_hunks=(update_plan.changed_hunks if update_plan else None),
            update_plan_stats=update_plan_stats,
            source_updated_at=(
                staged.source_updated_at.isoformat() if staged.source_updated_at is not None else None
            ),
            user_id=None,
            current_changed_ranges=(update_plan.current_changed_ranges if update_plan is not None else ()),
            reprocess_all_current_observations=staged.reprocess,
            reprocess_operation_id=(run.run_id if staged.reprocess else None),
            support_without_baseline=staged.without_baseline,
            unit_input=staged.unit_input,
        )
        # Extraction owns the only document-content model call. Relation
        # discovery between committed Memories is post-commit work;
        # same-source incumbents are loaded by exact lifecycle lineage.
        diagnostics.stage = "derivation"
        extraction_result = await self._extract_for_document_update(
            projection=projection,
            update_plan=update_plan,
            source_type=staged.source_type,
            doc_type=staged.source_type,
            doc_id=doc_id,
            source_id=source_id,
            run_id=run.run_id,
            derivation_context=derivation_context,
            reprocess_current_observations=staged.reprocess,
        )

        raw_memories = extraction_result.memories
        if extraction_result.error_type:
            raise memory_extraction_error(doc_id=doc_id, extraction=extraction_result)
        diagnostics.skipped_reading_group_count = _skipped_reading_group_count(extraction_result)
        logger.debug(
            "Extracted %d raw memories from %s",
            len(raw_memories),
            doc_id,
        )
        entity_mention_count = len({entity_ref for raw_memory in raw_memories for entity_ref in raw_memory.entity_refs})
        run.sample(
            "after_extract",
            source_id=source_id,
            run_id=run.run_id,
            doc_id=doc_id,
            raw_memory_count=len(raw_memories),
            existing_memory_count=0,
            entity_mention_count=entity_mention_count,
            content_chars=len(staged.content),
        )

        # Bind claims to revision-pinned evidence and apply one complete,
        # stale-guarded Lifecycle Plan for this Source Unit.
        diagnostics.stage = "lifecycle"
        memory_stats = await self.memory_engine.prepare_and_commit_projected_lifecycle(
            projection=projection,
            doc_id=doc_id,
            raw_memories=raw_memories,
            doc_type=staged.source_type,
            project_key=staged.project_key,
            repo_identifier=staged.repo_identifier,
            document_content=staged.content,
            update_mode=update_plan.mode if update_plan else "full_document",
            changed_hunks=update_plan.changed_hunks if update_plan else None,
            update_plan_stats=update_plan_stats,
            current_changed_ranges=(update_plan.current_changed_ranges if update_plan is not None else ()),
            source_updated_at=staged.source_updated_at,
            protected_source_observation_ids=(extraction_result.protected_source_observation_ids),
            document=document,
            unit_input=staged.unit_input,
            derivation_id=extraction_result.derivation_id,
            derivation_reprocess_all_current_observations=(derivation_context.reprocess_all_current_observations),
            derivation_reprocess_operation_id=(derivation_context.reprocess_operation_id),
            derivation_support_without_baseline=(derivation_context.support_without_baseline),
            source_activity=run.source_activity,
            lifecycle_execution_owner_id=run.lifecycle_execution_owner_id,
            lifecycle_attempt_count=staged.lifecycle_attempt_count,
            scope_transition_id=staged.scope_transition_id,
        )
        memories_extracted = memory_stats.get("added", 0)
        run.sample(
            "after_memory_engine",
            source_id=source_id,
            run_id=run.run_id,
            doc_id=doc_id,
            raw_memory_count=len(raw_memories),
            memories_extracted=memories_extracted,
            entity_mention_count=entity_mention_count,
            entity_resolution_unique_mentions=memory_stats.get("entity_resolution_unique_mentions", 0),
            entity_resolution_exact_hits=memory_stats.get("entity_resolution_exact_hits", 0),
            entity_resolution_alias_hits=memory_stats.get("entity_resolution_alias_hits", 0),
            entity_resolution_embedded_mentions=memory_stats.get("entity_resolution_embedded_mentions", 0),
            entity_resolution_ambiguous_mentions=memory_stats.get("entity_resolution_ambiguous_mentions", 0),
            entity_resolution_embedding_batches=memory_stats.get("entity_resolution_embedding_batches", 0),
            entity_resolution_llm_calls=memory_stats.get("entity_resolution_llm_calls", 0),
            entity_resolution_validation_retries=memory_stats.get(
                "entity_resolution_validation_retries",
                0,
            ),
            entity_resolution_candidate_count=memory_stats.get("entity_resolution_candidate_count", 0),
            entity_resolution_new_entities=memory_stats.get("entity_resolution_new_entities", 0),
            entity_resolution_elapsed_ms=memory_stats.get("entity_resolution_elapsed_ms", 0),
        )
        return UnitOutcome(memories_extracted=memories_extracted)

    async def retry_deferred(
        self,
        deferred: DerivationDeferred,
        *,
        eligible_source_unit_ids: set[str],
    ) -> UnitOutcome:
        """Commit a prepared intent again, without repeating its semantic work."""

        lifecycle_stats = await self.memory_engine.retry_deferred_projected_lifecycle(
            deferred.handle,
            eligible_same_run_source_unit_ids=eligible_source_unit_ids,
        )
        return UnitOutcome(memories_extracted=int(lifecycle_stats.get("added", 0)))

    async def supersede_resumed(self, derivation_id: str) -> None:
        await self.db.supersede_source_derivation(derivation_id, reason_code=DERIVATION_INPUT_SUPERSEDED)

    async def remove_unit(
        self,
        tombstone: SourceProjection,
        *,
        doc_id: str,
        lifecycle_cycle_id: str,
        source_activity: SourceActivityLease | None,
    ) -> RemovalOutcome:
        """Commit the removed Unit's complete Lifecycle Plan."""

        lifecycle_result = await self.memory_engine.apply_projected_tombstone(
            projection=tombstone,
            doc_id=doc_id,
            reason=AUTHORITATIVE_SOURCE_UNIT_REMOVAL_REASON,
            lifecycle_cycle_id=lifecycle_cycle_id,
            source_activity=source_activity,
        )
        return RemovalOutcome(can_delete_document=bool(lifecycle_result["can_delete_document"]))

    async def delete_document(self, doc_id: str, deletion: DocumentDeletion) -> None:
        """Remove the Document, after a move rebinds this Source's Memory provenance to its successor."""

        if deletion.successor_doc_id is not None:
            await self.db.rebind_projected_document_support(
                doc_id,
                deletion.successor_doc_id,
                source_id=deletion.source_id,
                source_activity=deletion.source_activity,
            )
        await self.memory_store.delete_projected_document(
            doc_id,
            source_id=deletion.source_id,
            deletion_context=dict(deletion.context),
            source_activity=deletion.source_activity,
        )

    async def record_unit_summary(self, summary: UnitSummary) -> None:
        await self.memory_store.record_audit_event(
            "source_unit_llm_summary",
            summary.status,
            context=self._memory_store_context(
                run_id=summary.run_id,
                source_id=summary.source_id,
                doc_id=summary.doc_id,
            ),
            doc_id=summary.doc_id,
            source_id=summary.source_id,
            reason="source_unit_lifecycle_"
            + {
                "committed": "completed",
                "failed": "failed",
                "skipped": "skipped",
                "prepared": "deferred",
            }[summary.status],
            payload={
                "source_unit_id": summary.source_unit_id,
                "error_class": summary.error_class,
                "error_code": summary.error_code,
                **summary.payload,
            },
        )

    async def finish_run(self, source_id: str) -> None:
        await self.memory_store.attempt_lifecycle_vector_delivery(source_id=source_id)

    async def resume(self, run: SyncRunContext) -> ResumeOutcome:
        """Resume durable Source Unit work before reading the provider.

        ``run.member_transition`` is the open scope transition whose members the
        recovered commits record. Only a derivation staged since the
        transition opened records one: its item was fetched under the new
        scope. An older derivation commits without a member, so discovery
        fetches its Document again and reads any edit made before the
        transition opened, which the cursor the completing run sets would
        otherwise skip.

        A derivation another release staged is superseded, not resumed: the
        failure ledger records its Document, so the run derives it again with
        this release's code. A recovery whose failure is transient stops the
        run and leaves the derivation staged, until the same failure has
        repeated in as many consecutive runs as the ledger's retry budget
        allows; every other failure ends the staged derivation, and recovery
        continues with the next, so one Unit never blocks the Source.
        """

        source_id = run.source_id
        run_id = run.run_id
        source_activity = run.source_activity
        progress_callback = run.progress_callback
        member_transition = run.member_transition
        lifecycle_execution_owner_id = run.lifecycle_execution_owner_id
        release = current_release()
        ledger = {
            failure.document_id: failure
            for failure in await self.db.list_source_item_failures(source_id=source_id)
        }
        results: list[dict[str, Any]] = []
        attempts = await self.db.list_source_derivation_attempts(
            source_id=source_id,
            statuses=STAGED_DERIVATION_STATUSES,
        )
        latest_by_projection: dict[
            tuple[str, str, str],
            SourceDerivationAttempt,
        ] = {}
        superseded_attempts: list[tuple[SourceDerivationAttempt, str | None]] = []
        release_superseded: list[SourceDerivationAttempt] = []
        for attempt in attempts:
            if attempt.release != release:
                release_superseded.append(attempt)
                continue
            if attempt.extraction_contract_version != PROJECTION_EXTRACTION_CONTRACT_VERSION:
                if attempt.status in {"pending", "retryable_failure"}:
                    superseded_attempts.append(
                        (attempt, CONTRACT_SUPERSEDED)
                    )
                continue
            projection_scope = (
                attempt.source_unit_id,
                attempt.target_unit_revision_id,
                attempt.projection_identity_hash,
            )
            previous = latest_by_projection.get(projection_scope)
            if previous is not None:
                superseded_attempts.append((previous, None))
            latest_by_projection[projection_scope] = attempt
        for attempt, reason_code in superseded_attempts:
            await self.db.supersede_source_derivation(
                attempt.id,
                reason_code=reason_code,
            )
        for attempt in release_superseded:
            await self._supersede_derivation_of_another_release(
                attempt, ledger=ledger, release=release, source_activity=source_activity,
            )
        if release_superseded:
            logger.info(
                "Superseded %d Source derivation(s) staged by another release for source %s; "
                "their Documents are derived again",
                len(release_superseded),
                source_id,
            )
        if superseded_attempts:
            logger.info(
                "Superseded %d Source derivation(s) under another contract or replaced by a newer one "
                "before recovery for source %s",
                len(superseded_attempts),
                source_id,
            )
        attempts = tuple(
            sorted(
                latest_by_projection.values(),
                key=lambda attempt: (attempt.created_at, attempt.id),
            )
        )
        if attempts and progress_callback:
            progress_callback(
                {
                    "phase": "recovering_derivations",
                    "current": 0,
                    "total": len(attempts),
                    "title": None,
                }
            )
        for index, attempt in enumerate(attempts):
            doc_id = attempt.context.document.doc_id
            recovery_error: Exception | None = None
            diagnostics = UnitDiagnostics(source_unit_id=attempt.source_unit_id)
            async with run.unit_slot(doc_id) as document_queue_wait_ms:
                run.sample(
                    "derivation_recovery_lifecycle_enter",
                    source_id=source_id,
                    run_id=run_id,
                    doc_id=doc_id,
                    document_queue_wait_ms=document_queue_wait_ms,
                )
                try:
                    async with run.unit_scope(diagnostics, doc_id):
                        lifecycle_stats = await self._resume_source_derivation_attempt(
                            attempt=attempt,
                            source_id=source_id,
                            source_activity=source_activity,
                            lifecycle_execution_owner_id=lifecycle_execution_owner_id,
                            diagnostics=diagnostics,
                            scope_transition_id=(
                                member_transition.id
                                if member_transition is not None
                                and utc_datetime(attempt.created_at) >= member_transition.opened_at
                                else None
                            ),
                        )
                        if lifecycle_stats is not None:
                            diagnostics.status = "committed"
                        elif diagnostics.error_class is None:
                            diagnostics.status = "skipped"
                except SourceUnitLifecycleDeferred as exc:
                    results.append(
                        {
                            "processed": False,
                            "updated": False,
                            "memories_extracted": 0,
                            "skipped_reading_group_count": (
                                diagnostics.skipped_reading_group_count
                            ),
                            "failed": False,
                            "runtime_bundle": exc.runtime_bundle,
                            "source_unit_id": exc.handle.source_unit_id,
                            "target_unit_revision_id": (
                                attempt.target_unit_revision_id
                            ),
                            "derivation_id": attempt.id,
                            "deferred_lifecycle": exc,
                            "doc_id": doc_id,
                            "title": attempt.context.document.title,
                        }
                    )
                    lifecycle_stats = None
                except Exception as exc:
                    recovery_error = exc
                    failure = run_item_failure(
                        exc,
                        document_id=doc_id,
                        title=attempt.context.document.title,
                        stage=diagnostics.stage,
                        store=self.db,
                        source_unit_id=attempt.source_unit_id,
                        item=_derivation_item(attempt.context),
                    )
                    recorded = SourceItemFailure.recorded(
                        ledger.get(doc_id),
                        failure,
                        source_id=source_id,
                        release=release,
                        failed_at=datetime.now(timezone.utc),
                    )
                    # A failure whose cause proves it transient (a lost activity
                    # fence, a transient storage or provider error, a model
                    # timeout) stops the run and leaves the derivation staged,
                    # until it has failed the same way in as many consecutive
                    # runs as the ledger's budget allows.
                    if failure.retryable and not recorded.budget_exhausted:
                        try:
                            await self.db.upsert_source_item_failure(recorded, source_activity=source_activity)
                        except Exception:
                            logger.warning(
                                "Failed to record the recovery failure of Source derivation %s",
                                attempt.id,
                                exc_info=True,
                            )
                        raise
                    await self.db.supersede_source_derivation(
                        attempt.id,
                        reason_code=DERIVATION_DETERMINISTIC_FAILURE,
                    )
                    logger.warning(
                        "Recovery of Source derivation %s for %s failed (%d consecutive failure(s) in this release): %s",
                        attempt.id,
                        doc_id,
                        recorded.failures_in_release,
                        exc,
                    )
                    results.append(
                        {
                            "processed": False,
                            "updated": False,
                            "memories_extracted": 0,
                            "skipped_reading_group_count": 0,
                            "failed": True,
                            "error": failure.message,
                            "failure": failure,
                            "runtime_bundle": getattr(exc, "runtime_bundle", None),
                            "source_unit_id": attempt.source_unit_id,
                            "target_unit_revision_id": attempt.target_unit_revision_id,
                            "derivation_id": attempt.id,
                            "deferred_lifecycle": None,
                            "doc_id": doc_id,
                            "title": attempt.context.document.title,
                        }
                    )
                    lifecycle_stats = None
                finally:
                    run.sample(
                        "derivation_recovery_lifecycle_exit",
                        source_id=source_id,
                        run_id=run_id,
                        doc_id=doc_id,
                        ok=diagnostics.status != "failed",
                        error=recovery_error,
                    )
            if progress_callback:
                progress_callback(
                    {
                        "phase": "recovering_derivations",
                        "current": index + 1,
                        "total": len(attempts),
                        "title": None,
                    }
                )
            if lifecycle_stats is None:
                continue
            results.append(
                {
                    "processed": True,
                    "updated": True,
                    "memories_extracted": int(
                        lifecycle_stats.get("added", 0)
                    ),
                    "skipped_reading_group_count": (
                        diagnostics.skipped_reading_group_count
                    ),
                    "failed": False,
                    "runtime_bundle": None,
                    "source_unit_id": attempt.source_unit_id,
                    "target_unit_revision_id": (
                        attempt.target_unit_revision_id
                    ),
                    "derivation_id": attempt.id,
                    "deferred_lifecycle": None,
                    "doc_id": doc_id,
                    "title": attempt.context.document.title,
                }
            )
        return ResumeOutcome(results=tuple(results))

    async def _supersede_derivation_of_another_release(
        self,
        attempt: SourceDerivationAttempt,
        *,
        ledger: dict[str, SourceItemFailure],
        release: str,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        """Supersede a derivation another release staged and record its Document in the failure ledger.

        The ledger row carries the staging release, so the next NORMAL run, or
        the release recovery queued at startup, derives the Document again with
        this release's code. A Document that already has a row keeps it.
        """

        await self.db.supersede_source_derivation(attempt.id, reason_code=DERIVATION_RELEASE_SUPERSEDED)
        doc_id = attempt.context.document.doc_id
        if doc_id in ledger:
            return
        now = datetime.now(timezone.utc)
        failure = SourceItemFailure(
            source_id=attempt.source_id,
            document_id=doc_id,
            stage="derivation",
            error_class=DERIVATION_RELEASE_SUPERSEDED,
            error_code=DERIVATION_RELEASE_SUPERSEDED,
            message="Another release staged this Document's derivation; this release derives it again.",
            retryable=True,
            release=attempt.release or UNRECORDED_RELEASE,
            failures_in_release=1,
            first_failed_at=now,
            last_failed_at=now,
            title=attempt.context.document.title,
            source_unit_id=attempt.source_unit_id,
            item=_derivation_item(attempt.context),
        )
        await self.db.upsert_source_item_failure(failure, source_activity=source_activity)
        ledger[doc_id] = failure

    async def _resume_source_derivation_attempt(
        self,
        *,
        attempt: SourceDerivationAttempt,
        source_id: str,
        lifecycle_execution_owner_id: str | None,
        diagnostics: UnitDiagnostics,
        source_activity: SourceActivityLease | None = None,
        scope_transition_id: str | None = None,
    ) -> dict | None:
        """Resume one derivation inside the process document admission."""

        context = attempt.context
        current_revision = await self.db.get_current_source_unit_revision(attempt.source_unit_id)
        current_revision_id = current_revision.id if current_revision is not None else None
        if current_revision_id not in {
            attempt.base_unit_revision_id,
            attempt.target_unit_revision_id,
        }:
            await self.db.supersede_source_derivation(attempt.id)
            return None
        projection = attempt.projection
        delta = projection.deltas[0]
        plan_id = lifecycle_plan_id(
            ReconciliationScope(
                id=f"scope:{projection.run_id}",
                source_id=projection.source_id,
                source_unit_id=delta.source_unit_id,
                base_unit_revision_id=delta.previous_unit_revision_id,
                target_unit_revision_id=delta.current_unit_revision_id,
            )
        )
        if await self.db.get_lifecycle_plan_payload(plan_id) is not None:
            await self.db.supersede_source_derivation(attempt.id)
            logger.info(
                "Superseded Source derivation %s because lifecycle plan %s already applied for Source Unit %s",
                attempt.id,
                plan_id,
                attempt.source_unit_id,
            )
            return None
        extraction = await self._extract_source_derivation_work(
            projection=projection,
            source_type=projection.source_type,
            doc_type=context.doc_type,
            source_id=source_id,
            derivation_context=context,
        )
        if extraction.error_type:
            diagnostics.error_class = extraction.error_type
            _error_type, diagnostics.error_code, _fields = safe_derivation_error(extraction)
            logger.warning(
                "Recovery of Source derivation %s for %s failed: %s: %s",
                attempt.id,
                context.document.doc_id,
                diagnostics.error_class,
                extraction.error,
            )
            return None
        diagnostics.skipped_reading_group_count = _skipped_reading_group_count(extraction)
        recovery_commit = plan_source_derivation_recovery_commit(
            stored_derivation_id=attempt.id,
            produced_derivation_id=extraction.derivation_id,
        )
        if recovery_commit.superseded_derivation_id is not None:
            await self.db.supersede_source_derivation(
                recovery_commit.superseded_derivation_id,
                reason_code=DERIVATION_INPUT_SUPERSEDED,
            )
        source_updated_at = (
            datetime.fromisoformat(context.source_updated_at) if context.source_updated_at is not None else None
        )
        diagnostics.stage = "lifecycle"
        return await self.memory_engine.prepare_and_commit_projected_lifecycle(
            projection=projection,
            doc_id=context.document.doc_id,
            raw_memories=extraction.memories,
            doc_type=context.doc_type,
            project_key=context.project_key,
            repo_identifier=context.repo_identifier,
            document_content=context.document_content,
            update_mode=context.update_mode,
            changed_hunks=context.changed_hunks,
            update_plan_stats=(dict(context.update_plan_stats) if context.update_plan_stats is not None else None),
            current_changed_ranges=context.current_changed_ranges,
            source_updated_at=source_updated_at,
            user_id=context.user_id,
            protected_source_observation_ids=(extraction.protected_source_observation_ids),
            document=context.document,
            unit_input=context.unit_input,
            derivation_id=recovery_commit.applied_derivation_id,
            derivation_reprocess_all_current_observations=(
                context.reprocess_all_current_observations
            ),
            derivation_reprocess_operation_id=context.reprocess_operation_id,
            derivation_support_without_baseline=context.support_without_baseline,
            source_activity=source_activity,
            lifecycle_execution_owner_id=lifecycle_execution_owner_id,
            lifecycle_attempt_count=1,
            scope_transition_id=scope_transition_id,
        )

    async def _extract_for_document_update(
        self,
        *,
        projection: SourceProjection,
        update_plan: DocumentUpdatePlan | None,
        source_type: str,
        doc_type: str,
        doc_id: str,
        source_id: str,
        run_id: str | None,
        derivation_context: SourceUnitDerivationContext,
        reprocess_current_observations: bool = False,
    ) -> MemoryExtractionResult:
        """Run durable extraction for the changed Observations of a document."""
        changed_observation_ids = {
            anchor.observation_id for delta in projection.deltas for anchor in delta.changed_anchors
        }
        changed_observation_ids.update(
            observation_id for delta in projection.deltas for observation_id in delta.added_observation_ids
        )
        if not changed_observation_ids and not reprocess_current_observations:
            result = MemoryExtractionResult(
                memories=[],
                metadata={"projection_changed_observation_count": 0},
            )
            await self._record_memory_extraction_result(
                mode="projection_no_changes",
                plan=update_plan,
                doc_id=doc_id,
                source_id=source_id,
                source_type=source_type,
                run_id=run_id,
                result=result,
            )
            return result
        result = await self._extract_source_derivation_work(
            projection=projection,
            source_type=source_type,
            doc_type=doc_type,
            source_id=source_id,
            derivation_context=derivation_context,
        )
        await self._record_memory_extraction_result(
            mode="projection_batches",
            plan=update_plan,
            doc_id=doc_id,
            source_id=source_id,
            source_type=source_type,
            run_id=run_id,
            result=result,
        )
        return result

    async def _extract_source_derivation_work(
        self,
        *,
        projection: SourceProjection,
        source_type: str,
        doc_type: str,
        source_id: str,
        derivation_context: SourceUnitDerivationContext,
    ) -> MemoryExtractionResult:
        """Execute durable extraction work for one Source Unit revision."""

        visibility, owner_user_id = await memory_visibility_for_source_id(
            self.db,
            source_id=source_id,
        )
        access_context_hash = lifecycle_access_context_hash(
            visibility=visibility,
            owner_user_id=owner_user_id,
            project_key=derivation_context.project_key,
            repo_identifier=derivation_context.repo_identifier,
        )
        from apive.pipeline.revision_assessment import client_reads_images, revision_inference_capability_hash
        inference_capability_hash = revision_inference_capability_hash(
            self.structured_llm_client, extraction_model=getattr(self.memory_extractor, "model", None),
        )
        committed_base_snapshot = await self._committed_base_snapshot_for(
            projection,
            reprocess_all_current_observations=(
                derivation_context.reprocess_all_current_observations
            ),
        )

        from apive.pipeline.revision_assessment import RevisionAssessmentContext
        base_projection = (
            await self.db.get_current_source_unit_projection(projection.source_units[0].id)
            if projection.deltas[0].previous_unit_revision_id
            else None
        )
        reads_images = client_reads_images(self.structured_llm_client)
        revision_context = RevisionAssessmentContext(
            projection=projection, base=base_projection,
            access_context_hash=access_context_hash,
            image_loader=lambda ids: self._projection_images(projection=projection, observation_ids=ids),
            reads_images=reads_images,
        )

        async def plan_requests(authority):
            from apive.pipeline.extraction_requests import plan_extraction_requests

            # Planning reads the bytes of the Artifacts each request cites.
            async with self._heavy_work_slot(source_id, multimodal=any(
                fragment.kind.value == "artifact" for fragment in revision_context.full_fragments
            )):
                return plan_extraction_requests(
                    revision_context, authority, extractor=self.memory_extractor,
                    source_type=source_type, doc_type=doc_type,
                )

        async def extract_request(request):
            async with self._heavy_work_slot(
                source_id,
                multimodal=any(fragment.kind.value == "artifact" for fragment in request.catalog.fragments),
            ) as admission:
                result = await self.memory_extractor.extract_projection_fragment_memories(
                    request.catalog,
                    source_type=source_type,
                    doc_type=doc_type,
                    revision_context=revision_context,
                )
                input_binary_bytes = int((result.metadata or {}).get("image_bytes", 0) or 0)
                result.metadata = {
                    **(result.metadata or {}),
                    "extraction_queue_wait_ms": admission.queue_wait_ms,
                    "input_binary_bytes": input_binary_bytes,
                    "multimodal_calls": int(input_binary_bytes > 0),
                    "max_active_multimodal": admission.active_multimodal,
                }
                return result

        result = await SourceUnitDeriver(
            self.db,
            runtime_event_trace_sink=self.runtime_event_trace_sink,
        ).derive(
            SourceUnitDerivationRequest(
                projection=projection,
                context=derivation_context,
                plan_requests=plan_requests,
                extract_request=extract_request,
                max_concurrent=self.max_concurrent,
                committed_base_snapshot=committed_base_snapshot,
                access_context_hash=access_context_hash,
                inference_capability_hash=inference_capability_hash,
                reads_images=reads_images,
            )
        )
        result.extraction.derivation_id = result.derivation.id
        result.extraction.metadata = {
            **(result.extraction.metadata or {}),
            "derivation_id": result.derivation.id,
            "source_unit_id": result.derivation.source_unit_id,
            "target_unit_revision_id": result.derivation.target_unit_revision_id,
            "extraction_contract_version": (
                result.derivation.extraction_contract_version
            ),
        }
        return result.extraction

    async def _committed_base_snapshot_for(
        self,
        projection: SourceProjection,
        *,
        reprocess_all_current_observations: bool,
    ) -> CommittedSourceUnitSnapshot | None:
        """Load one complete committed base; the planner owns mismatch policy."""

        delta = projection.deltas[0]
        if (
            delta.previous_unit_revision_id is None
            and not reprocess_all_current_observations
        ):
            return None
        unit_revision = await self.db.get_current_source_unit_revision(
            delta.source_unit_id
        )
        if unit_revision is None:
            return None
        if (
            not reprocess_all_current_observations
            and unit_revision.id != delta.previous_unit_revision_id
        ):
            # The planner persists the typed mismatch instead of turning a
            # deterministic snapshot race into document-level retries.
            return None
        observation_revisions = (
            await self.db.get_current_source_observation_revisions(
                delta.source_unit_id
            )
        )
        return CommittedSourceUnitSnapshot(
            unit_revision=unit_revision,
            observation_revisions=tuple(observation_revisions.values()),
        )

    def _projection_images(
        self,
        *,
        projection: SourceProjection,
        observation_ids: set[str],
    ) -> tuple[StructuredLlmImage, ...]:
        """Load exact stored bytes for image Artifact Observations only."""

        return load_projection_images(
            projection=projection,
            observation_ids=observation_ids,
            document_store=self.doc_store,
        )

    def _document_update_plan_stats(self, plan: DocumentUpdatePlan | None) -> dict[str, int | float | str] | None:
        """Return audit-friendly update plan details for downstream reconciliation."""
        if plan is None:
            return None
        return {
            "reason": plan.reason,
            "data_shape": plan.data_shape,
            "diff_line_count": plan.diff_line_count,
            "added_lines": plan.added_lines,
            "removed_lines": plan.removed_lines,
            "changed_ratio": plan.changed_ratio,
        }

    async def _record_document_update_strategy(
        self,
        *,
        plan: DocumentUpdatePlan,
        doc_id: str,
        source_id: str,
        run_id: str | None,
        previous_version: str | None,
        current_version: str | None,
        previous_hash: str | None,
        current_hash: str,
    ) -> None:
        """Record how an updated document will be processed."""
        context = self._memory_store_context(
            run_id=run_id,
            source_id=source_id,
            doc_id=doc_id,
        )
        payload = {
            "previous_version": previous_version,
            "current_version": current_version,
            "previous_content_hash": previous_hash,
            "current_content_hash": current_hash,
            "data_shape": plan.data_shape,
            "diff_line_count": plan.diff_line_count,
            "added_lines": plan.added_lines,
            "removed_lines": plan.removed_lines,
            "changed_ratio": plan.changed_ratio,
        }
        if plan.fallback_from:
            payload["fallback_from"] = plan.fallback_from

        await self.memory_store.record_audit_event(
            "document_update_strategy_selected",
            "committed",
            context=context,
            doc_id=doc_id,
            source_id=source_id,
            decision=plan.mode,
            reason=plan.reason,
            thresholds=plan.thresholds,
            payload=payload,
        )

    async def _record_memory_extraction_result(
        self,
        *,
        mode: str,
        plan: DocumentUpdatePlan | None,
        doc_id: str,
        source_id: str,
        source_type: str,
        run_id: str | None,
        result: MemoryExtractionResult,
    ) -> None:
        """Record whether a memory extraction call produced usable candidates."""
        context = self._memory_store_context(
            run_id=run_id,
            source_id=source_id,
            doc_id=doc_id,
        )
        if result.error_type:
            event_type = "memory_extraction_failed"
            status = "failed"
            reason = result.error_type
        else:
            event_type = "memory_extraction_completed"
            status = "committed"
            reason = plan.reason if plan else "full_document"

        payload: dict[str, Any] = {
            "extraction_mode": mode,
            "extracted_count": len(result.memories),
            "source_type": source_type,
        }
        if result.metadata:
            payload.update(result.metadata)
        if plan:
            payload.update(
                {
                    "diff_line_count": plan.diff_line_count,
                    "added_lines": plan.added_lines,
                    "removed_lines": plan.removed_lines,
                    "changed_ratio": plan.changed_ratio,
                }
            )

        await self.memory_store.record_audit_event(
            event_type,
            status,
            context=context,
            doc_id=doc_id,
            source_id=source_id,
            decision=mode,
            reason=reason,
            thresholds=plan.thresholds if plan else None,
            payload=payload,
            error=result.error,
        )

    def _memory_store_context(
        self,
        *,
        run_id: str | None,
        source_id: str,
        doc_id: str,
    ):
        return self.memory_store.operation_context(
            run_id=run_id,
            source_id=source_id,
            doc_id=doc_id,
        )

    @asynccontextmanager
    async def _heavy_work_slot(self, source_id: str, *, multimodal: bool = False):
        async with self.extraction_pool.slot(
            source_id,
            multimodal=multimodal,
        ) as admission:
            yield admission


def memory_derivation_consumer(runtime: SyncRuntime) -> MemoryDerivationConsumer:
    """The Memory derivation consumer of one sync run, built from its runtime."""

    return MemoryDerivationConsumer(
        runtime.db,
        runtime.doc_store,
        runtime.memory_extractor,
        runtime.memory_engine,
        runtime.memory_store,
        max_concurrent=runtime.config.llm.enrichment_max_concurrent,
        extraction_pool=runtime.extraction_pool,
        structured_llm_client=runtime.structured_llm_client,
        runtime_event_trace_sink=runtime.runtime_event_trace_sink,
    )
