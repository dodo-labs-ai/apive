"""Browser setup and the two real launchers must agree on a usable executable."""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from apive.auth import browser_preflight as browser
from apive.auth import jira_browser_session as jira
from apive.auth import teams_browser_session as teams
from apive.local_agent.upgrade import InstallEnvironment


@pytest.fixture(autouse=True)
def clear_browser(monkeypatch):
    monkeypatch.delenv("APIVE_CHROME_PATH", raising=False)
    monkeypatch.setattr(browser.importlib.util, "find_spec", lambda name: object())


@pytest.mark.parametrize(
    "manager,package,command",
    [
        ("pipx", "apive", "apive browser enable"),
        ("uv_tool", "apive-collector", "apive browser enable"),
    ],
)
def test_browser_dependencies_and_installation_method(monkeypatch, manager, package, command):
    monkeypatch.setattr(browser, "detect_install_environment", lambda: InstallEnvironment(manager, package))
    monkeypatch.setattr(browser.importlib.util, "find_spec", lambda name: object() if name == "playwright" else None)
    result = browser.browser_preflight(require_cookie_reader=True)
    assert not result.ok and result.code == "browser_extra_missing"
    assert command in result.message


def test_launches_discovered_chrome_by_exact_path(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "chromium").touch(mode=0o700)
    assert browser.browser_preflight().code == "chrome_not_found"
    (tmp_path / "google-chrome-stable").touch(mode=0o700)
    assert browser.resolve_chrome_launch_options() == browser.ChromeLaunchOptions(
        None, str(tmp_path / "google-chrome-stable")
    )
    monkeypatch.setenv("APIVE_CHROME_PATH", str(tmp_path / "missing"))
    assert browser.browser_preflight().code == "chrome_path_invalid"
    (tmp_path / "missing").touch(mode=0o600)
    assert browser.browser_preflight().code == "chrome_path_invalid"


@pytest.mark.parametrize("launcher", [jira.PlaywrightBrowserLauncher, teams.PlaywrightBrowserLauncher])
@pytest.mark.parametrize("explicit", [True, False])
def test_both_launchers_use_the_preflight_executable(monkeypatch, tmp_path, launcher, explicit):
    executable = tmp_path / "chrome"
    executable.touch(mode=0o700)
    monkeypatch.setattr(browser, "_chrome_candidates", lambda: [executable])
    if explicit:
        monkeypatch.setenv("APIVE_CHROME_PATH", str(executable))
    sdk = Mock()
    module = ModuleType("playwright.sync_api")
    module.sync_playwright = lambda: SimpleNamespace(start=lambda: sdk)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    assert browser.browser_preflight().ok
    launcher().launch_persistent_context(tmp_path, headless=True).close()
    kwargs = sdk.chromium.launch_persistent_context.call_args.kwargs
    assert kwargs["executable_path"] == str(executable) and "channel" not in kwargs
    sdk.stop.assert_called_once()


def test_missing_browser_is_actionable_before_opening_any_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("APIVE_HOME", str(tmp_path))
    monkeypatch.setenv("APIVE_CHROME_PATH", str(tmp_path / "absent"))
    args = dict(interactive=False, timeout_seconds=1, poll_interval_seconds=1)
    for result in (
        jira.JiraBrowserSession().capture(origin="https://jira.example", rejected_cookie_hashes=set(), **args),
        teams.TeamsBrowserSession().capture(rejected_token_hashes=set(), **args),
    ):
        assert "APIVE_CHROME_PATH" in result.detail
    assert not (tmp_path / "browser-profiles").exists()


def test_missing_browser_reaches_the_teams_cli_and_the_daemon(monkeypatch, tmp_path):
    from click.testing import CliRunner
    from apive import main
    from apive.auth.teams_auth import TeamsAuthenticator

    monkeypatch.setenv("APIVE_HOME", str(tmp_path))
    monkeypatch.setattr(TeamsAuthenticator, "_load_keychain_token_data", lambda self: None)
    monkeypatch.setattr(browser.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(browser, "detect_install_environment", lambda: InstallEnvironment("uv_tool", "apive"))
    result = CliRunner().invoke(main.cli, ["auth", "teams"])
    assert result.exit_code == 1 and "apive browser enable" in result.output
    result = main._run_cloud_teams_auth_job({"operation": "teams_auth", "payload": {}})
    assert not result["authenticated"] and "apive browser enable" in result["error"]
    assert result["error_type"] == "browser_extra_missing"


@pytest.mark.parametrize("code", ["browser_extra_missing", "chrome_not_found", "chrome_path_invalid"])
def test_teams_sync_keeps_the_renewal_prerequisite(monkeypatch, code):
    from apive import main
    from apive.auth.teams_auth import TeamsAuthenticator
    from apive.genes.teams_client import AuthenticationError

    async def expired(*args):
        raise AuthenticationError("Teams session expired.")

    monkeypatch.setattr(main, "_collect_conversation_on_device", expired)
    monkeypatch.setattr(TeamsAuthenticator, "_load_keychain_token_data", staticmethod(lambda: None))
    monkeypatch.setattr(teams, "browser_preflight", lambda: browser.BrowserPreflightResult(False, code, "Repair."))
    result = main._run_cloud_teams_sync_job(
        {"operation": "teams_sync", "source_id": "src-teams"},
        SimpleNamespace(target=main.build_target(origin="http://localhost:8000", edition="oss")),
    )
    assert result == {
        "operation": "teams_sync",
        "source_id": "src-teams",
        "error": "Repair.",
        "error_type": code,
        "retryable": True,
    }


def test_jira_cookie_store_records_only_the_origin_for_uninstall(tmp_path):
    from apive.auth.jira_browser_session import jira_profile_dir

    store = Mock()
    session = jira.JiraBrowserSession(profile_root=tmp_path, cookie_store=store)
    origin = "https://jira.example:9443"
    session.store(origin=origin, cookie_header="protected")
    marker = jira_profile_dir(tmp_path, origin) / ".apive-origin"
    assert marker.read_text() == origin
    assert marker.stat().st_mode & 0o777 == 0o600
    store.save.assert_called_once_with(origin, "protected")


@pytest.mark.parametrize("explicit", [True, False])
def test_unreadable_executable_does_not_block_reports(monkeypatch, tmp_path, explicit):
    executable = tmp_path / "chrome"
    monkeypatch.setattr(browser, "_chrome_candidates", lambda: [executable])
    if explicit:
        monkeypatch.setenv("APIVE_CHROME_PATH", str(executable))
    monkeypatch.setattr(browser.Path, "is_file", Mock(side_effect=PermissionError))
    assert browser.browser_capability().chrome == ("invalid_path" if explicit else "not_found")


def test_unmanaged_install_pins_the_current_distribution(monkeypatch):
    monkeypatch.setattr(browser, "detect_install_environment", lambda: InstallEnvironment("unknown", "apive-collector"))
    monkeypatch.setattr(browser, "installed_version", lambda: "0.8.0")
    assert "apive-collector[browser]==0.8.0" in browser.browser_install_instruction()
