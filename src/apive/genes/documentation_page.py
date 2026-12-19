"""How one documentation page becomes Markdown: the author's own, else its rendered HTML under a generator policy.

A documentation site renders Markdown through a generator, which expands
macros, includes and components into the HTML readers see, and wraps it in the
generator's presentation. Reading the HTML keeps what readers see; what a
generic converter loses is that presentation, so each known generator
declares it once in :data:`GENERATOR_POLICIES`:

- **Main content**: the generator's content container, first match wins.
- **Drop**: heading permalinks, code line numbers and copy buttons, edit links,
  version banners, breadcrumbs and icons.
- **Admonitions** and **content tabs** become labelled containers
  (:mod:`apive.pipeline.labelled_containers`): a block quote led by the
  admonition's kind and title, ``> **Warning:** Title``, or by the tab's
  label, ``> **Staging**``, then its content.

Every policy then keeps a code block's language on its fence with the
highlighting spans removed, keeps a Mermaid diagram as its source in a
``mermaid`` fence, resolves image URLs against the page, drops decorative
images, and keeps a table with merged cells, a caption or a block inside a
cell as HTML. ``html-to-markdown`` converts the result, and the Gene brings it
to canonical Markdown (:mod:`apive.pipeline.canonical_markdown`), which writes
such a table as a pipe table with each spanned value repeated.

The generator is the one ``<meta name="generator">`` names, and the page
must also carry its theme's markup. The Sphinx and Docsy themes often omit
the meta, so a page that names no generator is matched by their markup
alone. Any other page uses the generic row. This conversion belongs to the documentation website type.

A site that publishes Markdown written for the page, through a
``<link rel="alternate" type="text/markdown">`` or an ``llms.txt`` entry, is
read from that Markdown instead (:func:`author_markdown_url`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import html_to_markdown
from bs4 import BeautifulSoup, Tag
from markdown_it import MarkdownIt
from mdit_py_plugins.anchors import anchors_plugin

from apive.genes.toolkit.markdown_images import markdown_image_sources
from apive.pipeline.labelled_containers import ADMONITION_KINDS, LabelledContainer, bold_label

__all__ = [
    "GENERATOR_POLICIES",
    "GENERIC_POLICY",
    "AuthorMarkdown",
    "GeneratorPolicy",
    "RenderedPage",
    "author_markdown",
    "author_markdown_url",
    "llms_txt_markdown_url",
    "llms_txt_pages",
    "markdown_image_urls",
    "read_rendered_page",
    "rendered_page_title",
]


# Reads a container's label, one line of Markdown, where the label is put back into the page.
_LABEL_MARKDOWN = MarkdownIt("commonmark", {"html": False})


@dataclass(frozen=True)
class Admonitions:
    """Where a generator puts an admonition: its box, the title inside it, and the class prefix that names its kind."""

    box: str
    title: str
    kind_prefix: str = ""
    body: str | None = None


@dataclass(frozen=True)
class ContentTabs:
    """Where a generator puts content tabs: the tab set, its labels and its panels.

    ``panels_follow`` says the panels sit in the element after the label
    list rather than inside the set, as Bootstrap tabs place them.
    """

    tab_set: str
    labels: str
    panels: str
    panels_follow: bool = False


@dataclass(frozen=True)
class GeneratorPolicy:
    """One generator's presentation, as :mod:`documentation_page` reads it.

    ``marker`` is the theme's content markup a page must carry for the
    policy to apply. ``matches_without_generator`` says a page that names no
    generator is matched by that markup alone, for themes that often omit the
    ``<meta name="generator">``.
    """

    name: str
    generators: tuple[str, ...] = ()
    marker: str | None = None
    matches_without_generator: bool = False
    content: tuple[str, ...] = ()
    drop: tuple[str, ...] = ()
    admonitions: tuple[Admonitions, ...] = ()
    tabs: tuple[ContentTabs, ...] = ()


# Removed from every page's content: scripts, interactive controls, icons and
# anything hidden from assistive technology.
_ALWAYS_DROP = (
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "button",
    "input",
    "select",
    "textarea",
    "form",
    "nav",
    "[aria-hidden=true]",
)

GENERIC_POLICY = GeneratorPolicy(
    name="generic",
    content=("main article", "article", "main", "[role=main]", "body"),
    drop=("header", "footer", "aside"),
)

GENERATOR_POLICIES: tuple[GeneratorPolicy, ...] = (
    GeneratorPolicy(
        name="mkdocs_material",
        generators=("mkdocs",),
        marker=".md-content",
        content=("article.md-content__inner", ".md-content", "main"),
        drop=(
            "a.headerlink",
            ".md-content__button",
            ".md-source-file",
            ".md-feedback",
            ".md-banner",
            ".twemoji",
            ".md-annotation__index",
            ".linenos",
            ".linenodiv",
        ),
        admonitions=(
            Admonitions(box="div.admonition", title=".admonition-title"),
            Admonitions(box="details", title="summary"),
        ),
        tabs=(
            ContentTabs(
                tab_set=".tabbed-set", labels=".tabbed-labels > label", panels=".tabbed-content > .tabbed-block"
            ),
        ),
    ),
    GeneratorPolicy(
        name="docusaurus",
        generators=("docusaurus",),
        marker=".theme-doc-markdown",
        content=(".theme-doc-markdown", "article", "main"),
        drop=(
            "a.hash-link",
            ".theme-edit-this-page",
            ".theme-doc-version-banner",
            ".theme-doc-version-badge",
            ".theme-doc-toc-mobile",
            ".theme-doc-breadcrumbs",
            ".theme-last-updated",
            ".pagination-nav",
            "[class*=admonitionIcon]",
            "[class*=copyButton]",
            "[class*=codeLineNumber]",
        ),
        admonitions=(
            Admonitions(
                box=".theme-admonition",
                title="[class*=admonitionHeading]",
                kind_prefix="theme-admonition-",
                body="[class*=admonitionContent]",
            ),
            Admonitions(box="details", title="summary"),
        ),
        tabs=(ContentTabs(tab_set=".theme-tabs-container", labels="[role=tab]", panels="[role=tabpanel]"),),
    ),
    GeneratorPolicy(
        name="sphinx",
        generators=("sphinx", "docutils"),
        marker="div.body[role=main], article[role=main], .sphinxsidebar",
        matches_without_generator=True,
        content=("div.body[role=main]", "article[role=main]", "div[role=main]", "div.document", "main"),
        drop=(
            "a.headerlink",
            ".copybtn",
            ".linenos",
            ".related",
            ".sphinxsidebar",
            ".rst-footer-buttons",
            ".edit-this-page",
        ),
        admonitions=(
            Admonitions(box="div.admonition", title=".admonition-title"),
            Admonitions(box="details.sd-dropdown", title="summary"),
        ),
        tabs=(ContentTabs(tab_set=".sd-tab-set", labels="label.sd-tab-label", panels=".sd-tab-content"),),
    ),
    GeneratorPolicy(
        name="hugo_docsy",
        generators=("hugo",),
        marker=".td-content",
        matches_without_generator=True,
        content=(".td-content", "main"),
        drop=(
            "a.td-heading-self-link",
            ".td-page-meta",
            "header.article-meta",
            ".td-toc",
            ".d-print-none",
        ),
        admonitions=(Admonitions(box=".alert", title=".alert-heading", kind_prefix="alert-", body=".td-alert-body"),),
        tabs=(ContentTabs(tab_set="ul.nav-tabs", labels="[role=tab]", panels=".tab-pane", panels_follow=True),),
    ),
    GeneratorPolicy(
        name="jekyll_just_the_docs",
        generators=("jekyll",),
        marker="#main-content",
        content=("#main-content main", "main", "#main-content"),
        drop=(
            "a.anchor-heading",
            "#markdown-toc",
            "h2.text-delta",
            ".site-footer",
        ),
        admonitions=(
            Admonitions(
                box=", ".join(
                    f"{tag}.{kind}, {tag}.{kind}-title"
                    for tag in ("p", "blockquote")
                    for kind in ("note", "warning", "important", "new", "highlight")
                ),
                title=":scope > p:first-child",
            ),
        ),
    ),
)

# Classes and attributes that name a decorative image.
_DECORATIVE_IMAGES = (
    "img[src^='data:']",
    "img[role=presentation]",
    "img.emoji",
    "img.twemoji",
    "img.gemoji",
    "img[class*=icon]",
    ".twemoji img",
    ".emojione img",
)
_LANGUAGE_CLASS = re.compile(r"^(?:language|lang|highlight)-([\w+#.-]+)$")
_NO_LANGUAGE = frozenset({"default", "none", "text", "plaintext", "plain", "nohighlight", "console-output"})
_LINE_NUMBERS = ".linenos, .linenodiv, .lineno, td.rouge-gutter, td.gutter, [class*=codeLineNumber]"
_MERMAID = "pre.mermaid, div.mermaid, code.language-mermaid"


@dataclass(frozen=True)
class RenderedPage:
    """A rendered page read under its generator's policy: its title, Markdown body and its own images.

    ``images`` are the absolute URLs of the content's non-decorative images,
    each once, in page order.
    """

    policy: str
    title: str
    markdown: str
    images: tuple[str, ...] = field(default=())


def policy_for(soup: BeautifulSoup) -> GeneratorPolicy:
    """The policy of the generator the page names when its theme markup is there too, else the generic one.

    A page that names no generator is matched by the markup of a theme that
    often omits the meta (Sphinx, Docsy).
    """

    meta = soup.find("meta", attrs={"name": "generator"})
    generator = str(meta.get("content") or "").strip().lower() if isinstance(meta, Tag) else ""
    for policy in GENERATOR_POLICIES:
        named = any(generator.startswith(prefix) for prefix in policy.generators) if generator else False
        if not (named or (not generator and policy.matches_without_generator)):
            continue
        if policy.marker is None or soup.select_one(policy.marker) is not None:
            return policy
    return GENERIC_POLICY


def _prepare_page(html: str | bytes) -> tuple[BeautifulSoup, GeneratorPolicy, Tag, list[tuple[Tag, str]]]:
    """Apply generator and visibility rules before discovery or conversion reads the heading."""
    soup = BeautifulSoup(html, "html.parser")
    policy = policy_for(soup)
    content = _content(soup, policy)
    _drop(content, policy.drop)
    # Innermost first, so a box or tab set inside another is rewritten before its holder moves it.
    containers: list[tuple[Tag, str]] = []
    for rule in policy.admonitions:
        for box in reversed(content.select(rule.box)):
            containers.append(_admonition(soup, box, rule))
    for rule in policy.tabs:
        for tab_set in reversed(content.select(rule.tab_set)):
            containers.extend(_content_tabs(soup, tab_set, rule))
    _drop(content, _ALWAYS_DROP)
    return soup, policy, content, containers


def rendered_page_title(html: str | bytes) -> str:
    """The title ``read_rendered_page`` reads for a page, without reading its content: its main heading, else its
    ``og:title``, else its ``<title>``; empty when it names none."""

    soup, _, content, _ = _prepare_page(html)
    return _title(soup, content)


def read_rendered_page(html: str | bytes, page_url: str) -> RenderedPage:
    """Read one rendered page's main content into Markdown under its generator's policy (see the module docstring)."""

    soup, policy, content, containers = _prepare_page(html)
    for diagram in content.select(_MERMAID):
        _mermaid(soup, diagram)
    for table in content.select("table.highlighttable, table.rouge-table"):
        code = table.select_one("td.code pre, td.rouge-code pre, td:last-child pre")
        if code is not None:
            table.replace_with(code)
    for block in content.select("pre"):
        _code_block(soup, block)
    images = _images(content, page_url)
    title = _title(soup, content)
    _unlink_heading_anchors(content)
    blocks = _Blocks(soup)
    # A table cell holds no block, so a container in one stays in its table, led by its label.
    in_cells = [held for held in containers if held[0].find_parent(["td", "th"]) is not None]
    for holder, label in in_cells:
        _lead_with_label(soup, holder, label)
    for table in content.find_all("table"):
        if table.find_parent("table") is None and _complex_table(table):
            blocks.keep_as_html(table)
    # A container inside another is written first, so its holder quotes it whole.
    written = [held for held in containers if held not in in_cells]
    for holder, label in sorted(written, key=lambda held: len(list(held[0].parents)), reverse=True):
        blocks.container(holder, label)
    markdown = blocks.render(html_to_markdown.convert(str(content)).content)
    return RenderedPage(policy=policy.name, title=title, markdown=_clean(markdown), images=images)


class _Blocks:
    """Parts of the content written as Markdown here, each standing in the converter's input as a placeholder line.

    The converter joins adjacent blockquotes and flattens a table with merged
    cells, so a labelled container and such a table are written here, and the
    placeholder is replaced after conversion, nested ones included. A
    placeholder keeps the indentation and quote markers of the line it stands
    on, so a block inside a list item or a quote stays there.
    """

    _LINE = re.compile(r"^(?P<prefix>[ \t]*(?:> ?[ \t]*)*)apive-block-(?P<index>\d+)$", re.MULTILINE)

    def __init__(self, soup: BeautifulSoup) -> None:
        self._soup = soup
        self._markdown: list[str] = []

    def _stand_in(self, node: Tag, markdown: str) -> None:
        placeholder = self._soup.new_tag("p")
        placeholder.string = f"apive-block-{len(self._markdown)}"
        self._markdown.append(markdown)
        node.replace_with(placeholder)

    def keep_as_html(self, table: Tag) -> None:
        for node in [table, *table.find_all(True)]:
            for attribute in list(node.attrs):
                if attribute not in _KEPT_TABLE_ATTRIBUTES:
                    del node[attribute]
        self._stand_in(table, re.sub(r">\s+<", "><", str(table)).strip())

    def container(self, holder: Tag, label: str) -> None:
        """Write ``holder``'s content as a labelled container under ``label``."""

        inner = "".join(str(child) for child in holder.children)
        body = re.sub(r"\n{3,}", "\n\n", self.render(html_to_markdown.convert(inner).content).strip())
        self._stand_in(holder, LabelledContainer(label, body).block())

    def render(self, markdown: str) -> str:
        def replace(match: re.Match[str]) -> str:
            prefix = match.group("prefix")
            block = self.render(self._markdown[int(match.group("index"))])
            return "\n".join(
                f"{prefix}{line}" if line or not prefix else prefix.rstrip() for line in block.splitlines()
            )

        return self._LINE.sub(replace, markdown)


