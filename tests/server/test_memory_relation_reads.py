"""Reading, ordering and dismissing Memory Relations."""
from __future__ import annotations
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from apive.config import AppConfig
from apive.storage.memory_records.memory_relation import (
    MAX_RELATIONS_PER_MEMORY,
    MemoryRelationDecider,
    MemoryRelationLabel,
    CurrentMemoryRelation,
    RelationDismissalConflict,
    pair_key,
    recorded_relation_label,
)
from apive.models import (
    DocumentRecord,
    Memory,
    MemorySourceRef,
    content_hash,
)
from apive.storage.adapters.context import LOCAL_DEV_USER_ID, MemoryScope
from apive.storage.adapters.sqlite.relational import SqliteRelationalStore
from apive.storage.database import Database
OTHER_USER_ID = "someone-else"
EARLIER = "2026-07-01"
LATER = "2026-08-01"
CONTRADICTS = MemoryRelationLabel.CONTRADICTS
UPDATES = MemoryRelationLabel.UPDATES
EQUIVALENT = MemoryRelationLabel.EQUIVALENT
def _scope(user_id: str = LOCAL_DEV_USER_ID, *, include_private: bool = True) -> MemoryScope:
    return MemoryScope(
        user_id=user_id,
        include_private=include_private,
        allowed_statuses=("active",),
        active_project=None,
        scope_mode="workspace",
    )


def _memory(memory_id: str, content: str | None = None, **overrides) -> Memory:
    now = datetime.now(timezone.utc)
    text = content or f"statement of {memory_id}"
    return replace(
        Memory(
            id=memory_id,
            memory_type="fact",
            content=text,
            content_hash=content_hash(text),
            created_at=now,
            updated_at=now,
        ),
        **overrides,
    )


async def _relate(
    db: Database,
    first: Memory,
    second: Memory,
    label: MemoryRelationLabel,
    *,
    times: Mapping[str, str] | None = None,
    decided_at: str = EARLIER,
) -> None:
    """Store a relation with the Evidence time of each Memory in ``times``."""

    by_id = {first.id: first, second.id: second}
    low_id, high_id = pair_key(first.id, second.id)
    evidence_times = times or {}
    await db.db.execute(
        """INSERT INTO cross_document_relations (
               memory_low_id, memory_high_id, label, low_content_hash, high_content_hash,
               low_evidence_time, high_evidence_time,
               classifier_version, relation_run_id, discovery_work_id, decided_by, decided_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)""",
        (
            low_id,
            high_id,
            label.value,
            by_id[low_id].content_hash,
            by_id[high_id].content_hash,
            evidence_times.get(low_id),
            evidence_times.get(high_id),
            MemoryRelationDecider.CLASSIFIER.value,
            decided_at,
        ),
    )
    await db.db.commit()


async def _change_content(db: Database, memory: Memory, content: str) -> Memory:
    changed = replace(memory, content=content, content_hash=content_hash(content))
    await db.db.execute(
        "UPDATE memories SET content = ?, content_hash = ? WHERE id = ?",
        (changed.content, changed.content_hash, memory.id),
    )
    await db.db.commit()
    return changed


async def _document(db: Database, doc_id: str, source_id: str) -> None:
    now = datetime.now(timezone.utc)
    await db.upsert_document(
        DocumentRecord(
            doc_id=doc_id,
            source=source_id,
            source_url=f"https://example/{doc_id}",
            title=f"Title {doc_id}",
            space_or_project="PAY",
            author="A",
            last_modified=now,
            labels=[],
            version="1",
            content_hash=f"hash-{doc_id}",
            token_count=10,
            last_synced=now,
        )
    )


async def _attach_source(db: Database, memory_id: str, source_id: str, source_type: str) -> None:
    doc_id = f"doc-{memory_id}-{source_id}"
    await _document(db, doc_id, source_id)
    await db.db.execute(
        """INSERT INTO memory_sources (memory_id, doc_id, source_id, source_type)
           VALUES (?, ?, ?, ?)""",
        (memory_id, doc_id, source_id, source_type),
    )
    await db.db.commit()


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "relations.db"))
    await database.connect()
    await database.upsert_source("src-wiki", "confluence", "Payroll wiki", "{}", "workspace", LOCAL_DEV_USER_ID)
    await database.upsert_source("src-jira", "jira", "Payroll Jira", "{}", "workspace", LOCAL_DEV_USER_ID)
    await database.upsert_source("src-private", "teams", "Private chat", "{}", "private", OTHER_USER_ID)
    yield database
    await database.close()


