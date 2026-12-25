"""What each agent tool sends and the exact fields it answers with, at the proxy's own boundary."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
from typing import Any
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError

import pytest

from apive.client import plugin_mcp_proxy as proxy
from apive.client import tool_client
from apive.client.api_target import build_target

ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "https://apive.example.com"


class Response(io.BytesIO):
    def __init__(self, body: bytes, headers: dict[str, str]) -> None:
        super().__init__(body)
        self.headers = headers


class Server:
    """Answers the proxy's requests in order and keeps what it was asked."""

    def __init__(self) -> None:
        self.answers: list[Any] = []
        self.requests: list[dict[str, Any]] = []

    def answer(self, *answers: Any) -> None:
        self.answers.extend(answers)

    def refuse(self, status: int, body: dict[str, Any]) -> None:
        self.answers.append(
            lambda: HTTPError(ORIGIN, status, "refused", hdrs=None, fp=io.BytesIO(json.dumps(body).encode()))
        )

    def open(self, request: Any, timeout: float) -> Response:
        self.requests.append({
            "method": request.get_method(),
            "path": request.full_url.removeprefix(ORIGIN),
            "body": json.loads(request.data) if request.data else None,
            "tool": request.get_header("X-apive-tool"),
        })
        answer = self.answers.pop(0)
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, Response):
            return answer
        return Response(json.dumps(answer).encode(), {"content-type": "application/json"})


