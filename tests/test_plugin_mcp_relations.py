from __future__ import annotations

import json
from pathlib import Path

from apive.client import plugin_mcp_proxy as proxy
from apive.client.plugin_mcp_proxy import _compact_memory_response, _compact_search_result

ROOT = Path(__file__).resolve().parents[1]


def _relation() -> dict[str, object]:
    return {
        "label": "updates",
        "role": "older",
        "counterpart": {
            "memory_id": "mem-newer",
            "summary": "Payroll closes on the 25th.",
            "content_hash": "hash-newer",
            "sources": [{"source_id": "src-jira", "source_type": "jira", "name": "Payroll Jira"}],
            "evidence_time": "2026-08-01",
        },
        "decided_by": "classifier",
    }


def test_search_compaction_keeps_relations_and_notice() -> None:
    result = _compact_search_result(
        {
            "kind": "memory",
            "memory_id": "mem-older",
            "summary": "Payroll closes on the 20th.",
            "freshness": "outdated",
            "relation_notice": "Updated by the newer Memory mem-newer from Payroll Jira (recorded 2026-08-01).",
            "relations": [_relation()],
            "corroborated_by": 2,
        }
    )

    assert result == {
        "kind": "memory",
        "memory_id": "mem-older",
        "summary": "Payroll closes on the 20th.",
        "freshness": "outdated",
        "relation_notice": "Updated by the newer Memory mem-newer from Payroll Jira (recorded 2026-08-01).",
        "relations": [_relation()],
    }


def _memory_row(memory_id: str, **fields: object) -> dict[str, object]:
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
        "sources": [{"source_id": "src-wiki"}],
        **fields,
    }


def _contributions() -> list[dict[str, object]]:
    return [
        {"channel": "passage_bm25", "rank": 1, "channel_weight": 1.0, "multiplier": 1.0, "weighted_score": 0.047}
    ]


def test_search_compacts_a_memory_hit_to_todays_memory_card_with_its_kind() -> None:
    result = _compact_search_result(
        {"kind": "memory", **_memory_row("mem-1"), "score": 0.047, "contributions": _contributions()}
    )

    assert result == {
        "kind": "memory",
        "memory_id": "mem-1",
        "memory_type": "fact",
        "summary": "Payroll closes on the 20th.",
        "relevance_score": 0.42,
        "freshness": "current",
        "status": "active",
        "relation_notice": None,
        "relations": [],
    }


def test_search_compacts_a_passage_hit_to_its_text_and_memory_summaries() -> None:
    result = _compact_search_result(
        {
            "kind": "passage",
            "passage": {
                "id": "psg-1",
                "source_id": "src-wiki",
                "title": "Payroll calendar",
                "heading_path": ["Payroll", "Closing"],
                "text": "Payroll closes on the 20th of each month.",
                "document_time": "2026-11-28T09:12:00Z",
                "resource_url": "/api/v1/passages/psg-1/resource",
            },
            "memories": [
                _memory_row("mem-1"),
                _memory_row("mem-2", freshness="outdated", relation_notice="Updated by the newer Memory mem-3."),
            ],
            "score": 0.047,
            "contributions": _contributions(),
        }
    )

    assert result == {
        "kind": "passage",
        "title": "Payroll calendar",
        "heading_path": ["Payroll", "Closing"],
        "text": "Payroll closes on the 20th of each month.",
        "document_time": "2026-11-28T09:12:00Z",
        "resource_url": "/api/v1/passages/psg-1/resource",
        "memories": [
            {
                "memory_id": "mem-1",
                "summary": "Payroll closes on the 20th.",
                "freshness": "current",
                "relation_notice": None,
            },
            {
                "memory_id": "mem-2",
                "summary": "Payroll closes on the 20th.",
                "freshness": "outdated",
                "relation_notice": "Updated by the newer Memory mem-3.",
            },
        ],
    }


def test_search_response_keeps_item_order_across_hit_kinds() -> None:
    payload = {
        "results": [
            {
                "kind": "passage",
                "passage": {
                    "id": "psg-1",
                    "source_id": "src-wiki",
                    "title": "Payroll calendar",
                    "heading_path": [],
                    "text": "Payroll closes on the 20th.",
                    "document_time": None,
                },
                "memories": [],
                "score": 0.05,
                "contributions": [],
            },
            {"kind": "memory", **_memory_row("mem-9"), "score": 0.04, "contributions": []},
        ],
        "total_candidates": 2,
        "candidate_count_kind": "exact",
        "limit": 20,
        "offset": 0,
    }

    result = proxy._compact_search_response(payload)

    assert [row["kind"] for row in result["results"]] == ["passage", "memory"]
    assert all("score" not in row and "contributions" not in row for row in result["results"])
    assert result["has_more"] is False


