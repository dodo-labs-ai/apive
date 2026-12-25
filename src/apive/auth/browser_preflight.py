"""Resolve exactly the browser the device's Playwright session will launch."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from apive.local_agent.upgrade import UnknownInstallMethod, install_method


@dataclass(frozen=True, slots=True)
class ChromeLaunchOptions:
    channel: str | None
    executable_path: str | None

    def as_kwargs(self) -> dict[str, str]:
        if self.executable_path:
            return {"executable_path": self.executable_path}
        return {"channel": "chrome"}


@dataclass(frozen=True, slots=True)
class BrowserPreflightResult:
    ok: bool
    code: str
    message: str


class ChromeUnavailable(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _chrome_candidates() -> list[Path]:
    if sys.platform == "darwin":
        executable = Path("Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        return [Path("/") / executable, Path.home() / executable]
    if sys.platform == "win32":
        return [
            Path(root) / "Google/Chrome/Application/chrome.exe"
            for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
            if (root := os.getenv(name))
        ]
    return [Path(path) for name in ("google-chrome", "google-chrome-stable") if (path := shutil.which(name))]


def resolve_chrome_launch_options() -> ChromeLaunchOptions:
    if configured := os.getenv("APIVE_CHROME_PATH", "").strip():
        path = Path(configured).expanduser().absolute()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ChromeUnavailable("chrome_path_invalid", "Set APIVE_CHROME_PATH to an executable browser file.")
        return ChromeLaunchOptions(channel=None, executable_path=str(path))
    if any(path.is_file() and os.access(path, os.X_OK) for path in _chrome_candidates()):
        return ChromeLaunchOptions(channel="chrome", executable_path=None)
    raise ChromeUnavailable("chrome_not_found", "Install Google Chrome or set APIVE_CHROME_PATH to its executable.")


def browser_install_instruction() -> str:
    try:
        method = install_method(Path(sys.executable).parent / "apive")
    except UnknownInstallMethod:
        try:
            metadata.version("apive-collector")
            package = "apive-collector"
        except metadata.PackageNotFoundError:
            package = "apive"
    else:
        package = method.package
        if method.name == "pipx":
            return f"Install browser support with `pipx inject {package} playwright browser_cookie3`."
    return f"Install browser support with `uv tool install --force --python 3.12 '{package}[browser]'`."


def browser_preflight(*, require_cookie_reader: bool = False) -> BrowserPreflightResult:
    if importlib.util.find_spec("playwright") is None or (
        require_cookie_reader and importlib.util.find_spec("browser_cookie3") is None
    ):
        return BrowserPreflightResult(False, "browser_extra_missing", browser_install_instruction())
    try:
        resolve_chrome_launch_options()
    except ChromeUnavailable as exc:
        return BrowserPreflightResult(False, exc.code, str(exc))
    return BrowserPreflightResult(True, "ok", "Playwright and Google Chrome are available.")
