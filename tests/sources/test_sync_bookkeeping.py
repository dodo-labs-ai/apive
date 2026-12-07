from __future__ import annotations
import asyncio
import json
from datetime import datetime, timedelta, timezone
from io import BytesIO
import pytest
from PIL import Image
from markdown_it import MarkdownIt
from apscheduler.triggers.date import DateTrigger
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
from apive.pipeline.sync import (
    DocumentLifecycleAdmission,
    ExtractionAdmission,
    ExtractionWorkPool,
    summarize_failed_documents,
)
from apive.runtime import SyncService
from apive.config import AgentEvaluationConfig, AppConfig
from apive.storage.database import Database
from apive.server.scheduler import SOURCE_SCHEDULE_SCAN_JOB_ID, SyncScheduler
from tests.support.gene_fixture import (
    FakeGene,
)
async def _no_device_source(source):
    raise AssertionError(f"no device Source is due here: {source['id']}")


async def _skip_retry_delay(_delay: float) -> None:
    """Preserve retry attempts without turning contract tests into wall-clock tests."""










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
    from apive.sources.sync_progress import source_sync_progress_from_pipeline

    assert source_sync_progress_from_pipeline(
        {"phase": "detecting_deletions", "current": 0, "total": 0},
        source_type="confluence",
    ) == {"schema_version": 1, "phase": "reconciling"}


def test_derivation_recovery_progress_is_distinct_from_removed_item_reconciliation():
    from apive.sources.sync_progress import source_sync_progress_from_pipeline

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
    from apive.sources.sync_progress import SourceSyncProgressAccumulator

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
    from apive.sources.sync_progress import SourceSyncProgressAccumulator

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
    from apive.sources.sync_progress import SourceSyncProgressAccumulator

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




