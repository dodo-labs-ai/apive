"""Admission must run before any queue, activity lease or device upload starts."""

import asyncio
from unittest.mock import AsyncMock

from click.testing import CliRunner
from fastapi.testclient import TestClient
import pytest

from apive.config import AppConfig
from apive.main import cli
from apive.runtime import DefaultRuntimeProvider, SyncService, run_source_sync
from apive.server.admin_api import create_admin_app
from apive.server.scheduler import SyncScheduler
from apive.sources.runs import SourceRuns
from apive.storage.database import Database
from apive.storage.document_store import LocalDocumentStore
from apive.storage.resources import MIB, LocalResourceGuard, ResourceGuardBlocked, collect_resource_snapshot
from tests.sources.test_source_runs import OWNER, _device_wiki, _open_jobs, _server_wiki


def test_limits_and_unknown_memory(tmp_path, monkeypatch):
    monkeypatch.setenv("APIVE_MAX_VECTORS", "10")
    monkeypatch.setenv("APIVE_MIN_AVAILABLE_RAM_MB", "50")
    monkeypatch.setenv("APIVE_MIN_FREE_DISK_MB", "100")
    guard = LocalResourceGuard(AppConfig(base_dir=tmp_path))
    data = {"vector_count": 7, "available_ram_bytes": None, "free_disk_bytes": 200 * MIB}
    assert guard.evaluate(data) == ("ok", [])
    assert guard.evaluate(dict(data, vector_count=8))[0] == "warning"
    assert guard.evaluate(dict(data, vector_count=10))[0] == "error"
    assert guard.evaluate(dict(data, available_ram_bytes=50 * MIB))[0] == "warning"
    assert guard.evaluate(dict(data, available_ram_bytes=49 * MIB))[0] == "error"
    assert guard.evaluate(dict(data, free_disk_bytes=100 * MIB))[0] == "warning"
    assert guard.evaluate(dict(data, free_disk_bytes=99 * MIB))[0] == "error"
    monkeypatch.setenv("APIVE_RESOURCE_GUARDS_ENABLED", "false")
    assert LocalResourceGuard(AppConfig(base_dir=tmp_path)).evaluate(dict(data, free_disk_bytes=0)) == ("ok", [])


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("APIVE_HOME", str(tmp_path))
    monkeypatch.setenv("APIVE_MIN_FREE_DISK_MB", str(10**10))
    config = AppConfig()
    config.sync.scheduler_enabled = config.sync.worker_enabled = False
    return config


async def test_only_composed_local_provider_checks_all_ingestion(config, caplog):
    db = Database(config.storage.db_path)
    await db.connect()
    try:
        server, device = await _server_wiki(db), await _device_wiki(db)
        assert (await collect_resource_snapshot(config, db))["sqlite_bytes"] > 0

        class OtherEdition(DefaultRuntimeProvider):
            pass

        provider = OtherEdition()
        await provider.check_ingestion_allowed(db, config)
        assert (await provider.check_health(db, config)).resources is None
        local = DefaultRuntimeProvider(resource_guard=LocalResourceGuard(config))
        service = SyncService(db, config, local)
        runs = SourceRuns(service, jobs=db, document_store=LocalDocumentStore(config.storage.docs_path))
        for operation in (
            lambda: service.enqueue_source(server["id"]),
            lambda: service.enqueue_reprocess(server["id"], ("doc",)),
            lambda: runs.sync(device, requested_by=OWNER),
            lambda: runs.reprocess(device, ("doc",), requested_by=OWNER),
            lambda: run_source_sync(db, config, server, runtime_provider=local),
        ):
            with pytest.raises(ResourceGuardBlocked, match="disk space"):
                await operation()
        db.enqueue_due_local_agent_jobs = AsyncMock()
        db.enqueue_due_source_sync_runs = AsyncMock()
        await SyncScheduler(db, service)._sync_due_sources()
        db.enqueue_due_local_agent_jobs.assert_not_called()
        db.enqueue_due_source_sync_runs.assert_not_called()
        assert caplog.text.count("Scheduled sync paused") == 1
        assert not await _open_jobs(db, device["id"])
    finally:
        await db.close()


def test_api_capacity_refusal_and_cli_do_not_disable_search(config):
    async def prepare():
        db = Database(config.storage.db_path)
        await db.connect()
        try:
            await _server_wiki(db)
        finally:
            await db.close()

    asyncio.run(prepare())
    with TestClient(create_admin_app(config=config)) as client:
        health = client.get("/api/v1/health").json()
        assert health["resources"]["status"] == "error"
        payload = health["resources"]["payload"]
        assert payload["total_disk_bytes"] >= payload["free_disk_bytes"] > 0
        assert {
            "documents_bytes",
            "wal_bytes",
            "chroma_bytes",
            "process_rss_bytes",
            "vector_count",
            "available_ram_bytes",
            "vector_dimension",
        } <= payload.keys()
        result = client.post("/api/v1/sources/src-server/sync")
        assert result.status_code == 503, result.text
        assert result.json()["detail"]["code"] == "resource_guard_blocked"
        assert client.post("/api/v1/memories/search", json={"query": "example"}).status_code == 200
    result = CliRunner().invoke(cli, ["sync"])
    assert result.exit_code == 1 and "Ingestion paused" in result.output, result.output


def test_windows_memory_counters(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from apive.storage import resources

    def memory_info(handle, pointer, size):
        assert size == 8 + 8 * ctypes.sizeof(ctypes.c_size_t)
        assert handle.value and pointer._obj.cb == size
        pointer._obj.working_set = 321 * MIB
        return 1

    def available(status):
        assert status[0] == 64
        status[2] = 987 * MIB
        return 1

    monkeypatch.setattr(resources.sys, "platform", "win32")
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(
            kernel32=SimpleNamespace(GetCurrentProcess=lambda: -1, GlobalMemoryStatusEx=available),
            psapi=SimpleNamespace(GetProcessMemoryInfo=memory_info),
        ),
        raising=False,
    )
    assert resources._rss() == 321 * MIB
    assert resources._available_ram() == 987 * MIB
