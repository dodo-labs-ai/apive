"""A document Source removes a Unit only when its scope listing proves the provider no longer has it."""

from __future__ import annotations

import asyncio
import logging
import json
from datetime import datetime, timezone

import httpx
import pytest

from apive.models import AbsenceAnswer, ContentItem, ScopeListing, ScopeListingKind
import apive.pipeline.collection_family as collection_family_module
from apive.pipeline.stored_document import StoredDocumentUnavailable, StoredDocumentUnavailableReason
from apive.pipeline.sync import GeneSyncOrchestrator, SourceSyncMode
from apive.sources.item_failures import FailedItemRetry
from apive.storage.database import Database
from tests.support.recording_consumer_fixture import RecordingConsumer
from tests.sources.test_sync_bookkeeping import (
    BlockingFetchGene,
    StubDocumentStore,
    _skip_retry_delay,
)

SCHEDULED = FailedItemRetry.RETRYABLE

SOURCE_ID = "src-document-absence"
FIRST_ISSUE_ID = 100000
JIRA_CONFIG = {"query_mode": "advanced", "jql": "project in (PAY, OPS)"}


def _issue_number(item: ContentItem) -> int:
    return int(item.extra["issue_id"]) - FIRST_ISSUE_ID


class JiraProject(BlockingFetchGene):
    """Issues as Jira holds them, the ones the configured query matches, and the ones changed since the last sync."""

    listing_kinds = frozenset({ScopeListingKind.EXISTENCE, ScopeListingKind.QUERY})

    def __init__(
        self,
        *,
        existing: set[int],
        in_query: set[int] | None = None,
        listing_kind: ScopeListingKind = ScopeListingKind.QUERY,
    ) -> None:
        release = asyncio.Event()
        release.set()
        super().__init__(item_count=0, release=release)
        self.existing = set(existing)
        self.in_query = set(existing if in_query is None else in_query)
        self.changed: set[int] = set()
        self.listing_kind = listing_kind
        self.listing_error: Exception | None = None
        self.confirm_error: Exception | None = None
        self.discovery_error: Exception | None = None
        self.seen_since: list[datetime | None] = []
        self.fetched: list[str] = []
        self.confirmed: list[str] = []
        self.listings = 0
        # The step at which an issue's processing fails, and the error it raises.
        self.broken: dict[int, tuple[str, Exception]] = {}
        # The Document each issue was renamed from, reported by the next discovery only.
        self.renamed: dict[int, str] = {}
        # Issues whose summary was edited, so processing them derives Memories again.
        self.edited: set[int] = set()

    def _item(self, number: int) -> ContentItem:
        return ContentItem(
            item_id=f"jira-{number}",
            title=f"Jira {number}" + (" (edited)" if number in self.edited else ""),
            source_url=f"https://jira.example/browse/{number}",
            last_modified=datetime.now(timezone.utc),
            content_type="application/json",
            space_or_project="PAY",
            version=str(number),
            extra={"issue_id": str(FIRST_ISSUE_ID + number), "issue_key": f"PAY-{number}"},
        )

    async def discover(self, since=None):
        self.seen_since.append(since)
        if self.discovery_error is not None:
            raise self.discovery_error
        renamed, self.renamed = self.renamed, {}
        for number in sorted(self.in_query):
            if since is None or number in self.changed:
                item = self._item(number)
                item.renamed_from = renamed.get(number)
                yield item

    async def rediscover(self, item):
        number = _issue_number(item)
        return self._item(number) if number in self.in_query else None

    def _break(self, stage: str, item: ContentItem) -> None:
        broken = self.broken.get(_issue_number(item))
        if broken is not None and broken[0] == stage:
            raise broken[1]

    async def fetch(self, item):
        self.fetched.append(item.item_id)
        self._break("fetch", item)
        return await super().fetch(item)

    async def normalize(self, raw):
        self._break("normalize", raw.item)
        return await super().normalize(raw)

    async def list_scope(self):
        self.listings += 1
        if self.listing_error is not None:
            raise self.listing_error
        return ScopeListing(kind=self.listing_kind, doc_ids=frozenset(f"jira-{number}" for number in self.in_query))

    async def confirm_absent(self, items):
        if self.confirm_error is not None:
            raise self.confirm_error
        self.confirmed.extend(item.item_id for item in items)
        return {
            item.item_id: AbsenceAnswer.EXISTS if _issue_number(item) in self.existing else AbsenceAnswer.ABSENT
            for item in items
        }

    def move_on(self, *, existing: set[int], in_query: set[int] | None = None, changed: set[int] = frozenset()) -> None:
        self.existing = set(existing)
        self.in_query = set(existing if in_query is None else in_query)
        self.changed = set(changed)
        self.fetched.clear()
        self.confirmed.clear()


