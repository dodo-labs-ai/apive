"""``apive upgrade``: install exactly the server's Apive version the way it was installed (ADR 0058)."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import apive.main as main
from apive.local_agent import device_identity
from apive.local_agent.upgrade import InstallMethod, UnknownInstallMethod, install_method
from apive.release import installed_version
from tests.local_agent.test_daemon_service import FakeServiceManager

SERVER_VERSION = "9.9.9b1"


def _pipx_installation(root):
    venv = root / "pipx" / "venvs" / "apive"
    (venv / "bin").mkdir(parents=True)
    (venv / "pipx_metadata.json").write_text('{"main_package": {"package_or_url": "apive"}}', encoding="utf-8")
    (venv / "bin" / "apive").write_text("#!/bin/sh\n", encoding="utf-8")
    (root / "bin").mkdir()
    (root / "bin" / "apive").symlink_to(venv / "bin" / "apive")
    return root / "bin" / "apive"


def test_the_install_method_is_read_from_where_the_executable_lives(tmp_path) -> None:
    executable = _pipx_installation(tmp_path)
    checkout = tmp_path / "checkout" / ".venv" / "bin" / "apive"
    checkout.parent.mkdir(parents=True)
    checkout.write_text("#!/bin/sh\n", encoding="utf-8")

    method = install_method(executable)

    assert method == InstallMethod(name="pipx", package="apive")
    assert method.install_command(SERVER_VERSION) == ["pipx", "install", "--force", "--pip-args=--pre", f"apive=={SERVER_VERSION}"]
    with pytest.raises(UnknownInstallMethod):
        install_method(checkout)


class _Server:
    """The server the daemon serves: it names its version, and the device's report once the daemon restarts."""

    version = SERVER_VERSION
    reported_version = SERVER_VERSION
    restarted = False

    def __init__(self, *, target, api_token):
        pass

    def get_local_agent_status(self):
        devices = []
        if type(self).restarted:
            device = device_identity.DeviceIdentityStore(device_identity.device_identity_path()).ensure()
            devices = [
                {
                    "device_id": device.device_id,
                    "name": device.name,
                    "version": type(self).reported_version,
                    "status": "online",
                    "last_seen_at": "2026-11-26T09:00:00+00:00",
                }
            ]
        return {
            "status": "online",
            "devices": devices,
            "sources": [],
            "server": {"version": type(self).version, "acquisition_contracts": {}},
        }


@pytest.fixture
def upgrade(monkeypatch, tmp_path):
    monkeypatch.setattr("apive.local_agent.upgrade.is_docker_container", lambda: False)
    manager = FakeServiceManager()
    replace = manager.replace

    def restart(**kwargs):
        _Server.restarted = True
        return replace(**kwargs)

    manager.replace = restart
    installs: list[list[str]] = []
    _Server.version, _Server.reported_version, _Server.restarted = SERVER_VERSION, SERVER_VERSION, False
    monkeypatch.setattr(main, "_daemon_service_manager", lambda: manager)
    monkeypatch.setattr(main, "ToolClient", _Server)
    monkeypatch.setattr(main, "_current_cli_executable", lambda: str(_pipx_installation(tmp_path)))
    monkeypatch.setattr(
        main.subprocess,
        "run",
        lambda command, check=False, capture_output=False, text=False: installs.append(command) or subprocess.CompletedProcess(command, 0),
    )

    def run():
        return CliRunner().invoke(main.cli, ["upgrade"], env={"APIVE_CLI_CONFIG": str(tmp_path / "cli.toml")})

    return run, manager, installs


def test_upgrade_installs_the_servers_version_and_restarts_the_daemon_through_its_replacement(upgrade) -> None:
    run, manager, installs = upgrade

    result = run()

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "ok": True,
        "version": SERVER_VERSION,
        "upgraded": True,
        "install_method": "pipx",
    }
    assert installs == [["pipx", "install", "--force", "--pip-args=--pre", f"apive=={SERVER_VERSION}"]]
    assert manager.installs[0]["api_url"] == "https://stored.example"
    assert manager.replacements[0].committed is True


