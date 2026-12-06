from __future__ import annotations
import asyncio
import html
import json
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
import pytest
from PIL import Image
from markdown_it import MarkdownIt
from apscheduler.triggers.date import DateTrigger
from apive.genes.base import SourceConfigurationError
from apive.genes.github_repo_gene import github_renamed_from
from apive.genes.toolkit.pdf import PdfMaterial
from apive.github_repo_utils import build_github_repo_doc_id
from apive.models import (
    ContentItem,
    GeneMetadata,
    NormalizedContent,
    RawContent,
    ScopeListing,
    ScopeListingKind,
    SourceUnitInput,
    FailedDoc,
    content_hash,
)
from apive.storage.memory_records.extraction import (
    MemoryExtractionResult,
    RawMemory,
)
from apive.pipeline.sync_memory import MemorySample
from apive.pipeline.sync import (
    DocumentLifecycleAdmission,
    ExtractionAdmission,
    ExtractionWorkPool,
    summarize_failed_documents,
)
from apive.runtime import SyncService
from apive.source_artifacts import (
    RawSourceArtifact,
    SourceArtifactDownload,
)
from apive.storage.memory_records.source_derivation import (
    SourceDerivationAttempt,
)
from apive.config import AgentEvaluationConfig, AppConfig
from apive.storage.database import Database
from apive.storage.database import MIGRATIONS
from apive.scheduler import SOURCE_SCHEDULE_SCAN_JOB_ID, SyncScheduler
from tests.memory_store_fixture import (
    OrchestratorMemoryStore,
)
from tests.llm_fixture import (
    NoopMemoryExtractor,
)
from tests.gene_fixture import (
    FakeGene,
)
from tests.generation_model_fixture import (
    assume_generation_model,
)
@pytest.fixture(autouse=True)
def _generation_model(monkeypatch):
    """The syncs of these tests start as they would with a generation model set up."""
    assume_generation_model(monkeypatch)


async def _no_device_source(source):
    raise AssertionError(f"no device Source is due here: {source['id']}")


async def _skip_retry_delay(_delay: float) -> None:
    """Preserve retry attempts without turning contract tests into wall-clock tests."""


def test_local_agent_broker_has_its_own_forward_migration() -> None:
    version, description, statements = next(migration for migration in MIGRATIONS if migration[0] == 37)

    assert version == 37
    assert description == "Add local agent job broker"
    assert any("CREATE TABLE IF NOT EXISTS local_agent_jobs" in sql for sql in statements)


def test_source_sync_consumed_input_boundary_has_forward_migration() -> None:
    version, description, statements = next(migration for migration in MIGRATIONS if migration[0] == 57)

    assert version == 57
    assert description == "Track source sync consumed input boundary"
    assert any("input_generation_watermark" in sql for sql in statements)
    assert any("source_config_revision" in sql for sql in statements)


@pytest.mark.asyncio
async def test_snapshot_migration_upgrades_database_that_already_recorded_migration_36(
    tmp_path,
) -> None:
    path = tmp_path / "pre-snapshot.db"
    database = Database(str(path))
    await database.connect()
    await database.close()

    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE source_sync_snapshot_items")
        conn.execute("ALTER TABLE source_sync_runs DROP COLUMN input_snapshot_id")
        conn.execute("ALTER TABLE source_sync_runs DROP COLUMN rerun_input_snapshot_id")
        conn.execute("DELETE FROM schema_migrations WHERE version = 38")
        conn.commit()

    upgraded = Database(str(path))
    await upgraded.connect()
    try:
        columns = {
            row["name"] for row in await (await upgraded.db.execute("PRAGMA table_info(source_sync_runs)")).fetchall()
        }
        table = await (
            await upgraded.db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'source_sync_snapshot_items'"
            )
        ).fetchone()
    finally:
        await upgraded.close()

    assert {"input_snapshot_id", "rerun_input_snapshot_id"} <= columns
    assert table is not None


@pytest.mark.asyncio
async def test_predecessor_activity_migration_upgrades_existing_sync_run_table(
    tmp_path,
) -> None:
    path = tmp_path / "pre-handoff.db"
    database = Database(str(path))
    await database.connect()
    await database.close()

    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE source_sync_runs DROP COLUMN predecessor_activity_id")
        conn.execute("ALTER TABLE source_sync_runs DROP COLUMN rerun_predecessor_activity_id")
        conn.execute("DELETE FROM schema_migrations WHERE version = 59")
        conn.commit()

    upgraded = Database(str(path))
    await upgraded.connect()
    try:
        columns = {
            row["name"] for row in await (await upgraded.db.execute("PRAGMA table_info(source_sync_runs)")).fetchall()
        }
    finally:
        await upgraded.close()

    assert {
        "predecessor_activity_id",
        "rerun_predecessor_activity_id",
    } <= columns


@pytest.mark.asyncio
async def test_source_sync_run_lease_is_compare_and_swap_across_connections(tmp_path):
    path = tmp_path / "shared-sync.db"
    first_db = Database(str(path))
    second_db = Database(str(path))
    await first_db.connect()
    await second_db.connect()
    try:
        await first_db.upsert_source(
            id="src-cas-lease",
            type="confluence",
            name="CAS Lease",
            config_json="{}",
            access_policy="workspace",
            owner_user_id="dev",
        )
        await first_db.enqueue_source_sync_run(source_id="src-cas-lease")
        now = datetime(2026, 7, 10, 8, 0, tzinfo=timezone.utc)

        leased = await asyncio.gather(
            first_db.lease_next_source_sync_run(worker_id="worker-a", lease_seconds=60, now=now),
            second_db.lease_next_source_sync_run(worker_id="worker-b", lease_seconds=60, now=now),
        )

        assert sum(run is not None for run in leased) == 1
    finally:
        await first_db.close()
        await second_db.close()


class EmptyGene(FakeGene):
    def __init__(self) -> None:
        super().__init__()
        self.bound_document_store = None

    def bind_document_store(self, document_store) -> None:
        self.bound_document_store = document_store

    def requires_pdf_artifact(
        self,
        *,
        item,
        stored_input,
        existing_hash,
        new_hash,
    ) -> bool:
        return False

    async def authenticate(self) -> None:
        return None

    async def discover(self, since=None):
        if False:
            yield ContentItem(item_id="never", title="never", updated_at=datetime.now(timezone.utc))


