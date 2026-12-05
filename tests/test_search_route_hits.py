"""POST /api/v1/memories/search returns one row per item: a passage with its Memories, or a Memory alone.

The engine is the one the runtime composes over the SQLite adapters, with
the Source Passage corpus of one stored Notion page. Two stand-ins fix what a
test cannot otherwise order: the Memory vector collection returns the seeded
Memories in the order the test names, and the passage vector index returns
the passages the test names, best first.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from memforge.config import AppConfig, RetrievalConfig
from memforge.evidence_role import EvidenceRole
from memforge.memory.evidence import EvidenceContentProvenance, EvidenceReference, EvidenceUnit
from memforge.models import DocumentRecord, Memory, MemorySource, content_hash
from memforge.retrieval.passage_ranking import PassageRanking
from memforge.search_assembly import assemble_search_engine
from memforge.server.admin_api import create_admin_app
from memforge.source_projection import AnchorKind, SourceAnchor
from memforge.source_structure.source_passages import compile_source_passages, passage_id
from memforge.storage.adapters.sqlite import build_sqlite_adapters
from memforge.storage.database import Database
from tests.search_item_fixture import MemoryCollection, PassageVectors
from tests.source_passage_fixture import page_projection
from tests.embedding_fixture import unconfigured_embedding
from tests.unit_support_fixture import record_unit_support

APPROVERS = passage_id("rev-1", 1)
APPROVERS_RANGE = compile_source_passages(page_projection("run-1", "rev-1").observation_revisions[0])[1].ranges[0]
QUERY_VECTOR = [1.0, 0.0, 0.0]


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(str(tmp_path / "route.db"))
    await database.connect()
    await database.upsert_source(
        "src-1", "notion", "Handbook", "{}", "workspace", "alice",
        created_by_user_id="alice", project_binding={"mode": "fixed", "project_key": "PAYR"},
    )
    await database.record_source_projection(page_projection("run-1", "rev-1"))
    yield database
    await database.close()


async def _memory(db: Database, collection: MemoryCollection, memory_id: str, content: str) -> None:
    """A workspace Memory of the Handbook Source."""
    now = datetime.now(timezone.utc)
    await db.insert_memory(Memory(
        id=memory_id, memory_type="fact", content=content, content_hash=content_hash(content),
        visibility="workspace", owner_user_id=None, project_key="PAYR",
        created_at=now, updated_at=now, status="active",
    ))
    doc_id = f"doc-{memory_id}"
    await db.upsert_document(DocumentRecord(
        doc_id=doc_id, source="src-1", source_url=f"https://example.test/{doc_id}", title=doc_id,
        space_or_project="PAYR", author="alice", last_modified=now, labels=[], version="1",
        content_hash=f"hash-{doc_id}", token_count=1, last_synced=now,
    ))
    await db.restore_memory_source_snapshot(MemorySource(
        memory_id=memory_id, doc_id=doc_id, source_id="src-1", source_type="notion", source_updated_at=now,
    ))
    collection.ids.append(memory_id)


async def _supported_in_approvers(db: Database, memory_id: str) -> None:
    """Record ``memory_id``'s Support at a position inside the Approvals passage."""
    position = APPROVERS_RANGE[0] + 1
    anchor = SourceAnchor(
        kind=AnchorKind.REVISION_RANGE, observation_id="obs-unit-1",
        observation_revision_id="rev-1", range_start=position, range_end=position + 1,
    )
    await record_unit_support(db, memory_id=memory_id, unit=EvidenceUnit(
        id=f"eu-{memory_id}", source_id="src-1", doc_id=None, doc_revision_id="unitrev-run-1", source_type="notion",
        source_anchor=None, source_lineage_id="unit-1", project_key="PAYR", visibility="workspace",
        owner_user_id=None, repo_identifier=None, content=memory_id, excerpt=None,
        evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT, access_context_hash="workspace",
    ), references=[EvidenceReference(role=EvidenceRole.PRIMARY, anchor=anchor)])


class PassageRuntime:
    """A runtime provider whose search engine ranks the Memory and Source Passage corpora."""

    def __init__(self, collection: MemoryCollection, vectors: PassageVectors) -> None:
        self.collection = collection
        self.vectors = vectors

    async def build_search_engine(self, db: Database, _config: AppConfig, *, audit_logger=None):
        adapters = build_sqlite_adapters(db, self.collection)
        return assemble_search_engine(
            relational=adapters.relational,
            keyword=adapters.keyword,
            vector=adapters.vector,
            embedding=unconfigured_embedding(),
            config=RetrievalConfig(),
            embedding_provider=lambda _query: QUERY_VECTOR,
            passages=PassageRanking(adapters.passages, self.vectors),
        )


async def test_a_ranked_search_returns_a_passage_row_with_its_memories_and_a_memory_row(
    db: Database, tmp_path: Path
) -> None:
    collection = MemoryCollection()
    await _memory(db, collection, "mem-held", "Fact mem-held about the quarterly ledger.")
    await _memory(db, collection, "mem-alone", "Fact mem-alone about the quarterly ledger.")
    await _supported_in_approvers(db, "mem-held")
    config = AppConfig(base_dir=tmp_path / "memforge")
    config.sync.worker_enabled = False
    app = create_admin_app(db=db, config=config, runtime_provider=PassageRuntime(collection, PassageVectors([APPROVERS])))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/v1/memories/search", json={"query": "approvers", "top_k": 5})

    assert response.status_code == 200, response.text
    rows = response.json()["results"]
    assert [row["kind"] for row in rows] == ["passage", "memory"]
    passage_row, memory_row = rows
    assert passage_row["passage"] == {
        "id": APPROVERS,
        "source_id": "src-1",
        "title": "Notion page\nTitle: Payroll guide",
        "heading_path": ["Payroll", "Approvals"],
        "text": "A7 needs two approvers.",
        "document_time": "2026-07-01T00:00:00Z",
        "resource_url": f"/api/v1/passages/{APPROVERS}/resource",
    }
    assert [memory["memory_id"] for memory in passage_row["memories"]] == ["mem-held"]
    assert passage_row["memories"][0]["summary"] == "Fact mem-held about the quarterly ledger."
    assert "kind" not in passage_row["memories"][0]
    assert {contribution["channel"] for contribution in passage_row["contributions"]} == {
        "memory", "passage_vector", "passage_bm25",
    }
    assert passage_row["score"] == pytest.approx(
        sum(contribution["weighted_score"] for contribution in passage_row["contributions"])
    )
    assert memory_row["memory_id"] == "mem-alone"
    assert memory_row["summary"] == "Fact mem-alone about the quarterly ledger."
    assert memory_row["relevance_score"] > 0
    assert [contribution["channel"] for contribution in memory_row["contributions"]] == ["memory"]
    assert memory_row["score"] < passage_row["score"]
    assert set(memory_row) >= {"memory_type", "freshness", "status", "corroborated_by", "relations"}
