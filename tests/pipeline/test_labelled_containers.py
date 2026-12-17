"""Labelled containers: one written form, declared by each Source and read under its label.

The form is tested at three levels: the writer itself, the shared converter's
declaration seam (standard HTML and a Source's own elements), and the contract
every pipeline meets, that the Markdown profile reads a container's content
under its label.
"""

from __future__ import annotations

import hashlib

import pytest

from apive.genes.documentation_page import read_rendered_page
from apive.genes.notion_markdown import notion_markdown
from apive.pipeline.canonical_markdown import (
    CanonicalMarkdownConverter,
    canonicalize_markdown,
    to_canonical_markdown,
)
from apive.pipeline.labelled_containers import LabelledContainer, bold_label, named_label
from apive.source_adapters.confluence_markdown import confluence_markdown
from apive.source_adapters.contracts import MARKDOWN_STRUCTURAL_PROFILE
from apive.source_adapters.jira_markdown import jira_markdown
from apive.source_structure.evidence_fragments import build_revision_fragment_index
from apive.source_structure.revision_reading import build_revision_reading_index
from apive.sources.projection import SourceObservationRevision


@pytest.mark.parametrize("name, title, expected", [
    ("Info", "", "**Info**"),
    ("Info", "Cutoff  is\nFriday", "**Info:** Cutoff is Friday"),
    ("Info", "info", "**Info**"),
    ("Panel", "**Owners**", "**Panel:** Owners"),
    ("**Click to  expand**", "", "**Click to expand**"),
    ("**Note:** read", "", "**Note: read**"),
])
def test_a_bold_label_names_a_kind_and_its_title_once(name, title, expected) -> None:
    assert bold_label(name, title) == expected


def test_a_named_label_states_the_name_and_the_parameters_that_have_a_value() -> None:
    assert named_label("toc") == "*[toc]*"
    assert named_label("ui-tab", [("title", "Setup"), ("", "wide"), ("icon", "")]) == "*[ui-tab: title=Setup, wide]*"


def test_a_container_is_a_quote_led_by_its_label() -> None:
    container = LabelledContainer("**Note:** Cutoff", "Submit by Friday.\n\n- Payroll\n- Finance\n")

    assert container.block() == "> **Note:** Cutoff\n>\n> Submit by Friday.\n>\n> - Payroll\n> - Finance"
    assert LabelledContainer("**Note**").block() == "> **Note**"
    # Content is quoted as written: a code line keeps its trailing spaces.
    assert LabelledContainer("**Run**", "```\na  \n\nb\n```").lines() == ["> **Run**", ">", "> ```", "> a  ", ">", "> b", "> ```"]


@pytest.mark.parametrize("label", ["", "  ", "**Note**\nSecond line"])
def test_a_container_needs_a_label_of_one_line(label) -> None:
    with pytest.raises(ValueError):
        LabelledContainer(label, "Body.")


@pytest.mark.parametrize("html, expected", [
    ("<details><summary>Exceptions</summary><p>None.</p><ul><li>A7</li></ul></details><p>After.</p>",
     "> **Exceptions**\n>\n> None.\n>\n> - A7\n\nAfter."),
    ("<fieldset><legend>Owner</legend><p>Ann</p></fieldset>", "> **Owner**\n>\n> Ann"),
    ("<details><summary>Outer</summary><details><summary>Inner</summary><p>Deep.</p></details></details>",
     "> **Outer**\n>\n> > **Inner**\n> >\n> > Deep."),
    ("<details><p>No summary.</p></details>", "No summary."),
    ("<details><summary><b>Links</b></summary>\n<a href='https://e.test/x'>One</a>\n<span>and</span>\n<i>two</i></details>",
     "> **Links**\n>\n> [One](https://e.test/x) and *two*"),
    ("<details><summary>Run</summary><p>First:</p><pre>a\n\n\nb</pre>then <b>stop</b>.</details>",
     "> **Run**\n>\n> First:\n>\n> ```\n> a\n>\n>\n> b\n> ```\n>\n> then **stop**."),
    ("<ul><li>Step<details><summary>More</summary><p>A7</p></details></li></ul>",
     "- Step\n\n  > **More**\n  >\n  > A7"),
    ("<table><tr><th>Rule</th></tr><tr><td><details><summary>a|b</summary><ul><li>x</li><li>y</li></ul></details></td></tr></table>",
     "| Rule |\n| --- |\n| **a\\|b**; x; y |"),
    ("<h2>Cutoff <details><summary>More</summary><p>A7</p></details></h2>", "## Cutoff **More** A7"),
    # A paragraph left open before a container is still closed by it, as a browser reads it.
    ("<p>Intro<details><summary>More</summary><ul><li>x</li></ul></details>", "Intro\n\n> **More**\n>\n> - x"),
], ids=["details", "fieldset", "nested", "unlabelled", "inline-siblings", "code-and-text", "in-a-list-item",
        "in-a-cell", "in-a-heading", "after-an-open-paragraph"])