def _drop(content: Tag, selectors: tuple[str, ...]) -> None:
    for selector in selectors:
        for node in content.select(selector):
            if node is not content:
                node.decompose()


def _content(soup: BeautifulSoup, policy: GeneratorPolicy) -> Tag:
    for selector in policy.content or GENERIC_POLICY.content:
        node = soup.select_one(selector)
        if node is not None:
            return node
    return soup.body or soup


def _text(node: Tag) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()


def _admonition(soup: BeautifulSoup, box: Tag, rule: Admonitions) -> tuple[Tag, str]:
    """Replace an admonition box with a holder of its content, and return the holder with the admonition's label."""

    classes = [str(name) for name in box.get("class") or []]
    kind = _admonition_kind(classes, rule.kind_prefix)
    title_node = box.select_one(rule.title)
    title = _text(title_node) if title_node is not None else ""
    if title_node is not None:
        title_node.extract()
    body = box.select_one(rule.body) if rule.body else None
    holder = _holder(soup, list((body or box).children))
    box.replace_with(holder)
    return holder, bold_label(kind, title)


def _lead_with_label(soup: BeautifulSoup, holder: Tag, label: str) -> None:
    """Put a container's label before its content, as the first paragraph of its holder."""

    line = soup.new_tag("p")
    line.append(BeautifulSoup(_LABEL_MARKDOWN.renderInline(label), "html.parser"))
    holder.insert(0, line)