async def _pair(db: Database, label=CONTRADICTS) -> tuple[Memory, Memory]:
    """Two related Memories; the first one's Evidence is the later one."""

    first = _memory("mem-rel-a", "Payroll closes on the 20th.")
    second = _memory("mem-rel-b", "Payroll closes on the 25th.")
    await db.insert_memory(first)
    await db.insert_memory(second)
    await _relate(db, first, second, label, times={first.id: LATER, second.id: EARLIER})
    return first, second


@pytest.mark.asyncio
async def test_relation_is_current_from_both_memories(db):
    first, second = await _pair(db)

    relations = await SqliteRelationalStore(db).list_memory_relations((first.id, second.id), _scope())

    assert [item.counterpart_of(first.id) for item in relations[first.id]] == [second.id]
    assert [item.counterpart_of(second.id) for item in relations[second.id]] == [first.id]
    assert relations[first.id][0].label is CONTRADICTS


@pytest.mark.asyncio
async def test_the_migration_drops_the_relation_reason_and_keeps_the_relations(db):
    first, second = await _pair(db)
    await db.db.execute("ALTER TABLE cross_document_relations ADD COLUMN reason TEXT NOT NULL DEFAULT ''")
    await db.db.execute("DELETE FROM schema_migrations WHERE version = 106")
    await db.db.commit()
    await db.close()

    migrated = Database(db.db_path)
    await migrated.connect()
    try:
        columns = {row[1] for row in await migrated.db.execute_fetchall("PRAGMA table_info(cross_document_relations)")}
        relations = await SqliteRelationalStore(migrated).list_memory_relations((first.id,), _scope())
    finally:
        await migrated.close()
        await db.connect()

    assert "reason" not in columns
    assert [item.counterpart_of(first.id) for item in relations[first.id]] == [second.id]


@pytest.mark.asyncio
async def test_relation_needs_both_memories_visible_to_the_caller(db):
    visible = _memory("mem-rel-visible")
    private = _memory("mem-rel-private", visibility="private", owner_user_id=OTHER_USER_ID)
    await db.insert_memory(visible)
    await db.insert_memory(private)
    await _relate(db, visible, private, CONTRADICTS)

    as_caller = await db.list_memory_relations((visible.id,), _scope())
    as_owner = await db.list_memory_relations((visible.id,), _scope(OTHER_USER_ID))

    assert as_caller == {visible.id: ()}
    assert len(as_owner[visible.id]) == 1


@pytest.mark.asyncio
async def test_relation_stops_being_current_when_either_memory_changes(db):
    first, second = await _pair(db)

    await _change_content(db, second, "Payroll closes on the 26th.")
    after_content_change = await db.list_memory_relations((first.id,), _scope())
    await _change_content(db, second, second.content)
    await db.db.execute("UPDATE memories SET status = 'retired' WHERE id = ?", (first.id,))
    after_retirement = await db.list_memory_relations((second.id,), _scope())

    assert after_content_change == {first.id: ()}
    assert after_retirement == {second.id: ()}


@pytest.mark.asyncio
async def test_relations_per_memory_are_bounded_most_consequential_first(db):
    center = _memory("mem-center")
    await db.insert_memory(center)
    for index in range(MAX_RELATIONS_PER_MEMORY):
        other = _memory(f"mem-eq-{index:02d}")
        await db.insert_memory(other)
        await _relate(db, center, other, EQUIVALENT, decided_at=LATER)
    conflicting = _memory("mem-zz-conflict")
    await db.insert_memory(conflicting)
    await _relate(db, center, conflicting, CONTRADICTS)

    [*relations] = (await db.list_memory_relations((center.id,), _scope()))[center.id]

    assert len(relations) == MAX_RELATIONS_PER_MEMORY
    assert relations[0].label is CONTRADICTS


