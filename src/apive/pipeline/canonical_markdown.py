"""Canonical Markdown: the one form every Source stores its body text in.

A Source converts its provider's body to canonical Markdown before the body is
stored as an Observation. Nothing after that point knows any provider's markup:
extraction, comparison and Source Passages all read the same text.

The contract
------------

- Headings, paragraphs, links, emphasis, strikethrough and inline code are
  CommonMark with GFM. A link whose title repeats its text or address keeps no
  title, and a link whose text is its address is the bare address.
- Ordered and bullet lists are Markdown lists; an ordered list keeps its start
  number.
- A code block is a fenced block with its language.
- A table is a pipe table with its header once and trimmed cells. A spanned
  cell repeats its value in each cell it covers. A table without a header row
  takes its first row as the header. A caption is a paragraph before it.
- A task is ``- [x]`` or ``- [ ]``.
- A panel, admonition or callout is a block quote that starts with a bold
  label: ``> **Info:** title``, or ``> **Info**`` without a title.
- A description list is its terms in bold, each followed by its descriptions.
- A user mention is ``@Display Name`` when the provider gives the name,
  otherwise ``@user:<id>``.
- An image is ``![alt](address)``; an attachment is ``[attachment: name]``.
- Colour, font, size, alignment, layout, ids and classes are dropped. This is
  the declared set of omissions; every other element keeps its text.
- Raw HTML is never stored. Text that reads as a tag is escaped.

The converter is total. An element it does not know is never an error and
never loses its text: its children are converted in its place. A Source whose
provider has elements of its own subclasses :class:`CanonicalMarkdownConverter`
and adds one ``convert_<element>`` method for each; ``markdownify`` dispatches
by element name, so ``ac:task`` reaches ``convert_ac_task``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

import markdownify
from bs4 import BeautifulSoup, Comment, Tag
from markdown_it import MarkdownIt

__all__ = [
    "CanonicalMarkdownConverter",
    "canonicalize_markdown",
    "labelled_quote",
    "to_canonical_markdown",
]

_RE_BLANK_LINES = re.compile(r"\n{3,}")
_RE_EMPTY_HEADING = re.compile(r"^#{1,6}[ \t]*$", re.MULTILINE)
_RE_TRAILING_SPACE = re.compile(r"[ \t]+$", re.MULTILINE)
_RE_EMPTY_LINK = re.compile(r"(?<!!)\[\s*\]\([^)]*\)")
_RE_LIST_MARKER = re.compile(r"^(?:[-*+]|\d+[.)])\s+(?!\[[ x]\])")
_RE_TASK_GAP = re.compile(r"^(\s*- \[[ x]\]) {2,}")
_RE_TAG_LIKE = re.compile(r"<(?=[A-Za-z/!?])")
_RE_LANGUAGE_CLASS = re.compile(r"^(?:language|lang|code|brush|highlight-source)[-:](?P<language>[\w#+.-]+)$")
# Characters a reader never sees: non-breaking and zero-width spaces.
_INVISIBLE = str.maketrans({" ": " ", "​": "", "‌": "", "‍": "", "﻿": ""})
_DROPPED = ["script", "style", "noscript", "template", "button", "colgroup", "col"]
_FENCE = "```"


def labelled_quote(label: str, title: str, body: str) -> str:
    """A panel as the contract writes it: a block quote led by its bold label and title."""

    title = " ".join(title.split())
    if len(title) > 4 and title.startswith("**") and title.endswith("**"):
        title = title[2:-2].strip()
    head = f"**{label}:** {title}" if title and title.lower() != label.lower() else f"**{label}**"
    lines = [head, *([""] if body.strip() else []), *body.strip("\n").split("\n")] if body.strip() else [head]
    return "\n\n" + "\n".join(f"> {line}".rstrip() for line in lines) + "\n\n"


def _fenced(code: str, language: str = "") -> str:
    fence = _FENCE
    while fence in code:
        fence += "`"
    return f"\n\n{fence}{language}\n{code.strip(chr(10))}\n{fence}\n\n"


def _cell_text(markdown: str) -> str:
    """A cell's Markdown on one line; the items of a list in it are separated by semicolons."""

    lines = [" ".join(line.split()) for line in markdown.splitlines() if line.strip()]
    items = [_RE_LIST_MARKER.sub("", line) for line in lines]
    separator = "; " if items != lines else " "
    return separator.join(items).replace("|", r"\|")