def test_recent_memory_compaction_has_no_kind_or_relevance_score() -> None:
    result = proxy._compact_recent_memory_result({**_memory_row("mem-1"), "matched_at": "2026-11-28T09:12:00Z"})

    assert result == {
        "memory_id": "mem-1",
        "memory_type": "fact",
        "summary": "Payroll closes on the 20th.",
        "freshness": "current",
        "status": "active",
        "relation_notice": None,
        "relations": [],
        "matched_at": "2026-11-28T09:12:00Z",
    }


def test_memory_detail_compaction_keeps_relations_and_notice() -> None:
    result = _compact_memory_response(
        {
            "id": "mem-older",
            "content_hash": "hash-older",
            "relation_notice": "Updated by the newer Memory mem-newer.",
            "relations": [_relation()],
            "dismissed_relations": [_dismissed()],
        }
    )

    assert result["relations"] == [_relation()]
    assert result["relation_notice"] == "Updated by the newer Memory mem-newer."
    # An agent sees what restore_memory_relation would undo.
    assert result["dismissed_relations"] == [_dismissed()]


def _dismissed() -> dict[str, object]:
    return {
        "counterpart": {"memory_id": "mem-other", "summary": "Payroll closes on the 25th.", "content_hash": "h"},
        "labels": ["contradicts"],
        "dismissed_by": "reader@example.test",
        "dismissed_at": "2026-09-01T00:00:00+00:00",
        "note": None,
    }


def _capture_requests(monkeypatch, tmp_path) -> list[dict[str, object]]:
    captured: list[dict[str, object]] = []

    class FakeResponse:
        headers = {"content-type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _size=-1):
            return b"{}"

    class FakeOpener:
        def open(self, request, timeout):
            captured.append(
                {
                    "method": request.get_method(),
                    "url": request.full_url,
                    "body": json.loads(request.data.decode()) if request.data else None,
                }
            )
            return FakeResponse()

    # The edition is explicit so the proxy performs no capability discovery.
    monkeypatch.setenv("APIVE_EDITION", "cloud")
    monkeypatch.setenv("APIVE_WORKSPACE_BINDINGS_FILE", str(tmp_path / "bindings.json"))
    monkeypatch.setenv("APIVE_API_URL", "https://apive.example.com")
    monkeypatch.setenv("APIVE_API_TOKEN", "token-123")
    monkeypatch.setenv("APIVE_WORKSPACE_ID", "team_alpha")
    monkeypatch.setattr(proxy, "build_opener", lambda *_handlers: FakeOpener())
    return captured


def test_dismiss_and_restore_forward_to_the_relation_dismissal_route(monkeypatch, tmp_path) -> None:
    captured = _capture_requests(monkeypatch, tmp_path)

    proxy._call_tool(
        "dismiss_memory_relation",
        {
            "memory_id": "mem-older",
            "counterpart_memory_id": "mem-newer",
            "label": "updates",
            "expected_content_hash": "hash-older",
            "counterpart_expected_content_hash": "hash-newer",
            "note": "Different payroll areas.",
        },
    )
    proxy._call_tool("restore_memory_relation", {"memory_id": "mem-older", "counterpart_memory_id": "mem-newer"})

    route = "https://apive.example.com/api/v1/memories/mem-older/relations/mem-newer/dismissal"
    assert captured == [
        {
            "method": "POST",
            "url": route,
            "body": {
                "label": "updates",
                "expected_content_hash": "hash-older",
                "counterpart_expected_content_hash": "hash-newer",
                "note": "Different payroll areas.",
            },
        },
        {"method": "DELETE", "url": route, "body": None},
    ]


def test_dismiss_requires_both_content_hashes(monkeypatch) -> None:
    # The Memory tools answer only for a server with the Memory module.
    monkeypatch.setenv("APIVE_API_URL", "https://cloud.example.com")
    monkeypatch.setenv("APIVE_EDITION", "cloud")
    result = proxy._call_tool(
        "dismiss_memory_relation",
        {"memory_id": "mem-older", "counterpart_memory_id": "mem-newer", "label": "updates"},
    )

    assert result == {"error": "expected_content_hash is required"}


def test_packaged_mcp_proxies_match_the_canonical_source() -> None:
    canonical = (ROOT / "src" / "apive" / "client" / "plugin_mcp_proxy.py").read_text()

    for client in ("codex", "claude-code"):
        packaged = ROOT / "integrations" / client / "apive-memory" / "scripts" / "apive_mcp.py"
        assert packaged.read_text() == canonical
