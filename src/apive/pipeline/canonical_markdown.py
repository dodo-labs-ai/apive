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
- A labelled container (a panel, admonition, tab, collapsible section or macro
  with a body) is a block quote led by its label: ``> **Info:** title``,
  ``> **Info**`` without a title, or ``> *[name: parameters]*`` for an element
  known only by its name (:mod:`apive.pipeline.labelled_containers`). Where no
  block fits, as in a table cell, it is its label and content on one line.
- A description list is its terms in bold, each followed by its descriptions.
- A user mention is ``@Display Name`` when the provider gives the name,
  otherwise ``@user:<id>``.
- An image is ``![alt](address)``; an attachment is ``[attachment: name]``.
- Colour, font, size, alignment, layout, ids and classes are dropped. This is
  the declared set of omissions; every other element keeps its text.
- Raw HTML is never stored, except as the last fallback below, inside a fenced
  ``html`` block. Text that reads as a tag, or that opens a line with a block
  marker such as ``#``, ``>``, ``-`` or a code fence, is escaped.

The converter is total. An element it does not know is never an error and
never loses its text: its children are converted in its place. Embedded media
(``iframe``, ``video``, ``audio``, ``embed``, ``object``) without text of its
own is a link named by its kind and title. A Source whose provider has
elements of its own subclasses :class:`CanonicalMarkdownConverter` and adds one
``convert_<element>`` method for each; ``markdownify`` dispatches by element
name, so ``ac:task`` reaches ``convert_ac_task``. A provider's labelled
containers are declared, not converted: the subclass says which elements they
are and what labels them (``labelled_container``), and the shared converter
writes each one. Text a provider's converter drops on purpose, such as an
editor placeholder, is named by its ``omits``.

Conversion never fails a document and never loses visible text: every word a
reader sees in the input appears in the output at least as often. When the
converter raises or misses a word, each top-level element of the body is
converted on its own, and only an element that still fails is stored as plain
text with its block breaks and addresses, or, when even that misses a word, as
its HTML in a fenced block. Each fallback is logged with the document being
converted (:func:`converting_document`) and the elements involved, so the
missing rule can be added to the converter.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType

import markdownify
from bs4 import BeautifulSoup, CData, Comment, NavigableString, Tag
from markdown_it import MarkdownIt
from mdit_py_plugins.admon import admon_plugin

from apive.pipeline.labelled_containers import ADMONITION_KINDS, LabelledContainer, bold_label

__all__ = [
    "CanonicalMarkdownConverter",
    "converting_document",
    "fenced",
    "canonicalize_markdown",
    "leading_gap",
    "to_canonical_markdown",
]

_RE_BLANK_LINES = re.compile(r"\n{3,}")
_RE_EMPTY_HEADING = re.compile(r"^#{1,6}[ \t]*$", re.MULTILINE)
_RE_TRAILING_SPACE = re.compile(r"[ \t]+$", re.MULTILINE)
_RE_EMPTY_LINK = re.compile(r"(?<!!)\[\s*\]\([^)]*\)")
_RE_LIST_MARKER = re.compile(r"^[-*+]\s+(?!\[[ x]\])")
_RE_ITEM = re.compile(r"^(?:[-*+]|\d+[.)])\s")
_RE_CODE_SPAN = re.compile(r"(`+).*?\1")
_RE_BACKSLASH = re.compile(r"\\(?=[!-/:-@\[-`{-~])")
_RE_INNER_SPACES = re.compile(r"(?<=\S) {2,}(?=\S)")
_RE_TASK_GAP = re.compile(r"^(\s*- \[[ x]\]) {2,}")
_RE_TAG_LIKE = re.compile(r"<(?=[A-Za-z/!?])")
_RE_BRACKET = re.compile(r"(?<!\\)[\[\]]")
# What CommonMark reads as a block when it opens a line: a heading, a quote, a list item, a code
# fence, and a thematic break or setext underline.
_RE_BLOCK_MARKER = re.compile(
    r"^(?P<indent>[ \t]*\d{0,9})(?P<marker>"
    r"#{1,6}(?=[ \t]|$)|>|[-+](?=[ \t]|$)|(?<=\d)[.)](?=[ \t]|$)|`{3,}|~{3,}"
    r"|(?:-[ \t]*){2,}$|=+[ \t]*$|(?:_[ \t]*){3,}$"
    r")"
)
_BLOCK_ELEMENTS = frozenset({
    "address", "article", "aside", "blockquote", "body", "caption", "dd", "details", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr",
    "html", "legend", "li", "main", "nav", "ol", "p", "pre", "section", "summary", "table", "tbody", "td",
    "tfoot", "th", "thead", "tr", "ul",
})
_RE_LANGUAGE_CLASS = re.compile(r"^(?:language|lang|code|brush|highlight-source)[-:](?P<language>[\w#+.-]+)$")
# Characters a reader never sees: non-breaking and zero-width spaces.
_INVISIBLE = str.maketrans({" ": " ", "​": "", "‌": "", "‍": "", "﻿": ""})
_DROPPED = ["script", "style", "noscript", "template", "colgroup", "col"]
_RE_WORD = re.compile(r"\w+")
# How many wrapper levels a failing element is opened to isolate what the converter cannot read.
_ISOLATION_DEPTH = 8
_DOCUMENT: ContextVar[str] = ContextVar("canonical_markdown_document", default="unnamed document")

