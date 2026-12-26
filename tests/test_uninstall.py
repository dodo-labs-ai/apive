"""Removal scope, exact credential previews and exclusive ownership during purge."""

import json
import os

import keyring
import pytest
from click.testing import CliRunner

import apive.main as main
from apive.auth.jira_browser_session import JIRA_KEYCHAIN_SERVICE, jira_profile_dir
from apive.config import AppConfig
from apive.local_agent import upgrade
from apive.local_agent.device_credentials import CredentialSite, DeviceCredentialStore
from apive.local_agent.service import DaemonCredentialStore, DaemonServiceManager, service_adapter
from apive.paths import resolve_paths
from apive.server.web_service import WebServiceManager
from apive.service.user_service import UserServiceDefinition, native_adapter
from apive.sources.secrets import KEYRING_SERVICE, keyring_account
from apive.storage.recovery_points import RecoveryPoints
from tests.local_agent.test_daemon_service import FakeKeyring, FakeLaunchctl


@pytest.fixture
def installation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "shared"))
    monkeypatch.setenv("APIVE_SERVICE_NAMESPACE", "remove-test")
    for name in (
        "APIVE_DAEMON_SERVICE_CONFIG",
        "APIVE_STORAGE_DB_PATH",
        "APIVE_STORAGE_DOCS_PATH",
        "APIVE_STORAGE_CHROMA_PATH",
        "APIVE_LOCAL_AGENT_LOCK",
        "APIVE_CLI_CONFIG",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "_current_cli_executable", lambda: "/home/user/bin/apive")
    monkeypatch.setattr(upgrade, "install_method", lambda _: upgrade.InstallMethod(name="uv", package="apive"))
    paths = resolve_paths()
    paths.root.mkdir()
    (paths.root / "other.txt").write_text("unrelated")
    paths.db_path.parent.mkdir()
    paths.db_path.write_text("keep")
    paths.device_path.write_text("preserve device")
    paths.cache_dir.mkdir()
    (paths.cache_dir / "disposable").touch()
    ring = FakeKeyring()
    monkeypatch.setattr(keyring, "get_password", ring.get_password)
    monkeypatch.setattr(keyring, "delete_password", ring.delete_password)
    monkeypatch.setattr(keyring, "set_password", ring.set_password)
    return paths, ring


def _invoke(*flags, answer=None):
    return CliRunner().invoke(main.cli, ["uninstall", *flags], input=answer)


def test_service_removal_keeps_files_tokens_and_prints_versioned_recovery(installation, monkeypatch):
    paths, ring = installation
    daemon = DaemonServiceManager(
        adapter=service_adapter(platform_name="darwin", uid=501, runner=FakeLaunchctl()),
        credentials=DaemonCredentialStore(paths.daemon_service_config_path, keyring_store=ring),
    )
    daemon.install(executable="/opt/apive", api_url="https://example.test", api_token="keep me")
    web = WebServiceManager(
        adapter=native_adapter(
            UserServiceDefinition.named("web", "Apive", paths.root / "out", paths.root / "err"),
            platform_name="darwin",
            uid=501,
            runner=FakeLaunchctl(),
        ),
        path=paths.web_service_config_path,
    )
    web.adapter.unit_path.touch()
    web.path.write_text(json.dumps({"version": 1, "host": "127.0.0.1", "port": 8765, "data_root": str(paths.root)}))
    monkeypatch.setattr(WebServiceManager, "current", lambda: web)
    monkeypatch.setattr(DaemonServiceManager, "current", lambda: daemon)
    paths.local_agent_lock_path.write_text('{"pid": 0}')
    paths.db_path.with_suffix(".db.lock").touch()
    result = _invoke("--yes")
    assert result.exit_code == 0, result.output
    assert "uv tool uninstall apive" in result.output and "uvx --python 3.12 --from 'apive==" in result.output
    assert "apive backup list" in result.output
    assert not paths.local_agent_lock_path.exists() and not paths.db_path.with_suffix(".db.lock").exists()
    assert not daemon.adapter.unit_path.exists() and not web.installed()
    assert daemon.environment()["APIVE_API_TOKEN"] == "keep me"
    assert paths.web_service_config_path.is_file() and paths.device_path.is_file()
    assert paths.db_path.read_text() == "keep" and paths.cache_dir.is_dir()
    assert "keep me" not in result.output


def test_only_cache_is_disposable_without_purge(installation):
    paths, _ = installation
    assert _invoke("--yes", "--clear-cache").exit_code == 0
    assert paths.db_path.exists() and not paths.cache_dir.exists()


