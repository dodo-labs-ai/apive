"""Stored input is current, reprocess reads the provider, revisions are content-addressed,
and recovery isolates Source Units."""
from __future__ import annotations
import hashlib
import json
from datetime import datetime, timezone
import httpx
import pytest
from apive.models import (
    AbsenceAnswer,
    ContentItem,
    GeneMetadata,
    NormalizedContent,
    RawContent,
    ScopeListing,
    ScopeListingKind,
    SourceUnitInput,
)
from apive.pipeline.sync import GeneSyncOrchestrator, SourceSyncMode
from apive.source_adapters.jira import changelog_semantic_class as jira_changelog_semantic_class
from apive.sources.item_failures import FailedItemRetry
from apive.storage.database import Database
from apive.storage.document_store import StoredDocumentArtifact
from tests.support.recording_consumer_fixture import RecordingConsumer
from tests.sources.test_sync_bookkeeping import StubDocumentStore, _skip_retry_delay
from tests.support.connector_http_fixture import (
    FakeConnectorHttp,
)
from tests.support.gene_fixture import (
    FakeGene,
)
SOURCE_ID = "src-jira"
ISSUES = {"PAY-1": "400001", "PAY-2": "400002"}
SYNCED_AT = datetime(2026, 9, 20, tzinfo=timezone.utc)
DOMAIN_HISTORY = {"id": "9001", "created": "2026-09-01T08:00:00.000+0000", "items": [{"field": "summary"}]}
SPRINT_HISTORY = {
    "id": "9002", "created": "2026-09-02T08:00:00.000+0000",
    "items": [{"field": "Sprint", "toString": "Sprint 5"}],
}
def doc_id(issue_key: str) -> str:
    return f"jira-{issue_key}"


def authored(history: dict, author: str) -> dict:
    return {**history, "author": {"displayName": author}}


class JiraProvider(FakeGene):
    """A Jira provider whose issues carry changelog entries that never reach the markdown."""

    listing_kinds = frozenset({ScopeListingKind.QUERY})

    def __init__(self) -> None:
        super().__init__()
        self.histories: dict[str, list[dict]] = {key: [authored(DOMAIN_HISTORY, "Ann")] for key in ISSUES}
        self.removed: set[str] = set()
        self.rediscovered: list[str] = []
        self.urls = {key: f"https://jira.example/browse/{key}" for key in ISSUES}

    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="jira", display_name="Jira", description="", default_sync_interval_minutes=60,
            auth_method="pat", data_shape="ticket",
        )

    def raw_from_stored_input(self, item: ContentItem, body: bytes, content_type: str) -> RawContent:
        return RawContent(item=item, body=body, content_type=content_type)

    def requires_pdf_artifact(self, **kwargs) -> bool:
        return False

    async def authenticate(self) -> None:
        return None

    def _item(self, issue_key: str) -> ContentItem:
        return ContentItem(
            item_id=doc_id(issue_key), title=f"{issue_key}: Payroll run",
            source_url=self.urls[issue_key], last_modified=SYNCED_AT,
            content_type="application/json", space_or_project="PAY", version="1",
            extra={"issue_id": ISSUES[issue_key], "issue_key": issue_key},
        )

    async def discover(self, since=None):
        for issue_key in ISSUES:
            if issue_key not in self.removed:
                yield self._item(issue_key)

    async def rediscover(self, item):
        issue_key = item.extra["issue_key"]
        self.rediscovered.append(issue_key)
        return None if issue_key in self.removed else self._item(issue_key)

    @classmethod
    def lists_scope(cls, config) -> bool:
        return True

    async def list_scope(self):
        return ScopeListing(
            kind=ScopeListingKind.QUERY,
            doc_ids=frozenset(doc_id(key) for key in ISSUES if key not in self.removed),
        )

    async def confirm_absent(self, items):
        return {
            item.item_id: AbsenceAnswer.ABSENT if item.extra["issue_key"] in self.removed else AbsenceAnswer.EXISTS
            for item in items
        }

    def payload(self, issue_key: str) -> bytes:
        histories = self.histories[issue_key]
        return json.dumps({
            "id": ISSUES[issue_key],
            "key": issue_key,
            "fields": {
                "summary": "Payroll run", "description": "Body", "status": None, "priority": None,
                "assignee": None, "labels": [], "resolution": None, "updated": SYNCED_AT.isoformat(),
            },
            "renderedFields": {"description": "<p>Body</p>"},
            "_comments": [], "_comments_included": True, "_comments_total": 0,
            "changelog": {"startAt": 0, "histories": histories, "total": len(histories)},
        }).encode("utf-8")

    async def fetch(self, item):
        return RawContent(item=item, body=self.payload(item.extra["issue_key"]), content_type="application/json")

    async def normalize(self, raw):
        return NormalizedContent(item=raw.item, markdown_body=f"# {raw.item.title}\n\nBody")