logger = logging.getLogger(__name__)
_FENCE = "```"


def _literal_line_start(line: str) -> str:
    """``line`` with a leading block marker escaped, so text that opens a line stays text."""
    return _RE_BLOCK_MARKER.sub(lambda match: match.group("indent") + "\\" + match.group("marker"), line, count=1)


def _starts_line(text: NavigableString) -> bool:
    """Whether ``text`` is the first thing written on its line: nothing inline precedes it since a break or block start."""
    node = text
    while True:
        previous = node.previous_sibling
        while isinstance(previous, NavigableString) and (isinstance(previous, Comment) or not str(previous).strip()):
            previous = previous.previous_sibling
        if previous is not None:
            return isinstance(previous, Tag) and (previous.name == "br" or previous.name in _BLOCK_ELEMENTS)
        parent = node.parent
        if not isinstance(parent, Tag) or parent.name in _BLOCK_ELEMENTS or parent.parent is None:
            return True
        node = parent


def leading_gap(el: Tag) -> str:
    """The space an element written inside a line needs before it, when the text before it does not end in one."""

    previous = el.previous_sibling
    text = previous.get_text() if isinstance(previous, Tag) else str(previous or "")
    return " " if text and not text[-1].isspace() else ""


def _joined(blocks: Iterable[str]) -> str:
    """Converted siblings as one text, with at most one blank line where two of them meet."""

    text = ""
    for block in blocks:
        if not block.strip():
            # Whitespace between two siblings in a line is one space; next to a block it is nothing.
            text += " " if block and text and not text.endswith(("\n", " ")) else ""
            continue
        lead = len(block) - len(block.lstrip("\n"))
        trail = len(text) - len(text.rstrip("\n"))
        text = text.rstrip("\n") + "\n" * min(2, max(lead, trail)) + block.lstrip("\n")
    return text


def fenced(code: str, language: str = "") -> str:
    fence = _FENCE
    while fence in code:
        fence += "`"
    return f"\n\n{fence}{language}\n{code.strip(chr(10))}\n{fence}\n\n"


def _one_line(markdown: str) -> str:
    """Markdown blocks on one line; the items of a list among them are separated by semicolons."""

    lines = [" ".join(line.split()) for line in markdown.splitlines() if line.strip()]
    listed = any(_RE_ITEM.match(line) for line in lines)
    items = [_RE_LIST_MARKER.sub("", line) for line in lines]
    return ("; " if listed else " ").join(items)


