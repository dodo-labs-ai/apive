"""Translate an Apive user service into a launchd or systemd registration."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import plistlib
import re
import shlex
import subprocess
import sys
import time
from typing import Any, Callable, Protocol, Sequence

from apive.paths import resolve_paths
from apive.private_file import atomic_write

DEFAULT_RUNTIME_PATHS = (
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
)
LAUNCHD_UNLOAD_TIMEOUT_SECONDS = 6.0
LAUNCHD_STATE_POLL_SECONDS = 0.05


class UserServiceError(RuntimeError):
    """The native service cannot be installed or controlled."""


def service_environment() -> dict[str, str]:
    """Persist only non-secret locations and modes, independent of the login shell."""
    paths = resolve_paths()
    settings = {
        key: str(path)
        for key, path in (
            ("APIVE_STORAGE_DB_PATH", paths.db_path),
            ("APIVE_STORAGE_CHROMA_PATH", paths.chroma_path),
            ("APIVE_STORAGE_DOCS_PATH", paths.docs_path),
        )
        if os.getenv(key, "").strip()
    }
    for name, value in settings.items():
        _reject_control_characters(value, field=name)
    for name in (
        "APIVE_HOME",
        "APIVE_BASE_DIR",
        "APIVE_DAEMON_SERVICE_CONFIG",
        "APIVE_LOCAL_AGENT_STATE",
        "APIVE_LOCAL_AGENT_LOCK",
        "APIVE_SECRET_KEY_FILE",
        "APIVE_CHROME_PATH",
        "APIVE_CLI_CONFIG",
        "APIVE_CONFIG_PATH",
        "APIVE_WORKSPACE_BINDINGS_FILE",
        "APIVE_LLM_FAILURE_TRACE_DIR",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "XDG_RUNTIME_DIR",
    ):
        if value := os.getenv(name, "").strip():
            _reject_control_characters(value, field=name)
            settings[name] = str(Path(value).expanduser().absolute())
    for name in ("APIVE_SECRET_KEY_STORAGE", "APIVE_SERVICE_NAMESPACE", "APIVE_NO_UPDATE_CHECK"):
        if value := os.getenv(name, "").strip():
            _reject_control_characters(value, field=name)
            settings[name] = value
    return settings


def _reject_control_characters(value: str, *, field: str) -> None:
    if any(character in value for character in ("\x00", "\r", "\n")):
        raise UserServiceError(f"{field} must not contain control characters.")


@dataclass(frozen=True)
class UserLaunchSpec:
    """Complete non-secret process contract translated by native service adapters."""

    executable: str
    arguments: tuple[str, ...]
    runtime_path: tuple[str, ...]
    overrides: dict[str, str] = field(default_factory=service_environment)

    @classmethod
    def for_executable(
        cls,
        executable: str,
        *,
        inherited_path: str | None = None,
        arguments: tuple[str, ...],
    ) -> UserLaunchSpec:
        normalized_executable = str(Path(executable).expanduser())
        if not Path(normalized_executable).is_absolute():
            raise UserServiceError("The service executable path must be absolute.")
        _reject_control_characters(normalized_executable, field="Service executable path")
        inherited_entries = (inherited_path if inherited_path is not None else os.getenv("PATH", "")).split(":")
        candidates = (str(Path(normalized_executable).parent), *inherited_entries, *DEFAULT_RUNTIME_PATHS)
        runtime_path: list[str] = []
        for candidate in candidates:
            normalized = candidate
            if not normalized or not Path(normalized).is_absolute() or normalized in runtime_path:
                continue
            _reject_control_characters(normalized, field="Service runtime PATH entry")
            runtime_path.append(normalized)
        return cls(
            executable=normalized_executable,
            arguments=arguments,
            runtime_path=tuple(runtime_path),
        )

    @property
    def command(self) -> tuple[str, ...]:
        return (self.executable, *self.arguments)

    @property
    def environment(self) -> dict[str, str]:
        return {"PATH": ":".join(self.runtime_path), **self.overrides}


@dataclass(frozen=True)
class UserServiceDefinition:
    label: str
    systemd_unit: str
    description: str
    stdout_log: Path
    stderr_log: Path
    launch_spec: UserLaunchSpec | None = None

    @classmethod
    def named(
        cls, name: str, description: str, stdout_log: Path, stderr_log: Path, launch_spec: UserLaunchSpec | None = None
    ) -> UserServiceDefinition:
        namespace = os.getenv("APIVE_SERVICE_NAMESPACE", "").strip()
        if namespace and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", namespace):
            raise UserServiceError("APIVE_SERVICE_NAMESPACE must be a short alphanumeric identifier.")
        label = f"com.apive.{namespace}.{name}" if namespace else f"com.apive.{name}"
        unit = f"apive-{namespace}-{name}.service" if namespace else f"apive-{name}.service"
        return cls(label, unit, description, stdout_log, stderr_log, launch_spec)

    @property
    def install_hint(self) -> str:
        command = "web" if self.label.endswith(".web") else "daemon"
        return f"The {command} service is not installed. Run `apive {command} install`."


CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


def _default_command_runner(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(args), **kwargs)  # noqa: S603 - arguments are constructed without a shell


@dataclass(frozen=True)
class RegisteredLaunch:
    executable: str
    arguments: tuple[str, ...]
    environment: dict[str, str]

    @classmethod
    def parse(cls, command: list[str], environment: dict[str, str]) -> RegisteredLaunch:
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) for arg in command)
            or not Path(command[0]).is_absolute()
            or not isinstance(environment, dict)
            or not all(isinstance(k, str) and k and isinstance(v, str) for k, v in environment.items())
        ):
            raise ValueError("Invalid launch command or environment")
        return cls(command[0], tuple(command[1:]), environment)


class UserServiceAdapter(Protocol):
    platform: str
    unit_path: Path

    def registered_launch(self) -> RegisteredLaunch | None: ...

    def snapshot(self) -> Any: ...

    def apply(self, launch: UserLaunchSpec) -> None: ...

    def restore(self, snapshot: Any) -> None: ...

    def uninstall(self) -> None: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def restart(self) -> None: ...

    def status(self) -> dict[str, Any]: ...

    def logs(self, *, lines: int, follow: bool) -> int: ...


class _CommandAdapter:
    def __init__(self, *, runner: CommandRunner) -> None:
        self._runner = runner

    def _run(
        self,
        args: Sequence[str],
        *,
        check: bool = False,
        capture_output: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._runner(
                list(args),
                check=check,
                capture_output=capture_output,
                text=True,
            )
        except FileNotFoundError as exc:
            raise UserServiceError(f"Required service manager command is unavailable: {args[0]}") from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            raise UserServiceError(detail or f"Service manager command failed: {' '.join(args)}") from exc

    @staticmethod
    def _require_success(result: subprocess.CompletedProcess[str], *, operation: str) -> None:
        if result.returncode == 0:
            return
        detail = (result.stderr or result.stdout or "").strip()
        raise UserServiceError(detail or f"{operation} failed with exit code {result.returncode}.")


@dataclass(frozen=True)
class LaunchdServiceSnapshot:
    unit: bytes | None
    loaded: bool


@dataclass(frozen=True)
class SystemdServiceSnapshot:
    unit: bytes | None
    enabled: bool
    active: bool


class LaunchdUserService(_CommandAdapter):
    """Manage a per-login macOS LaunchAgent."""

    platform = "launchd"

    def __init__(
        self,
        *,
        home: Path,
        uid: int,
        paths: UserServiceDefinition,
        runner: CommandRunner = _default_command_runner,
    ) -> None:
        super().__init__(runner=runner)
        self.paths = paths
        self.unit_path = home / "Library" / "LaunchAgents" / f"{self.paths.label}.plist"
        self.domain = f"gui/{uid}"
        self.service_target = f"{self.domain}/{self.paths.label}"

    def registered_launch(self) -> RegisteredLaunch | None:
        try:
            unit = plistlib.loads(self.unit_path.read_bytes())
            command = unit["ProgramArguments"]
            if "Program" in unit and unit["Program"] != command[0]:
                raise ValueError("Conflicting executable")
            return RegisteredLaunch.parse(command, unit["EnvironmentVariables"])
        except FileNotFoundError:
            return None
        except Exception as exc:
            raise UserServiceError(f"Cannot read launchd registration at {self.unit_path}.") from exc

    def _loaded(self) -> bool:
        return self._run(["launchctl", "print", self.service_target]).returncode == 0

    def _bootout(self) -> None:
        self._run(["launchctl", "bootout", self.service_target], check=True)
        deadline = time.monotonic() + LAUNCHD_UNLOAD_TIMEOUT_SECONDS
        while self._loaded():
            if time.monotonic() >= deadline:
                raise UserServiceError(f"Timed out waiting for launchd to unload {self.paths.label}.")
            time.sleep(LAUNCHD_STATE_POLL_SECONDS)

    def snapshot(self) -> LaunchdServiceSnapshot:
        return LaunchdServiceSnapshot(
            unit=self.unit_path.read_bytes() if self.unit_path.exists() else None,
            loaded=self._loaded(),
        )

    def apply(self, launch: UserLaunchSpec) -> None:
        self.paths.stdout_log.parent.mkdir(parents=True, exist_ok=True)
        for log_path in (self.paths.stdout_log, self.paths.stderr_log):
            if log_path.is_symlink():
                raise UserServiceError(f"Refusing a symbolic link at the service log {log_path}.")
            log_path.touch(mode=0o600, exist_ok=True)
            log_path.chmod(0o600)
        payload = {
            "Label": self.paths.label,
            "ProgramArguments": list(launch.command),
            "EnvironmentVariables": launch.environment,
            "RunAtLoad": True,
            "KeepAlive": True,
            "ProcessType": "Background",
            "ThrottleInterval": 10,
            "StandardOutPath": str(self.paths.stdout_log),
            "StandardErrorPath": str(self.paths.stderr_log),
        }
        if self._loaded():
            self._bootout()
        atomic_write(self.unit_path, plistlib.dumps(payload, fmt=plistlib.FMT_XML))
        self._run(["launchctl", "bootstrap", self.domain, str(self.unit_path)], check=True)

    def restore(self, snapshot: LaunchdServiceSnapshot) -> None:
        if snapshot.loaded and snapshot.unit is None:
            raise UserServiceError("Cannot restore the loaded LaunchAgent because its previous plist is unavailable.")
        if self._loaded():
            self._bootout()
        self.unit_path.unlink(missing_ok=True)
        if snapshot.unit is not None:
            atomic_write(self.unit_path, snapshot.unit)
        if snapshot.loaded:
            result = self._run(["launchctl", "bootstrap", self.domain, str(self.unit_path)])
            self._require_success(result, operation="launchd rollback bootstrap")

    def uninstall(self) -> None:
        if self._loaded():
            self._bootout()
        self.unit_path.unlink(missing_ok=True)

    def start(self) -> None:
        if not self.unit_path.exists():
            raise UserServiceError(self.paths.install_hint)
        if self._loaded():
            self._run(["launchctl", "kickstart", self.service_target], check=True)
        else:
            self._run(["launchctl", "bootstrap", self.domain, str(self.unit_path)], check=True)

    def stop(self) -> None:
        if self._loaded():
            self._bootout()

    def restart(self) -> None:
        if not self.unit_path.exists():
            raise UserServiceError(self.paths.install_hint)
        if self._loaded():
            self._run(["launchctl", "kickstart", "-k", self.service_target], check=True)
        else:
            self._run(["launchctl", "bootstrap", self.domain, str(self.unit_path)], check=True)

    def status(self) -> dict[str, Any]:
        result = self._run(["launchctl", "print", self.service_target])
        output = result.stdout or ""
        state_match = re.search(r"^\s*state\s*=\s*(\S+)", output, re.MULTILINE)
        pid_match = re.search(r"^\s*pid\s*=\s*(\d+)", output, re.MULTILINE)
        loaded = result.returncode == 0
        return {
            "platform": self.platform,
            "installed": self.unit_path.exists(),
            "loaded": loaded,
            "running": loaded and bool(state_match and state_match.group(1) == "running"),
            "state": state_match.group(1) if state_match else ("unloaded" if not loaded else "unknown"),
            "pid": int(pid_match.group(1)) if pid_match else None,
            "unit_path": str(self.unit_path),
        }

    def logs(self, *, lines: int, follow: bool) -> int:
        args = ["tail", "-n", str(lines)]
        if follow:
            args.append("-f")
        args.extend([str(self.paths.stdout_log), str(self.paths.stderr_log)])
        return self._run(args, capture_output=False).returncode


class SystemdUserService(_CommandAdapter):
    """Manage a systemd user service on Linux."""

    platform = "systemd"

    def __init__(
        self,
        *,
        home: Path,
        paths: UserServiceDefinition,
        runner: CommandRunner = _default_command_runner,
    ) -> None:
        super().__init__(runner=runner)
        self.paths = paths
        self.unit_path = home / ".config" / "systemd" / "user" / self.paths.systemd_unit

    @staticmethod
    def _exec_quote(argument: str) -> str:
        _reject_control_characters(argument, field="systemd ExecStart argument")
        escaped = argument.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
        return f'"{escaped}"'

    @staticmethod
    def _environment_quote(assignment: str) -> str:
        _reject_control_characters(assignment, field="systemd environment assignment")
        escaped = assignment.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        return f'"{escaped}"'

    @classmethod
    def _unit(cls, launch: UserLaunchSpec, description: str = "Apive local agent daemon") -> str:
        exec_start = " ".join(cls._exec_quote(part) for part in launch.command)
        environment = "".join(
            f"Environment={cls._environment_quote(f'{key}={value}')}\n" for key, value in launch.environment.items()
        )
        return (
            "[Unit]\n"
            f"Description={description}\n"
            "Wants=network-online.target\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            f"ExecStart={exec_start}\n"
            f"{environment}"
            "Restart=on-failure\n"
            "RestartSec=10\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )

    def registered_launch(self) -> RegisteredLaunch | None:
        try:
            service = False
            command = []
            environment = {}
            for line in self.unit_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("["):
                    service = line == "[Service]"
                elif service and line and not line.startswith(("#", ";")):
                    key, sep, value = line.partition("=")
                    key = key.strip()
                    if not sep or key in {"EnvironmentFile", "UnsetEnvironment"}:
                        raise ValueError("Unsupported service setting")
                    if key == "ExecStart":
                        if command:
                            raise ValueError("Multiple launch commands")
                        command = [word.replace("%%", "%").replace("$$", "$") for word in shlex.split(value)]
                    elif key == "Environment":
                        assignments = shlex.split(value)
                        if not assignments:
                            raise ValueError("Empty environment")
                        for assignment in assignments:
                            name, setting = assignment.split("=", 1)
                            environment[name] = setting.replace("%%", "%")
            return RegisteredLaunch.parse(command, environment)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise UserServiceError(f"Cannot read systemd registration at {self.unit_path}.") from exc

    def snapshot(self) -> SystemdServiceSnapshot:
        return SystemdServiceSnapshot(
            unit=self.unit_path.read_bytes() if self.unit_path.exists() else None,
            enabled=self._run(["systemctl", "--user", "is-enabled", self.paths.systemd_unit]).returncode == 0,
            active=self._run(["systemctl", "--user", "is-active", self.paths.systemd_unit]).returncode == 0,
        )

    def apply(self, launch: UserLaunchSpec) -> None:
        was_active = self._run(["systemctl", "--user", "is-active", self.paths.systemd_unit]).returncode == 0
        atomic_write(self.unit_path, self._unit(launch, self.paths.description).encode("utf-8"))
        self._run(["systemctl", "--user", "daemon-reload"], check=True)
        self._run(["systemctl", "--user", "enable", self.paths.systemd_unit], check=True)
        action = "restart" if was_active else "start"
        self._run(["systemctl", "--user", action, self.paths.systemd_unit], check=True)

    def restore(self, snapshot: SystemdServiceSnapshot) -> None:
        if self._run(["systemctl", "--user", "is-active", self.paths.systemd_unit]).returncode == 0:
            self._run(["systemctl", "--user", "stop", self.paths.systemd_unit], check=True)
        if self._run(["systemctl", "--user", "is-enabled", self.paths.systemd_unit]).returncode == 0:
            self._run(["systemctl", "--user", "disable", self.paths.systemd_unit], check=True)
        self.unit_path.unlink(missing_ok=True)
        if snapshot.unit is not None:
            atomic_write(self.unit_path, snapshot.unit)
        self._run(["systemctl", "--user", "daemon-reload"], check=True)
        if snapshot.enabled:
            self._run(["systemctl", "--user", "enable", self.paths.systemd_unit], check=True)
        if snapshot.active:
            self._run(["systemctl", "--user", "start", self.paths.systemd_unit], check=True)

    def uninstall(self) -> None:
        self._run(
            ["systemctl", "--user", "disable", "--now", self.paths.systemd_unit],
            check=self.unit_path.exists(),
        )
        self.unit_path.unlink(missing_ok=True)
        self._run(["systemctl", "--user", "daemon-reload"], check=True)

    def start(self) -> None:
        if not self.unit_path.exists():
            raise UserServiceError(self.paths.install_hint)
        self._run(["systemctl", "--user", "start", self.paths.systemd_unit], check=True)

    def stop(self) -> None:
        self._run(["systemctl", "--user", "stop", self.paths.systemd_unit], check=True)

    def restart(self) -> None:
        if not self.unit_path.exists():
            raise UserServiceError(self.paths.install_hint)
        self._run(["systemctl", "--user", "restart", self.paths.systemd_unit], check=True)

    def status(self) -> dict[str, Any]:
        active = self._run(["systemctl", "--user", "is-active", self.paths.systemd_unit])
        enabled = self._run(["systemctl", "--user", "is-enabled", self.paths.systemd_unit])
        state = (active.stdout or "").strip() or "inactive"
        return {
            "platform": self.platform,
            "installed": self.unit_path.exists(),
            "loaded": enabled.returncode == 0,
            "running": active.returncode == 0 and state == "active",
            "state": state,
            "pid": None,
            "unit_path": str(self.unit_path),
        }

    def logs(self, *, lines: int, follow: bool) -> int:
        args = ["journalctl", "--user", "--unit", self.paths.systemd_unit, "--lines", str(lines)]
        if follow:
            args.append("--follow")
        return self._run(args, capture_output=False).returncode


def native_adapter(
    paths: UserServiceDefinition,
    *,
    platform_name: str | None = None,
    home: Path | None = None,
    uid: int | None = None,
    runner: CommandRunner = _default_command_runner,
) -> UserServiceAdapter:
    """Return the native user-service adapter for this operating system."""

    selected_platform = platform_name or sys.platform
    selected_home = home or Path.home()
    if selected_platform == "darwin":
        return LaunchdUserService(
            home=selected_home,
            uid=os.getuid() if uid is None else uid,
            paths=paths,
            runner=runner,
        )
    if selected_platform.startswith("linux"):
        return SystemdUserService(home=selected_home, paths=paths, runner=runner)
    raise UserServiceError("Automatic user service installation currently supports macOS launchd and Linux systemd.")
