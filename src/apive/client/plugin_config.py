"""Shared configuration helpers for installable Apive agent plugins.

Hooks are not launched as MCP servers, so they do not automatically inherit MCP
stdio process environment. Keep a tiny stdlib resolver here so hooks and MCP
tools agree on the same endpoint and token without copying secrets into hook
command strings or registering a second manual MCP server.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Mapping

if __package__:
    from .api_target import ApiveTarget, build_target
    from .capability_discovery import discover_target
else:  # pragma: no cover - direct file load used by packaged integrations
    from apive.client.api_target import ApiveTarget, build_target
    from apive.client.capability_discovery import discover_target


_CONFIG_CACHE: dict[str, str] | None = None
_BASIC_TOML_STRING = re.compile(
    r'(?:[^"\\\x00-\x1f]|\\(?:["\\btnfr]|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}))*\Z'
)


# How long discovery waits for the capability document of a URL whose edition is not configured.
DISCOVERY_TIMEOUT_SECONDS = 10.0


def configured_target(*, discovery_timeout_seconds: float = DISCOVERY_TIMEOUT_SECONDS) -> ApiveTarget:
    configuration = _configuration_source()
    return _target_for_configuration(
        configuration.get("APIVE_API_URL", "").strip(),
        configuration.get("APIVE_EDITION", "").strip(),
        discovery_timeout_seconds,
    )


@lru_cache(maxsize=8)
def _target_for_configuration(origin: str, edition: str, discovery_timeout_seconds: float) -> ApiveTarget:
    if not origin:
        return build_target(origin=None)
    if edition:
        return build_target(origin=origin, edition=edition)
    try:
        return discover_target(origin, timeout_seconds=discovery_timeout_seconds)
    except ValueError as exc:
        # Discovery validates the origin before making a network request.
        if getattr(exc, "code", None) == "apive_capability_unavailable":
            exc.origin = origin.rstrip("/")
        raise


def configured_api_token() -> str:
    return _configuration_source().get("APIVE_API_TOKEN", "").strip()


def _configuration_source() -> Mapping[str, str]:
    """The one place the target and its token come from, so a token only goes to its own URL.

    The environment wins when it sets ``APIVE_API_URL``; otherwise the
    ``[apive]`` table of Codex's ``config.toml`` does when it names a URL;
    otherwise the environment, which then reaches the local default target.
    """
    if os.getenv("APIVE_API_URL", "").strip():
        return os.environ
    config = _codex_apive_config()
    if config.get("APIVE_API_URL", "").strip():
        return config
    return os.environ


def _codex_apive_config() -> Mapping[str, str]:
    global _CONFIG_CACHE
    if _CONFIG_CACHE is not None:
        return _CONFIG_CACHE

    config_path = _codex_config_path()
    if config_path is None:
        _CONFIG_CACHE = {}
        return _CONFIG_CACHE

    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError:
        _CONFIG_CACHE = {}
        return _CONFIG_CACHE

    _CONFIG_CACHE = _parse_toml_string_table(text, "apive")
    return _CONFIG_CACHE


def _codex_config_path() -> Path | None:
    explicit = os.getenv("APIVE_CODEX_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    codex_home = os.getenv("CODEX_HOME")
    if codex_home:
        return Path(codex_home).expanduser() / "config.toml"
    default = Path.home() / ".codex" / "config.toml"
    return default if default.exists() else None


def _parse_toml_string_table(text: str, table_name: str) -> dict[str, str]:
    table_header = f"[{table_name}]"
    current: str | None = None
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line
            continue
        if current != table_header:
            continue
        match = re.match(r"([A-Za-z0-9_]+)\s*=\s*\"(.*)\"\s*$", line)
        if match:
            try:
                values[match.group(1)] = _unescape_basic_toml_string(match.group(2))
            except (UnicodeDecodeError, ValueError):
                continue
    return values


def _unescape_basic_toml_string(value: str) -> str:
    if _BASIC_TOML_STRING.fullmatch(value) is None:
        raise ValueError("invalid TOML basic string")
    return bytes(value, "utf-8").decode("unicode_escape")