class EmptyProviderGene(EmptyGene):
    """A provider whose complete listing holds nothing."""

    listing_kinds = frozenset({ScopeListingKind.EXISTENCE})

    @classmethod
    def lists_scope(cls, config) -> bool:
        return True

    async def list_scope(self):
        return ScopeListing(kind=ScopeListingKind.EXISTENCE, doc_ids=frozenset())


def test_failed_document_summary_identifies_embedding_provider_outage():
    message = summarize_failed_documents(
        1,
        [
            FailedDoc(
                doc_id="doc-1",
                title="Doc 1",
                error="Embedding provider unreachable: [Errno 111] Connection refused",
            ),
        ],
    )

    assert message == (
        "1 document could not be synced. Embedding provider was unreachable for 1 document. "
        "Check the provider endpoint, network access, and service status, then retry the sync."
    )


def test_failed_document_summary_identifies_llm_provider_outage():
    message = summarize_failed_documents(
        1,
        [
            FailedDoc(
                doc_id="doc-1",
                title="Doc 1",
                error="litellm.InternalServerError: AnthropicException - Cannot connect to host provider.example:443",
            ),
        ],
    )

    assert message == (
        "1 document could not be synced. LLM provider was unreachable for 1 document. "
        "Check the provider endpoint, network access, and service status, then retry the sync."
    )


@pytest.mark.asyncio
async def test_extraction_work_pool_allows_one_source_to_use_all_workers():
    pool = ExtractionWorkPool(max_workers=6)
    entered = 0
    release = asyncio.Event()

    async def hold_slot() -> None:
        nonlocal entered
        async with pool.slot("src-a"):
            entered += 1
            await release.wait()

    tasks = [asyncio.create_task(hold_slot()) for _ in range(6)]
    for _ in range(20):
        if entered == 6:
            break
        await asyncio.sleep(0.01)

    assert entered == 6

    release.set()
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_extraction_work_pool_favors_waiting_source_over_extra_borrowed_work():
    pool = ExtractionWorkPool(max_workers=6)
    release_a = asyncio.Event()
    entered: list[str] = []

    async def hold_source_a() -> None:
        async with pool.slot("src-a"):
            entered.append("a")
            await release_a.wait()

    source_a_tasks = [asyncio.create_task(hold_source_a()) for _ in range(6)]
    for _ in range(20):
        if entered.count("a") == 6:
            break
        await asyncio.sleep(0.01)
    assert entered.count("a") == 6

    source_b_entered = asyncio.Event()
    release_b = asyncio.Event()
    extra_a_entered = asyncio.Event()

    async def wait_source_b() -> None:
        async with pool.slot("src-b"):
            entered.append("b")
            source_b_entered.set()
            await release_b.wait()

    async def wait_extra_source_a() -> None:
        async with pool.slot("src-a"):
            entered.append("extra-a")
            extra_a_entered.set()

    source_b_task = asyncio.create_task(wait_source_b())
    extra_a_task = asyncio.create_task(wait_extra_source_a())
    await asyncio.sleep(0)

    source_a_tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await source_a_tasks[0]

    await asyncio.wait_for(source_b_entered.wait(), timeout=1)
    assert not extra_a_entered.is_set()

    release_b.set()
    release_a.set()
    await asyncio.gather(*source_a_tasks[1:], source_b_task, extra_a_task)


@pytest.mark.asyncio
async def test_extraction_work_pool_serializes_multimodal_without_blocking_text():
    pool = ExtractionWorkPool(max_workers=3)
    first_multimodal_entered = asyncio.Event()
    second_multimodal_entered = asyncio.Event()
    text_entered = asyncio.Event()
    release_first = asyncio.Event()
    release_remaining = asyncio.Event()
    observed_admissions: list[ExtractionAdmission] = []

    async def hold_first_multimodal() -> None:
        async with pool.slot("src-a", multimodal=True) as admission:
            observed_admissions.append(admission)
            first_multimodal_entered.set()
            await release_first.wait()

    async def hold_second_multimodal() -> None:
        async with pool.slot("src-b", multimodal=True):
            second_multimodal_entered.set()
            await release_remaining.wait()

    async def hold_text() -> None:
        async with pool.slot("src-b"):
            text_entered.set()
            await release_remaining.wait()

    first_task = asyncio.create_task(hold_first_multimodal())
    await asyncio.wait_for(first_multimodal_entered.wait(), timeout=1)
    assert observed_admissions[0].multimodal is True
    assert observed_admissions[0].active_multimodal == 1
    assert observed_admissions[0].queue_wait_ms >= 0
    second_task = asyncio.create_task(hold_second_multimodal())
    text_task = asyncio.create_task(hold_text())

    await asyncio.wait_for(text_entered.wait(), timeout=1)
    assert not second_multimodal_entered.is_set()

    release_first.set()
    await asyncio.wait_for(second_multimodal_entered.wait(), timeout=1)
    release_remaining.set()
    await asyncio.gather(first_task, second_task, text_task)


@pytest.mark.asyncio
async def test_extraction_work_pool_releases_multimodal_permit_when_worker_wait_is_cancelled():
    pool = ExtractionWorkPool(max_workers=1)
    text_entered = asyncio.Event()
    release_text = asyncio.Event()
    replacement_entered = asyncio.Event()

    async def hold_text_worker() -> None:
        async with pool.slot("src-text"):
            text_entered.set()
            await release_text.wait()

    async def wait_for_multimodal_worker() -> None:
        async with pool.slot("src-image", multimodal=True):
            raise AssertionError("cancelled work must not enter")

    async def replacement_multimodal_work() -> None:
        async with pool.slot("src-image", multimodal=True):
            replacement_entered.set()

    text_task = asyncio.create_task(hold_text_worker())
    await asyncio.wait_for(text_entered.wait(), timeout=1)
    cancelled_task = asyncio.create_task(wait_for_multimodal_worker())
    await asyncio.sleep(0)
    cancelled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_task

    replacement_task = asyncio.create_task(replacement_multimodal_work())
    release_text.set()
    await asyncio.wait_for(replacement_entered.wait(), timeout=1)
    await asyncio.gather(text_task, replacement_task)