class CanonicalMarkdownConverter(markdownify.MarkdownConverter):
    """HTML to canonical Markdown under the contract above."""

    class Options(markdownify.MarkdownConverter.DefaultOptions):
        autolinks = True
        bullets = "-"
        heading_style = markdownify.ATX
        newline_style = markdownify.BACKSLASH
        strip_document = markdownify.STRIP
        # Intraword underscores are literal in CommonMark; escaping them is noise to a reader.
        escape_underscores = False

    # -- text ------------------------------------------------------------

    def escape(self, text, parent_tags):
        return _RE_TAG_LIKE.sub(r"\\<", super().escape(text, parent_tags))

    def process_text(self, el, parent_tags=None):
        if isinstance(el, Comment):
            return ""
        return super().process_text(el, parent_tags)

    def convert_a(self, el, text, parent_tags):
        if "_noformat" in parent_tags:
            return text
        prefix, suffix, text = markdownify.chomp(text)
        href = (el.get("href") or "").strip()
        if not text:
            return ""
        if not href or href.startswith(("javascript:", "#")):
            return prefix + text + suffix
        if text.replace(r"\_", "_") == href:
            return prefix + href + suffix
        title = " ".join((el.get("title") or "").split())
        keep_title = title and title not in {href, text.replace(r"\_", "_")}
        title_part = ' "%s"' % title.replace('"', r"\"") if keep_title else ""
        return f"{prefix}[{text}]({href}{title_part}){suffix}"

    def convert_img(self, el, text, parent_tags):
        src = (el.get("src") or "").strip()
        alt = " ".join((el.get("alt") or el.get("title") or "").split())
        if not src:
            return alt
        return f"![{alt}]({src})"

    def convert_input(self, el, text, parent_tags):
        if (el.get("type") or "").lower() == "checkbox":
            return "[x] " if el.has_attr("checked") else "[ ] "
        return ""

    def convert_time(self, el, text, parent_tags):
        return (el.get("datetime") or "").strip() or text

    # -- blocks ----------------------------------------------------------

    def convert_pre(self, el, text, parent_tags):
        code = el.get_text()
        if not code.strip():
            return ""
        if "_inline" in parent_tags:
            return "`" + " ".join(code.split()).replace("`", "'") + "`"
        return _fenced(code, self.code_language(el))

    def code_language(self, el: Tag) -> str:
        """The language a code block declares on itself or its code element."""

        for node in (el, el.find("code")):
            if not isinstance(node, Tag):
                continue
            if node.get("data-language"):
                return str(node["data-language"]).strip()
            for name in node.get("class") or ():
                match = _RE_LANGUAGE_CLASS.match(name)
                if match:
                    return match.group("language")
        return ""

    def convert_dl(self, el, text, parent_tags):
        return "\n\n" + text.strip() + "\n\n"

    def convert_dt(self, el, text, parent_tags):
        text = text.strip()
        return f"\n\n**{text}**\n" if text else ""

    def convert_dd(self, el, text, parent_tags):
        text = text.strip()
        return f"\n{text}\n\n" if text else ""

    def convert_figure(self, el, text, parent_tags):
        return "\n\n" + text.strip() + "\n\n"

    def convert_details(self, el, text, parent_tags):
        return "\n\n" + text.strip() + "\n\n"

    def convert_summary(self, el, text, parent_tags):
        text = text.strip()
        return f"\n\n**{text}**\n\n" if text else ""

    def convert_table(self, el, text, parent_tags):
        rows = self.table_rows(el)
        caption = el.find("caption")
        caption_text = self.inline(caption) if isinstance(caption, Tag) else ""
        if not rows:
            return f"\n\n{caption_text}\n\n" if caption_text else ""
        if "_inline" in parent_tags:
            return " ".join(" ".join(cell for cell in row if cell) for row in rows)
        width = max(len(row) for row in rows)
        rows = [row + [""] * (width - len(row)) for row in rows]
        lines = [
            "| " + " | ".join(rows[0]) + " |",
            "| " + " | ".join(["---"] * width) + " |",
            *("| " + " | ".join(row) + " |" for row in rows[1:]),
        ]
        table = "\n".join(line.replace("|  |", "| |") for line in lines)
        return "\n\n" + (caption_text + "\n\n" if caption_text else "") + table + "\n\n"

    def table_rows(self, table: Tag) -> list[list[str]]:
        """The table's cells as a grid; a spanned cell fills every position it covers."""

        grid: dict[tuple[int, int], str] = {}
        rows = [row for row in table.find_all("tr") if row.find_parent("table") is table]
        for row_index, row in enumerate(rows):
            column = 0
            for cell in row.find_all(["td", "th"], recursive=False):
                while (row_index, column) in grid:
                    column += 1
                value = _cell_text("".join(self.process_element(child, {"_inline", "td"}) for child in cell.children))
                for down in range(_span(cell, "rowspan")):
                    for across in range(_span(cell, "colspan")):
                        grid[(row_index + down, column + across)] = value
                column += _span(cell, "colspan")
        if not grid:
            return []
        height = max(row for row, _ in grid) + 1
        width = max(column for _, column in grid) + 1
        return [[grid.get((row, column), "") for column in range(width)] for row in range(height)]

    def inline(self, el: Tag) -> str:
        """An element's content as one line of Markdown."""

        parent_tags = {"_inline", "td"}
        return " ".join("".join(self.process_element(child, parent_tags) for child in el.children).split())

    def convert_caption(self, el, text, parent_tags):
        return ""

    def convert_td(self, el, text, parent_tags):
        return text

    convert_th = convert_td
    convert_tr = convert_td
    convert_thead = convert_td
    convert_tbody = convert_td
    convert_tfoot = convert_td

    def convert_li(self, el, text, parent_tags):
        return _RE_TASK_GAP.sub(r"\1 ", super().convert_li(el, text, parent_tags))