class UnlistedJiraProject(JiraProject):
    """A configuration that cannot list its scope, so its listing is never asked for."""

    @classmethod
    def lists_scope(cls, config) -> bool:
        return False

    async def list_scope(self):
        raise AssertionError("a configuration that cannot list is never listed")


class Workspace:
    """A Jira Source whose runs commit through a recording derivation consumer, or through none."""

    def __init__(self, db: Database, *, derives: bool = True) -> None:
        self.db = db
        self.consumer = RecordingConsumer(db) if derives else None

    def orchestrator(self) -> GeneSyncOrchestrator:
        return GeneSyncOrchestrator(
            db=self.db,
            doc_store=StubDocumentStore(),
            derivation=self.consumer,
            max_concurrent=1,
            retry_sleep=_skip_retry_delay,
        )

    async def sync(
        self,
        gene: JiraProject,
        *,
        force_full_sync: bool = False,
        retry: FailedItemRetry = FailedItemRetry.ALL,
        excluded_scope_gene=None,
    ):
        """Sync as a person requests it."""
        return await self.orchestrator().sync_gene(
            gene=gene,
            source_name="Jira",
            source_id=SOURCE_ID,
            force_full_sync=force_full_sync,
            failed_item_retry=retry,
            excluded_scope_gene=excluded_scope_gene,
        )

    async def reprocess(self, gene: JiraProject, *numbers: int):
        return await self.orchestrator().sync_gene(
            gene=gene,
            source_name="Jira",
            source_id=SOURCE_ID,
            execution_mode=SourceSyncMode.REPROCESS,
            reprocess_doc_ids=frozenset(f"jira-{number}" for number in numbers),
        )

    async def ledger(self) -> dict[str, ContentItem | None]:
        return {failure.document_id: failure.item for failure in await self.db.list_source_item_failures(source_id=SOURCE_ID)}

    async def unit_id(self, doc_id: str) -> str:
        unit = await self.db.find_source_unit_by_document_id(SOURCE_ID, doc_id, current_only=True)
        assert unit is not None
        return unit.id

    async def recorded_unlisted_present_count(self) -> int | None:
        latest = (await self.db.get_sync_history(source=SOURCE_ID, limit=1))[0]
        return latest["unlisted_present_count"]

    async def held(self) -> set[str]:
        return await self.db.list_indexed_doc_ids(SOURCE_ID)

    async def recorded_skip_reason(self) -> str | None:
        latest = (await self.db.get_sync_history(source=SOURCE_ID, limit=1))[0]
        return latest["absence_check_skipped_reason"]

    def tombstoned(self) -> list[str]:
        return list(self.consumer.removed)


async def _open_workspace(tmp_path, *, derives: bool = True):
    database = Database(str(tmp_path / "absence.db"))
    await database.connect()
    await database.upsert_source(
        id=SOURCE_ID,
        type="jira",
        name="Jira",
        config_json=json.dumps(JIRA_CONFIG),
        access_policy="workspace",
        owner_user_id="dev",
    )
    try:
        yield Workspace(database, derives=derives)
    finally:
        await database.close()


@pytest.fixture
async def workspace(tmp_path):
    async for opened in _open_workspace(tmp_path):
        yield opened


@pytest.fixture
async def workspace_without_derivation(tmp_path):
    async for opened in _open_workspace(tmp_path, derives=False):
        yield opened


async def _rows(db: Database, sql: str, *params: object) -> list[tuple]:
    async with db.db.execute(sql, params) as cursor:
        return [tuple(row) for row in await cursor.fetchall()]


async def _synced(workspace: Workspace, gene: JiraProject) -> None:
    first = await workspace.sync(gene)
    assert first.last_sync_status == "success"
    workspace.consumer.removed.clear()
    workspace.consumer.events.clear()