class RawKeepingDocumentStore(StubDocumentStore):
    """Keeps every stored body, as the real store does."""

    def store_raw(self, *, source_id, doc_id, title, content, content_type, extension=None):
        uri = super().store_raw(
            source_id=source_id, doc_id=doc_id, title=title, content=content,
            content_type=content_type, extension=extension,
        )
        self.source_artifacts[uri] = content
        return uri

    def get_artifact(self, uri, media_type):
        if uri not in self.source_artifacts:
            return None
        return StoredDocumentArtifact(uri=uri, filename=uri.rsplit("/", 1)[-1], media_type=media_type)


class Harness:
    """A Jira Source whose runs commit through a recording derivation consumer."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.store = RawKeepingDocumentStore()
        self.provider = JiraProvider()
        self.consumer = RecordingConsumer(db)

    def orchestrator(self) -> GeneSyncOrchestrator:
        return GeneSyncOrchestrator(
            db=self.db,
            doc_store=self.store,
            derivation=self.consumer,
            max_concurrent=1,
            retry_sleep=_skip_retry_delay,
        )

    async def sync(self, *, retry: FailedItemRetry = FailedItemRetry.ALL):
        """Sync as a person requests it; ``retry=RETRYABLE`` syncs as a schedule does."""
        return await self.orchestrator().sync_gene(
            gene=self.provider, source_name="Jira", source_id=SOURCE_ID, failed_item_retry=retry,
        )

    async def reprocess(self, *issue_keys: str):
        return await self.orchestrator().sync_gene(
            gene=self.provider, source_name="Jira", source_id=SOURCE_ID,
            execution_mode=SourceSyncMode.REPROCESS,
            reprocess_doc_ids=frozenset(doc_id(key) for key in issue_keys),
        )

    async def unit_id(self, issue_key: str) -> str:
        return (await self.db.find_source_unit_by_document_id(SOURCE_ID, doc_id(issue_key), current_only=True)).id

    async def current_changelog(self, issue_key: str) -> dict[str, str]:
        """Current changelog revisions of one issue, by provider key."""
        projection = await self.db.get_current_source_unit_projection(await self.unit_id(issue_key))
        observations = {observation.id: observation for observation in projection.observations}
        return {
            observations[revision.observation_id].provider_key: revision.id
            for revision in projection.observation_revisions
            if observations[revision.observation_id].observation_type == "changelog"
        }

    def stored_raw(self, uri: str) -> dict:
        return json.loads(self.store.source_artifacts[uri])


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "currency.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


async def synced(db: Database) -> Harness:
    await db.upsert_source(
        id=SOURCE_ID, type="jira", name="Jira", config_json="{}", access_policy="workspace", owner_user_id="dev",
    )
    harness = Harness(db)
    assert (await harness.sync()).last_sync_status == "success"
    return harness

async def _unit_input(db: Database, source_id: str, doc_id: str) -> SourceUnitInput | None:
    """The stored input of the Source's current Unit for the Document."""

    unit = await db.find_source_unit_by_document_id(source_id, doc_id, current_only=True)
    return await db.get_source_unit_input(unit.id) if unit is not None else None


