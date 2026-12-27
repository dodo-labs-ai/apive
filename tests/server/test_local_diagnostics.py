"""Public recovery commands and HTTP behavior under a real installation lock."""

import asyncio
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import zipfile
from unittest.mock import AsyncMock

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from apive.config import load_config
from apive.main import cli
from apive.server.admin_api import HealthResponse, create_admin_app
from apive.server.model_settings import ModelSettings
from apive.storage.database import Database
from apive.storage.recovery_points import DataRootBusy, RecoveryPoints
from tests.storage.test_vector_reindex import _passages_of_a_page


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("APIVE_SERVICE_NAMESPACE", "test-diagnostics")
    monkeypatch.setenv("APIVE_EMBEDDING_MODEL", "")
    cfg = load_config(include_generation=False)
    cfg.sync.scheduler_enabled = cfg.sync.worker_enabled = False
    return cfg


def command(*args, code=0):
    result = CliRunner().invoke(cli, list(args))
    assert result.exit_code == code, (result.output, result.exception)
    return result.stdout if "--json" in args or (code == 0 and args == ("backup", "create")) else result.output


def seed(config):
    async def run():
        db = Database(config.storage.db_path, recovery_points=RecoveryPoints.for_config(config), exclusive_owner=True)
        await db.connect()
        try:
            await _passages_of_a_page(db)
        finally:
            await db.close()

    asyncio.run(run())


@pytest.mark.parametrize("wal", [False, True])
def test_safe_mode_reads_real_passages_and_never_starts_writers(config, monkeypatch, wal):
    seed(config)
    path = Path(config.storage.db_path)
    before = path.read_bytes()
    connection = sqlite3.connect(path) if wal else None
    if connection:
        connection.execute("UPDATE sources SET name = 'from WAL'")
        connection.commit()
    forbidden = AsyncMock(side_effect=AssertionError("attempted startup mutation"))
    monkeypatch.setattr(Database, "translate_llm_config", forbidden)
    monkeypatch.setattr(ModelSettings, "prepare_vector_index", forbidden)
    monkeypatch.setattr("apive.retrieval.vector_indexes.VectorIndexes.settle", forbidden)
    monkeypatch.setattr("apive.sources.runs.SourceRuns.retry_failures_of_earlier_releases", forbidden)
    config.sync.scheduler_enabled = config.sync.worker_enabled = True
    try:
        with TestClient(create_admin_app(config=config, safe_mode=True)) as client:
            assert client.get("/api/v1/safe-mode/diagnostics").json()["schema_state"] == "ok"
            assert HealthResponse.model_validate(client.get("/api/v1/health").json()).database.status == "ok"
            assert not client.get("/api/v1/model-settings").json()["writable"]
            assert client.get("/api/v1/workspaces").is_success
            found = client.post("/api/v1/memories/search", json={"query": "approvers"})
            assert found.status_code == 200 and found.json()["results"][0]["kind"] == "passage", found.text
            if wal:
                assert found.json()["sources"][0]["name"] == "from WAL"
            for method, route in [
                ("POST", "cloud/local-agent/jobs/lease"),
                ("POST", "cloud/local-agent/jobs/complete"),
                ("DELETE", "cloud/local-agent/devices/device"),
                ("POST", "v1/sources"),
                ("PATCH", "v1/sources/src-1"),
                ("PUT", "v1/model-settings/embedding/candidate"),
                ("GET", "cloud/local-agent/status"),
            ]:
                answer = client.request(method, "/api/" + route)
                assert answer.status_code == 503 and answer.json()["detail"]["code"] == "safe_mode_active"
            with zipfile.ZipFile(BytesIO(client.get("/api/v1/safe-mode/export").content)) as archive:
                assert b"approvers" in archive.read("source_passages.jsonl")
                assert any(name.endswith(".md") for name in archive.namelist())
            assert RecoveryPoints.for_config(config).lock().probe().locked_shared
        forbidden.assert_not_called()
        assert not Path(config.storage.chroma_path).exists()
        assert path.read_bytes() == before
    finally:
        if connection:
            connection.close()


