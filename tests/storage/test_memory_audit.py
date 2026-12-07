"""Audit ledger tests for memory evaluation."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
import pytest
from apive.storage.memory_records.audit import MemoryAuditEvent
from apive.storage.database import Database
class RecordingCollection:
    def __init__(self) -> None:
        self.records = {}

    def query(self, **kwargs):
        return {"ids": [[]], "distances": [[]]}

    def upsert(self, *, ids, embeddings=None, metadatas=None) -> None:
        for index, record_id in enumerate(ids):
            self.records[record_id] = metadatas[index] if metadatas else {}

    def delete(self, *, ids) -> None:
        for record_id in ids:
            self.records.pop(record_id, None)


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "audit.db"))
    await database.connect()
    yield database
    await database.close()


@pytest.mark.asyncio
async def test_insert_memory_audit_event_round_trips_payload(db: Database):
    event = MemoryAuditEvent(
        event_id="evt-1",
        operation_id="op-1",
        event_type="memory_insert_committed",
        status="committed",
        actor_type="sync",
        source_id="src-1",
        doc_id="doc-1",
        memory_id="mem-1",
        reason="new source-grounded memory",
        payload={"content_hash": "hash-1"},
        occurred_at=datetime.now(timezone.utc),
    )

    await db.insert_memory_audit_event(event)

    rows = await db.list_memory_audit_events(operation_id="op-1")
    assert len(rows) == 1
    assert rows[0].event_type == "memory_insert_committed"
    assert rows[0].status == "committed"
    assert rows[0].payload["content_hash"] == "hash-1"


@pytest.mark.asyncio
async def test_insert_memory_audit_event_normalizes_occurred_at_to_utc(db: Database):
    await db.insert_memory_audit_event(
        MemoryAuditEvent(
            event_id="evt-tz",
            operation_id="op-tz",
            event_type="reconciliation_failed",
            status="failed",
            occurred_at=datetime(2026, 5, 26, 6, 0, tzinfo=timezone(timedelta(hours=2))),
        )
    )

    rows = await db.list_memory_audit_events(operation_id="op-tz")
    async with db.db.execute(
        "SELECT occurred_at FROM memory_audit_events WHERE event_id = ?",
        ("evt-tz",),
    ) as cursor:
        raw_occurred_at = (await cursor.fetchone())[0]

    assert rows[0].occurred_at == datetime(2026, 5, 26, 4, 0, tzinfo=timezone.utc)
    assert raw_occurred_at == "2026-05-26T04:00:00+00:00"


@pytest.mark.asyncio
async def test_list_memory_audit_events_filters_by_memory_id(db: Database):
    await db.insert_memory_audit_event(
        MemoryAuditEvent(
            event_id="evt-a",
            operation_id="op-a",
            event_type="memory_retire_committed",
            status="committed",
            memory_id="mem-a",
        )
    )
    await db.insert_memory_audit_event(
        MemoryAuditEvent(
            event_id="evt-b",
            operation_id="op-b",
            event_type="memory_retire_committed",
            status="committed",
            memory_id="mem-b",
        )
    )

    rows = await db.list_memory_audit_events(memory_id="mem-a")

    assert [row.event_id for row in rows] == ["evt-a"]