@pytest.mark.asyncio
async def test_a_new_revision_stores_its_raw_input_although_the_markdown_is_unchanged(db):
    harness = await synced(db)
    before = await _unit_input(db, SOURCE_ID, doc_id("PAY-1"))
    harness.provider.histories["PAY-1"].append(authored(SPRINT_HISTORY, "Ann"))

    assert (await harness.sync()).last_sync_status == "success"

    after = await _unit_input(db, SOURCE_ID, doc_id("PAY-1"))
    assert after.normalized_content_hash == before.normalized_content_hash
    assert after.unit_revision_id != before.unit_revision_id
    assert after.raw_content_sha256 == hashlib.sha256(harness.provider.payload("PAY-1")).hexdigest()
    assert set(await harness.current_changelog("PAY-1")) == {"9001", "9002"}
    assert [history["id"] for history in harness.stored_raw(after.raw_content_uri)["changelog"]["histories"]] == [
        "9001", "9002",
    ]


@pytest.mark.asyncio
async def test_reprocess_reads_the_provider_and_keeps_entries_missing_only_from_stale_storage(db):
    harness = await synced(db)
    stale_body = harness.provider.payload("PAY-1")
    harness.provider.histories["PAY-1"].append(authored(SPRINT_HISTORY, "Ann"))
    assert (await harness.sync()).last_sync_status == "success"
    committed = await harness.current_changelog("PAY-1")
    # Stored input written before a sync kept it current lacks the newer entry.
    harness.store.source_artifacts[(await _unit_input(db, SOURCE_ID, doc_id("PAY-1"))).raw_content_uri] = stale_body

    state = await harness.reprocess("PAY-1")

    assert (state.last_sync_status, state.docs_failed) == ("success", 0)
    assert harness.provider.rediscovered == ["PAY-1"]
    assert await harness.current_changelog("PAY-1") == committed
    assert harness.consumer.projections[doc_id("PAY-1")].deltas[0].removed_observation_ids == ()


@pytest.mark.asyncio
async def test_a_document_the_provider_no_longer_returns_is_reported_and_keeps_its_unit(db):
    harness = await synced(db)
    unit_id = await harness.unit_id("PAY-1")
    committed = await db.get_current_source_unit_revision(unit_id)
    harness.provider.removed.add("PAY-1")
    harness.consumer.committed.clear()

    state = await harness.reprocess("PAY-1", "PAY-2")

    assert (state.docs_processed, state.docs_failed) == (1, 1)
    [failed] = state.failed_docs
    assert (failed.doc_id, failed.error.split(":")[0]) == (doc_id("PAY-1"), "provider_document_missing")
    assert await db.get_current_source_unit_revision(unit_id) == committed
    assert harness.consumer.committed == [doc_id("PAY-2")]


@pytest.mark.asyncio
async def test_a_value_that_returns_to_a_stored_revision_reuses_that_row_as_stored(db):
    harness = await synced(db)
    [first_id] = (await harness.current_changelog("PAY-1")).values()
    # The first revision was recorded before its changelog class was derived.
    await db.db.execute(
        "UPDATE source_observation_revisions SET metadata_json = ? WHERE id = ?",
        (json.dumps({"provider_key": "9001"}), first_id),
    )
    await db.db.commit()
    harness.provider.histories["PAY-1"] = [authored(DOMAIN_HISTORY, "Ann Lee")]
    assert (await harness.sync()).last_sync_status == "success"
    assert (await harness.current_changelog("PAY-1"))["9001"] != first_id

    harness.provider.histories["PAY-1"] = [authored(DOMAIN_HISTORY, "Ann")]
    state = await harness.sync()

    assert (state.last_sync_status, state.docs_failed) == ("success", 0)
    assert (await harness.current_changelog("PAY-1"))["9001"] == first_id
    stored = await db.get_source_observation_revisions((first_id,))
    assert dict(stored[first_id].metadata) == {"provider_key": "9001"}
    projection = harness.consumer.projections[doc_id("PAY-1")]
    [projected] = [revision for revision in projection.observation_revisions if revision.id == first_id]
    assert dict(projected.metadata) == {"provider_key": "9001"}


