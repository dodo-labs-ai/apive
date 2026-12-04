"""Source Passage compilation: sections, units, the balanced cut and the ceiling cut."""

from __future__ import annotations

import base64
import hashlib
import json
import math

import tiktoken

from memforge.pipeline.source_passages import BUDGET, CEILING, compile_source_passages, passage_id
from memforge.source_adapters.contracts import (
    BINARY_ARTIFACT_PROFILE,
    MARKDOWN_RST_TITLES_PROFILE,
    MARKDOWN_STRUCTURAL_PROFILE,
    PLAIN_TEXT_PROFILE,
)
from memforge.source_adapters.confluence import CURRENT_OBSERVATION_PROFILES as CONFLUENCE_PROFILES, page_record
from memforge.source_adapters.jira import CURRENT_OBSERVATION_PROFILES, changelog_record, comment_record, issue_record
from memforge.source_projection import EvidenceRepresentationProfile, SourceObservationRevision

_ENCODING = tiktoken.get_encoding("cl100k_base")


def _tokens(text: str) -> int:
    return len(_ENCODING.encode(text))


def _revision(
    content: str,
    profile: EvidenceRepresentationProfile = MARKDOWN_STRUCTURAL_PROFILE,
    *,
    revision_id: str = "obsrev-1",
    metadata: dict[str, object] | None = None,
) -> SourceObservationRevision:
    return SourceObservationRevision(
        id=revision_id,
        observation_id="obs-1",
        semantic_hash=hashlib.sha256(content.encode()).hexdigest(),
        content=content,
        metadata=metadata or {},
        evidence_profile=profile,
    )


def _paragraph(index: int, words: int = 30) -> str:
    return f"Rule {index}: " + " ".join(f"approval{index}x{word}" for word in range(words)) + "."


def test_headed_markdown_passages_follow_the_deepest_heading_scope() -> None:
    content = (
        "# Payroll\n\nPayroll runs monthly.\n\n"
        "## Approvals\n\nA7 needs two approvers.\n\n"
        "### Exceptions\n\nSmall runs need one approver.\n\n"
        "## Cutoff ##\n\nThe cutoff is Friday.\n"
    )
    revision = _revision(content)

    passages = compile_source_passages(revision)

    assert [(p.ordinal, p.heading_path, p.body) for p in passages] == [
        (0, ("Payroll",), "Payroll runs monthly."),
        (1, ("Payroll", "Approvals"), "A7 needs two approvers."),
        (2, ("Payroll", "Approvals", "Exceptions"), "Small runs need one approver."),
        (3, ("Payroll", "Cutoff"), "The cutoff is Friday."),
    ]
    for passage in passages:
        assert content[passage.range_start:passage.range_end] == passage.body
        assert passage.token_count == _tokens(passage.body)


def test_sections_are_never_merged_even_when_small() -> None:
    content = "# A\n\nOne.\n\n## B\n\nTwo.\n\nThree.\n\n## B\n\nFour.\n"

    passages = compile_source_passages(_revision(content))

    assert [(p.heading_path, p.body) for p in passages] == [
        (("A",), "One."),
        (("A", "B"), "Two.\n\nThree."),
        (("A", "B"), "Four."),
    ]


def test_rst_titles_name_the_section_without_their_underlines() -> None:
    content = (
        "=======\nRunbook\n=======\n\nRead this first.\n\n"
        "Deploy\n------\n\nRun the deploy job.\n"
    )

    passages = compile_source_passages(_revision(content, MARKDOWN_RST_TITLES_PROFILE))

    assert [(p.heading_path, p.body) for p in passages] == [
        (("Runbook",), "Read this first."),
        (("Runbook", "Deploy"), "Run the deploy job."),
    ]


def test_an_outermost_list_stays_whole_with_its_lead_in() -> None:
    items = "\n".join(f"- {_paragraph(index, 25)}\n  - nested detail {index}" for index in range(12))
    before = "\n\n".join(_paragraph(100 + index) for index in range(4))
    after = "\n\n".join(_paragraph(200 + index) for index in range(4))
    content = f"# Steps\n\n{before}\n\nFollow these steps:\n\n{items}\n\n{after}\n"
    list_text = "Follow these steps:\n" + items

    passages = compile_source_passages(_revision(content))

    assert len(passages) > 1
    holding = [p for p in passages if "Follow these steps:" in p.body]
    assert len(holding) == 1
    assert list_text in holding[0].body
    assert all("nested detail" not in p.body for p in passages if p is not holding[0])