@pytest.mark.asyncio
async def test_document_lifecycle_admission_reports_queue_wait():
    admission = DocumentLifecycleAdmission(max_active=1)
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    observed_wait_ms: list[int] = []

    async def first_document() -> None:
        async with admission.slot("src-doc-a", "doc-a") as queue_wait_ms:
            observed_wait_ms.append(queue_wait_ms)
            first_entered.set()
            await release_first.wait()

    async def queued_document() -> None:
        await first_entered.wait()
        async with admission.slot("src-doc-b", "doc-b") as queue_wait_ms:
            observed_wait_ms.append(queue_wait_ms)

    first_task = asyncio.create_task(first_document())
    queued_task = asyncio.create_task(queued_document())
    await asyncio.wait_for(first_entered.wait(), timeout=2)
    await asyncio.sleep(0.01)
    release_first.set()
    await asyncio.gather(first_task, queued_task)

    assert observed_wait_ms[0] >= 0
    assert observed_wait_ms[1] > 0


def test_failed_document_summary_keeps_rate_limit_precedence_over_llm_timeout_text():
    message = summarize_failed_documents(
        1,
        [
            FailedDoc(
                doc_id="doc-1",
                title="Doc 1",
                error="litellm.RateLimitError: 429 rate limit after request timeout",
            ),
        ],
    )

    assert message == (
        "1 document could not be imported. Source rate limit was reached for 1 document. "
        "Wait a few minutes, then retry the sync."
    )


def test_failed_document_summary_recognizes_each_rate_limit_wording():
    errors = [
        "Jira rate limit persisted after 5 attempts for https://jira.example.test/rest/api/2/issue/PAYR-1.",
        "Client error '429 Too Many Requests' for url 'https://teams.example.test/messages'",
        "RateLimitError: error details omitted",
    ]
    message = summarize_failed_documents(
        len(errors),
        [FailedDoc(doc_id=f"doc-{index}", title="Doc", error=error) for index, error in enumerate(errors)],
    )

    assert message == (
        "3 documents could not be imported. Source rate limit was reached for 3 documents. "
        "Wait a few minutes, then retry the sync."
    )


def test_failed_document_summary_does_not_read_429_digits_in_identifiers_as_a_rate_limit():
    error = (
        "SourceAnchor(kind=<AnchorKind.REVISION_RANGE: 'revision_range'>, "
        "observation_id='obs-a4296a4dd4e3987513f63e75', observation_revision_id='obsrev-b9976f6e', "
        "fragment_id=None, range_start=0, range_end=429)"
    )
    message = summarize_failed_documents(1, [FailedDoc(doc_id="jira-PAYR-183473", title="Doc", error=error)])

    assert message == "1 document could not be synced. Review the failed document details."


def test_failed_document_summary_preserves_mixed_failure_guidance():
    message = summarize_failed_documents(
        3,
        [
            FailedDoc(
                doc_id="doc-1",
                title="Doc 1",
                error="Embedding provider unreachable: [Errno 111] Connection refused",
            ),
            FailedDoc(doc_id="doc-2", title="Doc 2", error="Confluence rate limit 429"),
            FailedDoc(doc_id="doc-3", title="Doc 3", error="PDF export did not produce a PDF"),
        ],
    )

    assert message == (
        "3 documents could not be synced. Embedding provider was unreachable for 1 document; "
        "PDF export was unavailable for 1 document; Source rate limit was reached for 1 document. "
        "Wait a few minutes, then retry the sync. "
        "Check the provider endpoint, network access, and service status, then retry the sync."
    )


class SinceRecordingEmptyGene(EmptyGene):
    def __init__(self) -> None:
        super().__init__()
        self.seen_since = None

    async def discover(self, since=None):
        self.seen_since = since
        if False:
            yield ContentItem(item_id="never", title="never", updated_at=datetime.now(timezone.utc))


class SinceRecordingEmptyProviderGene(EmptyProviderGene, SinceRecordingEmptyGene):
    """A provider whose complete listing holds nothing; it records the ``since`` discovery used."""


class IncrementalNewDocumentGene(FakeGene):
    def __init__(self) -> None:
        super().__init__()
        self.seen_since = None

    def requires_pdf_artifact(
        self,
        *,
        item,
        stored_input,
        existing_hash,
        new_hash,
    ) -> bool:
        return False

    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="notes_digest",
            display_name="Notes Digest",
            description="",
            default_sync_interval_minutes=0,
            auth_method="local_file",
            data_shape="message",
        )

    async def authenticate(self) -> None:
        return None

    async def discover(self, since=None):
        self.seen_since = since
        yield ContentItem(
            item_id="doc-new",
            title="New Digest",
            source_url="notes-digest://new",
            last_modified=datetime.now(timezone.utc),
            content_type="application/json",
            space_or_project="digests",
            version="new-version",
        )

    async def fetch(self, item):
        return RawContent(item=item, body=b'{"summary":"new"}', content_type="application/json")

    async def normalize(self, raw):
        return NormalizedContent(item=raw.item, markdown_body="# New Digest\n\nSummary")


class FailingAuthGene(FakeGene):
    def requires_pdf_artifact(
        self,
        *,
        item,
        stored_input,
        existing_hash,
        new_hash,
    ) -> bool:
        return False

    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="jira",
            display_name="Jira",
            description="",
            default_sync_interval_minutes=60,
            auth_method="pat",
            data_shape="ticket",
        )

    async def authenticate(self) -> None:
        raise RuntimeError("auth failed")


class InvalidSourceConfigurationGene(EmptyGene):
    async def discover(self, since=None):
        del since
        raise SourceConfigurationError(
            "Documentation website discovery reached Max pages (200) before it read every page. "
            "Increase Max pages, or narrow the scope to one section or with Exclude URL patterns, then retry."
        )
        yield


class StubDocumentStore:
    def __init__(self) -> None:
        self.normalized_content: dict[str, str] = {}
        self.normalized_store_calls = 0
        self.source_artifacts: dict[str, bytes] = {}
        self.source_artifact_ids: list[str] = []

    def store_raw(self, *, source_id, doc_id, title, content, content_type, extension=None):
        suffix = extension or ".raw"
        return f"file:///tmp/{source_id}/{doc_id}/{title}{suffix}"

    def store_normalized(self, *, source_id, doc_id, title, markdown):
        self.normalized_store_calls += 1
        uri = f"stub-doc://{source_id}/{doc_id}/{title}.md"
        self.normalized_content[uri] = markdown
        return uri

    def read_normalized(self, uri):
        return self.normalized_content.get(uri)

    def belongs_to_document(self, uri, *, source_id, doc_id):
        return bool(uri) and f"/{source_id}/{doc_id}/" in uri

    def store_source_artifact(
        self,
        *,
        source_id,
        artifact_id,
        filename,
        content,
        content_type,
        size_bytes,
        sha256,
    ):
        del content_type, size_bytes, sha256
        uri = f"stub-artifact://{source_id}/{artifact_id}/{filename}"
        self.source_artifacts[uri] = content.read()
        self.source_artifact_ids.append(artifact_id)
        return uri

    def read_artifact(self, uri):
        return self.source_artifacts[uri]