@pytest.mark.parametrize("exclusive", [True, False])
def test_purge_and_stale_cleanup_refuse_active_shared_or_exclusive_storage(installation, exclusive):
    paths, _ = installation
    lock = RecoveryPoints.for_config(AppConfig()).lock()
    lock.acquire(exclusive=exclusive)
    try:
        result = _invoke("--yes", "--purge-data", "--confirm-purge-data")
        assert result.exit_code == 1 and "active" in result.output
        assert paths.db_path.read_text() == "keep"
        result = _invoke("--yes")
        assert "foreground" in result.output
        assert all(path.is_file() for path in lock.paths)
    finally:
        lock.release()


def test_purge_refuses_a_running_daemon(installation):
    paths, _ = installation
    paths.local_agent_lock_path.write_text(json.dumps({"pid": os.getpid()}))
    assert _invoke("--yes", "--purge-data", "--confirm-purge-data").exit_code == 1
    result = _invoke("--yes")
    assert "foreground daemon" in result.output
    assert paths.db_path.exists() and paths.local_agent_lock_path.exists()


def test_preview_and_purge_target_only_exact_accounts_and_owned_paths(installation):
    paths, ring = installation
    server = "https://cloud.example"
    daemon = DaemonCredentialStore(paths.daemon_service_config_path, keyring_store=ring)
    daemon.save(api_url=server, api_token="retained until purge")
    held = DeviceCredentialStore(paths.device_credentials_path, server=server, keyring_store=ring)
    held.set("wiki", {"pat": "secret wiki"}, site=None)
    held.set_site(CredentialSite("jira", "https://issues.example"), {"pat": "secret issues"}, source_id="issues")
    held.hold_session("sso", "jira", "https://jira.example", "secret cookie")
    ring.set_password(KEYRING_SERVICE, keyring_account(paths.data_dir), "secret master")
    ring.set_password("memforge-teams-session", "default", "secret teams")
    ring.set_password(JIRA_KEYCHAIN_SERVICE, "https://jira.example", "secret jira")
    origin = "https://jira.example:8100"
    profile = jira_profile_dir(paths.browser_profiles_dir / "jira", origin)
    profile.mkdir(parents=True)
    (profile / ".apive-origin").write_text(origin)
    ring.set_password(JIRA_KEYCHAIN_SERVICE, origin, "secret profile")
    before = ring.values.copy()
    ring.set_password(JIRA_KEYCHAIN_SERVICE, "https://other.example", "unrelated")
    result = _invoke("--yes", "--purge-data")
    assert result.exit_code == 1 and "--confirm-purge-data" in result.output
    assert "host-wide Teams session" in result.output and "origin-shared" in result.output
    assert str(paths.db_path.parent) in result.output
    for (service, account), secret in before.items():
        assert service in result.output and account in result.output and secret not in result.output
    assert _invoke("--purge-data", answer="wrong\n").exit_code == 1
    assert paths.db_path.is_file() and set(before).issubset(ring.values)
    result = _invoke("--purge-data", answer="DELETE APIVE DATA\n")
    assert result.exit_code == 0, result.output
    assert not paths.db_path.exists() and not paths.daemon_service_config_path.exists()
    assert not paths.browser_profiles_dir.exists() and not paths.device_credentials_path.exists()
    assert (paths.root / "other.txt").read_text() == "unrelated"
    assert ring.values == {(JIRA_KEYCHAIN_SERVICE, "https://other.example"): "unrelated"}


def test_confirmed_purge_keeps_keyring_and_does_not_follow_directory_symlinks(installation):
    paths, ring = installation
    ring.set_password("memforge-teams-session", "default", "other install")
    external = paths.root.parent / "shared-profile"
    external.mkdir()
    (external / "other").touch()
    paths.browser_profiles_dir.symlink_to(external)
    result = _invoke("--purge-data", "--yes", "--confirm-purge-data", "--keep-keyring")
    assert result.exit_code == 0, result.output
    assert not paths.db_path.exists() and (external / "other").is_file()
    assert (paths.root / "other.txt").is_file()
    assert ring.get_password("memforge-teams-session", "default") == "other install"


def test_unknown_lock_override_is_not_deleted(installation, monkeypatch):
    paths, _ = installation
    target = paths.root / "other.txt"
    monkeypatch.setenv("APIVE_LOCAL_AGENT_LOCK", str(target))
    result = _invoke("--purge-data", "--yes", "--confirm-purge-data", "--keep-keyring")
    assert result.exit_code == 1
    assert "Cannot verify" in result.output
    assert target.read_text() == "unrelated" and paths.db_path.exists()


def test_storage_lock_symlink_does_not_remove_its_target(installation):
    paths, _ = installation
    target = paths.root / "other.txt"
    paths.db_path.with_suffix(".db.lock").symlink_to(target)
    result = _invoke("--yes")
    assert result.exit_code == 1 and "symbolic link" in result.output
    assert target.read_text() == "unrelated"