@pytest.mark.asyncio
async def test_the_migration_classifies_stored_changelog_revisions_without_a_class(tmp_path):
    path = tmp_path / "legacy.db"
    legacy = Database(str(path))
    await legacy.connect()
    try:
        await legacy.upsert_source(
            id=SOURCE_ID, type="jira", name="Jira", config_json="{}", access_policy="workspace",
            owner_user_id="dev",
        )
        harness = Harness(legacy)
        harness.provider.histories["PAY-1"].append(authored(SPRINT_HISTORY, "Ann"))
        assert (await harness.sync()).last_sync_status == "success"
        revisions = await harness.current_changelog("PAY-1")
        classified = {
            revision_id: {**dict(revision.metadata)}
            for revision_id, revision in (await legacy.get_source_observation_revisions(revisions.values())).items()
        }
        await legacy.db.execute(
            "UPDATE source_observation_revisions SET metadata_json = json_remove(metadata_json, '$.semantic_class')"
        )
        await legacy.db.execute("DELETE FROM schema_migrations WHERE version = 102")
        await legacy.db.commit()
    finally:
        await legacy.close()

    migrated = Database(str(path))
    await migrated.connect()
    try:
        stored = await migrated.get_source_observation_revisions(revisions.values())
        assert {revision_id: dict(revision.metadata) for revision_id, revision in stored.items()} == classified
        assert {
            revision.metadata["provider_key"]: revision.metadata["semantic_class"] for revision in stored.values()
        } == {
            "9001": jira_changelog_semantic_class(DOMAIN_HISTORY),
            "9002": jira_changelog_semantic_class(SPRINT_HISTORY),
        }
        assert jira_changelog_semantic_class(SPRINT_HISTORY) == "operational_transition"
    finally:
        await migrated.close()


def _jira_gene(handler):
    from apive.genes.jira_gene import JiraGene

    gene = JiraGene(
        config={"base_url": "https://jira.example.test", "pat": "token", "projects": ["PAY"]}, source_id=SOURCE_ID,
    )
    gene._client = FakeConnectorHttp(handler).client("https://jira.example.test", product_name="Jira")
    gene._auth_mode = "pat"
    gene._base_url = "https://jira.example.test"
    gene._hydrated_issues = {}
    return gene


