"""The SQLite workspace database of the open-source core.

``Database`` is assembled in ``core`` from one mixin per storage domain. It
keeps no Memory table: the Memory module keeps its own (OSS ADR 0062).
"""

from apive.storage.database.core import Database
from apive.storage.database.migrations import (
    CUT_SCHEMA_VERSION,
    MIGRATIONS,
    MigrationFailed,
    SchemaBelowUpgradeStop,
    SchemaNewerThanRelease,
    latest_schema_version,
)
from apive.storage.database.schema import SCHEMA

__all__ = [
    "CUT_SCHEMA_VERSION",
    "Database",
    "MIGRATIONS",
    "MigrationFailed",
    "SCHEMA",
    "SchemaBelowUpgradeStop",
    "SchemaNewerThanRelease",
    "latest_schema_version",
]
