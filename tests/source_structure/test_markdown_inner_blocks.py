"""Version 2 of the Markdown profiles reads inside tables and block quotes.

A table reads row by row under its header; a block quote reads block by block
under its first block.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from apive.source_adapters.contracts import MARKDOWN_RST_TITLES_PROFILE, MARKDOWN_STRUCTURAL_PROFILE
from apive.source_structure.evidence_fragments import build_revision_fragment_index
from apive.source_structure.revision_reading import build_revision_reading_index
from apive.source_structure.source_passages import compile_source_passages
from apive.sources.projection import EvidenceRepresentationProfile, SourceObservationRevision


def _revision(content: str, profile: EvidenceRepresentationProfile = MARKDOWN_STRUCTURAL_PROFILE):
    return SourceObservationRevision(
        id="obsrev-table", observation_id="obs-table", semantic_hash=hashlib.sha256(content.encode()).hexdigest(),
        content=content, metadata={}, evidence_profile=profile,
    )


def _fragments(content: str, profile: EvidenceRepresentationProfile = MARKDOWN_STRUCTURAL_PROFILE):
    revision = _revision(content, profile)
    index = build_revision_fragment_index(revision)
    for fragment in index.fragments:
        start, end = fragment.anchor.range_start, fragment.anchor.range_end
        assert hashlib.sha256(content[start:end].encode()).hexdigest() == fragment.raw_content_sha256
    return revision, index


@pytest.mark.parametrize("content, expected", [
    ("| Only |\n| --- |", [("markdown-table-header", "| Only |\n| --- |")]),
    ("| A |\n| - |\n| 1 |\n\n| B |\n| - |\n| 2 |", [
        ("markdown-table-header", "| A |\n| - |"), ("markdown-table-row", "| 1 |"),
        ("markdown-table-header", "| B |\n| - |"), ("markdown-table-row", "| 2 |"),
    ]),
    ("| A | B |\r\n| --- | --- |\r\n| 1 | 2 |\r\n", [
        ("markdown-table-header", "| A | B |\r\n| --- | --- |"), ("markdown-table-row", "| 1 | 2 |"),
    ]),
    ("| <b>A</b> | B |\n| - | - |\n| <i>1</i> | 2 |", [
        ("markdown-table-header", "| A | B |\n| - | - |"), ("markdown-table-row", "| 1 | 2 |"),
    ]),
    ("- Item\n\n  | A |\n  | - |\n  | 1 |", [("markdown-list-item", "- Item\n\n  | A |\n  | - |\n  | 1 |")]),
    ("> | A |\n> | - |\n> | 1 |", [("markdown-table-header", "> | A |\n> | - |"), ("markdown-table-row", "> | 1 |")]),
], ids=["header-only", "adjacent", "crlf", "inline-html", "in-list-item", "in-block-quote"])
def test_a_table_is_its_header_and_one_fragment_per_body_row(content, expected) -> None:
    _, index = _fragments(content)

    assert not index.errors
    assert [(f.fragment_type, f.presentation_text) for f in index.fragments] == expected


def test_rst_titles_read_tables_by_row_too() -> None:
    _, index = _fragments("Rules\n=====\n\n| A |\n| - |\n| 1 |", MARKDOWN_RST_TITLES_PROFILE)

    assert [f.fragment_type for f in index.fragments] == [
        "markdown-heading", "markdown-table-header", "markdown-table-row",
    ]


def test_a_row_without_a_header_or_lead_in_has_no_reading_group() -> None:
    revision, index = _fragments("| <script>x</script> |\n| - |\n| 1 |")

    assert [f.fragment_type for f in index.fragments] == ["markdown-table-row"]
    assert build_revision_reading_index(revision, index.fragments).groups == ()


def test_a_passage_never_puts_rows_under_another_tables_header() -> None:
    content = "| a | b |\n| - | - |\n| 1 | 2 |\n\n| <script>x</script> | d |\n| - | - |\n| 3 | 4 |"

    [passage] = compile_source_passages(_revision(content))

    assert passage.body == "| a | b |\n| - | - |\n| 1 | 2 |\n\n| 3 | 4 |"
    assert passage.ranges == ((0, content.index("\n\n")), (content.index("| 3 | 4 |"), len(content)))


def _groups(revision, index, kind):
    by_anchor = {fragment.anchor: fragment.presentation_text for fragment in index.fragments}
    return [
        ([by_anchor[anchor] for anchor in group.trigger_anchors], [by_anchor[anchor] for anchor in group.governing_anchors])
        for group in build_revision_reading_index(revision, index.fragments).groups
        if group.kind == kind
    ]


def test_each_block_of_a_quote_reads_under_the_quotes_first_paragraph() -> None:
    revision, index = _fragments("> **Note:** Owners\n>\n> Ann owns payslips.\n>\n> - Bo owns posting.\n\nAfter.")
    label, payslips, posting, after = index.fragments

    assert [f.fragment_type for f in index.fragments] == [
        "markdown-paragraph", "markdown-paragraph", "markdown-list-item", "markdown-paragraph",
    ]
    assert _groups(revision, index, "markdown-quote") == [
        (["> Ann owns payslips.", "> - Bo owns posting."], ["> **Note:** Owners"]),
    ]
    expanded = build_revision_reading_index(revision, index.fragments).expand((posting,)).fragments
    assert label in expanded and after not in expanded


def test_nested_quotes_each_read_under_their_own_first_paragraph() -> None:
    revision, index = _fragments("> Outer\n>\n> > Inner\n> >\n> > inner body\n>\n> outer body")

    assert _groups(revision, index, "markdown-quote") == [
        (["> > Inner", "> > inner body", "> outer body"], ["> Outer"]),
        (["> > inner body"], ["> > Inner"]),
    ]


def test_a_heading_inside_a_quote_scopes_only_the_rest_of_that_quote() -> None:
    content = "## Setup\n\nIntro.\n\n> ## Tab\n>\n> Run it.\n\nAfter the quote."
    revision, index = _fragments(content)

    assert _groups(revision, index, "markdown-section") == [
        (["## Setup", "Intro.", "> ## Tab", "> Run it.", "After the quote."], ["## Setup"]),
        (["> ## Tab", "> Run it."], ["> ## Tab"]),
    ]
    assert [passage.heading_path for passage in compile_source_passages(revision)] == [("Setup",), ("Setup", "Tab")]


def test_a_lead_in_never_crosses_a_quote_boundary() -> None:
    revision, index = _fragments("> Quoted:\n\n- a\n- b\n\nBefore:\n\n> - c\n> - d")

    assert [governing for _triggers, governing in _groups(revision, index, "markdown-list")] == [[], []]


def test_each_tab_of_a_confluence_page_reads_under_its_own_label() -> None:
    from apive.source_adapters.confluence_markdown import confluence_markdown

    tab = (
        '<ac:structured-macro ac:name="ui-tab"><ac:parameter ac:name="title">{0}</ac:parameter><ac:rich-text-body>'
        "<table><tr><th>Run</th><th>Owner</th></tr><tr><td>{0} run</td><td>{1}</td></tr></table>"
        "</ac:rich-text-body></ac:structured-macro>"
    )
    storage = (
        '<ac:structured-macro ac:name="ui-tabs"><ac:rich-text-body>'
        + tab.format("Payslips", "Ann") + tab.format("Posting", "Bo")
        + "</ac:rich-text-body></ac:structured-macro>"
    )
    revision, index = _fragments(confluence_markdown(storage))

    assert [(triggers, governing) for triggers, governing in _groups(revision, index, "markdown-table")] == [
        (["> > | Payslips run | Ann |"], ["> > *[ui-tab: title=Payslips]*", "> > | Run | Owner |\n> > | --- | --- |"]),
        (["> > | Posting run | Bo |"], ["> > *[ui-tab: title=Posting]*", "> > | Run | Owner |\n> > | --- | --- |"]),
    ]


def test_a_quote_that_opens_with_a_table_reads_its_rows_under_the_header_alone() -> None:
    revision, index = _fragments("> | A |\n> | - |\n> | 1 |")

    groups = build_revision_reading_index(revision, index.fragments).groups
    assert [group.kind for group in groups] == ["markdown-table"]


def test_the_first_markdown_profile_reads_a_quote_whole() -> None:
    _, index = _fragments("> Label\n>\n> Body.", replace(MARKDOWN_STRUCTURAL_PROFILE, version=1))

    assert [(f.fragment_type, f.presentation_text) for f in index.fragments] == [
        ("markdown-blockquote", "> Label\n>\n> Body."),
    ]


def test_a_quote_in_a_record_field_is_grouped_under_that_field() -> None:
    import json

    from apive.source_adapters.confluence import CURRENT_OBSERVATION_PROFILES, page_record

    storage = '<ac:structured-macro ac:name="info"><ac:rich-text-body><p>Keep A7.</p></ac:rich-text-body></ac:structured-macro>'
    revision = _revision(json.dumps(page_record("Rules", storage), sort_keys=True), CURRENT_OBSERVATION_PROFILES["page_body"])
    index = build_revision_fragment_index(revision)

    [quote] = [g for g in build_revision_reading_index(revision, index.fragments).groups if g.kind.endswith("quote")]
    assert (quote.kind, quote.owner) == ("canonical-markdown-quote", "/body")
