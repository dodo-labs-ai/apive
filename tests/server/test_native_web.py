"""Native UI routes, local-only startup and isolated service registrations."""

import json
import os
import plistlib
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

import apive.main as main
from apive.config import AppConfig
from apive.local_agent.service import DaemonLaunchSpec, service_adapter
from apive.paths import resolve_paths
from apive.server import web_service, web_ui
from apive.server.admin_api import create_admin_app
from apive.server.web_service import WebServiceManager, WebServiceError
from apive.service import commands
from apive.service.user_service import native_adapter
from apive.storage.recovery_points import RecoveryPoints
from tests.local_agent.test_daemon_service import FakeLaunchctl, FakeSystemctl


@pytest.fixture
def assets(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("APIVE_SERVICE_NAMESPACE", "native-test")
    for name in ("APIVE_SECRET_KEY", "APIVE_SECRET_KEY_FILE", "APIVE_SECRET_KEY_STORAGE", "APIVE_ADMIN_API_PORT"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("Admin")
    (root / "assets/main-abc.js").write_text("const bundled = true")
    return root


def test_serve_ui_preserves_api_discovery_and_prevents_filesystem_escape(assets):
    (assets.parent / "outside.txt").write_text("hidden")
    (assets / "exposed").symlink_to(assets.parent / "outside.txt")
    config = AppConfig()
    app = create_admin_app(config=config, serve_ui=True, ui_assets_dir=assets)
    client = TestClient(app)
    for path in ("/", "/index.html", "/sources/123", "/assets/unknown"):
        response = client.get(path)
        assert response.text == "Admin" and response.headers["Cache-Control"] == "no-cache"
        assert client.head(path).content == b""
    response = client.get("/assets/main-abc.js")
    assert "bundled" in response.text
    assert "immutable" in response.headers["Cache-Control"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    for path in ("/api", "/api/unknown", "/.well-known/unknown", "/exposed", "/%2e%2e/outside.txt", "/%00"):
        response = client.get(path)
        assert response.status_code == 404, path
        assert response.headers["Content-Type"] == "application/json"
        assert "hidden" not in response.text
    assert client.get("/.well-known/apive").status_code == 200
    api_only = TestClient(create_admin_app(config=config))
    assert api_only.get("/sources/123").status_code == 404


def test_asset_resolution_prioritizes_override_then_package_and_explains_missing_build(assets, monkeypatch):
    package = assets.parent / "src" / "apive"
    monkeypatch.setattr(web_ui.resources, "files", lambda name: package)
    monkeypatch.setattr(web_ui, "__file__", str(package / "server" / "web_ui.py"))
    with pytest.raises(web_ui.WebAssetsUnavailableError, match="npm ci.*apive api"):
        web_ui.resolve_web_assets_dir()
    checkout = assets.parent / "admin" / "dist"
    checkout.mkdir(parents=True)
    (checkout / "index.html").touch()
    assert web_ui.resolve_web_assets_dir() == checkout
    bundle = package / "web_assets"
    bundle.mkdir(parents=True)
    (bundle / "index.html").touch()
    assert web_ui.resolve_web_assets_dir() == bundle
    assert web_ui.resolve_web_assets_dir(assets) == assets


@pytest.mark.parametrize("host", ["::1", "0.0.0.0", "192.0.2.1", "remote.example"])
def test_web_never_exposes_a_non_ipv4_loopback_address(assets, host):
    for suffix in ([], ["install"]):
        result = CliRunner().invoke(main.cli, ["web", "--host", host, *suffix])
        assert result.exit_code == 2 and "Invalid value" in result.output


def test_web_normalizes_localhost_and_uses_one_worker_and_opt_in_browser(assets, monkeypatch):
    calls = []
    opened = []
    monkeypatch.setattr(commands, "resolve_web_assets_dir", lambda: assets)
    monkeypatch.setattr(commands.webbrowser, "open", opened.append)
    monkeypatch.setattr(
        "uvicorn.run", lambda app, **kwargs: calls.append((kwargs, os.getenv("APIVE_SECRET_KEY_STORAGE")))
    )
    monkeypatch.setenv("APIVE_ADMIN_API_PORT", "9007")
    monkeypatch.setenv("APIVE_HOST", "0.0.0.0")
    result = CliRunner().invoke(main.cli, ["web", "--host", "localhost"])
    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:9007" in result.stderr
    assert "Data root" in result.stderr and "Apive " in result.stderr
    assert calls == [({"host": "127.0.0.1", "port": 9007, "workers": 1}, "keyring")]
    assert not opened
    result = CliRunner().invoke(main.cli, ["web", "--open", "--safe-mode", "--port", "8765"])
    assert result.exit_code == 0, result.output
    assert "safe-mode" in result.stderr and calls[-1][1] is None
    assert opened == ["http://127.0.0.1:8765"]
    assert not resolve_paths().secrets_dir.exists()


@pytest.fixture(params=["darwin", "linux"])
def native_services(assets, monkeypatch, request):
    platform = request.param
    runner = FakeLaunchctl() if platform == "darwin" else FakeSystemctl()
    monkeypatch.setattr(web_service, "resolve_web_assets_dir", lambda: assets)
    monkeypatch.setattr(web_service, "_wait_for_health", lambda port, lock: None)
    monkeypatch.setattr(
        web_service,
        "native_adapter",
        lambda definition: native_adapter(definition, platform_name=platform, uid=501, runner=runner),
    )
    return platform, runner


def test_web_and_daemon_use_distinct_units_and_the_same_nonsecret_paths(native_services, monkeypatch):
    platform, runner = native_services
    paths = resolve_paths()
    for name in ("APIVE_API_TOKEN", "APIVE_SECRET_KEY", "APIVE_EMBEDDING_API_KEY"):
        monkeypatch.setenv(name, "sensitive")
    monkeypatch.setenv("APIVE_SECRET_KEY_FILE", str(paths.root / "master key"))
    monkeypatch.setenv("APIVE_SECRET_KEY_STORAGE", "file")
    monkeypatch.setenv("APIVE_STORAGE_DB_PATH", "rel/db")
    monkeypatch.setenv("APIVE_CONFIG_PATH", str(paths.root / "custom config.toml"))
    monkeypatch.setenv("APIVE_LOCAL_AGENT_STATE", str(paths.root / "agent status"))
    executable = "/opt/tools/apive"
    web = WebServiceManager.current()
    web.install(executable=executable, config=AppConfig(), port=8989)
    assert web.status()["running"]
    assert json.loads(web.path.read_text()) == {
        "version": 1,
        "host": "127.0.0.1",
        "port": 8989,
        "data_root": str(paths.data_dir),
    }
    assert web.path.stat().st_mode & 0o777 == 0o600
    daemon = service_adapter(home=Path.home(), uid=501, platform_name=platform, runner=runner)
    assert not daemon.unit_path.exists()
    daemon.apply(DaemonLaunchSpec.for_executable(executable))
    for name, unit in (("web", web.adapter.unit_path), ("local-daemon", daemon.unit_path)):
        assert unit.is_file() and "sensitive" not in unit.read_text()
        if platform == "darwin":
            assert unit.name == f"com.apive.native-test.{name}.plist"
            data = plistlib.loads(unit.read_bytes())
            env = data["EnvironmentVariables"]
            if name == "web":
                assert data["ProgramArguments"] == [executable, "web", "--host", "127.0.0.1", "--port", "8989"]
                for key in ("StandardOutPath", "StandardErrorPath"):
                    assert Path(data[key]).stat().st_mode & 0o777 == 0o600
        else:
            assert unit.name == f"apive-native-test-{name}.service"
            lines = unit.read_text().splitlines()
            env = dict(line[13:-1].split("=", 1) for line in lines if line.startswith("Environment="))
            if name == "web":
                assert 'ExecStart="/opt/tools/apive" "web" "--host" "127.0.0.1" "--port" "8989"' in lines
        assert env["APIVE_HOME"] == str(paths.data_dir)
        assert env["APIVE_SECRET_KEY_STORAGE"] == "file"
        assert env["APIVE_SECRET_KEY_FILE"] == str(paths.root / "master key")
        assert env["APIVE_LOCAL_AGENT_STATE"] == str(paths.root / "agent status")
        assert env["APIVE_STORAGE_DB_PATH"] == str(paths.root / "rel/db")
        assert env["APIVE_CONFIG_PATH"] == str(paths.root / "custom config.toml")
        assert env["APIVE_SERVICE_NAMESPACE"] == "native-test"
    web.unregister()
    assert not web.installed() and web.path.exists() and daemon.unit_path.exists()


def test_web_install_persists_update_check_opt_out(native_services, monkeypatch):
    monkeypatch.setenv("APIVE_NO_UPDATE_CHECK", "1")
    web = WebServiceManager.current()
    web.install(executable="/opt/tools/apive", config=AppConfig(), port=8765)
    monkeypatch.delenv("APIVE_NO_UPDATE_CHECK")
    assert web.adapter.registered_launch().environment["APIVE_NO_UPDATE_CHECK"] == "1"


def test_web_service_health_failure_restores_previous_unit_and_metadata_and_rejects_foreground(assets, monkeypatch):
    runner = FakeLaunchctl()
    monkeypatch.setattr(web_service, "resolve_web_assets_dir", lambda: assets)
    monkeypatch.setattr(
        web_service,
        "native_adapter",
        lambda definition: native_adapter(definition, platform_name="darwin", uid=501, runner=runner),
    )
    web_wait = web_service._wait_for_health
    monkeypatch.setattr(web_service, "_wait_for_health", lambda port, lock: web_wait(port, lock, timeout=0))
    web = WebServiceManager.current()
    web.adapter.unit_path.parent.mkdir(parents=True)
    web.adapter.unit_path.write_text("previous plist")
    web.path.parent.mkdir(parents=True)
    web.path.write_text("previous settings")
    config = AppConfig()
    lock = RecoveryPoints.for_config(config).lock(role="web")
    lock.acquire(exclusive=True)
    try:
        with pytest.raises(WebServiceError, match="Stop"):
            web.install(executable="/opt/apive", config=config, port=8765)
    finally:
        lock.release()
    with pytest.raises(WebServiceError, match="healthy"):
        web.install(executable="/opt/apive", config=config, port=8765)
    assert web.adapter.unit_path.read_text() == "previous plist"
    assert web.path.read_text() == "previous settings"


def test_service_namespace_and_platform_are_checked(assets, monkeypatch):
    monkeypatch.setenv("APIVE_SERVICE_NAMESPACE", "../outside")
    with pytest.raises(WebServiceError, match="APIVE_SERVICE_NAMESPACE"):
        WebServiceManager.current()
    monkeypatch.setenv("APIVE_SERVICE_NAMESPACE", "")
    monkeypatch.setattr("sys.platform", "win32")
    with pytest.raises(WebServiceError, match="macOS.*Linux"):
        WebServiceManager.current()


def test_web_health_checks_only_the_server_holding_the_installation_lock(assets, monkeypatch):
    import httpx

    calls = []
    lock = RecoveryPoints.for_config(AppConfig()).lock(role="web", url="http://127.0.0.1:8989")

    def get(client, url, timeout):
        calls.append(url)
        if len(calls) == 2:
            lock.acquire(exclusive=True)
        return httpx.Response(200)

    monkeypatch.setattr(httpx.Client, "get", get)
    try:
        web_service._wait_for_health(8989, lock, timeout=3)
    finally:
        lock.release()
    assert calls == ["http://127.0.0.1:8989/api/v1/health"] * 2


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_registered_launch_round_trip_and_malformed_registration(assets, monkeypatch, platform):
    from apive.service.user_service import RegisteredLaunch, UserLaunchSpec
    runner = FakeLaunchctl() if platform == "darwin" else FakeSystemctl()
    adapter = service_adapter(home=Path.home(), uid=501, platform_name=platform, runner=runner)
    assert adapter.registered_launch() is None
    special = r'/opt/space and "quotes"/%$\double$$%%=x'
    monkeypatch.setenv("APIVE_STORAGE_DB_PATH", special)
    launch = UserLaunchSpec.for_executable(special + "/apive", arguments=("web", special, "--port", "8765"))
    adapter.apply(launch)
    registered = adapter.registered_launch()
    assert registered == RegisteredLaunch(launch.executable, launch.arguments, launch.environment)
    monkeypatch.setenv("APIVE_STORAGE_DB_PATH", "/different")
    assert resolve_paths(env=registered.environment).db_path == Path(special)
    adapter.unit_path.write_text('[Service]\nExecStart="unterminated')
    with pytest.raises(WebServiceError):
        adapter.registered_launch()


@pytest.mark.parametrize("release, database", [("0.6.0", "ok"), ("0.7.0", "failed"), ("0.7.0", "ok")])
def test_update_health_requires_expected_release_and_database(assets, monkeypatch, release, database):
    import httpx
    from types import SimpleNamespace
    owner = {"url": "http://127.0.0.1:8765", "role": "web", "release": release}
    lock = SimpleNamespace(probe=lambda: SimpleNamespace(locked_exclusively=True, owner=owner))
    monkeypatch.setattr(httpx.Client, "get", lambda *a, **kw: httpx.Response(200, json={"database":{"status": database}}))
    times = iter([0, 0.1, 2])
    monkeypatch.setattr(web_service, "time", SimpleNamespace(monotonic=lambda: next(times), sleep=lambda _: None))
    def wait():
        return web_service._wait_for_health(8765, lock, timeout=1, expected_release="0.7.0", require_database_ok=True)
    if release == "0.7.0" and database == "ok":
        assert wait()["database"]["status"] == "ok"
    else:
        with pytest.raises(WebServiceError, match="0.7.0.*0.6.0" if release == "0.6.0" else "healthy"):
            wait()
