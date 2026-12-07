# tests/storage/test_visibility_migrations.py
from datetime import datetime, timezone

import pytest
from apive.models import SyncState
from apive.storage.database import Database


async def _columns(db, table):
    cols = []
    async with db.db.execute(f"PRAGMA table_info({table})") as cur:
        async for row in cur:
            cols.append(row[1])
    return cols


async def _indexes(db):
    names = []
    async with db.db.execute("PRAGMA index_list(memories)") as cur:
        async for row in cur:
            names.append(row[1])
    return names




@pytest.mark.asyncio
async def test_fresh_schema_has_durable_source_activity_admission(tmp_path):
    db = Database(str(tmp_path / "source-activity.db"))
    await db.connect()
    try:
        source_columns = await _columns(db, "sources")
        activity_columns = await _columns(db, "source_activity_leases")
        assert "activity_epoch" not in source_columns
        assert activity_columns == [
            "id",
            "source_id",
            "kind",
            "capability",
            "lease_until",
            "created_at",
            "updated_at",
        ]
    finally:
        await db.close()




@pytest.mark.asyncio
async def test_agent_concept_rebuild_restores_foreign_key_enforcement(tmp_path):
    db = Database(str(tmp_path / "foreign-keys.db"))
    await db.connect()
    try:
        async with db.db.execute("PRAGMA foreign_keys") as cursor:
            row = await cursor.fetchone()
        assert row is not None
        assert row[0] == 1

        await db.upsert_source(
            "src-cascade",
            "confluence",
            "Cascade Source",
            "{}",
            "workspace",
            "dev",
        )
        run = await db.enqueue_source_sync_run(
            source_id="src-cascade",
            trigger="manual",
        )
        leased = await db.lease_next_source_sync_run(worker_id="test-worker")
        assert leased is not None and leased.run_id == run.run_id
        assert await db.complete_source_sync_run(
            run.run_id,
            worker_id="test-worker",
            lease_attempt_count=leased.lease_attempt_count,
            final_state=SyncState(
                source="src-cascade",
                last_sync_at=datetime.now(timezone.utc),
                last_sync_status="success",
            ),
        )
        await db.db.execute("DELETE FROM sources WHERE id = ?", ("src-cascade",))
        await db.db.commit()
        assert await db.get_source_sync_run(run.run_id) is None
    finally:
        await db.close()