def test_upgrade_waits_past_a_heartbeat_sent_during_installation(upgrade, monkeypatch) -> None:
    run, manager, installs = upgrade
    status = _Server.get_local_agent_status
    heartbeats = iter([
        (installed_version(), "2026-11-26T09:00:00+00:00"),
        (installed_version(), "2026-11-26T09:00:20+00:00"),
        (SERVER_VERSION, "2026-11-26T09:00:40+00:00"),
    ])

    def report(server):
        response = status(server)
        version, timestamp = next(heartbeats)
        device = device_identity.DeviceIdentityStore(device_identity.device_identity_path()).ensure()
        response["devices"] = [
            {"device_id": device.device_id, "status": "online", "version": version, "last_seen_at": timestamp}
        ]
        return response

    monkeypatch.setattr(_Server, "get_local_agent_status", report)
    monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))

    result = run()

    assert result.exit_code == 0, result.output
    assert manager.replacements[0].committed is True
    assert len(installs) == 1


def test_upgrade_does_nothing_on_a_device_that_runs_the_servers_version(upgrade) -> None:
    run, manager, installs = upgrade
    _Server.version = installed_version()

    result = run()

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["upgraded"] is False
    assert installs == [] and manager.replacements == []


def test_upgrade_restores_the_service_when_the_daemon_does_not_report_the_new_version(upgrade, monkeypatch) -> None:
    run, manager, installs = upgrade
    _Server.reported_version = "0.0.1"
    clock = iter([0, 36])
    monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: next(clock)))

    result = run()

    assert result.exit_code == 1
    assert f"did not report Apive {SERVER_VERSION}" in result.output
    assert f"Apive {installed_version()} was installed again" in result.output
    assert installs == [
        ["pipx", "install", "--force", "--pip-args=--pre", f"apive=={SERVER_VERSION}"],
        InstallMethod("pipx", "apive").install_command(installed_version()),
    ]
    assert manager.replacements[0].rolled_back is True


def test_upgrade_names_the_installed_version_when_the_previous_one_cannot_be_installed_again(
    upgrade, monkeypatch
) -> None:
    run, manager, installs = upgrade
    _Server.reported_version = "0.0.1"
    monkeypatch.setattr(
        main,
        "_wait_for_local_agent_online",
        lambda client, **kwargs: {**client.get_local_agent_status()["devices"][0], "fresh": True},
    )
    monkeypatch.setattr(
        main.subprocess,
        "run",
        lambda command, check=False, capture_output=False, text=False: installs.append(command)
        or subprocess.CompletedProcess(command, 0 if len(installs) == 1 else 1),
    )

    result = run()

    assert result.exit_code == 1
    assert f"Apive {SERVER_VERSION} stays installed" in result.output
    assert manager.replacements[0].rolled_back is True


def test_upgrade_names_the_installed_version_when_the_service_cannot_be_restored(upgrade, monkeypatch) -> None:
    from apive.local_agent.service import DaemonServiceError

    run, manager, installs = upgrade
    _Server.reported_version = "0.0.1"
    monkeypatch.setattr(
        main,
        "_wait_for_local_agent_online",
        lambda client, **kwargs: {**client.get_local_agent_status()["devices"][0], "fresh": True},
    )
    replace = manager.replace

    def unrestorable(**kwargs):
        replacement = replace(**kwargs)

        def rollback():
            raise DaemonServiceError("launchctl bootstrap failed")

        replacement.rollback = rollback
        return replacement

    manager.replace = unrestorable

    result = run()

    assert result.exit_code == 1
    assert f"Apive {installed_version()} was installed again" in result.output
    assert "its service could not be restored: launchctl bootstrap failed" in result.output


@pytest.mark.parametrize("package", ["apive", "apive-collector"])
def test_uv_receipt_preserves_python_and_extras(tmp_path, package):
    root = tmp_path / "tools" / package
    (root / "bin").mkdir(parents=True)
    (root / "uv-receipt.toml").write_text(
        f'[tool]\npython = "3.12"\nrequirements = [{{name="{package}", extras=["search", "browser"]}}]\n'
    )
    (root / "bin/apive").touch()
    (tmp_path / "apive").symlink_to(root / "bin/apive")
    method = install_method(tmp_path / "apive")
    assert method == InstallMethod("uv", package, "3.12", ("browser", "search"))
    assert method.install_command("0.5.1") == [
        "uv", "tool", "install", "--force", "--python", "3.12", f"{package}[browser,search]==0.5.1",
    ]