def _cell_text(markdown: str) -> str:
    """A cell's Markdown on one line, with a pipe in it kept as text."""

    return _one_line(markdown).replace("|", r"\|")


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

    # -- labelled containers -----------------------------------------------

    # Standard HTML containers, each labelled by one of its child elements.
    labelled_by: Mapping[str, str] = MappingProxyType({"details": "summary", "fieldset": "legend"})

    def labelled_container(self, el: Tag, parent_tags: set[str]) -> LabelledContainer | None:
        """``el`` as a labelled container, when it groups content under a label.

        This is where a Source declares its provider's containers: a subclass
        recognises its panels, tabs or macros here, says what labels each and
        what its content is, and defers to ``super()`` for every other
        element. The content is the Markdown of ``el``'s own children
        (:meth:`content`) or of the element that holds its body
        (``process_tag`` on that element); ``el`` itself is never processed
        here. The converter writes each declared container in the one form the
        Markdown profile reads under its label.
        """

        labelling = self.labelled_by.get(el.name)
        label = el.find(labelling, recursive=False) if labelling else None
        title = self.inline(label) if isinstance(label, Tag) else ""
        return LabelledContainer(bold_label(title), self.content(el, parent_tags, without=label)) if title else None

    def content(self, el: Tag, parent_tags: set[str], *, without: Tag | None = None) -> str:
        """The Markdown of ``el``'s children, less the child that labels it."""

        inside = {*parent_tags, el.name}
        return _joined(self.process_element(child, inside) for child in el.children if child is not without)

    def in_line(self, el: Tag, parent_tags: set[str]) -> bool:
        """Whether ``el`` sits where no block fits: in a table cell or a heading."""

        return "_inline" in parent_tags

    def process_tag(self, node, parent_tags=None):
        parent_tags = set() if parent_tags is None else parent_tags
        container = self.labelled_container(node, parent_tags)
        if container is None:
            return super().process_tag(node, parent_tags)
        if self.in_line(node, parent_tags):
            return f"{leading_gap(node)}{_one_line(container.label + chr(10) + container.body)} "
        return f"\n\n{container.block()}\n\n"

    # -- text ------------------------------------------------------------

    def escape(self, text, parent_tags):
        # A literal backslash before punctuation would escape it; it is escaped itself first.
        text = _RE_BACKSLASH.sub(r"\\\\", text or "")
        return _RE_TAG_LIKE.sub(r"\\<", super().escape(text, parent_tags))

    def bracketed(self, text: str, parent_tags: set[str]) -> str:
        """Plain ``text`` as Markdown that can stand between square brackets: an image's alt text, a label's parameter."""
        return _RE_BRACKET.sub(r"\\\g<0>", self.escape(" ".join(text.split()), parent_tags))

    def process_text(self, el, parent_tags=None):
        if isinstance(el, Comment):
            return ""
        text = super().process_text(el, parent_tags)
        if "_noformat" in (parent_tags or ()):
            return text
        first, newline, rest = text.partition("\n")
        if _starts_line(el):
            first = _literal_line_start(first)
        return first + newline + "\n".join(_literal_line_start(line) for line in rest.split("\n")) if newline else first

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
        if "](" not in text:
            text = _RE_BRACKET.sub(r"\\\g<0>", text)
        title = " ".join((el.get("title") or "").split())
        keep_title = title and title not in {href, text.replace(r"\_", "_")}
        title_part = ' "%s"' % title.replace('"', r"\"") if keep_title else ""
        return f"{prefix}[{text}]({href}{title_part}){suffix}"

    def convert_img(self, el, text, parent_tags):
        src = (el.get("src") or "").strip()
        alt = self.bracketed(el.get("alt") or el.get("title") or "", parent_tags)
        if not src:
            return alt
        return f"![{alt}]({src})"

    def convert_option(self, el, text, parent_tags):
        # Each choice of a list is its own entry.
        choice = text.strip()
        return f"{choice}; " if choice and el.find_next_sibling("option") is not None else choice

    def convert_input(self, el, text, parent_tags):
        if (el.get("type") or "").lower() == "checkbox":
            return "[x] " if el.has_attr("checked") else "[ ] "
        return self.escape(" ".join(str(el.get("value") or "").split()), parent_tags)

    def convert_abbr(self, el, text, parent_tags):
        title = " ".join(str(el.get("title") or "").split())
        return f"{text} ({title})" if title and title not in text else text

    def convert_iframe(self, el, text, parent_tags):
        """Embedded media: its own text, or a link named by its kind and title."""

        if text.strip():
            return text
        source = el.find("source")
        address = str(
            el.get("src") or el.get("data") or (source.get("src") if isinstance(source, Tag) else "") or ""
        ).strip()
        title = " ".join(str(el.get("title") or el.get("aria-label") or el.get("alt") or "").split())
        label = f"{el.name}: {title}" if title else el.name
        return f"[{label}]({address})" if address else (f"[{label}]" if title else "")

    convert_video = convert_iframe
    convert_audio = convert_iframe
    convert_embed = convert_iframe
    convert_object = convert_iframe

    # Elements that run inside a line; in a plain-text fallback every other element breaks the line.
    inline_elements = frozenset("""
        a abbr b bdi bdo cite code data dfn em emoji font i kbd mark q s samp small span strike strong sub sup
        time tt u var del ins img at
    """.split())

    def omits(self, el: Tag) -> bool:
        """Whether this converter drops ``el``'s text on purpose: an emoji reads as its ``alt``."""

        return el.name == "emoji" and bool(el.get("alt"))

    def convert_at(self, el, text, parent_tags):
        name = " ".join(text.split()).removeprefix("@")
        return f"@{name}" if name else ""

    def convert_emoji(self, el, text, parent_tags):
        return " ".join((el.get("alt") or text or "").split())

    convert_tt = markdownify.MarkdownConverter.convert_code

    def convert_time(self, el, text, parent_tags):
        value = str(el.get("datetime") or "").strip()
        if not text.strip():
            return value
        return f"{text} ({value})" if value and value not in text else text

    # -- blocks ----------------------------------------------------------

    def convert_pre(self, el, text, parent_tags):
        code = el.get_text()
        if not code.strip():
            return ""
        if "_inline" in parent_tags:
            code = " ".join(code.split())
            ticks = "`" * (max((len(run) for run in re.findall("`+", code)), default=0) + 1)
            pad = " " if code.startswith("`") or code.endswith("`") else ""
            return f"{ticks}{pad}{code}{pad}{ticks}"
        return fenced(code, self.code_language(el))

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

    # ``details`` with a summary is a labelled container (``labelled_by``); these
    # write a ``details`` without one, and a summary outside a ``details``.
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
        table = "\n".join(
            "|" + "".join(f" {cell} |" if cell else " |" for cell in row)
            for row in (rows[0], ["---"] * width, *rows[1:])
        )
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