@pytest.mark.asyncio
async def test_a_renamed_file_is_committed_then_its_old_unit_is_tombstoned_in_an_incremental_run(workspace):
    repository = JiraProject(existing={0, 2}, listing_kind=ScopeListingKind.EXISTENCE)
    await _synced(workspace, repository)

    # The file behind jira-2 was renamed to jira-1.
    repository.move_on(existing={0, 1}, changed={1})
    state = await workspace.sync(repository)

    assert state.last_sync_status == "success"
    assert repository.seen_since[-1] is not None
    assert workspace.consumer.events == [("commit", "jira-1"), ("tombstone", "jira-2")]
    assert repository.confirmed == []
    assert await workspace.held() == {"jira-0", "jira-1"}
    assert await workspace.db.get_document("jira-2") is None


@pytest.mark.asyncio
async def test_a_deleted_issue_is_tombstoned_in_an_incremental_run(workspace):
    project = JiraProject(existing={0, 1})
    await _synced(workspace, project)

    project.move_on(existing={0})
    state = await workspace.sync(project)

    assert state.last_sync_status == "success"
    assert project.seen_since[-1] is not None
    assert project.confirmed == ["jira-1"]
    assert workspace.tombstoned() == ["jira-1"]
    assert await workspace.held() == {"jira-0"}
    assert state.absence_check_skipped_reason is None
    assert await workspace.recorded_skip_reason() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("force_full_sync", [False, True], ids=["incremental", "force-full"])
async def test_an_issue_that_leaves_the_query_but_still_exists_keeps_its_unit(workspace, force_full_sync):
    """An issue older than a relative-date window, closed under a status filter, or a page moved out of its tree."""
    project = JiraProject(existing={0, 1})
    await _synced(workspace, project)

    project.move_on(existing={0, 1}, in_query={0})
    state = await workspace.sync(project, force_full_sync=force_full_sync)

    assert state.last_sync_status == "success"
    assert project.confirmed == ["jira-1"]
    assert workspace.tombstoned() == []
    assert await workspace.held() == {"jira-0", "jira-1"}
    # It is not refreshed while it stays outside the query.
    assert "jira-1" not in project.fetched


@pytest.mark.asyncio
async def test_an_issue_that_reenters_the_query_is_refreshed_and_a_later_deletion_is_still_found(workspace):
    project = JiraProject(existing={0, 1})
    await _synced(workspace, project)
    project.move_on(existing={0, 1}, in_query={0})
    await workspace.sync(project)

    project.move_on(existing={0, 1}, changed={1})
    await workspace.sync(project)
    assert project.fetched == ["jira-1"]

    project.move_on(existing={0}, in_query={0})
    await workspace.sync(project)
    assert workspace.tombstoned() == ["jira-1"]


@pytest.mark.asyncio
async def test_an_incomplete_listing_removes_nothing_and_the_run_still_succeeds(workspace, caplog):
    project = JiraProject(existing={0, 1})
    await _synced(workspace, project)

    project.move_on(existing={0})
    project.listing_error = RuntimeError("Jira search total changed during pagination")
    with caplog.at_level(logging.WARNING, logger="apive.pipeline.sync"):
        state = await workspace.sync(project)

    assert state.last_sync_status == "success"
    assert workspace.tombstoned() == []
    assert await workspace.held() == {"jira-0", "jira-1"}
    assert state.absence_check_skipped_reason == "scope_listing_failed"
    assert await workspace.recorded_skip_reason() == "scope_listing_failed"
    assert "Jira search total changed during pagination" in caplog.text

    project.listing_error = None
    state = await workspace.sync(project)
    assert workspace.tombstoned() == ["jira-1"]
    assert state.absence_check_skipped_reason is None
    assert await workspace.recorded_skip_reason() is None


@pytest.mark.asyncio
async def test_a_rejected_credential_fails_the_run_and_removes_nothing(workspace):
    project = JiraProject(existing={0, 1})
    await _synced(workspace, project)

    project.move_on(existing={0})
    request = httpx.Request("GET", "https://jira.example/rest/api/2/search")
    project.discovery_error = httpx.HTTPStatusError(
        "unauthorized", request=request, response=httpx.Response(httpx.codes.UNAUTHORIZED, request=request)
    )
    state = await workspace.sync(project)

    assert state.last_sync_status == "failed"
    assert workspace.tombstoned() == []
    assert await workspace.held() == {"jira-0", "jira-1"}


@pytest.mark.asyncio
async def test_a_failed_confirmation_removes_nothing_and_the_run_still_succeeds(workspace):
    project = JiraProject(existing={0, 1})
    await _synced(workspace, project)

    project.move_on(existing={0})
    project.confirm_error = httpx.ConnectError("connection reset")
    state = await workspace.sync(project)

    assert state.last_sync_status == "success"
    assert workspace.tombstoned() == []
    assert await workspace.held() == {"jira-0", "jira-1"}
    assert state.absence_check_skipped_reason == "absence_confirmation_failed"
    assert await workspace.recorded_skip_reason() == "absence_confirmation_failed"