@pytest.fixture
def server(monkeypatch, tmp_path) -> Server:
    fake = Server()
    monkeypatch.setenv("APIVE_API_URL", ORIGIN)
    monkeypatch.setenv("APIVE_EDITION", "cloud")
    monkeypatch.setenv("APIVE_API_TOKEN", "token")
    monkeypatch.delenv("APIVE_WORKSPACE_ID", raising=False)
    monkeypatch.setenv("APIVE_WORKSPACE_BINDINGS_FILE", str(tmp_path / "bindings.json"))
    monkeypatch.setenv("APIVE_ARTIFACT_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(proxy, "_active_repo_identifier", lambda: None)
    monkeypatch.setattr(proxy, "build_opener", lambda *_handlers: fake)
    monkeypatch.setattr(tool_client, "build_opener", lambda *_handlers: fake)
    return fake


def stored_object(body: bytes, content_type: str, filename: str, **headers: str) -> Response:
    return Response(body, {
        "Content-Type": content_type,
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Length": str(len(body)),
        "X-Content-SHA256": hashlib.sha256(body).hexdigest(),
        **headers,
    })


def memory_row(memory_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "memory_id": memory_id,
        "memory_type": "fact",
        "summary": "Payroll closes on the 20th.",
        "relevance_score": 0.42,
        "freshness": "current",
        "status": "active",
        "relation_notice": None,
        "relations": [],
        "content_hash": "hash",
        **fields,
    }


def passage_row(channel: str, *memories: dict[str, Any], **passage: Any) -> dict[str, Any]:
    return {
        "kind": "passage",
        "passage": {
            "id": "p1",
            "reference": "psg_p1",
            "source_id": "src-wiki",
            "document_title": "Payroll calendar",
            "url": "https://wiki.example.com/pages/7",
            "section": ["Payroll", "Closing"],
            "title": "Confluence page\nTitle: Payroll calendar",
            "heading_path": ["Payroll", "Closing"],
            "text": "Payroll closes on the 20th of each month.",
            "document_time": "2026-11-28T10:12:00.123+01:00",
            **passage,
        },
        "memories": list(memories),
        "score": 0.047,
        "contributions": [{"channel": channel, "rank": 1}],
    }


PASSAGE_CARD = {
    "kind": "passage",
    "id": "psg_p1",
    "title": "Payroll calendar",
    "section": "Payroll > Closing",
    "text": "Payroll closes on the 20th of each month.",
    "document_time": "2026-11-28T09:12:00Z",
    "url": "https://wiki.example.com/pages/7",
    "source_id": "src-wiki",
}


# --- search ---------------------------------------------------------------


def test_a_passage_card_lists_the_attachments_its_text_names(server) -> None:
    named = [{"id": "rev_r1", "name": "diagram.png"}]
    server.answer({"results": [passage_row("passage_bm25", attachments=named), passage_row("passage_bm25", attachments=[])]})

    with_attachment, without = proxy._call_tool("search", {"query": "payroll closing"})["results"]

    assert with_attachment == {**PASSAGE_CARD, "attachments": named}
    assert without == PASSAGE_CARD


def test_search_sends_its_arguments_and_answers_with_cards_and_their_sources(server) -> None:
    server.answer({
        "results": [
            passage_row("passage_bm25", memory_row("mem-1")),
            {**memory_row("mem-9"), "kind": "memory", "score": 0.04, "contributions": []},
        ],
        "sources": [{"source_id": "src-wiki", "name": "Team wiki", "type": "confluence"}],
        "retrieval_intent": {"resolved_intent": "known_item", "intent_source": "deterministic"},
        "total_candidates": 61,
        "limit": 2,
        "offset": 4,
        "has_more": True,
    })

    result = proxy._call_tool("search", {
        "query": "payroll closing",
        "source_ids": ["src-wiki", " src-wiki "],
        "time_range": {"start_date": "2026-06-19"},
        "limit": 2,
        "offset": 4,
    })

    assert server.requests == [{
        "method": "POST",
        "path": "/api/v1/memories/search",
        "tool": "search",
        "body": {
            "query": "payroll closing",
            "source_filter": {"source_ids": ["src-wiki"]},
            "time_range": {"start_date": "2026-06-19"},
            "top_k": 2,
            "offset": 4,
            "include_private": True,
            "include_superseded": False,
        },
    }]
    assert result == {
        "results": [
            PASSAGE_CARD,
            {
                "kind": "memory",
                "memory_id": "mem-9",
                "memory_type": "fact",
                "summary": "Payroll closes on the 20th.",
            },
        ],
        "sources": [{"source_id": "src-wiki", "name": "Team wiki", "type": "confluence"}],
        "next_offset": 6,
    }


def test_a_passage_shows_a_memory_that_explains_it_or_changes_how_to_weigh_it(server) -> None:
    outdated = memory_row("mem-2", freshness="outdated", relation_notice="Updated by mem-3.")
    server.answer({"results": [
        passage_row("passage_bm25", memory_row("mem-1"), outdated),
        passage_row("vector", memory_row("mem-1"), outdated),
    ]})

    found_itself, found_by_memory = proxy._call_tool("search", {"query": "payroll"})["results"]

    notice = {"freshness": "outdated", "relation_notice": "Updated by mem-3."}
    assert found_itself["memories"] == [{"memory_id": "mem-2", **notice}]
    assert found_by_memory["memories"] == [
        {"memory_id": "mem-1", "summary": "Payroll closes on the 20th."},
        {"memory_id": "mem-2", "summary": "Payroll closes on the 20th.", **notice},
    ]


def test_search_leaves_out_what_a_passage_does_not_have(server) -> None:
    server.answer({
        "results": [passage_row("passage_bm25", url=None, section=[], document_time=None)],
        "has_more": False,
    })

    result = proxy._call_tool("search", {"query": "payroll"})

    absent = {"url", "section", "document_time"}
    assert result == {
        "results": [{key: value for key, value in PASSAGE_CARD.items() if key not in absent}],
    }


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({}, "query is required"),
        ({"source_ids": ["src-1"]}, "query is required"),
        ({"query": "q", "top_k": 5}, "Unsupported search parameter(s): top_k"),
        ({"query": "q", "source_filter": {}, "status": "x"}, "Unsupported search parameter(s): source_filter, status"),
        ({"query": "q", "active_repo_identifier": "r"}, "Unsupported search parameter(s): active_repo_identifier"),
        ({"query": "q", "source_ids": []}, "source_ids must be a non-empty array of source IDs from list_sources"),
        ({"query": "q", "limit": 51}, "limit must be an integer from 1 to 50"),
        ({"query": "q", "limit": True}, "limit must be an integer from 1 to 50"),
        ({"query": "q", "offset": -1}, "offset must be an integer of at least 0"),
        ({"query": "q", "offset": "10"}, "offset must be an integer of at least 0"),
        ({"query": "q", "intent": "known_item"}, "Unsupported search parameter(s): intent"),
        ({"query": "q", "memories_only": True}, "Unsupported search parameter(s): memories_only"),
        ({"query": "q", "entities": ["payroll"]}, "Unsupported search parameter(s): entities"),
        (
            {"query": "q", "time_range": {"date_type": "memory_updated_at", "start_date": "2026-06-19"}},
            "Unsupported time_range parameter(s): date_type",
        ),
    ],
)
def test_search_names_the_wrong_argument_without_a_request(server, arguments, error) -> None:
    assert proxy._call_tool("search", arguments) == {
        "error": error, "next_step": "Correct the arguments and call search again.",
    }
    assert server.requests == []


