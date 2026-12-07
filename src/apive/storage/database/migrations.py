"""The schema migrations of the SQLite database and the errors of an upgrade."""

from __future__ import annotations

import logging
from typing import Collection, Sequence

from apive.storage.recovery_points import (
    UpgradeError,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Migrations. Each entry: (version, description, [sql_statements])
#
# A migration applies in one transaction together with the row that records
# it: it either commits whole or leaves the database as it was, and a start
# after a failure or an interruption applies it again from the beginning.
#
# The history before the cut is one baseline entry (OSS ADR 0062, stage 2).
# Up to schema 138 the core's migrations also created and changed the Memory
# tables, which the core no longer keeps, so it cannot replay them: a
# database below the cut opens only after a release that still migrates
# them has brought it there, a required upgrade stop. A fresh database gets
# the core schema of the cut and the baseline entry. A core migration after
# the cut changes core tables only; a module records its own migrations
# under its name.
# ---------------------------------------------------------------------------

CUT_SCHEMA_VERSION = 138
"""The core schema of the last release whose core kept the Memory tables."""

MIGRATIONS: Sequence[tuple[int, str, list[str]]] = [
    (
        CUT_SCHEMA_VERSION,
        "Baseline: the core schema of the cut, after which the core keeps no Memory table",
        [],
    ),
]


def latest_schema_version() -> int:
    """Return the newest schema version this release migrates a database to."""
    return max(version for version, _description, _statements in MIGRATIONS)


def _pending_migration_versions(applied: Collection[int]) -> list[int]:
    return [version for version, _description, _statements in MIGRATIONS if version not in applied]


class MigrationFailed(UpgradeError):
    """A pending migration failed and was rolled back."""


class SchemaNewerThanRelease(UpgradeError):
    """The database records a migration this release does not know."""


class SchemaBelowUpgradeStop(UpgradeError):
    """The database is older than the cut, which this release cannot migrate from."""
