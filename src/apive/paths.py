"""Resolve Apive's storage, configuration and runtime locations without creating them."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, fields
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ApivePaths:
    source: str
    root: Path
    data_dir: Path
    config_dir: Path
    state_dir: Path
    logs_dir: Path
    cache_dir: Path
    runtime_dir: Path
    backups_dir: Path
    receipts_dir: Path
    secrets_dir: Path
    browser_profiles_dir: Path
    llm_failure_trace_dir: Path
    db_path: Path
    chroma_path: Path
    docs_path: Path
    config_path: Path
    cli_config_path: Path
    manifest_path: Path
    daemon_service_config_path: Path
    web_service_config_path: Path
    device_path: Path
    device_credentials_path: Path
    local_agent_state_path: Path
    local_agent_lock_path: Path
    workspace_bindings_path: Path
    secret_key_path: Path

    def describe(self) -> dict[str, object]:
        result: dict[str, object] = {"source": self.source}
        for field in fields(self):
            path = getattr(self, field.name)
            if isinstance(path, Path):
                result[field.name] = {"path": str(path), "exists": path.exists()}
        return result


@lru_cache(maxsize=1)
def _warn_conflict(home: Path, base: Path) -> None:
    logging.getLogger(__name__).warning("APIVE_HOME (%s) takes priority over APIVE_BASE_DIR (%s)", home, base)


def resolve_paths(
    base_dir: Path | None = None,
    *,
    home: Path | None = None,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> ApivePaths:
    """An explicit installation root is portable. Per-file overrides always win."""
    source_env = os.environ if env is None else env

    def _env_path(name: str) -> Path | None:
        value = source_env.get(name, "").strip()
        return Path(value).expanduser().absolute() if value else None

    home = home or (Path(source_env["HOME"]) if env is not None and source_env.get("HOME") else Path.home())
    platform = platform or sys.platform
    portable = _env_path("APIVE_HOME")
    base = _env_path("APIVE_BASE_DIR")
    if portable and base and portable != base:
        _warn_conflict(portable, base)

    source = "platform_default"
    if base_dir is not None:
        source, root = "explicit", Path(base_dir).expanduser().absolute()
    elif portable:
        source, root = "APIVE_HOME", portable
    elif base:
        source, root = "APIVE_BASE_DIR", base
    elif (home / ".apive").is_dir():
        source, root = "legacy_home", home / ".apive"

    if source != "platform_default":
        data = config = state = runtime = root
        logs, cache = root / "logs", root / "cache"
    elif platform == "darwin":
        root = data = config = state = runtime = home / "Library/Application Support/Apive"
        logs, cache = home / "Library/Logs/Apive", home / "Library/Caches/Apive"
    elif platform == "win32":
        root = (_env_path("LOCALAPPDATA") or home / "AppData/Local") / "Apive"
        data, config, state = root / "data", root / "config", root / "state"
        logs, cache, runtime = root / "logs", root / "cache", root / "runtime"
    else:
        root = data = (_env_path("XDG_DATA_HOME") or home / ".local/share") / "apive"
        config = (_env_path("XDG_CONFIG_HOME") or home / ".config") / "apive"
        state = (_env_path("XDG_STATE_HOME") or home / ".local/state") / "apive"
        cache = (_env_path("XDG_CACHE_HOME") or home / ".cache") / "apive"
        logs = state / "logs"
        run = _env_path("XDG_RUNTIME_DIR")
        runtime = run / "apive" if run and run.is_dir() and os.access(run, os.W_OK) else state

    def storage_path(variable: str, default: str) -> Path:
        return data / Path(source_env.get(variable, "").strip() or default).expanduser()

    daemon = _env_path("APIVE_DAEMON_SERVICE_CONFIG") or config / "daemon-service.json"
    return ApivePaths(
        source=source,
        root=root,
        data_dir=data,
        config_dir=config,
        state_dir=state,
        logs_dir=logs,
        cache_dir=cache,
        runtime_dir=runtime,
        backups_dir=data / "backups",
        receipts_dir=data / "receipts",
        secrets_dir=data / "secrets",
        browser_profiles_dir=data / "browser-profiles",
        llm_failure_trace_dir=_env_path("APIVE_LLM_FAILURE_TRACE_DIR") or logs / "llm-failure-traces",
        db_path=storage_path("APIVE_STORAGE_DB_PATH", "db/apive.db"),
        chroma_path=storage_path("APIVE_STORAGE_CHROMA_PATH", "vectors/chroma"),
        docs_path=storage_path("APIVE_STORAGE_DOCS_PATH", "documents"),
        config_path=config / "config.toml",
        cli_config_path=_env_path("APIVE_CLI_CONFIG") or config / "cli.toml",
        manifest_path=data / "manifest.json",
        daemon_service_config_path=daemon,
        web_service_config_path=config / "web-service.json",
        device_path=daemon.with_name("device.json"),
        device_credentials_path=daemon.with_name("device-credentials.json"),
        local_agent_state_path=_env_path("APIVE_LOCAL_AGENT_STATE") or state / "local-agent-state.json",
        local_agent_lock_path=_env_path("APIVE_LOCAL_AGENT_LOCK") or runtime / "local-agent-daemon.lock",
        workspace_bindings_path=_env_path("APIVE_WORKSPACE_BINDINGS_FILE") or config / "workspace-bindings.json",
        secret_key_path=_env_path("APIVE_SECRET_KEY_FILE") or data / "secrets/source-secrets.key",
    )