# --- search_memories ------------------------------------------------------


def test_search_memories_ranks_memories_alone_and_answers_with_their_cards(server) -> None:
    server.answer({
        "results": [{**memory_row("mem-9", freshness="outdated"), "kind": "memory", "score": 0.04, "contributions": []}],
        "sources": [],
        "limit": 1,
        "offset": 0,
        "has_more": True,
    })

    result = proxy._call_tool("search_memories", {
        "query": "payroll closing", "memory_types": ["fact", "decision", "fact"], "limit": 1,
    })

    assert server.requests == [{
        "method": "POST",
        "path": "/api/v1/memories/search",
        "tool": "search_memories",
        "body": {
            "query": "payroll closing",
            "memories_only": True,
            "memory_types": ["fact", "decision"],
            "top_k": 1,
            "offset": 0,
            "include_private": True,
            "include_superseded": False,
        },
    }]
    assert result == {
        "results": [{
            "kind": "memory",
            "memory_id": "mem-9",
            "memory_type": "fact",
            "summary": "Payroll closes on the 20th.",
            "freshness": "outdated",
        }],
        "next_offset": 1,
    }


def test_a_relation_to_a_memory_on_the_same_page_names_it_without_its_text(server) -> None:
    reference = {"label": "equivalent", "role": "peer", "decided_by": "classifier",
                 "counterpart": {"memory_id": "mem-2", "summary": None, "content_hash": "h2", "sources": []}}
    server.answer({
        "results": [
            {**memory_row("mem-1"), "kind": "memory", "score": 0.5, "contributions": [], "relations": [reference]},
            {**memory_row("mem-2"), "kind": "memory", "score": 0.4, "contributions": []},
        ],
        "sources": [], "limit": 2, "offset": 0, "has_more": False,
    })

    result = proxy._call_tool("search_memories", {"query": "payroll closing", "limit": 2})

    assert result["results"][0]["relations"] == [{
        "label": "equivalent", "role": "peer", "decided_by": "classifier",
        "counterpart": {"memory_id": "mem-2", "content_hash": "h2"},
    }]


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({}, "query is required"),
        ({"query": "q", "source_ids": ["src-1"]}, "Unsupported search_memories parameter(s): source_ids"),
        ({"query": "q", "memory_types": []}, "memory_types must contain fact, decision, convention, or procedure"),
        ({"query": "q", "memory_types": [{}]}, "memory_types must contain fact, decision, convention, or procedure"),
    ],
)
def test_search_memories_names_the_wrong_argument_without_a_request(server, arguments, error) -> None:
    assert proxy._call_tool("search_memories", arguments) == {
        "error": error, "next_step": "Correct the arguments and call search_memories again.",
    }
    assert server.requests == []


# --- read_document --------------------------------------------------------

DOCUMENT = {
    "id": "doc_unit-1",
    "title": "Payroll calendar",
    "url": "https://wiki.example.com/pages/7",
    "document_time": "2026-11-28T09:12:00.5Z",
    "source_id": "src-wiki",
    "text": "# Payroll\n\n薪资每月发放。",
    "next_offset": None,
    "resource_url": "/api/v1/source-units/unit-1/content",
}
READ = {
    "id": "doc_unit-1",
    "title": "Payroll calendar",
    "url": "https://wiki.example.com/pages/7",
    "document_time": "2026-11-28T09:12:00Z",
    "source_id": "src-wiki",
}


@pytest.fixture(params=["proxy", "client"])
def read(request, server):
    """``read_document`` through the MCP proxy and through the client the CLI uses."""
    if request.param == "proxy":
        return lambda **args: proxy._call_tool("read_document", {**args, "workspace_id": "team_alpha"})
    client = tool_client.ToolClient(
        target=build_target(origin=ORIGIN, edition="cloud"), api_token="token", workspace_id="team_alpha",
    )
    return client.read_document


