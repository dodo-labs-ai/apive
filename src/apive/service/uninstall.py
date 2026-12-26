"""Preview an explicit installation inventory and remove it under exclusive ownership."""

from __future__ import annotations

import shutil
import sys
from contextlib import closing, suppress
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import click

from apive.local_agent.service import KEYRING_SERVICE as DAEMON_KEYRING
from apive.local_agent.service import DaemonCredentialStore, DaemonServiceManager
from apive.paths import ApivePaths, resolve_paths
from apive.server.web_service import WebServiceManager
from apive.sources.secrets import KEYRING_SERVICE, keyring_account
from apive.storage.recovery_points import DataRootBusy, DataRootLock, RecoveryPoints

if TYPE_CHECKING:
    from apive.config import AppConfig


class Account(NamedTuple):
    service: str
    name: str
    scope: str


def _accounts(paths: ApivePaths) -> list[Account]:
    from apive.auth.jira_browser_session import JIRA_KEYCHAIN_SERVICE, jira_profile_dir
    from apive.auth.teams_auth import KEYCHAIN_SERVICE, KEYCHAIN_USERNAME
    from apive.local_agent.device_credentials import DeviceCredentialStore

    accounts = {
        Account(KEYRING_SERVICE, keyring_account(paths.data_dir), "this data root"),
        Account(KEYCHAIN_SERVICE, KEYCHAIN_USERNAME, "host-wide Teams session"),
    }
    if paths.daemon_service_config_path.is_file():
        target = DaemonCredentialStore(paths.daemon_service_config_path).load()
        if target.keyring_account:
            accounts.add(Account(DAEMON_KEYRING, target.keyring_account, f"daemon target {target.api_url}"))
    origins = set()
    try:
        for service, name in DeviceCredentialStore.keyring_accounts(paths.device_credentials_path):
            accounts.add(Account(service, name, "device credential"))
            if "#jira:" in name:
                origins.add(name.partition("#jira:")[2])
            elif "#jira@" in name:
                origins.add(name.partition("#jira@")[2].rsplit("/", 1)[0])
    except ValueError as exc:
        raise click.ClickException(f"{exc} Restore the credential index or use --keep-keyring.") from exc
    profiles = paths.browser_profiles_dir / "jira"
    if not profiles.is_symlink() and not paths.browser_profiles_dir.is_symlink():
        for marker in profiles.glob("*/.apive-origin"):
            if marker.is_symlink() or marker.parent.is_symlink():
                continue
            origin = marker.read_text(encoding="utf-8").strip()
            if jira_profile_dir(profiles, origin) == marker.parent:
                origins.add(origin)
    accounts.update(Account(JIRA_KEYCHAIN_SERVICE, origin, "origin-shared Jira session") for origin in origins)
    return sorted(accounts)


def _forget(accounts: list[Account]) -> None:
    if not accounts:
        return
    import keyring

    for service, account, _ in accounts:
        try:
            if keyring.get_password(service, account) is not None:
                keyring.delete_password(service, account)
        except Exception as exc:
            raise click.ClickException(
                f"Cannot remove {service} account {account}. Unlock the keyring or retry with --keep-keyring."
            ) from exc


def _inventory(paths: ApivePaths) -> list[Path]:
    """Avoid recursive removal of a shared home and of externally supplied paths."""
    directories = (
        paths.data_dir / "db",
        paths.data_dir / "vectors",
        paths.data_dir / "documents",
        paths.backups_dir,
        paths.receipts_dir,
        paths.secrets_dir,
        paths.logs_dir,
        paths.cache_dir,
        paths.browser_profiles_dir,
    )
    files = (
        paths.config_path,
        paths.cli_config_path,
        paths.manifest_path,
        paths.daemon_service_config_path,
        paths.web_service_config_path,
        paths.device_path,
        paths.device_credentials_path,
        paths.local_agent_state_path,
        paths.workspace_bindings_path,
    )
    approved_names = {
        "config.toml",
        "cli.toml",
        "manifest.json",
        "daemon-service.json",
        "web-service.json",
        "device.json",
        "device-credentials.json",
        "local-agent-state.json",
        "workspace-bindings.json",
    }
    candidates = [path for path in directories if path.is_dir() or path.is_symlink()]
    candidates.extend(path for path in files if path.name in approved_names and (path.is_file() or path.is_symlink()))
    return sorted(set(candidates))


