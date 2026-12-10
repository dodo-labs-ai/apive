"""A document reads in its type's order, under the headings a reader sees."""

from __future__ import annotations

from apive.retrieval.documents import document_order, document_window, reader_headings
from apive.storage.adapters.protocols import DocumentPassage, PassageRecord


def _passage(identifier: str, kind: str, time: str | None, *, ordinal: int = 0, headings=(), key: str = "") -> DocumentPassage:
    return DocumentPassage(
        record=PassageRecord(
            id=identifier, source_id="src-1", source_unit_id="unit-1", observation_id=f"obs-{key or identifier}",
            observation_revision_id="rev-1", ordinal=ordinal, title="", heading_path=tuple(headings),
            body=f"Body {identifier}.", document_time=time, visibility="workspace", owner_user_id=None,
            project_key="PAYR",
        ),
        observation_type=kind,
        provider_key=key or identifier,
    )


def test_an_issue_reads_as_the_issue_then_its_comments_then_its_changes() -> None:
    passages = [
        _passage("change", "changelog", "2026-01-01T00:00:00Z"),
        _passage("comment-late", "comment", "2026-03-01T00:00:00+02:00"),
        _passage("comment-early", "comment", "2026-02-28T21:00:00Z"),
        _passage("core-2", "issue_core", "2026-04-01T00:00:00Z", ordinal=1, key="core"),
        _passage("core-1", "issue_core", "2026-04-01T00:00:00Z", ordinal=0, key="core"),
    ]

    assert [passage.record.id for passage in document_order("jira", passages)] == [
        "core-1", "core-2", "comment-early", "comment-late", "change",
    ]


def test_a_records_framing_is_no_heading_and_a_sender_is() -> None:
    assert reader_headings("jira", "PAYR-1: Close payroll", (
        "Issue: PAYR-1", "Comment author: Sam", "Comment created: 2026-01-01", "Plan",
    )) == ("Plan",)
    assert reader_headings("teams", "Payroll chat", (
        "Reported sender: Sam", "Message created: 2026-01-01", "Conversation: Payroll chat",
    )) == ("Sam",)
    assert reader_headings("notion", "Guide", ("Payroll", "Issue: PAYR-1")) == ("Payroll", "Issue: PAYR-1")


def test_a_window_around_a_passage_stays_inside_the_document() -> None:
    passages = [_passage(str(index), "page_body", None, ordinal=index, key="body") for index in range(10)]

    def around(identifier: str) -> tuple[str, int | None]:
        window = document_window("notion", "Guide", passages, limit=4, around=identifier)
        return window.text, window.next_offset

    def bodies(*indexes: int) -> str:
        return "\n\n".join(f"Body {index}." for index in indexes)

    assert around("0") == (bodies(0, 1, 2, 3), 4)
    assert around("5") == (bodies(3, 4, 5, 6), 7)
    assert around("9") == (bodies(6, 7, 8, 9), None)


def test_a_heading_is_written_once_for_the_passages_under_it() -> None:
    passages = [
        _passage("a", "page_body", None, ordinal=0, key="body", headings=("Payroll",)),
        _passage("b", "page_body", None, ordinal=1, key="body", headings=("Payroll",)),
        _passage("c", "page_body", None, ordinal=2, key="body", headings=("Payroll", "Closing")),
    ]

    assert document_window("notion", "Guide", passages).text == (
        "# Payroll\n\nBody a.\n\nBody b.\n\n## Closing\n\nBody c."
    )
    assert document_window("notion", "Guide", passages, offset=9).text == ""
