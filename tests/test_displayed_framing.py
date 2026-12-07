"""Edit times are shown with comments and messages but never change what they say."""
from __future__ import annotations
import json
from datetime import datetime, timezone
import pytest
from apive.models import ContentItem, NormalizedContent, RawContent
from apive.source_structure.evidence_fragments import build_revision_fragment_index
from apive.pipeline.source_projection_adapters import project_source_item
from apive.source_adapters.contracts import canonical_record_profile
from apive.sources.projection import SourceObservationRevision
from apive.sources.representation import representation_contract_for_profile
_ITEM = ContentItem(
    item_id="jira-PAYR-123", title="Payroll", source_url="https://jira.example.test/browse/PAYR-123",
    last_modified=datetime(2026, 7, 15, tzinfo=timezone.utc), version="1", extra={"issue_key": "PAYR-123"},
)
def _comment(paragraphs, updated):
    return {
        "id": "500", "body": "\n\n".join(paragraphs),
        "renderedBody": "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs),
        "author": {"displayName": "Ana", "key": "ana"},
        "created": "2026-07-01T10:00:00.000+0000", "updated": updated,
    }


def _issue(*comments, prior=None):
    payload = {
        "id": "10012", "key": "PAYR-123",
        "fields": {"summary": "Payroll", "description": "A7 processing context", "status": None, "priority": None,
                   "assignee": None, "labels": [], "resolution": None, "updated": "2026-07-15T00:00:00Z"},
        "renderedFields": {"description": "<p>A7 processing context</p>"},
        "_comments": list(comments), "_comments_included": True, "_comments_total": len(comments),
        "changelog": {"startAt": 0, "histories": [], "total": 0},
    }
    return project_source_item(
        source_id="src-j", source_type="jira", run_id="run-2" if prior else "run-1", item=_ITEM,
        raw=RawContent(item=_ITEM, body=json.dumps(payload).encode(), content_type="application/json"),
        normalized=NormalizedContent(item=_ITEM, markdown_body="normalized Jira"),
        prior_unit_revision=prior.source_unit_revisions[0] if prior else None,
        prior_observation_revisions={r.observation_id: r for r in prior.observation_revisions} if prior else None,
    )


@pytest.mark.parametrize("schema_name, earlier, current, record", [
    ("jira-comment", 5, 6, {
        "body": "<p>Retain A7 for the payroll run.</p><p>Cutoff is Friday.</p>", "native_body": "Retain A7.",
        "issue_key": "PAYR-123", "author": {"displayName": "Ana", "key": "ana"},
        "created": "2026-07-01T10:00:00.000+0000", "updated": "2026-07-02T09:00:00.000+0000", "attachments": [],
    }),
    ("teams-message", 2, 3, {
        "content": "Decision: keep A7.\n\nRollout starts Monday.", "attachments": [], "deleted": None,
        "from": "Ana", "time": "2026-07-14T10:00:00Z", "edited_time": "2026-07-14T10:05:00Z",
        "reply_to_id": "msg-0", "conversation_id": "conv-1", "conversation_name": "team_alpha",
    }),
])
def test_declaring_the_edit_time_displayed_persists_exactly_what_the_earlier_version_did(
    schema_name, earlier, current, record,
) -> None:
    def persisted(version):
        content = json.dumps({**record, "representation": f"{schema_name}:{version}"}, sort_keys=True)
        profile = canonical_record_profile(schema_name, version)
        assert representation_contract_for_profile(profile) is not None
        index = build_revision_fragment_index(SourceObservationRevision(
            id="rev", observation_id="obs", semantic_hash="hash", content=content, evidence_profile=profile,
        ))
        assert index.complete and index.fragments
        return [
            (f.anchor, f.fragment_type, f.primary_eligible, f.raw_content_sha256, f.presentation_text,
             f.presentation_sha256, f.content_value, f.interpretation_origins, f.text_view)
            for f in index.fragments
        ]

    assert persisted(current) == persisted(earlier)


