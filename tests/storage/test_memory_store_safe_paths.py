"""Safe memory write path tests."""
from __future__ import annotations
from datetime import datetime, timezone
from typing import Any
import pytest
from apive.storage.memory_records.evidence import (
    AuthorityCase,
    CandidateBucket,
    EvidenceContentProvenance,
    EvidenceRelationRecord,
    EvidenceUnit,
    LifecycleAction,
    RelationCandidateRecord,
    RelationDirection,
    RelationOutcomeBundle,
    RelationRunRecord,
    RelationType,
)
from apive.models import Memory, MemorySource, content_hash
from apive.storage.database import Database
class RecordingCollection:
    def __init__(self, query_ids: list[str] | None = None, distances: list[float] | None = None) -> None:
        self.query_ids = query_ids or []
        self.distances = distances or [0.01 for _ in self.query_ids]
        self.upserted: dict[str, dict[str, Any]] = {}
        self.embeddings: dict[str, list[float]] = {}
        self.documents: dict[str, str] = {}
        self.deleted: list[str] = []

    def query(self, **kwargs):
        return {"ids": [self.query_ids], "distances": [self.distances]}

    def upsert(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        for index, record_id in enumerate(ids):
            self.upserted[record_id] = dict(metadatas[index] if metadatas else {})
            if embeddings:
                self.embeddings[record_id] = embeddings[index]
                self.upserted[record_id]["embedding"] = embeddings[index]
            if documents:
                self.documents[record_id] = documents[index]
                self.upserted[record_id]["document"] = documents[index]

    def delete(self, *, ids) -> None:
        self.deleted.extend(ids)
        for record_id in ids:
            self.upserted.pop(record_id, None)
            self.embeddings.pop(record_id, None)
            self.documents.pop(record_id, None)

    def get(self, *, ids=None, include=None):
        selected_ids = [record_id for record_id in (ids or list(self.upserted)) if record_id in self.upserted]
        result: dict[str, Any] = {"ids": selected_ids}
        include = include or []
        if "metadatas" in include:
            result["metadatas"] = [self.upserted[record_id] for record_id in selected_ids]
        if "embeddings" in include:
            result["embeddings"] = [self.embeddings.get(record_id) for record_id in selected_ids]
        if "documents" in include:
            result["documents"] = [self.documents.get(record_id) for record_id in selected_ids]
        return result


class AmbiguousSequence:
    def __init__(self, values) -> None:
        self.values = values

    def __bool__(self) -> bool:
        raise ValueError("The truth value of an array with more than one element is ambiguous")

    def __len__(self) -> int:
        return len(self.values)

    def __getitem__(self, index):
        return self.values[index]


class ArrayLikeEmbeddingCollection(RecordingCollection):
    def get(self, *, ids=None, include=None):
        result = super().get(ids=ids, include=include)
        if "embeddings" in result:
            result["embeddings"] = AmbiguousSequence(result["embeddings"])
        return result


class FailingDeleteCollection(RecordingCollection):
    def delete(self, *, ids) -> None:
        raise RuntimeError("delete failed")


class FailingSpecificDeleteCollection(RecordingCollection):
    def __init__(self, failing_id: str) -> None:
        super().__init__()
        self.failing_id = failing_id

    def delete(self, *, ids) -> None:
        if self.failing_id in ids:
            raise RuntimeError("delete failed")
        super().delete(ids=ids)


class MutatingFailingDeleteCollection(RecordingCollection):
    def seed(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        super().upsert(ids=ids, embeddings=embeddings, metadatas=metadatas, documents=documents)

    def delete(self, *, ids) -> None:
        super().delete(ids=ids)
        raise RuntimeError("delete failed after mutation")


class InsertThenFailingDeleteCollection(RecordingCollection):
    def __init__(self) -> None:
        super().__init__()
        self.failures_remaining = 1

    def delete(self, *, ids) -> None:
        if self.failures_remaining:
            self.failures_remaining -= 1
            for record_id in ids:
                self.upsert(
                    ids=[record_id],
                    embeddings=[[9.0, 9.0, 9.0]],
                    documents=[f"unexpected {record_id}"],
                    metadatas=[{"content_hash": f"unexpected-{record_id}", "version": "bad"}],
                )
            raise RuntimeError("delete failed after mutation")
        super().delete(ids=ids)


class FailingUpsertCollection(RecordingCollection):
    def upsert(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        raise RuntimeError("upsert failed")


class FailingQueryCollection(RecordingCollection):
    def query(self, **kwargs):
        raise RuntimeError("query failed")


class FailingSpecificUpsertCollection(RecordingCollection):
    def __init__(self, failing_id: str) -> None:
        super().__init__()
        self.failing_id = failing_id

    def upsert(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        if self.failing_id in ids:
            raise RuntimeError("upsert failed")
        super().upsert(ids=ids, embeddings=embeddings, metadatas=metadatas, documents=documents)


class MutatingFailingUpsertCollection(RecordingCollection):
    def seed(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        super().upsert(ids=ids, embeddings=embeddings, metadatas=metadatas, documents=documents)

    def upsert(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        super().upsert(ids=ids, embeddings=embeddings, metadatas=metadatas, documents=documents)
        raise RuntimeError("upsert failed after mutation")


class MutatingFailingUpsertAndDeleteCollection(MutatingFailingUpsertCollection):
    def delete(self, *, ids) -> None:
        raise RuntimeError("delete failed during rollback")


class MutatingFailingSpecificUpsertAndDeleteCollection(RecordingCollection):
    def __init__(self, failing_id: str) -> None:
        super().__init__()
        self.failing_id = failing_id

    def upsert(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        super().upsert(ids=ids, embeddings=embeddings, metadatas=metadatas, documents=documents)
        if self.failing_id in ids:
            raise RuntimeError("upsert failed after mutation")

    def delete(self, *, ids) -> None:
        if self.failing_id in ids:
            raise RuntimeError("delete failed")
        super().delete(ids=ids)


class FailingSourceInsertDatabase:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def add_memory_source(self, *args, **kwargs):
        raise RuntimeError("source insert failed")

    async def insert_memory_with_source_and_relation(self, *args, **kwargs):
        raise RuntimeError("source insert failed")

    async def supersede_memory_with_source_and_relation(self, *args, **kwargs):
        raise RuntimeError("source insert failed")

    def __getattr__(self, name: str):
        return getattr(self._db, name)


class FailingSecondDeleteCollection(RecordingCollection):
    def __init__(self) -> None:
        super().__init__()
        self.delete_calls = 0

    def delete(self, *, ids) -> None:
        self.delete_calls += 1
        if self.delete_calls > 1:
            raise RuntimeError("second delete failed")
        super().delete(ids=ids)


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "safe-paths.db"))
    await database.connect()
    yield database
    await database.close()


async def _insert_doc(db: Database, doc_id: str = "doc-1", source: str = "src-1") -> None:
    if await db.get_source(source) is None:
        await db.upsert_source(
            id=source,
            type="confluence",
            name=source,
            config_json="{}",
            access_policy="workspace",
            owner_user_id="owner-1",
        )
    now = datetime.now(timezone.utc).isoformat()
    await db.db.execute(
        """INSERT INTO documents
           (doc_id, source, source_url, title, space_or_project, last_modified, version, content_hash, last_synced)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (doc_id, source, f"http://test/{doc_id}", doc_id, "TEST", now, "1", f"hash-{doc_id}", now),
    )
    await db.db.commit()


async def _insert_user_memory_doc(db: Database, doc_id: str = "doc-1") -> None:
    """A Document no configured Source holds, which direct Memory writes may target."""
    now = datetime.now(timezone.utc).isoformat()
    await db.db.execute(
        """INSERT INTO documents
           (doc_id, source, source_url, title, space_or_project, last_modified, version, content_hash, last_synced)
           VALUES (?, 'user_memory', ?, ?, ?, ?, ?, ?, ?)""",
        (doc_id, f"apive://user-memory/{doc_id}", doc_id, "TEST", now, "1", f"hash-{doc_id}", now),
    )
    await db.db.commit()


async def _insert_doc_side_tables(db: Database, doc_id: str, source: str = "src-1") -> None:
    now = datetime.now(timezone.utc).isoformat()
    await db.db.execute(
        """INSERT INTO changelog
           (doc_id, change_type, previous_version, current_version, ai_change_summary, detected_at, title, source)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (doc_id, "created", None, "1", "created", now, doc_id, source),
    )
    await db.db.commit()


async def _source_bookkeeping_counts(db: Database, source: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    queries = {
        "sync_state": ("SELECT COUNT(*) FROM sync_state WHERE source = ?", (source,)),
        "sync_history": ("SELECT COUNT(*) FROM sync_history WHERE source = ?", (source,)),
    }
    for key, (sql, params) in queries.items():
        async with db.db.execute(sql, params) as cursor:
            counts[key] = (await cursor.fetchone())[0]
    return counts


def _memory(mem_id: str, content: str, *, status: str = "active") -> Memory:
    now = datetime.now(timezone.utc)
    return Memory(
        id=mem_id,
        memory_type="fact",
        content=content,
        content_hash=content_hash(content),
        created_at=now,
        updated_at=now,
        status=status,
    )


def _relation_outcome_bundle(
    *,
    unit_id: str,
    run_id: str,
    doc_id: str,
    memory_id: str,
    relation_type: RelationType = RelationType.SUPPORTS,
    action: LifecycleAction = LifecycleAction.ATTACH_SUPPORT,
) -> RelationOutcomeBundle:
    unit = EvidenceUnit(
        id=unit_id,
        source_id="src-1",
        doc_id=doc_id,
        doc_revision_id="1",
        source_type="confluence",
        source_anchor=f"{doc_id}#claim",
        source_lineage_id=doc_id,
        project_key="TEST",
        visibility="workspace",
        owner_user_id=None,
        repo_identifier=None,
        content="Evidence excerpt",
        excerpt="Evidence excerpt",
        evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT,
    )
    run = RelationRunRecord(
        id=run_id,
        evidence_unit_id=unit.id,
        access_context_hash=unit.access_context_hash,
        candidate_count=1,
        mandatory_candidate_count=1,
        checked_candidate_count=1,
        incomplete_mandatory_buckets=(),
        classifier_version="test-v1",
        lifecycle_action=action,
        review_case=None,
        status="applied",
        audit={"source": "test"},
    )
    candidate = RelationCandidateRecord(
        relation_run_id=run.id,
        evidence_unit_id=unit.id,
        memory_id=memory_id,
        bucket=CandidateBucket.SAME_DOC_LINEAGE,
        bucket_rank=0,
        candidate_rank=0,
        score=1.0,
        is_mandatory=True,
        bucket_complete=True,
        was_checked=True,
        reason="same doc lineage",
    )
    relation = EvidenceRelationRecord(
        evidence_unit_id=unit.id,
        memory_id=memory_id,
        relation_type=relation_type,
        direction=(
            RelationDirection.CHALLENGER_TO_CANDIDATE
            if relation_type is RelationType.REFINES
            else RelationDirection.SYMMETRIC
        ),
        authority_case=AuthorityCase.SAME_SOURCE_LINEAGE,
        is_authoritative_support=True,
        source_lineage_id=unit.source_lineage_id,
        confidence=0.9,
        reason="same claim",
        proposed_memory_content="Evidence excerpt",
        excerpt=unit.excerpt,
        classifier_version="test-v1",
        relation_run_id=run.id,
    )
    return RelationOutcomeBundle(
        evidence_unit=unit,
        relation_run=run,
        candidates=(candidate,),
        relations=(relation,),
    )


@pytest.mark.asyncio
async def test_restore_memory_source_snapshot_rejects_naive_source_updated_at(db: Database):
    await _insert_doc(db)
    memory = _memory("mem-naive-source-updated", "Naive source timestamp")
    await db.insert_memory(memory)

    with pytest.raises(ValueError, match="timezone"):
        await db.restore_memory_source_snapshot(
            MemorySource(
                memory_id=memory.id,
                doc_id="doc-1",
                source_type="confluence",
                source_id="src-1",
                excerpt="source excerpt",
                support_kind="extracted",
                added_at=datetime(2026, 6, 20, 4, 23, 51, tzinfo=timezone.utc),
                source_updated_at=datetime(2026, 6, 19, 8, 30),
            )
        )

    assert await db.get_memory_sources(memory.id) == []