def _holder(soup: BeautifulSoup, children: list) -> Tag:
    """An element that holds a labelled container's content until the container is written."""

    holder = soup.new_tag("div")
    for child in children:
        holder.append(child.extract())
    return holder


def _admonition_kind(classes: list[str], prefix: str) -> str:
    for name in classes:
        key = (
            name.removeprefix(prefix).removesuffix("-title").lower() if (not prefix or name.startswith(prefix)) else ""
        )
        if key in ADMONITION_KINDS:
            return ADMONITION_KINDS[key]
    for name in classes:
        key = name.removesuffix("-title").lower()
        if key in ADMONITION_KINDS:
            return ADMONITION_KINDS[key]
    return "Note"


def _tab_label(label: Tag, rule: ContentTabs) -> str:
    copy = BeautifulSoup(str(label), "html.parser")
    root = copy.find(True)
    if root is None:
        return ""
    for nested in root.select(rule.labels):
        nested.decompose()
    return _text(root)


def _content_tabs(soup: BeautifulSoup, tab_set: Tag, rule: ContentTabs) -> list[tuple[Tag, str]]:
    """Rewrite a tab set as one content holder per tab, and return each labelled tab's holder with its label."""

    labels = [_tab_label(label, rule) for label in tab_set.select(rule.labels)]
    holder: Tag | None = tab_set
    if rule.panels_follow:
        holder = tab_set.find_next_sibling()
    if holder is None:
        return []
    panels = holder.select(rule.panels)
    replacement = soup.new_tag("div")
    containers: list[tuple[Tag, str]] = []
    for label, panel in zip(labels, panels, strict=False):
        if not label and not _text(panel) and panel.find(["img", "pre"]) is None:
            continue
        content = _holder(soup, list(panel.children))
        replacement.append(content)
        if label:
            containers.append((content, bold_label(label)))
    if rule.panels_follow:
        holder.decompose()
    tab_set.replace_with(replacement)
    return containers


