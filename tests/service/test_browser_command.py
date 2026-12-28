"""Managed browser support at the CLI, receipt, service and interpreter boundaries."""

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from apive import main
from apive.local_agent.upgrade import InstallEnvironment, InstallerError, InstallMethod, shell_command
from apive.service import browser, update
from tests.service.test_update_command import database, rig  # noqa: F401


def invoke(*args, code=0):
    result = CliRunner().invoke(main.cli, ["browser", *args, "--json"])
    assert result.exit_code == code, (result.output, result.exception)
    assert not result.stderr
    return json.loads(result.stdout)


@pytest.fixture
def managed(rig, monkeypatch):  # noqa: F811
    rig.target = rig.current
    rig.env = replace(rig.env, method=replace(rig.env.method, extras=("search",)))
    rig.target_method = rig.env.method.with_extras("browser")
    monkeypatch.setattr(browser, "detect_install_environment", lambda: rig.env)
    monkeypatch.setattr(browser, "installed_version", lambda: rig.current)
    monkeypatch.setenv("APIVE_CHROME_PATH", str(rig.exe.parent / "missing"))

    def install(method, version, *, prerelease=False, stream_output=False):
        rig.streams.append(stream_output)
        assert method == rig.target_method and version == rig.current
        assert rig.points.lock().probe().locked_exclusively
        assert rig.paths.local_agent_lock_path.is_file()
        rig.events.append("install")
        rig.env = replace(rig.env, method=method)
        return method.install_command(version)

    monkeypatch.setattr(update, "run_installer", install)
    return rig


