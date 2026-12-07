"""Removing agent-session capture storage (migration 131) and reading what it leaves.

An installation upgraded from a release that kept agent-session capture holds
agent-session Sources, Agent Knowledge claims and receipts. The upgrade takes
its recovery point, retires every remaining agent-session Source as Source
deletion does, queues the vector removal of each retired Memory and drops the
five capture tables. The retired Source, its Documents and its Memories stay
as history and stay readable although ``agent_session`` is no longer a
registered source type.
"""
from __future__ import annotations
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request
from apive.config import AppConfig
from apive.storage.memory_records.evidence import EvidenceContentProvenance, EvidenceUnit
from apive.models import (
    ContentItem,
    DocumentRecord,
    Memory,
    NormalizedContent,
    RawContent,
    Visibility,
    content_hash,
)
from apive.pipeline.source_projection_adapters import project_source_item
from apive.sources.projection import AnchorKind, SourceAnchor
from apive.storage.database import Database, latest_schema_version
from apive.storage.recovery_points import RecoveryPoints
from tests.support.legacy_capture_tables import (
    CAPTURE_TABLES,
    CAPTURE_TABLES_SCHEMA,
)
from tests.support.unit_support_fixture import (
    primary_reference,
    record_unit_support,
)
REMOVAL = 131
OWNER = "owner-1"
AGENT_SOURCE = "src-agent-sessions-codex-0123456789abcdef"
WIKI_SOURCE = "src-wiki"
CONCEPT_DOC = "concept-release-checks"
WIKI_DOC = "doc-release-wiki"
CLAIM_MEMORY = "mem-claim"
SHARED_MEMORY = "mem-shared"
CLAIM_UNIT = "eu-claim"
OBSERVED = datetime(2026, 9, 1, tzinfo=timezone.utc)
class RecordingCollection:
    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.deleted: list[str] = []

    def upsert(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        for index, record_id in enumerate(ids):
            self.records[record_id] = {"metadata": metadatas[index] if metadatas else {}}

    def delete(self, *, ids) -> None:
        self.deleted.extend(ids)
        for record_id in ids:
            self.records.pop(record_id, None)

    def query(self, **_params):
        return {"ids": [[]], "distances": [[]]}

    def get(self, *, ids=None, include=None):
        selected = [record_id for record_id in (ids or self.records) if record_id in self.records]
        result: dict[str, Any] = {"ids": selected}
        if "metadatas" in (include or []):
            result["metadatas"] = [self.records[record_id]["metadata"] for record_id in selected]
        return result


def _memory(memory_id: str, content: str) -> Memory:
    return Memory(
        id=memory_id,
        memory_type="fact",
        content=content,
        content_hash=content_hash(content),
        visibility=Visibility.PRIVATE.value,
        owner_user_id=OWNER,
        created_at=OBSERVED,
        updated_at=OBSERVED,
    )


async def _document(db: Database, *, doc_id: str, source_id: str, url: str, client: str | None = None) -> None:
    await db.upsert_document(
        DocumentRecord(
            doc_id=doc_id,
            source=source_id,
            source_url=url,
            title=doc_id,
            space_or_project="ENG",
            author=client,
            last_modified=OBSERVED,
            labels=[],
            version="1",
            content_hash=f"hash-{doc_id}",
            token_count=8,
            last_synced=OBSERVED,
            client=client,
        )
    )


async def _support(db: Database, *, memory: Memory, unit_id: str, source_id: str, doc_id: str, content: str) -> None:
    """Record the Memory's Support by one Evidence Unit of the Document's projection."""

    item = ContentItem(
        item_id=doc_id,
        title=doc_id,
        source_url=f"https://example.test/{doc_id}",
        last_modified=OBSERVED,
        version="1",
        extra={"page_id": doc_id, "space_key": "ENG"},
    )
    projection = project_source_item(
        source_id=source_id,
        source_type="confluence",
        run_id=f"projection-{unit_id}",
        item=item,
        raw=RawContent(item=item, body=content.encode(), content_type="text/html"),
        normalized=NormalizedContent(item=item, markdown_body=content),
    )
    await db.record_source_projection(projection)
    observation = projection.observations[0]
    unit = EvidenceUnit(
        id=unit_id,
        source_id=source_id,
        doc_id=doc_id,
        doc_revision_id=projection.source_unit_revisions[0].id,
        source_type="confluence",
        source_anchor=observation.id,
        source_lineage_id=projection.source_units[0].id,
        project_key="ENG",
        visibility=Visibility.PRIVATE.value,
        owner_user_id=OWNER,
        repo_identifier=None,
        content=content,
        excerpt=content,
        evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT,
        access_context_hash=f"private-{OWNER}",
    )
    await record_unit_support(
        db,
        memory_id=memory.id,
        unit=unit,
        references=(
            primary_reference(
                SourceAnchor(
                    kind=AnchorKind.WHOLE_OBSERVATION,
                    observation_id=observation.id,
                    observation_revision_id=projection.observation_revisions[0].id,
                )
            ),
        ),
    )
    source = await db.get_source(source_id)
    await db.add_memory_source(memory.id, doc_id, str(source["type"]), content, source_updated_at=OBSERVED)


def _make_prior_release(path: Path) -> None:
    """Make the database look as a release that still kept agent-session capture left it.

    The database keeps every later table and column, so migration 131 runs the
    live Source retirement core against the current schema. A later migration
    that changes a table the core reads or writes must keep a real upgrade from
    schema 130 runnable and prove it on a schema-130 database, which this
    fixture does not build.
    """

    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(CAPTURE_TABLES_SCHEMA)
        now = OBSERVED.isoformat()
        connection.execute(
            """INSERT INTO agent_concepts (
                   id, source_id, owner_user_id, visibility, workspace, concept_type, concept_path,
                   title, markdown_body, last_observed_at
               ) VALUES (?, ?, ?, 'private', '/workspace', 'workflow', 'release-checks.md',
                         'Release checks', '# Release checks', ?)""",
            (CONCEPT_DOC, AGENT_SOURCE, OWNER, now),
        )
        for claim_id, memory_id in (("claim-1", CLAIM_MEMORY), ("claim-2", SHARED_MEMORY)):
            connection.execute(
                """INSERT INTO agent_claims (
                       id, concept_id, display_anchor, claim_text, memory_type, memory_id, last_observed_at
                   ) VALUES (?, ?, ?, 'claim', 'fact', ?, ?)""",
                (claim_id, CONCEPT_DOC, claim_id, memory_id, now),
            )
        connection.execute(
            "INSERT INTO agent_claim_citations (claim_id, citation_url, observed_at) VALUES ('claim-1', ?, ?)",
            (f"agent-knowledge://{OWNER}/{CONCEPT_DOC}", now),
        )
        connection.execute(
            """INSERT INTO agent_session_receipts (
                   doc_id, source_id, client, session_id, trigger, workspace, history_window_kind,
                   submitted_at, document_hash, source_kind, document_uri, updated_at
               ) VALUES ('window-1', ?, 'codex', 'session-1', 'Stop', '/workspace', 'summary',
                         ?, 'hash', 'generated_agent_window_summary', 'apive://window-1', ?)""",
            (AGENT_SOURCE, now, now),
        )
        connection.execute(
            """INSERT INTO agent_hook_receipts (
                   receipt_id, client, session_id, hook, workspace, submitted_at, updated_at
               ) VALUES ('hook-1', 'codex', 'session-1', 'Stop', '/workspace', ?, ?)""",
            (now, now),
        )
        connection.execute("DELETE FROM schema_migrations WHERE version >= ?", (REMOVAL,))
        connection.commit()


def _schema(path: Path) -> int:
    with closing(sqlite3.connect(path)) as connection:
        return int(connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0])


