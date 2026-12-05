"""Source Passage compilation: sections, units, the balanced cut, the ceiling cut and the token measure."""

from __future__ import annotations

import base64
import hashlib
import json
import math

import pytest

from memforge.source_structure.source_passages import BUDGET, CEILING, compile_source_passages, count_tokens, passage_id
from memforge.source_adapters.contracts import (
    BINARY_ARTIFACT_PROFILE,
    CanonicalRecordField,
    CanonicalRecordSchema,
    MARKDOWN_RST_TITLES_PROFILE,
    MARKDOWN_STRUCTURAL_PROFILE,
    PLAIN_TEXT_PROFILE,
    RecordSection,
)
from memforge.source_adapters.confluence import CURRENT_OBSERVATION_PROFILES as CONFLUENCE_PROFILES, page_record
from memforge.source_adapters.jira import CURRENT_OBSERVATION_PROFILES, changelog_record, comment_record, issue_record
from memforge.source_adapters.notion import CURRENT_OBSERVATION_PROFILES as NOTION_PROFILES, properties_record
from memforge.source_projection import EvidenceRepresentationProfile, SourceObservationRevision
from memforge.source_representation import _SUPPORTED_REPRESENTATION_CONTRACTS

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
        assert [content[start:end] for start, end in passage.ranges] == [passage.body]
        assert passage.token_count == count_tokens(passage.body)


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
    total = sum(count_tokens(paragraph) for paragraph in paragraphs)
    parts = math.ceil(total / BUDGET)
    step = total / parts

    passages = compile_source_passages(_revision(content))

    assert len(passages) == parts
    assert "\n\n".join(p.body for p in passages) == "\n\n".join(paragraphs)
    largest_unit = max(count_tokens(paragraph) for paragraph in paragraphs)
    for passage in passages:
        assert step - largest_unit <= passage.token_count <= step + largest_unit
        assert passage.heading_path == ("Policy",)
    assert [p.ordinal for p in passages] == list(range(parts))
    assert all(left.ranges[-1][1] <= right.ranges[0][0] for left, right in zip(passages, passages[1:]))


def test_a_large_unit_gets_no_tiny_part_beside_it() -> None:
    block = "```\n" + "\n".join(_paragraph(index, 20) for index in range(18)) + "\n```"
    content = f"# Code\n\nSee below.\n\n{block}\n\nThat is all.\n"
    assert 2 * BUDGET < count_tokens(block) <= CEILING

    passages = compile_source_passages(_revision(content))

    assert len(passages) == 1
    assert passages[0].body == f"See below.\n\n{block}\n\nThat is all."


def test_an_oversized_table_is_cut_with_its_header_repeated() -> None:
    header = "| Code | Rule |\n|---|---|\n"
    rows = [f"| C{index} | {_paragraph(index, 12)} |" for index in range(220)]
    table = header + "\n".join(rows)
    content = f"# Codes\n\n{table}\n"
    assert count_tokens(table) > CEILING

    passages = compile_source_passages(_revision(content))

    assert len(passages) == math.ceil(count_tokens(table) / CEILING)
    table_start = content.index(header)
    seen: list[str] = []
    for passage in passages:
        assert passage.body.startswith(header)
        assert passage.token_count <= CEILING + count_tokens(rows[0])
        assert passage.ranges == ((table_start, table_start + len(table)),)
        assert passage.heading_path == ("Codes",)
        seen.extend(passage.body.removeprefix(header).split("\n"))
    assert seen == rows
    cited = content.index(rows[-1])
    holding = [p.ordinal for p in passages if any(start <= cited < end for start, end in p.ranges)]
    assert holding == [p.ordinal for p in passages]
    assert min(holding) == passages[0].ordinal


def test_a_line_over_the_ceiling_is_cut_at_token_boundaries() -> None:
    image = base64.b64encode(b"".join(hashlib.sha256(str(index).encode()).digest() for index in range(1000))).decode()
    paragraph = f"The flow is drawn here: ![flow](data:image/png;base64,{image}) and described below."
    content = f"# Diagram\n\nThe diagram follows.\n\n{paragraph}\n\nThe approver signs last.\n"
    assert count_tokens(paragraph) > 4 * CEILING

    passages = compile_source_passages(_revision(content))

    assert len(passages) >= math.ceil(count_tokens(paragraph) / CEILING)
    assert all(passage.token_count <= CEILING for passage in passages)
    assert "".join(p.body for p in passages).replace("\n\n", "") == (
        f"The diagram follows.{paragraph}The approver signs last."
    )
    paragraph_start = content.index(paragraph)
    for passage in passages:
        assert passage.ranges[0][0] <= paragraph_start
        assert paragraph_start + len(paragraph) <= passage.ranges[-1][1]


def test_a_document_without_headings_is_one_section() -> None:
    content = "First note.\n\nSecond note mentions <|endoftext|> literally.\n\nThird note.\n"

    passages = compile_source_passages(_revision(content, PLAIN_TEXT_PROFILE))

    assert [(p.heading_path, p.body, p.ranges) for p in passages] == [
        ((), "First note.\n\nSecond note mentions <|endoftext|> literally.\n\nThird note.", ((0, len(content) - 1),)),
    ]


