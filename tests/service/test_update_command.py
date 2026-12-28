"""Exercise the updater with real stores and locks, substituting only external processes and network."""

import asyncio
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from click.testing import CliRunner

from apive import main, update_check
from apive.config import load_config
from apive.local_agent.daemon_lock import _acquire_local_agent_daemon_lock
from apive.local_agent.upgrade import InstallEnvironment, InstallerError, InstallMethod
from apive.paths import resolve_paths
from apive.private_file import atomic_write
from apive.server import web_service
from apive.service import update
from apive.service.user_service import RegisteredLaunch
from apive.storage import recovery_points as recovery
from apive.storage.database import Database
from apive.storage.database.migrations import latest_schema_version
from apive.storage.document_store import LocalDocumentStore

CURRENT = "0.6.0"
TARGET = "0.6.1"
PRE = "0.7.0b1"
ORIGIN = "http://127.0.0.1:8765"


def invoke(*args, code=0):
    result = CliRunner().invoke(main.cli, ["update", "--json", *args])
    assert result.exit_code == code, (result.output, result.exception)
    assert not result.stderr
    data = json.loads(result.stdout)
    assert data["ok"] is (code == 0)
    if code:
        assert data["error"] and data["code"] and data["next_step"]
        assert "backup_id" in data and "recovery_commands" in data
    return data