def test_standard_html_containers_are_written_under_their_label(html, expected) -> None:
    assert to_canonical_markdown(html) == expected


def test_a_source_declares_its_own_container_without_writing_its_form() -> None:
    class TabbedConverter(CanonicalMarkdownConverter):
        """A provider whose tabs are ``<x-tab title="…">``."""

        def labelled_container(self, el, parent_tags):
            if el.name == "x-tab":
                return LabelledContainer(bold_label(str(el.get("title") or "Tab")), self.content(el, parent_tags))
            return super().labelled_container(el, parent_tags)

    html = '<x-tab title="Staging"><p>Two replicas.</p></x-tab><x-tab title="Production"><p>Six replicas.</p></x-tab>'

    assert to_canonical_markdown(html, TabbedConverter) == (
        "> **Staging**\n>\n> Two replicas.\n\n> **Production**\n>\n> Six replicas."
    )


def test_a_container_written_around_markdown_blocks_keeps_them_under_its_label() -> None:
    text = "Intro.\n\n<details>\n<summary>Steps</summary>\n\n1. Tag *the* build.\n\n```sh\nmake release\n```\n\n</details>\n\nAfter.\n"

    assert canonicalize_markdown(text) == (
        "Intro.\n\n> **Steps**\n>\n> 1. Tag *the* build.\n>\n> ```sh\n> make release\n> ```\n\nAfter.\n"
    )

@pytest.mark.parametrize("text, expected", [
    ("<details><summary>Open</summary>\n\nNever closed.\n", "> **Open**\n\nNever closed.\n"),
    ("<details>\n<summary>Outer</summary>\n\n<details><summary>Inner</summary>\n\nDeep.\n\n</details>\n\nTail.\n\n</details>\n",
     "> **Outer**\n>\n> > **Inner**\n> >\n> > Deep.\n>\n> Tail.\n"),
    # An opening tag that is never closed joins nothing, and a later container is still whole.
    ("<details><summary>Open</summary>\n\nLoose.\n\n<details><summary>Whole</summary>\n\nBody.\n\n</details>\n",
     "> **Open**\n\nLoose.\n\n> **Whole**\n>\n> Body.\n"),
    ("<!-- <details> -->\n\n<details><summary>Whole</summary>\n\nBody.\n\n</details>\n", "> **Whole**\n>\n> Body.\n"),
    ("<details><summary>Code</summary>\n\n```html\n</details>\n```\n\n</details>\n",
     "> **Code**\n>\n> ```html\n> </details>\n> ```\n"),
], ids=["unclosed", "nested", "after-an-unclosed-one", "after-a-comment", "closing-tag-in-code"])
def test_a_container_in_a_markdown_file_runs_from_its_opening_block_to_its_closing_one(text, expected) -> None:
    assert canonicalize_markdown(text) == expected