@pytest.mark.asyncio
async def test_a_source_that_cannot_list_its_scope_skips_no_absence_check(workspace):
    project = UnlistedJiraProject(existing={0, 1})
    await _synced(workspace, project)

    project.move_on(existing={0})
    state = await workspace.sync(project)

    assert state.last_sync_status == "success"
    assert workspace.tombstoned() == []
    assert state.absence_check_skipped_reason is None
    assert await workspace.recorded_skip_reason() is None


@pytest.mark.asyncio
async def test_runs_where_nothing_changed_at_the_provider_remove_nothing(workspace):
    project = JiraProject(existing={0, 1})
    await _synced(workspace, project)

    for _ in range(2):
        project.move_on(existing={0, 1})
        state = await workspace.sync(project)
        assert state.last_sync_status == "success"

    assert project.seen_since[-1] is not None
    assert project.fetched == []
    assert project.confirmed == []
    assert workspace.tombstoned() == []
    assert await workspace.held() == {"jira-0", "jira-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("listing_kind", [ScopeListingKind.EXISTENCE, ScopeListingKind.QUERY])
@pytest.mark.parametrize("stage", ["fetch", "normalize", "projection", "derivation"])
async def test_a_failed_document_does_not_hold_back_the_removal_of_one_the_listing_left_out(
    workspace, monkeypatch, listing_kind, stage,
):
    project = JiraProject(existing={0, 1, 2}, listing_kind=listing_kind)
    await _synced(workspace, project)

    # jira-1 was edited and fails at ``stage``; jira-2 was deleted.
    project.move_on(existing={0, 1}, changed={1})
    project.edited.add(1)
    if stage in {"fetch", "normalize"}:
        project.broken[1] = (stage, ValueError(f"{stage} failed"))
    elif stage == "projection":
        project_item = GeneSyncOrchestrator._project_fetched_item

        async def failing_projection(self, **kwargs):
            if kwargs["item"].item_id == "jira-1":
                raise ValueError("projection failed")
            return await project_item(self, **kwargs)

        monkeypatch.setattr(GeneSyncOrchestrator, "_project_fetched_item", failing_projection)
    else:
        workspace.consumer.refuse.add("jira-1")
    state = await workspace.sync(project)

    assert state.last_sync_status == "partial"
    assert {failed.doc_id for failed in state.failed_docs} == {"jira-1"}
    assert workspace.tombstoned() == ["jira-2"]
    assert await workspace.held() == {"jira-0", "jira-1"}
    assert project.confirmed == ([] if listing_kind is ScopeListingKind.EXISTENCE else ["jira-2"])
    assert state.absence_check_skipped_reason is None


@pytest.mark.asyncio
async def test_a_query_listing_records_how_many_unlisted_issues_still_exist(workspace):
    project = JiraProject(existing={0, 1, 2})
    await _synced(workspace, project)

    # jira-1 left the query but still exists; jira-2 was deleted.
    project.move_on(existing={0, 1}, in_query={0})
    state = await workspace.sync(project)

    assert workspace.tombstoned() == ["jira-2"]
    assert state.unlisted_present_count == 1
    assert await workspace.recorded_unlisted_present_count() == 1

    project.move_on(existing={0, 1}, in_query={0, 1})
    state = await workspace.sync(project)
    assert state.unlisted_present_count is None
    assert await workspace.recorded_unlisted_present_count() is None


@pytest.mark.asyncio
async def test_an_existence_listing_records_no_unlisted_present_count(workspace):
    repository = JiraProject(existing={0, 1}, listing_kind=ScopeListingKind.EXISTENCE)
    await _synced(workspace, repository)

    repository.move_on(existing={0})
    state = await workspace.sync(repository)

    assert workspace.tombstoned() == ["jira-1"]
    assert state.unlisted_present_count is None
    assert await workspace.recorded_unlisted_present_count() is None


@pytest.mark.asyncio
async def test_a_run_lists_its_scope_once_and_keeps_that_listing(workspace):
    project = JiraProject(existing={0, 1, 2, 3})
    project.broken[3] = ("fetch", ValueError("fetch failed"))
    await workspace.sync(project)
    assert set(await workspace.ledger()) == {"jira-3"}
    project.listings = 0

    # The ledger row is retried through rediscovery after the listing was
    # taken, and the absence step reads that same listing.
    project.move_on(existing={0, 1, 2, 3}, in_query={0, 1, 3})
    project.broken.clear()
    state = await workspace.sync(project)

    assert state.last_sync_status == "success"
    assert project.listings == 1
    assert "jira-3" in project.fetched
    assert project.confirmed == ["jira-2"]
    assert await workspace.ledger() == {}


@pytest.mark.asyncio
async def test_a_failed_listing_keeps_ledger_rows_an_existence_listing_would_settle(workspace):
    repository = JiraProject(existing={0, 1}, listing_kind=ScopeListingKind.EXISTENCE)
    repository.broken[1] = ("fetch", ValueError("fetch failed"))
    assert (await workspace.sync(repository)).last_sync_status == "partial"
    assert set(await workspace.ledger()) == {"jira-1"}

    # jira-1 is gone; a scheduled run leaves this release's deterministic failure alone.
    repository.move_on(existing={0})
    repository.listing_error = RuntimeError("tree truncated")
    state = await workspace.sync(repository, retry=SCHEDULED)

    assert state.absence_check_skipped_reason == "scope_listing_failed"
    assert set(await workspace.ledger()) == {"jira-1"}

    repository.listing_error = None
    state = await workspace.sync(repository, retry=SCHEDULED)

    assert state.absence_check_skipped_reason is None
    assert repository.fetched == []
    assert await workspace.ledger() == {}


@pytest.mark.asyncio
async def test_a_reprocess_never_lists_its_scope(workspace):
    project = JiraProject(existing={0, 1})
    await _synced(workspace, project)

    project.move_on(existing={0})
    project.listings = 0
    project.listing_error = AssertionError("a reprocess does not list")
    state = await workspace.reprocess(project, 0)

    assert state.last_sync_status == "success"
    assert project.listings == 0
    assert workspace.tombstoned() == []
    assert state.absence_check_skipped_reason is None


@pytest.mark.asyncio
async def test_an_existence_listing_removes_unlisted_units_and_settles_unlisted_rows(workspace):
    folder = JiraProject(existing={0, 1, 2}, listing_kind=ScopeListingKind.EXISTENCE)
    folder.broken[2] = ("fetch", ValueError("file unreadable"))
    assert (await workspace.sync(folder)).last_sync_status == "partial"
    assert set(await workspace.ledger()) == {"jira-2"}
    workspace.consumer.removed.clear()
    workspace.consumer.events.clear()

    # jira-1 and jira-2, which never became a Unit, left the folder.
    folder.move_on(existing={0})
    state = await workspace.sync(folder, retry=SCHEDULED)

    assert state.last_sync_status == "success"
    assert workspace.tombstoned() == ["jira-1"]
    assert await workspace.held() == {"jira-0"}
    assert await workspace.ledger() == {}
    assert state.unlisted_present_count is None


def test_an_item_payload_names_its_predecessor_only_when_it_has_one():
    item = ContentItem(
        item_id="github-new",
        title="Design",
        source_url="https://github.example/acme/pay/new/design.md",
        last_modified=datetime(2026, 10, 1, tzinfo=timezone.utc),
        extra={"relative_path": "new/design.md"},
    )
    payload = item.to_payload()

    assert "renamed_from" not in payload
    assert json.dumps(payload, sort_keys=True) == json.dumps(
        {
            "item_id": "github-new",
            "title": "Design",
            "source_url": "https://github.example/acme/pay/new/design.md",
            "last_modified": "2026-10-01T00:00:00+00:00",
            "content_type": "text/html",
            "space_or_project": "",
            "version": "",
            "author": None,
            "labels": [],
            "extra": {"relative_path": "new/design.md"},
        },
        sort_keys=True,
    )
    assert ContentItem.from_payload(payload) == item

    item.renamed_from = "acme/pay:old/design.md"
    assert item.to_payload()["renamed_from"] == "acme/pay:old/design.md"
    assert ContentItem.from_payload(item.to_payload()) == item


async def _renamed_and_failed(workspace) -> JiraProject:
    """jira-2 and jira-3 are held; jira-2 was renamed to jira-1, whose fetch fails, and jira-3 was deleted."""
    repository = JiraProject(existing={0, 2, 3}, listing_kind=ScopeListingKind.EXISTENCE)
    await _synced(workspace, repository)
    repository.move_on(existing={0, 1}, changed={1})
    repository.renamed[1] = "jira-2"
    repository.broken[1] = ("fetch", ValueError("fetch failed"))
    return repository


@pytest.mark.asyncio
async def test_a_failed_renamed_item_keeps_its_predecessor_and_nothing_else(workspace):
    repository = await _renamed_and_failed(workspace)

    state = await workspace.sync(repository)

    assert state.last_sync_status == "partial"
    assert workspace.tombstoned() == ["jira-3"]
    assert await workspace.held() == {"jira-0", "jira-2"}
    assert (await workspace.ledger())["jira-1"].renamed_from == "jira-2"


@pytest.mark.asyncio
async def test_a_predecessor_is_kept_until_its_renamed_item_commits(workspace):
    repository = await _renamed_and_failed(workspace)
    predecessor = "jira-2"
    predecessor_unit_id = await workspace.unit_id("jira-2")
    await workspace.sync(repository)

    # The provider reported the rename once: a fresh item of jira-1, which
    # names no predecessor, fails again and keeps the rename its row recorded.
    repository.move_on(existing={0, 1}, changed={1})
    state = await workspace.sync(repository)
    assert state.last_sync_status == "partial"
    assert (await workspace.ledger())["jira-1"].renamed_from == predecessor
    assert await workspace.held() == {"jira-0", "jira-2"}

    # A scheduled run leaves jira-1 alone; only its ledger row names jira-2.
    repository.move_on(existing={0, 1})
    state = await workspace.sync(repository, retry=SCHEDULED)
    assert repository.fetched == []
    assert workspace.tombstoned() == ["jira-3"]
    assert await workspace.held() == {"jira-0", "jira-2"}

    # Once jira-1 commits, it continues jira-2's Unit.
    repository.broken.clear()
    repository.move_on(existing={0, 1}, changed={1})
    state = await workspace.sync(repository)
    assert state.last_sync_status == "success"
    assert workspace.tombstoned() == ["jira-3"]
    assert await workspace.held() == {"jira-0", "jira-1"}
    assert await workspace.unit_id("jira-1") == predecessor_unit_id
    assert await workspace.ledger() == {}


@pytest.mark.asyncio
async def test_a_chained_rename_keeps_the_unit_its_last_name_holds(workspace):
    repository = JiraProject(existing={0, 2}, listing_kind=ScopeListingKind.EXISTENCE)
    await _synced(workspace, repository)
    unit_id = await workspace.unit_id("jira-2")
    # jira-2 was renamed to jira-1, which committed to jira-2's Unit.
    repository.move_on(existing={0, 1}, changed={1})
    repository.renamed[1] = "jira-2"
    assert (await workspace.sync(repository)).last_sync_status == "success"
    assert await workspace.unit_id("jira-1") == unit_id

    # Then jira-1 was renamed to jira-3, whose fetch fails.
    repository.move_on(existing={0, 3}, changed={3})
    repository.renamed[3] = "jira-1"
    repository.broken[3] = ("fetch", ValueError("fetch failed"))
    state = await workspace.sync(repository)

    assert state.last_sync_status == "partial"
    assert workspace.tombstoned() == []
    assert await workspace.held() == {"jira-0", "jira-1"}

    repository.broken.clear()
    repository.move_on(existing={0, 3}, changed={3})
    state = await workspace.sync(repository)

    assert state.last_sync_status == "success"
    assert workspace.tombstoned() == []
    assert await workspace.held() == {"jira-0", "jira-3"}
    assert await workspace.unit_id("jira-3") == unit_id


@pytest.mark.asyncio
async def test_a_query_listing_keeps_a_predecessor_without_asking_the_provider_about_it(workspace):
    project = JiraProject(existing={0, 2, 3})
    await _synced(workspace, project)

    # jira-2 was renamed to jira-1, whose fetch fails; jira-3 was deleted.
    project.move_on(existing={0, 1}, changed={1})
    project.renamed[1] = "jira-2"
    project.broken[1] = ("fetch", ValueError("fetch failed"))
    state = await workspace.sync(project)

    assert project.confirmed == ["jira-3"]
    assert workspace.tombstoned() == ["jira-3"]
    assert await workspace.held() == {"jira-0", "jira-2"}
    assert state.unlisted_present_count == 0


@pytest.mark.asyncio
async def test_an_unlisted_document_whose_item_cannot_be_rebuilt_is_kept_and_counted(workspace, monkeypatch):
    project = JiraProject(existing={0, 1, 2})
    await _synced(workspace, project)
    rebuild = collection_family_module.stored_source_item

    async def stored_source_item(db, *, source_id, document_id):
        if document_id == "jira-1":
            raise StoredDocumentUnavailable(StoredDocumentUnavailableReason.SOURCE_UNIT_MISSING, document_id)
        return await rebuild(db, source_id=source_id, document_id=document_id)

    monkeypatch.setattr(collection_family_module, "stored_source_item", stored_source_item)
    project.move_on(existing={0})
    state = await workspace.sync(project)

    assert project.confirmed == ["jira-2"]
    assert workspace.tombstoned() == ["jira-2"]
    assert await workspace.held() == {"jira-0", "jira-1"}
    assert state.unlisted_present_count == 1


@pytest.mark.asyncio
async def test_without_a_derivation_consumer_a_sync_commits_each_revision_with_its_passages(
    workspace_without_derivation,
):
    workspace = workspace_without_derivation
    project = JiraProject(existing={0, 1})

    state = await workspace.sync(project)

    assert state.last_sync_status == "success"
    assert (state.docs_processed, state.docs_updated, state.memories_extracted) == (2, 2, 0)
    assert await workspace.held() == {"jira-0", "jira-1"}
    for doc_id in ("jira-0", "jira-1"):
        assert await workspace.db.get_document(doc_id) is not None
        unit_id = await workspace.unit_id(doc_id)
        assert await _rows(workspace.db, "SELECT COUNT(*) FROM source_passages WHERE source_unit_id = ?", unit_id) != [
            (0,)
        ]
    assert await _rows(workspace.db, "SELECT doc_id, change_type FROM changelog ORDER BY doc_id") == [
        ("jira-0", "created"),
        ("jira-1", "created"),
    ]
    assert await _rows(workspace.db, "SELECT COUNT(*) FROM memories") == [(0,)]
    assert await _rows(workspace.db, "SELECT COUNT(*) FROM source_derivation_attempts") == [(0,)]

    # An edited issue commits its new revision, whose passages replace the old ones.
    unit_id = await workspace.unit_id("jira-0")
    before = await workspace.db.get_current_source_unit_revision(unit_id)
    old_passages = await _rows(workspace.db, "SELECT id FROM source_passages WHERE source_unit_id = ?", unit_id)
    project.edited.add(0)
    project.move_on(existing={0, 1}, changed={0})

    state = await workspace.sync(project)

    assert state.last_sync_status == "success"
    after = await workspace.db.get_current_source_unit_revision(unit_id)
    assert after.id != before.id
    passages = await _rows(
        workspace.db, "SELECT observation_revision_id FROM source_passages WHERE source_unit_id = ?", unit_id
    )
    assert passages
    assert set(await _rows(workspace.db, "SELECT id FROM source_passages WHERE source_unit_id = ?", unit_id)) != set(
        old_passages
    )
    current_observations = await workspace.db.get_current_source_observation_revisions(unit_id)
    assert {row[0] for row in passages} <= {revision.id for revision in current_observations.values()}


@pytest.mark.asyncio
async def test_without_a_derivation_consumer_a_removed_issue_takes_its_document_and_passages(
    workspace_without_derivation,
):
    workspace = workspace_without_derivation
    project = JiraProject(existing={0, 1})
    assert (await workspace.sync(project)).last_sync_status == "success"
    removed_unit = await workspace.unit_id("jira-1")
    assert await _rows(
        workspace.db, "SELECT COUNT(*) FROM source_passages WHERE source_unit_id = ?", removed_unit
    ) != [(0,)]

    project.move_on(existing={0})
    state = await workspace.sync(project)

    assert state.last_sync_status == "success"
    assert await workspace.held() == {"jira-0"}
    assert await workspace.db.get_document("jira-1") is None
    assert await _rows(
        workspace.db, "SELECT COUNT(*) FROM source_passages WHERE source_unit_id = ?", removed_unit
    ) == [(0,)]



async def _dormant_memory(db: Database, memory_id: str, *, doc_ids: tuple[str, ...]) -> None:
    """A Memory an earlier release derived from these Documents of the Source, with active Support on each one's Unit."""

    now = "2026-11-01T08:00:00+00:00"
    await db.db.execute(
        """INSERT INTO memories (id, memory_type, content, content_hash, visibility, status, created_at, updated_at)
           VALUES (?, 'fact', ?, ?, 'workspace', 'active', ?, ?)""",
        (memory_id, f"A fact from {', '.join(doc_ids)}.", f"hash-{memory_id}", now, now),
    )
    for doc_id in doc_ids:
        unit = await db.find_source_unit_by_document_id(SOURCE_ID, doc_id, current_only=True)
        assert unit is not None
        evidence_id = f"eu-{memory_id}-{doc_id}"
        await db.db.execute(
            """INSERT INTO memory_sources (memory_id, doc_id, source_id, source_type, excerpt, support_kind,
                                           added_at, source_updated_at)
               VALUES (?, ?, ?, 'jira', 'An excerpt.', 'extracted', ?, ?)""",
            (memory_id, doc_id, SOURCE_ID, now, now),
        )
        await db.db.execute(
            """INSERT INTO evidence_units (id, source_id, doc_id, source_type, source_lineage_id, content,
                                           evidence_provenance)
               VALUES (?, ?, ?, 'jira', ?, 'An excerpt.', 'projection')""",
            (evidence_id, SOURCE_ID, doc_id, unit.id),
        )
        await db.db.execute(
            """INSERT INTO memory_unit_support_assertions (id, memory_id, evidence_unit_id, source_id,
                                                           access_context_hash, active, created_at)
               VALUES (?, ?, ?, ?, 'ctx', 1, ?)""",
            (f"sup-{memory_id}-{doc_id}", memory_id, evidence_id, SOURCE_ID, now),
        )
    await db.db.commit()


@pytest.mark.asyncio
async def test_without_a_derivation_consumer_a_removed_issue_releases_the_support_of_dormant_memories(
    workspace_without_derivation,
):
    """An installation upgraded past Memory (OSS ADR 0062) still removes a Document its dormant Memories name."""

    workspace = workspace_without_derivation
    project = JiraProject(existing={0, 1})
    assert (await workspace.sync(project)).last_sync_status == "success"
    await _dormant_memory(workspace.db, "mem-only-1", doc_ids=("jira-1",))
    await _dormant_memory(workspace.db, "mem-both", doc_ids=("jira-0", "jira-1"))

    project.move_on(existing={0})
    state = await workspace.sync(project)

    assert state.last_sync_status == "success"
    assert await workspace.ledger() == {}
    assert await workspace.held() == {"jira-0"}
    assert await workspace.db.get_document("jira-1") is None
    assert await _rows(
        workspace.db, "SELECT id, status, retirement_reason, corroboration_count FROM memories ORDER BY id"
    ) == [("mem-both", "active", None, 1), ("mem-only-1", "retired", "source_deleted", 0)]
    assert await _rows(workspace.db, "SELECT memory_id, doc_id FROM memory_sources") == [("mem-both", "jira-0")]
    assert await _rows(
        workspace.db, "SELECT id FROM memory_unit_support_assertions WHERE active = 1"
    ) == [("sup-mem-both-jira-0",)]
    # The retired Memory leaves the vector index through the outbox, as Source removal's do.
    assert await _rows(workspace.db, "SELECT memory_id, status FROM source_deletion_vector_outbox") == [
        ("mem-only-1", "pending")
    ]

    # A later sync has nothing left to release.
    assert (await workspace.sync(project)).last_sync_status == "success"
    assert await _rows(workspace.db, "SELECT memory_id FROM source_deletion_vector_outbox") == [("mem-only-1",)]


@pytest.mark.asyncio
async def test_without_a_derivation_consumer_a_renamed_issue_moves_the_provenance_of_dormant_memories(
    workspace_without_derivation,
):
    workspace = workspace_without_derivation
    repository = JiraProject(existing={0, 2}, listing_kind=ScopeListingKind.EXISTENCE)
    assert (await workspace.sync(repository)).last_sync_status == "success"
    unit_id = await workspace.unit_id("jira-2")
    await _dormant_memory(workspace.db, "mem-renamed", doc_ids=("jira-2",))

    # jira-2 was renamed to jira-1, which continues jira-2's Unit.
    repository.move_on(existing={0, 1}, changed={1})
    repository.renamed[1] = "jira-2"
    state = await workspace.sync(repository)

    assert state.last_sync_status == "success"
    assert await workspace.held() == {"jira-0", "jira-1"}
    assert await workspace.unit_id("jira-1") == unit_id
    assert await workspace.db.get_document("jira-2") is None
    assert await _rows(workspace.db, "SELECT id, status FROM memories") == [("mem-renamed", "active")]
    assert await _rows(workspace.db, "SELECT memory_id, doc_id FROM memory_sources") == [("mem-renamed", "jira-1")]