@pytest.mark.parametrize(
    ("arguments", "path", "body"),
    [
        ({"id": "psg_p1"}, "/documents/read", {"id": "psg_p1", "limit": 40}),
        ({"url": "https://wiki.example.com/pages/7"}, "/documents/read",
         {"url": "https://wiki.example.com/pages/7", "limit": 40}),
        ({"id": "doc_unit-1", "offset": 0, "limit": 5}, "/documents/read",
         {"id": "doc_unit-1", "limit": 5, "offset": 0}),
        ({"id": "evd_mem-1:eu-1"}, "/memories/evidence/read", {"id": "evd_mem-1:eu-1", "limit": 40}),
    ],
)
def test_read_document_reads_a_window_of_the_stored_text(server, read, arguments, path, body) -> None:
    server.answer({**DOCUMENT, "next_offset": 40})

    assert read(**arguments) == {**READ, "text": DOCUMENT["text"], "next_offset": 40}
    [request] = server.requests
    assert (request["path"], request["body"]) == (f"/api/v1{path}?workspace_id=team_alpha", body)


def test_read_document_leaves_out_next_offset_at_the_end(server, read) -> None:
    server.answer(DOCUMENT)

    assert read(id="doc_unit-1") == {**READ, "text": DOCUMENT["text"]}


def test_read_document_lists_the_attachments_its_text_names(server, read) -> None:
    server.answer({**DOCUMENT, "attachments": [{"id": "rev_r1", "name": "diagram.png"}]})

    assert read(id="doc_unit-1") == {
        **READ, "text": DOCUMENT["text"], "attachments": [{"id": "rev_r1", "name": "diagram.png"}],
    }


def test_read_document_reads_the_stored_text_of_a_document_without_passages(server, read) -> None:
    stored = {**DOCUMENT, "text": None}
    server.answer(stored, stored_object(b"a,b\n1,2\n", "text/csv", "t.csv"))
    server.answer(stored, stored_object(b"\x89PNG", "image/png", "d.png"))

    assert read(id="doc_unit-1") == {**READ, "text": "a,b\n1,2\n"}
    assert read(id="doc_unit-1") == {
        "error": "no text is stored for this document",
        "next_step": "Call search again and use the id of a new result.",
    }


def test_read_document_of_a_document_without_text_lists_its_attachments(server, read) -> None:
    held = {**DOCUMENT, "text": None, "attachments": [{"id": "rev_r1", "name": "diagram.png"}]}
    server.answer(held, stored_object(b"\x89PNG", "image/png", "diagram.png"))

    assert read(id="doc_unit-1") == {**READ, "attachments": [{"id": "rev_r1", "name": "diagram.png"}]}


def test_read_document_sends_an_attachment_id_to_get_attachment(server, read) -> None:
    server.refuse(400, {"detail": "the id names an attachment"})

    assert read(id="rev_r1") == {
        "error": "the id names an attachment", "next_step": "Call get_attachment with this id.",
    }


def test_read_document_refuses_text_whose_hash_is_wrong(server, read) -> None:
    server.answer(Response(json.dumps(DOCUMENT).encode(), {"X-Content-SHA256": "0" * 64}))

    assert "SHA-256" in read(id="doc_unit-1")["error"]


@pytest.mark.parametrize(
    ("arguments", "status", "body", "error", "next_tool"),
    [
        (
            {"url": "https://wiki.example.com/x"}, 404, {"error": "not indexed or not readable", "status_code": 404},
            "not indexed or not readable", "Call search with the page's title",
        ),
        ({"id": "psg_old"}, 410, {"detail": "the document changed"}, "the document changed", "Call search again"),
        ({"id": "evd_m:e"}, 410, {"detail": "the document changed"}, "the document changed", "Call search again"),
        (
            {"id": "psg_1"}, 404, {"code": "workspace_not_found_or_inaccessible", "detail": "Workspace not found."},
            "Workspace not found.", "Call list_workspaces",
        ),
    ],
)
def test_read_document_says_what_to_do_when_nothing_answers(
    server, read, arguments, status, body, error, next_tool
) -> None:
    server.refuse(status, body)

    result = read(**arguments)

    assert (set(result), result["error"]) == ({"error", "next_step"}, error)
    assert result["next_step"].startswith(next_tool)


@pytest.mark.parametrize("arguments", [{}, {"id": "psg_1", "url": "https://wiki.example.com/x"}])
def test_read_document_takes_exactly_one_of_id_and_url(server, read, arguments) -> None:
    assert read(**arguments)["error"] == "give exactly one of id and url"
    assert server.requests == []


# --- get_attachment -------------------------------------------------------

ATTACHMENT = {
    "id": "rev_r1",
    "name": "diagram.png",
    "title": "Payroll calendar",
    "url": "https://wiki.example.com/pages/7",
    "source_id": "src-wiki",
    "resource_url": "/api/v1/source-artifacts/r1",
}
OPENED = {key: value for key, value in ATTACHMENT.items() if key != "resource_url"}


