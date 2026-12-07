from tests.support import store_access
from dataclasses import replace
import pytest
from tests.storage.test_evidence_unit_support import (
    db as db,
    _seed_complete_unit_support,
)
@pytest.mark.asyncio
async def test_reused_evidence_preserves_creation_run(db):
    _, unit_id, _, _ = await _seed_complete_unit_support(db)
    unit = await db.get_evidence_unit(unit_id)
    await db.db.execute(
        "UPDATE evidence_units SET extractor_run_id = 'run-v1' WHERE id = ?", (unit_id,)
    )
    await db.db.commit()
    await store_access.upsert_evidence_unit(db, replace(unit, extractor_run_id="run-v2"))
    stored = await db.get_evidence_unit(unit_id)
    assert stored.extractor_run_id == "run-v1"
    assert stored.doc_revision_id == "unitrev-1"


@pytest.mark.asyncio
async def test_historical_projection_uses_manifest_not_current_observation_pointer(db):
    await _seed_complete_unit_support(db)
    await db.db.execute(
        "UPDATE source_observations SET current_revision_id = NULL WHERE id = 'obs-primary'"
    )
    await db.db.commit()
    projection = await db.get_source_unit_revision_projection("unit-1", "unitrev-1")
    assert {r.id for r in projection.observation_revisions} == {"obsrev-primary", "obsrev-required"}
    with pytest.raises(ValueError, match="manifest is incomplete"):
        await db.get_current_source_unit_projection("unit-1")
    assert await db.get_source_unit_revision_projection("wrong-unit", "unitrev-1") is None


@pytest.mark.asyncio
async def test_schema_upgrade_leaves_legacy_validation_unknown(db):
    await _seed_complete_unit_support(db)
    rows = await db.db.execute_fetchall("SELECT validation_plan_id FROM memory_unit_support_assertions")
    assert rows and all(row["validation_plan_id"] is None for row in rows)


@pytest.mark.asyncio
async def test_existing_database_upgrade_preserves_support_and_evidence(db):
    import sqlite3

    await _seed_complete_unit_support(db)
    before = [tuple(row) for row in await db.db.execute_fetchall("SELECT * FROM evidence_units")]
    await db.close()
    with sqlite3.connect(db.db_path) as connection:
        connection.execute("ALTER TABLE memory_unit_support_assertions DROP COLUMN validation_plan_id")
        connection.execute("DELETE FROM schema_migrations WHERE version = 93")
    await db.connect()
    assert [tuple(row) for row in await db.db.execute_fetchall("SELECT * FROM evidence_units")] == before
    [support] = await db.db.execute_fetchall("SELECT active, validation_plan_id FROM memory_unit_support_assertions")
    assert support["active"] == 1 and support["validation_plan_id"] is None
    await db.close()
    await db.connect()
    assert len(await db.db.execute_fetchall("SELECT * FROM memory_unit_support_assertions")) == 1