def _single_spaced(line: str) -> str:
    """A prose line with runs of inner spaces made single, inline code spans left as written."""

    parts, last = [], 0
    for match in _RE_CODE_SPAN.finditer(line):
        parts.extend((_RE_INNER_SPACES.sub(" ", line[last:match.start()]), match.group(0)))
        last = match.end()
    parts.append(_RE_INNER_SPACES.sub(" ", line[last:]))
    return "".join(parts)


def _finish(markdown: str) -> str:
    """Whitespace and invisible-character cleanup outside code blocks."""

    def clean(text: str) -> str:
        text = text.translate(_INVISIBLE)
        text = _RE_EMPTY_LINK.sub("", text)
        text = _RE_TRAILING_SPACE.sub("", text)
        text = _RE_EMPTY_HEADING.sub("", text)
        # Spaces left where an element was dropped; a line holding inline code keeps its spacing.
        text = "\n".join(line if line.lstrip().startswith("|") else _single_spaced(line) for line in text.split("\n"))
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


@contextmanager
def converting_document(document: str) -> Iterator[None]:
    """Name the document being converted, so a fallback's log says which one to reproduce."""

    token = _DOCUMENT.set(document)
    try:
        yield
    finally:
        _DOCUMENT.reset(token)


def to_canonical_markdown(
    html: str,
    converter: Callable[[], CanonicalMarkdownConverter] = CanonicalMarkdownConverter,
) -> str:
    """Convert a provider's HTML body to canonical Markdown; it never fails and never drops visible text.

    ``converter`` makes the converter of this one body: a class, or a call
    that also gives it what the provider said beside the body.
    """

    markdown, fallbacks = _convert(html, converter)
    if fallbacks:
        logger.warning("canonical Markdown of %s fell back: %s", _DOCUMENT.get(), "; ".join(fallbacks))
    return markdown


