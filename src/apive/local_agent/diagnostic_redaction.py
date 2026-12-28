"""Sanitize untrusted installer and verification diagnostics before display or retention."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from contextlib import suppress
from urllib.parse import unquote, unquote_plus, urlsplit

from apive.local_agent.package_index import configured_index, redact_index_url, unnamed_url

_INDEX_KEYS = {"APIVE_PYPI_INDEX_URL", "UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_INDEX_URL"}
_PROXY_KEYS = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_URL = re.compile(r"https?://(?:(?!https?://)[^\s?#])+(?:[?#]\S*)?", re.I)
_LABEL = r"(?:password|passwd|token|secret|api_key|auth|user|username)"
# A username such as "token" must not hide a field name from subsequent passes.
_SYNTAX = (
    rf"(?i:https?://|\bapive(?:-collector)?==|\b(?:{_LABEL}|(?:proxy-)?authorization)(?=[ \t]*[:=])"
    r"|\b(?:auth failed for|bearer)(?=[ \t]))"
)
_HEADER = re.compile(r"(?i)\b((?:proxy-)?authorization[ \t]*:[ \t]*)[^\r\n]+")
_FIELD = re.compile(
    rf"(?i)\b({_LABEL}[ \t]*[:=][ \t]*"
    r"|(?:auth failed for|bearer)[ \t]+)"
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|\[[^\]\r\n]*\]|[^\s,;]+)"""
)


def _canonical_escapes(value: str) -> str:
    return re.sub(r"%[0-9a-fA-F]{2}", lambda m: m[0].upper(), value)


class DiagnosticRedactor:
    """Capture credentials once for all output from a single subprocess."""

    def __init__(self, secrets: set[str]):
        patterns = []
        urls = []
        for token in sorted(secrets, key=len, reverse=True):
            literal = re.escape(_canonical_escapes(token))
            if token.lower().startswith(("https://", "http://")):
                urls.append(literal)
            elif len(token) >= 4:
                patterns.append(literal)
            elif len(token) >= 2:
                patterns.append(rf"(?<![^\W_]){literal}(?![^\W_])")
        self._secrets = re.compile("|".join([*urls, f"({_SYNTAX})", *patterns]))

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> DiagnosticRedactor:
        env = os.environ if env is None else env
        urls = []
        for key, value in env.items():
            if key.upper() in _INDEX_KEYS:
                urls.append(unnamed_url(value.strip()))
            elif key.upper() in _PROXY_KEYS:
                urls.append(value if "://" in value else "http://" + value.strip())
        for tool in ("uv", "pip"):
            with suppress(ValueError):
                if url := configured_index(tool, env):
                    urls.append(url)

        secrets = set()
        for url in urls:
            try:
                parts = urlsplit(url)
            except ValueError:
                continue
            for component in (parts.username, parts.password):
                if component:
                    secrets.update((component, unquote(component)))
            for param in parts.query.split("&"):
                if value := param.partition("=")[2]:
                    secrets.update((value, unquote(value), unquote_plus(value)))
        return cls(secrets)

    def sanitize(self, text: str) -> str:
        text = _ANSI.sub("", text)
        text = self._secrets.sub(lambda m: m[1] or "***", _canonical_escapes(text))
        text = _URL.sub(lambda match: redact_index_url(match[0]), text)
        text = re.sub(r"\?\S+", "", text)
        text = _HEADER.sub(r"\1***", text)
        return _FIELD.sub(r"\1***", text)


def sanitize_diagnostic_text(text: str, *, redactor: DiagnosticRedactor | None = None) -> str:
    return (redactor or DiagnosticRedactor.from_env()).sanitize(text)