def test_pipx_browser_extra_survives_upgrades_and_rollbacks(tmp_path):
    executable = _pipx_installation(tmp_path)
    metadata = executable.resolve().parents[1] / "pipx_metadata.json"
    metadata.write_text(json.dumps({"main_package": {"package_or_url": "apive[browser]==0.5.1"}}))
    method = install_method(executable)
    assert method.install_command("0.6.0") == ["pipx", "install", "--force", "apive[browser]==0.6.0"]


def test_full_package_upgrade_stops_before_installing_if_local_server_active(upgrade, tmp_path, monkeypatch):
    from apive.storage.recovery_points import RecoveryPoints

    run, manager, installs = upgrade
    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "home"))
    lock = RecoveryPoints.for_config(main.load_config()).lock(role="web")
    lock.acquire(exclusive=True)
    try:
        result = run()
    finally:
        lock.release()
    assert result.exit_code == 1 and "apive web stop" in result.output
    assert not installs and not manager.replacements


def test_rollback_refuses_to_replace_a_running_server(upgrade, tmp_path, monkeypatch):
    from apive.storage.recovery_points import RecoveryPoints

    run, manager, installs = upgrade
    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "home"))
    lock = RecoveryPoints.for_config(main.load_config()).lock(role="web")

    def start_server(*args, **kwargs):
        lock.acquire(exclusive=True)
        return {"fresh": False}

    monkeypatch.setattr(main, "_wait_for_local_agent_online", start_server)
    try:
        result = run()
    finally:
        lock.release()
    assert result.exit_code == 1 and "rollback" in result.output and "apive web stop" in result.output
    assert len(installs) == 1
    assert not manager.replacements[0].rolled_back


@pytest.mark.parametrize("existing", ["schema", "service"])
def test_local_downgrade_needs_explicit_consent(tmp_path, monkeypatch, existing):
    import sqlite3
    from contextlib import closing

    import click

    from apive.server.web_service import WebServiceManager

    monkeypatch.setenv("APIVE_HOME", str(tmp_path))
    monkeypatch.setattr(WebServiceManager, "installed", lambda self: existing == "service")
    config = main.load_config()
    path = tmp_path / "db/apive.db"
    if existing == "schema":
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db:
            db.executescript(
                "CREATE TABLE schema_migrations(module TEXT, version INTEGER);"
                "INSERT INTO schema_migrations VALUES ('core',142), ('other',999);"
            )
    settings = dict(target_version="0.4.9", current_version="0.5.1", config=config, context="upgrade")
    with pytest.raises(click.ClickException) as failure:
        main._guard_shared_package_version_change(
            method=InstallMethod("uv", "apive"), allow_local_downgrade=False, **settings
        )
    assert str(path) in str(failure.value) and "--allow-local-downgrade" in str(failure.value)
    assert ("schema 142" if existing == "schema" else "schema 0") in str(failure.value)
    main._guard_shared_package_version_change(
        method=InstallMethod("uv", "apive"), allow_local_downgrade=True, **settings
    )
    main._guard_shared_package_version_change(
        method=InstallMethod("uv", "apive-collector"), allow_local_downgrade=False, **settings
    )


def test_unpublished_collector_keeps_the_current_daemon(upgrade, monkeypatch):
    from apive.local_agent import upgrade as installer

    run, manager, installs = upgrade
    _Server.version = "0.4.9"
    monkeypatch.setattr(installer, "install_method", lambda exe, **kw: InstallMethod("uv", "apive-collector"))

    def unavailable(command, *, check, capture_output, text):
        assert capture_output and text and not check
        installs.append(command)
        return subprocess.CompletedProcess(command, 1, stderr="No solution found", stdout="")

    monkeypatch.setattr(main.subprocess, "run", unavailable)
    result = run()
    assert result.exit_code == 1, result.output
    assert "apive-collector==0.4.9 is unavailable" in result.output and "apive==0.4.9" in result.output
    assert not manager.replacements and len(installs) == 1


