"""Schema-shape coverage for the real `projects` table and the
`sources.project_binding` column added alongside it.
"""

import sqlite3

import pytest
import pytest_asyncio

from apive.models import (
    SHARED_PROJECT_KEY,
    UNSORTED_PROJECT_KEY,
)
from apive.storage.database import Database


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "p4.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


async def _columns(database: Database, table: str) -> list[str]:
    cols: list[str] = []
    async with database.db.execute(f"PRAGMA table_info({table})") as cur:
        async for row in cur:
            cols.append(row[1])
    return cols


@pytest.mark.asyncio
async def test_projects_table_has_full_schema(db):
    cols = await _columns(db, "projects")
    assert set(cols) == {"id", "key", "name", "is_shared", "created_at"}


@pytest.mark.asyncio
async def test_reserved_rows_are_seeded(db):
    rows: list[dict] = []
    async with db.db.execute("SELECT id, key, name, is_shared FROM projects ORDER BY key") as cur:
        async for row in cur:
            rows.append(dict(row))
    by_key = {r["key"]: r for r in rows}
    assert SHARED_PROJECT_KEY in by_key
    assert by_key[SHARED_PROJECT_KEY]["is_shared"] == 1
    assert UNSORTED_PROJECT_KEY in by_key
    assert by_key[UNSORTED_PROJECT_KEY]["is_shared"] == 0


@pytest.mark.asyncio
async def test_key_is_unique(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.db.execute(
            "INSERT INTO projects (id, key, name, is_shared, created_at) VALUES (?, ?, ?, ?, datetime('now'))",
            ("proj-dup", SHARED_PROJECT_KEY, "Duplicate", 1),
        )


@pytest.mark.asyncio
async def test_sources_table_has_project_binding_column(db):
    cols = await _columns(db, "sources")
    assert "project_binding" in cols
