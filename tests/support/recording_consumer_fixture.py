"""A derivation consumer that is not the Memory module, for tests of the core sync path (OSS ADR 0062)."""

from __future__ import annotations

from dataclasses import dataclass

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
from apive.sources.projection import SourceProjection
from apive.storage.database import Database


class DerivationRefused(RuntimeError):
    retryable = False


class RecordingConsumer:
    """Commits each revision with its projection alone, and refuses the Documents it is told to."""

    def __init__(self, db: Database, *, refuse: set[str] = frozenset(), derives: bool = True) -> None:
        self.db = db
        self.refuse = set(refuse)
        # Whether it derives from the run's Source; sync commits alone when not.
        self.derives_from_source = derives
        self.derives_asked: list[str | None] = []
        self.committed: list[str] = []
        # The committed Documents whose content differs from what their Unit
        # stored before: the revisions a consumer would read again.
        self.content_changed: list[str] = []
        self.removed: list[str] = []
        self.deleted: list[tuple[str, str]] = []
        self.summaries: list[str] = []
        self.finished: list[str] = []
        # The projection each Document last committed.
        self.projections: dict[str, SourceProjection] = {}
        # Commits and removals in the order the run made them.
        self.events: list[tuple[str, str]] = []

    async def derives(self, run: SyncRunContext) -> bool:
        self.derives_asked.append(run.run_id)
        return self.derives_from_source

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
        if staged.document.content_hash != staged.previous_content_hash:
            self.content_changed.append(doc_id)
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


@dataclass(frozen=True)
class HeldCommit:
    """A deferred commit: the revision it holds and the Units it waits on."""

    source_unit_id: str
    blocking_source_unit_ids: tuple[str, ...]
    staged: StagedRevision


class DeferringConsumer(RecordingConsumer):
    """Defers the first commit of ``deferred_doc_id`` until other Units of the run settle.

    Its commit waits on ``blocker_unit_ids``, or on the first Unit it
    committed when they are not set. A retry commits the held revision, and
    ``retries`` counts them.
    """

    def __init__(self, db: Database, *, deferred_doc_id: str = "jira-1") -> None:
        super().__init__(db)
        self.deferred_doc_id = deferred_doc_id
        self.blocker_unit_ids: tuple[str, ...] | None = None
        self.retries = 0
        self.committed_unit_ids: list[str] = []
        self._deferred = False

    async def commit_revision(self, staged: StagedRevision) -> UnitOutcome:
        source_unit_id = staged.projection.deltas[0].source_unit_id
        if staged.document.doc_id == self.deferred_doc_id and not self._deferred:
            self._deferred = True
            blockers = self.blocker_unit_ids
            if blockers is None:
                assert self.committed_unit_ids, "a deferred commit waits on a Unit committed before it"
                blockers = (self.committed_unit_ids[0],)
            raise DerivationDeferred(
                "the commit waits on other Units of the run",
                handle=HeldCommit(source_unit_id, blockers, staged),
            )
        outcome = await super().commit_revision(staged)
        self.committed_unit_ids.append(source_unit_id)
        return outcome

    async def retry_deferred(self, deferred: DerivationDeferred, *, eligible_source_unit_ids: set[str]) -> UnitOutcome:
        held = deferred.handle
        assert set(held.blocking_source_unit_ids) <= eligible_source_unit_ids
        self.retries += 1
        outcome = await RecordingConsumer.commit_revision(self, held.staged)
        self.committed_unit_ids.append(held.source_unit_id)
        return outcome