class NoArtifactRewriteDocumentStore(StubDocumentStore):
    def store_raw(self, **kwargs):
        raise AssertionError("unchanged document artifacts must not be rewritten")

    def store_normalized(self, **kwargs):
        raise AssertionError("unchanged document artifacts must not be rewritten")


class RecordingSyncMemoryLogger:
    def __init__(self):
        self.records: list[tuple[str, dict]] = []

    def info(self, message):
        import json

        self.records.append(("info", json.loads(message)))

    def debug(self, message):
        import json

        self.records.append(("debug", json.loads(message)))


class FailingPdfDocumentStore(StubDocumentStore):
    def store_raw(self, *, source_id, doc_id, title, content, content_type, extension=None):
        if content_type == "application/pdf":
            raise RuntimeError("disk full while storing PDF")
        return super().store_raw(
            source_id=source_id,
            doc_id=doc_id,
            title=title,
            content=content,
            content_type=content_type,
            extension=extension,
        )


class FailingDocumentDeleteMemoryStore(OrchestratorMemoryStore):
    async def delete_projected_document(self, doc_id: str, **kwargs):
        raise RuntimeError("delete document failed")


class RecordingDocumentDeleteMemoryStore(OrchestratorMemoryStore):
    @property
    def calls(self) -> list[tuple[str, dict]]:
        return self.deleted


class ProjectionFragmentRecordingExtractor(NoopMemoryExtractor):
    def __init__(self, *, fail_if_called: bool = False) -> None:
        self.fail_if_called = fail_if_called
        self.fragment_calls: list[object] = []

    async def extract_projection_fragment_memories(self, catalog, **kwargs):
        del kwargs
        if self.fail_if_called:
            raise AssertionError("completed v9 derivation must not repeat extraction")
        self.fragment_calls.append(catalog)
        return MemoryExtractionResult(memories=[])


class ProjectionFragmentCandidateExtractor(ProjectionFragmentRecordingExtractor):
    async def extract_projection_fragment_memories(self, catalog, **kwargs):
        del kwargs
        self.fragment_calls.append(catalog)
        index = len(self.fragment_calls) - 1
        primary = next(fragment for fragment in catalog.fragments if fragment.primary_eligible)
        selection = catalog.resolve_selection(primary_ref=primary.reference)
        return MemoryExtractionResult(
            memories=[
                RawMemory(
                    content=f"Durable claim from projection fragments {index}.",
                    memory_type="fact",
                    source_observation_id=primary.anchor.observation_id,
                    resolved_evidence_selection=selection,
                )
            ]
        )


class ProjectionFragmentImageReadingExtractor(ProjectionFragmentRecordingExtractor):
    def __init__(self) -> None:
        super().__init__()
        self.image_calls: list[object] = []

    async def extract_projection_fragment_memories(self, catalog, **kwargs):
        self.fragment_calls.append(catalog)
        self.image_calls.append(kwargs["revision_context"].images_for(catalog))
        return MemoryExtractionResult(memories=[], metadata={"structured_llm_calls": 1})


class FailingMemoryExtractor(NoopMemoryExtractor):
    def __init__(self) -> None:
        self.calls = 0

    async def extract_projection_fragment_memories(self, catalog, **kwargs):
        del catalog, kwargs
        self.calls += 1
        return MemoryExtractionResult(
            memories=[],
            error_type="json_parse_error",
            error="Unterminated string starting at line 393 column 16",
        )


def _jira_raw_content(item: ContentItem) -> RawContent:
    payload = {
        "id": str(item.extra["issue_id"]),
        "key": str(item.extra["issue_key"]),
        "fields": {
            "summary": item.title,
            "description": "Body",
            "status": None,
            "priority": None,
            "assignee": None,
            "labels": [],
            "resolution": None,
            "updated": item.last_modified.isoformat(),
        },
        "renderedFields": {"description": "<p>Body</p>"},
        "_comments": [],
        "_comments_included": True,
        "_comments_total": 0,
        "changelog": {"startAt": 0, "histories": [], "total": 0},
    }
    return RawContent(
        item=item,
        body=json.dumps(payload).encode("utf-8"),
        content_type="application/json",
    )


def _confluence_raw_content(item: ContentItem, markdown: str) -> RawContent:
    """A synthetic provider storage snapshot matching the fixture's normalized body."""
    return RawContent(item=item, body=MarkdownIt().render(markdown).encode(), content_type="text/html")


class BlockingFetchGene(FakeGene):
    listing_kinds = frozenset({ScopeListingKind.EXISTENCE})

    @classmethod
    def lists_scope(cls, config) -> bool:
        return True

    def __init__(self, item_count: int, release: asyncio.Event):
        super().__init__()
        self.item_count = item_count
        self.release = release
        self.active_fetches = 0
        self.max_active_fetches = 0

    def requires_pdf_artifact(
        self,
        *,
        item,
        stored_input,
        existing_hash,
        new_hash,
    ) -> bool:
        return False

    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="jira",
            display_name="Jira",
            description="",
            default_sync_interval_minutes=60,
            auth_method="pat",
            data_shape="ticket",
        )

    async def authenticate(self) -> None:
        return None

    async def discover(self, since=None):
        for idx in range(self.item_count):
            yield ContentItem(
                item_id=f"jira-{idx}",
                title=f"Jira {idx}",
                source_url=f"https://jira.example/browse/{idx}",
                last_modified=datetime.now(timezone.utc),
                content_type="application/json",
                space_or_project="PAY",
                version=str(idx),
                extra={"issue_id": str(100000 + idx), "issue_key": f"PAY-{idx}"},
            )

    async def list_scope(self):
        """Every issue discovery lists whatever ``since`` is: the whole provider."""
        return ScopeListing(
            kind=ScopeListingKind.EXISTENCE,
            doc_ids=frozenset(f"jira-{idx}" for idx in range(self.item_count)),
        )

    async def fetch(self, item):
        self.active_fetches += 1
        self.max_active_fetches = max(self.max_active_fetches, self.active_fetches)
        try:
            await self.release.wait()
            return _jira_raw_content(item)
        finally:
            self.active_fetches -= 1

    async def normalize(self, raw):
        return NormalizedContent(item=raw.item, markdown_body=f"# {raw.item.title}\n\nBody")


