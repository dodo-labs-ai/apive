"""A document reads in its type's order, under the headings a reader sees."""

from __future__ import annotations

from apive.retrieval import documents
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


def test_a_record_edited_later_keeps_its_place() -> None:
    question = _passage("question", "message", "2026-01-01T10:30:00Z", headings=(
        "Reported sender: Ann", "Message created: 2026-01-01T10:00:00Z", "Message edited: 2026-01-01T10:30:00Z",
    ))
    answer = _passage("answer", "message", "2026-01-01T10:05:00Z", headings=(
        "Reported sender: Bob", "Message created: 2026-01-01T10:05:00Z",
    ))

    assert document_order("teams", [answer, question]) == [question, answer]


def test_each_record_reads_under_its_author_and_time() -> None:
    def comment(identifier: str, author: str, created: str) -> DocumentPassage:
        return _passage(identifier, "comment", created, headings=(
            "Issue: PAYR-1", f"Comment author: {author}", f"Comment created: {created}",
        ))

    passages = [
        _passage("core", "issue_core", "2026-04-01T00:00:00Z", headings=("Issue: PAYR-1", "Description")),
        comment("c1", "Ann", "2026-01-01T10:00:00.000+0200"),
        comment("c2", "Ann", "2026-01-02T10:00:00.000+0000"),
        # Comments stored before their author was recorded with them, or with the provider's author object.
        _passage("c3", "comment", "2026-01-03T10:00:00Z", headings=("Plan",)),
        comment("c4", '{"displayName":"Bob","key":"b1"}', "2026-01-04T10:00:00.000+0000"),
    ]

    assert document_window("jira", "PAYR-1: Close payroll", passages).text == (
        "# Description\n\nBody core.\n\n"
        "# Comment by Ann (2026-01-01 08:00 UTC)\n\nBody c1.\n\n"
        "# Comment by Ann (2026-01-02 10:00 UTC)\n\nBody c2.\n\n"
        "# Comment\n\n## Plan\n\nBody c3.\n\n"
        "# Comment by Bob (2026-01-04 10:00 UTC)\n\nBody c4."
    )


def test_a_records_framing_is_no_heading_and_its_author_is() -> None:
    assert reader_headings("jira", "PAYR-1: Close payroll", (
        "Issue: PAYR-1", "Comment author: Sam", "Comment created: 2026-01-01", "Plan",
    )) == ("Comment by Sam", "Plan")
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


def test_a_window_holds_no_more_than_an_agent_takes_in(monkeypatch) -> None:
    monkeypatch.setattr(documents, "MAX_DOCUMENT_TOKENS", 8)
    monkeypatch.setattr(documents, "count_tokens", lambda body: 20 if body == "Body 4." else 2)
    passages = [_passage(str(index), "page_body", None, ordinal=index, key="body") for index in range(7)]

    def window(**place) -> tuple[list[str], int | None]:
        found = document_window("notion", "Guide", passages, limit=6, **place)
        return [block.removeprefix("Body ").removesuffix(".") for block in found.text.split("\n\n")], found.next_offset

    assert window() == (["0", "1", "2", "3"], 4)
    # A passage larger than the whole window is shown alone, so reading on never stops at it.
    assert window(offset=4) == (["4"], 5)
    assert window(offset=5) == (["5", "6"], None)
    assert window(around="3") == (["1", "2", "3"], 4)
    assert window(around="4") == (["4"], 5)
    assert window(around="6") == (["5", "6"], None)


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
