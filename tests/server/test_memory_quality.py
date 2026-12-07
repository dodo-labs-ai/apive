"""Tests for pre-persistence memory quality filtering and provenance."""
from __future__ import annotations
from datetime import datetime, timezone
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from apive.models import SearchResult
from apive.retrieval.hits import MemoryHit
from apive.config import AppConfig
from apive.models import ContentItem, SourceUnitInput
from apive.storage.memory_records.extraction import RawMemory
from apive.retrieval.contracts import MemoryQuery
from apive.storage.database import Database
METADATA_CONTENT = (
    "The ACD document 'Payroll Processing V2 - Project Payroll' in PAY space was authored by "
    "Doe, Jane, has document status 'Approved', and was last modified on 2026-05-14."
)
METADATA_CONTEXT = "Author: Doe, Jane ... Document Status | Approved ... Last modified: 2026-05-14"
LINK_CONTENT = (
    "The ACD 'Payroll Processing V2 - Project Payroll' links to the Payroll Processing concept at: "
    "https://github.example/Payroll%20Processing.md"
)
LINK_CONTEXT = "Link to Concept | https://github.example/Payroll%20Processing.md"
OPEN_QUESTION_CONTENT = (
    "Synchronous checks executed at request time should be considered for full repetition in the "
    "asynchronous processing phase."
)
OPEN_QUESTION_CONTEXT = (
    "we should bear it in mind and discuss whether all the synchronous checks would be fully repeated"
)
ATTACHMENT_EVENT_CONTENT = (
    "In PAYR, Doe, Jane attached 'screenshot-8.png' "
    "(attachment ID 11786339) to the payroll run timeout ticket on 2026-06-25."
)
ATTACHMENT_EVENT_CONTEXT = (
    '{"field":"Attachment","fieldtype":"jira","from":null,"to":"11786339","toString":"screenshot-8.png"}'
)
OPERATIONAL_HISTORY_CONTENT = "In PAYR, the payroll timeout ticket due date changed from 2026-06-23 to 2026-06-17."
OPERATIONAL_HISTORY_CONTEXT = '{"field":"duedate","fieldtype":"jira","fromString":"2026-06-23","toString":"2026-06-17"}'
CONDITIONAL_RULE_CONTENT = (
    "If an employee's regular pay date is changed via a deviating payroll process and the employee is "
    "assigned to an on-demand AP group, the out-of-sequence validation should be repeated."
)
CONDITIONAL_RULE_CONTEXT = (
    "if the regular pay date ... has been changed via a deviating payroll process, the same validation "
    "should be repeated"
)
class FakeCollection:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete(self, ids):
        self.deleted.extend(ids)


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(str(tmp_path / "memory-quality.db"))
    await database.connect()
    yield database
    await database.close()


def _raw(content: str, context: str) -> RawMemory:
    return RawMemory(
        content=content,
        memory_type="fact",
        entity_refs=[],
        evidence_quote=context,
    )


def _config(tmp_path: Path) -> AppConfig:
    config = AppConfig(base_dir=tmp_path / "apive")
    config.sync.worker_enabled = False
    return config


def _ranked_search_page(results: list) -> dict:
    """A ranked search engine page, as ``SearchEngine.search`` returns it."""
    return {
        "query_analysis": {"detected_entities": [], "strategies_used": []},
        "retrieval_intent": {
            "requested_intent": None,
            "resolved_intent": "general_hybrid",
            "intent_source": "default",
            "fallback_reason": None,
        },
        "results": [MemoryHit(memory=result, score=result.relevance_score) for result in results],
        "total_candidates": len(results),
        "candidate_count_kind": "windowed",
        "ranking_window_size": len(results),
        "limit": len(results),
        "offset": 0,
        "has_more": False,
        "retrieval_time_ms": 1,
    }


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        (
            r"..\secret.pdf",
            "inline; filename=\"secret.pdf\"; filename*=UTF-8''secret.pdf",
        ),
        (
            "../secret.pdf",
            "inline; filename=\"secret.pdf\"; filename*=UTF-8''secret.pdf",
        ),
        (
            'bad\r\nX-Evil: yes".png',
            "inline; filename=\"badX-Evil_yes.png\"; filename*=UTF-8''badX-Evil%3A%20yes%22.png",
        ),
    ],
)
def test_artifact_content_disposition_rejects_path_and_header_injection(
    filename: str,
    expected: str,
) -> None:
    from apive.server.admin_api import _inline_content_disposition

    assert _inline_content_disposition(filename) == expected


@pytest.mark.asyncio
async def test_delete_source_is_idempotent_when_source_is_already_absent(
    db: Database,
    tmp_path: Path,
):
    from apive.server.admin_api import create_admin_app

    app = create_admin_app(db=db, config=_config(tmp_path))
    with TestClient(app) as client:
        response = client.delete("/api/v1/sources/src-already-deleted")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "ok": True,
        "deleted_source": "src-already-deleted",
        "already_deleted": True,
    }