def _valid_png_bytes() -> bytes:
    output = BytesIO()
    Image.new("RGB", (1, 1), color=(20, 40, 60)).save(
        output,
        format="PNG",
    )
    return output.getvalue()


class JiraArtifactGene(BlockingFetchGene):
    def __init__(self, *, issue_id: str, issue_key: str) -> None:
        super().__init__(item_count=1, release=asyncio.Event())
        self.issue_id = issue_id
        self.issue_key = issue_key
        self.release.set()

    async def discover(self, since=None):
        del since
        yield ContentItem(
            item_id=f"jira-{self.issue_key}",
            title=f"Jira {self.issue_key}",
            source_url=f"https://jira.example/browse/{self.issue_key}",
            last_modified=datetime(2026, 7, 22, tzinfo=timezone.utc),
            content_type="application/json",
            space_or_project=self.issue_key.split("-", 1)[0],
            version="1",
            extra={"issue_id": self.issue_id, "issue_key": self.issue_key},
        )

    async def fetch(self, item):
        raw = _jira_raw_content(item)
        return RawContent(
            item=item,
            body=raw.body,
            content_type=raw.content_type,
            artifacts=(
                RawSourceArtifact(
                    provider_key="attachment-7001",
                    parent_observation_type="issue_core",
                    parent_provider_key=f"{self.issue_id}:core",
                    provider_revision="1",
                    filename="architecture.png",
                    media_type="image/png",
                    declared_size_bytes=len(_valid_png_bytes()),
                    locator={"attachment_id": "attachment-7001"},
                ),
            ),
        )

    @asynccontextmanager
    async def open_source_artifact(self, artifact):
        del artifact
        payload = _valid_png_bytes()

        async def chunks():
            yield payload

        yield SourceArtifactDownload(
            chunks=chunks(),
            media_type="image/png",
            content_length=len(payload),
        )


class ImageOnlyGitHubArtifactGene(JiraArtifactGene):
    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="github_repo",
            display_name="GitHub Repository",
            description="",
            default_sync_interval_minutes=60,
            auth_method="pat",
            data_shape="document",
        )

    async def discover(self, since=None):
        del since
        yield ContentItem(
            item_id="github-image-architecture",
            title="architecture.png",
            source_url="https://github.example/repo/blob/main/architecture.png",
            last_modified=datetime(2026, 7, 22, tzinfo=timezone.utc),
            content_type="image/png",
            space_or_project="example/repo",
            version="blob-sha-1",
            extra={
                "repo_owner": "example",
                "repo_name": "repo",
                "repo_ref": "main",
                "relative_path": "architecture.png",
            },
        )

    async def fetch(self, item):
        payload = _valid_png_bytes()
        return RawContent(
            item=item,
            body=b"",
            content_type="image/png",
            authoritative_empty=True,
            empty_evidence="github_binary_file_has_no_text_body",
            artifacts=(
                RawSourceArtifact(
                    provider_key="architecture.png",
                    parent_observation_type="file_content",
                    parent_provider_key="content",
                    provider_revision="blob-sha-1",
                    filename="architecture.png",
                    media_type="image/png",
                    declared_size_bytes=len(payload),
                    locator={"blob_sha": "blob-sha-1"},
                ),
            ),
        )

    async def normalize(self, raw):
        return NormalizedContent(
            item=raw.item,
            markdown_body="",
            source_semantics={
                "repo_owner": "example",
                "repo_name": "repo",
                "repo_ref": "main",
                "relative_path": "architecture.png",
            },
        )


class UnexpectedFetchGene(BlockingFetchGene):
    async def fetch(self, item):
        raise AssertionError(f"reused projection must not fetch {item.item_id}")


class RecordingFetchGene(BlockingFetchGene):
    def __init__(self, item_count: int, release: asyncio.Event):
        super().__init__(item_count=item_count, release=release)
        self.fetched_doc_ids: list[str] = []

    async def fetch(self, item):
        self.fetched_doc_ids.append(item.item_id)
        return await super().fetch(item)


class DocumentationWebsiteBlockingFetchGene(BlockingFetchGene):
    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="documentation_website",
            display_name="Documentation website",
            description="",
            default_sync_interval_minutes=60,
            auth_method="none",
            data_shape="document",
        )


class EmptyDocumentationWebsiteBlockingFetchGene(DocumentationWebsiteBlockingFetchGene):
    async def fetch(self, item):
        return RawContent(
            item=item,
            body=b'{"provider_status":"successful_empty"}',
            content_type="application/json",
            authoritative_empty=True,
            empty_evidence="test_provider_successful_empty_page",
        )

    async def normalize(self, raw):
        return NormalizedContent(item=raw.item, markdown_body="")


class SharedFetchTracker:
    def __init__(self, target_entries: int) -> None:
        self.active = 0
        self.max_active = 0
        self.target_entries = target_entries
        self.target_reached = asyncio.Event()

    def enter(self) -> None:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        if self.max_active >= self.target_entries:
            self.target_reached.set()

    def exit(self) -> None:
        self.active -= 1


class TrackedFetchGene(BlockingFetchGene):
    def __init__(self, *, prefix: str, release: asyncio.Event, tracker: SharedFetchTracker):
        super().__init__(item_count=1, release=release)
        self.prefix = prefix
        self.tracker = tracker

    async def discover(self, since=None):
        yield ContentItem(
            item_id=f"jira-{self.prefix}-0",
            title=f"Jira {self.prefix}",
            source_url=f"https://jira.example/browse/{self.prefix}",
            last_modified=datetime.now(timezone.utc),
            content_type="application/json",
            space_or_project="PAY",
            version=self.prefix,
            extra={"issue_id": "200000", "issue_key": f"PAY-{self.prefix}"},
        )

    async def fetch(self, item):
        self.tracker.enter()
        try:
            await self.release.wait()
            return _jira_raw_content(item)
        finally:
            self.tracker.exit()


class OrderedBlockingFetchGene(BlockingFetchGene):
    def __init__(
        self,
        *,
        prefix: str,
        item_count: int,
        entered: asyncio.Queue[str],
        releases: dict[str, asyncio.Event],
    ) -> None:
        super().__init__(item_count=item_count, release=asyncio.Event())
        self.prefix = prefix
        self.entered = entered
        self.releases = releases

    async def discover(self, since=None):
        for idx in range(self.item_count):
            issue_number = (300000 if self.prefix == "a" else 400000) + idx
            yield ContentItem(
                item_id=f"jira-{self.prefix}-{idx}",
                title=f"Jira {self.prefix} {idx}",
                source_url=f"https://jira.example/browse/{self.prefix}-{idx}",
                last_modified=datetime.now(timezone.utc),
                content_type="application/json",
                space_or_project="PAY",
                version=f"{self.prefix}-{idx}",
                extra={
                    "issue_id": str(issue_number),
                    "issue_key": f"PAY-{issue_number}",
                },
            )

    async def fetch(self, item):
        await self.entered.put(item.item_id)
        await self.releases[item.item_id].wait()
        return _jira_raw_content(item)


