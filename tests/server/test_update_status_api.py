"""Update status is a cache-only read, including on a damaged installation."""

from dataclasses import asdict
from datetime import datetime, timezone
import json
from threading import Event

import pytest
from fastapi.testclient import TestClient

from apive import update_check
from apive.config import AppConfig
from apive.local_agent.upgrade import InstallEnvironment
from apive.paths import resolve_paths
from apive.private_file import atomic_write
from apive.server import admin_api
from apive.update_check import ReleaseCache


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("APIVE_HOME", str(tmp_path))
    monkeypatch.delenv("APIVE_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(admin_api, "installed_version", lambda: "0.6.0")
    monkeypatch.setattr(admin_api, "detect_install_environment", lambda: InstallEnvironment("uv_tool", "apive"))
    monkeypatch.setattr(update_check, "fetch_simple_index", lambda url, timeout: pytest.fail("Unexpected PyPI request"))
    cached = ReleaseCache("apive", datetime.now(timezone.utc).isoformat(), "0.6.1", "0.7.0b1")
    atomic_write(resolve_paths().cache_dir / "update-check-apive.json", json.dumps(asdict(cached)).encode())
    return AppConfig()


def read(client):
    response = client.get("/api/v1/update-status")
    assert response.status_code == 200, response.text
    return admin_api.UpdateStatusResponse.model_validate(response.json())


@pytest.mark.parametrize(
    "kind, action",
    [
        ("uv_tool", "apive update"),
        ("pipx", "apive update"),
        ("docker", "git fetch origin --tags && git checkout apive-v0.6.1 && docker compose up -d"),
        ("unknown", None),
        ("editable_checkout", None),
        ("uvx_cache", None),
    ],
)
def test_cached_update_without_database_or_network(config, kind, action, monkeypatch):
    monkeypatch.setattr(admin_api, "detect_install_environment", lambda: InstallEnvironment(kind, "apive"))
    app = admin_api.create_admin_app(config=config)
    monkeypatch.setattr(admin_api, "detect_install_environment", lambda: pytest.fail("Repeated installation lookup"))
    status = read(TestClient(app))
    assert status.enabled and status.install_kind == kind
    assert status.current_version == "0.6.0" and status.latest_version == "0.6.1"
    assert status.update_command == action and status.update_available == bool(action)
    assert status.checked_at and status.release_notes_url.endswith("/apive-v0.6.1")


@pytest.mark.parametrize("state", ["ok", "missing", "pending_migrations", "interrupted_restore", "newer_than_release"])
def test_safe_mode_reads_cached_status_in_every_schema_state(config, state):
    app = admin_api.create_admin_app(config=config, safe_mode=True)
    with TestClient(app) as client:
        app.state.db.schema_state = state
        assert read(client).update_command == "apive update"
        assert not hasattr(app.state, "update_check_task")


@pytest.mark.parametrize("disabled", ["cloud", "environment", "explicit"])
def test_disabled_does_not_refresh_or_read_cache(config, monkeypatch, disabled):
    kwargs = {}
    if disabled == "cloud":
        kwargs.update(principal_resolver=lambda request: "member", workspace_role_resolver=lambda request: "member")
    elif disabled == "explicit":
        kwargs["local_update_checks"] = False
    else:
        monkeypatch.setenv("APIVE_NO_UPDATE_CHECK", "yes")
    monkeypatch.setattr(admin_api, "read_cache", lambda _: pytest.fail("Unexpected cache read"))
    app = admin_api.create_admin_app(config=config, **kwargs)
    with TestClient(app) as client:
        status = read(client)
        assert not status.enabled and not status.update_available and status.update_command is None
        assert not hasattr(app.state, "update_check_task")


def test_local_lifespan_refresh_is_cancelled(config, monkeypatch):
    called = Event()
    monkeypatch.setattr(admin_api, "refresh_if_stale", lambda package: called.set() or 86400)
    app = admin_api.create_admin_app(config=config)
    with TestClient(app):
        task = app.state.update_check_task
        assert called.wait(3) and not task.done()
    assert task.cancelled()
