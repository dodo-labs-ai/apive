"""Redact untrusted installer and verification diagnostics before display or retention."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import unquote, unquote_plus, urlsplit

from apive.update_check import configured_index, redact_index_url, unnamed_url


def diagnostic_secrets(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Capture encoded and decoded credentials once before reading child output."""
    env = os.environ if env is None else env
    keys = {
        "APIVE_PYPI_INDEX_URL",
        "UV_DEFAULT_INDEX",
        "UV_INDEX_URL",
        "PIP_INDEX_URL",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    }
    urls = []
    for key, value in env.items():
        if key.upper() in keys:
            if key.upper().endswith("_PROXY") and "://" not in value:
                value = "http://" + value.strip()
            urls.append(value)
    for tool in ("uv", "pip"):
        try:
            if url := configured_index(tool, env):
                urls.append(url)
        except ValueError:
            continue
    secrets = set()
    for value in urls:
        url = unnamed_url(value.strip())
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        for component in (parts.username, parts.password):
            if component:
                secrets.update((component, unquote(component)))
        for parameter in parts.query.split("&"):
            value = parameter.partition("=")[2]
            if value:
                secrets.update((value, unquote(value), unquote_plus(value)))
    return tuple(sorted(secrets, key=len, reverse=True))


_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")
_DECORATION = " \t│┃┆┊└├╰─▶▸►→|>\\↩↪"
_DIAGNOSTIC_URL = re.compile(r"https?://(?:(?!https?://)[^\s?#])+(?:[?#]\S*)?", re.IGNORECASE)


_LABEL = r"(?:token|password|passwd|secret|api_key|auth|user|username)"
_HEADER = re.compile(r"(?i)\b((?:proxy-)?authorization\s*:\s*)[^\r\n]+")
_FIELD = re.compile(
    rf"(?i)\b({_LABEL}\s*[:=]\s*)"
    r"""(?:"[^"]*"|'[^']*'|\[[^\]]*\]|[^\s,;]+)"""
)

_AUTH_VALUE = re.compile(r"(?i)\b((?:auth failed for|bearer)[ \t]+)\S+")
_SHORT_LABEL = r"(?:password|passwd|token|secret|auth)"
_SHORT_END = r"(?=$|[\s,;.:!?)\]])"
_SHORT_FIELD = re.compile(rf"(?i)\b({_SHORT_LABEL}[ \t]+)\S{_SHORT_END}")
_CONTEXT = re.compile(rf"""(?i)(?:://|[?=:]|auth failed for|bearer|\b{_SHORT_LABEL}[ \t]+)\s*['"\[(]*$""")
_OMITTED = "[long installer line omitted]\n"


def _canonical_escapes(text: str) -> str:
    return _ESCAPE.sub(lambda match: match[0].upper(), text)


_LABEL_PREFIX = re.compile(
    rf"(?i)https?://|\b(?:proxy-)?authorization(?=\s*:)|\b{_LABEL}(?=\s*[:=])|"
    rf"\b(?:auth failed for|bearer)(?=[ \t])|\b{_SHORT_LABEL}(?=[ \t]+\S{_SHORT_END})"
)
_REMOVE_DECORATION = str.maketrans("", "", _DECORATION)
_WRAP_MARGIN = re.compile(rf"[{re.escape(_DECORATION)}\r\n]+")


def _standalone(source: str, left: int, right: int, token: str) -> bool:
    """Keep URL schemes, field names and incidental short substrings readable."""
    label = _LABEL_PREFIX.match(source, left)
    if label and right <= label.end() and "://" not in token:
        return False
    if len(token) >= 4:
        return True
    before, after = source[max(0, left - 1) : left], source[right : right + 1]
    if len(token) == 1:
        return bool(before and after and before in "'\"[(<" and after in "'\"])>")
    return not (before.isalnum() or after.isalnum())


@dataclass(frozen=True)
class OmittedLine:
    """Only the visible suffix participates in matching. Never print it."""

    suffix: str = ""


