"""The images a Markdown text shows, by the reference its author wrote.

A Markdown file shows an image as an inline image (``![alt](diagram.png)``),
a reference image (``![alt][diagram]`` with ``[diagram]: diagram.png``), or
an HTML ``<img src="diagram.png">``. :func:`markdown_image_sources` returns
each reference once, in the order the text shows them, unresolved: the
connector that read the text knows what a relative reference is relative to::

    markdown_image_sources("![Flow](img/flow.png)\\n\\n<img src='logo.png'>")
    # ("img/flow.png", "logo.png")

Code is not an image: references inside fenced or inline code are skipped,
and so is an inline ``data:`` URI, which carries no file to read.
"""

from __future__ import annotations

import re

__all__ = ["markdown_image_sources"]

_FENCED_CODE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}(?P=fence)[ \t]*$|\Z)", re.MULTILINE | re.DOTALL)
_INLINE_CODE = re.compile(r"(?<!`)(?P<ticks>`+)(?!`).+?(?<!`)(?P=ticks)(?!`)", re.DOTALL)
_INLINE_IMAGE = re.compile(
    r"!\[(?:[^\]\\]|\\.)*\]\(\s*(?:<(?P<angled>[^>\n]*)>|(?P<bare>[^)\s]+))(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*\)"
)
_REFERENCE_IMAGE = re.compile(r"!\[(?P<alt>(?:[^\]\\]|\\.)*)\](?:\[(?P<label>[^\]]*)\])?(?![(\[:])")
_DEFINITION = re.compile(r"^ {0,3}\[(?P<label>[^\]]+)\]:[ \t]*(?:<(?P<angled>[^>\n]*)>|(?P<bare>\S+))", re.MULTILINE)
_HTML_IMAGE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*(?:\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)'|(?P<bare>[^\s>]+))", re.IGNORECASE)


def _label(value: str) -> str:
    return " ".join(value.split()).casefold()


def _without_code(markdown: str) -> str:
    """The text with each code span and fenced block blanked, so positions keep their order."""

    def blank(match: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", match.group(0))

    return _INLINE_CODE.sub(blank, _FENCED_CODE.sub(blank, markdown))


def markdown_image_sources(markdown: str) -> tuple[str, ...]:
    """Each image reference the text shows, once and in order, as written; see the module docstring."""

    text = _without_code(markdown)
    definitions: dict[str, str] = {}
    for match in _DEFINITION.finditer(text):
        definitions.setdefault(_label(match["label"]), match["angled"] if match["angled"] is not None else match["bare"])
    found: list[tuple[int, str]] = []
    for match in _INLINE_IMAGE.finditer(text):
        found.append((match.start(), match["angled"] if match["angled"] is not None else match["bare"]))
    for match in _REFERENCE_IMAGE.finditer(text):
        label = _label(match["label"] or match["alt"])
        if label in definitions:
            found.append((match.start(), definitions[label]))
    for match in _HTML_IMAGE.finditer(text):
        found.append((match.start(), match["double"] or match["single"] or match["bare"] or ""))
    sources: list[str] = []
    for _position, source in sorted(found):
        source = source.strip()
        if source and not source.lower().startswith("data:") and source not in sources:
            sources.append(source)
    return tuple(sources)
