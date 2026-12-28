"""Explicit, recoverable replacement of a tool installation."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx
from packaging.version import Version

from apive.client.api_target import build_target, canonical_origin
from apive.client.tool_client import API_UNAVAILABLE_ERROR, ToolClient
from apive.config import AppConfig, load_config
from apive.local_agent.diagnostic_redaction import sanitize_diagnostic_text
from apive.local_agent.daemon_lock import _acquire_local_agent_daemon_lock, _read_local_agent_lock
from apive.local_agent.device_identity import DeviceIdentityStore, device_identity_path
from apive.local_agent.device_report import DeviceBrowserCapability, reported_device, status_timestamp
from apive.local_agent.service import DaemonServiceManager
from apive.local_agent.upgrade import (
    InstallMethod,
    InstallerError,
    ProgressSink,
    detect_install_environment,
    install_method,
    tool_python_executable,
    run_installer,
    shell_command,
)
from apive.paths import resolve_paths
from apive.release import installed_version
from apive.service.process import pid_is_running
from apive.service.user_service import UserServiceError
from apive.update_check import (
    EXPLICIT_TIMEOUT,
    RELEASE_NOTES_URL_TEMPLATE,
    docker_update_command,
    evaluate_update_availability,
    fetch_releases,
    read_cache,
    redact_index_url,
    resolve_package_index_url,
)

VERIFY_ENV_TIMEOUT_SECONDS = 60
VERIFY_CLI_TIMEOUT_SECONDS = 45


class UpdateFailure(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        next_step: str = "apive update --check",
        *,
        exit_code: int = 2,
        recovery: list[str] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.next_step = next_step
        self.exit_code = exit_code
        self.recovery = recovery or []


@dataclass(frozen=True)
class UpdatePlan:
    original_method: InstallMethod
    target_method: InstallMethod
    executable: Path
    python: Path
    current: str
    target: str
    latest_prerelease: str | None
    allow_pre: bool

    @property
    def command(self) -> list[str]:
        return self.target_method.install_command(self.target, prerelease=self.allow_pre)

    @property
    def reinstall(self) -> str:
        return shell_command(self.original_method.install_command(self.current))

    def summary(self, status: str) -> dict[str, Any]:
        return dict(
            ok=True,
            status=status,
            package=self.target_method.package,
            install_method=self.target_method.name,
            python=self.target_method.python,
            extras=list(self.target_method.extras),
            channel="prerelease" if Version(self.target).is_prerelease else "stable",
            current_version=self.current,
            target_version=self.target,
            latest_prerelease=self.latest_prerelease,
            update_available=Version(self.target) > Version(self.current),
            release_notes_url=RELEASE_NOTES_URL_TEMPLATE.format(version=self.target),
            installer_command=self.command,
        )


@dataclass
class UpdateResult:
    exit_code: int = 0
    payload: dict[str, Any] = field(default_factory=dict)
    backup_id: str | None = None
    health_verified: bool = False
    stopped: list[str] = field(default_factory=list)
    restarted: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    daemon_browser: DeviceBrowserCapability | None = None

    def as_dict(self) -> dict[str, Any]:
        return (
            dict(
                backup_id=self.backup_id,
                services_stopped=self.stopped,
                services_restarted=self.restarted,
                health_verified=self.health_verified,
                recovery_commands=[],
                **({"warnings": self.warnings} if self.warnings else {}),
            )
            | self.payload
        )


def _plan(requested: str | None, pre: bool, progress: Callable[[str], None] | None = None) -> UpdatePlan:
    env = detect_install_environment()
    try:
        pin = Version(requested) if requested is not None else None
    except ValueError as exc:
        raise UpdateFailure("invalid_version", f"Invalid Apive version {requested!r}.") from exc
    current = installed_version()
    method = env.method
    if env.kind not in ("uv_tool", "pipx") or method is None:
        if env.kind == "docker":
            cached = evaluate_update_availability(env.package, current, read_cache(env.package))
            action = docker_update_command(str(pin) if pin else cached.latest_version)
        elif env.kind == "uvx_cache":
            action = "uv tool install --python 3.12 apive"
        elif env.kind == "editable_checkout":
            action = "git pull && uv sync"
        else:
            action = "Update Apive manually with the package manager that installed it."
        raise UpdateFailure("unsupported_install", f"Cannot update this {env.kind} installation in place.", action)
    if env.executable == Path(sys.executable):
        raise UpdateFailure("missing_executable", "Cannot locate the installed Apive CLI.", "apive update --check")
    if not shutil.which(method.name):
        raise UpdateFailure(
            "missing_installer", f"Install {method.name} or add it to PATH.", f"{method.name} --version"
        )
    if progress:
        progress("Checking for updates…")
    try:
        releases, versions = fetch_releases(method.package, timeout=EXPLICIT_TIMEOUT, installer=method.index_installer)
    except (OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
        index = redact_index_url(resolve_package_index_url(method.index_installer))
        if isinstance(exc, httpx.HTTPStatusError):
            message = f"Package index {index} returned HTTP {exc.response.status_code} for {method.package}."
        else:
            setting = "UV_DEFAULT_INDEX" if method.index_installer == "uv" else "PIP_INDEX_URL"
            reason = (
                "Request timed out" if isinstance(exc, (httpx.TimeoutException, TimeoutError)) else type(exc).__name__
            )
            message = (
                f"Cannot reach package index {index} ({reason}). Check your network or proxy (HTTPS_PROXY) "
                f"or configure a mirror with {setting} or APIVE_PYPI_INDEX_URL."
            )
        raise UpdateFailure("release_check_failed", message, exit_code=1) from exc
    except ValueError as exc:
        raise UpdateFailure("release_check_failed", f"Cannot read package releases. {exc}", exit_code=1) from exc
    target = (
        next((str(v) for v in versions if v == pin), None)
        if pin
        else (releases.latest_prerelease if pre else releases.latest_stable)
    )
    if not target:
        raise UpdateFailure(
            "release_unavailable",
            f"No installable {method.package} release for {pin or 'stable'}.",
            "apive update --check --pre",
            exit_code=1,
        )
    if pin and pin < Version(current):
        raise UpdateFailure(
            "downgrade_refused",
            f"Refusing to downgrade {current} to {target}. "
            "Use apive restore for local data recovery or apive upgrade to match a remote server.",
        )
    return UpdatePlan(
        method,
        method,
        env.executable or Path(sys.argv[0]),
        tool_python_executable(env),
        current,
        target,
        releases.latest_prerelease,
        pre or Version(target).is_prerelease,
    )


@dataclass(frozen=True)
class _LocalServer:
    points: Any
    db_path: Path
    backup_reason: str
    schema: int
    manager: Any
    wait_for_health: Callable[..., Any]


def _load_full_package_runtime(config: AppConfig, native: bool) -> _LocalServer:
    from apive.server.web_service import WebServiceManager, WebServiceError, _wait_for_health
    from apive.storage.database.migrations import latest_schema_version
    from apive.storage.manifest import UpgradeError, read_manifest
    from apive.storage.recovery_points import PRE_UPDATE, RecoveryPointError, RecoveryPoints, local_schema_version

    path = Path(config.storage.db_path)
    head = latest_schema_version()
    try:
        points = RecoveryPoints.for_config(config)
        points.refuse_interrupted_restore()
        read_manifest(Path(config.base_dir))
        schema = local_schema_version(path)
        if schema is None or schema > head:
            raise UpgradeError(f"Cannot safely update {path} with schema {schema} (supported through {head}).")
        manager = WebServiceManager.current() if native else None
    except (UpgradeError, RecoveryPointError, WebServiceError, OSError) as exc:
        raise UpdateFailure("local_data_unavailable", str(exc), "apive doctor") from exc
    return _LocalServer(points, path, PRE_UPDATE, head, manager, _wait_for_health)


def _service_needs_quiesce(status: dict) -> bool:
    if status.get("platform") == "systemd":
        return status.get("state") in {"active", "activating", "reloading", "deactivating"}
    return bool(status.get("loaded"))


def _inspect(name: str, manager: Any, executable: Path, config: AppConfig) -> dict:
    if manager is None:
        return {}
    guidance = f"Rerun with the {name} service environment or reinstall it with `apive {name} install`."
    try:
        status = manager.status()
        if not (status.get("installed") or status.get("loaded")):
            return {}
        launch = manager.adapter.registered_launch()
    except (OSError, UserServiceError) as exc:
        raise UpdateFailure("invalid_registration", str(exc), guidance) from exc
    if not launch or launch.arguments[:1] != (name,):
        raise UpdateFailure("invalid_registration", f"Cannot verify the registered {name} command.", guidance)
    if Path(launch.executable).resolve() != executable.resolve():
        raise UpdateFailure(
            "executable_mismatch",
            f"The {name} service runs {launch.executable}, but the CLI runs {executable}.",
            guidance,
        )
    cli = resolve_paths()
    service = resolve_paths(env=launch.environment)
    if name == "daemon":
        paths = {
            "APIVE_DAEMON_SERVICE_CONFIG": (service.daemon_service_config_path, cli.daemon_service_config_path),
            "APIVE_LOCAL_AGENT_LOCK": (service.local_agent_lock_path, cli.local_agent_lock_path),
            "APIVE_LOCAL_AGENT_STATE": (service.local_agent_state_path, cli.local_agent_state_path),
            "device.json": (service.device_path, cli.device_path),
        }
    else:
        port = status.get("port")
        if type(port) is not int or not 1 <= port <= 65535:
            raise UpdateFailure("invalid_registration", "Invalid web service port.", guidance)
        try:
            web = load_config(env=launch.environment, include_generation=False)
        except (ValueError, OSError, TypeError, AttributeError) as exc:
            raise UpdateFailure("invalid_registration", f"Cannot load the web configuration. {exc}", guidance) from exc
        paths = {
            "APIVE_HOME": (web.base_dir, config.base_dir, status.get("data_root") or config.base_dir),
            "APIVE_STORAGE_DB_PATH": (web.storage.db_path, config.storage.db_path),
            "APIVE_STORAGE_CHROMA_PATH": (web.storage.chroma_path, config.storage.chroma_path),
            "APIVE_STORAGE_DOCS_PATH": (web.storage.docs_path, config.storage.docs_path),
            "APIVE_CONFIG_PATH": (web.config_path or service.config_path, config.config_path or cli.config_path),
        }
    differences = []
    for key, locations in paths.items():
        resolved = list(dict.fromkeys(str(Path(p).resolve()) for p in locations))
        if len(resolved) > 1:
            differences.append(f"{key} ({' vs '.join(resolved)})")
    if differences:
        raise UpdateFailure(
            "path_mismatch",
            f"The {name} service and CLI paths differ. " + ", ".join(differences),
            guidance,
        )
    return status


def _daemon_active() -> bool:
    return pid_is_running((_read_local_agent_lock() or {}).get("pid"))


@dataclass
class _Services:
    server: _LocalServer | None
    daemon: DaemonServiceManager | None
    web_status: dict
    daemon_status: dict

    @property
    def web(self):
        return self.server.manager if self.server else None

    @property
    def active(self) -> list[str]:
        return [
            name
            for name, status in (("daemon", self.daemon_status), ("web", self.web_status))
            if _service_needs_quiesce(status)
        ]

    @classmethod
    def inspect(cls, plan: UpdatePlan, config: AppConfig) -> _Services:
        native = sys.platform in {"darwin", "linux"}
        server = _load_full_package_runtime(config, native) if plan.target_method.package == "apive" else None
        daemon = DaemonServiceManager.current() if native else None
        daemon_status = _inspect("daemon", daemon, plan.executable, config)
        web_status = _inspect("web", server.manager, plan.executable, config) if server else {}
        services = cls(server, daemon, web_status, daemon_status)
        if _daemon_active() and "daemon" not in services.active:
            raise UpdateFailure("daemon_busy", "Stop the foreground daemon before updating.", "apive daemon status")
        if server:
            probe = server.points.lock().probe()
            owner = probe.owner or {}
            if probe.locked_shared or (
                probe.locked_exclusively
                and not (
                    "web" in services.active
                    and owner.get("role") == "web"
                    and (web_status.get("pid") is None or web_status["pid"] == owner.get("pid"))
                )
            ):
                raise UpdateFailure(
                    "storage_busy",
                    f"Stop the foreground process using {config.base_dir} before updating.",
                    "apive web status",
                )
        return services

    def stop(self, result: UpdateResult, daemon: _DaemonCheck | None, progress: Callable[[str], None]) -> None:
        for name in self.active:
            manager = getattr(self, name)
            progress(f"Stopping {name} service…")
            try:
                manager.stop()
            except KeyboardInterrupt:
                # The stop request may have succeeded before the manager read back its status.
                result.stopped.append(name)
                raise
            result.stopped.append(name)
            deadline = time.monotonic() + (5 if name == "daemon" else 10)
            while True:
                status = manager.status()
                stopped = (
                    status.get("state") in {"inactive", "failed"}
                    if status.get("platform") == "systemd"
                    else not status.get("loaded")
                )
                if name == "web":
                    probe = self.server.points.lock().probe()
                    idle = not (probe.locked_shared or probe.locked_exclusively)
                else:
                    idle = not _daemon_active()
                if stopped and idle:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out stopping the {name} service.")
                time.sleep(0.1)
            if name == "daemon" and daemon:
                daemon.capture_baseline()

    def acquire_locks(self, locks: ExitStack) -> None:
        if self.server:
            lock = self.server.points.lock(role="update")
            lock.acquire(exclusive=True)
            locks.callback(lock.release)
        daemon_lock = _acquire_local_agent_daemon_lock()
        if daemon_lock is None:
            raise RuntimeError("Another daemon started during replacement.")
        locks.callback(daemon_lock.close)
        if self.server:
            from apive.storage.recovery_points import local_schema_version

            self.server.points.refuse_interrupted_restore()
            schema = local_schema_version(self.server.db_path)
            if schema is None or schema > self.server.schema:
                raise RuntimeError("The local database is unreadable or newer than this installation.")

    def backup(self, result: UpdateResult, progress: Callable[[str], None]) -> None:
        server = self.server
        if server and server.db_path.is_file():
            progress("Creating and verifying recovery point…")
            point = server.points.create(server.backup_reason)
            try:
                server.points.verify_point(point.id, readable_schema_version=server.schema)
            except BaseException:
                shutil.rmtree(point.path, ignore_errors=True)
                raise
            result.backup_id = point.id
            server.points.prune(server.backup_reason, keep=frozenset({point.id}))


@dataclass
class _DaemonCheck:
    client: ToolClient
    device_id: str
    local: bool
    require_browser: bool
    baseline: datetime | None = None

    @classmethod
    def prepare(cls, services: _Services, *, require_browser: bool) -> _DaemonCheck:
        manager = services.daemon
        target = manager.configured_target()
        if not target:
            raise UpdateFailure("daemon_unconfigured", "The daemon has no configured destination.", "apive setup")
        origin = canonical_origin(target.api_url)
        parsed = urlsplit(origin)
        local = (
            parsed.scheme == "http"
            and parsed.hostname in {"localhost", "127.0.0.1"}
            and (parsed.port or 80) == services.web_status.get("port")
        )
        env = manager.environment()
        device_id = DeviceIdentityStore(device_identity_path()).ensure().device_id
        # The device status route is host-level for both editions, including
        # registrations predating the stored edition.
        client = ToolClient(
            target=build_target(origin=origin, edition=env.get("APIVE_EDITION") or "oss"),
            api_token=env.get("APIVE_API_TOKEN"),
            timeout_seconds=2,
        )
        return cls(client, device_id, local, require_browser)

    def capture_baseline(self) -> None:
        """Read the final heartbeat while the old daemon is stopped and the web service still runs."""
        try:
            status = self.client.get_local_agent_status()
        except (OSError, httpx.HTTPError):
            if self.require_browser:
                raise
            return
        device = reported_device(status, self.device_id)
        self.baseline = status_timestamp(device.get("last_seen_at")) if device else None
        if self.require_browser and (status.get("error") or "devices" not in status or (device and not self.baseline)):
            raise RuntimeError("Cannot verify the daemon heartbeat before enabling browser support.")

    def _browser_ready(self, device: dict) -> bool:
        if not self.require_browser or device.get("browser") is None:
            return True
        return DeviceBrowserCapability.from_payload(device["browser"]).packages_installed

    def start(self, manager: DaemonServiceManager, version: str, result: UpdateResult) -> None:
        manager.start()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if manager.status().get("running"):
                status = self.client.get_local_agent_status()
                if (
                    not self.require_browser
                    and status.get("error") == API_UNAVAILABLE_ERROR
                    and not self.local
                    and _daemon_active()
                ):
                    result.warnings.append(
                        "The daemon is running. Check its version when the remote server is reachable."
                    )
                    break
                device = reported_device(status, self.device_id) or {}
                seen = status_timestamp(device.get("last_seen_at"))
                if (
                    device.get("status") == "online"
                    and device.get("version") == version
                    and seen
                    and (self.baseline is None or seen > self.baseline)
                    and self._browser_ready(device)
                ):
                    if self.require_browser:
                        result.health_verified = True
                        if device.get("browser") is not None:
                            result.daemon_browser = DeviceBrowserCapability.from_payload(device["browser"])
                    break
            time.sleep(0.25)
        else:
            raise TimeoutError(f"The daemon did not report Apive {version} after restart.")
        result.restarted.append("daemon")


def _installer_detail(exc: Exception) -> str:
    if isinstance(exc, InstallerError):
        return f"{exc} {exc.stderr or exc.stdout}".strip()
    return sanitize_diagnostic_text(str(exc))


def _verification_probe(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command, timeout=timeout, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{command[0]} timed out after {exc.timeout} seconds.") from None
    except (OSError, ValueError) as exc:
        raise RuntimeError(sanitize_diagnostic_text(str(exc))) from None


def _verify_environment(plan: UpdatePlan, method: InstallMethod, expected: str, *, check_imports: bool) -> None:
    """Check the installed environment independently of modules loaded by the running CLI."""
    script = (
        "import sys, importlib.metadata as metadata\n"
        "if metadata.version(sys.argv[1]) != sys.argv[2]: raise SystemExit('distribution version mismatch')\n"
    )
    if check_imports:
        script += "import apive\n"
        if "browser" in method.extras:
            script += "import playwright.sync_api, browser_cookie3\n"
    probe = _verification_probe(
        [str(plan.python), "-I", "-c", script, method.package, expected],
        VERIFY_ENV_TIMEOUT_SECONDS,
    )
    if probe.returncode:
        detail = sanitize_diagnostic_text(probe.stderr or probe.stdout or "")
        raise RuntimeError(f"Environment check failed. {detail}")
    receipt = install_method(plan.executable, python_prefix=plan.python.parent.parent)
    if (receipt.name, receipt.package, receipt.extras, receipt.index_installer) != (
        method.name,
        method.package,
        method.extras,
        method.index_installer,
    ):
        raise RuntimeError("The installer receipt does not match the expected distribution and extras.")
    if not check_imports and receipt != method:
        raise RuntimeError("The installation changed during confirmation.")


def _verify_installation(plan: UpdatePlan, method: InstallMethod, expected: str) -> None:
    _verify_environment(plan, method, expected, check_imports=True)
    proc = _verification_probe([str(plan.executable), "--version"], VERIFY_CLI_TIMEOUT_SECONDS)
    match = re.fullmatch(r"apive, version (\S+)\s*", proc.stdout or "")
    if proc.returncode or not match or match[1] != expected:
        stdout = sanitize_diagnostic_text(proc.stdout or "")
        stderr = sanitize_diagnostic_text(proc.stderr or "")
        raise RuntimeError(f"CLI exited with {proc.returncode}, output {stdout!r} {stderr!r}")


def _verify_or_recover(plan: UpdatePlan, result: UpdateResult, *, installer_error: Exception | None = None) -> None:
    method = plan.original_method if installer_error is not None else plan.target_method
    expected = plan.current if installer_error is not None else plan.target
    try:
        _verify_installation(plan, method, expected)
        return
    except Exception as exc:
        detail = f"Expected Apive {expected}, observed {exc}."
    steps = [plan.reinstall, "apive --version"]
    if installer_error is not None:
        code = "installer_failed"
        if plan.current == plan.target:
            steps.insert(1, shell_command(plan.command))
        detail = f"{_installer_detail(installer_error)} {detail} Keep services stopped while reinstalling {expected}."
        if result.backup_id:
            detail += " Restore the recovery point only if local data needs recovery."
            steps.append(f"apive restore {result.backup_id}")
    else:
        code = "binary_verification_failed"
        detail += " Retry the install or reinstall the previous version."
        steps.insert(0, shell_command(plan.command))
    if plan.current == plan.target:
        detail += (
            " Choose one installer command: restore the original extras or retry browser enablement."
            if installer_error is not None
            else " Choose one installer command: retry browser enablement or restore the original extras."
        )
    steps.extend(f"apive {name} start" for name in reversed(result.stopped))
    raise UpdateFailure(
        code, f"{detail} Verify the version before starting services.", steps[0], exit_code=1, recovery=steps
    )


def _replace(
    plan: UpdatePlan,
    services: _Services,
    result: UpdateResult,
    daemon: _DaemonCheck | None,
    *,
    progress: Callable[[str], None] | None = None,
    stream_installer: bool = False,
) -> None:
    report = ProgressSink.wrap(progress)
    try:
        _install_and_verify(plan, services, result, daemon, report, stream_installer)
        _restart(plan, services, result, daemon, report)
    except KeyboardInterrupt:
        stopped = [name for name in reversed(result.stopped) if name not in result.restarted]
        if stopped:
            commands = " then ".join(f"`apive {name} start`" for name in stopped)
            notice = (
                f"Interrupted. Services that may be stopped: {', '.join(stopped)}. Check `apive --version`. "
                f"If healthy, restart stopped services with {commands}."
            )
            if progress is not None:
                report(notice)
            else:
                ProgressSink(lambda message: print(message, file=sys.stderr))(notice)
        raise


def _install_and_verify(
    plan: UpdatePlan,
    services: _Services,
    result: UpdateResult,
    daemon: _DaemonCheck | None,
    progress: Callable[[str], None],
    stream_installer: bool,
) -> None:
    stage = "stop_failed"
    try:
        services.stop(result, daemon, progress)
        stage = "backup_failed"
        with ExitStack() as locks:
            services.acquire_locks(locks)
            if plan.current == plan.target:
                try:
                    _verify_environment(plan, plan.original_method, plan.current, check_imports=False)
                except Exception as exc:
                    raise UpdateFailure(
                        "installation_changed",
                        f"Cannot verify the original installation. {exc}",
                        "apive browser status",
                        exit_code=1,
                        recovery=[
                            "apive browser status",
                            "apive --version",
                            *(f"apive {name} start" for name in reversed(result.stopped)),
                        ],
                    ) from exc
            else:
                services.backup(result, progress)
            stage = "binary_verification_failed"
            try:
                progress(f"Installing {plan.command[-1]} with {plan.target_method.name}…")
                run_installer(
                    plan.target_method, plan.target, prerelease=plan.allow_pre, stream_output=stream_installer
                )
            except Exception as exc:
                progress(f"Verifying {plan.original_method.package} {plan.current}…")
                _verify_or_recover(plan, result, installer_error=exc)
                stage = "installer_failed"
                raise
            progress(f"Verifying {plan.target_method.package} {plan.target}…")
            _verify_or_recover(plan, result)
    except UpdateFailure:
        # An unverified replacement must stay stopped.
        raise
    except Exception as exc:
        if stage == "binary_verification_failed":
            raise UpdateFailure(stage, str(exc), "apive --version", exit_code=1) from exc
        errors = []
        for name in reversed(result.stopped):
            try:
                progress(f"Restarting {name} service…")
                getattr(services, name).start()
                result.restarted.append(name)
            except Exception as restart:
                errors.append(f"Could not restart {name}. {restart}")
        detail = _installer_detail(exc)
        action = "apive browser enable --yes" if plan.current == plan.target else "apive update --check"
        if isinstance(exc, InstallerError) and exc.windows_in_use:
            action = shell_command(exc.command)
        elif stage == "backup_failed":
            action = "apive doctor" if services.server else "apive daemon status"
        raise UpdateFailure(stage, " ".join([detail, *errors]), action, exit_code=1) from exc


def _restart(
    plan: UpdatePlan,
    services: _Services,
    result: UpdateResult,
    daemon: _DaemonCheck | None,
    progress: Callable[[str], None],
) -> None:
    restore = [f"apive restore {result.backup_id}"] if result.backup_id else []
    if "web" in result.stopped:
        try:
            progress("Restarting web service…")
            services.web.start()
            services.server.wait_for_health(
                services.web_status["port"],
                services.server.points.lock(),
                timeout=30.0,
                expected_release=plan.target,
                require_database_ok=True,
            )
            result.health_verified = True
            result.restarted.append("web")
        except Exception as exc:
            steps = ["apive web logs", "apive web stop && apive doctor"]
            if daemon and not daemon.local:
                try:
                    progress("Restarting daemon service…")
                    daemon.start(services.daemon, plan.target, result)
                except Exception as error:
                    result.warnings.append(f"The remote daemon did not restart. {error}")
                steps.append("apive daemon stop")
            steps.extend(["apive web stop", plan.reinstall, *restore, "apive web start"])
            if daemon:
                steps.append("apive daemon start")
            raise UpdateFailure(
                "web_restart_failed", f"Web verification failed. {exc}", steps[0], exit_code=1, recovery=steps
            ) from exc
    if daemon:
        try:
            progress("Restarting daemon service…")
            daemon.start(services.daemon, plan.target, result)
        except Exception as exc:
            steps = ["apive daemon logs"]
            if not services.server:
                steps.append(f"{plan.reinstall} && apive daemon restart")
            else:
                steps.extend(["apive daemon restart", "apive daemon stop"])
                if services.web_status:
                    steps.append("apive web stop")
                steps.extend([plan.reinstall, *restore])
                if "web" in result.restarted:
                    steps.append("apive web start")
                steps.append("apive daemon start")
            raise UpdateFailure(
                "daemon_restart_failed", f"Daemon verification failed. {exc}", steps[0], exit_code=1, recovery=steps
            ) from exc


def execute_replacement(
    plan: UpdatePlan,
    config: AppConfig,
    result: UpdateResult,
    confirm: Callable[[str], bool],
    *,
    progress: Callable[[str], None] | None = None,
    stream_installer: bool = False,
) -> None:
    try:
        enable = plan.current == plan.target
        if plan.original_method.package != plan.target_method.package:
            raise UpdateFailure("package_mismatch", "Replacement must keep the installed distribution.")
        try:
            resolve_package_index_url(plan.target_method.index_installer)
        except ValueError as exc:
            raise UpdateFailure("invalid_index", str(exc), "Check your package index settings.") from exc
        services = _Services.inspect(plan, config)
        prompt = (
            f"Enable browser support for {plan.target_method.package} {plan.current}?"
            if enable
            else f"Update {plan.target_method.package} from {plan.current} to {plan.target}?"
        )
        if not confirm(prompt):
            raise UpdateFailure(
                "confirmation_required",
                "Replacement requires confirmation.",
                "apive browser enable --yes" if enable else "apive update --yes",
            )
        daemon = _DaemonCheck.prepare(services, require_browser=enable) if "daemon" in services.active else None
    except UpdateFailure:
        raise
    except Exception as exc:
        raise UpdateFailure("preflight_failed", str(exc), "apive daemon status") from exc
    _replace(plan, services, result, daemon, progress=progress, stream_installer=stream_installer)
    result.payload = plan.summary("enabled" if enable else "updated")


def run_update(
    config: AppConfig,
    *,
    check: bool = False,
    pre: bool = False,
    version: str | None = None,
    yes: bool = False,
    confirm: Callable[[str], bool] | None = None,
    progress: Callable[[str], None] | None = None,
    stream_installer: bool = False,
) -> UpdateResult:
    """Resolve a release, then replace the installation only after explicit consent."""
    result = UpdateResult()
    progress = ProgressSink.wrap(progress) if progress is not None else None
    try:
        plan = _plan(version, pre, progress)
        if Version(plan.target) <= Version(plan.current):
            result.payload = plan.summary("up_to_date")
        elif check:
            result.payload = plan.summary("update_available")
        else:
            execute_replacement(
                plan,
                config,
                result,
                lambda prompt: yes or bool(confirm and confirm(prompt)),
                progress=progress,
                stream_installer=stream_installer,
            )
    except UpdateFailure as exc:
        result.exit_code = exc.exit_code
        result.payload = dict(
            ok=False, code=exc.code, error=str(exc), next_step=exc.next_step, recovery_commands=exc.recovery
        )
    except Exception as exc:
        result.exit_code = 1
        result.payload = dict(ok=False, code="update_failed", error=str(exc), next_step="apive update --check")
    return result
