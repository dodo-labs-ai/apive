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
from dataclasses import dataclass, replace
from importlib import metadata
from pathlib import Path
from typing import Literal

from packaging.requirements import Requirement
from packaging.version import Version

from apive.release import UNINSTALLED_VERSION, installed_version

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
        return InstallMethod("pipx", requirement.name, python, tuple(sorted(extras)))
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
        super().__init__(message)
        self.command = command
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout
        self.unavailable = unavailable
        self.windows_in_use = windows_in_use


def shell_command(command: list[str]) -> str:
    return subprocess.list2cmdline(command) if sys.platform == "win32" else shlex.join(command)


def run_installer(method: InstallMethod, version: str, *, prerelease: bool = False) -> list[str]:
    command = method.install_command(version, prerelease=prerelease)
    try:
        result = subprocess.run(command, check=False, capture_output=True, text=True)
    except OSError as exc:
        stdout, stderr, code = "", str(exc), None
    else:
        if result.returncode == 0:
            return command
        stdout, stderr, code = result.stdout or "", result.stderr or "", result.returncode
    output = f"{stderr} {stdout}".lower()
    unavailable = any(
        phrase in output
        for phrase in (
            "no solution found",
            "no matching distribution found",
            "could not find a version",
            "no version of",
            "no versions of",
        )
    )
    in_use = sys.platform == "win32" and any(
        phrase in output
        for phrase in (
            "access is denied",
            "being used by another process",
            "winerror 5",
            "winerror 32",
            "permission denied",
        )
    )
    if in_use:
        message = f"Stop Apive, then run `{shell_command(command)}` from a fresh shell."
    elif code is None:
        message = f"Could not run {method.name}. Check that it is installed and on PATH."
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
