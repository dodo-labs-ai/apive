"""Resolve exactly the browser the device's Playwright session will launch."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from apive.local_agent.device_report import ChromeStatus, DeviceBrowserCapability
from apive.local_agent.upgrade import detect_install_environment, shell_command
from apive.release import installed_version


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
    configured = os.getenv("APIVE_CHROME_PATH", "").strip()
    try:
        candidates = [Path(configured).expanduser()] if configured else _chrome_candidates()
    except (OSError, RuntimeError):
        candidates = []
    for path in candidates:
        try:
            if path.is_file() and os.access(path, os.X_OK):
                return ChromeLaunchOptions(channel=None, executable_path=str(path.absolute()))
        except OSError:
            continue
    if configured:
        raise ChromeUnavailable("chrome_path_invalid", "Set APIVE_CHROME_PATH to an executable browser file.")
    raise ChromeUnavailable("chrome_not_found", "Install Google Chrome or set APIVE_CHROME_PATH to its executable.")


def _installed(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (OSError, ImportError, ValueError):
        return False


def browser_capability() -> DeviceBrowserCapability:
    chrome: ChromeStatus = "available"
    try:
        resolve_chrome_launch_options()
    except ChromeUnavailable as exc:
        chrome = "invalid_path" if exc.code == "chrome_path_invalid" else "not_found"
    return DeviceBrowserCapability(_installed("playwright"), _installed("browser_cookie3"), chrome)


def browser_install_instruction() -> str:
    env = detect_install_environment()
    if env.kind in ("uv_tool", "pipx"):
        return "Run `apive browser enable`."
    command = shell_command(["python", "-m", "pip", "install", f"{env.package}[browser]=={installed_version()}"])
    return f"Install browser support in this environment with `{command}`."


def browser_preflight(*, require_cookie_reader: bool = False) -> BrowserPreflightResult:
    if not _installed("playwright") or (require_cookie_reader and not _installed("browser_cookie3")):
        return BrowserPreflightResult(False, "browser_extra_missing", browser_install_instruction())
    try:
        resolve_chrome_launch_options()
    except ChromeUnavailable as exc:
        return BrowserPreflightResult(False, exc.code, str(exc))
    return BrowserPreflightResult(True, "ok", "Playwright and Google Chrome are available.")
