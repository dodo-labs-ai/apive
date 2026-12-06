"""SQLite/FTS5/Chroma implementations of the storage adapters protocols."""

from __future__ import annotations

from apive.storage.adapters.sqlite.factory import SqliteAdapters, build_sqlite_adapters
from apive.storage.adapters.sqlite.keyword import SqliteKeywordSearch
from apive.storage.adapters.sqlite.passages import SqlitePassageStore
from apive.storage.adapters.sqlite.relational import SqliteRelationalStore
from apive.storage.adapters.sqlite.vector import SqlitePassageVectorStore, SqliteVectorStore

__all__ = [
    "SqliteAdapters",
    "build_sqlite_adapters",
    "SqliteKeywordSearch",
    "SqlitePassageStore",
    "SqlitePassageVectorStore",
    "SqliteRelationalStore",
    "SqliteVectorStore",
]
