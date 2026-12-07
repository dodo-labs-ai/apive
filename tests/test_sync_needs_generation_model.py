"""A sync whose derivation needs a generation model starts only while one can be called (OSS ADR 0062).

The open-source sync records Source Projections and Source Passages, which
need no generation model, so its runs start without one. A runtime provider
whose derivation calls one (``sync_needs_generation_model``) gets the gate,
and a refusal that says why.
"""

from __future__ import annotations
from tests.support import store_access

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import apive.runtime as runtime
from apive.config import AppConfig
from apive.local_agent.source_contract import DOCUMENT_ACQUISITION_OPERATION
from apive.models import SyncState
from apive.runtime import (
    GENERATION_MODEL_UNAVAILABLE,
    GENERATION_MODEL_UNAVAILABLE_MESSAGE,
    GenerationModelUnavailable,
    SyncService,
)
from apive.server.scheduler import SyncScheduler
from apive.sources.runs import SourceRuns
from apive.storage.database import Database
from apive.storage.document_store import LocalDocumentStore
from tests.support.device_report_fixture import DEVICE_ID, connect_device
from tests.support.generation_model_fixture import DerivingProvider
from tests.server.test_source_authority_api import _confluence_payload, _principal, _workspace_role

SOURCE_KEY = "VV4JjZLLr2BcgRnhV90gCnxzchn43M900VQy3dXJI30="
OWNER = "owner-a"
WIKI = {"base_url": "https://wiki.example.test", "spaces": ["PAY"], "pat": "wiki-pat-secret"}
DEVICE_JIRA = {
    "base_url": "https://jira.example.test",
    "auth_mode": "browser_cookie",
    "query_mode": "advanced",
    "jql": "project = PAY",
}
REFUSAL = {"detail": {"error": GENERATION_MODEL_UNAVAILABLE, "message": GENERATION_MODEL_UNAVAILABLE_MESSAGE}}


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch):
    monkeypatch.setenv("APIVE_SECRET_KEY", SOURCE_KEY)


def _config(tmp_path: Path, *, model: bool) -> AppConfig:
    config = AppConfig(base_dir=tmp_path / "apive")
    config.server.jwt_secret = "test-secret"
    # The generation model the environment names can be called only with a key.
    config.llm.enrichment_api_key = "generation-key" if model else ""
    config.llm.embedding_api_key = ""
    config.sync.scheduler_enabled = False
    config.sync.worker_enabled = False
    return config


@pytest.fixture
def database(tmp_path):
    database = Database(str(tmp_path / "sources.db"))
    asyncio.run(database.connect())
    try:
        yield database
    finally:
        asyncio.run(database.close())


def _client(tmp_path: Path, database: Database, *, model: bool, provider=None) -> TestClient:
    from apive.server.admin_api import create_admin_app

    return TestClient(
        create_admin_app(
            db=database,
            config=_config(tmp_path, model=model),
            runtime_provider=DerivingProvider() if provider is None else provider,
            principal_resolver=_principal,
            workspace_role_resolver=_workspace_role,
        )
    )


def _counts(database: Database) -> tuple[int, int]:
    """How many sync runs and local-agent jobs are queued."""

    async def count(table: str) -> int:
        async with database.db.execute(f"SELECT COUNT(*) FROM {table}") as cursor:
            return (await cursor.fetchone())[0]

    return asyncio.run(count("source_sync_runs")), asyncio.run(count("local_agent_jobs"))


async def _device_jira(database: Database) -> None:
    """A Jira Source that its owner's laptop acquires."""
    await database.upsert_source(
        id="src-device-jira",
        type="jira",
        name="Device Jira",
        config_json=json.dumps(DEVICE_JIRA),
        access_policy="workspace",
        owner_user_id=OWNER,
        execution_owner_user_id=OWNER,
        created_by_user_id=OWNER,
    )
    await database.change_source_executor(
        "src-device-jira", executor="device", config_json=json.dumps(DEVICE_JIRA), execution_device_id=DEVICE_ID
    )