@pytest.mark.parametrize("text, expected", [
    # The shape of a runbook's callout: an empty title, and a blank line before the content.
    ('Intro.\n\n!!! warning ""\n\n    Production access is read only.\n    Write access needs a ticket.\n\nAfter.\n',
     "Intro.\n\n> **Warning**\n>\n> Production access is read only.\n> Write access needs a ticket.\n\nAfter.\n"),
    ('??? info "When is it required?"\n    Typical scenarios:\n\n    - an incident\n    - a failed deployment\n',
     "> **Info:** When is it required?\n>\n> Typical scenarios:\n>\n> - an incident\n> - a failed deployment\n"),
    ("!!! note\n    Outer.\n\n    ???+ tip \"Inner\"\n        Deep.\n",
     "> **Note**\n>\n> Outer.\n>\n> > **Tip:** Inner\n> >\n> > Deep.\n"),
    ('1. Open the portal.\n\n    !!! info ""\n        Select only your space.\n\n2. Request access.\n',
     "1. Open the portal.\n\n    > **Info**\n    >\n    > Select only your space.\n\n2. Request access.\n"),
    ('!!! danger highlight "Do not  restart"\n    ```sh\n    cf restart app\n    ```\n',
     "> **Danger:** Do not restart\n>\n> ```sh\n> cf restart app\n> ```\n"),
    ("!!! myKind\n    Custom kind.\n", "> **MyKind**\n>\n> Custom kind.\n"),
    ('??? "Steps"\n    Run it.\n', "> **Steps**\n>\n> Run it.\n"),
    # Python-Markdown reads on past two blank lines while the content stays indented.
    ("!!! note\n    First.\n\n\n    Second.\n\nAfter.\n", "> **Note**\n>\n> First.\n>\n>\n> Second.\n\nAfter.\n"),
    ('!!! note "Crlf"\r\n    Body.\r\n\r\nAfter.\r\n', "> **Note:** Crlf\n>\n> Body.\n\nAfter.\r\n"),
    ("!!! note\n    <b>Bold</b> rule.\n\n    | A    | B |\n    |---|---|\n    | 1    | 2 |\n",
     "> **Note**\n>\n> **Bold** rule.\n>\n> | A | B |\n> | --- | --- |\n> | 1 | 2 |\n"),
    # The syntax shown as code is code.
    ("```md\n!!! note\n    Shown, not used.\n```\n", "```md\n!!! note\n    Shown, not used.\n```\n"),
], ids=["runbook-callout", "collapsible-with-a-list", "nested", "in-a-list-item", "classes-and-code", "own-kind",
        "title-alone", "two-blank-lines", "crlf", "html-and-table", "in-a-fence"])
def test_an_admonition_in_a_markdown_file_is_a_container_under_its_kind_and_title(text, expected) -> None:
    markdown = canonicalize_markdown(text, admonitions=True)

    assert markdown == expected
    assert canonicalize_markdown(markdown, admonitions=True) == markdown


@pytest.mark.parametrize("text", [
    "!!! IMPORTANT: do not delete the prod database\n",
    "!!! Do not run this in production !!!\n",
    "!!! note My unquoted title\n    Body.\n",
    "!!! note 'Single quoted'\n    Body.\n",
    '!!! note "Title" and more\n    Body.\n',
    "??? why does this fail\n",
    "- !!! note\n      Body.\n- next\n",
    "> !!! note\n>     Body.\n",
], ids=["colon", "exclaimed", "unquoted-title", "single-quotes", "words-after-title", "question", "list-marker", "quote"])
def test_a_line_that_would_lose_words_as_a_label_stays_as_written(text) -> None:
    assert canonicalize_markdown(text, admonitions=True) == text


def test_admonition_syntax_a_person_typed_stays_text() -> None:
    text = "!!! note\n    Typed in a chat.\n"

    assert canonicalize_markdown(text) == text


class _FailingConverter(CanonicalMarkdownConverter):
    """A Source whose container declaration is wrong: it raises for one element and drops the content of another."""

    def labelled_container(self, el, parent_tags):
        if el.name == "x-raises":
            raise RuntimeError("declaration failed")
        if el.name == "x-drops":
            return LabelledContainer("**Dropped**")
        return super().labelled_container(el, parent_tags)


@pytest.mark.parametrize("element", ["x-raises", "x-drops"])
def test_a_wrong_declaration_falls_back_alone_and_loses_no_word(element, caplog) -> None:
    html = (
        "<details><summary>Before</summary><p>Kept one.</p></details>"
        f"<{element}><p>Payroll cutoff is Friday.</p></{element}>"
        "<details><summary>After</summary><p>Kept two.</p></details>"
    )

    with caplog.at_level("WARNING"):
        markdown = to_canonical_markdown(html, _FailingConverter)

    assert "Payroll cutoff is Friday." in markdown
    assert markdown.startswith("> **Before**\n>\n> Kept one.") and markdown.endswith("> **After**\n>\n> Kept two.")
    assert f"content kept without its <{element}>" in caplog.text