@pytest.fixture(params=["proxy", "client"])
def attachment(request, server):
    """``get_attachment`` through the MCP proxy and through the client the CLI uses."""
    if request.param == "proxy":
        return lambda **args: proxy._call_tool("get_attachment", {**args, "workspace_id": "team_alpha"})
    client = tool_client.ToolClient(
        target=build_target(origin=ORIGIN, edition="cloud"), api_token="token", workspace_id="team_alpha",
    )
    return client.get_attachment


def test_get_attachment_returns_an_image_as_native_content(server) -> None:
    server.answer(ATTACHMENT, stored_object(b"\x89PNG", "image/png", "diagram.png"))

    response = proxy._tool_call_response(7, "get_attachment", {"id": "rev_r1"})

    text, image = response["result"]["content"]
    assert json.loads(text["text"]) == {**OPENED, "content_type": "image/png"}
    assert image == {"type": "image", "data": base64.b64encode(b"\x89PNG").decode(), "mimeType": "image/png"}
    assert server.requests[0]["body"] == {"id": "rev_r1"}
    assert server.requests[0]["path"].startswith("/api/v1/attachments/read")
    # One call counts once: only the request to the API names the tool.
    assert [request["tool"] for request in server.requests] == ["get_attachment", None]


def test_get_attachment_saves_an_image_whose_length_the_server_does_not_state(server, tmp_path) -> None:
    server.answer(ATTACHMENT, Response(b"\x89PNG", {"Content-Type": "image/png"}))

    result = proxy._call_tool("get_attachment", {"id": "rev_r1"})

    assert Path(result["local_path"]).read_bytes() == b"\x89PNG"


def test_get_attachment_returns_no_image_that_is_not_what_the_server_stored(server) -> None:
    server.answer(
        ATTACHMENT, stored_object(b"\x89PNG", "image/png", "diagram.png", **{"X-Content-SHA256": "0" * 64}),
    )

    result = proxy._call_tool("get_attachment", {"id": "rev_r1"})

    assert "does not match" in result["error"] and "data" not in result


def test_get_attachment_saves_an_image_of_a_type_no_model_reads(server, attachment) -> None:
    server.answer({**ATTACHMENT, "name": "flow.svg"}, stored_object(b"<svg/>", "image/svg+xml", "flow.svg"))

    result = attachment(id="rev_r1")

    assert Path(result["local_path"]).read_bytes() == b"<svg/>" and "data" not in result


def test_get_attachment_saves_any_other_file_on_this_machine(server, attachment, tmp_path) -> None:
    body = b"%PDF-1.4\n"
    server.answer({**ATTACHMENT, "name": "plan.pdf"}, stored_object(body, "application/pdf", "plan.pdf"))

    result = attachment(id="rev_r1")

    saved = Path(result.pop("local_path"))
    assert result == {**OPENED, "name": "plan.pdf"}
    assert (saved.parent, saved.suffix, saved.read_bytes()) == (tmp_path / "cache", ".pdf", body)
    assert server.requests[1]["path"] == "/api/v1/source-artifacts/r1?workspace_id=team_alpha"


def test_the_command_line_client_saves_an_image_too(server, tmp_path) -> None:
    server.answer(ATTACHMENT, stored_object(b"\x89PNG", "image/png", "diagram.png"))
    client = tool_client.ToolClient(
        target=build_target(origin=ORIGIN, edition="cloud"), api_token="token", workspace_id="team_alpha",
    )

    result = client.get_attachment(id="rev_r1")

    assert Path(result["local_path"]).read_bytes() == b"\x89PNG"
    assert "data" not in result


