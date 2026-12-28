"""Repeat the package manager, Python selection and extras of a device installation."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from importlib import metadata
from pathlib import Path
from typing import Literal, TextIO

from packaging.requirements import Requirement
from packaging.version import Version

from apive.local_agent.diagnostic_redaction import (
    DiagnosticTail,
    OmittedLine,
    diagnostic_secrets,
    sanitize_diagnostic_text,
    sanitized_diagnostic_lines,
)
from apive.release import UNINSTALLED_VERSION, installed_version
from apive.update_check import apive_index_url

__all__ = [
    "InstallMethod",
    "UnknownInstallMethod",
    "install_method",
    "InstallKind",
    "InstallEnvironment",
    "tool_python_executable",
    "is_docker_container",
    "is_editable_install",
    "detect_install_environment",
    "InstallerError",
    "ProgressSink",
    "run_installer",
]

_PACKAGES = {"apive", "apive-collector"}


class UnknownInstallMethod(ValueError):
    """This installation was installed in a way ``apive upgrade`` cannot repeat."""


@dataclass(frozen=True, slots=True)
class InstallMethod:
    name: Literal["uv", "pipx"]
    package: Literal["apive", "apive-collector"]
    python: str | None = None
    extras: tuple[str, ...] = ()
    backend: Literal["pip", "uv"] | None = None

    @property
    def index_installer(self) -> Literal["uv", "pipx"]:
        return "uv" if self.name == "uv" or self.backend == "uv" else "pipx"

    def with_extras(self, *extras: str) -> InstallMethod:
        return replace(self, extras=_extras([*self.extras, *extras]))

    def install_command(self, version: str, *, prerelease: bool = False) -> list[str]:
        parsed = Version(version)
        suffix = f"[{','.join(sorted(self.extras))}]" if self.extras else ""
        command = ["uv", "tool"] if self.name == "uv" else ["pipx"]
        command.extend(["install", "--force"])
        if self.python:
            command.extend(["--python", self.python])
        if prerelease or parsed.is_prerelease:
            command.append("--prerelease=allow" if self.name == "uv" else "--pip-args=--pre")
        return [*command, f"{self.package}{suffix}=={version}"]


def _extras(values: list[str]) -> tuple[str, ...]:
    if not isinstance(values, list) or any(
        not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value) for value in values
    ):
        raise ValueError("Invalid package extras")
    return tuple(sorted(set(values)))


def _uv_installation(receipt: Path) -> InstallMethod:
    try:
        tool = tomllib.loads(receipt.read_text(encoding="utf-8"))["tool"]
        python = tool.get("python")
        if python is not None and (not isinstance(python, str) or not python.strip() or "\x00" in python):
            raise ValueError
        requirements = tool["requirements"]
        if not isinstance(requirements, list) or len(requirements) != 1:
            raise ValueError
        requirement = requirements[0]
        if set(requirement) - {"name", "extras", "specifier"}:
            raise ValueError
        name = requirement["name"]
        if name in _PACKAGES and name == receipt.parent.name:
            parsed = Requirement(name + requirement.get("specifier", ""))
            if parsed.name != name or parsed.url or parsed.marker or parsed.extras:
                raise ValueError
            return InstallMethod("uv", name, python, _extras(requirement.get("extras", [])))
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise UnknownInstallMethod(f"Could not read the uv tool receipt at {receipt}") from exc
    raise UnknownInstallMethod(f"The uv tool receipt at {receipt} does not name an Apive distribution")


def _pipx_installation(receipt: Path) -> InstallMethod:
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
        package = data["main_package"]
        requirement = Requirement(package["package_or_url"])
        args = package.get("pip_args", [])
        if (
            requirement.name not in _PACKAGES
            or requirement.name != receipt.parent.name
            or package.get("package", requirement.name) != requirement.name
            or requirement.url
            or requirement.marker
            or package.get("editable")
            or not isinstance(args, list)
            or any(arg not in ("--pre",) for arg in args)
        ):
            raise ValueError
        extras = requirement.extras.union(_extras(package.get("extras", [])))
        python = data.get("source_interpreter")
        if isinstance(python, dict) and python.get("__type__") == "Path":
            python = python.get("__Path__")
        if (
            not isinstance(python, str)
            or "\x00" in python
            or not Path(python).is_absolute()
            or not Path(python).is_file()
        ):
            python = None
        backend = "uv" if data.get("backend") == "uv" else None
        return InstallMethod("pipx", requirement.name, python, tuple(sorted(extras)), backend)
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise UnknownInstallMethod(f"Cannot repeat the pipx installation at {receipt}") from exc


def install_method(executable: Path, *, python_prefix: Path | None = None) -> InstallMethod:
    directories = list(executable.resolve().parents)
    if python_prefix is not None:
        prefix = python_prefix.resolve()
        directories.extend((prefix, *prefix.parents))
    for directory in directories:
        receipt = directory / "uv-receipt.toml"
        if receipt.is_file():
            return _uv_installation(receipt)
        receipt = directory / "pipx_metadata.json"
        if directory.name in _PACKAGES and directory.parent.name == "venvs" and receipt.is_file():
            return _pipx_installation(receipt)
    raise UnknownInstallMethod(f"{executable} is not part of a uv tool or pipx installation")


InstallKind = Literal["uv_tool", "pipx", "docker", "uvx_cache", "editable_checkout", "unknown"]


@dataclass(frozen=True, slots=True)
class InstallEnvironment:
    kind: InstallKind
    package: str
    method: InstallMethod | None = None
    executable: Path | None = None
    prefix: Path | None = None


def tool_python_executable(env: InstallEnvironment) -> Path:
    """Keep the tool's interpreter symlink so Python activates the tool environment."""
    prefix = env.prefix or (env.executable.resolve().parent.parent if env.executable else Path(sys.prefix))
    return prefix / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def is_docker_container() -> bool:
    return os.getenv("APIVE_CONTAINER") == "1" or Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def _distribution_name() -> str:
    try:
        metadata.distribution("apive")
    except metadata.PackageNotFoundError:
        if installed_version() != UNINSTALLED_VERSION:
            return "apive-collector"
    return "apive"