class DiagnosticTail:
    """Keep the last visible characters even when a read splits an ANSI sequence."""

    def __init__(self, limit: int):
        self.limit = limit
        self.suffix = ""
        self._escape = ""

    def feed(self, chunk: str) -> None:
        if not self.limit:
            return
        text = self._escape + chunk
        self._escape = ""
        partial = re.search(r"\x1b(?:\[[0-9;?]*[ -/]*)?\Z", text)
        if partial:
            # A CSI sequence can contain an arbitrary number of parameters.
            self._escape = "\x1b" if partial[0] == "\x1b" else "\x1b["
            text = text[: partial.start()]
        self.suffix = (self.suffix + _ANSI.sub("", text).rstrip("\r\n"))[-self.limit :]


@dataclass(frozen=True)
class _Projection:
    text: str
    indices: list[int]

    @classmethod
    def from_text(cls, source: str, *, decorated: bool) -> _Projection:
        """Keep source coordinates when joining physical lines for comparison."""
        indices = []
        indent = False
        for i, char in enumerate(source):
            if char in "\r\n":
                indent = True
                continue
            if indent and char in " \t":
                continue
            indent = False
            if not decorated or char not in _DECORATION:
                indices.append(i)
        text = _canonical_escapes("".join(source[i] for i in indices))
        # The last hex digit may arrive on the next physical line.
        text = re.sub(r"%[a-f]$", lambda m: m[0].upper(), text)
        return cls(text, indices)


def _matches(text: str, token: str) -> Iterable[tuple[int, int]]:
    """Overlapping occurrences and every suffix that can continue on the next line."""
    start = text.find(token[0])
    while start >= 0:
        size = min(len(token), len(text) - start)
        if text.startswith(token[:size], start):
            yield start, start + size
        start = text.find(token[0], start + 1)


def _mask(source: str, spans: set[tuple[int, int]], hidden: int) -> str:
    """Union overlapping source spans before making any substitutions."""
    parts = []
    cursor = hidden
    for start, end in sorted(spans):
        if end <= cursor:
            continue
        if start >= cursor or cursor == hidden:
            parts.extend((source[cursor:start], "***"))
        cursor = end
    parts.append(source[cursor:])
    return "".join(parts)


def _margin(source: str, start: int, end: int, literal: str, *, leading: bool) -> int | None:
    """Match literal punctuation in order, allowing wrap markers between characters.

    The outermost match includes the credential even when a marker repeats its
    punctuation, as in a literal pipe followed by a pipe-prefixed continuation.
    """
    edge = None
    for char in literal if leading else reversed(literal):
        pos = source.find(char, start, end) if leading else source.rfind(char, start, end)
        if pos < 0:
            return None
        if leading:
            start = pos + 1
        else:
            end = pos
        if edge is None:
            edge = pos if leading else pos + 1
    return edge


