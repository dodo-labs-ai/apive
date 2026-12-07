"""Context Evidence is the Observation the Primary answers, shown as a reader sees it."""
from __future__ import annotations
from apive.source_structure.evidence_fragments import observation_presentation
from tests.source_adapters.test_confluence_native_evidence import (
    projection as confluence_projection,
)
REPLY, REPLIED_TO, FOLLOWER, FOLLOWED = "msg-2", "msg-1", "msg-3", "msg-2"


def test_a_record_without_declared_framing_reads_as_its_entries() -> None:
    page = confluence_projection("<p>Only after cutoff and approval.</p>").observation_revisions[0]

    assert observation_presentation(page) == "Only after cutoff and approval."




