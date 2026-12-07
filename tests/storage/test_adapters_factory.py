"""build_sqlite_adapters binds a Database into the core adapters."""

from __future__ import annotations

import pytest

from apive.storage.database import Database
from apive.storage.adapters.sqlite.factory import build_sqlite_adapters


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "factory.db"))
    await database.connect()
    yield database
    await database.close()


@pytest.mark.asyncio
async def test_the_adapters_are_bound_to_the_database(db):
    adapters = build_sqlite_adapters(db)
    assert adapters.relational._db is db
    assert adapters.passages._db is db