def _convert(html: str, converter: Callable[[], CanonicalMarkdownConverter]) -> tuple[str, list[str]]:
    """The canonical Markdown of ``html``, and the fallbacks that produced parts of it."""

    if not html or not html.strip():
        return "", []
    try:
        soup = BeautifulSoup(html, "html.parser")
        # Content a page never displays is not authored text.
        for element in soup.find_all(_DROPPED):
            element.decompose()
        # A non-breaking space is a space, so it is trimmed and joined as one.
        for text in soup.find_all(string=lambda value: "\u00a0" in value):
            if not isinstance(text, Comment) and text.find_parent(["pre", "code"]) is None:
                text.replace_with(text.replace("\u00a0", " "))
        instance = converter()
        omitted = {id(el) for el in soup.find_all(True) if instance.omits(el)}
    except Exception as error:  # One body never fails its document.
        return _literal(html), [f"kept the HTML literally ({type(error).__name__})"]
    whole = _converted(lambda: instance.convert_soup(soup), soup, omitted)
    if whole is not None:
        return _finish(whole), []
    fallbacks: list[str] = []
    return _finish(_isolated(soup, instance, omitted, fallbacks, depth=0)), fallbacks


def _isolated(
    root: Tag, converter: CanonicalMarkdownConverter, omitted: set[int], fallbacks: list[str], *, depth: int,
) -> str:
    """``root``'s children converted one by one, so only the element the converter cannot read falls back.

    A failing element whose children are blocks, such as a layout or a wrapper,
    is opened in turn, a few levels deep, so the rest of the page keeps its
    structure. When everything inside it then converts, the element's own rule
    is what failed, and its content is kept without it.
    """

    parts: list[str] = []
    for node in root.contents:
        if not isinstance(node, Tag):
            parts.append(converter.process_element(node, set()))
            continue
        part = _converted(lambda node=node: converter.process_element(node, set()), node, omitted)
        if part is not None:
            parts.append(part)
        elif depth < _ISOLATION_DEPTH and any(
            isinstance(child, Tag) and child.name not in converter.inline_elements for child in node.contents
        ):
            reported = len(fallbacks)
            parts.append("\n\n" + _isolated(node, converter, omitted, fallbacks, depth=depth + 1) + "\n\n")
            if len(fallbacks) == reported:
                fallbacks.append(f"content kept without its <{node.name}>")
        else:
            plain = _plain_text(node, converter, omitted)
            if _keeps(_visible_words(node, omitted), plain):
                parts.append(f"\n\n{plain}\n\n")
                fallbacks.append(f"plain text for {_elements(node)}")
            else:
                parts.append(f"\n\n{_literal(str(node))}\n\n")
                fallbacks.append(f"HTML kept literally for {_elements(node)}")
    return "".join(parts)


def _converted(convert, root: Tag, omitted: set[int]) -> str | None:
    """``convert()``'s Markdown when it raises nothing and keeps every visible word of ``root``."""

    try:
        markdown = convert()
    except Exception:  # A RecursionError on deep nesting too.
        return None
    return markdown if _keeps(_visible_words(root, omitted), markdown) else None


def _visible_words(root: Tag, omitted: set[int]) -> Counter[str]:
    """The words a reader sees under ``root``, less what the converter omits on purpose."""

    words: Counter[str] = Counter()
    for text in root.find_all(string=True):
        if type(text) not in (NavigableString, CData):
            continue
        if any(id(parent) in omitted for parent in text.parents):
            continue
        words.update(_RE_WORD.findall(str(text).casefold()))
    return words


def _keeps(words: Counter[str], markdown: str) -> bool:
    """Whether ``markdown`` holds each word as often; a dropped invisible separator may join two words."""

    plain = _RE_BACKSLASH.sub("", markdown).casefold()
    found = Counter(_RE_WORD.findall(plain))
    letters = None
    for word, count in words.items():
        if found[word] >= count:
            continue
        letters = letters if letters is not None else "".join(_RE_WORD.findall(plain))
        if letters.count(word) < count:
            return False
    return True