def _scan(source: str, tokens: tuple[str, ...], spans: set[tuple[int, int]]) -> int:
    """Return the earliest unresolved source index across both views."""
    pending = len(source)

    def retain(left: int, right: int) -> None:
        nonlocal pending
        pending = min(pending, left)
        # Preserve interrupted credentials at EOF or before unrelated output.
        if right - left >= 3 or _CONTEXT.search(source[:left]) or source[left] in _DECORATION.strip():
            spans.add((left, right))

    for decorated in (False, True):
        view = _Projection.from_text(source, decorated=decorated)
        for token in tokens:
            key = token
            leading = trailing = ""
            if decorated:
                key = token.translate(_REMOVE_DECORATION)
                leading = token[: len(token) - len(token.lstrip(_DECORATION))]
                trailing = token[len(token.rstrip(_DECORATION)) :]
                if leading:
                    margin = view.indices[-1] + 1 if view.indices else 0
                    pos = source.find(leading[0], margin)
                    if pos >= 0 and len(token) > 1:
                        retain(pos, pos + 1)
                if not key:
                    # Credentials made entirely of marker characters have no
                    # non-decoration anchors. Match within a single margin.
                    if len(token) > 1:
                        for run in _WRAP_MARGIN.finditer(source):
                            left = _margin(source, run.start(), run.end(), token, leading=True)
                            right = _margin(source, run.start(), run.end(), token, leading=False)
                            if left is not None and right is not None and _standalone(source, left, right, token):
                                spans.add((left, right))
                    continue
            for start, end in _matches(view.text, key):
                left, right = view.indices[start], view.indices[end - 1] + 1
                if leading:
                    first = view.indices[start - 1] + 1 if start else 0
                    edge = _margin(source, first, left, leading, leading=True)
                    if edge is None:
                        continue
                    left = edge
                if end - start < len(key):
                    retain(left, right)
                    continue
                if trailing:
                    last = view.indices[end] if end < len(view.indices) else len(source)
                    edge = _margin(source, right, last, trailing, leading=False)
                    if last == len(source):
                        retain(left, right)
                    if edge is None:
                        continue
                    right = edge
                if decorated and "\n" not in source[left:right] and "\r" not in source[left:right]:
                    continue
                if _standalone(source, left, right, token):
                    spans.add((left, right))
    return pending


def _flush_boundary(source: str, pending: int, spans: set[tuple[int, int]]) -> int:
    """Emit whole lines without splitting a credential or a structural URL."""
    if pending == len(source):
        return pending
    cut = source.rfind("\n", 0, pending) + 1
    for start, end in sorted(spans, reverse=True):
        if start < cut < end:
            cut = source.rfind("\n", 0, start) + 1
    return cut


def sanitized_diagnostic_lines(lines: Iterable[str | OmittedLine], secrets: tuple[str, ...]) -> Iterable[str]:
    """Scan a bounded window in both views, then sanitize local fields per line."""
    tokens = tuple(sorted({_canonical_escapes(token) for token in secrets if token}, key=len, reverse=True))
    window = max(map(len, tokens), default=0)

    def clean(text: str) -> str:
        text = _SHORT_FIELD.sub(r"\1***", text)
        text = _AUTH_VALUE.sub(r"\1***", text)
        text = _DIAGNOSTIC_URL.sub(lambda match: redact_index_url(match[0]), text)
        text = re.sub(r"\?\S+", "", text)
        text = _HEADER.sub(r"\1***", text)
        return _FIELD.sub(r"\1***", text)

    def flush(cut: int) -> str:
        complete = {span for span in spans if span[1] <= cut}
        masked = _mask(source[:cut], complete, hidden)
        return "".join(clean(line) for line in masked.splitlines(keepends=True))

    source = ""
    hidden = 0
    spans: set[tuple[int, int]] = set()
    for item in lines:
        if isinstance(item, OmittedLine):
            if source:
                yield flush(len(source))
            yield _OMITTED
            source = item.suffix + "\n"
            hidden = len(source)
            spans.clear()
            continue
        source += _canonical_escapes(_ANSI.sub("", item))
        pending = _scan(source, tokens, spans) if tokens else len(source)
        cut = _flush_boundary(source, pending, spans)
        if cut:
            if cut > hidden:
                yield flush(cut)
            source = source[cut:]
            hidden = max(0, hidden - cut)
            spans = {(start - cut, end - cut) for start, end in spans if start >= cut}
        if len(source) > 8192 + window:
            yield _OMITTED
            source = source.rstrip("\r\n")[-window:] + "\n"
            hidden = len(source)
            spans.clear()
    if source:
        yield flush(len(source))


def sanitize_diagnostic_text(text: str, *, extra_secrets: tuple[str, ...] | None = None) -> str:
    """Apply the same redaction to captured diagnostics and live installer output."""
    secrets = diagnostic_secrets() if extra_secrets is None else extra_secrets
    return "".join(sanitized_diagnostic_lines(text.splitlines(keepends=True), secrets))