@pytest.mark.asyncio
async def test_delete_source_restores_previous_status_when_delete_transaction_fails(
    db: Database,
    tmp_path: Path,
    monkeypatch,
):
    from apive.server import admin_api
    from apive.server.admin_api import create_admin_app

    async def no_module_hooks(*args, **kwargs):
        return ()

    monkeypatch.setattr(admin_api, "module_hooks", no_module_hooks)
    retire_source = db._retire_source_unlocked  # noqa: SLF001

    async def retire_then_fail(source_id: str):
        await retire_source(source_id)
        raise RuntimeError("delete transaction failed")

    monkeypatch.setattr(db, "_retire_source_unlocked", retire_then_fail)
    await db.upsert_source(
        "src-delete-rollback", "confluence", "Delete Rollback", "{}", access_policy="workspace", owner_user_id="dev"
    )
    await db.db.execute(
        "UPDATE sources SET status = 'paused' WHERE id = ?",
        ("src-delete-rollback",),
    )
    await db.db.commit()
    app = create_admin_app(db=db, config=_config(tmp_path))

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.delete("/api/v1/sources/src-delete-rollback")

    source = await db.get_source("src-delete-rollback")
    assert response.status_code == 500
    assert source is not None
    assert source["status"] == "paused"


def _confluence_stored_input(
    doc_id: str,
    *,
    normalized_content_uri: str | None,
    pdf_content_uri: str | None,
) -> SourceUnitInput:
    item = ContentItem(
        item_id=doc_id,
        title="Source Page",
        source_url=f"https://confluence.example/{doc_id}",
        last_modified=datetime.now(timezone.utc),
        version="1",
    )
    return SourceUnitInput(
        source_unit_id=f"unit-{doc_id}",
        unit_revision_id=f"unit-revision-{doc_id}",
        source_id="src-confluence",
        document_id=doc_id,
        item=item,
        raw_content_uri=None,
        raw_content_type="text/html",
        raw_content_sha256=None,
        normalized_content_uri=normalized_content_uri,
        normalized_content_hash="old-hash",
        pdf_content_uri=pdf_content_uri,
    )


def test_confluence_gene_declares_pdf_artifact_requirement() -> None:
    from apive.genes.confluence_gene import ConfluenceGene

    item = ContentItem(
        item_id="confluence-1",
        title="Source Page",
        source_url="https://confluence.example/1",
        last_modified=datetime.now(timezone.utc),
        version="1",
    )
    existing = _confluence_stored_input(
        "confluence-1",
        normalized_content_uri="/tmp/source.md",
        pdf_content_uri="/tmp/source.pdf",
    )

    assert ConfluenceGene.requires_pdf_artifact(
        object(),
        item=item,
        stored_input=None,
        existing_hash=None,
        new_hash="new-hash",
    )
    assert not ConfluenceGene.requires_pdf_artifact(
        object(),
        item=item,
        stored_input=existing,
        existing_hash="old-hash",
        new_hash="old-hash",
    )


@pytest.mark.asyncio
async def test_admin_memory_search_endpoint_uses_service_search_engine(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from apive.models import SearchResult
    from apive.server.admin_api import create_admin_app
    from apive.storage.adapters.context import AccessScope, LOCAL_DEV_USER_ID

    calls = []

    class FakeSearchEngine:
        async def search(self, **kwargs):
            calls.append(kwargs)
            return _ranked_search_page(
                [
                    SearchResult(
                        memory_id="mem-proxy-search",
                        memory_type="fact",
                        summary="Proxy search stays service-owned.",
                        relevance_score=1.0,
                    )
                ]
            )

    class FakeRuntimeProvider:
        async def build_search_engine(self, _db, _config, *, audit_logger=None):
            return FakeSearchEngine()

    app = create_admin_app(
        db=db,
        config=_config(tmp_path),
        runtime_provider=FakeRuntimeProvider(),
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/memories/search",
            json={"query": "proxy search", "top_k": 3},
        )

    assert response.status_code == 200
    payload = response.json()
    expected_scope = AccessScope(
        user_id=LOCAL_DEV_USER_ID,
        include_private=True,
        active_project=None,
        # The request omits active_project, so the project-aware default
        # falls back to flat workspace ranking.
        scope_mode="workspace",
    )
    assert calls == [
        {
            "query": "proxy search",
            "scope": expected_scope,
            "memory": MemoryQuery(),
            "time_range": None,
            "top_k": 3,
            "source_filter": None,
            "offset": 0,
        }
    ]
    assert payload["results"][0]["memory_id"] == "mem-proxy-search"
    assert "total_count" not in payload
    result = payload["results"][0]
    for field in ("source_doc_id", "source_doc_title", "source_url", "content_url", "pdf_url", "is_document_result"):
        assert field not in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "statuses"),
    [
        ({}, ("active",)),
        ({"include_superseded": True}, ("active", "superseded")),
        ({"status": "retired"}, ("retired",)),
    ],
)
async def test_the_search_route_names_memory_statuses_in_the_memory_query_not_the_scope(
    db: Database,
    tmp_path: Path,
    body: dict,
    statuses: tuple[str, ...],
):
    from apive.server.admin_api import create_admin_app
    from apive.storage.adapters.context import AccessScope

    calls = []

    class FakeSearchEngine:
        async def search(self, **kwargs):
            calls.append(kwargs)
            return _ranked_search_page([])

    class FakeRuntimeProvider:
        async def build_search_engine(self, _db, _config, *, audit_logger=None):
            return FakeSearchEngine()

    app = create_admin_app(db=db, config=_config(tmp_path), runtime_provider=FakeRuntimeProvider())
    with TestClient(app) as client:
        response = client.post("/api/v1/memories/search", json={"query": "approvers", **body})

    assert response.status_code == 200
    assert calls[0]["memory"].allowed_statuses == statuses
    assert type(calls[0]["scope"]) is AccessScope