def test_get_attachment_saves_an_image_too_large_to_return(server, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(proxy, "INLINE_MAX_BYTES", 3)
    server.answer(ATTACHMENT, stored_object(b"\x89PNG", "image/png", "diagram.png"))

    result = proxy._call_tool("get_attachment", {"id": "rev_r1"})

    assert Path(result["local_path"]).read_bytes() == b"\x89PNG"


@pytest.mark.parametrize(
    "headers", [{"Content-Length": "999"}, {"X-Content-SHA256": "0" * 64}], ids=["truncated", "altered"],
)
def test_get_attachment_keeps_no_file_that_is_not_what_the_server_stored(server, attachment, tmp_path, headers) -> None:
    server.answer(
        {**ATTACHMENT, "name": "plan.pdf"}, stored_object(b"body", "application/pdf", "plan.pdf", **headers),
    )

    assert "does not match" in attachment(id="rev_r1")["error"]
    assert list((tmp_path / "cache").iterdir()) == []


@pytest.mark.parametrize(
    "resource_url",
    [
        None,
        "https://other.example.test/api/v1/source-artifacts/r1",
        "//other.example.test/api/v1/x",
        "/api/v1/source-artifacts/%2e%2e",
        "/api/v1/source-artifacts/r1%2fother",
        "/api/v1/source-artifacts/r1?workspace_id=other",
        "/api/v1/source-artifacts/r1#x",
    ],
)
def test_get_attachment_opens_only_a_plain_path_of_this_server(server, attachment, resource_url) -> None:
    server.answer({**ATTACHMENT, "resource_url": resource_url})

    assert attachment(id="rev_r1")["error"] == "no file is stored for this attachment"
    assert len(server.requests) == 1


def test_get_attachment_says_what_to_do_when_the_attachment_changed(server, attachment) -> None:
    server.refuse(410, {"detail": "the document changed"})

    result = attachment(id="rev_old")

    assert result["error"] == "the attachment changed"
    assert result["next_step"].startswith("Call read_document or search again")


def test_get_attachment_needs_an_id(server, attachment) -> None:
    assert proxy._call_tool("get_attachment", {})["error"] == "id is required"
    assert server.requests == []


# --- Memories -------------------------------------------------------------


def test_list_memories_lists_without_a_window_and_follows_its_cursor(server) -> None:
    server.answer({
        "results": [memory_row("mem-1", matched_at="2026-07-25T02:00:00+02:00")],
        "total_candidates": 2,
        "has_more": True,
        "next_cursor": "next",
        "listing_watermark": "2026-07-31T04:00:00+00:00",
    })

    result = proxy._call_tool("list_memories", {"memory_types": ["fact"], "limit": 1})

    [request] = server.requests
    assert (request["path"], request["tool"]) == ("/api/v1/memories/recent", "list_memories")
    assert request["body"] == {"memory_types": ["fact"], "page_size": 1, "include_private": True}
    assert result == {
        "results": [{
            "memory_id": "mem-1",
            "memory_type": "fact",
            "summary": "Payroll closes on the 20th.",
            "matched_at": "2026-07-25T00:00:00Z",
        }],
        "total": 2,
        "next_cursor": "next",
    }


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"query": "updates"}, "Unsupported list_memories parameter(s): query"),
        (
            {"time_range": {"start_at": "2026-07-21T00:00:00", "end_at": "2026-07-28T00:00:00+08:00"}},
            "time_range.start_at must include an explicit UTC offset",
        ),
        ({"time_range": {"start_at": "2026-07-21T00:00:00Z"}}, "time_range.end_at is required"),
    ],
)
def test_list_memories_names_the_wrong_argument_without_a_request(server, arguments, error) -> None:
    assert proxy._call_tool("list_memories", arguments)["error"] == error
    assert server.requests == []


RELATION = {
    "label": "updates",
    "role": "older",
    "counterpart": {"memory_id": "mem-newer", "summary": "Payroll closes on the 25th.", "content_hash": "h2"},
}


def test_get_memory_answers_with_the_claim_its_relations_and_openable_evidence(server) -> None:
    server.answer({
        "id": "mem-1",
        "memory_type": "fact",
        "content": "Payroll closes on the 20th.",
        "content_hash": "h1",
        "visibility": "workspace",
        "owner_user_id": "user-1",
        "status": "active",
        "entity_refs": ["payroll"],
        "relation_notice": "Updated by mem-newer.",
        "relations": [RELATION],
        "dismissed_relations": [],
        "evidence": [{
            "kind": "evidence_unit",
            "evidence_unit_id": "eu-1",
            "reference": "evd_mem-1:eu-1",
            "source_id": "src-wiki",
            "source_type": "confluence",
            "current": False,
            "document": {
                "doc_id": "d1",
                "reference": "doc_unit-1",
                "title": "Payroll calendar",
                "source_url": "https://wiki.example.com/pages/7",
                "source_updated_at": "2026-07-02T03:50:32.9+00:00",
            },
            "items": [
                {"role": "primary", "kind": "text", "current": True, "excerpt": "A whole table.", "text": "The row."},
                {"role": "required", "kind": "artifact", "current": True,
                 "artifact": {"reference": "rev_r1", "filename": "diagram.png", "size_bytes": 3}},
            ],
        }],
    })

    assert proxy._call_tool("get_memory", {"memory_id": "mem-1"}) == {
        "id": "mem-1",
        "memory_type": "fact",
        "content": "Payroll closes on the 20th.",
        "content_hash": "h1",
        "relation_notice": "Updated by mem-newer.",
        "relations": [RELATION],
        "evidence": [{
            "id": "evd_mem-1:eu-1",
            "source_id": "src-wiki",
            "title": "Payroll calendar",
            "url": "https://wiki.example.com/pages/7",
            "document_time": "2026-07-02T03:50:32Z",
            "document_id": "doc_unit-1",
            "attachments": [{"id": "rev_r1", "name": "diagram.png"}],
            "current": False,
            "items": [{"role": "primary", "text": "The row."}, {"role": "required", "kind": "artifact"}],
        }],
    }