def _code_block_tag(soup: BeautifulSoup, text: str, language: str | None) -> Tag:
    pre = soup.new_tag("pre")
    code = soup.new_tag("code")
    if language:
        code["class"] = [f"language-{language}"]
    code.string = text
    pre.append(code)
    return pre


def _mermaid(soup: BeautifulSoup, diagram: Tag) -> None:
    holder = diagram.find_parent("pre") if diagram.name == "code" else None
    target = holder or diagram
    source = target.get_text().strip("\n")
    target.replace_with(_code_block_tag(soup, source, "mermaid"))


def _code_language(block: Tag) -> str | None:
    code = block.find("code")
    nodes: list[Tag] = [node for node in (code, block) if isinstance(node, Tag)]
    parent = block.parent
    for _depth in range(3):
        if not isinstance(parent, Tag):
            break
        nodes.append(parent)
        parent = parent.parent
    for node in nodes:
        data_lang = str(node.get("data-lang") or "").strip().lower()
        if data_lang and data_lang not in _NO_LANGUAGE:
            return data_lang
        for name in node.get("class") or []:
            match = _LANGUAGE_CLASS.match(str(name))
            if match:
                language = match.group(1).lower()
                return None if language in _NO_LANGUAGE else language
    return None


def _code_block(soup: BeautifulSoup, block: Tag) -> None:
    language = _code_language(block)
    if language == "mermaid":
        return
    for number in block.select(_LINE_NUMBERS):
        number.decompose()
    for line_break in block.find_all("br"):
        line_break.replace_with("\n")
    lines = block.select(".token-line")
    if lines:
        text = "\n".join(line.get_text().rstrip("\n") for line in lines)
    else:
        text = block.get_text()
    text = text.strip("\n")
    if not text.strip():
        block.decompose()
        return
    block.replace_with(_code_block_tag(soup, text, language))