@pytest.mark.asyncio
async def test_admin_memory_search_response_keeps_each_page_shape(db: Database, tmp_path: Path):
    from apive.server.admin_api import create_admin_app

    listing_page = {
        "query_analysis": {"detected_entities": [], "strategies_used": ["source_time_listing"]},
        "results": [
            MemoryHit(
                memory=SearchResult(
                    memory_id="mem-listed",
                    memory_type="procedure",
                    summary="Run cut-off after release.",
                    relevance_score=3.0,
                    corroborated_by=2,
                    last_observed_at="2026-09-22T09:14:00+00:00",
                    freshness="current",
                    status="active",
                    retrieval_evidence={"channels": ["source_time_listing"]},
                ),
                score=3.0,
            )
        ],
        "total_candidates": 1,
        "total_count": 1,
        "candidate_count_kind": "exact",
        "ranking_window_size": 1,
        "limit": 3,
        "offset": 0,
        "has_more": False,
        "retrieval_time_ms": 4,
    }

    class FakeSearchEngine:
        async def search(self, **kwargs):
            return listing_page

    class FakeRuntimeProvider:
        async def build_search_engine(self, _db, _config, *, audit_logger=None):
            return FakeSearchEngine()

    await db.upsert_source(
        "src-handbook", "confluence", "Payroll handbook", "{}", access_policy="workspace", owner_user_id="dev"
    )
    app = create_admin_app(db=db, config=_config(tmp_path), runtime_provider=FakeRuntimeProvider())
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/memories/search",
            json={"source_filter": {"source_ids": ["src-handbook"]}, "top_k": 3},
        )

    assert response.status_code == 200, response.text
    assert response.json() == {
        **listing_page,
        "results": [
            {
                "kind": "memory",
                "score": 3.0,
                "contributions": [],
                "memory_id": "mem-listed",
                "memory_type": "procedure",
                "summary": "Run cut-off after release.",
                "relevance_score": 3.0,
                "corroborated_by": 2,
                "last_observed_at": "2026-09-22T09:14:00+00:00",
                "freshness": "current",
                "relation_notice": None,
                "relations": [],
                "status": "active",
                "repo_identifier": None,
                "retrieval_evidence": {"channels": ["source_time_listing"]},
            }
        ],
    }


@pytest.mark.asyncio
async def test_admin_memory_search_validates_source_ids_without_hydrating_admin_rows(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from apive.server.admin_api import create_admin_app
    from apive.storage.adapters.context import LOCAL_DEV_USER_ID

    await db.upsert_source(
        "src-alpha", "jira", "Alpha Defects", "{}", access_policy="workspace", owner_user_id="dev"
    )

    calls = []

    class FakeSearchEngine:
        async def search(self, **kwargs):
            calls.append(kwargs)
            return _ranked_search_page([])

    class FakeRuntimeProvider:
        async def build_search_engine(self, _db, _config, *, audit_logger=None):
            return FakeSearchEngine()

    async def fail_admin_row_hydration(*args, **kwargs):
        raise AssertionError("search source-id validation must not hydrate all source admin rows")

    monkeypatch.setattr(
        "apive.server.admin_api.list_source_admin_rows",
        fail_admin_row_hydration,
    )

    app = create_admin_app(
        db=db,
        config=_config(tmp_path),
        runtime_provider=FakeRuntimeProvider(),
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/memories/search",
            json={
                "query": "payroll defect",
                "source_filter": {"source_ids": ["src-alpha"]},
            },
        )

    assert response.status_code == 200
    assert calls[0]["source_filter"].source_ids == ("src-alpha",)

    await db.set_source_subscription("src-alpha", LOCAL_DEV_USER_ID, enabled=False)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/memories/search",
            json={
                "query": "payroll defect",
                "source_filter": {"source_ids": ["src-alpha", "src-missing"]},
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "unknown_or_unavailable_source_id"


