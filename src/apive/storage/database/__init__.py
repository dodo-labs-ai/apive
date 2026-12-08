"""The SQLite workspace database of the open-source core.

``Database`` is assembled in ``core`` from one mixin per storage domain. It
keeps no Memory table: the Memory module keeps its own (OSS ADR 0062), and
each module's migrations change only its tables (OSS ADR 0063).
"""

from apive.storage.database.core import Database
from apive.storage.database.migrations import CORE, CUT_SCHEMA_VERSION, latest_schema_version
from apive.storage.schema.runner import (
    MigrationFailed,
    SchemaBelowUpgradeStop,
    SchemaNewerThanRelease,
)

__all__ = [
    "CORE",
    "CUT_SCHEMA_VERSION",
    "Database",
    "MigrationFailed",
    "SchemaBelowUpgradeStop",
    "SchemaNewerThanRelease",
    "latest_schema_version",
]