@pytest.mark.asyncio
async def test_source_refs_name_only_sources_the_caller_may_read(db):
    memory = _memory("mem-sourced")
    await db.insert_memory(memory)
    await _attach_source(db, memory.id, "src-wiki", "confluence")
    await _attach_source(db, memory.id, "src-private", "teams")
    await _attach_source(db, memory.id, "src-jira", "jira")
    await db.set_source_subscription("src-jira", LOCAL_DEV_USER_ID, False)

    refs = await SqliteRelationalStore(db).get_memory_source_refs_many((memory.id,), _scope())

    assert refs == {memory.id: (MemorySourceRef("src-wiki", "confluence", "Payroll wiki"),)}


@pytest.mark.asyncio
async def test_dismissal_hides_the_relation_until_either_memory_changes(db):
    first, second = await _pair(db)

    dismissal = await db.record_memory_relation_dismissal(
        memory_id=first.id,
        counterpart_memory_id=second.id,
        label=CONTRADICTS,
        expected_content_hash=first.content_hash,
        counterpart_expected_content_hash=second.content_hash,
        actor="reader-1",
        note="Different payroll areas.",
    )
    again = await db.record_memory_relation_dismissal(
        memory_id=second.id,
        counterpart_memory_id=first.id,
        label=CONTRADICTS,
        expected_content_hash=second.content_hash,
        counterpart_expected_content_hash=first.content_hash,
        actor="reader-2",
    )
    hidden = await db.list_memory_relations((first.id,), _scope())
    in_force = await db.list_active_memory_relation_dismissals(first.id, _scope(), limit=10)
    changed = await _change_content(db, second, "Payroll closes on the 26th.")
    await _relate_replacing(db, first, changed, CONTRADICTS)
    shown_again = await db.list_memory_relations((first.id,), _scope())

    assert again == dismissal
    assert hidden == {first.id: ()}
    assert [item.id for item in in_force] == [dismissal.id]
    assert len(shown_again[first.id]) == 1
    assert await db.list_active_memory_relation_dismissals(first.id, _scope(), limit=10) == ()
    [event] = await db.list_memory_audit_events(event_type="cross_document_relation_dismissed")
    assert event.actor_id == "reader-1"
    assert event.payload["dismissal_id"] == dismissal.id
    assert event.payload["label"] == CONTRADICTS.value


async def _relate_replacing(db: Database, first: Memory, second: Memory, label) -> None:
    low_id, high_id = pair_key(first.id, second.id)
    await db.db.execute(
        "DELETE FROM cross_document_relations WHERE memory_low_id = ? AND memory_high_id = ?",
        (low_id, high_id),
    )
    await _relate(db, first, second, label, times={first.id: LATER, second.id: EARLIER})


@pytest.mark.asyncio
async def test_dismissal_of_one_label_does_not_hide_another(db):
    first, second = await _pair(db)
    await db.record_memory_relation_dismissal(
        memory_id=first.id,
        counterpart_memory_id=second.id,
        label=CONTRADICTS,
        expected_content_hash=first.content_hash,
        counterpart_expected_content_hash=second.content_hash,
        actor="reader-1",
    )
    await _relate_replacing(db, first, second, UPDATES)

    relations = await db.list_memory_relations((first.id,), _scope())

    assert [item.label for item in relations[first.id]] == [UPDATES]


@pytest.mark.asyncio
async def test_dismissal_rejects_content_the_caller_did_not_see(db):
    first, second = await _pair(db)

    with pytest.raises(RelationDismissalConflict):
        await db.record_memory_relation_dismissal(
            memory_id=first.id,
            counterpart_memory_id=second.id,
            label=CONTRADICTS,
            expected_content_hash=first.content_hash,
            counterpart_expected_content_hash="stale-hash",
            actor="reader-1",
        )
    assert await db.db.execute_fetchall("SELECT 1 FROM cross_document_relation_dismissals") == []


