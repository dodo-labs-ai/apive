"""Install and manage the local agent as an operating-system user service."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any, Protocol, Sequence

from apive.paths import resolve_paths
from apive.private_file import atomic_write as _atomic_write
from apive.service.user_service import (
    CommandRunner,
    UserServiceDefinition,
    UserServiceAdapter,
    UserLaunchSpec,
    UserServiceError as DaemonServiceError,
    LaunchdUserService as _LaunchdUserService,
    SystemdUserService as _SystemdUserService,
    LaunchdServiceSnapshot as LaunchdServiceSnapshot,
    SystemdServiceSnapshot as SystemdServiceSnapshot,
    DEFAULT_RUNTIME_PATHS as DEFAULT_RUNTIME_PATHS,
    LAUNCHD_STATE_POLL_SECONDS as LAUNCHD_STATE_POLL_SECONDS,
    LAUNCHD_UNLOAD_TIMEOUT_SECONDS as LAUNCHD_UNLOAD_TIMEOUT_SECONDS,
    _default_command_runner,
    native_adapter,
)

LAUNCHD_LABEL = "com.apive.local-daemon"
SYSTEMD_UNIT_NAME = "apive-local-daemon.service"
KEYRING_SERVICE = "apive-local-daemon"
SERVICE_CONFIG_VERSION = 1


@dataclass(frozen=True)
class DaemonServicePaths:
    """User-owned files used by the daemon service."""

    config: Path
    stdout_log: Path
    stderr_log: Path

    @classmethod
    def for_home(cls, home: Path) -> DaemonServicePaths:
        paths = resolve_paths(home=home)
        return cls(
            config=paths.daemon_service_config_path,
            stdout_log=paths.logs_dir / "local-agent-daemon.stdout.log",
            stderr_log=paths.logs_dir / "local-agent-daemon.stderr.log",
        )

    @property
    def definition(self) -> UserServiceDefinition:
        return UserServiceDefinition.named("local-daemon", "Apive local agent daemon", self.stdout_log, self.stderr_log)


class LaunchdUserService(_LaunchdUserService):
    def __init__(
        self, *, home: Path, uid: int, paths: DaemonServicePaths, runner: CommandRunner = _default_command_runner
    ) -> None:
        super().__init__(home=home, uid=uid, paths=paths.definition, runner=runner)


class SystemdUserService(_SystemdUserService):
    def __init__(
        self, *, home: Path, paths: DaemonServicePaths, runner: CommandRunner = _default_command_runner
    ) -> None:
        super().__init__(home=home, paths=paths.definition, runner=runner)


class DaemonLaunchSpec(UserLaunchSpec):
    """The managed daemon reads credentials on startup from the user keyring."""

    @classmethod
    def for_executable(cls, executable: str, *, inherited_path: str | None = None) -> DaemonLaunchSpec:
        return super().for_executable(executable, inherited_path=inherited_path, arguments=("daemon", "_run"))


@dataclass(frozen=True)
class StoredDaemonTarget:
    """Non-secret target configuration plus an optional keyring reference."""

    api_url: str
    keyring_account: str | None
    edition: str | None = None


@dataclass(frozen=True)
class DaemonCredentialSnapshot:
    """Restorable credential state used while replacing a service definition."""

    target: StoredDaemonTarget
    api_token: str | None


class SecretStore(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...

    def set_password(self, service: str, username: str, password: str) -> None: ...

    def delete_password(self, service: str, username: str) -> None: ...


def _system_keyring() -> SecretStore:
    try:
        import keyring
    except ImportError as exc:  # pragma: no cover - declared runtime dependency
        raise DaemonServiceError("The keyring package is required to install the daemon service.") from exc
    return keyring


class DaemonCredentialStore:
    """Keep target metadata on disk and its bearer token in the OS keyring."""

    def __init__(self, path: Path, *, keyring_store: SecretStore | None = None) -> None:
        self.path = path
        self._keyring = keyring_store

    @property
    def keyring(self) -> SecretStore:
        if self._keyring is None:
            self._keyring = _system_keyring()
        return self._keyring

    @staticmethod
    def _account(api_url: str) -> str:
        return hashlib.sha256(api_url.encode("utf-8")).hexdigest()

    def save(
        self,
        *,
        api_url: str,
        api_token: str | None,
        edition: str | None = None,
    ) -> StoredDaemonTarget:
        normalized_url = api_url.rstrip("/")
        account = self._account(normalized_url) if api_token else None
        previous = self.load() if self.path.exists() else None
        previous_token = None
        if previous is not None and account and previous.keyring_account == account:
            try:
                previous_token = self.keyring.get_password(KEYRING_SERVICE, account)
            except Exception as exc:
                raise DaemonServiceError(
                    "Could not read the existing daemon API token from the operating-system keyring."
                ) from exc
            if not previous_token:
                raise DaemonServiceError("The existing daemon API token is missing from the operating-system keyring.")
        if account is not None:
            try:
                self.keyring.set_password(KEYRING_SERVICE, account, api_token)
            except Exception as exc:
                raise DaemonServiceError("Could not save the Apive API token in the operating-system keyring.") from exc
        payload = {
            "version": SERVICE_CONFIG_VERSION,
            "api_url": normalized_url,
            "keyring_account": account,
        }
        if edition:
            payload["edition"] = edition
        try:
            _atomic_write(
                self.path,
                json.dumps(payload, indent=2, sort_keys=True).encode("utf-8") + b"\n",
            )
        except Exception as exc:
            credential_rollback_error: Exception | None = None
            if account is not None:
                try:
                    if previous_token is not None:
                        self.keyring.set_password(KEYRING_SERVICE, account, previous_token)
                    elif previous is None or previous.keyring_account != account:
                        self.keyring.delete_password(KEYRING_SERVICE, account)
                except Exception as rollback_error:
                    credential_rollback_error = rollback_error
            detail = f"Could not write daemon service config: {self.path}"
            if credential_rollback_error is not None:
                detail += f"; credential rollback failed: {credential_rollback_error}"
            raise DaemonServiceError(detail) from exc
        return StoredDaemonTarget(api_url=normalized_url, keyring_account=account, edition=edition)

    def load(self) -> StoredDaemonTarget:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise DaemonServiceError("The daemon service is not configured. Run `apive daemon install`.") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise DaemonServiceError(f"Could not read daemon service config: {self.path}") from exc
        if not isinstance(payload, dict) or payload.get("version") != SERVICE_CONFIG_VERSION:
            raise DaemonServiceError(f"Unsupported daemon service config: {self.path}")
        api_url = str(payload.get("api_url") or "").strip().rstrip("/")
        account = payload.get("keyring_account")
        edition = payload.get("edition")
        if (
            not api_url
            or (account is not None and not isinstance(account, str))
            or (edition is not None and edition not in {"oss", "cloud"})
        ):
            raise DaemonServiceError(f"Invalid daemon service config: {self.path}")
        return StoredDaemonTarget(api_url=api_url, keyring_account=account, edition=edition)

    def environment(self) -> dict[str, str]:
        target = self.load()
        environment = {"APIVE_API_URL": target.api_url}
        if target.edition:
            environment["APIVE_EDITION"] = target.edition
        if target.keyring_account:
            try:
                token = self.keyring.get_password(KEYRING_SERVICE, target.keyring_account)
            except Exception as exc:
                raise DaemonServiceError(
                    "Could not read the Apive API token from the operating-system keyring."
                ) from exc
            if not token:
                raise DaemonServiceError(
                    "The daemon API token is missing from the operating-system keyring. "
                    "Run `apive daemon install` again."
                )
            environment["APIVE_API_TOKEN"] = token
        return environment

    def snapshot(self) -> DaemonCredentialSnapshot | None:
        if not self.path.exists():
            return None
        target = self.load()
        token = None
        if target.keyring_account:
            try:
                token = self.keyring.get_password(KEYRING_SERVICE, target.keyring_account)
            except Exception as exc:
                raise DaemonServiceError(
                    "Could not read the existing daemon API token from the operating-system keyring."
                ) from exc
            if not token:
                raise DaemonServiceError("The existing daemon API token is missing from the operating-system keyring.")
        return DaemonCredentialSnapshot(target=target, api_token=token)

    def delete_secret(self, target: StoredDaemonTarget, *, strict: bool = True) -> None:
        if not target.keyring_account:
            return
        try:
            self.keyring.delete_password(KEYRING_SERVICE, target.keyring_account)
        except Exception as exc:
            if exc.__class__.__name__ == "PasswordDeleteError":
                return
            if strict:
                raise DaemonServiceError(
                    "Could not delete the daemon API token from the operating-system keyring."
                ) from exc

    def restore(self, snapshot: DaemonCredentialSnapshot | None) -> None:
        current = self.load() if self.path.exists() else None
        if snapshot is None:
            self.delete(strict=True)
            return
        self.save(
            api_url=snapshot.target.api_url,
            api_token=snapshot.api_token,
            edition=snapshot.target.edition,
        )
        if current is not None and current.keyring_account != snapshot.target.keyring_account:
            self.delete_secret(current, strict=True)

    def delete(self, *, strict: bool = True) -> None:
        try:
            target = self.load()
        except DaemonServiceError:
            self.path.unlink(missing_ok=True)
            return
        if target.keyring_account:
            self.delete_secret(target, strict=strict)
        self.path.unlink(missing_ok=True)


def service_adapter(
    *,
    platform_name: str | None = None,
    home: Path | None = None,
    uid: int | None = None,
    runner: CommandRunner = _default_command_runner,
) -> UserServiceAdapter:
    """Return the native user-service adapter for this operating system."""

    return native_adapter(
        DaemonServicePaths.for_home(home or Path.home()).definition,
        platform_name=platform_name,
        home=home,
        uid=uid,
        runner=runner,
    )


def _replacement_failure(
    operation: str,
    original: BaseException,
    rollback_errors: Sequence[BaseException],
) -> DaemonServiceError:
    detail = f"{operation} failed: {original}"
    if rollback_errors:
        detail += "; rollback failed: " + "; ".join(str(error) for error in rollback_errors)
    return DaemonServiceError(detail)


class DaemonServiceReplacement:
    """In-memory replacement transaction retained until setup verification commits."""

    def __init__(
        self,
        *,
        manager: DaemonServiceManager,
        service_snapshot: Any,
        credential_snapshot: DaemonCredentialSnapshot | None,
        current_target: StoredDaemonTarget,
    ) -> None:
        self._manager = manager
        self._service_snapshot = service_snapshot
        self._credential_snapshot = credential_snapshot
        self._current_target = current_target
        self._finalized = False

    def commit(self) -> None:
        if self._finalized:
            raise DaemonServiceError("The daemon service replacement is already finalized.")
        if (
            self._credential_snapshot is not None
            and self._credential_snapshot.target.keyring_account != self._current_target.keyring_account
        ):
            self._manager.credentials.delete_secret(self._credential_snapshot.target)
        self._finalized = True

    def rollback(self) -> None:
        if self._finalized:
            raise DaemonServiceError("The daemon service replacement is already finalized.")
        rollback_errors: list[BaseException] = []
        try:
            self._manager.credentials.restore(self._credential_snapshot)
        except Exception as exc:
            rollback_errors.append(exc)
        if not rollback_errors:
            try:
                self._manager.adapter.restore(self._service_snapshot)
            except Exception as exc:
                rollback_errors.append(exc)
        if rollback_errors:
            raise _replacement_failure("Daemon service rollback", rollback_errors[0], rollback_errors[1:])
        self._finalized = True


class DaemonServiceManager:
    """Own credentials and native user-service lifecycle behind one interface."""

    def __init__(self, *, adapter: UserServiceAdapter, credentials: DaemonCredentialStore) -> None:
        self.adapter = adapter
        self.credentials = credentials

    @classmethod
    def current(cls) -> DaemonServiceManager:
        home = Path.home()
        paths = DaemonServicePaths.for_home(home)
        return cls(
            adapter=service_adapter(home=home),
            credentials=DaemonCredentialStore(paths.config),
        )

    def configured_target(self) -> StoredDaemonTarget | None:
        """Read the installed service's destination without accessing the keyring."""
        return self.credentials.load() if self.credentials.path.exists() else None

    def replace(
        self,
        *,
        executable: str,
        api_url: str,
        api_token: str | None,
        edition: str | None = None,
    ) -> DaemonServiceReplacement:
        launch = DaemonLaunchSpec.for_executable(executable)
        service_snapshot = self.adapter.snapshot()
        credential_snapshot = self.credentials.snapshot()
        current_target = self.credentials.save(api_url=api_url, api_token=api_token, edition=edition)
        try:
            self.adapter.apply(launch)
        except Exception as apply_error:
            rollback_errors: list[BaseException] = []
            try:
                self.credentials.restore(credential_snapshot)
            except Exception as exc:
                rollback_errors.append(exc)
            if not rollback_errors:
                try:
                    self.adapter.restore(service_snapshot)
                except Exception as exc:
                    rollback_errors.append(exc)
            raise _replacement_failure("Daemon service replacement", apply_error, rollback_errors) from apply_error
        return DaemonServiceReplacement(
            manager=self,
            service_snapshot=service_snapshot,
            credential_snapshot=credential_snapshot,
            current_target=current_target,
        )

    def install(
        self,
        *,
        executable: str,
        api_url: str,
        api_token: str | None,
        edition: str | None = None,
    ) -> dict[str, Any]:
        replacement = self.replace(
            executable=executable,
            api_url=api_url,
            api_token=api_token,
            edition=edition,
        )
        try:
            replacement.commit()
        except Exception as commit_error:
            rollback_errors: list[BaseException] = []
            try:
                replacement.rollback()
            except Exception as exc:
                rollback_errors.append(exc)
            raise _replacement_failure("Daemon service commit", commit_error, rollback_errors) from commit_error
        return self.status()

    def unregister(self) -> dict[str, Any]:
        """Remove only the native registration, preserving target and credentials."""
        self.adapter.uninstall()
        return self.status()

    def uninstall(self) -> dict[str, Any]:
        self.adapter.uninstall()
        self.credentials.delete()
        return self.status()

    def start(self) -> dict[str, Any]:
        self.adapter.start()
        return self.status()

    def stop(self) -> dict[str, Any]:
        self.adapter.stop()
        return self.status()

    def restart(self) -> dict[str, Any]:
        self.adapter.restart()
        return self.status()

    def status(self) -> dict[str, Any]:
        payload = self.adapter.status()
        payload["configured"] = self.credentials.path.exists()
        return payload

    def environment(self) -> dict[str, str]:
        return self.credentials.environment()

    def logs(self, *, lines: int, follow: bool) -> int:
        return self.adapter.logs(lines=lines, follow=follow)