def _plain_text(root: Tag, converter: CanonicalMarkdownConverter, omitted: set[int]) -> str:
    """The text under ``root`` with its line breaks and addresses, read without recursion."""

    parts: list[str] = []
    stack: list[tuple[object, bool]] = [(root, False)]
    while stack:
        node, closing = stack.pop()
        if isinstance(node, Tag):
            breaks = node.name not in converter.inline_elements
            if closing:
                address = str(node.get("href") or node.get("src") or "").strip()
                if address and not address.startswith(("javascript:", "#")):
                    parts.append(f" ({address})")
                parts.append("\n\n" if breaks else "")
            elif id(node) not in omitted:
                parts.append("\n" if node.name == "br" else "\n\n" if breaks else "")
                stack.append((node, True))
                stack.extend((child, False) for child in reversed(node.contents))
        elif type(node) in (NavigableString, CData):
            parts.append(converter.escape(str(node), set()))
    lines = (" ".join(line.split()) for line in "".join(parts).split("\n"))
    return _RE_BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def _literal(html: str) -> str:
    return fenced(html, "html").strip("\n")


def _elements(root: Tag | str) -> str:
    """The element names a fallback concerns, for the rule the converter is missing."""

    if isinstance(root, str):
        names = set(re.findall(r"<([A-Za-z][\w:-]*)", root))
    else:
        names = {root.name, *(el.name for el in root.find_all(True))}
    return "<" + ">, <".join(sorted(names)[:30]) + ">"


# -- Markdown a provider or an author wrote ---------------------------------

_md = MarkdownIt("commonmark", {"html": True}).enable("table").enable("strikethrough")


def canonicalize_markdown(markdown: str, *, admonitions: bool = False) -> str:
    """Bring Markdown a provider returns, or an author wrote, to canonical form.

    With ``admonitions``, for Markdown an author wrote as a file, an admonition
    in the syntax of Python-Markdown and MkDocs (``!!! warning "Title"``, or
    ``???`` and ``???+`` for a collapsible one, with its content indented under
    it) is a labelled container, as :func:`_admonitions_as_containers`
    describes. In text a person typed, such as a chat message, that syntax is
    no markup and stays text.

    A top-level block (a paragraph, heading, list, quote, table or HTML block)
    that holds raw HTML, or a table whose cells are padded, is converted whole
    by the shared converter, so a list or quote keeps its structure. A labelled
    container an author wrote in HTML around Markdown blocks, such as
    ``<details>`` with its ``<summary>``, is converted from its opening block to
    its closing one, so its content stays under its label. Text that only reads
    as a tag, such as ``List<String>``, is escaped instead. Every
    other block is kept exactly as written, so Markdown that is already
    canonical is returned unchanged. Each block converts on its own, so a block
    the converter cannot read falls back alone, as :func:`to_canonical_markdown`
    describes.
    """

    if not markdown or not markdown.strip():
        return markdown
    if admonitions:
        markdown = _admonitions_as_containers(markdown)
    lines = markdown.splitlines(keepends=True)
    replacements: list[tuple[int, int, str]] = []
    fallbacks: list[str] = []
    for start, end, block in _whole_containers(_top_level_blocks(_md.parse(markdown))):
        source = "".join(lines[start:end])
        escaped = _escape_non_html_tags(source, block)
        html = [token for token in _flatten(_md.parse(escaped)) if token.type in {"html_block", "html_inline"}]
        if html or (any(token.type == "table_open" for token in block) and _padded(lines[start:end])):
            converted, fallen = _convert(_md.render(escaped), CanonicalMarkdownConverter)
            fallbacks.extend(f"line {start + 1}: {fallback}" for fallback in fallen)
            if converted:
                replacements.append((start, end, converted + "\n"))
            else:
                # A block that holds nothing a reader sees goes, with the blank line after it.
                blank = end < len(lines) and not lines[end].strip()
                replacements.append((start, end + blank, ""))
        elif escaped != source:
            replacements.append((start, end, escaped))
    if fallbacks:
        logger.warning("canonical Markdown of %s fell back: %s", _DOCUMENT.get(), "; ".join(fallbacks))
    if not replacements:
        return markdown
    for start, end, text in sorted(replacements, reverse=True):
        # A converted block keeps the blank lines around it as the author wrote them.
        lines[start:end] = [text]
    return "".join(lines)