@pytest.mark.parametrize("model", [False, True])
def test_sync_now_of_a_server_source_starts_only_with_a_generation_model(tmp_path, database, model):
    with _client(tmp_path, database, model=model) as client:
        source_id = client.post("/api/v1/sources", json=_confluence_payload()).json()["id"]

        started = client.post(f"/api/v1/sources/{source_id}/sync")
        full = client.post(f"/api/v1/sources/{source_id}/force-resync")

    if model:
        assert (started.status_code, full.status_code) == (202, 202), started.text
        assert _counts(database)[0] == 1
    else:
        assert (started.status_code, started.json()) == (409, REFUSAL)
        assert (full.status_code, full.json()) == (409, REFUSAL)
        assert _counts(database) == (0, 0)


@pytest.mark.parametrize("model", [False, True])
def test_sync_now_of_a_device_source_queues_its_acquisition_only_with_a_generation_model(tmp_path, database, model):
    connect_device(database, OWNER)
    asyncio.run(_device_jira(database))
    headers = {"x-test-user": OWNER}
    with _client(tmp_path, database, model=model) as client:
        by_source = client.post("/api/v1/sources/src-device-jira/sync", headers=headers)
        by_job = client.post(
            "/api/v1/local-agent/jobs",
            headers=headers,
            json={
                "source_id": "src-device-jira",
                "source_type": "jira",
                "operation": DOCUMENT_ACQUISITION_OPERATION,
                "payload": {},
            },
        )

    if model:
        assert by_source.status_code == 202, by_source.text
        assert by_job.status_code == 201, by_job.text
    else:
        assert (by_source.status_code, by_source.json()) == (409, REFUSAL)
        assert (by_job.status_code, by_job.json()) == (409, REFUSAL)
        assert _counts(database) == (0, 0)


async def test_a_due_source_stays_due_until_a_generation_model_can_be_called(tmp_path, database):
    due = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    await database.upsert_source(
        id="src-due",
        type="confluence",
        name="Due wiki",
        config_json=json.dumps({key: value for key, value in WIKI.items() if key != "pat"}),
        access_policy="workspace",
        owner_user_id=OWNER,
    )
    await database.db.execute(
        "UPDATE sources SET sync_schedule_enabled = 1, sync_schedule_next_at = ? WHERE id = 'src-due'", (due,)
    )
    await database.db.commit()

    for model, queued in ((False, 0), (True, 1)):
        scheduler = SyncScheduler(
            database, SyncService(database, _config(tmp_path, model=model), runtime_provider=DerivingProvider())
        )
        await scheduler._sync_due_sources()
        async with database.db.execute("SELECT COUNT(*) FROM source_sync_runs") as cursor:
            assert (await cursor.fetchone())[0] == queued


async def test_a_run_that_finds_no_generation_model_ends_once_for_that_reason(tmp_path, database, monkeypatch):
    # The model became unusable after the run was queued.
    await database.upsert_source(
        id="src-wiki",
        type="confluence",
        name="Wiki",
        config_json=json.dumps({key: value for key, value in WIKI.items() if key != "pat"}),
        access_policy="workspace",
        owner_user_id=OWNER,
    )
    queued = await database.enqueue_source_sync_run(source_id="src-wiki", trigger="manual")
    synced: list[str] = []
    released: list[str] = []

    class Runtime(DerivingProvider):
        async def run_source_sync(self, *args, **kwargs):
            synced.append(kwargs["source"]["id"])

    async def release(run, source):
        released.append(run.run_id)

    worker = runtime.SourceSyncWorker(
        database, _config(tmp_path, model=False), runtime_provider=Runtime(), worker_id="w"
    )
    monkeypatch.setattr(worker, "_release_collection", release)

    await worker.run_once()

    ended = await database.get_source_sync_run(queued.run_id)
    assert (ended.status, ended.error_message, ended.next_attempt_at) == (
        "failed",
        GENERATION_MODEL_UNAVAILABLE_MESSAGE,
        None,
    )
    assert synced == []
    assert released == [queued.run_id]