@pytest.mark.asyncio
async def test_jira_rediscovers_one_issue_by_its_id_and_fetches_it_as_discovered():
    searches: list[dict] = []
    pay_1 = {
        "id": ISSUES["PAY-1"], "key": "PAY-1",
        "fields": {
            "summary": "Payroll run", "description": "Body", "status": None, "priority": None,
            "assignee": None, "resolution": None, "updated": "2026-09-21T08:00:00.000+0000",
            "project": {"key": "PAY"}, "labels": [], "comment": {"startAt": 0, "total": 0, "comments": []},
        },
        "changelog": {"startAt": 0, "total": 1, "histories": [DOMAIN_HISTORY]},
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rest/api/2/search"
        body = json.loads(request.content)
        searches.append(body)
        issues = [pay_1] if body["jql"].startswith(f"issuekey = {ISSUES['PAY-1']} ") else []
        return httpx.Response(httpx.codes.OK, json={"startAt": 0, "total": len(issues), "issues": issues})

    gene = _jira_gene(handler)
    stored = ContentItem(
        item_id=doc_id("PAY-1"), title="PAY-1: Old summary", source_url="https://jira.example.test/browse/PAY-1",
        last_modified=SYNCED_AT, extra={"issue_id": ISSUES["PAY-1"], "issue_key": "PAY-1"},
    )
    missing = ContentItem(
        item_id=doc_id("PAY-2"), title="PAY-2", source_url="https://jira.example.test/browse/PAY-2",
        last_modified=SYNCED_AT, extra={"issue_id": ISSUES["PAY-2"], "issue_key": "PAY-2"},
    )
    try:
        current = await gene.rediscover(stored)
        raw = await gene.fetch(current)
        assert await gene.rediscover(missing) is None
    finally:
        await gene.close()

    assert (current.item_id, current.title, current.version) == (
        doc_id("PAY-1"), "PAY-1: Payroll run", "2026-09-21T08:00:00.000+0000",
    )
    assert [history["id"] for history in json.loads(raw.body)["changelog"]["histories"]] == ["9001"]
    # The fetch reads the issue rediscovery returned; the provider is asked once per Document.
    assert [body["jql"] for body in searches] == [
        f"issuekey = {issue_id} AND (project in (PAY) AND issuetype in (Epic,Story,Bug,Task))"
        for issue_id in (ISSUES["PAY-1"], ISSUES["PAY-2"])
    ]
    assert all(body["validateQuery"] is False for body in searches)


def _confluence_page(page_id: str, **fields) -> dict:
    return {
        "id": page_id, "title": "Payroll runbook", "status": "current", "space": {"key": "PAY"},
        "version": {"number": 4, "when": "2026-09-21T08:00:00.000Z", "by": {"displayName": "Ann"}},
        "metadata": {"labels": {"results": []}}, "_links": {"webui": f"/pages/{page_id}"},
        **fields,
    }


def _labelled(page_id: str, *labels: str) -> dict:
    return {"id": page_id, "status": "current", "metadata": {"labels": {"results": [{"name": name} for name in labels]}}}


async def _rediscover_confluence(config: dict, pages: dict[str, dict]) -> dict[str, ContentItem | None]:
    from apive.genes.confluence_gene import ConfluenceGene

    expands: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        expands.append(request.url.params["expand"])
        page = pages.get(request.url.path.rsplit("/", 1)[-1])
        if page is None:
            return httpx.Response(httpx.codes.NOT_FOUND, json={"message": "No content found"})
        return httpx.Response(httpx.codes.OK, json=page)

    gene = ConfluenceGene(config={"base_url": "https://wiki.example.test", "pat": "token", **config}, source_id=SOURCE_ID)
    gene._client = FakeConnectorHttp(handler).client("https://wiki.example.test", product_name="Confluence")
    gene._api_prefix = ""
    gene._base_url = "https://wiki.example.test"
    try:
        found = {}
        for page_id in (*pages, "404"):
            stored = ContentItem(
                item_id=f"confluence-{page_id}", title="Payroll runbook", source_url="https://wiki.example.test",
                last_modified=SYNCED_AT, version="3", extra={"page_id": page_id, "space_key": "PAY"},
            )
            found[page_id] = await gene.rediscover(stored)
    finally:
        await gene.close()
    assert all(expand.startswith("version,metadata.labels,space") for expand in expands)
    return found


@pytest.mark.asyncio
async def test_confluence_rediscovers_the_current_pages_of_its_spaces():
    found = await _rediscover_confluence(
        {"spaces": ["PAY"], "exclude_labels": ["draft"]},
        {
            "42": _confluence_page("42"),
            "43": _confluence_page("43", status="archived"),
            "44": _confluence_page("44", space={"key": "HR"}),
            "45": _confluence_page("45", metadata={"labels": {"results": [{"name": "draft"}]}}),
            "47": _confluence_page("47", type="blogpost"),
        },
    )

    assert (found["42"].item_id, found["42"].version, found["42"].space_or_project) == ("confluence-42", "4", "PAY")
    assert {page_id for page_id, item in found.items() if item is None} == {"43", "44", "45", "47", "404"}


@pytest.mark.asyncio
async def test_confluence_rediscovers_the_pages_its_tree_discovery_reaches():
    root = "7"
    found = await _rediscover_confluence(
        {"page_tree_root": root, "exclude_labels": ["draft"]},
        {
            root: _confluence_page(root, status="archived"),
            "42": _confluence_page("42", ancestors=[_labelled("1"), _labelled(root), _labelled("8")]),
            "43": _confluence_page("43", ancestors=[_labelled("1")]),
            "44": _confluence_page("44", ancestors=[_labelled(root), _labelled("9", "draft")]),
            "45": _confluence_page("45", ancestors=[_labelled(root), {**_labelled("10"), "status": "archived"}]),
            "46": _confluence_page("46", status="trashed", ancestors=[_labelled(root)]),
            "47": _confluence_page("47", type="blogpost", ancestors=[_labelled(root)]),
        },
    )

    # The root is listed as discovery fetches it; the other pages only when discovery reaches them.
    assert {page_id for page_id, item in found.items() if item is not None} == {root, "42"}
    assert found["42"].space_or_project == "PAY"


def test_only_sources_with_a_provider_to_ask_rediscover_their_documents():
    from apive.genes import source_rediscovers_documents

    assert source_rediscovers_documents("jira", {})
    assert source_rediscovers_documents("confluence", {})
    for source_type in ("github_repo", "documentation_website", "teams", "local_markdown"):
        assert not source_rediscovers_documents(source_type, {})