_DOCS_PAGE = (
    '<html><head><meta name="generator" content="mkdocs-1.6.1, mkdocs-material-9.6.0"></head><body>'
    '<div class="md-content"><article class="md-content__inner"><h1>Deploy</h1>'
    '<div class="tabbed-set"><div class="tabbed-labels"><label>Staging</label></div>'
    '<div class="tabbed-content"><div class="tabbed-block"><p>Two replicas.</p></div></div></div>'
    "</article></div></body></html>"
)


@pytest.mark.parametrize("markdown, label, content", [
    (to_canonical_markdown("<details><summary>Staging</summary><p>Two replicas.</p></details>"),
     "> **Staging**", "> Two replicas."),
    (confluence_markdown(
        '<ac:structured-macro ac:name="ui-tab"><ac:parameter ac:name="title">Staging</ac:parameter>'
        "<ac:rich-text-body><p>Two replicas.</p></ac:rich-text-body></ac:structured-macro>"),
     "> *[ui-tab: title=Staging]*", "> Two replicas."),
    (confluence_markdown(
        '<ac:structured-macro ac:name="expand"><ac:parameter ac:name="title">Staging</ac:parameter>'
        "<ac:rich-text-body><p>Two replicas.</p></ac:rich-text-body></ac:structured-macro>"),
     "> **Staging**", "> Two replicas."),
    (jira_markdown('<div class="panel"><div class="panelHeader"><b>Staging</b></div>'
                   '<div class="panelContent"><p>Two replicas.</p></div></div>'),
     "> **Panel:** Staging", "> Two replicas."),
    (notion_markdown("<details>\n<summary>Staging</summary>\n\tTwo replicas.\n</details>"),
     "> **Staging**", "> Two replicas."),
    (canonicalize_markdown("<details><summary>Staging</summary>\n\nTwo replicas.\n\n</details>\n"),
     "> **Staging**", "> Two replicas."),
    (canonicalize_markdown('!!! note "Staging"\n    Two replicas.\n', admonitions=True),
     "> **Note:** Staging", "> Two replicas."),
    (read_rendered_page(_DOCS_PAGE, "https://docs.example.test/deploy/").markdown,
     "> **Staging**", "> Two replicas."),
], ids=["html", "confluence-macro", "confluence-expand", "jira-panel", "notion-toggle", "markdown-file",
        "markdown-file-admonition", "docs-site-tab"])
def test_every_pipeline_writes_a_container_the_reader_reads_under_its_label(markdown, label, content) -> None:
    revision = SourceObservationRevision(
        id="obsrev-container", observation_id="obs-container",
        semantic_hash=hashlib.sha256(markdown.encode()).hexdigest(), content=markdown, metadata={},
        evidence_profile=MARKDOWN_STRUCTURAL_PROFILE,
    )
    fragments = build_revision_fragment_index(revision).fragments
    by_text = {fragment.presentation_text: fragment for fragment in fragments}

    expanded = build_revision_reading_index(revision, fragments).expand((by_text[content],))

    assert by_text[label].anchor in expanded.context_anchors


def _material_page(body: str) -> str:
    return (
        '<html><head><meta name="generator" content="mkdocs-1.6.1, mkdocs-material-9.6.0"></head><body>'
        f'<div class="md-content"><article class="md-content__inner"><h1>Deploy</h1>{body}</article></div></body></html>'
    )


def _tabs(*tabs: tuple[str, str]) -> str:
    labels = "".join(f"<label>{label}</label>" for label, _content in tabs)
    blocks = "".join(f'<div class="tabbed-block">{content}</div>' for _label, content in tabs)
    return f'<div class="tabbed-set"><div class="tabbed-labels">{labels}</div><div class="tabbed-content">{blocks}</div></div>'


_NOTE = '<div class="admonition note"><p class="admonition-title">Note</p>{0}</div>'