async def test_the_sync_service_refuses_a_run_without_a_generation_model(tmp_path, database):
    await database.upsert_source(
        id="src-wiki",
        type="confluence",
        name="Wiki",
        config_json=json.dumps({key: value for key, value in WIKI.items() if key != "pat"}),
        access_policy="workspace",
        owner_user_id=OWNER,
    )
    service = SyncService(database, _config(tmp_path, model=False), runtime_provider=DerivingProvider())

    with pytest.raises(GenerationModelUnavailable):
        await service.enqueue_source("src-wiki")
    assert await database.get_latest_source_sync_run(source_id="src-wiki") is None


async def test_what_a_local_agent_already_collected_is_queued_for_its_run_to_end(tmp_path, database):
    await _device_jira(database)
    await store_access.upsert_sync_state(database, 
        SyncState(source="src-device-jira", last_sync_at=datetime.now(timezone.utc), last_sync_status="success")
    )
    service = SyncService(database, _config(tmp_path, model=False), runtime_provider=DerivingProvider())
    source = await database.get_source("src-device-jira")

    # A person's sync or reprocess sends the device a job, which waits for a model.
    source_runs = SourceRuns(service, jobs=database, document_store=LocalDocumentStore(str(tmp_path / "documents")))
    with pytest.raises(GenerationModelUnavailable):
        await source_runs.sync(source, requested_by=OWNER)
    with pytest.raises(GenerationModelUnavailable):
        await source_runs.reprocess(source, ("jira-PAY-1",), requested_by=OWNER)

    # What the device already collected is queued regardless, since refusing it would only send the
    # device to collect again; the worker ends the run instead.
    run = await service.enqueue_source(
        "src-device-jira", trigger=runtime.LOCAL_AGENT_TRIGGER, input_snapshot_id="laj-collected:1"
    )
    assert run.status == "pending"


def test_the_open_source_sync_starts_without_a_generation_model(tmp_path, database):
    with _client(tmp_path, database, model=False, provider=runtime.DefaultRuntimeProvider()) as client:
        source_id = client.post("/api/v1/sources", json=_confluence_payload()).json()["id"]

        started = client.post(f"/api/v1/sources/{source_id}/sync")

    assert started.status_code == 202, started.text
    assert _counts(database)[0] == 1


async def test_an_open_source_run_without_a_generation_model_syncs(tmp_path, database, monkeypatch):
    await database.upsert_source(
        id="src-wiki",
        type="confluence",
        name="Wiki",
        config_json=json.dumps({key: value for key, value in WIKI.items() if key != "pat"}),
        access_policy="workspace",
        owner_user_id=OWNER,
    )
    await database.enqueue_source_sync_run(source_id="src-wiki", trigger="manual")
    synced: list[str] = []

    class Runtime(runtime.DefaultRuntimeProvider):
        async def run_source_sync(self, *args, **kwargs):
            synced.append(kwargs["source"]["id"])
            return SyncState(source="src-wiki", last_sync_at=datetime.now(timezone.utc), last_sync_status="success")

    worker = runtime.SourceSyncWorker(database, _config(tmp_path, model=False), runtime_provider=Runtime(), worker_id="w")

    await worker.run_once()

    assert synced == ["src-wiki"]
    assert (await database.get_latest_source_sync_run(source_id="src-wiki")).status == "success"


def test_a_provider_without_the_method_needs_no_generation_model():
    assert runtime.sync_needs_generation_model(object()) is False
    assert runtime.sync_needs_generation_model(runtime.DefaultRuntimeProvider()) is False
    assert runtime.sync_needs_generation_model(DerivingProvider()) is True


async def test_a_due_open_source_source_starts_without_a_generation_model(tmp_path, database):
    due = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    await database.upsert_source(
        id="src-due",
        type="confluence",
        name="Due wiki",
        config_json=json.dumps({key: value for key, value in WIKI.items() if key != "pat"}),
        access_policy="workspace",
        owner_user_id=OWNER,
    )
    await database.db.execute(
        "UPDATE sources SET sync_schedule_enabled = 1, sync_schedule_next_at = ? WHERE id = 'src-due'", (due,)
    )
    await database.db.commit()

    await SyncScheduler(database, SyncService(database, _config(tmp_path, model=False)))._sync_due_sources()

    async with database.db.execute("SELECT COUNT(*) FROM source_sync_runs") as cursor:
        assert (await cursor.fetchone())[0] == 1
