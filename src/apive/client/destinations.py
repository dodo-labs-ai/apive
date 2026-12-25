"""Inspect the independent local, collection and agent destinations without exposing credentials."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from apive.client import plugin_config
from apive.client.api_target import Edition, canonical_origin
from apive.client.capability_discovery import discover_target
from apive.config import AppConfig
from apive.local_agent.device_identity import DeviceIdentityStore
from apive.local_agent.service import DaemonCredentialStore, DaemonServiceManager
from apive.paths import resolve_paths
from apive.server.web_service import WebServiceManager
from apive.service.user_service import UserServiceError
from apive.storage.recovery_points import RecoveryPoints, local_schema_version


def _origin(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return canonical_origin(value.strip())
    except ValueError:
        return None


def _health(origin: str, path: str) -> int | None:
    """Probe public health without forwarding a token, proxying loopback or following redirects."""
    try:
        local = urlsplit(origin).hostname in {"127.0.0.1", "localhost", "::1"}
        with httpx.stream("GET", origin + path, timeout=2, trust_env=not local) as response:
            return response.status_code
    except (OSError, ValueError, httpx.HTTPError):
        return None


def running_web_origin(config: AppConfig) -> str | None:
    try:
        probe = RecoveryPoints.for_config(config).lock().probe()
    except OSError:
        return None
    owner = probe.owner or {}
    if probe.locked_exclusively and owner.get("role") == "web":
        origin = _origin(owner.get("url"))
        if origin and urlsplit(origin).hostname == "127.0.0.1":
            return origin
    return None


def _service_status(manager: type[DaemonServiceManager] | type[WebServiceManager]) -> dict:
    try:
        status = manager.current().status()
        return {k: status[k] for k in ("installed", "running", "state", "port") if k in status}
    except (UserServiceError, OSError):
        return {"state": "unavailable"}


def _local(config: AppConfig) -> dict:
    service = _service_status(WebServiceManager)
    port = service.get("port", config.server.admin_api_port)
    origin = running_web_origin(config) or f"http://127.0.0.1:{port}"
    return {
        "service": service,
        "origin": origin,
        "health": _health(origin, "/api/v1/health"),
        "data_root": str(config.base_dir),
        "core_schema_version": local_schema_version(Path(config.storage.db_path)),
    }


def _daemon() -> dict:
    paths = resolve_paths()
    report = {"service": _service_status(DaemonServiceManager), "origin": None, "edition": None, "auth": "none"}
    try:
        device = DeviceIdentityStore(paths.device_path).load()
        if device:
            report.update(device_name=device.name, device_id=device.device_id)
    except (ValueError, AttributeError):
        report["device"] = "invalid"
    if paths.daemon_service_config_path.exists():
        credentials = DaemonCredentialStore(paths.daemon_service_config_path)
        try:
            target = credentials.load()
            report.update(origin=_origin(target.api_url), edition=target.edition)
            if target.keyring_account:
                credentials.environment()
                report["auth"] = "keyring"
            elif target.edition == "cloud":
                report["auth"] = "missing"
        except UserServiceError:
            report["auth"] = "missing"
    return report


def _agent_config(settings: Mapping[str, Any]) -> dict:
    edition = settings.get("APIVE_EDITION")
    return {
        "origin": _origin(settings.get("APIVE_API_URL")),
        "edition": edition if edition in ("cloud", "oss") else None,
        "token_configured": bool(str(settings.get("APIVE_API_TOKEN") or "").strip()),
    }


def _json_config(path: str, *keys: str) -> dict:
    try:
        data = json.loads((Path.home() / path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data if isinstance(data, dict) else {}


def destinations(config: AppConfig, cli: dict) -> dict:
    active = cli["active"]
    targets = cli["targets"]
    saved = targets.get(active)
    saved_origin = _origin(saved.get("api_url")) if isinstance(saved, dict) else None
    cursor = _json_config(".cursor/mcp.json", "mcpServers", "apive")
    cursor_env = cursor.get("env")
    agents = {
        "codex": _agent_config(plugin_config._codex_apive_config()),
        "claude": _agent_config(_json_config(".claude/settings.json", "env")),
        "cursor": _agent_config(cursor_env if isinstance(cursor_env, dict) else cursor),
    }
    shell = _agent_config(os.environ)
    daemon = _daemon()
    notices: list[str] = []
    known_cloud = {
        _origin(target.get("api_url"))
        for target in targets.values()
        if isinstance(target, dict) and target.get("edition") == "cloud"
    }
    if daemon["edition"] == "cloud":
        known_cloud.add(daemon["origin"])
    known_cloud.discard(None)
    for name, settings in {**agents, "shell": shell}.items():
        if settings["edition"] is None and settings["origin"] in known_cloud:
            settings["edition"] = "cloud"
        if settings["edition"] == "cloud" and not settings["token_configured"]:
            notices.append(f"Set APIVE_API_TOKEN in the {name} configuration for its Cloud target.")
    if shell["origin"] and any(
        other and other != shell["origin"] for other in (saved_origin, agents["codex"]["origin"])
    ):
        notices.append("APIVE_API_URL overrides a saved CLI or Codex target. Unset it to use the saved target.")
    effective = shell if shell["origin"] else agents["codex"]
    if daemon["edition"] == "cloud" and (
        not effective["origin"]
        or effective["edition"] == "oss"
        or urlsplit(effective["origin"]).hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        notices.append("The daemon uploads to Cloud while MCP targets local Apive. Check `apive mcp status`.")
    if daemon["auth"] == "missing":
        notices.append("Run `apive setup` to restore the daemon's credentials.")
    return {
        "local": _local(config),
        "daemon": daemon,
        "cli": {
            "shell_override": shell["origin"],
            "active": active,
            "origin": saved_origin,
            "targets": sorted(targets),
        },
        "agents": agents,
        "notices": notices,
    }


def mcp_status() -> dict[str, Any]:
    settings = plugin_config._configuration_source()
    source = (
        "environment"
        if os.getenv("APIVE_API_URL", "").strip()
        else ("codex_config" if settings.get("APIVE_API_URL", "").strip() else "local_default")
    )
    report = {
        "source": source,
        **_agent_config(settings),
        "capability": "unavailable",
        "health": None,
        "listChanged": False,
        "session": "Start a new agent session after switching editions. MCP caches its tools.",
    }
    try:
        target = plugin_config.configured_target(discovery_timeout_seconds=2)
    except ValueError:
        report["error"] = "Check APIVE_API_URL, the server's availability and APIVE_EDITION."
        return report
    report.update(
        origin=target.origin,
        edition=target.edition.value,
        expected_tools="core (5 tools)" if target.edition is Edition.OSS else "cloud (core + memory)",
        health=_health(target.origin, target.health_path),
    )
    try:
        live = discover_target(target.origin, timeout_seconds=2)
        report["capability"] = "ok" if live.edition == target.edition else "edition mismatch"
    except ValueError:
        pass
    if target.authentication_required and not report["token_configured"]:
        report["error"] = f"Set APIVE_API_TOKEN for {target.origin}."
    return report