@pytest.mark.parametrize("body, expected", [
    ("<ol><li><p>Install:</p>" + _tabs(("pip", "<p>Use pip.</p>"), ("uv", "<p>Use uv.</p>")) + "</li><li><p>Run it.</p></li></ol>",
     "1. Install:\n\n   > **pip**\n   >\n   > Use pip.\n\n   > **uv**\n   >\n   > Use uv.\n\n2. Run it.\n"),
    (_NOTE.format(_tabs(("pip", "<p>Use pip.</p>"))), "> **Note**\n>\n> > **pip**\n> >\n> > Use pip.\n"),
    (_tabs(("pip", _NOTE.format("<p>Fast.</p>"))), "> **pip**\n>\n> > **Note**\n> >\n> > Fast.\n"),
    (_tabs(("Linux", _tabs(("pip", "<p>Use pip.</p>")))), "> **Linux**\n>\n> > **pip**\n> >\n> > Use pip.\n"),
], ids=["tab-in-a-list-item", "tab-in-an-admonition", "admonition-in-a-tab", "tab-in-a-tab"])
def test_documentation_containers_nest_in_lists_and_in_each_other(body, expected) -> None:
    assert read_rendered_page(_material_page(body), "https://docs.example.test/deploy/").markdown == expected


_WARNING = '<div class="admonition warning"><p class="admonition-title">Careful</p><p>Hot surface.</p></div>'


@pytest.mark.parametrize("row, cell", [
    (f"<tr><td>Oven</td><td>{_WARNING}</td></tr>", "**Warning:** Careful Hot surface."),
    (f'<tr><td colspan="2">{_WARNING}</td></tr>', "**Warning:** Careful Hot surface."),
    ("<tr><td>Deploy</td><td>" + _tabs(("Staging", "<p>Two.</p><ul><li>a</li><li>b</li></ul>")) + "</td></tr>",
     "**Staging** Two.; a; b"),
    ("<tr><td>Deploy</td><td>" + _NOTE.format(_tabs(("pip", "<p>Use pip.</p>"))) + "</td></tr>",
     "**Note** **pip** Use pip."),
    # A label that reads as a tag is text, so its word is kept.
    ("<tr><td>Deploy</td><td>" + _tabs(("The &lt;head&gt; tag", "<p>Two.</p>")) + "</td></tr>", "**The \\<head> tag** Two."),
], ids=["admonition", "admonition-in-a-spanned-cell", "tab-with-a-list", "tab-in-an-admonition", "tag-like-label"])
def test_a_documentation_container_in_a_table_cell_stays_in_the_cell_under_its_label(row, cell) -> None:
    page = _material_page(f"<table><tr><th>Part</th><th>Notes</th></tr>{row}</table>")

    markdown = canonicalize_markdown(read_rendered_page(page, "https://docs.example.test/deploy/").markdown)

    assert cell in markdown and "apive-block" not in markdown


@pytest.mark.parametrize("markdown, expected", [
    (confluence_markdown(
        '<table><tr><th>Rule</th></tr><tr><td><ac:structured-macro ac:name="info"><ac:parameter ac:name="title">Cutoff</ac:parameter>'
        "<ac:rich-text-body><p>Friday.</p></ac:rich-text-body></ac:structured-macro></td></tr></table>"),
     "| Rule |\n| --- |\n| **Info:** Cutoff Friday. |"),
    (confluence_markdown(
        '<p>See <ac:structured-macro ac:name="tooltip"><ac:parameter ac:name="tip">net</ac:parameter>'
        "<ac:rich-text-body>gross pay</ac:rich-text-body></ac:structured-macro> first.</p>"),
     "See *[tooltip: tip=net]* gross pay first."),
    (jira_markdown('<table><tr><th>Rule</th></tr><tr><td><div class="panel"><div class="panelHeader"><b>Cutoff</b></div>'
                   '<div class="panelContent"><p>Friday.</p></div></div></td></tr></table>'),
     "| Rule |\n| --- |\n| **Panel:** Cutoff Friday. |"),
], ids=["confluence-panel-in-a-cell", "confluence-macro-in-a-paragraph", "jira-panel-in-a-cell"])
def test_a_source_container_inside_a_line_is_its_label_and_content_on_that_line(markdown, expected) -> None:
    assert markdown == expected
