"""Every registered record schema version keeps the presentation and reading it was registered with.

A revision is compared with its successor under the profile it was stored
with, so a registered version's compiled output never changes without a new
version. The golden digests in ``fixtures/registered_readings.json`` pin both
what is persisted (presentation, origins, text views) and what is compared
(each Fragment's reading and the schema's declared roles). A new schema
version adds its golden; an intended change to an existing one is a new
version instead.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from apive.source_structure.evidence_fragments import build_revision_fragment_index
from apive.source_adapters.contracts import canonical_record_profile
from apive.sources.projection import SourceObservationRevision
from apive.sources.representation import _CANONICAL_RECORD_SCHEMAS

GOLDENS = Path(__file__).parents[1] / "fixtures" / "registered_readings.json"
_AUTHOR = {"displayName": "Ana", "key": "ana"}
RECORDS = {
    "jira-issue-core": {
        "summary": "Payroll cutoff", "description": "<p>A7 processing requires approval.</p>",
        "native_description": "A7 processing requires approval.",
        "status": {"id": "1", "name": "Open", "self": "https://jira.example.test/rest/api/2/status/1"},
        "priority": {"id": "2", "name": "High"}, "assignee": {"accountId": "a1", "displayName": "Ana"},
        "labels": ["payroll"], "resolution": None, "issue_key": "PAYR-123", "issue_id": "10012",
    },
    "jira-comment": {
        "body": "<p>Retain A7 for the payroll run.</p><ul><li>Cutoff is Friday.</li></ul>",
        "native_body": "Retain A7 for the payroll run.\n\n* Cutoff is Friday.", "issue_key": "PAYR-123",
        "author": _AUTHOR, "created": "2026-07-01T10:00:00.000+0000", "updated": "2026-07-02T09:00:00.000+0000",
        "attachments": [],
    },
    "jira-changelog": {
        "id": "9", "created": "2026-07-03T08:00:00.000+0000", "author": _AUTHOR, "issue_key": "PAYR-123",
        "items": [{"field": "description", "fromString": "Previous rule.", "toString": "New rule."}],
    },
    "teams-message": {
        "content": "Decision: keep A7.\n\nRollout starts Monday.", "attachments": [], "deleted": None,
        "from": "Ana", "time": "2026-07-14T10:00:00Z", "edited_time": "2026-07-14T10:05:00Z",
        "reply_to_id": "msg-0", "conversation_id": "conv-1", "conversation_name": "team_alpha",
    },
    "confluence-page-storage": {
        "title": "Payroll rules",
        "body": "<h1>Rules</h1><p>Only when approved:</p><ul><li>A7</li></ul>"
                "<table><tr><th>Rule</th></tr><tr><td>Approval required.</td></tr></table>",
    },
    "confluence-page": {
        "title": "Payroll rules",
        "body": "# Rules\n\nOnly when approved:\n\n- A7\n\n| Rule |\n| --- |\n| Approval required. |",
    },
    "notion-row-properties": {
        "properties": [{"name": "Status", "type": "status", "value": "Done"},
                       {"name": "Owner", "type": "people", "value": "Ana"}],
    },
}

# A schema version that stores canonical Markdown reads a sample in that form.
CANONICAL_MARKDOWN_RECORDS = {
    ("jira-issue-core", 7): {
        **RECORDS["jira-issue-core"], "description": "A7 processing requires approval.",
        "status": "Open", "priority": "High", "assignee": "Ana",
    },
    ("jira-comment", 7): {
        **RECORDS["jira-comment"], "body": "Retain A7 for the payroll run.\n\n- Cutoff is Friday.",
    },
}
# A schema version that reads inside tables and quotes reads a sample with both.
_TABLE = (
    "\n\n| Run | Cutoff |\n| --- | --- |\n| Regular | Friday |\n| Off-cycle | Monday |"
    "\n\n> **Note:** Holidays\n>\n> A run due on a holiday moves to the next working day."
)
CANONICAL_MARKDOWN_RECORDS.update({
    ("confluence-page", 2): {**RECORDS["confluence-page"], "body": RECORDS["confluence-page"]["body"] + _TABLE},
    ("jira-issue-core", 8): {
        **CANONICAL_MARKDOWN_RECORDS[("jira-issue-core", 7)],
        "description": CANONICAL_MARKDOWN_RECORDS[("jira-issue-core", 7)]["description"] + _TABLE,
    },
    ("jira-comment", 8): {
        **CANONICAL_MARKDOWN_RECORDS[("jira-comment", 7)],
        "body": CANONICAL_MARKDOWN_RECORDS[("jira-comment", 7)]["body"] + _TABLE,
    },
})


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def registered_readings(name: str, version: int) -> dict[str, str]:
    """The persisted and the compared output of one registered schema version for its sample record."""
    schema = _CANONICAL_RECORD_SCHEMAS[(name, version)]
    sample = CANONICAL_MARKDOWN_RECORDS.get((name, version), RECORDS[name])
    record = {**sample, "representation": schema.qualified_name}
    index = build_revision_fragment_index(SourceObservationRevision(
        id="rev", observation_id="obs", semantic_hash="hash", content=json.dumps(record, sort_keys=True),
        evidence_profile=canonical_record_profile(name, version),
    ))
    assert index.complete and index.fragments
    fragments = index.fragments
    return {
        "presentation": _digest([
            (f.fragment_type, f.anchor.range_start, f.anchor.range_end, f.primary_eligible, f.raw_content_sha256,
             f.presentation_text, f.presentation_sha256, f.content_value, f.interpretation_origins,
             (f.text_view.kind, f.text_view.version,
              [(o.anchor.range_start, o.anchor.range_end, o.raw_content_sha256) for o in f.text_view.origins]))
            for f in fragments
        ]),
        "reading": _digest({
            "fragments": [
                (f.fragment_type, f.anchor.range_start, f.anchor.range_end, f.reading.core, f.reading.field,
                 f.reading.role, f.reading.label, f.reading.framing)
                for f in fragments
            ],
            "displayed": [field.json_pointer for field in schema.fields if not field.governs_interpretation],
            "model_interpretation": schema.model_interpretation,
        }),
    }


def test_every_registered_schema_version_has_a_golden_reading() -> None:
    goldens = json.loads(GOLDENS.read_text())
    assert sorted(goldens) == sorted(f"{name}:{version}" for name, version in _CANONICAL_RECORD_SCHEMAS)


@pytest.mark.parametrize("name, version", sorted(_CANONICAL_RECORD_SCHEMAS))
def test_a_registered_schema_version_reads_as_it_was_registered(name, version) -> None:
    goldens = json.loads(GOLDENS.read_text())

    assert registered_readings(name, version) == goldens[f"{name}:{version}"]