class PdfBackfillGene(BlockingFetchGene):
    async def fetch(self, item):
        await self.release.wait()
        return _confluence_raw_content(item, f"# {item.title}\n\nBody")

    def requires_pdf_artifact(
        self,
        *,
        item,
        stored_input,
        existing_hash,
        new_hash,
    ) -> bool:
        del item
        return stored_input is None or existing_hash != new_hash or not getattr(stored_input, "pdf_content_uri", None)

    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="confluence",
            display_name="Confluence",
            description="",
            default_sync_interval_minutes=1440,
            auth_method="pat",
            data_shape="document",
        )

    async def fetch_pdf_material(self, item):
        return PdfMaterial(title=item.title, html=f"<p>{item.title}</p>")

    async def render_pdf(self, material):
        return b"%PDF-1.4\n" + (b"x" * 128)


class MissingPdfGene(PdfBackfillGene):
    async def fetch_pdf_material(self, item):
        return None


class AuthoritativeEmptyRequiredPdfGene(PdfBackfillGene):
    async def fetch(self, item):
        return RawContent(
            item=item,
            body=b"",
            content_type="text/html",
            authoritative_empty=True,
            empty_evidence="test_provider_successful_empty_page",
        )

    async def normalize(self, raw):
        return NormalizedContent(item=raw.item, markdown_body="")

    async def fetch_pdf_material(self, item):
        raise AssertionError("authoritative empty evidence must not request a PDF")


class IncrementalAuthoritativeEmptyRequiredPdfGene(AuthoritativeEmptyRequiredPdfGene):
    def __init__(self, item_count: int, release: asyncio.Event) -> None:
        super().__init__(item_count=item_count, release=release)
        self.discover_since: list[datetime | None] = []

    async def discover(self, since=None):
        self.discover_since.append(since)
        if since is not None:
            return
        async for item in super().discover(since=since):
            yield item


class UnexpectedPdfExportGene(PdfBackfillGene):
    async def fetch_pdf_material(self, item):
        raise AssertionError("unchanged document with a stored PDF must not export again")


class UpdatingDocumentGene(FakeGene):
    def __init__(
        self,
        markdown: str,
        version: str = "2",
        *,
        last_modified: datetime | None = None,
        source_updated_at: str | None = None,
    ) -> None:
        super().__init__()
        self.markdown = markdown
        self.version = version
        self.last_modified = last_modified or datetime.now(timezone.utc)
        self.source_updated_at = source_updated_at

    def requires_pdf_artifact(
        self,
        *,
        item,
        stored_input,
        existing_hash,
        new_hash,
    ) -> bool:
        return False

    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="docs",
            display_name="Documents",
            description="",
            default_sync_interval_minutes=1440,
            auth_method="pat",
            data_shape="document",
        )

    async def authenticate(self) -> None:
        return None

    async def discover(self, since=None):
        yield ContentItem(
            item_id="doc-1",
            title="Design Doc",
            source_url="https://docs.example/doc-1",
            last_modified=self.last_modified,
            content_type="text/markdown",
            space_or_project="ARCH",
            version=self.version,
            extra={"issue_id": "300001", "issue_key": "PAY-123"},
        )

    async def fetch(self, item):
        return RawContent(item=item, body=self.markdown.encode("utf-8"), content_type="text/markdown")

    async def normalize(self, raw):
        source_semantics = {}
        if self.source_updated_at is not None:
            source_semantics["source_updated_at"] = self.source_updated_at
        return NormalizedContent(item=raw.item, markdown_body=self.markdown, source_semantics=source_semantics)


class UpdatingTicketGene(UpdatingDocumentGene):
    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="jira",
            display_name="Jira",
            description="",
            default_sync_interval_minutes=360,
            auth_method="browser_cookie",
            data_shape="ticket",
        )

    async def fetch(self, item):
        return RawContent(
            item=item,
            body=json.dumps(
                {
                    "id": str(item.extra["issue_id"]),
                    "key": str(item.extra["issue_key"]),
                    "fields": {
                        "summary": item.title,
                        "description": self.markdown,
                        "status": None,
                        "priority": None,
                        "assignee": None,
                        "labels": [],
                        "resolution": None,
                        "updated": item.last_modified.isoformat(),
                    },
                    "renderedFields": {"description": f"<p>{html.escape(self.markdown)}</p>"},
                    "_comments": [],
                    "_comments_included": True,
                    "_comments_total": 0,
                    "changelog": {"startAt": 0, "histories": [], "total": 0},
                }
            ).encode("utf-8"),
            content_type="application/json",
        )


class LargeConfluenceGene(UpdatingDocumentGene):
    async def fetch(self, item):
        return _confluence_raw_content(item, self.markdown)

    async def fetch_pdf_material(self, item):
        return None

    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="confluence",
            display_name="Confluence",
            description="",
            default_sync_interval_minutes=1440,
            auth_method="pat",
            data_shape="document",
        )


MOVING_FILE_REPO_URL = "https://github.example/acme/payroll"
def moving_file_doc_id(source_id: str, relative_path: str) -> str:
    """The Document id GitHub discovery gives a file of the moving-file repository."""
    return build_github_repo_doc_id(
        source_id=source_id,
        repo_url=MOVING_FILE_REPO_URL,
        repo_ref="main",
        relative_path=relative_path,
    )