_md_admonitions = MarkdownIt("commonmark", {"html": True}).enable("table").enable("strikethrough").use(admon_plugin)
# An admonition's opening line after its marker, as Python-Markdown reads it: its kind, any further
# classes, and an optional quoted title; a collapsible one (``???``) may have a title alone.
_RE_ADMONITION = re.compile(r'^ ?(?:([\w-]+)((?: +[\w-]+)*))?(?: +"(.*?)"| ?"(.*?)")? *$')
_ADMONITION_INDENT = 4


def _admonitions_as_containers(markdown: str) -> str:
    """Each Python-Markdown admonition rewritten as a labelled container, where it stands.

    The label is the admonition's kind with its title, ``**Warning:** Title``;
    a kind without a title, or with an empty one (``""``), is its kind alone,
    and a collapsible one with a title alone is its title. The content is every
    line indented under the opening line, without that indent, as Python-Markdown
    reads it, blank lines between included; an admonition inside it is a
    container inside the container. One in a list item keeps the item's indent.

    A line is rewritten only when every word of it is kept: one that Python-Markdown
    would not read as an admonition (``!!! Do not run this !!!``), one whose
    further words are not set off as a title (``??? why does this fail``), and one
    that shares its line with a list marker or quote are prose and stay as
    written, as does the syntax inside a code block or fence. Rewriting never
    fails a document: Markdown it cannot rewrite is kept as written, and logged.
    """

    try:
        outermost, depth = [], 0
        for token in _md_admonitions.parse(markdown):
            if token.type == "admonition_open":
                if depth == 0:
                    outermost.append(token)
                depth += 1
            elif token.type == "admonition_close":
                depth -= 1
        lines = markdown.splitlines(keepends=True)
        for token in reversed(outermost):
            start = token.map[0]
            opening = lines[start].expandtabs(_ADMONITION_INDENT)
            label = _admonition_label(token.info)
            if label is None or not opening.lstrip(" ").startswith(token.markup):
                continue
            indent = len(opening) - len(opening.lstrip(" "))
            end = _admonition_end(lines, token.map[1], indent + _ADMONITION_INDENT)
            lines[start:end] = [_admonition_container(lines[start + 1 : end], label, indent)]
        return "".join(lines)
    except Exception:  # noqa: BLE001 -- conversion never fails a document
        logger.warning("admonitions of %s kept as written", _DOCUMENT.get(), exc_info=True)
        return markdown


def _admonition_end(lines: list[str], end: int, width: int) -> int:
    """Where an admonition that the parser ends at ``end`` ends for Python-Markdown.

    The parser closes an admonition at two blank lines; Python-Markdown reads on
    while the lines after them are indented under the opening line.
    """

    for index in range(end, len(lines)):
        line = lines[index].expandtabs(_ADMONITION_INDENT)
        if not line.strip():
            continue
        if len(line) - len(line.lstrip(" ")) < width:
            break
        end = index + 1
    return end


def _admonition_container(content: list[str], label: str, indent: int) -> str:
    """An admonition's content lines as a labelled container at ``indent``, and the blank lines that end it."""

    trailing = 0
    while trailing < len(content) and not content[len(content) - 1 - trailing].strip():
        trailing += 1
    width = indent + _ADMONITION_INDENT
    body = "".join(_dedented(line.rstrip("\r\n"), width) + "\n" for line in content[: len(content) - trailing])
    container = LabelledContainer(label, _admonitions_as_containers(body))
    return "".join(" " * indent + line + "\n" for line in container.lines()) + "\n" * trailing


def _dedented(line: str, width: int) -> str:
    """``line`` without up to ``width`` columns of the indent that opens it."""

    expanded = line.expandtabs(_ADMONITION_INDENT)
    return expanded[min(width, len(expanded) - len(expanded.lstrip(" "))) :]