def test_a_changed_memory_is_its_id_outcome_and_next_hash(server) -> None:
    server.answer({"status": "review_created", "memory_id": "mem-1", "review_id": "rev-1", "content_hash": "h1"})

    assert proxy._call_tool("propose_memory_correction", {
        "memory_id": "mem-1",
        "replacement_content": "Payroll closes on the 25th.",
        "provenance": "The user said so.",
        "reason": "The date moved.",
        "expected_content_hash": "h1",
    }) == {"memory_id": "mem-1", "outcome": "review_created", "review_id": "rev-1", "content_hash": "h1"}
    assert server.requests[0]["tool"] == "propose_memory_correction"


def test_dismiss_and_restore_forward_to_the_relation_dismissal_route(server) -> None:
    server.answer({}, {})
    pair = {"memory_id": "mem-older", "counterpart_memory_id": "mem-newer"}
    decision = {
        "label": "updates",
        "expected_content_hash": "hash-older",
        "counterpart_expected_content_hash": "hash-newer",
        "note": "Different payroll areas.",
    }

    assert proxy._call_tool("dismiss_memory_relation", {**pair, **decision}) == {**pair, "outcome": "dismissed"}
    assert proxy._call_tool("restore_memory_relation", pair) == {**pair, "outcome": "restored"}

    path = "/api/v1/memories/mem-older/relations/mem-newer/dismissal"
    assert server.requests == [
        {"method": "POST", "path": path, "body": decision, "tool": "dismiss_memory_relation"},
        {"method": "DELETE", "path": path, "body": None, "tool": "restore_memory_relation"},
    ]


def test_dismiss_requires_both_content_hashes(server) -> None:
    result = proxy._call_tool(
        "dismiss_memory_relation",
        {"memory_id": "mem-older", "counterpart_memory_id": "mem-newer", "label": "updates"},
    )

    assert result["error"] == "expected_content_hash is required"


def test_review_tools_show_both_claims_and_resolve_with_the_fingerprint(server) -> None:
    review = {
        "id": "rev-1",
        "kind": "supersession",
        "status": "pending",
        "is_stale": False,
        "decision_fingerprint": "review-decision-v1:abc",
        "incumbent": {"id": "mem-1", "memory_type": "fact", "content": "On the 20th.", "status": "active",
                      "owner_user_id": "u", "evidence": []},
        "created_at": "2026-01-01",
    }
    shown = {
        "id": "rev-1",
        "kind": "supersession",
        "status": "pending",
        "decision_fingerprint": "review-decision-v1:abc",
        "incumbent": {"id": "mem-1", "memory_type": "fact", "content": "On the 20th.", "evidence": []},
    }
    server.answer({"data": [review], "total": 3}, review, {"status": "rejected"})

    listed = proxy._call_tool("list_memory_reviews", {"limit": 1, "offset": 1})
    assert listed == {"reviews": [shown], "total": 3, "next_offset": 2}
    assert proxy._call_tool("get_memory_review", {"review_id": "rev-1"}) == shown
    assert proxy._call_tool("resolve_memory_review", {
        "review_id": "rev-1",
        "decision": "reject",
        "expected_fingerprint": "review-decision-v1:abc",
        "note": "Not durable enough.",
    }) == {"review_id": "rev-1", "outcome": "rejected"}

    assert [(request["method"], request["path"]) for request in server.requests] == [
        ("GET", "/api/v1/memory-reviews?status=open&limit=1&offset=1"),
        ("GET", "/api/v1/memory-reviews/rev-1"),
        ("POST", "/api/v1/memory-reviews/rev-1/reject"),
    ]
    assert server.requests[2]["body"] == {
        "expected_fingerprint": "review-decision-v1:abc", "note": "Not durable enough.",
    }