class MovingGithubFileGene(UpdatingDocumentGene):
    def __init__(
        self,
        *,
        item_id: str,
        relative_path: str,
        previous_filename: str | None = None,
        file_lineage_id: str | None = "file-lineage-77",
        version: str = "blob-v1",
        source_id: str = "src-fake",
    ) -> None:
        super().__init__("# Design\n\nKeep A7.", version=version)
        self.source_id = source_id
        self.item_id = item_id
        self.relative_path = relative_path
        self.previous_filename = previous_filename
        self.file_lineage_id = file_lineage_id

    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="github_repo",
            display_name="GitHub Repository",
            description="",
            default_sync_interval_minutes=1440,
            auth_method="pat",
            data_shape="document",
        )

    async def discover(self, since=None):
        extra = {
            "relative_path": self.relative_path,
            "repo_url": MOVING_FILE_REPO_URL,
            "repo_owner": "acme",
            "repo_name": "payroll",
            "repo_ref": "main",
        }
        if self.file_lineage_id is not None:
            extra["file_lineage_id"] = self.file_lineage_id
        yield ContentItem(
            item_id=self.item_id,
            title="Design",
            source_url=f"https://github.example/acme/payroll/{self.relative_path}",
            last_modified=self.last_modified,
            content_type="text/markdown",
            space_or_project="payroll",
            version=self.version,
            extra=extra,
            renamed_from=github_renamed_from(
                source_id=self.source_id,
                repo_url=MOVING_FILE_REPO_URL,
                repo_ref="main",
                previous_filename=self.previous_filename,
                rename_evidence_authoritative=True,
            ),
        )


class ListedGithubFileGene(MovingGithubFileGene):
    """A repository file whose existence listing names only itself."""

    listing_kinds = frozenset({ScopeListingKind.EXISTENCE})

    @classmethod
    def lists_scope(cls, config) -> bool:
        return True

    async def list_scope(self):
        return ScopeListing(kind=ScopeListingKind.EXISTENCE, doc_ids=frozenset({self.item_id}))


class BlockingMemoryExtractor(NoopMemoryExtractor):
    def __init__(self, release: asyncio.Event, target_entries: int):
        self.release = release
        self.target_entries = target_entries
        self.entered = 0
        self.active = 0
        self.max_active = 0
        self.target_reached = asyncio.Event()

    async def _extract(self):
        self.entered += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        if self.entered >= self.target_entries:
            self.target_reached.set()
        try:
            await self.release.wait()
            return MemoryExtractionResult(memories=[])
        finally:
            self.active -= 1

    async def extract_projection_fragment_memories(self, catalog, **kwargs):
        del catalog, kwargs
        return await self._extract()


class ConstantMemorySampler:
    def __init__(self):
        self.rss = 100.0

    def sample(self):
        self.rss += 1.0
        return MemorySample(rss_mb=self.rss, peak_rss_mb=self.rss)


class RecordingMemoryReclaimer:
    def __init__(self):
        self.calls = 0

    def reclaim(self):
        self.calls += 1
        return {
            "collected_objects": 3,
            "heap_trim_supported": True,
            "heap_trimmed": True,
        }


def _stored_input(
    projection,
    item: ContentItem,
    *,
    markdown: str,
    raw_content_type: str,
    raw_content_uri: str | None = None,
    normalized_content_uri: str | None = None,
    pdf_content_uri: str | None = None,
) -> SourceUnitInput:
    """The stored input a sync records with the projected Unit revision."""

    unit_revision = projection.source_unit_revisions[0]
    return SourceUnitInput(
        source_unit_id=unit_revision.source_unit_id,
        unit_revision_id=unit_revision.id,
        source_id=projection.source_id,
        document_id=item.item_id,
        item=item,
        raw_content_uri=raw_content_uri,
        raw_content_type=raw_content_type,
        raw_content_sha256=None,
        normalized_content_uri=normalized_content_uri,
        normalized_content_hash=content_hash(markdown),
        pdf_content_uri=pdf_content_uri,
    )


class V9RecoveryReplayGene(FakeGene):
    """Rediscover the exact provider target retained by a recovery attempt."""

    def __init__(
        self,
        attempt: SourceDerivationAttempt,
        *,
        document_content: str | None = None,
        version: str | None = None,
    ) -> None:
        super().__init__()
        self.attempt = attempt
        self.document_content = document_content if document_content is not None else attempt.context.document_content
        self.version = version or attempt.context.document.version

    @classmethod
    def metadata(cls):
        return GeneMetadata(
            name="github_repo",
            display_name="GitHub Repository",
            description="",
            default_sync_interval_minutes=1440,
            auth_method="pat",
            data_shape="document",
        )

    def requires_pdf_artifact(
        self,
        *,
        item,
        stored_input,
        existing_hash,
        new_hash,
    ) -> bool:
        return False

    async def authenticate(self) -> None:
        return None

    async def discover(self, since=None):
        del since
        document = self.attempt.context.document
        yield ContentItem(
            item_id=document.doc_id,
            title=document.title,
            source_url=document.source_url,
            last_modified=document.last_modified,
            content_type="text/markdown",
            version=self.version,
        )

    async def fetch(self, item):
        return RawContent(
            item=item,
            body=self.document_content.encode(),
            content_type="text/markdown",
        )

    async def normalize(self, raw):
        return NormalizedContent(
            item=raw.item,
            markdown_body=self.document_content,
        )


_EARLIER_EXTRACTION_CONTRACT_VERSION = "projection-extraction-v8"
@pytest.mark.asyncio
async def test_scheduler_applies_bounded_agent_runtime_retention(monkeypatch) -> None:
    calls: list[tuple[datetime, int]] = []

    class RetentionDatabase:
        async def purge_agent_runtime_events(self, *, occurred_before, limit):
            calls.append((occurred_before, limit))
            return 3

    config = AppConfig(
        agent_evaluation=AgentEvaluationConfig(
            runtime_event_retention_days=30,
            runtime_event_purge_batch_size=77,
        )
    )
    database = RetentionDatabase()
    scheduler = SyncScheduler(database, SyncService(database, config))  # type: ignore[arg-type]

    await scheduler._purge_agent_runtime_events()

    [(cutoff, limit)] = calls
    assert limit == 77
    assert (
        timedelta(days=29, hours=23)
        < datetime.now(timezone.utc) - cutoff
        < timedelta(
            days=30,
            hours=1,
        )
    )


@pytest.mark.asyncio
async def test_scheduler_shutdown_waits_for_running_job() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingDatabase:
        async def enqueue_due_local_agent_jobs(self, *, device_acquisition_payload, limit: int, workspace_id: str) -> list:
            # Scheduled jobs are the workspace's own, so a person's Sync now coalesces with them.
            assert (limit, workspace_id) == (50, service.workspace_id)
            started.set()
            await release.wait()
            return []

        async def list_sources(self) -> list:
            return []

        async def enqueue_due_source_sync_runs(self, **kwargs) -> list:
            return []

    database = BlockingDatabase()
    service = SyncService(database, AppConfig())  # type: ignore[arg-type]
    scheduler = SyncScheduler(database, service)  # type: ignore[arg-type]
    await scheduler.start()
    scheduler.scheduler.reschedule_job(
        SOURCE_SCHEDULE_SCAN_JOB_ID,
        trigger=DateTrigger(run_date=datetime.now(timezone.utc)),
    )

    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        shutdown = asyncio.create_task(scheduler.shutdown())
        await asyncio.sleep(0)

        assert not shutdown.done()

        release.set()
        await asyncio.wait_for(shutdown, timeout=1)
    finally:
        release.set()
        if scheduler.scheduler.running:
            await scheduler.shutdown()


