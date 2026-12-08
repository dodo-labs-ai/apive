"""Source sync through a derivation consumer that is not the Memory module (OSS ADR 0062)."""

from __future__ import annotations

import pytest

from apive.pipeline.sync import GeneSyncOrchestrator
from tests.support.recording_consumer_fixture import RecordingConsumer
from tests.pipeline.test_document_absence import SOURCE_ID, JiraProject, Workspace, _open_workspace
from tests.sources.test_sync_bookkeeping import StubDocumentStore, _skip_retry_delay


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


@pytest.mark.asyncio
async def test_a_consumer_that_does_not_derive_from_the_source_lets_sync_commit_alone_and_still_removes(workspace):
    project = JiraProject(existing={0, 1})
    consumer = RecordingConsumer(workspace.db, derives=False)

    state = await _sync(workspace, consumer, project)

    assert state.last_sync_status == "success"
    assert consumer.committed == []
    assert (state.docs_processed, state.memories_extracted) == (2, 0)
    assert await workspace.held() == {"jira-0", "jira-1"}
    unit_id = await workspace.unit_id("jira-0")
    assert await workspace.db.get_current_source_unit_revision(unit_id) is not None
    assert len(consumer.derives_asked) == 2

    project.move_on(existing={0})
    state = await _sync(workspace, consumer, project)

    assert state.last_sync_status == "success"
    assert consumer.removed == ["jira-1"]
    assert await workspace.held() == {"jira-0"}