def _admonition_label(info: str) -> str | None:
    """An admonition's label from its opening line, or None when the line holds words a label would not keep."""

    match = _RE_ADMONITION.match(info)
    if match is None:
        return None
    kind, classes, title, title_alone = match.groups()
    if kind is None:
        return bold_label(title_alone) if title_alone and title_alone.strip() else None
    if classes and title is None:
        return None
    name = ADMONITION_KINDS.get(kind.lower(), kind[:1].upper() + kind[1:])
    return bold_label(name, title or "")


def _top_level_blocks(tokens) -> Iterable[tuple[int, int, list]]:
    """Each top-level block's line range and tokens; fenced and indented code is left out."""

    depth = 0
    block: list = []
    start = end = 0
    for token in tokens:
        if depth == 0 and token.map:
            start, end, block = token.map[0], token.map[1], []
        block.append(token)
        depth += token.nesting
        if depth == 0 and token.type not in {"fence", "code_block"}:
            yield start, end, block


def _whole_containers(blocks: Iterable[tuple[int, int, list]]) -> Iterable[tuple[int, int, list]]:
    """The blocks, with a labelled container's opening block joined to every block up to its closing one.

    An opening tag that is never closed joins nothing: its block stands alone,
    and the blocks after it are read as if it were not there.
    """

    blocks = list(blocks)
    at = 0
    while at < len(blocks):
        depth, closing = 0, at
        for closing in range(at, len(blocks)):
            depth = max(depth + _container_balance(blocks[closing][2]), 0)
            if depth == 0:
                break
        last = closing if depth == 0 else at
        yield blocks[at][0], blocks[last][1], [token for block in blocks[at : last + 1] for token in block[2]]
        at = last + 1


def _container_balance(block: list) -> int:
    """How many more labelled containers a block's HTML opens than it closes."""

    html = [token.content for token in _flatten(block) if token.type in {"html_block", "html_inline"}]
    return sum(len(_RE_CONTAINER_OPEN.findall(tag)) - len(_RE_CONTAINER_CLOSE.findall(tag)) for tag in html)


def _flatten(tokens) -> Iterable:
    for token in tokens:
        yield token
        yield from token.children or ()


def _escape_non_html_tags(source: str, block: list) -> str:
    """Escape inline "tags" whose name is no HTML element, such as ``List<String>``: they are text."""

    texts = {
        token.content for token in _flatten(block)
        if token.type == "html_inline" and _tag_name(token.content) not in _HTML_ELEMENTS
    }
    for text in texts:
        source = re.sub(r"(?<!\\)" + re.escape(text), lambda match: "\\" + match.group(0), source)
    return source


def _tag_name(tag: str) -> str:
    match = re.match(r"</?([A-Za-z][A-Za-z0-9-]*)", tag)
    return match.group(1).lower() if match else ""


def _padded(lines: list[str]) -> bool:
    """Whether a pipe table pads any cell with more than one space."""

    return any(re.search(r"(?:^|[^\\])\|? {2,}\S|\S {2,}\|", line) for line in lines)


_CONTAINER_NAMES = "|".join(CanonicalMarkdownConverter.labelled_by)
_RE_CONTAINER_OPEN = re.compile(rf"<(?:{_CONTAINER_NAMES})(?=[\s>])", re.IGNORECASE)
_RE_CONTAINER_CLOSE = re.compile(rf"</(?:{_CONTAINER_NAMES})\s*>", re.IGNORECASE)

# The elements of HTML; any other name in angle brackets is text, not a tag.
_HTML_ELEMENTS = frozenset("""
a abbr address area article aside audio b base bdi bdo blockquote body br button canvas caption cite code col
colgroup data datalist dd del details dfn dialog div dl dt em embed fieldset figcaption figure footer form h1 h2
h3 h4 h5 h6 head header hgroup hr html i iframe img input ins kbd label legend li link main map mark menu meta
meter nav noscript object ol optgroup option output p param picture pre progress q rp rt ruby s samp script
search section select slot small source span strike strong style sub summary sup table tbody td template textarea
tfoot th thead time title tr track tt u ul var video wbr font center big
""".split())