@pytest.mark.asyncio
async def test_restore_undoes_the_dismissal_and_is_audited(db):
    first, second = await _pair(db)
    dismissal = await db.record_memory_relation_dismissal(
        memory_id=first.id,
        counterpart_memory_id=second.id,
        label=CONTRADICTS,
        expected_content_hash=first.content_hash,
        counterpart_expected_content_hash=second.content_hash,
        actor="reader-1",
    )

    restored = await db.restore_memory_relation_dismissals(
        memory_id=second.id,
        counterpart_memory_id=first.id,
        actor="reader-2",
    )
    restored_again = await db.restore_memory_relation_dismissals(
        memory_id=second.id,
        counterpart_memory_id=first.id,
        actor="reader-2",
    )

    assert [item.id for item in restored] == [dismissal.id]
    assert restored_again == ()
    assert len((await db.list_memory_relations((first.id,), _scope()))[first.id]) == 1
    [event] = await db.list_memory_audit_events(event_type="cross_document_relation_restored")
    assert event.actor_id == "reader-2"
    assert event.payload["dismissal_id"] == dismissal.id


def _stored(
    first: str,
    second: str,
    label: MemoryRelationLabel,
    times: Mapping[str, str] | None = None,
) -> CurrentMemoryRelation:
    low_id, high_id = pair_key(first, second)
    evidence_times = times or {}
    return CurrentMemoryRelation(
        memory_low_id=low_id,
        memory_high_id=high_id,
        label=label,
        low_content_hash="low",
        high_content_hash="high",
        low_evidence_time=evidence_times.get(low_id),
        high_evidence_time=evidence_times.get(high_id),
        decided_by=MemoryRelationDecider.CLASSIFIER,
        decided_at=EARLIER,
    )


def test_updates_of_one_day_is_ordered_by_instant_and_a_date_orders_only_by_date():
    morning, evening = "2026-08-01T08:00:00+00:00", "2026-08-01T19:30:00+00:00"

    assert _stored("mem-a", "mem-b", UPDATES, {"mem-a": morning, "mem-b": evening}).newer_memory_id == "mem-b"
    assert _stored("mem-a", "mem-b", UPDATES, {"mem-a": EARLIER, "mem-b": evening}).newer_memory_id == "mem-b"
    for low_time, high_time in ((morning, morning), (LATER, evening)):
        assert recorded_relation_label(UPDATES, "mem-a", "mem-b", low_time, high_time) is CONTRADICTS


class _VectorHits:
    def __init__(self, ids: list[str]) -> None:
        self.ids = ids

    def query(self, **_kwargs):
        return {"ids": [self.ids], "distances": [[0.01 for _ in self.ids]]}


async def _updated_pair(db: Database, older: Memory, newer: Memory) -> None:
    """Store ``older`` and ``newer`` with an ``updates`` relation; ``older`` has a source."""

    await db.insert_memory(older)
    await db.insert_memory(newer)
    await _relate(db, older, newer, UPDATES, times={older.id: EARLIER, newer.id: LATER})
    await _attach_source(db, older.id, "src-wiki", "confluence")


def _config(tmp_path: Path) -> AppConfig:
    config = AppConfig(base_dir=tmp_path / "apive")
    config.sync.worker_enabled = False
    return config


def _dismissal_path(memory_id: str, counterpart_id: str) -> str:
    return f"/api/v1/memories/{memory_id}/relations/{counterpart_id}/dismissal"


@pytest.mark.asyncio
async def test_admin_dismissal_needs_both_memories_visible(db, tmp_path):
    from apive.server.admin_api import create_admin_app

    visible = _memory("mem-admin-visible")
    private = _memory("mem-admin-private", visibility="private", owner_user_id=OTHER_USER_ID)
    await db.insert_memory(visible)
    await db.insert_memory(private)
    await _relate(db, visible, private, CONTRADICTS)
    app = create_admin_app(db=db, config=_config(tmp_path))
    with TestClient(app) as client:
        response = client.post(
            _dismissal_path(visible.id, private.id),
            json={
                "label": "contradicts",
                "expected_content_hash": visible.content_hash,
                "counterpart_expected_content_hash": private.content_hash,
            },
        )

    assert response.status_code == 404
    assert await db.db.execute_fetchall("SELECT 1 FROM cross_document_relation_dismissals") == []


