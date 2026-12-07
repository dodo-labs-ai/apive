"""The SQLite workspace database of the open-source core.

``Database`` is assembled in ``core`` from one mixin per storage domain; the
Memory domains live under ``memory`` until stage 2 of OSS ADR 0062 moves them
to the Memory module.
"""

from apive.storage.database.core import Database
from apive.storage.database.migrations import (
    MIGRATIONS,
    MigrationFailed,
    SchemaNewerThanRelease,
    latest_schema_version,
)
from apive.storage.database.schema import SCHEMA

__all__ = [
    "Database",
    "MIGRATIONS",
    "MigrationFailed",
    "SCHEMA",
    "SchemaNewerThanRelease",
    "latest_schema_version",
]