def _images(content: Tag, page_url: str) -> tuple[str, ...]:
    for selector in _DECORATIVE_IMAGES:
        for image in content.select(selector):
            image.decompose()
    urls: list[str] = []
    for image in content.find_all("img"):
        source = str(image.get("src") or "").strip()
        if not source:
            image.decompose()
            continue
        absolute = urljoin(page_url, source)
        image["src"] = absolute
        for attribute in ("srcset", "sizes", "loading", "decoding", "width", "height", "style", "class"):
            if attribute in image.attrs:
                del image[attribute]
        if absolute not in urls:
            urls.append(absolute)
    for link in content.find_all("a", href=True):
        href = str(link.get("href") or "").strip()
        if href and not href.startswith(("#", "mailto:", "tel:", "javascript:")):
            link["href"] = urljoin(page_url, href)
    return tuple(urls)


def _unlink_heading_anchors(content: Tag) -> None:
    """Keep a heading's text and drop a link of it to its own anchor, as a table of contents' permalink wraps it.

    The heading then reads as itself, in the Markdown and in the path of
    headings a passage is found under, rather than as ``[Title](#title)``.
    """

    for heading in content.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        if anchor := heading.get("id"):
            for link in heading.find_all("a", href=f"#{anchor}"):
                link.unwrap()


def _title(soup: BeautifulSoup, content: Tag) -> str:
    heading = content.find("h1")
    if isinstance(heading, Tag):
        title = _text(heading)
        heading.decompose()
        if title:
            return title
    for meta in (soup.find("meta", attrs={"property": "og:title"}), soup.find("meta", attrs={"name": "og:title"})):
        if isinstance(meta, Tag) and str(meta.get("content") or "").strip():
            return str(meta["content"]).strip()
    if soup.title is not None and soup.title.string:
        return soup.title.string.strip()
    return ""


def _complex_table(table: Tag) -> bool:
    if table.find("caption") is not None:
        return True
    for cell in table.find_all(["td", "th"]):
        if str(cell.get("colspan") or "1").strip() not in {"", "1"} or str(cell.get("rowspan") or "1").strip() not in {
            "",
            "1",
        }:
            return True
        if cell.find(["table", "ul", "ol", "pre", "blockquote", "dl"]) is not None or len(cell.find_all("p")) > 1:
            return True
    return False


_KEPT_TABLE_ATTRIBUTES = frozenset({"colspan", "rowspan", "href", "src", "alt"})


_ZERO_WIDTH = re.compile("[​‌‍⁠﻿]")


