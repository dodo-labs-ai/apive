"""Repeat the package manager, Python selection and extras of a device installation."""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import Version

__all__ = ["InstallMethod", "UnknownInstallMethod", "install_method"]

_PACKAGES = {"apive", "apive-collector"}


class UnknownInstallMethod(ValueError):
    """This installation was installed in a way ``apive upgrade`` cannot repeat."""


@dataclass(frozen=True, slots=True)
class InstallMethod:
    name: str
    package: str
    python: str | None = None
    extras: tuple[str, ...] = ()

    def install_command(self, version: str) -> list[str]:
        Version(version)
        suffix = f"[{','.join(self.extras)}]" if self.extras else ""
        command = ["uv", "tool"] if self.name == "uv" else ["pipx"]
        command.extend(["install", "--force"])
        if self.python and self.name == "uv":
            command.extend(["--python", self.python])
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
        if python is not None and not isinstance(python, str):
            raise ValueError
        for requirement in tool.get("requirements", []):
            name = requirement.get("name")
            if name in _PACKAGES:
                return InstallMethod("uv", name, python, _extras(requirement.get("extras", [])))
        if receipt.parent.name in _PACKAGES:
            return InstallMethod("uv", receipt.parent.name, python)
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise UnknownInstallMethod(f"Could not read the uv tool receipt at {receipt}") from exc
    raise UnknownInstallMethod(f"The uv tool receipt at {receipt} does not name an Apive distribution")


def _pipx_installation(receipt: Path) -> InstallMethod:
    name = receipt.parent.name
    try:
        package = json.loads(receipt.read_text(encoding="utf-8")).get("main_package", {})
        requirement = Requirement(package.get("package_or_url") or package.get("package") or name)
        if requirement.name in _PACKAGES:
            extras = requirement.extras.union(_extras(package.get("extras") or []))
            return InstallMethod("pipx", requirement.name, extras=tuple(sorted(extras)))
    except (OSError, AttributeError, TypeError, ValueError):
        pass
    return InstallMethod("pipx", name)


def install_method(executable: Path) -> InstallMethod:
    parents = executable.resolve().parents
    for directory in parents:
        receipt = directory / "uv-receipt.toml"
        if receipt.is_file():
            return _uv_installation(receipt)
    for directory in parents:
        receipt = directory / "pipx_metadata.json"
        if directory.name in _PACKAGES and directory.parent.name == "venvs" and receipt.is_file():
            return _pipx_installation(receipt)
    raise UnknownInstallMethod(f"{executable} is not part of a uv tool or pipx installation")