def test_reconciliation_without_measurable_work_is_indeterminate():
    from apive.sync_progress import source_sync_progress_from_pipeline

    assert source_sync_progress_from_pipeline(
        {"phase": "detecting_deletions", "current": 0, "total": 0},
        source_type="confluence",
    ) == {"schema_version": 1, "phase": "reconciling"}


def test_derivation_recovery_progress_is_distinct_from_removed_item_reconciliation():
    from apive.sync_progress import source_sync_progress_from_pipeline

    assert source_sync_progress_from_pipeline(
        {
            "phase": "recovering_derivations",
            "current": 0,
            "total": 1,
        },
        source_type="github_repo",
    ) == {
        "schema_version": 1,
        "phase": "recovering_derivations",
        "progress": {"completed": 0, "total": 1, "unit": "file"},
    }
    assert source_sync_progress_from_pipeline(
        {
            "phase": "detecting_deletions",
            "current": 0,
            "total": 1,
        },
        source_type="github_repo",
    ) == {
        "schema_version": 1,
        "phase": "reconciling",
        "progress": {"completed": 0, "total": 1, "unit": "file"},
    }


def test_recovered_source_sync_progress_preserves_run_level_work():
    from apive.sync_progress import SourceSyncProgressAccumulator

    progress = SourceSyncProgressAccumulator(
        {
            "schema_version": 1,
            "phase": "processing",
            "progress": {"completed": 29, "total": 58, "unit": "file"},
            "counts": {"changed": 11, "failed": 1, "memories_created": 101},
        }
    )

    assert progress.update(
        {
            "schema_version": 1,
            "phase": "processing",
            "progress": {"completed": 2, "total": 58, "unit": "file"},
            "counts": {"changed": 1, "failed": 0, "memories_created": 3},
        }
    ) == {
        "schema_version": 1,
        "phase": "processing",
        "progress": {"completed": 29, "total": 58, "unit": "file"},
        "counts": {"changed": 12, "failed": 0, "memories_created": 104},
    }


def test_recovered_source_sync_progress_does_not_reuse_a_changed_workset():
    from apive.sync_progress import SourceSyncProgressAccumulator

    progress = SourceSyncProgressAccumulator(
        {
            "schema_version": 1,
            "phase": "processing",
            "progress": {"completed": 29, "total": 58, "unit": "file"},
        }
    )

    assert progress.update(
        {
            "schema_version": 1,
            "phase": "processing",
            "progress": {"completed": 2, "total": 60, "unit": "file"},
        }
    )["progress"] == {"completed": 2, "total": 60, "unit": "file"}


def test_source_sync_progress_preserves_attempt_counts_between_phases():
    from apive.sync_progress import SourceSyncProgressAccumulator

    progress = SourceSyncProgressAccumulator()
    progress.update(
        {
            "schema_version": 1,
            "phase": "processing",
            "progress": {"completed": 29, "total": 58, "unit": "file"},
            "counts": {"changed": 11, "memories_created": 101},
        }
    )

    assert progress.update(
        {
            "schema_version": 1,
            "phase": "reconciling",
        }
    )["counts"] == {"changed": 11, "memories_created": 101}


def test_sync_max_active_sources_can_be_set_from_env(monkeypatch):
    monkeypatch.setenv("APIVE_SYNC_MAX_ACTIVE_SOURCES", "2")

    assert AppConfig().sync.max_active_sources == 2


def test_sync_max_extraction_workers_can_be_set_from_env(monkeypatch):
    monkeypatch.setenv("APIVE_SYNC_MAX_EXTRACTION_WORKERS", "6")

    assert AppConfig().sync.max_extraction_workers == 6


def test_sync_max_document_lifecycles_can_be_set_from_env(monkeypatch):
    monkeypatch.setenv("APIVE_SYNC_MAX_DOCUMENT_LIFECYCLES", "1")

    assert AppConfig().sync.max_document_lifecycles == 1


def test_sync_worker_config_can_be_disabled_from_env(monkeypatch):
    monkeypatch.setenv("APIVE_SYNC_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("APIVE_SYNC_WORKER_ENABLED", "false")
    monkeypatch.setenv("APIVE_SYNC_WORKER_POLL_SECONDS", "0.25")
    monkeypatch.setenv("APIVE_SYNC_WORKER_RETRY_BASE_SECONDS", "2.5")
    monkeypatch.setenv("APIVE_SYNC_WORKER_RETRY_MAX_SECONDS", "5")
    monkeypatch.setenv("APIVE_SYNC_WORKER_MAX_ATTEMPTS", "2")

    config = AppConfig()

    assert config.sync.scheduler_enabled is False
    assert config.sync.worker_enabled is False
    assert config.sync.worker_poll_seconds == 0.25
    assert config.sync.worker_retry_base_seconds == 2.5
    assert config.sync.worker_retry_max_seconds == 5
    assert config.sync.worker_max_attempts == 2


class _IssueGene(BlockingFetchGene):
    """A Jira project whose issues are exactly the given numbers."""

    listing_kinds = frozenset({ScopeListingKind.EXISTENCE})

    def __init__(self, *issues: int) -> None:
        release = asyncio.Event()
        release.set()
        super().__init__(item_count=len(issues), release=release)
        self.issues = issues

    async def list_scope(self):
        return ScopeListing(
            kind=ScopeListingKind.EXISTENCE,
            doc_ids=frozenset(f"jira-{idx}" for idx in self.issues),
        )

    async def discover(self, since=None):
        del since
        for idx in self.issues:
            yield ContentItem(
                item_id=f"jira-{idx}",
                title=f"Jira {idx}",
                source_url=f"https://jira.example/browse/{idx}",
                last_modified=datetime.now(timezone.utc),
                content_type="application/json",
                space_or_project="PAY",
                version=str(idx),
                extra={"issue_id": str(100000 + idx), "issue_key": f"PAY-{idx}"},
            )