def _clean(markdown: str) -> str:
    markdown = _ZERO_WIDTH.sub("", markdown).replace(" ", " ")
    markdown = re.sub(r"\[\]\([^)]*\)", "", markdown)
    markdown = re.sub(r"\n{3,}", "\n\n", markdown)
    return markdown.strip() + "\n" if markdown.strip() else ""


# -- author Markdown --


@dataclass(frozen=True)
class AuthorMarkdown:
    """Markdown the site publishes for a page: its title, when it names one, and its body without front matter."""

    title: str
    markdown: str


_FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_FRONT_MATTER_TITLE = re.compile(r"^title\s*:\s*(.+?)\s*$", re.MULTILINE)
_LEADING_HEADING = re.compile(r"\A#\s+(.+?)\s*#*\s*$", re.MULTILINE)
# The anchors plugin assigns heading IDs in document order, including suffixes on duplicate headings.
_HEADING_MARKDOWN = MarkdownIt("commonmark").use(anchors_plugin, max_level=6)
_LINKED_HEADING = re.compile(r"( {0,3}#{1,6}[ \t]+)\[([^\]]+)\]\(#([^)\s]+)\)([ \t]*(?:#+[ \t]*)?)")
_MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")


def author_markdown_url(html: str | bytes, page_url: str) -> str | None:
    """The page's ``<link rel="alternate" type="text/markdown">``, absolute, when it declares one on its own origin."""

    soup = BeautifulSoup(html, "html.parser")
    for link in soup.find_all("link", href=True):
        rel = [str(value).lower() for value in link.get("rel") or []]
        if "alternate" in rel and str(link.get("type") or "").split(";", 1)[0].strip().lower() == "text/markdown":
            url = urljoin(page_url, str(link["href"]).strip())
            if _same_origin(url, page_url):
                return url
    return None


def llms_txt_pages(text: str, llms_txt_url: str) -> frozenset[str]:
    """Every link an ``llms.txt`` index lists, absolute."""

    return frozenset(urljoin(llms_txt_url, match) for match in _MARKDOWN_LINK.findall(text))


def llms_txt_markdown_url(listed: frozenset[str], page_url: str) -> str | None:
    """The ``llms.txt`` entry for ``page_url``: the page's URL with ``.md`` or ``index.md``, when the index lists it."""

    canonical = page_url.rstrip("/")
    for candidate in (f"{canonical}.md", f"{canonical}/index.md"):
        if candidate in listed:
            return candidate
    return None


def author_markdown(text: str) -> AuthorMarkdown:
    """Author Markdown with its front matter removed and its title read from the front matter or its first heading."""

    title = ""
    front_matter = _FRONT_MATTER.match(text)
    if front_matter is not None:
        named = _FRONT_MATTER_TITLE.search(front_matter.group(1))
        if named is not None:
            title = named.group(1).strip().strip("\"'")
        text = text[front_matter.end() :]
    body = _unlink_markdown_heading_anchors(text.strip())
    heading = _LEADING_HEADING.match(body)
    if heading is not None:
        title = title or heading.group(1).strip()
        body = body[heading.end() :].strip()
    return AuthorMarkdown(title=title, markdown=body + "\n" if body else "")


def _unlink_markdown_heading_anchors(markdown: str) -> str:
    """Unwrap a whole heading linked to its own generated ID. Leave links to other sections intact.

    ``# [Install](#install)`` reads as ``# Install``, as a rendered page's
    heading does.
    """

    if "](#" not in markdown:
        return markdown
    lines = re.split(r"(\r\n?|\n)", markdown)
    for token in _HEADING_MARKDOWN.parse(markdown):
        if token.type != "heading_open" or not token.map:
            continue
        index = token.map[0] * 2  # The intervening line endings are kept exactly as written.
        match = _LINKED_HEADING.fullmatch(lines[index])
        if match and match[3] == token.attrGet("id"):
            lines[index] = match[1] + match[2] + match[4]
    return "".join(lines)


def markdown_image_urls(markdown: str, markdown_url: str) -> tuple[str, ...]:
    """The images author Markdown shows, as Markdown or HTML images, absolute and each once, in order."""

    return tuple(dict.fromkeys(urljoin(markdown_url, source) for source in markdown_image_sources(markdown)))


def _same_origin(url: str, other: str) -> bool:
    first, second = urlsplit(url), urlsplit(other)
    return first.scheme.lower() == second.scheme.lower() and first.netloc.lower() == second.netloc.lower()