class Service:
    def __init__(self, rig, name):
        self.rig = rig
        self.name = name
        self.adapter = self
        self.launch = RegisteredLaunch(str(rig.exe), (name,), {"APIVE_HOME": str(rig.paths.root)})
        self.state = dict(platform="launchd", installed=True, loaded=True, running=False, pid=None)
        if name == "web":
            self.state.update(port=8765, data_root=str(rig.paths.data_dir))
        else:
            self.state.update(platform="systemd", state="activating")
        self.origin = ORIGIN
        self.fail = False

    def status(self):
        return self.state.copy()

    def registered_launch(self):
        return self.launch

    def configured_target(self):
        return SimpleNamespace(api_url=self.origin)

    def environment(self):
        assert "install" not in self.rig.events
        self.rig.events.append("keyring")
        return {"APIVE_API_URL": self.origin, "APIVE_EDITION": "oss"}

    def stop(self):
        self.rig.events.append(f"stop {self.name}")
        self.state.update(loaded=self.name == "daemon", state="inactive", running=False)

    def start(self):
        assert not self.rig.paths.local_agent_lock_path.exists()
        if self.name == "web":
            assert not self.rig.points.lock().probe().locked_exclusively
        self.rig.events.append(f"start {self.name}")
        if self.fail:
            raise RuntimeError("service failed")
        self.state.update(loaded=True, state="active", running=True)
        if self.name == "web" and "version" in self.rig.events:
            self.rig.web_lock.acquire(exclusive=True)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("APIVE_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("APIVE_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("UV_DEFAULT_INDEX", "https://uv.example/simple/")
    monkeypatch.setenv("PIP_INDEX_URL", "https://pip.example/simple/")
    paths = resolve_paths()
    exe = tmp_path / "bin/apive"
    points = recovery.RecoveryPoints.for_config(load_config())
    method = InstallMethod("uv", "apive", "3.12", ("browser",))
    r = SimpleNamespace(
        paths=paths,
        exe=exe,
        events=[],
        points=points,
        current=CURRENT,
        target=TARGET,
        env=InstallEnvironment("uv_tool", method.package, method, exe),
        web_lock=points.lock(role="web", url=ORIGIN),
    )
    r.web = Service(r, "web")
    r.daemon = Service(r, "daemon")
    r.streams = []
    monkeypatch.setattr(update, "detect_install_environment", lambda: r.env)
    monkeypatch.setattr(update, "install_method", lambda *args, **kwargs: r.env.method)
    monkeypatch.setattr(update, "installed_version", lambda: r.current)
    monkeypatch.setattr(update.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(web_service.WebServiceManager, "current", lambda: r.web)
    monkeypatch.setattr(update.DaemonServiceManager, "current", lambda: r.daemon)
    monkeypatch.setattr(update, "sys", SimpleNamespace(platform="darwin", executable=sys.executable, argv=[str(exe)]))
    monkeypatch.setattr(recovery, "installed_release", lambda: r.target if "version" in r.events else CURRENT)
    monkeypatch.setattr(update, "device_identity_path", lambda: paths.device_path)

    def get(request):
        url = str(request.url)
        assert request.extensions["timeout"] == update_check.EXPLICIT_TIMEOUT.as_dict()
        index = "uv" if r.env.method.index_installer == "uv" else "pip"
        assert url == f"https://{index}.example/simple/{r.env.package}/"
        files = [
            {"filename": f"{r.env.package}-{version}.tar.gz", "yanked": version == "0.6.2"}
            for version in ("0.5.1", CURRENT, TARGET, PRE, "0.6.2")
        ]
        return httpx.Response(200, request=httpx.Request("GET", url), json={"files": files})

    r.index = get

    def index_client(timeout):
        return httpx.Client(transport=httpx.MockTransport(r.index), timeout=timeout)

    def health(transport, request):
        assert str(request.url) == ORIGIN + "/api/v1/health"
        r.events.append("health")
        return httpx.Response(200, json={"database": {"status": "ok"}})

    def device(client):
        online = "start daemon" in r.events
        r.events.append("report" if online else "baseline")
        return {
            "devices": [
                dict(
                    device_id=json.loads(paths.device_path.read_text())["device_id"],
                    status="online",
                    version=r.target if online else CURRENT,
                    last_seen_at="2026-12-26T00:00:01Z" if online else "2026-12-26T00:00:00Z",
                )
            ]
        }

    def check_locks():
        if r.env.package == "apive" and (paths.db_path.exists() or r.web.state.get("installed")):
            probe = r.points.lock().probe()
            assert probe.locked_exclusively and probe.owner["role"] == "update"
        if r.daemon.state.get("installed") and update.sys.platform != "win32":
            assert _acquire_local_agent_daemon_lock() is None

    def install(method, version, *, prerelease=False, stream_output=False):
        r.streams.append(stream_output)
        check_locks()
        assert method == r.env.method and version == r.target
        r.events.append("install")
        return method.install_command(version, prerelease=prerelease)

    def binary(cmd, *, timeout, capture_output, text, encoding, errors):
        check_locks()
        assert capture_output and text and encoding == "utf-8" and errors == "replace"
        if cmd[1] == "-I":
            assert timeout == 60
            assert cmd[2] == "-c" and cmd[-2] == r.env.package
            return subprocess.CompletedProcess(cmd, 0, "", "")
        assert cmd == [str(exe), "--version"] and timeout == 45
        r.events.append("version")
        return subprocess.CompletedProcess(cmd, 0, f"apive, version {r.target}\n", "")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", health)
    monkeypatch.setattr(update_check, "_index_client", index_client)
    monkeypatch.setattr(update.ToolClient, "get_local_agent_status", device)
    monkeypatch.setattr(update, "run_installer", install)
    monkeypatch.setattr(update, "subprocess", SimpleNamespace(run=binary, TimeoutExpired=subprocess.TimeoutExpired))
    yield r
    r.web_lock.release()


async def initialize_database(db_path, points):
    db = Database(str(db_path), recovery_points=points)
    await db.connect()
    await db.close()


@pytest.fixture
def database(rig):
    asyncio.run(initialize_database(rig.paths.db_path, rig.points))
    return rig


def test_manual_upgrade_from_060_applies_pending_migrations_before_doctor(tmp_path, monkeypatch):
    import sqlite3
    from apive.storage.database import CORE
    from apive.storage.schema.__main__ import write_files
    from apive.storage.schema.runner import prepare
    from apive.storage.schema.sqlite import SqliteDialect

    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("APIVE_NO_UPDATE_CHECK", "1")
    previous = replace(CORE, migrations=tuple(m for m in CORE.migrations if m.version <= 142), directory=tmp_path)
    assert write_files([previous]) == []
    path = resolve_paths().db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        prepare(SqliteDialect(connection), [previous], release="0.6.0")

    runner = CliRunner()
    before = runner.invoke(main.cli, ["doctor", "--json"])
    assert before.exit_code == 1
    assert json.loads(before.stdout)["sqlite_integrity"]["details"]["schema_state"] == "pending_migrations"
    initialized = runner.invoke(main.cli, ["init"])
    assert initialized.exit_code == 0, initialized.output
    after = runner.invoke(main.cli, ["doctor", "--json"])
    assert after.exit_code == 0, after.output
    assert json.loads(after.stdout)["sqlite_integrity"]["details"]["core_schema_version"] == CORE.head


def test_full_update_and_startup_migration_survival(database):
    import chromadb

    r = database
    client = chromadb.PersistentClient(path=str(r.paths.chroma_path))
    client.get_or_create_collection("documents").add(ids=["one"], embeddings=[[0.1, 0.2]])
    client.close()
    LocalDocumentStore(str(r.paths.docs_path)).store_normalized("source", "one", "Guide", "content")
    data = invoke("--yes")
    assert r.events == [
        "keyring",
        "stop daemon",
        "baseline",
        "stop web",
        "install",
        "version",
        "start web",
        "health",
        "start daemon",
        "report",
    ]
    assert data["services_stopped"] == ["daemon", "web"] and data["services_restarted"] == ["web", "daemon"]
    assert data["health_verified"] and data["status"] == "updated"
    assert r.streams == [False]
    assert data["installer_command"] == r.env.method.install_command(TARGET)
    assert data["backup_id"].startswith("pre-update-")
    r.web_lock.release()
    head = latest_schema_version()

    async def failing_migration():
        db = Database(str(r.paths.db_path), recovery_points=r.points)
        lock = r.points.lock(role="web")
        lock.acquire(exclusive=True)
        try:
            point = await db._pre_upgrade_recovery_point({"core": {head}})
            assert point.reason == recovery.PRE_UPGRADE
            raise RuntimeError("interrupted migration")
        finally:
            lock.release()

    with pytest.raises(RuntimeError, match="interrupted migration"):
        asyncio.run(failing_migration())
    backup = r.points.check_restore(data["backup_id"], readable_schema_version=head)
    assert backup.reason == recovery.PRE_UPDATE and backup.format == 2
    assert (backup.vectors_path / "chroma.sqlite3").is_file()
    assert next(backup.documents_path.rglob("*.md")).read_text() == "content"


def test_backup_verification_failure_releases_locks_restarts_without_pruning(database, monkeypatch):
    r = database
    lock = r.points.lock(role="update")
    lock.acquire(exclusive=True)
    try:
        older = {r.points.create(recovery.PRE_UPDATE).id for _ in range(4)}
    finally:
        lock.release()
    verify = recovery.RecoveryPoints.verify_point

    def damage(points, point_id, **kw):
        assert points.lock().probe().owner["role"] == "update"
        (points.get(point_id).path / "manifest.json").unlink()
        r.events.append("verify")
        return verify(points, point_id, **kw)

    monkeypatch.setattr(recovery.RecoveryPoints, "verify_point", damage)
    data = invoke("--yes", code=1)
    assert data["code"] == "backup_failed" and data["backup_id"] is None
    assert r.events[-3:] == ["verify", "start web", "start daemon"] and "install" not in r.events
    assert {p.name for p in r.points.directory.iterdir() if p.name.startswith("pre-update")} == older
    assert not r.points.lock().probe().locked_exclusively


def test_check_no_update_and_confirmation_are_read_only_except_release_cache(rig):
    result = CliRunner().invoke(main.cli, ["update", "--check"])
    assert result.exit_code == 0 and TARGET in result.output
    data = invoke("--check")
    assert data["status"] == "update_available" and data["target_version"] == TARGET
    assert data["latest_prerelease"] == PRE and data["backup_id"] is None
    assert invoke("--check", "--pre")["target_version"] == PRE
    assert invoke("--version", PRE, "--check")["channel"] == "prerelease"
    assert invoke(code=2)["code"] == "confirmation_required"
    assert invoke("--version", "bad", code=2)["code"] == "invalid_version"
    assert invoke("--version", "0.5.1", code=2)["code"] == "downgrade_refused"
    assert invoke("--version", "0.6.2", code=1)["code"] == "release_unavailable"
    for rig.current in (TARGET, "0.7.0a1"):
        assert invoke()["status"] == "up_to_date"
    assert not rig.events and list(rig.paths.root.iterdir()) == [rig.paths.cache_dir]


@pytest.mark.parametrize("explicit", [False, True])
def test_web_and_cli_share_custom_storage_from_toml(rig, monkeypatch, explicit):
    paths = rig.paths
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    config_path = paths.config_path
    if explicit:
        config_path = paths.config_dir / "shared.toml"
        monkeypatch.setenv("APIVE_CONFIG_PATH", str(config_path))
        rig.web.launch.environment["APIVE_CONFIG_PATH"] = str(config_path)
    config_path.write_text('[storage]\ndb_path = "custom.db"\nchroma_path = "index"\ndocs_path = "docs"\n')
    config = load_config()
    assert config.storage.db_path == str(paths.data_dir / "custom.db")
    assert config.storage.chroma_path == str(paths.data_dir / "index")
    assert config.storage.docs_path == str(paths.data_dir / "docs")
    rig.points = recovery.RecoveryPoints.for_config(config)
    rig.web_lock = rig.points.lock(role="web", url=ORIGIN)
    asyncio.run(initialize_database(config.storage.db_path, rig.points))
    data = invoke("--yes")
    assert data["status"] == "updated" and data["health_verified"]
    assert data["backup_id"] and not paths.db_path.exists()
    assert data["services_restarted"] == ["web", "daemon"]


@pytest.mark.parametrize("override", ["cli_db", "web_db", "web_config", "same_storage_other_config"])
def test_web_and_cli_must_share_effective_storage_and_config(rig, monkeypatch, override):
    paths = rig.paths
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.config_path.write_text('[storage]\ndb_path = "custom.db"\n')
    if override == "cli_db":
        monkeypatch.setenv("APIVE_STORAGE_DB_PATH", "other.db")
    elif override == "web_db":
        rig.web.launch.environment["APIVE_STORAGE_DB_PATH"] = "other.db"
    else:
        other = paths.config_dir / "other.toml"
        db = "custom.db" if override == "same_storage_other_config" else "other.db"
        other.write_text(f'[storage]\ndb_path = "{db}"\n')
        rig.web.launch.environment["APIVE_CONFIG_PATH"] = str(other)
    before = dict(os.environ)
    data = invoke("--yes", code=2)
    assert data["code"] == "path_mismatch" and not rig.events
    assert ("other.toml" if "config" in override else "other.db") in data["error"]
    assert dict(os.environ) == before


@pytest.mark.parametrize(
    "name,key",
    [
        ("web", "APIVE_STORAGE_DB_PATH"),
        ("web", "APIVE_STORAGE_CHROMA_PATH"),
        ("web", "APIVE_STORAGE_DOCS_PATH"),
        ("web", "APIVE_HOME"),
        ("web", "executable"),
        ("daemon", "APIVE_HOME"),
        ("daemon", "APIVE_LOCAL_AGENT_LOCK"),
        ("daemon", "APIVE_DAEMON_SERVICE_CONFIG"),
        ("daemon", "APIVE_LOCAL_AGENT_STATE"),
        ("daemon", "executable"),
    ],
)
def test_registration_mismatch_refused_before_stop(rig, name, key):
    manager = getattr(rig, name)
    if key == "executable":
        manager.launch = replace(manager.launch, executable="/other/apive")
    else:
        manager.launch.environment[key] = "/other"
    data = invoke("--yes", code=2)
    assert "/other" in data["error"] and "reinstall" in data["next_step"]
    assert not rig.events and not rig.paths.db_path.exists()


@pytest.mark.parametrize("failure", ["substring", "nonzero", "missing", "timeout"])
def test_unverified_binary_never_restarts(database, monkeypatch, failure):
    def binary(cmd, **kw):
        assert database.points.lock().probe().locked_exclusively
        if failure == "missing":
            raise FileNotFoundError("missing")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 10)
        return subprocess.CompletedProcess(cmd, int(failure == "nonzero"), f"apive, version {TARGET}0")

    monkeypatch.setattr(update.subprocess, "run", binary)
    data = invoke("--yes", code=1)
    assert data["code"] == "binary_verification_failed" and data["backup_id"]
    assert data["recovery_commands"][-3:] == ["apive --version", "apive web start", "apive daemon start"]
    assert data["services_restarted"] == [] and database.events[-1] == "install"
    assert not database.points.lock().probe().locked_exclusively and not database.paths.local_agent_lock_path.exists()


@pytest.mark.parametrize("standalone", [True, False])
def test_failed_daemon_recovery_respects_shared_binary(database, standalone):
    r = database
    r.daemon.fail = True
    if standalone:
        r.env = InstallEnvironment("pipx", "apive-collector", InstallMethod("pipx", "apive-collector"), r.exe)
    data = invoke("--yes", code=1)
    assert data["code"] == "daemon_restart_failed"
    commands = data["recovery_commands"]
    if standalone:
        assert commands == [
            "apive daemon logs",
            f"pipx install --force apive-collector=={CURRENT} && apive daemon restart",
        ]
    else:
        assert data["services_restarted"] == ["web"]
        assert commands == [
            "apive daemon logs",
            "apive daemon restart",
            "apive daemon stop",
            "apive web stop",
            update.shell_command(r.env.method.install_command(CURRENT)),
            f"apive restore {data['backup_id']}",
            "apive web start",
            "apive daemon start",
        ]
        assert "&& apive daemon restart" not in str(data)


def test_failed_local_web_does_not_restart_daemon_or_restore(database, monkeypatch):
    database.daemon.origin = "http://LOCALHOST:8765"

    def unhealthy(port, lock, **kw):
        assert kw == dict(timeout=30.0, expected_release=TARGET, require_database_ok=True)
        raise web_service.WebServiceError("unexpected release")

    monkeypatch.setattr(web_service, "_wait_for_health", unhealthy)
    data = invoke("--yes", code=1)
    assert data["code"] == "web_restart_failed" and "start daemon" not in database.events
    assert data["recovery_commands"][:3] == ["apive web logs", "apive web stop && apive doctor", "apive web stop"]
    assert data["recovery_commands"][-3:] == [
        f"apive restore {data['backup_id']}",
        "apive web start",
        "apive daemon start",
    ]
    assert database.web_lock.probe().owner["role"] == "web"


def test_windows_checks_lock_and_backs_up_even_when_exe_is_in_use(database, monkeypatch):
    r = database
    monkeypatch.setattr(update.sys, "platform", "win32")
    monkeypatch.setattr(update.DaemonServiceManager, "current", lambda: pytest.fail("native adapter"))
    monkeypatch.setattr(web_service.WebServiceManager, "current", lambda: pytest.fail("native adapter"))
    r.web_lock.acquire(exclusive=True)
    assert invoke("--yes", code=2)["code"] == "storage_busy"
    r.web_lock.release()

    def busy(method, version, *, prerelease=False, stream_output=False):
        assert r.points.lock().probe().owner["role"] == "update"
        raise InstallerError(
            "Stop Apive and use a fresh shell.",
            command=method.install_command(version),
            windows_in_use=True,
            stderr="WinError 32",
        )

    monkeypatch.setattr(update, "run_installer", busy)
    data = invoke("--yes", code=1)
    assert data["code"] == "installer_failed" and "WinError 32" in data["error"]
    assert "uv tool install" in data["next_step"] and data["services_stopped"] == []
    r.points.check_restore(data["backup_id"], readable_schema_version=latest_schema_version())


def test_collector_update_in_isolated_interpreter_without_server_dependencies(tmp_path):
    script = """
import sys
from pathlib import Path
from unittest.mock import patch
from subprocess import CompletedProcess
import httpx

class NoServer:
    def find_spec(self, fullname, *args):
        if fullname.split('.')[0] in {'aiosqlite', 'fastapi', 'chromadb'}:
            raise AssertionError(fullname)
sys.meta_path.insert(0, NoServer())
from apive.service import update
assert not any(m.startswith(('apive.storage.', 'apive.server.')) for m in sys.modules)
from apive.local_agent.upgrade import InstallEnvironment, InstallMethod
from apive.main import cli
from click.testing import CliRunner
method = InstallMethod("pipx", "apive-collector")
update.detect_install_environment = lambda: InstallEnvironment("pipx", method.package, method, Path("/tools/apive"))
update.installed_version = lambda: "0.6.0"
update.install_method = lambda *a, **kw: method
update.DaemonServiceManager.current = lambda: type("NoService", (), {"status": lambda self: {}})()
def get(request):
    assert request.url.path.endswith("/apive-collector/")
    return httpx.Response(200, json={"files":[{"filename":"apive-collector-0.6.1.tar.gz"}]})
from apive import update_check
update_check._index_client = lambda timeout: httpx.Client(transport=httpx.MockTransport(get), timeout=timeout)
update.shutil.which = lambda _: "/bin/pipx"
def install(installer, version, *, prerelease=False, stream_output=False):
    assert not stream_output
    assert installer == method and version == "0.6.1"
    return installer.install_command(version)
update.run_installer = install
with patch.object(update.subprocess, "run", return_value=CompletedProcess([], 0, "apive, version 0.6.1")):
    result = CliRunner().invoke(cli, ["update", "--yes", "--json"])
assert result.exit_code == 0, (result.output, result.exception)
print(result.stdout)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        env={**os.environ, "APIVE_HOME": str(tmp_path)},
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["package"] == "apive-collector" and data["status"] == "updated" and data["backup_id"] is None


@pytest.mark.parametrize("kind", ["daemon", "shared", "exclusive", "manifest", "schema", "interrupted", "config"])
def test_unmanaged_locks_and_unsafe_data_refused_before_changes(database, kind):
    r = database
    lock = None
    if kind == "daemon":
        r.daemon.state.clear()
        r.paths.local_agent_lock_path.write_text(json.dumps({"pid": os.getpid()}))
    elif kind in ("shared", "exclusive"):
        lock = r.points.lock(role="sync")
        lock.acquire(exclusive=kind == "exclusive")
    elif kind == "manifest":
        r.paths.manifest_path.write_text("{}")
    elif kind == "schema":
        r.paths.db_path.write_bytes(b"corrupt sqlite database")
    elif kind == "config":
        r.paths.config_path.write_text("[")
    else:
        r.points.directory.mkdir(exist_ok=True)
        r.points._restore_in_progress_path.write_text("{}")
    try:
        invoke("--yes", code=2)
    finally:
        if lock:
            lock.release()
    assert not r.events


def test_inactive_services_no_database_and_explicit_prerelease(rig):
    rig.web.state["loaded"] = False
    rig.daemon.state["state"] = "inactive"
    rig.target = PRE
    data = invoke("--yes", "--pre")
    assert rig.events == ["install", "version"] and data["backup_id"] is None
    assert "--prerelease=allow" in data["installer_command"]
    assert not rig.paths.db_path.exists()


def test_remote_daemon_unreachable_requires_live_lock_and_warns(rig, monkeypatch):
    rig.daemon.origin = "https://remote.example.com"
    rig.web.state.clear()
    start = rig.daemon.start

    def restart():
        start()
        rig.paths.local_agent_lock_path.write_text(json.dumps({"pid": os.getpid()}))

    monkeypatch.setattr(rig.daemon, "start", restart)
    monkeypatch.setattr(update.ToolClient, "get_local_agent_status", lambda _: {"error": update.API_UNAVAILABLE_ERROR})
    data = invoke("--yes")
    assert data["services_restarted"] == ["daemon"] and "remote" in data["warnings"][0]


@pytest.fixture
def failed_install(database, monkeypatch):
    def fail(method, version, *, prerelease=False, stream_output=False):
        database.events.append("install")
        raise InstallerError(
            "Install failed.", command=method.install_command(version), stderr="disk error", returncode=1
        )

    monkeypatch.setattr(update, "run_installer", fail)
    return database


def test_install_failure_verifies_previous_version_before_resuming_services(failed_install, monkeypatch):
    r = failed_install
    binary = update.subprocess.run

    def previous(cmd, **kw):
        proc = binary(cmd, **kw)
        proc.stdout = f"apive, version {CURRENT}\n"
        return proc

    monkeypatch.setattr(update.subprocess, "run", previous)
    data = invoke("--yes", code=1)
    assert data["code"] == "installer_failed" and "disk error" in data["error"] and data["backup_id"]
    assert not data["health_verified"] and not data["recovery_commands"]
    assert r.events[-4:] == ["install", "version", "start web", "start daemon"]
    assert data["services_restarted"] == ["web", "daemon"]


@pytest.mark.parametrize("failure", ["missing", "timeout", "nonzero", "wrong_version", "extra_output", "collector"])
def test_install_failure_leaves_unverified_services_stopped(failed_install, monkeypatch, failure):
    r = failed_install
    standalone = failure == "collector"
    if standalone:
        r.env = InstallEnvironment("pipx", "apive-collector", InstallMethod("pipx", "apive-collector"), r.exe)
    binary = update.subprocess.run

    def broken(cmd, **kw):
        proc = binary(cmd, **kw)
        if failure == "missing":
            raise FileNotFoundError("missing")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 10)
        if failure == "nonzero":
            proc.stdout = f"apive, version {CURRENT}"
            proc.returncode = 1
        if failure == "extra_output":
            proc.stdout = f"warning: apive, version {CURRENT}"
        return proc

    monkeypatch.setattr(update.subprocess, "run", broken)
    data = invoke("--yes", code=1)
    assert data["code"] == "installer_failed" and "disk error" in data["error"]
    assert f"Expected Apive {CURRENT}" in data["error"]
    if failure in ("missing", "timeout", "nonzero"):
        assert r.events[-1] == "install"
    else:
        assert r.events[-2:] == ["install", "version"]
    assert data["services_stopped"] == (["daemon"] if standalone else ["daemon", "web"])
    assert data["services_restarted"] == []
    assert not r.points.lock().probe().locked_exclusively and not r.paths.local_agent_lock_path.exists()
    reinstall = update.shell_command(r.env.method.install_command(CURRENT))
    assert data["next_step"] == reinstall
    commands = [reinstall, "apive --version"]
    if standalone:
        assert data["backup_id"] is None
    else:
        assert data["backup_id"]
        commands.extend([f"apive restore {data['backup_id']}", "apive web start"])
    assert data["recovery_commands"] == [*commands, "apive daemon start"]


def test_stop_timeout_restarts_only_stopped_service(rig, monkeypatch):
    def stuck():
        rig.events.append("stuck")

    monkeypatch.setattr(rig.daemon, "stop", stuck)
    times = iter([0, 6])
    monkeypatch.setattr(update, "time", SimpleNamespace(monotonic=lambda: next(times)))
    data = invoke("--yes", code=1)
    assert data["code"] == "stop_failed" and rig.events[-2:] == ["stuck", "start daemon"]


def test_duplicate_daemon_cannot_steal_incomplete_or_reclaimed_lock(tmp_path):
    path = tmp_path / "daemon.lock"
    path.touch()
    assert _acquire_local_agent_daemon_lock(path) is None
    path.write_text('{"pid": 0}')
    with closing(_acquire_local_agent_daemon_lock(path)):
        assert _acquire_local_agent_daemon_lock(path) is None
    assert not path.exists()


@pytest.mark.parametrize(
    "kind,hint",
    [
        ("docker", "git fetch origin --tags && git checkout apive-v0.6.1 && docker compose up -d"),
        ("editable_checkout", "git pull && uv sync"),
        ("uvx_cache", "uv tool install --python 3.12 apive"),
        ("unknown", "manually"),
    ],
)
def test_unsupported_install_has_actionable_guidance(rig, kind, hint):
    rig.env = InstallEnvironment(kind, "apive")
    assert hint in invoke("--version", TARGET, code=2)["next_step"]
    assert not rig.events


def test_missing_installer_and_offline_explicit_check(rig, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(update.shutil, "which", lambda _: None)
        assert invoke("--check", code=2)["code"] == "missing_installer"
    monkeypatch.setattr(update_check.time, "sleep", lambda delay: None)
    rig.index = Mock(side_effect=httpx.ConnectError("offline"))
    assert invoke("--check", code=1)["code"] == "release_check_failed"
    assert not rig.events


def test_interactive_hint_is_dim_and_detached_once_per_backoff(rig, monkeypatch):
    from apive.local_agent import upgrade

    monkeypatch.setattr(upgrade, "detect_install_environment", lambda: rig.env)
    monkeypatch.setattr(main, "installed_version", lambda: CURRENT)
    monkeypatch.setattr(main.log_console, "print", output := Mock())
    monkeypatch.setattr(subprocess, "Popen", spawn := Mock())
    monkeypatch.setattr(sys, "argv", ["apive", "paths"])
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    for key in ("PYTEST_CURRENT_TEST", "CI", "APIVE_NO_UPDATE_CHECK"):
        monkeypatch.delenv(key, raising=False)
    stale = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    cache = update_check.ReleaseCache("apive", stale, TARGET, PRE)
    atomic_write(rig.paths.cache_dir / "update-check-apive.json", json.dumps(asdict(cache)).encode())
    for name in ("update", "upgrade", "mcp", "daemon", "web", "api", "uninstall", "eval"):
        main._maybe_emit_update_hint(name)
    for key in ("PYTEST_CURRENT_TEST", "CI", "APIVE_NO_UPDATE_CHECK"):
        monkeypatch.setenv(key, "1")
        main._maybe_emit_update_hint("paths")
        monkeypatch.delenv(key)
    sys.argv.append("--json")
    main._maybe_emit_update_hint("paths")
    sys.argv.pop()
    with monkeypatch.context() as patch:
        patch.setattr(sys.stdout, "isatty", lambda: False)
        main._maybe_emit_update_hint("paths")
    for kind in ("docker", "unknown", "editable_checkout", "uvx_cache"):
        with monkeypatch.context() as patch:
            patch.setattr(upgrade, "detect_install_environment", lambda: InstallEnvironment(kind, "apive"))
            main._maybe_emit_update_hint("paths")
    output.assert_not_called()
    spawn.assert_not_called()
    main._maybe_emit_update_hint("paths")
    output.assert_called_once_with(
        "Update available: apive 0.6.0 -> 0.6.1. Run `apive update` to upgrade.", style="dim", soft_wrap=True
    )
    main._maybe_emit_update_hint("paths")
    spawn.assert_called_once()
    assert spawn.call_args.args[0] == [
        sys.executable,
        "-I",
        "-m",
        "apive.update_check",
        "--refresh",
        "--package",
        "apive",
    ]
    assert all(spawn.call_args.kwargs[k] == subprocess.DEVNULL for k in ("stdin", "stdout", "stderr"))


def test_human_update_shows_ordered_progress(database):
    result = CliRunner().invoke(main.cli, ["update", "--yes"])
    assert result.exit_code == 0, result.output
    assert database.streams == [True]
    assert [line for line in result.stderr.splitlines() if line.endswith("…")] == [
        "Checking for updates…",
        "Stopping daemon service…",
        "Stopping web service…",
        "Creating and verifying recovery point…",
        f"Installing apive[browser]=={TARGET} with uv…",
        f"Verifying apive {TARGET}…",
        "Restarting web service…",
        "Restarting daemon service…",
    ]
    assert "Updated" in result.stdout


@pytest.mark.parametrize("method, setting", [("uv", "UV_DEFAULT_INDEX"), ("pipx", "PIP_INDEX_URL")])
@pytest.mark.parametrize("failure", ["timeout", "status", "tls"])
def test_index_failures_are_actionable_without_secrets(rig, monkeypatch, method, setting, failure):
    rig.env = replace(
        rig.env, kind="pipx" if method == "pipx" else "uv_tool", method=replace(rig.env.method, name=method)
    )
    monkeypatch.setenv(setting, "https://private:password@mirror.example/simple?token=secret")
    monkeypatch.setattr(update_check.time, "sleep", lambda delay: None)

    def get(request):
        url = str(request.url)
        if failure == "status":
            return httpx.Response(403, request=httpx.Request("GET", url))
        if failure == "tls":
            raise OSError(f"TLS handshake failed at {url}")
        raise httpx.ConnectTimeout(f"timeout at {url}")

    rig.index = get
    error = invoke("--check", code=1)["error"]
    assert "https://mirror.example/simple" in error
    assert all(word not in error for word in ("private", "password", "token", "secret"))
    if failure == "status":
        assert "403" in error
    else:
        assert all(word in error for word in (setting, "APIVE_PYPI_INDEX_URL", "HTTPS_PROXY"))
    assert not rig.events


@pytest.mark.parametrize("during_stop", [True, False])
def test_interruption_names_services_and_releases_locks(rig, monkeypatch, during_stop):
    if during_stop:
        stop = rig.daemon.stop

        def interrupted_stop():
            stop()
            raise KeyboardInterrupt

        monkeypatch.setattr(rig.daemon, "stop", interrupted_stop)
    else:
        monkeypatch.setattr(update, "run_installer", Mock(side_effect=KeyboardInterrupt))
    messages = []
    with pytest.raises(KeyboardInterrupt):
        update.run_update(load_config(), yes=True, progress=messages.append)
    assert "apive --version" in messages[-1] and "apive daemon start" in messages[-1]
    assert ("apive web start" in messages[-1]) is not during_stop
    assert not rig.paths.local_agent_lock_path.exists()
    assert not rig.points.lock().probe().locked_exclusively
    assert not any(event.startswith("start") for event in rig.events)


def test_invalid_proxy_configuration_is_not_echoed(rig, monkeypatch):
    def invalid_proxy(timeout):
        raise ValueError("Unknown scheme for proxy URL 'bad://user:password@host?secret=value'")

    monkeypatch.setattr(update_check, "_index_client", invalid_proxy)
    data = invoke("--check", code=1)
    assert data["code"] == "release_check_failed" and "HTTPS_PROXY" in data["error"]
    assert all(word not in data["error"] for word in ("user", "password", "secret"))


@pytest.mark.parametrize("stage", ["environment", "cli", "exception"])
def test_verification_failures_redact_index_and_proxy_secrets(rig, monkeypatch, stage):
    monkeypatch.setenv("HTTPS_PROXY", "https://proxyuser:proxypass@proxy.example?key=PROXY_SECRET")
    monkeypatch.setenv("PIP_INDEX_URL", "https://SECRET_TOKEN@index.example/simple")
    monkeypatch.setenv("ALL_PROXY", "https://Environment:pass%3Fword@proxy.example")
    diagnostic = (
        "SECRET_TOKEN pass?word https://alice:password@index.example/simple?key=CANARY /simple?token=TOKEN proxyuser proxypass PROXY_SECRET"
    )

    def probe(cmd, *, timeout, capture_output, text, encoding, errors):
        assert encoding == "utf-8" and errors == "replace"
        if stage == "exception":
            raise OSError(diagnostic)
        if stage == "cli" and cmd[1] == "-I":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 1, diagnostic, diagnostic)

    monkeypatch.setattr(update.subprocess, "run", probe)
    data = invoke("--yes", code=1)
    assert data["code"] == "binary_verification_failed" and "index.example/simple" in data["error"]
    if stage == "environment":
        assert "Environment check failed." in data["error"]
    for secret in ("alice", "pass", "word", "CANARY", "TOKEN", "proxyuser", "PROXY_SECRET"):
        assert secret not in json.dumps(data)


def test_broken_verification_progress_does_not_block_restart(rig):
    calls = []

    def report(message):
        calls.append(message)
        if message.startswith("Verifying"):
            raise BrokenPipeError

    result = update.run_update(load_config(), yes=True, progress=report)
    assert result.exit_code == 0 and result.restarted == ["web", "daemon"]
    assert calls[-1].startswith("Verifying") and "version" in rig.events


def test_broken_stderr_keeps_draining_installer_and_restarts(rig, monkeypatch):
    from apive.local_agent import upgrade

    writes = []

    class ClosedStream:
        def write(self, text):
            writes.append(text)
            raise BrokenPipeError

    def command(self, version, *, prerelease=False):
        return [sys.executable, "-c", "for i in range(4096): print('downloading' * 16)"]

    monkeypatch.setattr(InstallMethod, "install_command", command)
    monkeypatch.setattr(update, "run_installer", upgrade.run_installer)
    monkeypatch.setattr(upgrade, "sys", SimpleNamespace(stderr=ClosedStream(), platform=sys.platform))
    result = update.run_update(load_config(), yes=True, stream_installer=True)
    assert result.exit_code == 0, result.as_dict()
    assert len(writes) == 1 and "version" in rig.events and result.restarted == ["web", "daemon"]


def test_pipx_uv_backend_selects_uv_index_and_network_advice(rig, monkeypatch):
    rig.env = replace(rig.env, kind="pipx", method=replace(rig.env.method, name="pipx", backend="uv"))
    assert invoke("--check")["installer_command"][0] == "pipx"
    rig.index = Mock(side_effect=OSError("offline"))
    error = invoke("--check", code=1)["error"]
    assert "https://uv.example/simple/" in error and "UV_DEFAULT_INDEX" in error


@pytest.mark.parametrize(
    "args, expected", [(["-v", "update", "--check"], "DEBUG"), (["update", "--check", "--json"], "ERROR")]
)
def test_update_logging_mode(rig, monkeypatch, args, expected):
    import logging

    levels = []
    get = rig.index

    def observe(request):
        levels.append(logging.getLevelName(logging.getLogger().getEffectiveLevel()))
        assert not logging.getLogger("httpcore").isEnabledFor(logging.DEBUG)
        return get(request)

    rig.index = observe
    result = CliRunner().invoke(main.cli, args)
    assert result.exit_code == 0 and levels == [expected]


def test_closed_streams_allow_install_verification_and_restart(rig, monkeypatch):
    from io import StringIO
    from apive.local_agent import upgrade

    closed = StringIO()
    closed.close()
    calls = []

    def report(message):
        calls.append(message)
        if message.startswith("Verifying"):
            closed.write(message)

    def command(self, version, *, prerelease=False):
        return [sys.executable, "-c", "for i in range(4096): print('downloading' * 16)"]

    monkeypatch.setattr(InstallMethod, "install_command", command)
    monkeypatch.setattr(update, "run_installer", upgrade.run_installer)
    monkeypatch.setattr(upgrade, "sys", SimpleNamespace(stderr=closed, platform=sys.platform))
    result = update.run_update(load_config(), yes=True, progress=report, stream_installer=True)
    assert result.exit_code == 0 and result.restarted == ["web", "daemon"]
    assert calls[-1].startswith("Verifying") and "version" in rig.events


def test_verification_timeout_keeps_executable_and_recovery_commands(rig, monkeypatch):
    monkeypatch.setenv("PIP_INDEX_URL", "https://apive@mirror.example/simple")
    real_probe = update.subprocess.run

    def run(cmd, *, timeout, capture_output, text, encoding, errors):
        if cmd[1] == "--version":
            raise subprocess.TimeoutExpired(cmd, timeout)
        return real_probe(cmd, timeout=timeout, capture_output=capture_output, text=text, encoding=encoding, errors=errors)

    monkeypatch.setattr(update.subprocess, "run", run)
    data = invoke("--yes", code=1)
    assert f"{rig.exe} timed out after 45 seconds" in data["error"]
    assert "apive --version" in data["recovery_commands"]


def test_verification_masks_short_wrapped_password_and_preserves_commands(rig, monkeypatch):
    monkeypatch.setenv("PIP_INDEX_URL", "https://apive:abc@mirror.example/simple")

    def probe(cmd, *, timeout, capture_output, text, encoding, errors):
        return subprocess.CompletedProcess(cmd, 1, "", "auth failed for a↪\n bc\nProxy-Authorization: Basic abc")

    monkeypatch.setattr(update.subprocess, "run", probe)
    data = invoke("--yes", code=1)
    assert "auth failed for ***" in data["error"] and "abc" not in data["error"]
    assert "apive --version" in data["recovery_commands"]


def test_verification_json_redacts_decorated_credentials(rig, monkeypatch):
    monkeypatch.setenv("PIP_INDEX_URL", "https://p:CANARYPASSWORD@mirror/simple?key=CANARY%2FPASSWORD")
    monkeypatch.setenv("OUTPUT", (
        "https://***:CANARY\n  │ PASSWORD@mirror/simple\n"
        "ANSI CAN\x1b[31mARY\x1b[0m\n╰─ PASSWORD\n"
        "blank CANARY\n\n> PASSWORD\nhex CANARY%2fPASSWORD\npassword p\n"
        "interrupted CANARY\nunrelated line\n"
    ))

    def probe(cmd, *, timeout, capture_output, text, encoding, errors):
        return subprocess.run(
            [sys.executable, "-c", "import os,sys; sys.stderr.write(os.environ['OUTPUT']); sys.exit(1)"],
            timeout=timeout, capture_output=capture_output, text=text, encoding=encoding, errors=errors,
        )

    monkeypatch.setattr(update.subprocess, "run", probe)
    result = invoke("--yes", code=1)
    assert result["code"] == "binary_verification_failed"
    assert "password ***" in result["error"] and "unrelated line" in result["error"]
    for value in ("CANARY", "PASSWORD", "password p", "\x1b"):
        assert value not in result["error"]


@pytest.mark.parametrize(
    "password,diagnostic",
    [
        ("CANARYPASSWORD", "password CA\n  ╰─▶ NARYPASSWORD"),
        ("CA%7CNARYPASSWORD", "password CA\n|NARYPASSWORD"),
        ("CANARYPASSWORD", "x" * 8192 + "C\nANARYPASSWORD"),
        ("%7CCANARYPASSWORD", "password |\nCANARYPASSWORD"),
        ("CA%7C%7CNARYPASSWORD", "password CA|\n  |NARYPASSWORD"),
        ("CANARYPASSWORD", "x" * 8192 + "C\x1b[38;2;255;255;255m\nANARYPASSWORD"),
    ],
    ids=["tree", "literal-pipe", "oversized", "leading-pipe", "two-pipes", "oversized-color"],
)
def test_update_json_masks_verification_continuations(rig, monkeypatch, password, diagnostic):
    monkeypatch.setenv("PIP_INDEX_URL", f"https://user:{password}@mirror/simple")
    monkeypatch.setenv("OUTPUT", diagnostic + " denied\n")

    def probe(cmd, *, timeout, capture_output, text, encoding, errors):
        return subprocess.run(
            [sys.executable, "-c", "import os,sys; sys.stderr.write(os.environ['OUTPUT']); sys.exit(1)"],
            timeout=timeout, capture_output=capture_output, text=text, encoding=encoding, errors=errors,
        )

    monkeypatch.setattr(update.subprocess, "run", probe)
    result = invoke("--yes", code=1)
    assert result["code"] == "binary_verification_failed"
    assert "*** denied" in result["error"]
    assert "CA" not in result["error"] and "NARY" not in result["error"] and "|" not in result["error"]
