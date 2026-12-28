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
        lambda command, *, check, capture_output, text, encoding, errors, env: (
            installs.append(command) or subprocess.CompletedProcess(command, 0)
        ),
    )

    def run():
        return CliRunner().invoke(main.cli, ["upgrade"], env={"APIVE_CLI_CONFIG": str(tmp_path / "cli.toml")})

    return run, manager, installs


def test_upgrade_installs_the_servers_version_and_restarts_the_daemon_through_its_replacement(upgrade) -> None:
    run, manager, installs = upgrade

    result = run()

    assert result.exit_code == 0, result.output
    assert not result.stderr
    assert json.loads(result.stdout) == {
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
        lambda command, *, check, capture_output, text, encoding, errors, env: installs.append(command)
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

    def unavailable(command, *, check, capture_output, text, encoding, errors, env):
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


@pytest.mark.parametrize(
    "name, existing, key",
    [
        ("uv", None, "UV_DEFAULT_INDEX"),
        ("uv", "UV_DEFAULT_INDEX", "UV_DEFAULT_INDEX"),
        ("uv", "UV_INDEX_URL", "UV_INDEX_URL"),
        ("pipx", None, "PIP_INDEX_URL"),
        ("pipx", "PIP_INDEX_URL", "PIP_INDEX_URL"),
    ],
)
def test_index_forwarded_only_in_installer_environment(monkeypatch, name, existing, key):
    import os
    from apive.local_agent.upgrade import run_installer

    for setting in ("UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_INDEX_URL"):
        monkeypatch.delenv(setting, raising=False)
    mirror = "https://person:password@mirror.example/simple?secret=value"
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", mirror)
    if existing:
        monkeypatch.setenv(existing, "https://other.example/simple")

    def run(command, *, check, capture_output, text, encoding, errors, env):
        assert not check and capture_output and text
        assert env[key] == ("https://other.example/simple" if existing else mirror)
        if existing == "UV_INDEX_URL":
            assert "UV_DEFAULT_INDEX" not in env
        assert "mirror.example" not in str(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    method = InstallMethod(name, "apive")
    assert run_installer(method, "1.0") == method.install_command("1.0")
    if not existing:
        assert key not in os.environ


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name", ["uv", "pipx"])
def test_installer_network_error_and_output_are_safe(monkeypatch, capsys, stream, name):
    import sys
    from apive.local_agent.upgrade import InstallerError, run_installer

    url = "https://user:password@index.example/simple?token=https://secret.example/private"
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", url)
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    script = (
        "import sys, os\n"
        "print('Downloading', flush=True)\n"
        "print('https://a.example/,' + os.environ['APIVE_PYPI_INDEX_URL'], file=sys.stderr)\n"
        "print('TLS handshake timed out. No matching distribution found', file=sys.stderr)\n"
        "sys.exit(1)"
    )

    def command(self, version, *, prerelease=False):
        return [sys.executable, "-c", script]

    monkeypatch.setattr(InstallMethod, "install_command", command)
    with pytest.raises(InstallerError) as caught:
        run_installer(InstallMethod(name, "apive"), "1", stream_output=stream)
    exc = caught.value
    captured = capsys.readouterr()
    assert not captured.out and not exc.unavailable
    assert "HTTPS_PROXY" in str(exc)
    if name == "uv":
        assert "UV_DEFAULT_INDEX" in str(exc) and "UV_HTTP_TIMEOUT" in str(exc)
    else:
        assert "PIP_INDEX_URL" in str(exc)
    if stream:
        assert "Downloading" in captured.err and "TLS handshake" in captured.err
    else:
        assert not captured.err
    assert "index.example" in exc.stderr
    for secret in ("user:", "password", "token", "secret"):
        assert secret not in captured.err + exc.stderr + exc.stdout + str(exc)


@pytest.mark.parametrize(
    "diagnostic, unavailable, in_use",
    [
        ("Looking in indexes: https://proxy.example/simple\nNo matching distribution found for pyOpenSSL", True, False),
        ("WinError 32", False, True),
    ],
)
def test_live_output_is_bounded_and_classified(monkeypatch, capsys, diagnostic, unavailable, in_use):
    from apive.local_agent import upgrade

    from io import StringIO

    stream = StringIO("Downloading\n" + "x" * 70000 + "\n" + diagnostic + "\n")

    class Process:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        @property
        def stdout(self):
            return self

        def readline(self, size):
            assert size == 8192
            if stream.tell() == len("Downloading\n"):
                assert capsys.readouterr().err == "Downloading\n"
            return stream.readline(size)

        def wait(self):
            return 1

    def popen(command, *, stdout, stderr, text, encoding, errors, bufsize, env):
        assert stdout == subprocess.PIPE and stderr == subprocess.STDOUT
        assert text and bufsize == 1
        assert env["UV_DEFAULT_INDEX"] == "https://example.org/simple"
        return Process()

    monkeypatch.setattr(upgrade.sys, "platform", "win32")
    monkeypatch.delenv("UV_DEFAULT_INDEX", raising=False)
    monkeypatch.delenv("UV_INDEX_URL", raising=False)
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", "https://example.org/simple")
    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(upgrade.InstallerError) as failure:
        upgrade.run_installer(InstallMethod("uv", "apive"), "1", stream_output=True)
    exc = failure.value
    assert len(exc.stderr) <= 65536 and exc.stderr.endswith(diagnostic + "\n")
    assert (exc.unavailable, exc.windows_in_use) == (unavailable, in_use)


@pytest.fixture
def installer_child(monkeypatch):
    """Run a real child through the same pipes and decoding as a package manager."""
    import sys

    def configure(script):
        def command(self, version, *, prerelease=False):
            return [sys.executable, "-c", script]

        monkeypatch.setattr(InstallMethod, "install_command", command)

    return configure


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("code", [0, 1])
def test_installer_preserves_status_with_invalid_utf8(installer_child, capsys, stream, code):
    from apive.local_agent.upgrade import InstallerError, run_installer

    installer_child(f"import os; os.write(1, b'out\\xff\\n'); os.write(2, b'err\\xff\\n'); raise SystemExit({code})")
    method = InstallMethod("uv", "apive")
    if code:
        with pytest.raises(InstallerError) as caught:
            run_installer(method, "1", stream_output=stream)
        assert caught.value.returncode == code
        assert "out\ufffd" in caught.value.stdout + caught.value.stderr and "err\ufffd" in caught.value.stderr
    else:
        assert run_installer(method, "1", stream_output=stream) == method.install_command("1")
    output = capsys.readouterr()
    assert not output.out
    if stream:
        assert "out\ufffd" in output.err and "err\ufffd" in output.err
    else:
        assert not output.err


@pytest.mark.parametrize("stream", [False, True])
def test_retry_targets_and_standalone_credentials_are_redacted(installer_child, monkeypatch, tmp_path, capsys, stream):
    from apive.local_agent.upgrade import InstallerError, run_installer

    monkeypatch.delenv("UV_NO_CONFIG", raising=False)
    uv = tmp_path / "uv.toml"
    pip = tmp_path / "pip.conf"
    uv.write_text('index-url = "https://uvuser:uv%40password@uv.example/simple?key=uvvalue"')
    pip.write_text("[global]\nindex-url=https://pipuser:pippassword@pip.example/simple?token=pipvalue")
    monkeypatch.setenv("UV_CONFIG_FILE", str(uv))
    monkeypatch.setenv("PIP_CONFIG_FILE", str(pip))
    keys = [
        "APIVE_PYPI_INDEX_URL",
        "UV_DEFAULT_INDEX",
        "UV_INDEX_URL",
        "PIP_INDEX_URL",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    ]
    for number, key in enumerate(keys):
        prefix = "office=" if key.startswith("UV_") else ""
        monkeypatch.setenv(key, f"{prefix}https://user{number}:pass{number}@example.org/simple?token=value{number}")
    values = " ".join(f"user{i} pass{i} value{i}" for i in range(len(keys)))
    values += " uvuser uv@password uv%40password uvvalue pipuser pippassword pipvalue"
    monkeypatch.setenv("CHILD_DIAGNOSTIC", values)
    installer_child(
        "import sys, os\n"
        "print('Retrying after connection reset: /simple?token=CANARY/apive/')\n"
        "print('GET /simple/apive/?token=CANARY HTTP/1.1', file=sys.stderr)\n"
        "print(os.environ['CHILD_DIAGNOSTIC'], file=sys.stderr)\n"
        "sys.exit(1)"
    )
    with pytest.raises(InstallerError) as failure:
        run_installer(InstallMethod("pipx", "apive"), "1", stream_output=stream)
    captured = capsys.readouterr()
    assert bool(captured.err) == stream and not captured.out
    exc = failure.value
    diagnostic = captured.err + exc.stderr + exc.stdout + str(exc)
    assert "Retrying" in diagnostic and "GET /simple/apive/" in diagnostic
    assert "CANARY" not in diagnostic
    assert not any(secret in diagnostic for secret in values.split())


@pytest.mark.parametrize(
    "message, expected",
    [
        ("TLS handshake failed", "UV_HTTP_TIMEOUT"),
        ("No matching distribution found for async-timeout", "unavailable"),
        ("No matching distribution found for proxy-tools", "unavailable"),
        ("No matching distribution found for ssl-cert", "unavailable"),
        ("ProxyError: tunnel connection failed", "UV_HTTP_TIMEOUT"),
        ("SSL: certificate verify failed", "UV_HTTP_TIMEOUT"),
        ("WinError 32", "fresh shell"),
    ],
)
def test_early_error_survives_long_output(installer_child, monkeypatch, capsys, message, expected):
    import sys
    from apive.local_agent.upgrade import InstallerError, run_installer

    monkeypatch.setattr(sys, "platform", "win32")
    installer_child(
        f"print({message!r}); print(('x' * 2000 + '\\n') * 50); print('x' * 300000, end=''); raise SystemExit(1)"
    )
    with pytest.raises(InstallerError) as failure:
        run_installer(InstallMethod("uv", "apive"), "1", stream_output=True)
    assert expected in str(failure.value)
    assert len(failure.value.stderr) <= 65536 and message not in failure.value.stderr
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("backend", [None, "pip", "uv"])
def test_pipx_backend_controls_installer_environment_and_guidance(tmp_path, monkeypatch, backend):
    from apive.local_agent.upgrade import InstallerError, run_installer

    exe = _pipx_installation(tmp_path)
    receipt = exe.resolve().parents[1] / "pipx_metadata.json"
    if backend:
        receipt.write_text(json.dumps(json.loads(receipt.read_text()) | {"backend": backend}))
    method = install_method(exe)
    assert method.name == "pipx" and method.index_installer == ("uv" if backend == "uv" else "pipx")
    assert method.with_extras("browser").backend == method.backend
    for key in ("UV_INDEX_URL", "UV_DEFAULT_INDEX", "PIP_INDEX_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", "https://example.org/simple")
    expected, other = (
        ("UV_DEFAULT_INDEX", "PIP_INDEX_URL") if backend == "uv" else ("PIP_INDEX_URL", "UV_DEFAULT_INDEX")
    )

    def run(command, *, check, capture_output, text, encoding, errors, env):
        assert command[0] == "pipx" and env[expected] == "https://example.org/simple" and other not in env
        return subprocess.CompletedProcess(command, 1, "", "request timeout")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(InstallerError, match=expected) as failure:
        run_installer(method, "1")
    assert ("UV_HTTP_TIMEOUT" in str(failure.value)) == (backend == "uv")


@pytest.mark.parametrize("tty", [False, True])
@pytest.mark.parametrize("rollback", [False, True])
def test_upgrade_streams_only_to_interactive_stderr(upgrade, monkeypatch, tty, rollback):
    import sys
    from apive.local_agent import upgrade as installer

    run, manager, _ = upgrade
    calls = []

    def service_manager():
        monkeypatch.setattr(sys.stderr, "isatty", lambda: tty)
        return manager

    def install(method, version, *, prerelease=False, stream_output=False):
        calls.append((version, stream_output))
        if stream_output:
            print("Downloading", file=sys.stderr)
        return method.install_command(version, prerelease=prerelease)

    monkeypatch.setattr(main, "_daemon_service_manager", service_manager)
    monkeypatch.setattr(installer, "run_installer", install)
    if rollback:
        _Server.reported_version = "0.0.1"
        clock = iter([0, 36])
        monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    result = run()
    assert calls == [(SERVER_VERSION, tty)] + ([(installed_version(), tty)] if rollback else [])
    assert result.stderr.count("Downloading") == (len(calls) if tty else 0)
    if rollback:
        assert result.exit_code == 1 and manager.replacements[0].rolled_back
    else:
        assert result.exit_code == 0 and json.loads(result.stdout)["upgraded"]
        assert tty or not result.stderr


@pytest.mark.parametrize("stream", [True, False])
def test_installer_masks_wrapped_and_username_only_tokens(installer_child, monkeypatch, capsys, stream):
    from apive.local_agent.upgrade import InstallerError, run_installer

    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", "https://SECRET_TOKEN@mirror.example/simple")
    monkeypatch.setenv("PIP_INDEX_URL", "https://other%40name:pass%3Fword@mirror.example/simple?key=more%2Bdata")
    monkeypatch.setenv("UV_INDEX_URL", "https://another%40token@mirror.example/simple")
    monkeypatch.setenv(
        "DIAGNOSTIC",
        "Downloading\nSECRET_TOKEN other%40name other@name pass%3Fword pass?word more%2Bdata more+data\n"
        "another%40token another@token https://other@name:pass?word@mirror.example/simple\n"
        "wrapped SECR\nET_TO\nKEN\nfinal SECR\nET_TOKEN",
    )
    installer_child("import os,sys; sys.stderr.write(os.environ['DIAGNOSTIC']); sys.exit(1)")
    with pytest.raises(InstallerError) as failure:
        run_installer(InstallMethod("pipx", "apive"), "1", stream_output=stream)
    live = capsys.readouterr().err
    assert live == (failure.value.stderr if stream else "")
    assert "Downloading" in failure.value.stderr and "wrapped" in failure.value.stderr
    for value in ("SECR", "ET_TO", "KEN", "other", "pass", "word", "more", "another"):
        assert value not in failure.value.stderr


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("username", ["p", "apive"])
def test_short_credentials_preserve_unavailable_message(installer_child, monkeypatch, capsys, stream, username):
    from apive.local_agent.upgrade import InstallerError, run_installer

    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", f"https://{username}:u@mirror/simple?x=0")
    installer_child(
        "import os; print(os.environ['APIVE_PYPI_INDEX_URL'], '/simple?x=0'); "
        "print('No matching distribution found for apive==0.8.0'); raise SystemExit(1)"
    )
    with pytest.raises(InstallerError) as failure:
        run_installer(InstallMethod("uv", "apive"), "0.8.0", stream_output=stream)
    assert str(failure.value) == "apive==0.8.0 is unavailable."
    output = failure.value.stdout + failure.value.stderr + capsys.readouterr().err
    assert "https://mirror/simple /simple" in output and "@" not in output and "?x" not in output
    assert "==0.8.0" in output


def test_progress_sink_disables_encoding_errors_and_preserves_interrupts():
    from unittest.mock import Mock
    from apive.local_agent.upgrade import ProgressSink

    def ascii_only(text):
        text.encode("ascii")

    sink = ProgressSink.wrap(ascii_only)
    assert ProgressSink.wrap(sink) is sink
    sink("Verifying…")
    assert sink.write is None
    with pytest.raises(KeyboardInterrupt):
        ProgressSink.wrap(Mock(side_effect=KeyboardInterrupt))("Verifying")


@pytest.mark.parametrize("oversized", [False, True])
def test_interrupted_credential_does_not_reach_terminal_or_error(installer_child, monkeypatch, capsys, oversized):
    from apive.local_agent.upgrade import InstallerError, run_installer

    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", "https://SECRET_TOKEN@mirror/simple")
    installer_child(
        "import sys; print('authentication failed SECR', flush=True); "
        f"sys.stderr.write('ET_TOKEN' + 'x'*20000 if {oversized} else ''); sys.exit(1)"
    )
    with pytest.raises(InstallerError) as failure:
        run_installer(InstallMethod("uv", "apive"), "1", stream_output=True)
    for output in (capsys.readouterr().err, failure.value.stderr):
        assert "SECR" not in output and "TOKEN" not in output and "***" in output
        assert ("omitted" in output) == oversized


@pytest.mark.parametrize("message", [
    "invalid peer certificate: UnknownIssuer", "invalid peer certificate", "UnknownIssuer",
    "SSL certificate problem: unable to get local issuer certificate", "ssl certificate problem",
    "unable to get local issuer certificate", "certificate verify failed", "TLS connect error",
    "TLS handshake", "TLS error", "ssl:", "ssl error", "SSLError", "proxy connection failed",
    "proxy error", "ProxyError", "tunnel connection failed", "timed out", "connect timeout",
    "read timeout", "request timeout", "connection refused", "connection reset", "failed to fetch",
    "dns error", "name or service not known", "temporary failure in name resolution",
    "nodename nor servname provided", "ReadTimeoutError", "ConnectTimeoutError",
    "Network is unreachable", "TLS verification failed",
])
def test_transport_diagnostic_takes_priority_over_resolver_summary(monkeypatch, message):
    from apive.local_agent.upgrade import InstallerError, run_installer

    def run(command, *, check, capture_output, text, encoding, errors, env):
        return subprocess.CompletedProcess(command, 1, "", message + "\nNo matching distribution found for apive")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(InstallerError, match="HTTPS_PROXY") as failure:
        run_installer(InstallMethod("uv", "apive"), "1")
    assert not failure.value.unavailable


@pytest.mark.parametrize("stream", [True, False])
def test_decorated_credentials_never_reach_installer_diagnostics(installer_child, monkeypatch, capsys, stream):
    from apive.local_agent.upgrade import InstallerError, run_installer

    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", "https://p:CANARYPASSWORD@mirror/simple?key=CANARY%2FPASSWORD")
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.setenv(
        "OUTPUT",
        "Retry https://***:CANARY\n  │ PASSWORD@mirror/simple\n"
        "ANSI CA\x1b[31mNARY\x1b[0m\n╰─ PASSWORD\n"
        "blank CANARY\n\n  > PASSWORD\n"
        "hex CANARY%2fPASSWORD\npassword p\n"
        "interrupted CANARY\nunrelated line\n",
    )
    installer_child("import os, sys; sys.stderr.write(os.environ['OUTPUT']); sys.exit(1)")
    with pytest.raises(InstallerError) as failure:
        run_installer(InstallMethod("uv", "apive"), "1", stream_output=stream)
    output = failure.value.stderr
    assert capsys.readouterr().err == (output if stream else "")
    assert "https://mirror/simple" in output and "password ***" in output
    assert "unrelated line" in output
    for value in ("CANARY", "PASSWORD", "\x1b", "password p"):
        assert value not in output


@pytest.mark.parametrize("initial", ["tty", "closed", "broken", "missing"])
def test_upgrade_reuses_terminal_decision_during_rollback(upgrade, monkeypatch, initial):
    import sys
    from io import StringIO
    from unittest.mock import Mock
    from apive.local_agent import upgrade as installer

    run, manager, _ = upgrade
    _Server.reported_version = "0.0.1"
    clock = iter([0, 36])
    monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    terminal = StringIO()
    if initial == "closed":
        terminal.close()
    if initial == "broken":
        terminal.isatty = Mock(side_effect=OSError("broken"))
    if initial == "tty":
        terminal.isatty = Mock(return_value=True)
    calls = []

    def service_manager():
        monkeypatch.setattr(main, "sys", SimpleNamespace(
            stderr=None if initial == "missing" else terminal, prefix=sys.prefix, platform=sys.platform,
        ))
        return manager

    def install(method, version, *, prerelease=False, stream_output=False):
        calls.append((version, stream_output))
        terminal.close()
        return method.install_command(version, prerelease=prerelease)

    monkeypatch.setattr(main, "_daemon_service_manager", service_manager)
    monkeypatch.setattr(installer, "run_installer", install)
    result = run()
    assert calls == [(SERVER_VERSION, initial == "tty"), (installed_version(), initial == "tty")]
    if initial == "tty":
        terminal.isatty.assert_called_once()
    assert result.exit_code == 1 and manager.replacements[0].rolled_back
    assert "service was restored" in result.output


@pytest.mark.parametrize("stream", [True, False])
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
def test_installer_masks_continuations_in_terminal_and_failure(
    installer_child, monkeypatch, capsys, stream, password, diagnostic
):
    from apive.local_agent.upgrade import InstallerError, run_installer

    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", f"https://user:{password}@mirror/simple")
    monkeypatch.setenv("OUTPUT", diagnostic + " denied\n")
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    installer_child("import os, sys; sys.stderr.write(os.environ['OUTPUT']); sys.exit(1)")
    with pytest.raises(InstallerError) as failure:
        run_installer(InstallMethod("uv", "apive"), "1", stream_output=stream)
    retained = failure.value.stderr
    assert capsys.readouterr().err == (retained if stream else "")
    assert retained.endswith("*** denied\n")
    assert "CA" not in retained and "NARY" not in retained and "|" not in retained
    if stream and len(diagnostic) > 8192:
        assert retained == "[long installer line omitted]\n*** denied\n"
