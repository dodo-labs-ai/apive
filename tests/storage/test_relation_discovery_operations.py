"""Operator paths for relation discovery: exhausted work, re-runs and Review conversion."""
from __future__ import annotations
from tests.support import store_access
from dataclasses import replace
from datetime import datetime, timezone
import json
import pytest
from apive.storage.memory_records.cross_source_review import (
    CrossSourceReviewConversionReceipt,
)
from apive.storage.memory_records.evidence import EvidenceContentProvenance, EvidenceUnit
from apive.models import Memory, content_hash
from apive.storage.adapters.context import LOCAL_DEV_USER_ID
from apive.storage.database import Database
from tests.support.relation_evidence_fixture import (
    primary_evidence_unit_fixture,
    primary_observation_revision_fixture,
)
REVIEWED_AT = datetime(2026, 7, 20, 8, 0, tzinfo=timezone.utc)
OPERATOR = "operator@example.test"
REVIEWER = "reviewer@example.test"
UPDATED = "2026-07-23T00:00:00+00:00"
RETRY_SCHEDULED_AT = "2026-07-23T00:05:00+00:00"
@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "relation-operations.db"))
    await database.connect()
    await database.upsert_source(
        id="src-confluence",
        type="confluence",
        name="Confluence",
        config_json="{}",
        access_policy="workspace",
        owner_user_id=LOCAL_DEV_USER_ID,
    )
    await database.db.execute(
        """INSERT INTO lifecycle_plans (
               id, reconciliation_scope_id, source_id, source_unit_id,
               target_unit_revision_id, status, payload_json, payload_hash, created_at
           ) VALUES ('plan-1', 'scope-1', 'src-confluence', 'unit-1', 'unitrev-1',
                     'applied', '{}', 'plan-hash', '2026-07-22T00:00:00+00:00')"""
    )
    await database.db.commit()
    yield database
    await database.close()


async def _memory(db: Database, memory_id: str, content: str | None = None) -> Memory:
    text = content or f"Statement of {memory_id}."
    memory = Memory(
        id=memory_id,
        memory_type="decision",
        content=text,
        content_hash=content_hash(text),
        created_at=REVIEWED_AT,
        updated_at=REVIEWED_AT,
    )
    await db.insert_memory(memory)
    return memory


async def _change(db: Database, memory: Memory) -> None:
    changed = f"{memory.content} Revised."
    await db.db.execute(
        "UPDATE memories SET content = ?, content_hash = ?, updated_at = ? WHERE id = ?",
        (changed, content_hash(changed), "2026-07-21T00:00:00+00:00", memory.id),
    )
    await db.db.commit()


async def _legacy_discovery_relation(db: Database, memory: Memory) -> None:
    await _memory(db, "mem-lifecycle-support")
    await store_access.upsert_evidence_unit(db,
        EvidenceUnit(
            id="eu-legacy",
            source_id="src-confluence",
            doc_id="doc-1",
            doc_revision_id="rev-1",
            source_type="confluence",
            source_anchor=None,
            source_lineage_id="unit-1",
            project_key=None,
            visibility="workspace",
            owner_user_id=None,
            repo_identifier=None,
            content="Evidence",
            excerpt="Evidence",
            evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT,
        )
    )
    for run_id, source in (("run-discovery", "relation_discovery"), ("run-lifecycle", "lifecycle")):
        await db.db.execute(
            """INSERT INTO relation_runs (id, evidence_unit_id, classifier_version, status, audit_json)
               VALUES (?, 'eu-legacy', 'memory-relation-v4-sparse', 'checked', ?)""",
            (run_id, json.dumps({"source": source})),
        )
    for run_id, memory_id, relation_type, authoritative in (
        ("run-discovery", memory.id, "equivalent", 0),
        ("run-lifecycle", "mem-lifecycle-support", "supports", 1),
    ):
        await db.db.execute(
            """INSERT INTO evidence_relations (
                   evidence_unit_id, memory_id, relation_type, authority_case,
                   is_authoritative_support, classifier_version, relation_run_id
               ) VALUES ('eu-legacy', ?, ?, 'same_source_unit', ?, 'memory-relation-v4-sparse', ?)""",
            (memory_id, relation_type, authoritative, run_id),
        )
    await db.db.commit()


@pytest.mark.asyncio
async def test_migration_117_records_the_release_of_relation_work_failures(db: Database) -> None:
    await db.db.execute("ALTER TABLE relation_discovery_work DROP COLUMN release")
    await db.db.execute("DELETE FROM schema_migrations WHERE version = 117")
    await db.db.commit()

    await db._run_migrations()  # noqa: SLF001
    await db._run_migrations()  # noqa: SLF001

    columns = {row[1] for row in await db.db.execute_fetchall("PRAGMA table_info(relation_discovery_work)")}
    assert "release" in columns


def _evidence_times(db: Database, times: dict[str, str]) -> None:
    """Give each named Memory a Primary Evidence the source recorded at that time."""

    async def evidence_units(memory_id):
        return (primary_evidence_unit_fixture(memory_id),) if memory_id in times else ()

    async def current_revisions(source_unit_id):
        memory_id = source_unit_id.removeprefix("unit-")
        revision = replace(primary_observation_revision_fixture(memory_id), observed_at=times[memory_id])
        return {revision.observation_id: revision}

    db.get_memory_evidence_units = evidence_units
    db.get_current_source_observation_revisions = current_revisions


class _ReceiptStore:
    def __init__(self, receipt: CrossSourceReviewConversionReceipt | None) -> None:
        self.receipt = receipt
        self.applied = False

    async def get_cross_source_review_conversion(self, report_id: str):
        return self.receipt if self.receipt and self.receipt.report_id == report_id else None

    async def apply_cross_source_review_conversion(self, plan, *, actor):
        self.applied = True
        raise AssertionError("an applied report is not applied again")


@pytest.mark.asyncio
async def test_migration_96_drops_contradiction_counts(db: Database) -> None:
    await db.db.execute("ALTER TABLE memories ADD COLUMN contradiction_count INTEGER NOT NULL DEFAULT 0")
    await db.db.execute(
        "CREATE TABLE memory_contradictions (memory_id_a TEXT, memory_id_b TEXT, classification TEXT)"
    )
    await db.db.execute("DELETE FROM schema_migrations WHERE version = 96")
    await db.db.commit()

    await db._run_migrations()  # noqa: SLF001
    await db._run_migrations()  # noqa: SLF001

    columns = {row[1] for row in await db.db.execute_fetchall("PRAGMA table_info(memories)")}
    tables = {
        row[0] for row in await db.db.execute_fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "contradiction_count" not in columns
    assert "memory_contradictions" not in tables


