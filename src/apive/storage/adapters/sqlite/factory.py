"""One construction point for the SQLite adapters bundle."""

from __future__ import annotations

from dataclasses import dataclass

from apive.storage.database import Database
from apive.storage.adapters.sqlite.passages import SqlitePassageStore
from apive.storage.adapters.sqlite.relational import SqliteRelationalStore

__all__ = ["SqliteAdapters", "build_sqlite_adapters"]


@dataclass(frozen=True)
class SqliteAdapters:
    """The core adapter handles bound to one datastore."""

    relational: SqliteRelationalStore
    passages: SqlitePassageStore


def build_sqlite_adapters(db: Database) -> SqliteAdapters:
    """Bind a Database into the core adapters."""
    return SqliteAdapters(
        relational=SqliteRelationalStore(db),
        passages=SqlitePassageStore(db),
    )