def test_a_long_section_is_cut_into_balanced_parts() -> None:
    paragraphs = [_paragraph(index, 12 + index % 7 * 4) for index in range(40)]
    content = "# Policy\n\n" + "\n\n".join(paragraphs) + "\n"
    total = sum(_tokens(paragraph) for paragraph in paragraphs)
    parts = math.ceil(total / BUDGET)
    step = total / parts

    passages = compile_source_passages(_revision(content))

    assert len(passages) == parts
    assert "\n\n".join(p.body for p in passages) == "\n\n".join(paragraphs)
    largest_unit = max(_tokens(paragraph) for paragraph in paragraphs)
    for passage in passages:
        assert step - largest_unit <= passage.token_count <= step + largest_unit
        assert passage.heading_path == ("Policy",)
    assert [p.ordinal for p in passages] == list(range(parts))
    assert all(left.range_end <= right.range_start for left, right in zip(passages, passages[1:]))


def test_a_large_unit_gets_no_tiny_part_beside_it() -> None:
    block = "```\n" + "\n".join(_paragraph(index, 20) for index in range(18)) + "\n```"
    content = f"# Code\n\nSee below.\n\n{block}\n\nThat is all.\n"
    assert 2 * BUDGET < _tokens(block) <= CEILING

    passages = compile_source_passages(_revision(content))

    assert len(passages) == 1
    assert passages[0].body == f"See below.\n\n{block}\n\nThat is all."


def test_an_oversized_table_is_cut_with_its_header_repeated() -> None:
    header = "| Code | Rule |\n|---|---|\n"
    rows = [f"| C{index} | {_paragraph(index, 12)} |" for index in range(220)]
    table = header + "\n".join(rows)
    content = f"# Codes\n\n{table}\n"
    assert _tokens(table) > CEILING

    passages = compile_source_passages(_revision(content))

    assert len(passages) == math.ceil(_tokens(table) / CEILING)
    table_start = content.index(header)
    seen: list[str] = []
    for passage in passages:
        assert passage.body.startswith(header)
        assert passage.token_count <= CEILING + _tokens(rows[0])
        assert (passage.range_start, passage.range_end) == (table_start, table_start + len(table))
        assert passage.heading_path == ("Codes",)
        seen.extend(passage.body.removeprefix(header).split("\n"))
    assert seen == rows


def test_a_line_over_the_ceiling_is_cut_at_token_boundaries() -> None:
    image = base64.b64encode(b"".join(hashlib.sha256(str(index).encode()).digest() for index in range(1000))).decode()
    paragraph = f"The flow is drawn here: ![flow](data:image/png;base64,{image}) and described below."
    content = f"# Diagram\n\nThe diagram follows.\n\n{paragraph}\n\nThe approver signs last.\n"
    assert _tokens(paragraph) > 4 * CEILING

    passages = compile_source_passages(_revision(content))

    assert len(passages) >= math.ceil(_tokens(paragraph) / CEILING)
    assert all(passage.token_count <= CEILING for passage in passages)
    assert "".join(p.body for p in passages).replace("\n\n", "") == (
        f"The diagram follows.{paragraph}The approver signs last."
    )
    paragraph_start = content.index(paragraph)
    for passage in passages:
        assert passage.range_start <= paragraph_start
        assert paragraph_start + len(paragraph) <= passage.range_end


def test_a_document_without_headings_is_one_section() -> None:
    content = "First note.\n\nSecond note mentions <|endoftext|> literally.\n\nThird note.\n"

    passages = compile_source_passages(_revision(content, PLAIN_TEXT_PROFILE))

    assert [(p.heading_path, p.body, p.range_start, p.range_end) for p in passages] == [
        ((), "First note.\n\nSecond note mentions <|endoftext|> literally.\n\nThird note.", 0, len(content) - 1),
    ]