# --- Workspaces, errors and the result text -------------------------------


def test_list_workspaces_names_the_organisation_only_when_there_are_several(server) -> None:
    alpha = {"workspace_id": "w1", "name": "Alpha", "org_id": "o1", "org_name": "Acme", "selectable": True}
    beta = {"workspace_id": "w2", "name": "Beta", "org_id": "o2", "org_name": "Other", "selectable": True}
    hidden = {"workspace_id": "w3", "name": "Closed", "org_id": "o3", "org_name": "Third", "selectable": False}
    server.answer({"workspaces": [alpha, hidden]}, {"workspaces": [alpha, beta]})

    assert proxy._call_tool("list_workspaces", {}) == {"workspaces": [{"workspace_id": "w1", "name": "Alpha"}]}
    assert proxy._call_tool("list_workspaces", {}) == {"workspaces": [
        {"workspace_id": "w1", "name": "Alpha", "org_name": "Acme"},
        {"workspace_id": "w2", "name": "Beta", "org_name": "Other"},
    ]}


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (
            409,
            {"code": "workspace_selection_required", "detail": "Select one.", "workspace_ids": ["w1", "w2"]},
            {
                "error": "workspace selection required",
                "workspace_ids": ["w1", "w2"],
                "next_step": "Ask the user which workspace to use, then call again with its workspace_id.",
            },
        ),
        (
            422,
            {"error": "unknown_or_unavailable_source_id", "status_code": 422},
            {
                "error": "unknown or unavailable source_ids",
                "next_step": "Call list_sources and pass its exact source_id values.",
            },
        ),
        (401, {"detail": "Invalid token"}, {
            "error": "Invalid token", "next_step": f"Check APIVE_API_TOKEN for Apive Cloud at {ORIGIN}.",
        }),
        (422, {"detail": [{"msg": "query is too long", "loc": ["body"]}]}, {"error": "query is too long"}),
        (409, {"detail": {"error": "reindex_in_progress", "message": "The index is being rebuilt."}}, {
            "error": "The index is being rebuilt.",
            "next_step": "Tell the user; call again once the vector index is rebuilt.",
        }),
        (404, {"detail": "Not Found"}, {
            "error": "this server does not support this call",
            "next_step": "Tell the user; calling again will not help.",
        }),
        (404, {"detail": "Memory not found"}, {"error": "Memory not found"}),
        (500, {}, {"error": "Apive answered HTTP 500"}),
    ],
)
def test_a_refused_call_has_one_shape(server, status, body, expected) -> None:
    server.refuse(status, body)

    assert proxy._call_tool("search", {"query": "payroll"}) == expected


def test_a_server_or_binding_that_cannot_be_used_is_no_wrong_argument(server, monkeypatch, tmp_path) -> None:
    (tmp_path / "bindings.json").write_text("not json")
    unbound = proxy._call_tool("search", {"query": "payroll"})
    monkeypatch.setenv("APIVE_EDITION", "unknown")
    misconfigured = proxy._call_tool("search", {"query": "payroll"})

    assert unbound["next_step"].startswith("Ask the user to check which Apive workspace")
    assert misconfigured["next_step"].startswith("Ask the user to check that the Apive server")
    assert server.requests == []


@pytest.mark.parametrize("failure", [URLError("connection refused"), IncompleteRead(b"connection refused")])
def test_an_unreachable_server_is_an_error_the_agent_can_retry(server, failure) -> None:
    server.answer(failure)

    response = proxy._tool_call_response(1, "search", {"query": "payroll"})

    assert response["result"]["isError"] is True
    payload = json.loads(response["result"]["content"][0]["text"])
    assert set(payload) == {"error", "next_step"}
    assert payload["error"].startswith("Apive did not answer")


def test_result_text_is_compact_and_keeps_every_script_readable() -> None:
    text = proxy._tool_result({"content": "缓存写入有额外费用", "n": [1, 2]})["content"][0]["text"]

    assert text == '{"content":"缓存写入有额外费用","n":[1,2]}'


def test_packaged_mcp_proxies_match_the_canonical_source() -> None:
    canonical = (ROOT / "src" / "apive" / "client" / "plugin_mcp_proxy.py").read_text()

    for client in ("codex", "claude-code"):
        packaged = ROOT / "integrations" / client / "apive-memory" / "scripts" / "apive_mcp.py"
        assert packaged.read_text() == canonical