def test_status_reads_only_and_does_not_start_update_check(managed, monkeypatch):
    from apive import update_check

    monkeypatch.delenv("APIVE_NO_UPDATE_CHECK")
    monkeypatch.setattr(main.sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(update_check, "spawn_refresh", Mock(side_effect=AssertionError))
    before = list(managed.paths.root.rglob("*"))
    data = invoke("status")
    assert data["chrome"] == "invalid_path" and data["chrome_path"] is None
    assert {"playwright", "cookie_reader", "packages_installed", "ready_for_jira_browser"} <= data.keys()
    assert not data["ready_for_teams"] and data["install_kind"] == "uv_tool"
    assert data["extras"] == ["search"] and data["next_step"] == "apive browser enable"
    assert before == list(managed.paths.root.rglob("*")) and not managed.events
    update_check.spawn_refresh.assert_not_called()


@pytest.mark.parametrize("command", ["status", "enable"])
def test_invalid_configuration_is_json(monkeypatch, command):
    monkeypatch.setattr(main, "load_config", Mock(side_effect=ValueError("bad configuration")))
    assert invoke(command, code=2)["code"] == "invalid_config"


@pytest.mark.parametrize(
    "kind,hint",
    [("docker", "host"), ("uvx_cache", "uv tool"), ("editable_checkout", "uv sync"), ("unknown", "package manager")],
)
def test_unmanaged_kind_cannot_replace(managed, kind, hint):
    managed.env = InstallEnvironment(kind, "apive-collector")
    data = invoke("enable", "--yes", code=2)
    assert data["code"] == "unsupported_install" and hint in data["next_step"]
    assert not managed.events


def test_missing_receipt_extra_requires_consent_even_with_imports(managed):
    data = invoke("enable", code=2)
    assert data["code"] == "confirmation_required" and data["next_step"] == "apive browser enable --yes"
    assert not managed.events


def test_same_version_enablement_stops_services_and_skips_backup(managed, database, monkeypatch):  # noqa: F811
    monkeypatch.setattr(type(database.points), "create", Mock(side_effect=AssertionError))
    data = invoke("enable", "--yes")
    assert data["status"] == "enabled" and data["backup_id"] is None
    assert managed.streams == [False]
    assert data["installer_command"] == managed.target_method.install_command(managed.current)
    assert data["extras"] == ["browser", "search"] and data["packages_installed"]
    assert data["chrome"] == "invalid_path" and "apive daemon install" in data["next_step"]
    assert managed.events == [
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


def test_verified_receipt_is_idempotent_and_checks_chrome(managed, monkeypatch, tmp_path):
    managed.env = replace(managed.env, method=managed.target_method)
    chrome = tmp_path / "chrome"
    chrome.touch(mode=0o700)
    monkeypatch.setenv("APIVE_CHROME_PATH", str(chrome))

    def verify(cmd, **kwargs):
        if "-I" in cmd:
            assert "playwright.sync_api" in cmd[3] and "browser_cookie3" in cmd[3]
            assert cmd[-2:] == ["apive", managed.current] and kwargs["timeout"] == 60
            return subprocess.CompletedProcess(cmd, 0)
        assert cmd[-1] == "--version" and kwargs["timeout"] == 45
        return subprocess.CompletedProcess(cmd, 0, f"apive, version {managed.current}")

    probe = Mock(side_effect=verify)
    monkeypatch.setattr(update.subprocess, "run", probe)
    data = invoke("enable")
    assert data["status"] == "already_enabled" and data["ready_for_teams"]
    assert data["chrome_path"] == str(chrome) and not managed.events and probe.call_count == 2


def test_broken_imports_are_repaired_even_with_receipt(managed, monkeypatch):
    managed.env = replace(managed.env, method=managed.target_method)
    run = update.subprocess.run

    def probe(cmd, **kwargs):
        if "install" not in managed.events and "browser_cookie3" in cmd[3]:
            return subprocess.CompletedProcess(cmd, 1, "", "native dependency missing")
        return run(cmd, **kwargs)

    monkeypatch.setattr(update.subprocess, "run", probe)
    assert invoke("enable", "--yes")["status"] == "enabled"
    assert "install" in managed.events


@pytest.mark.parametrize("intact", [True, False])
@pytest.mark.parametrize("active", [True, False])
def test_failed_same_version_replacement_always_verifies_original(managed, monkeypatch, active, intact):
    if not active:
        managed.web.state.clear()
        managed.daemon.state.clear()
    original = managed.env.method

    def fail(method, version, *, prerelease=False, stream_output=False):
        assert managed.paths.local_agent_lock_path.exists() and managed.points.lock().probe().locked_exclusively
        raise InstallerError("failed", command=method.install_command(version))

    monkeypatch.setattr(update, "run_installer", fail)
    verify = Mock(side_effect=None if intact else RuntimeError("broken"))
    monkeypatch.setattr(update, "_verify_installation", verify)
    data = invoke("enable", "--yes", code=1)
    assert data["code"] == "installer_failed"
    assert verify.call_count == 1 and verify.call_args.args[1:] == (original, managed.current)
    assert data["services_restarted"] == (["web", "daemon"] if active and intact else [])
    if not intact:
        assert data["recovery_commands"][:2] == [
            shell_command(m.install_command(managed.current)) for m in (original, managed.target_method)
        ]


def test_installer_success_without_browser_receipt_leaves_services_stopped(managed, monkeypatch):
    original = managed.env.method
    monkeypatch.setattr(update, "install_method", lambda *a, **kw: original)
    data = invoke("enable", "--yes", code=1)
    assert data["code"] == "binary_verification_failed" and "receipt" in data["error"]
    assert not data["services_restarted"]


def test_daemon_must_report_both_packages_after_a_fresh_heartbeat(managed, monkeypatch):
    get = update.ToolClient.get_local_agent_status

    def status(client):
        answer = get(client)
        device = answer["devices"][0]
        reports = managed.events.count("report")
        if reports == 1:
            device["last_seen_at"] = "2026-12-26T00:00:00Z"
        device["browser"] = dict(playwright=True, cookie_reader=reports != 2, chrome="not_found")
        return answer

    monkeypatch.setattr(update.ToolClient, "get_local_agent_status", status)
    assert invoke("enable", "--yes")["status"] == "enabled"
    assert managed.events.count("report") == 3


def test_windows_recovery_is_a_fresh_shell_command_without_services(managed, monkeypatch):
    monkeypatch.setattr(update.sys, "platform", "win32")

    def busy(method, version, *, prerelease=False, stream_output=False):
        assert managed.paths.local_agent_lock_path.exists()
        raise InstallerError("Use a fresh shell", command=method.install_command(version), windows_in_use=True)

    monkeypatch.setattr(update, "run_installer", busy)
    data = invoke("enable", "--yes", code=1)
    assert data["next_step"] == shell_command(managed.target_method.install_command(managed.current))
    assert "fresh shell" in data["error"] and "daemon restart" not in str(data)


def test_real_fresh_interpreter_verifies_metadata_imports_and_cli(tmp_path):
    from apive.release import installed_version

    prefix = tmp_path / "apive"
    prefix.mkdir()
    (prefix / "uv-receipt.toml").write_text('[tool]\nrequirements=[{name="apive"}]')
    method = InstallMethod("uv", "apive")
    version = installed_version()
    exe = Path(sys.executable).with_name("apive.exe" if sys.platform == "win32" else "apive")
    plan = update.UpdatePlan(method, method, exe, Path(sys.executable), version, version, None, False)
    # The receipt lives beside a tool's Python, including when the entry point is a shim.
    (prefix / "bin").mkdir()
    shim = prefix / "bin" / exe.name
    shim.write_bytes(exe.read_bytes())
    shim.chmod(0o700)
    plan = replace(plan, executable=shim)
    update._verify_installation(plan, method, version)
    with pytest.raises(RuntimeError, match="version mismatch"):
        update._verify_installation(plan, method, "99.0")


def test_receipt_changed_during_confirmation_refuses_stale_install(managed, monkeypatch):
    def changed(*args, **kwargs):
        assert managed.points.lock().probe().locked_exclusively and managed.paths.local_agent_lock_path.exists()
        return replace(managed.env.method, extras=("new",))

    monkeypatch.setattr(update, "install_method", changed)
    data = invoke("enable", "--yes", code=1)
    assert data["code"] == "installation_changed" and "install" not in managed.events
    assert not data["services_restarted"]


def test_human_browser_enable_streams_without_release_check_or_backup(managed):
    result = CliRunner().invoke(main.cli, ["browser", "enable", "--yes"])
    assert result.exit_code == 0, result.output
    assert managed.streams == [True]
    assert result.stderr.splitlines() == [
        "Stopping daemon service…",
        "Stopping web service…",
        f"Installing apive[browser,search]=={managed.current} with uv…",
        f"Verifying apive {managed.current}…",
        "Restarting web service…",
        "Restarting daemon service…",
    ]
    assert "Browser support enabled." in result.stdout


def test_browser_interruption_reports_recovery(managed, monkeypatch):
    monkeypatch.setattr(update, "run_installer", Mock(side_effect=KeyboardInterrupt))
    result = CliRunner().invoke(main.cli, ["browser", "enable", "--yes"])
    assert result.exit_code != 0
    for command in ("apive --version", "apive web start", "apive daemon start"):
        assert command in result.stderr
    assert not managed.paths.local_agent_lock_path.exists()


def test_invalid_index_refused_before_browser_service_inspection(managed, monkeypatch):
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", "file:///CANARY")
    inspect = Mock(side_effect=AssertionError)
    monkeypatch.setattr(update._Services, "inspect", inspect)
    data = invoke("enable", "--yes", code=2)
    assert data["code"] == "invalid_index" and "APIVE_PYPI_INDEX_URL" in data["error"]
    assert "CANARY" not in data["error"]
    inspect.assert_not_called()
    assert not managed.events and not managed.paths.local_agent_lock_path.exists()