def is_editable_install(package: str) -> bool:
    if installed_version() == UNINSTALLED_VERSION:
        return True
    try:
        source = metadata.distribution(package).read_text("direct_url.json")
        return bool(source and json.loads(source).get("dir_info", {}).get("editable") is True)
    except metadata.PackageNotFoundError:
        return False
    except (ValueError, OSError, AttributeError):
        # Do not replace an installation whose provenance cannot be read.
        return True


def _is_uvx_cache_path(path: Path) -> bool:
    parts = [part.casefold() if sys.platform == "win32" else part for part in path.resolve().parts]
    return any(
        part == "archive-v0" and (parts[i - 1 : i] == ["uv"] or parts[i - 2 : i] == ["uv", "cache"])
        for i, part in enumerate(parts)
    )


def detect_install_environment(
    executable: Path | None = None, *, python_prefix: Path | None = None
) -> InstallEnvironment:
    package = _distribution_name()
    if is_docker_container():
        return InstallEnvironment("docker", package)
    invoked = Path(sys.argv[0]).expanduser()
    if executable is None:
        python_prefix = python_prefix or Path(sys.prefix)
        if invoked.name.lower() in {"apive", "apive.exe", "apive-collector", "apive-collector.exe"}:
            if sys.platform == "win32" and not invoked.suffix and invoked.with_suffix(".exe").is_file():
                invoked = invoked.with_suffix(".exe")
            executable = (invoked if invoked.is_file() else Path(shutil.which(str(invoked)) or invoked)).absolute()
        else:
            interpreter = Path(sys.executable)
            sibling = interpreter.with_name("apive.exe" if sys.platform == "win32" else "apive")
            executable = sibling if sibling.is_file() else interpreter
        current = True
    else:
        current = executable.resolve() == invoked.resolve()
    if current and is_editable_install(package):
        return InstallEnvironment("editable_checkout", package, executable=executable)
    try:
        method = install_method(executable, python_prefix=python_prefix)
    except UnknownInstallMethod:
        cached = _is_uvx_cache_path(executable) or (python_prefix is not None and _is_uvx_cache_path(python_prefix))
        return InstallEnvironment("uvx_cache" if cached else "unknown", package, executable=executable)
    if current and method.package != package:
        return InstallEnvironment("unknown", package, executable=executable)
    return InstallEnvironment(
        "uv_tool" if method.name == "uv" else "pipx", method.package, method, executable, python_prefix
    )


class InstallerError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        command: list[str],
        returncode: int | None = None,
        stderr: str = "",
        stdout: str = "",
        unavailable: bool = False,
        windows_in_use: bool = False,
    ):
        secrets = diagnostic_secrets()
        super().__init__(message)
        self.command = command
        self.returncode = returncode
        self.stderr = sanitize_diagnostic_text(stderr, extra_secrets=secrets)
        self.stdout = sanitize_diagnostic_text(stdout, extra_secrets=secrets)
        self.unavailable = unavailable
        self.windows_in_use = windows_in_use


def shell_command(command: list[str]) -> str:
    return subprocess.list2cmdline(command) if sys.platform == "win32" else shlex.join(command)


def _installer_environment(method: InstallMethod) -> dict[str, str]:
    env = os.environ.copy()
    index = apive_index_url(env)
    if index:
        if method.index_installer == "uv" and "UV_INDEX_URL" not in env:
            env.setdefault("UV_DEFAULT_INDEX", index)
        elif method.index_installer == "pipx":
            env.setdefault("PIP_INDEX_URL", index)
    return env


class ProgressSink:
    """A closed output stream must not interrupt an installation."""

    def __init__(self, write: Callable[[str], None] | None):
        self.write = write

    @classmethod
    def wrap(cls, write: Callable[[str], None] | None) -> ProgressSink:
        return write if isinstance(write, cls) else cls(write)

    def __call__(self, message: str) -> None:
        if self.write is not None:
            try:
                self.write(message)
            except (OSError, ValueError):
                self.write = None