@pytest.mark.parametrize("name", ["uv", "pipx"])
def test_preserve_extras_python_and_prerelease_flag(name):
    method = InstallMethod(name, "apive-collector", "3.12", ("search", "browser"))
    head = (
        ["uv", "tool", "install", "--force", "--python", "3.12", "--prerelease=allow"]
        if name == "uv"
        else ["pipx", "install", "--force", "--python", "3.12", "--pip-args=--pre"]
    )
    assert method.install_command(SERVER_VERSION) == [*head, f"apive-collector[browser,search]=={SERVER_VERSION}"]
    assert method.install_command("1.0", prerelease=True) == [*head, "apive-collector[browser,search]==1.0"]


@pytest.mark.parametrize("kind", ["uv_tool", "pipx"])
def test_windows_copied_shim_only_uses_current_prefix(tmp_path, monkeypatch, kind):
    from apive.local_agent import upgrade
    root = tmp_path / "venvs/apive"
    root.mkdir(parents=True)
    if kind == "uv_tool":
        (root / "uv-receipt.toml").write_text('[tool]\nrequirements = [{name="apive"}]\n')
    else:
        (root / "pipx_metadata.json").write_text('{"main_package": {"package_or_url": "apive"}}')
    shim = tmp_path / "apive.exe"
    shim.touch()
    monkeypatch.setattr(upgrade, "is_docker_container", lambda: False)
    monkeypatch.setattr(upgrade, "is_editable_install", lambda package: False)
    monkeypatch.setattr(upgrade.sys, "argv", [str(shim)])
    monkeypatch.setattr(upgrade.sys, "prefix", str(root))
    monkeypatch.setattr(upgrade.sys, "platform", "win32")
    assert upgrade.detect_install_environment().kind == kind
    assert upgrade.detect_install_environment(shim, python_prefix=root).kind == kind
    assert upgrade.detect_install_environment(shim).kind == "unknown"
    with pytest.raises(UnknownInstallMethod):
        install_method(tmp_path / "checkout")
    assert upgrade.detect_install_environment(tmp_path / "UV/cache/ARCHIVE-V0/foo/apive").kind == "uvx_cache"
    assert upgrade.detect_install_environment(tmp_path / "uv/archive-v0/foo/apive").kind == "uvx_cache"
    assert upgrade.detect_install_environment(tmp_path / "archive-v0/foo/apive").kind == "unknown"


def test_container_and_editable_take_precedence_over_receipts(tmp_path, monkeypatch):
    from apive.local_agent import upgrade
    exe = _pipx_installation(tmp_path)
    monkeypatch.setattr(upgrade.sys, "argv", [str(exe)])
    monkeypatch.setenv("APIVE_CONTAINER", "1")
    assert upgrade.detect_install_environment().kind == "docker"
    monkeypatch.setattr(upgrade, "is_docker_container", lambda: False)
    monkeypatch.setattr(upgrade.metadata, "distribution", lambda pkg: SimpleNamespace(
        read_text=lambda name: '{"dir_info":{"editable":true}}'))
    assert upgrade.detect_install_environment(exe).kind == "editable_checkout"
    (exe.resolve().parents[1] / "uv-receipt.toml").write_text('[tool]\nrequirements = [{name="apive"}]\n')
    assert upgrade.detect_install_environment().kind == "editable_checkout"
    monkeypatch.setattr(upgrade.sys, "argv", ["other"])
    assert upgrade.detect_install_environment(exe).kind == "uv_tool"