def _capture_objects(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE name IN ({}) OR name LIKE 'idx_agent_session_receipts%' "
            "OR name LIKE 'idx_agent_hook_receipts%' OR name LIKE 'idx_agent_concepts%' "
            "OR name LIKE 'idx_agent_claims%'".format(",".join("?" for _ in CAPTURE_TABLES)),
            CAPTURE_TABLES,
        ).fetchall()
    return {str(row[0]) for row in rows}


def _rows(path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(sql, params).fetchall()


@pytest.fixture
def base_dir(tmp_path) -> Path:
    return tmp_path / "mem"


@pytest.fixture
def db_path(base_dir) -> Path:
    path = base_dir / "db" / "apive.db"
    path.parent.mkdir(parents=True)
    return path


@pytest.fixture
def points(base_dir, db_path) -> RecoveryPoints:
    return RecoveryPoints(base_dir / "backups", db_path=db_path, chroma_path=base_dir / "vectors" / "chroma")


def _config(tmp_path: Path) -> AppConfig:
    config = AppConfig(base_dir=tmp_path / "apive")
    config.server.jwt_secret = "test-secret"
    config.llm.enrichment_api_key = ""
    config.llm.embedding_api_key = ""
    config.sync.worker_enabled = False
    return config


def _app(tmp_path: Path, db: Database):
    from apive.server.admin_api import create_admin_app

    def principal(request: Request) -> str:
        return request.headers.get("x-test-user", OWNER)

    return create_admin_app(
        db=db,
        config=_config(tmp_path),
        principal_resolver=principal,
        workspace_role_resolver=lambda _request: "member",
    )


async def test_a_fresh_database_has_no_capture_tables(db_path, points) -> None:
    db = Database(str(db_path), recovery_points=points)
    await db.connect()
    await db.close()

    assert _schema(db_path) == latest_schema_version()
    assert _capture_objects(db_path) == set()
    assert points.list() == []


async def test_capture_routes_are_gone_and_search_refuses_the_clients_facet(tmp_path) -> None:
    db = Database(str(tmp_path / "api.db"))
    await db.connect()
    try:
        with TestClient(_app(tmp_path, db)) as client:
            window = client.post("/api/v1/agent-sessions/windows", json={})
            receipt = client.post("/api/v1/hooks/receipts", json={})
            search = client.post(
                "/api/v1/memories/search",
                json={"query": "release checks", "source_filter": {"clients": ["codex"]}},
            )
            openapi = client.get("/openapi.json").json()
    finally:
        await db.close()

    assert window.status_code == 404
    assert receipt.status_code == 404
    assert search.status_code == 422
    assert any("clients" in str(error.get("loc")) for error in search.json()["detail"])
    assert "/api/v1/agent-sessions/windows" not in openapi["paths"]
    assert "/api/v1/hooks/receipts" not in openapi["paths"]
    assert "clients" not in openapi["components"]["schemas"]["SourceFacetFilterRequest"]["properties"]