_NETWORK_ERROR = re.compile(
    r"\b(?:timed out|(?:read|connect|request) ?timeout|(?:tls |ssl )?handshake|connection (?:refused|reset)|"
    r"failed to (?:fetch|connect)|dns error|name or service not known|temporary failure in name resolution|"
    r"nodename nor servname provided|invalid peer certificate|unknownissuer|certificate verify failed|"
    r"ssl certificate problem|unable to get local issuer certificate|tls connect error|"
    r"(?:proxy|tunnel) connection failed|(?:read|connect)timeouterror|network is unreachable|tls verification failed|"
    r"(?:ssl|tls|proxy) ?error)\b|\b(?:ssl|tls):"
)
_MISSING_REQUIREMENT = re.compile(
    r"(?:no matching distribution found for|no versions? of|could not find a version that satisfies the requirement)\s+\S+"
)
_UNAVAILABLE = re.compile(r"no solution found|no matching distribution found|could not find a version|no versions? of")
_WINDOWS_IN_USE = re.compile(r"access is denied|being used by another process|winerror (?:5|32)|permission denied")


@dataclass
class _Diagnostics:
    network_error: bool = False
    unavailable: bool = False
    windows_in_use: bool = False

    def observe(self, text: str) -> None:
        output = re.sub(r"https?://\S+", "", text.lower())
        transport = _MISSING_REQUIREMENT.sub("", output)
        self.network_error |= bool(_NETWORK_ERROR.search(transport))
        self.unavailable |= bool(_UNAVAILABLE.search(output))
        self.windows_in_use |= sys.platform == "win32" and bool(_WINDOWS_IN_USE.search(output))


def _installer_lines(pipe: TextIO, diagnostics: _Diagnostics, window: int) -> Iterator[str | OmittedLine]:
    limit = 8192
    while chunk := pipe.readline(limit):
        diagnostics.observe(chunk)
        if len(chunk) == limit and not chunk.endswith("\n"):
            # Never print a partial token. Scan oversized lines without retaining them.
            tail = DiagnosticTail(window)
            tail.feed(chunk)
            while not chunk.endswith("\n"):
                previous = chunk[-64:]
                chunk = pipe.readline(limit)
                if not chunk:
                    break
                diagnostics.observe(previous + chunk)
                tail.feed(chunk)
            yield OmittedLine(tail.suffix)
        else:
            yield chunk


def _drain_installer(pipe: TextIO, diagnostics: _Diagnostics, secrets: tuple[str, ...]) -> str:
    write = ProgressSink(lambda text: print(text, file=sys.stderr, end="", flush=True))
    tail = ""
    lines = _installer_lines(pipe, diagnostics, max(map(len, secrets), default=0))
    for line in sanitized_diagnostic_lines(lines, secrets):
        write(line)
        tail = (tail + line)[-65536:]
    return tail


def _stream_install(
    command: list[str], env: dict[str, str], diagnostics: _Diagnostics
) -> subprocess.CompletedProcess[str]:
    secrets = diagnostic_secrets(env)
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    ) as process:
        assert process.stdout is not None
        code = None
        try:
            tail = _drain_installer(process.stdout, diagnostics, secrets)
            code = process.wait()
        finally:
            if code is None:
                process.kill()
    return subprocess.CompletedProcess(command, code, "", tail)


def run_installer(
    method: InstallMethod, version: str, *, prerelease: bool = False, stream_output: bool = False
) -> list[str]:
    command = method.install_command(version, prerelease=prerelease)
    diagnostics = _Diagnostics()
    try:
        env = _installer_environment(method)
    except ValueError as exc:
        raise InstallerError(str(exc), command=command) from exc
    try:
        if stream_output:
            result = _stream_install(command, env, diagnostics)
        else:
            result = subprocess.run(
                command, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env
            )
    except OSError as exc:
        stdout, stderr, code = "", str(exc), None
    else:
        if result.returncode == 0:
            return command
        stdout, stderr, code = result.stdout or "", result.stderr or "", result.returncode
        if not stream_output:
            diagnostics.observe(stderr)
            diagnostics.observe(stdout)
    in_use = diagnostics.windows_in_use
    unavailable = diagnostics.unavailable and not diagnostics.network_error
    if in_use:
        message = f"Stop Apive, then run `{shell_command(command)}` from a fresh shell."
    elif code is None:
        message = f"Could not run {method.name}. Check that it is installed and on PATH."
    elif diagnostics.network_error:
        settings = "UV_DEFAULT_INDEX or increase UV_HTTP_TIMEOUT" if method.index_installer == "uv" else "PIP_INDEX_URL"
        message = f"{method.name} could not download packages. Check HTTPS_PROXY or set {settings}."
    elif unavailable:
        hint = f" Install apive=={version} instead." if method.package == "apive-collector" else ""
        message = f"{method.package}=={version} is unavailable.{hint}"
    else:
        message = f"`{shell_command(command)}` failed with exit status {code}."
    raise InstallerError(
        message,
        command=command,
        returncode=code,
        stderr=stderr,
        stdout=stdout,
        unavailable=unavailable,
        windows_in_use=in_use,
    )