def test_windows_pid_probe_never_signals_a_process(monkeypatch):
    from unittest.mock import Mock
    from apive.service import process

    kernel = Mock()
    kernel.OpenProcess.return_value = 123
    def read_code(handle, ptr):
        ptr._obj.value = 259
        return True
    kernel.GetExitCodeProcess.side_effect = read_code
    monkeypatch.setattr(process.ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.setattr(process, "os", SimpleNamespace(name="nt", kill=Mock(side_effect=AssertionError)))
    assert process.pid_is_running("7")
    kernel.OpenProcess.assert_called_with(0x1000, False, 7)
    kernel.CloseHandle.assert_called_once_with(123)
    kernel.GetExitCodeProcess.side_effect = None
    assert not process.pid_is_running(7)
    kernel.OpenProcess.return_value = 0
    kernel.GetLastError.return_value = 5
    assert process.pid_is_running(7)
    kernel.GetLastError.return_value = 87
    assert not any(process.pid_is_running(x) for x in (7, 0, None, "bad", -2))
    process.os.kill.assert_not_called()


@pytest.mark.parametrize("error, unavailable, in_use", [
    ("No matching distribution found", True, False), ("WinError 32", False, True),
    ("Access is denied", False, True), ("installer failed", False, False),
])
def test_installer_diagnostics(monkeypatch, error, unavailable, in_use):
    from apive.local_agent import upgrade
    method = InstallMethod("pipx", "apive")
    monkeypatch.setattr(upgrade.sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "out", error))
    with pytest.raises(upgrade.InstallerError) as failure:
        upgrade.run_installer(method, "0.6.1")
    exc = failure.value
    assert (exc.returncode, exc.stdout, exc.stderr) == (1, "out", error)
    assert (exc.unavailable, exc.windows_in_use) == (unavailable, in_use)
    if in_use:
        assert "pipx install --force apive==0.6.1" in str(exc) and "fresh shell" in str(exc)


@pytest.mark.parametrize("serialized", [True, False])
def test_pipx_preserves_interpreter_and_unions_receipt_extras(tmp_path, serialized):
    from apive.local_agent.upgrade import InstallEnvironment, tool_python_executable

    exe = _pipx_installation(tmp_path)
    prefix = exe.resolve().parents[1]
    base = tmp_path / "Python with spaces"
    base.touch()
    (prefix / "bin/python").symlink_to(base)
    receipt = prefix / "pipx_metadata.json"
    data = dict(
        main_package=dict(package_or_url="apive[search]==0.7.0", extras=["browser"]),
        python_version="Python 3.12.8",
        source_interpreter=str(base),
    )
    if serialized:
        data["source_interpreter"] = {"__type__": "Path", "__Path__": str(base)}
    receipt.write_text(json.dumps(data))
    method = install_method(exe)
    assert method.with_extras("browser") == InstallMethod("pipx", "apive", str(base), ("browser", "search"))
    assert method.install_command("0.8.0")[3:5] == ["--python", str(base)]
    assert tool_python_executable(InstallEnvironment("pipx", "apive", method, exe)) == prefix / "bin/python"
    base.unlink()
    assert install_method(exe).python is None


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"package_or_url": "apive @ https://example.test/apive.whl"},
        {"package_or_url": "/tmp/apive.whl"},
        {"package_or_url": "other"},
        {"package_or_url": "apive", "editable": True},
        {"package_or_url": "apive", "pip_args": ["-e"]},
        {"package_or_url": "apive", "extras": "browser"},
        {"package_or_url": None},
    ],
)
def test_pipx_refuses_ambiguous_provenance(tmp_path, value):
    exe = _pipx_installation(tmp_path)
    (exe.resolve().parents[1] / "pipx_metadata.json").write_text(json.dumps({"main_package": value}))
    with pytest.raises(UnknownInstallMethod):
        install_method(exe)


@pytest.mark.parametrize("key", ["url", "git", "path", "directory", "editable", "source"])
def test_uv_refuses_non_registry_requirements(tmp_path, key):
    prefix = tmp_path / "apive"
    prefix.mkdir()
    (prefix / "uv-receipt.toml").write_text(f'[tool]\nrequirements = [{{name="apive", {key}="local"}}]')
    with pytest.raises(UnknownInstallMethod):
        install_method(prefix / "bin/apive")


def test_windows_tool_interpreter_uses_installation_prefix_not_shim(tmp_path, monkeypatch):
    from apive.local_agent import upgrade

    prefix = tmp_path / "tools/apive"
    env = upgrade.InstallEnvironment(
        "uv_tool", "apive", InstallMethod("uv", "apive"), tmp_path / "bin/apive.exe", prefix
    )
    monkeypatch.setattr(upgrade.sys, "platform", "win32")
    assert upgrade.tool_python_executable(env) == prefix / "Scripts/python.exe"
