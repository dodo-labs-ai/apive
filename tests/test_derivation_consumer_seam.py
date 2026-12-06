"""Source sync through a derivation consumer that is not the Memory module (OSS ADR 0062)."""

from __future__ import annotations

import pytest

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
from apive.pipeline.sync import GeneSyncOrchestrator
from apive.source_projection import SourceProjection
from apive.storage.database import Database
from tests.test_document_absence import SOURCE_ID, JiraProject, Workspace, _open_workspace
from tests.test_sync_bookkeeping import StubDocumentStore, _skip_retry_delay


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
        return UnitOutcome(memories_extracted=1)

    async def retry_deferred(self, deferred: DerivationDeferred, *, eligible_source_unit_ids: set[str]) -> UnitOutcome:
        raise AssertionError("nothing defers")

    async def supersede_resumed(self, derivation_id: str) -> None:
        raise AssertionError("nothing was resumed")

    async def remove_unit(self, tombstone: SourceProjection, *, doc_id, lifecycle_cycle_id, source_activity):
        self.removed.append(doc_id)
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


@pytest.fixture
async def workspace(tmp_path):
    async for opened in _open_workspace(tmp_path, derives=False):
        yield opened


async def _sync(workspace: Workspace, consumer: RecordingConsumer, project: JiraProject):
    orchestrator = GeneSyncOrchestrator(
        db=workspace.db,
        doc_store=StubDocumentStore(),
        derivation=consumer,
        max_concurrent=1,
        retry_sleep=_skip_retry_delay,
    )
    return await orchestrator.sync_gene(gene=project, source_name="Jira", source_id=SOURCE_ID)


@pytest.mark.asyncio
async def test_a_consumer_commits_each_unit_and_a_refused_unit_fails_alone(workspace):
    consumer = RecordingConsumer(workspace.db, refuse={"jira-1"})

    state = await _sync(workspace, consumer, JiraProject(existing={0, 1, 2}))

    assert consumer.committed == ["jira-0", "jira-2"]
    assert (state.docs_processed, state.docs_failed, state.memories_extracted) == (2, 1, 2)
    assert await workspace.held() == {"jira-0", "jira-2"}
    assert await workspace.db.get_document("jira-1") is None
    [failure] = await workspace.db.list_source_item_failures(source_id=SOURCE_ID)
    assert (failure.document_id, failure.stage) == ("jira-1", "derivation")
    assert sorted(consumer.summaries) == ["jira-0:committed", "jira-1:failed", "jira-2:committed"]
    assert consumer.finished == [SOURCE_ID]


@pytest.mark.asyncio
async def test_a_refused_revision_keeps_the_units_previous_revision(workspace):
    project = JiraProject(existing={0})
    consumer = RecordingConsumer(workspace.db)
    assert (await _sync(workspace, consumer, project)).last_sync_status == "success"
    unit_id = await workspace.unit_id("jira-0")
    committed = await workspace.db.get_current_source_unit_revision(unit_id)

    project.edited.add(0)
    project.move_on(existing={0}, changed={0})
    consumer.refuse.add("jira-0")
    state = await _sync(workspace, consumer, project)

    assert state.docs_failed == 1
    assert (await workspace.db.get_current_source_unit_revision(unit_id)).id == committed.id


@pytest.mark.asyncio
async def test_a_removed_unit_goes_through_the_consumer(workspace):
    project = JiraProject(existing={0, 1})
    consumer = RecordingConsumer(workspace.db)
    await _sync(workspace, consumer, project)

    project.move_on(existing={0})
    state = await _sync(workspace, consumer, project)

    assert state.last_sync_status == "success"
    assert consumer.removed == ["jira-1"]
    assert consumer.deleted == [("jira-1", "source_removal")]
    assert await workspace.held() == {"jira-0"}