def test_a_canonical_record_reads_each_field_with_its_context_fields() -> None:
    issue = issue_record({
        "key": "PAYR-123", "id": "10012",
        "fields": {
            "summary": "Payroll cutoff", "description": "Cutoff is Friday.\n\nLate runs need approval.",
            "status": {"id": "1", "name": "Open"}, "priority": None, "assignee": None, "labels": [],
            "resolution": None,
        },
        "renderedFields": {"description": "<p>Cutoff is Friday.</p><p>Late runs need approval.</p>"},
    })
    comment = comment_record({
        "body": "Agreed.", "renderedBody": "<p>Agreed.</p>",
        "author": {"displayName": "Ana", "key": "ana"},
        "created": "2026-07-01T10:00:00.000+0000", "updated": "2026-07-01T10:00:00.000+0000",
        "attachments": [],
    }, issue_key="PAYR-123")
    issue_revision = _revision(json.dumps(issue, sort_keys=True), CURRENT_OBSERVATION_PROFILES["issue_core"])
    comment_revision = _revision(json.dumps(comment, sort_keys=True), CURRENT_OBSERVATION_PROFILES["comment"])

    issue_passages = compile_source_passages(issue_revision)
    comment_passages = compile_source_passages(comment_revision)

    framing = ("Issue: PAYR-123", "Issue ID: 10012")
    assert [(p.heading_path, p.body) for p in issue_passages] == [
        ((*framing, "Description"), "Cutoff is Friday.\n\nLate runs need approval."),
        ((*framing, "Labels"), "[]"),
        ((*framing, "Status"), '{"id":"1","name":"Open"}'),
        ((*framing, "Summary"), "Payroll cutoff"),
    ]
    assert [(p.heading_path, p.body) for p in comment_passages] == [(
        ("Issue: PAYR-123", "Comment author: Ana", "Author ID: ana",
         "Comment created: 2026-07-01T10:00:00.000+0000", "Comment updated: 2026-07-01T10:00:00.000+0000"),
        "Agreed.",
    )]
    body_start = comment_revision.content.index("<p>Agreed.</p>")
    passage = comment_passages[0]
    assert (passage.range_start, passage.range_end) == (body_start, body_start + len("<p>Agreed.</p>"))


def test_html_headings_scope_the_passages_of_a_confluence_page() -> None:
    storage = (
        "<h1>Overview</h1><p>Payroll runs monthly.</p>"
        "<h2>Approvals</h2><p>Approvers are listed below:</p>"
        "<ul><li><p>Finance lead</p></li><li><p>HR lead</p></li></ul>"
        "<table><tbody><tr><th>Code</th><th>Rule</th></tr>"
        "<tr><td>A7</td><td>Two approvers</td></tr><tr><td>B2</td><td>One approver</td></tr></tbody></table>"
        "<h1>History</h1><p>The policy dates from 2024.</p>"
    )
    revision = _revision(
        json.dumps(page_record("Payroll guide", storage), sort_keys=True), CONFLUENCE_PROFILES["page_body"],
    )

    passages = compile_source_passages(revision)

    assert [(p.heading_path, p.body) for p in passages] == [
        (("Payroll guide", "Overview"), "Payroll runs monthly."),
        (("Payroll guide", "Overview", "Approvals"), (
            "Approvers are listed below:\n- Finance lead\n- HR lead\n\n"
            "Code: Code\nRule: Rule\n\nCode: A7\nRule: Two approvers\n\nCode: B2\nRule: One approver"
        )),
        (("Payroll guide", "History"), "The policy dates from 2024."),
    ]
    for passage in passages:
        assert "<h" not in revision.content[passage.range_start:passage.range_end]


def test_a_changelog_item_reads_each_value_as_its_own_field() -> None:
    history = changelog_record({
        "id": "5", "created": "2026-07-01T10:00:00.000+0000", "author": {"displayName": "Ana", "key": "ana"},
        "items": [{"field": "status", "fieldtype": "jira", "fromString": "Open", "toString": "Done",
                   "from": "1", "to": "3"}],
    }, issue_key="PAYR-123")
    revision = _revision(json.dumps(history, sort_keys=True), CURRENT_OBSERVATION_PROFILES["changelog"])

    passages = compile_source_passages(revision)

    context = ("Issue: PAYR-123", "Change recorded: 2026-07-01T10:00:00.000+0000", "Change author: Ana",
               "Author ID: ana", "Changed field: status")
    assert [(p.heading_path, p.body) for p in passages] == [
        ((*context, "Previous value"), "Open"),
        ((*context, "New value"), "Done"),
    ]


def test_a_binary_artifact_has_no_passage() -> None:
    revision = _revision("", BINARY_ARTIFACT_PROFILE, metadata={"source_artifact": {
        "sha256": "a" * 64, "inference_eligible": True, "filename": "diagram.png",
        "media_type": "image/png", "size_bytes": 128,
    }})

    assert compile_source_passages(revision) == ()


def test_an_unchanged_revision_keeps_its_passages_and_ids() -> None:
    content = "# Payroll\n\n" + "\n\n".join(_paragraph(index) for index in range(30)) + "\n"

    first = compile_source_passages(_revision(content))
    again = compile_source_passages(_revision(content))
    ids = [passage_id("obsrev-1", p.ordinal) for p in first]

    assert first == again
    assert ids == [passage_id("obsrev-1", p.ordinal) for p in again]
    assert len(set(ids)) == len(ids)
    assert all(len(value) == 32 and int(value, 16) >= 0 for value in ids)
    assert passage_id("obsrev-2", 0) != passage_id("obsrev-1", 0)