def _span(cell: Tag, attribute: str) -> int:
    value = str(cell.get(attribute) or "1").strip()
    return max(1, min(100, int(value))) if value.isdigit() else 1


def _finish(markdown: str) -> str:
    """Whitespace and invisible-character cleanup outside code blocks."""

    def clean(text: str) -> str:
        text = text.translate(_INVISIBLE)
        text = _RE_EMPTY_LINK.sub("", text)
        text = _RE_TRAILING_SPACE.sub("", text)
        text = _RE_EMPTY_HEADING.sub("", text)
        return _RE_BLANK_LINES.sub("\n\n", text)

    lines = markdown.splitlines(keepends=True)
    protected: set[int] = set()
    for token in MarkdownIt("commonmark").parse(markdown):
        if token.type in {"fence", "code_block"} and token.map:
            protected.update(range(*token.map))
    result: list[str] = []
    pending: list[str] = []
    for index, line in enumerate(lines):
        if index in protected:
            result.extend((clean("".join(pending)), line))
            pending = []
        else:
            pending.append(line)
    result.append(clean("".join(pending)))
    return "".join(result).strip("\r\n")


def to_canonical_markdown(
    html: str,
    converter: type[CanonicalMarkdownConverter] = CanonicalMarkdownConverter,
) -> str:
    """Convert a provider's HTML body to canonical Markdown."""

    if not html or not html.strip():
        return ""
    soup = BeautifulSoup(html, "html.parser")
    # Content a page never displays is not authored text.
    for element in soup.find_all(_DROPPED):
        element.decompose()
    return _finish(converter().convert_soup(soup))


# -- Markdown a provider or an author wrote ---------------------------------

_md = MarkdownIt("commonmark", {"html": True}).enable("table").enable("strikethrough")


def canonicalize_markdown(markdown: str) -> str:
    """Bring Markdown a provider returns, or an author wrote, to canonical form.

    HTML blocks and paragraphs or tables holding inline HTML are converted by
    the shared converter. A table whose cells are padded is written again with
    trimmed cells. Everything else is kept exactly as written, so Markdown that
    is already canonical is returned unchanged.
    """

    if not markdown or not markdown.strip():
        return markdown
    lines = markdown.splitlines(keepends=True)
    replacements: list[tuple[int, int, str]] = []
    tokens = _md.parse(markdown)
    depth_blocks = _top_level_blocks(tokens)
    for kind, start, end, block_tokens in depth_blocks:
        source = "".join(lines[start:end])
        if kind == "html_block":
            replacements.append((start, end, _converted(source) + "\n\n"))
        elif kind in {"paragraph", "heading"} and _has_inline_html(block_tokens):
            replacements.append((start, end, _converted(_md.render(source)) + "\n\n"))
        elif kind == "table" and (_has_inline_html(block_tokens) or _padded(lines[start:end])):
            replacements.append((start, end, _converted(_md.render(source)) + "\n\n"))
    if not replacements:
        return markdown
    for start, end, text in sorted(replacements, reverse=True):
        lines[start:end] = [text]
    return _RE_BLANK_LINES.sub("\n\n", "".join(lines))


def _converted(html: str) -> str:
    return to_canonical_markdown(html)


def _top_level_blocks(tokens) -> Iterable[tuple[str, int, int, list]]:
    """Each block at the top level or inside a list or quote that holds no deeper block of its own kind."""

    stack: list[tuple[str, int, int, list]] = []
    for token in tokens:
        if token.type == "html_block" and token.map:
            yield "html_block", token.map[0], token.map[1], [token]
        elif token.nesting == 1 and token.type in {"paragraph_open", "heading_open", "table_open"} and token.map:
            stack.append((token.type.removesuffix("_open"), token.map[0], token.map[1], []))
        elif stack and token.nesting == -1 and token.type == f"{stack[-1][0]}_close":
            yield stack.pop()
        elif stack:
            stack[-1][3].append(token)


def _has_inline_html(tokens) -> bool:
    return any(
        child.type == "html_inline"
        for token in tokens if token.type == "inline"
        for child in token.children or ()
    )


def _padded(lines: list[str]) -> bool:
    """Whether a pipe table pads any cell with more than one space."""

    return any(re.search(r"(?:^|[^\\])\|? {2,}\S|\S {2,}\|", line) for line in lines)
