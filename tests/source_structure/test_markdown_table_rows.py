"""Version 2 of the Markdown profiles reads a pipe table by row, under its header."""

from __future__ import annotations

import hashlib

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
    ("> | A |\n> | - |\n> | 1 |", [("markdown-blockquote", "> | A |\n> | - |\n> | 1 |")]),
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
