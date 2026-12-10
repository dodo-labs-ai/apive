"""The core's schema module on SQLite: its baseline, its migrations and its retired objects (OSS ADR 0063).

The history before the cut is one baseline at schema 138 (OSS ADR 0062).
Up to schema 138 the core's migrations also created and changed the Memory
tables, which the core no longer keeps, so it cannot replay them: a database
below the cut opens only after a release that still migrates them has
brought it there, a required upgrade stop. A new database gets the core
schema of the cut; one from that stop already records it. A core migration
after the cut changes core tables only, and each module records its own
migrations under its name.

A change to the core tables is a migration appended here, with
``python -m apive.storage.schema apive.storage.database.migrations:CORE``
rewriting ``core.lock.json`` and appending to ``core.sum`` beside this file.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from apive.source_types import address_key
from apive.storage.database.schema import _REINDEX_WRITE_REFUSAL_TRIGGERS, SCHEMA
from apive.storage.schema.retired import Retired
from apive.storage.schema.runner import Baseline, Migration, SchemaModule
from apive.storage.schema.sqlite import statements

CUT_SCHEMA_VERSION = 138
"""The core schema of the last release whose core kept the Memory tables."""

RETIRED: tuple[Retired, ...] = ()


def _index_stored_addresses(connection: sqlite3.Connection) -> None:
    rows = connection.execute(
        """SELECT input.source_unit_id, input.item_json, source.type
             FROM source_unit_inputs input JOIN sources source ON source.id = input.source_id"""
    ).fetchall()
    connection.executemany(
        "UPDATE source_unit_inputs SET address_key = ? WHERE source_unit_id = ?",
        [
            (address_key(str(source_type), str(json.loads(item).get("source_url") or "")), unit_id)
            for unit_id, item, source_type in rows
        ],
    )


CORE = SchemaModule(
    name="core",
    baseline=Baseline(
        CUT_SCHEMA_VERSION,
        "Baseline: the core schema of the cut, after which the core keeps no Memory table",
        steps=(*statements(SCHEMA), *_REINDEX_WRITE_REFUSAL_TRIGGERS),
        below=(
            f"Open it once with Apive 0.4.0b3, which brings it to schema {CUT_SCHEMA_VERSION}, "
            "then start this release again."
        ),
    ),
    migrations=(
        Migration(
            139,
            "Record the release that applied each migration",
            ["ALTER TABLE schema_migrations ADD COLUMN applied_by TEXT"],
        ),
        Migration(
            140,
            "Index each stored document by its normalised provider address",
            [
                "ALTER TABLE source_unit_inputs ADD COLUMN address_key TEXT",
                "CREATE INDEX idx_source_unit_inputs_address ON source_unit_inputs(address_key)",
                _index_stored_addresses,
            ],
        ),
    ),
    directory=Path(__file__).parent,
    retired=RETIRED,
    sources=(Path(__file__).parents[1],),
)


def latest_schema_version() -> int:
    """Return the newest core schema version this release migrates a database to."""
    return CORE.head
