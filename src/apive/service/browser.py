"""Inspect local browser support and enable it in a managed tool installation."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from packaging.version import Version

from apive.auth.browser_preflight import ChromeUnavailable, browser_capability, resolve_chrome_launch_options
from apive.config import AppConfig
from apive.local_agent.upgrade import (
    InstallEnvironment,
    ProgressSink,
    detect_install_environment,
    tool_python_executable,
)
from apive.release import UNINSTALLED_VERSION, installed_version
from apive.service import update


def chrome_guidance(*, configured: bool = False) -> str:
    guidance = "" if configured else "Install Google Chrome or set APIVE_CHROME_PATH to its executable."
    if sys.platform in {"linux", "darwin"}:
        guidance += (
            " After changing APIVE_CHROME_PATH, re-register an installed daemon with "
            "apive daemon install or apive setup. Restart alone does not change its environment."
        )
    return guidance.strip()


def _manual_step(env: InstallEnvironment, version: str) -> str:
    requirement = f"{env.package}[browser]=={version}"
    if env.kind == "docker":
        return f"Install {requirement} on the host computer running the collector, outside Docker."
    if env.kind == "editable_checkout":
        return "Install the browser extra in your checkout with uv sync --extra browser."
    if env.kind == "uvx_cache":
        return f"Install a persistent tool with uv tool install --python 3.12 '{requirement}'."
    return f"Use the original package manager to install {requirement} in this environment."


def browser_status(env: InstallEnvironment | None = None, *, verified: bool = False) -> dict[str, Any]:
    env = env or detect_install_environment()
    capability = browser_capability()
    if verified:
        # The replacing process still has the previous interpreter's import caches.
        capability = replace(capability, playwright=True, cookie_reader=True)
    path = None
    if capability.chrome == "available":
        try:
            path = resolve_chrome_launch_options().executable_path
        except ChromeUnavailable as exc:
            capability = replace(
                capability, chrome="invalid_path" if exc.code == "chrome_path_invalid" else "not_found"
            )
    extras = list(env.method.extras) if env.method else []
    next_step = None
    if not capability.packages_installed or (env.method and "browser" not in extras):
        next_step = "apive browser enable" if env.method else _manual_step(env, installed_version())
    elif capability.chrome != "available":
        next_step = chrome_guidance()
    elif verified and os.getenv("APIVE_CHROME_PATH") and sys.platform in {"linux", "darwin"}:
        next_step = chrome_guidance(configured=True)
    return {
        "ok": True,
        **capability.to_payload(),
        "chrome_path": path,
        "packages_installed": capability.packages_installed,
        "ready_for_teams": capability.can_renew_teams,
        "ready_for_jira_browser": capability.can_capture_jira_browser,
        "install_kind": env.kind,
        "package": env.package,
        "extras": extras,
        "next_step": next_step,
    }


def enable_browser(
    config: AppConfig,
    confirm: Callable[[str], bool],
    *,
    progress: Callable[[str], None] | None = None,
    stream_installer: bool = False,
) -> update.UpdateResult:
    result = update.UpdateResult()
    progress = ProgressSink.wrap(progress) if progress is not None else None
    try:
        env = detect_install_environment()
        version = installed_version()
        method = env.method
        if env.kind not in ("uv_tool", "pipx") or not method or method.package != env.package:
            raise update.UpdateFailure(
                "unsupported_install", f"Cannot replace this {env.kind} installation.", _manual_step(env, version)
            )
        if not env.executable or env.executable == Path(sys.executable):
            raise update.UpdateFailure("missing_executable", "Cannot locate the installed CLI.", "apive browser status")
        parsed = Version(version)
        if version == UNINSTALLED_VERSION or parsed.local or parsed.is_devrelease:
            raise update.UpdateFailure("unreleased_version", "A published version is required.", "apive update --check")
        target = method.with_extras("browser")
        plan = update.UpdatePlan(
            method, target, env.executable, tool_python_executable(env), version, version, None, parsed.is_prerelease
        )
        if "browser" in method.extras:
            try:
                if progress:
                    progress(f"Verifying {method.package} {version}…")
                update._verify_installation(plan, method, version)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                pass
            else:
                result.payload = browser_status(env, verified=True) | {"status": "already_enabled"}
                return result
        if not shutil.which(method.name):
            raise update.UpdateFailure(
                "missing_installer", f"Install {method.name} or add it to PATH.", f"{method.name} --version"
            )
        update.execute_replacement(plan, config, result, confirm, progress=progress, stream_installer=stream_installer)
        result.payload.update(browser_status(replace(env, method=target), verified=True))
        if result.daemon_browser and not result.daemon_browser.can_renew_teams:
            result.payload["next_step"] = chrome_guidance()
            result.payload["ready_for_teams"] = False
    except update.UpdateFailure as exc:
        result.exit_code = exc.exit_code
        result.payload = dict(
            ok=False, code=exc.code, error=str(exc), next_step=exc.next_step, recovery_commands=exc.recovery
        )
    except Exception as exc:
        result.exit_code = 1
        result.payload = dict(ok=False, code="enable_failed", error=str(exc), next_step="apive browser status")
    return result
