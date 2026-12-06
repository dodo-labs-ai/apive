"""A derivation consumer that is not the Memory module, for tests of the core sync path (OSS ADR 0062)."""

from __future__ import annotations

from apive.pipeline.derivation import (
    DerivationDeferred,
    DocumentDeletion,
    RemovalOutcome,
    ResumeOutcome,
    StagedRevision,
    SyncRunContext,
    UnitOutcome,
    UnitSummary,
)
from apive.source_projection import SourceProjection
from apive.storage.database import Database


class DerivationRefused(RuntimeError):
    retryable = False


class RecordingConsumer:
    """Commits each revision with its projection alone, and refuses the Documents it is told to."""

    def __init__(self, db: Database, *, refuse: set[str] = frozenset()) -> None:
        self.db = db
        self.refuse = set(refuse)
        self.committed: list[str] = []
        self.removed: list[str] = []
        self.deleted: list[tuple[str, str]] = []
        self.summaries: list[str] = []
        self.finished: list[str] = []
        # The projection each Document last committed.
        self.projections: dict[str, SourceProjection] = {}
        # Commits and removals in the order the run made them.
        self.events: list[tuple[str, str]] = []

    async def resume(self, run: SyncRunContext) -> ResumeOutcome:
        return ResumeOutcome()

    async def commit_revision(self, staged: StagedRevision) -> UnitOutcome:
        doc_id = staged.document.doc_id
        staged.diagnostics.stage = "derivation"
        if doc_id in self.refuse:
            raise DerivationRefused(f"cannot derive {doc_id}")
        await self.db.record_source_projection(
            staged.projection,
            unit_input=staged.unit_input,
            source_activity=staged.run.source_activity,
            scope_transition_id=staged.scope_transition_id,
        )
        await self.db.upsert_document(
            staged.document, require_configured_source=True, source_activity=staged.run.source_activity
        )
        self.committed.append(doc_id)
        self.events.append(("commit", doc_id))
        self.projections[doc_id] = staged.projection
        return UnitOutcome(memories_extracted=1)

    async def retry_deferred(self, deferred: DerivationDeferred, *, eligible_source_unit_ids: set[str]) -> UnitOutcome:
        raise AssertionError("nothing defers")

    async def supersede_resumed(self, derivation_id: str) -> None:
        raise AssertionError("nothing was resumed")

    async def remove_unit(self, tombstone: SourceProjection, *, doc_id, lifecycle_cycle_id, source_activity):
        self.removed.append(doc_id)
        self.events.append(("tombstone", doc_id))
        return RemovalOutcome(can_delete_document=True)

    async def delete_document(self, doc_id: str, deletion: DocumentDeletion) -> None:
        self.deleted.append((doc_id, deletion.kind))
        await self.db.delete_projected_document(
            doc_id, source_id=deletion.source_id, source_activity=deletion.source_activity
        )

    async def record_unit_summary(self, summary: UnitSummary) -> None:
        self.summaries.append(f"{summary.doc_id}:{summary.status}")

    async def finish_run(self, source_id: str) -> None:
        self.finished.append(source_id)