def _daemon_active(path: Path) -> bool:
    from apive.local_agent.daemon_lock import _read_local_agent_lock
    from apive.service.process import pid_is_running

    if not path.exists():
        return False
    payload = _read_local_agent_lock(path)
    if path.is_symlink() or not payload or "pid" not in payload:
        raise click.ClickException(f"Cannot verify the daemon lock at {path}. Check the file before uninstalling.")
    return pid_is_running(payload["pid"])


def _storage_active(lock: DataRootLock) -> bool:
    probe = lock.probe()
    return probe.locked_exclusively or probe.locked_shared


def _unregister_services() -> None:
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return
    for manager in (WebServiceManager.current(), DaemonServiceManager.current()):
        if manager.adapter.unit_path.is_file():
            manager.unregister()


def _remove(path: Path, protected: set[Path]) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    elif any(entry.is_relative_to(path.resolve()) for entry in protected):
        for child in path.iterdir():
            if child.resolve() not in protected:
                _remove(child, protected)
        with suppress(OSError):
            path.rmdir()
    else:
        shutil.rmtree(path)


def _purge(paths: ApivePaths, lock: DataRootLock, inventory: list[Path], accounts: list[Account]) -> None:
    from apive.local_agent.daemon_lock import _acquire_local_agent_daemon_lock

    daemon_lock = _acquire_local_agent_daemon_lock(paths.local_agent_lock_path)
    if daemon_lock is None:
        raise click.ClickException("Stop the active daemon with `apive daemon stop` before purging data.")
    with closing(daemon_lock):
        try:
            lock.acquire(exclusive=True)
        except DataRootBusy as exc:
            raise click.ClickException(str(exc)) from exc
        try:
            protected = {*lock.paths, paths.local_agent_lock_path.resolve()}
            protected.update(path.with_name(path.name + ".owner") for path in lock.paths)
            _forget(accounts)
            for path in inventory:
                _remove(path, protected)
        finally:
            lock.release()


def remove_installation(
    config: AppConfig, *, yes: bool, clear_cache: bool, purge_data: bool, confirmed: bool, keep_keyring: bool
) -> None:
    paths = resolve_paths()
    lock = RecoveryPoints.for_config(config).lock(role="uninstall")
    if purge_data:
        if _storage_active(lock) or _daemon_active(paths.local_agent_lock_path):
            raise click.ClickException(
                "Stop all active Apive processes with `apive web stop` and `apive daemon stop` before purging data."
            )
        inventory = _inventory(paths)
        accounts = [] if keep_keyring else _accounts(paths)
        click.echo("Paths to remove")
        for path in sorted(set(inventory + [paths.local_agent_lock_path, *lock.paths])):
            if path.exists() or path.is_symlink():
                click.echo(f"  {path}")
        if accounts:
            click.echo("Keyring service\tAccount\tScope")
            for account in accounts:
                click.echo("\t".join(account))
        if yes and not confirmed:
            raise click.ClickException("Purging data with --yes also requires --confirm-purge-data.")
        if not yes and click.prompt("Type DELETE APIVE DATA to continue") != "DELETE APIVE DATA":
            raise click.Abort()
    elif not yes:
        click.confirm(
            "Remove both user services and clear cache?" if clear_cache else "Remove both user services?", abort=True
        )

    _unregister_services()
    if purge_data:
        _purge(paths, lock, inventory, accounts)
    elif clear_cache:
        _remove(paths.cache_dir, set())

    if _storage_active(lock):
        click.echo(
            "Apive still has this data open. Stop the foreground process before removing the executable.", err=True
        )
    else:
        for path in lock.paths:
            path.unlink(missing_ok=True)
    if _daemon_active(paths.local_agent_lock_path):
        click.echo("A foreground daemon is still running. Stop it before removing the executable.", err=True)
    else:
        paths.local_agent_lock_path.unlink(missing_ok=True)
    if purge_data:
        for directory in (paths.data_dir / "db", paths.data_dir / "vectors", paths.data_dir, paths.root):
            with suppress(OSError):
                directory.rmdir()
    else:
        click.echo("Apive data and credentials were preserved.")