def test_partial_schema_can_export_redacted_surviving_content(config, tmp_path):
    path = Path(config.storage.db_path)
    path.parent.mkdir(parents=True)
    docs = Path(config.storage.docs_path)
    docs.mkdir()
    (docs / "page.md").write_text("Hello from Markdown")
    (tmp_path / "private.md").write_text("hidden")
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE sources(type, config);
        CREATE TABLE documents(doc_id, title);
        CREATE TABLE source_unit_inputs(document_id, normalized_content_uri);
        INSERT INTO documents VALUES ('doc','Title');
        INSERT INTO source_unit_inputs VALUES ('doc','page.md');
    """)
    con.execute("INSERT INTO source_unit_inputs VALUES (?, ?)", ("outside", str(tmp_path / "private.md")))
    con.execute(
        "INSERT INTO sources VALUES (?, ?)",
        (
            "confluence",
            json.dumps({"base_url": "https://wiki.example.com", "pat": "hidden", "extra": {"token": "hidden"}}),
        ),
    )
    con.commit()
    con.close()
    before = path.read_bytes()
    with TestClient(create_admin_app(config=config, safe_mode=True)) as client:
        response = HealthResponse.model_validate(client.get("/api/v1/health").json())
        assert response.database.status == "below_upgrade_stop"
        assert client.post("/api/v1/memories/search", json={"query": "test"}).status_code == 503
        assert client.get("/api/v1/safe-mode/export").is_success
    output = tmp_path / "export"
    command("backup", "export", "--output", str(output))
    assert "wiki.example.com" in (output / "sources.jsonl").read_text()
    assert [file.read_text() for file in output.glob("*.md")] == ["Hello from Markdown"]
    assert not any(b"hidden" in file.read_bytes() for file in output.iterdir())
    command("reindex", "--check", code=1)
    assert path.read_bytes() == before


def test_manual_backup_check_restore_and_doctor(config, monkeypatch):
    from apive.auth.browser_preflight import BrowserPreflightResult
    from apive.server.doctor import WebAssetsUnavailableError

    seed(config)
    docs = Path(config.storage.docs_path)
    docs.mkdir()
    page = docs / "page.md"
    page.write_text("before")
    point = command("backup", "create").strip().splitlines()[-1]
    page.write_text("after")
    command("restore", "--check", point)
    assert page.read_text() == "after"
    command("restore", point, "--yes")
    assert page.read_text() == "before"
    files = (Path(config.storage.db_path), config.base_dir / "manifest.json")
    before = [path.read_bytes() for path in files]
    monkeypatch.setattr("apive.server.doctor.resolve_web_assets_dir", lambda: config.base_dir)
    monkeypatch.setattr(
        "apive.server.doctor.browser_preflight",
        lambda **kwargs: BrowserPreflightResult(False, "chrome_not_found", "Install Google Chrome."),
    )
    checks = json.loads(command("doctor", "--strict", "--json"))
    assert checks["browser_auth"]["status"] == "ok"
    assert "Optional" in checks["browser_auth"]["details"]
    assert checks["sqlite_integrity"]["details"]["quick_check"] == ["ok"]
    assert checks["resources"]["details"]["sqlite_bytes"] > 0
    monkeypatch.setattr(
        "apive.server.doctor.resolve_web_assets_dir",
        lambda: (_ for _ in ()).throw(WebAssetsUnavailableError("missing")),
    )
    strict_checks = json.loads(command("doctor", "--strict", "--json", code=1))
    assert strict_checks["web_assets"]["status"] == "warn"
    assert all(item.get("action") for item in strict_checks.values() if item["status"] != "ok")
    command("doctor")
    command("reindex", "--check")
    command("config", "show")
    command("maintenance", "migrate-device-packages", "--check")
    assert before == [path.read_bytes() for path in files]


def test_live_server_owns_writes_and_delegates_reindex(config, monkeypatch):
    with TestClient(create_admin_app(config=config, owner_url="http://127.0.0.1:9123")) as client:
        assert client.get("/api/v1/models/embedding/reindex").is_success
        assert client.post("/api/v1/models/embedding/reindex").status_code in (400, 409, 422)
        with pytest.raises(DataRootBusy), TestClient(create_admin_app(config=config, safe_mode=True)):
            pass
        for args in (("init",), ("sync",), ("backup", "create"), ("maintenance", "migrate-device-packages", "--apply")):
            assert "Another Apive process" in command(*args, code=1)
        calls = []

        def handle(request):
            calls.append(request)
            if request.url.path.endswith("/health"):
                return httpx.Response(200, json={})
            return httpx.Response(
                200,
                json={
                    "reindex": {
                        "fingerprint": "abc",
                        "started_at": "today",
                        "items_indexed": 1,
                        "items_total": 2,
                        "state": "running" if request.method == "POST" else "succeeded",
                    }
                },
            )

        constructor = httpx.Client
        monkeypatch.setattr(httpx, "Client", lambda **kw: constructor(transport=httpx.MockTransport(handle), **kw))
        output = command("reindex", "--apply", "--drop-earlier-vectors", "--keep-previous-index")
        assert "1/2" in output and "rebuilt" in output
        assert [r.method for r in calls] == ["GET", "POST", "GET"]
        assert all(r.url.port == 9123 for r in calls)
        assert dict(calls[1].url.params) == {"drop_earlier_vectors": "true", "keep_previous_index": "true"}


@pytest.mark.parametrize(
    "role,url", [("sync", None), ("web", "https://example.org"), ("api", "http://127.0.0.1:8@host")]
)
def test_locked_data_never_delegates_to_a_nonlocal_target(config, role, url):
    lock = RecoveryPoints.for_config(config).lock(role=role, url=url)
    lock.acquire(exclusive=True)
    try:
        assert "Another Apive process" in command("maintenance", "reindex", "--apply", code=1)
    finally:
        lock.release()


def test_native_collection_restart_and_recovered_search(tmp_path, config, monkeypatch):
    """Use the actual CLI lease, acquisition and completion requests against the local app."""
    from contextlib import nullcontext
    import time

    from apive.client.api_target import build_target
    from apive.client.tool_client import ToolClient

    origin = "http://127.0.0.1:8765"
    config.sync.worker_enabled = True
    sample = tmp_path / "sample"
    sample.mkdir()
    (sample / "kestrel.md").write_text("The Kestrel job queue uses durable SQLite storage.")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text("<html>Apive</html>")

    def local_app(safe_mode=False):
        app = create_admin_app(config=config, serve_ui=True, ui_assets_dir=assets, safe_mode=safe_mode)
        return TestClient(app, base_url=origin)

    def check_passage(client):
        result = client.post(
            "/api/v1/memories/search",
            json={
                "query": "Which storage does the Kestrel job queue use?",
                "source_filter": {"source_ids": [source_id]},
            },
        )
        assert result.status_code == 200, result.text
        first = result.json()["results"][0]
        assert first["kind"] == "passage" and "SQLite" in first["passage"]["text"]

    with local_app() as client:
        assert "Apive" in client.get("/").text
        response = client.post(
            "/api/v1/sources",
            json={
                "type": "local_markdown",
                "name": "Notes",
                "access_policy": "private",
                "config": {"root": str(sample)},
            },
        )
        assert response.is_success, response.text
        source_id = response.json()["id"]
        assert client.post(f"/api/v1/sources/{source_id}/sync").status_code == 202
        tools = ToolClient(target=build_target(origin=origin, edition="oss"), api_token=None, session=client)
        monkeypatch.setattr("apive.main._local_agent_tool_client", lambda ctx: tools)
        monkeypatch.setattr(tools, "sync_session", lambda: nullcontext(tools))
        report = command("adapter", "daemon", "once")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            source = client.get("/api/v1/sources").json()["data"][0]
            if source["doc_count"]:
                break
            time.sleep(0.1)
        assert source["doc_count"] == 1, (source, report)
        check_passage(client)
    with local_app() as client:
        check_passage(client)
    point = command("backup", "create").strip()
    command("restore", "--check", point)
    command("restore", "--yes", point)
    with local_app(safe_mode=True) as client:
        check_passage(client)
        assert client.post("/api/cloud/local-agent/jobs/lease").status_code == 503


def test_failed_export_does_not_publish_partial_content(config, tmp_path, monkeypatch):
    seed(config)
    output = tmp_path / "export"
    output.mkdir()
    monkeypatch.setattr("apive.server.diagnostics._EXPORT_LIMIT", 1)
    assert "limit exceeded" in command("backup", "export", "--output", str(output), code=1)
    assert list(output.iterdir()) == []


def test_doctor_reports_unsafe_lock_without_following_it(config, tmp_path):
    seed(config)
    path = RecoveryPoints.for_config(config).lock().paths[0]
    path.unlink()
    target = tmp_path / "other"
    target.write_text("unrelated")
    path.symlink_to(target)
    checks = json.loads(command("doctor", "--json", code=1))
    assert checks["data_root_lock"]["status"] == "error"
    assert "apive paths" in checks["data_root_lock"]["action"]
    assert target.read_text() == "unrelated"


@pytest.mark.parametrize(
    "kind,executor,status,required",
    [
        ("teams", "server", "active", True),
        ("teams", "server", "paused", False),
        ("teams", "server", "retired", False),
        ("jira", "server", "active", False),
        ("jira", "device", "active", True),
    ],
)
def test_doctor_checks_only_local_browser_sources(config, monkeypatch, kind, executor, status, required):
    from apive.server import doctor
    from apive.auth.browser_preflight import BrowserPreflightResult

    seed(config)
    with sqlite3.connect(config.storage.db_path) as db:
        db.execute(
            "UPDATE sources SET type=?, executor=?, status=?, config=?",
            (kind, executor, status, json.dumps({"auth_mode": "browser_cookie"})),
        )
    monkeypatch.setattr(
        doctor, "browser_preflight", lambda **kw: BrowserPreflightResult(False, "browser_extra_missing", "missing")
    )
    result = asyncio.run(doctor.check_installation(config))["browser_auth"]
    assert result["status"] == ("warn" if required else "ok")
    assert "apive browser enable" in result.get("action", result["details"])


def test_doctor_cannot_infer_browser_needs_from_missing_database(config):
    from apive.server import doctor

    result = asyncio.run(doctor.check_installation(config))["browser_auth"]
    assert result["status"] == "warn" and "unknown" in result["details"]


def test_teams_requires_chrome_but_not_the_cookie_reader(config, monkeypatch):
    from apive.server import doctor
    from apive.auth.browser_preflight import BrowserPreflightResult

    seed(config)
    with sqlite3.connect(config.storage.db_path) as db:
        db.execute("UPDATE sources SET type='teams', status='active'")

    def check(*, require_cookie_reader):
        assert not require_cookie_reader
        return BrowserPreflightResult(False, "chrome_not_found", "Install Google Chrome.")

    monkeypatch.setattr(doctor, "browser_preflight", check)
    result = asyncio.run(doctor.check_installation(config))["browser_auth"]
    assert result["status"] == "warn" and "Chrome" in result["action"]