def test_a_canonical_record_reads_its_declared_sections_under_its_framing() -> None:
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
        ((*framing, "Issue fields"), 'Status: {"id":"1","name":"Open"}\nSummary: Payroll cutoff'),
        ((*framing, "Description"), "Cutoff is Friday.\n\nLate runs need approval."),
    ]
    assert [(p.heading_path, p.body) for p in comment_passages] == [(
        ("Issue: PAYR-123", "Comment author: Ana", "Author ID: ana",
         "Comment created: 2026-07-01T10:00:00.000+0000", "Comment updated: 2026-07-01T10:00:00.000+0000"),
        "Agreed.",
    )]
    body_start = comment_revision.content.index("<p>Agreed.</p>")
    passage = comment_passages[0]
    assert passage.ranges == ((body_start, body_start + len("<p>Agreed.</p>")),)


def test_a_record_passage_reads_only_its_own_fields_ranges() -> None:
    issue = issue_record({
        "key": "PAYR-123", "id": "10012",
        "fields": {
            "summary": "Payroll cutoff", "description": "Cutoff is Friday.",
            "status": {"id": "1", "name": "Open"}, "priority": None, "labels": [], "resolution": None,
            "assignee": {"displayName": "Ana", "key": "ana"},
        },
        "renderedFields": {"description": "<p>Cutoff is Friday.</p>"},
    })
    revision = _revision(json.dumps(issue, sort_keys=True), CURRENT_OBSERVATION_PROFILES["issue_core"])
    cited = revision.content.index("Cutoff is Friday.")

    passages = compile_source_passages(revision)

    assert [p.heading_path[-1] for p in passages] == ["Issue fields", "Description"]
    covered = sorted((start, end, p.ordinal) for p in passages for start, end in p.ranges)
    assert all(left[1] <= right[0] for left, right in zip(covered, covered[1:]))
    assert [p.heading_path[-1] for p in passages if any(start <= cited < end for start, end in p.ranges)] == [
        "Description",
    ]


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
        assert all("<h" not in revision.content[start:end] for start, end in passage.ranges)


def test_a_changelog_reads_each_item_under_its_changed_field_in_one_change_section() -> None:
    history = changelog_record({
        "id": "5", "created": "2026-07-01T10:00:00.000+0000", "author": {"displayName": "Ana", "key": "ana"},
        "items": [
            {"field": "status", "fieldtype": "jira", "fromString": "Open", "toString": "Done", "from": "1", "to": "3"},
            {"field": "assignee", "fieldtype": "jira", "fromString": None, "toString": "Bo", "from": None, "to": "bo"},
        ],
    }, issue_key="PAYR-123")
    revision = _revision(json.dumps(history, sort_keys=True), CURRENT_OBSERVATION_PROFILES["changelog"])

    passages = compile_source_passages(revision)

    framing = ("Issue: PAYR-123", "Change recorded: 2026-07-01T10:00:00.000+0000", "Change author: Ana",
               "Author ID: ana")
    assert [(p.heading_path, p.body) for p in passages] == [((*framing, "Change"), (
        "Changed field: status\nPrevious value: Open\nNew value: Done\n\n"
        "Changed field: assignee\nNew value: Bo"
    ))]


def test_each_notion_property_value_reads_under_its_property_name() -> None:
    record = properties_record([
        {"name": "Owner", "type": "people", "value": "Ana"},
        {"name": "Status", "type": "select", "value": "Done"},
        {"name": "Notes", "type": "rich_text", "value": ""},
    ])
    revision = _revision(json.dumps(record, sort_keys=True), NOTION_PROFILES["properties"])

    passages = compile_source_passages(revision)

    assert [(p.heading_path, p.body) for p in passages] == [(("Properties",), "Owner\nAna\n\nStatus\nDone")]


def test_a_record_schema_must_place_every_selectable_field_in_one_section() -> None:
    fields = (
        CanonicalRecordField("/title"),
        CanonicalRecordField("/body"),
        CanonicalRecordField("/id", contextual=True),
    )

    CanonicalRecordSchema("note", 1, fields, sections=(RecordSection(("/title", "/body")),))
    with pytest.raises(ValueError, match="exactly once"):
        CanonicalRecordSchema("note", 1, fields, sections=(RecordSection(("/body",)),))
    with pytest.raises(ValueError, match="exactly once"):
        CanonicalRecordSchema("note", 1, fields, sections=(RecordSection(("/title", "/body")), RecordSection(("/body",))))
    with pytest.raises(ValueError, match="exactly once"):
        CanonicalRecordSchema("note", 1, fields, sections=(RecordSection(("/title", "/body", "/id")),))
    with pytest.raises(ValueError, match="undeclared fields"):
        CanonicalRecordSchema(
            "note", 1, fields, sections=(RecordSection(("/title", "/body")),), framing_fields=(("/author", "Author"),),
        )


def test_every_registered_record_schema_builds_with_its_sections() -> None:
    schemas = [
        contract.canonical_schema
        for contract in _SUPPORTED_REPRESENTATION_CONTRACTS.values()
        if contract.canonical_schema is not None
    ]

    assert schemas
    for schema in schemas:
        for field in schema.fields:
            expected = None if field.contextual else schema.section_of(field.json_pointer)
            assert (expected is None) == field.contextual, (schema.qualified_name, field.json_pointer)


def test_the_token_measure_counts_letter_runs_numbers_and_every_other_character() -> None:
    assert count_tokens("") == 0
    assert count_tokens("Payroll runs monthly.") == 4
    assert count_tokens("approvals") == 2
    assert count_tokens("12345") == 2
    assert count_tokens("工资每月发放") == 6
    assert count_tokens("café") == 2
    assert count_tokens("snake_case") == 3
    assert count_tokens("x" * 5000) == 2500
    hashed = hashlib.sha256(b"x").hexdigest()
    assert count_tokens(hashed) == 32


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
