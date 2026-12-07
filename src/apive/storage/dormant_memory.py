"""Remove the Memory tables an earlier release left, when the core opens a database without the Memory module (OSS ADR 0062).

Up to core schema 138 the core kept the Memory tables. The open-source
edition no longer derives, searches or serves Memories, and keeps no Memory
schema. The first time the core opens such a database to migrate it, after
the recovery point it takes before an upgrade, it writes every Memory to an
export folder beside the database (``apive.storage.memory_export``) and then
drops the Memory tables, so no dormant row can block a core transaction.

Tables a Memory module has adopted, which its ledger entries record, are
that module's and stay, whichever ``Database`` opens the file; its own
``Database`` never removes them. The table list is the cut's, and it never changes.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from apive.storage.memory_export import export_memories

__all__ = ["MEMORY_TABLES_OF_THE_CUT", "holds_memory_tables", "remove_memory_tables"]

logger = logging.getLogger(__name__)

# Every Memory table of core schema 138, children first. Dropping a virtual
# FTS table drops its shadow tables with it.
MEMORY_TABLES_OF_THE_CUT = (
    "cross_document_relation_dismissals",
    "cross_document_relations",
    "memory_review_related_challengers",
    "memory_reviews",
    "review_vector_outbox",
    "lifecycle_vector_outbox",
    "lifecycle_reviews",
    "lifecycle_plans",
    "source_deletion_vector_outbox",
    "relation_discovery_work",
    "relation_run_relations",
    "relation_candidates",
    "relation_runs",
    "evidence_relations",
    "evidence_context_associations",
    "memory_unit_support_assertions",
    "evidence_references",
    "evidence_units",
    "source_derivation_work",
    "source_derivation_batches",
    "source_derivation_attempts",
    "source_access_transition_memory_map",
    "memory_audit_events",
    "memory_entities",
    "memory_sources",
    "memories_fts",
    "memory_search_metadata_fts",
    "memory_search_metadata_alias_fts",
    "memory_search_metadata_trigram",
    "entity_alias_search_fts",
    "entity_aliases",
    "entities",
    "memories",
)


async def holds_memory_tables(connection: Any) -> bool:
    """Whether the database holds Memory tables of the cut that no Memory module owns.

    A Memory module records its migrations under its own name in the ledger;
    tables it has adopted are its own, and the core leaves them alone.
    """
    async with connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memories'") as cursor:
        if await cursor.fetchone() is None:
            return False
    async with connection.execute("SELECT 1 FROM schema_migrations WHERE module = 'memory' LIMIT 1") as cursor:
        return await cursor.fetchone() is None


def _export_folder(db_path: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(db_path).expanduser().resolve().parent / "memory-export" / stamp


async def remove_memory_tables(connection: Any, db_path: str) -> Path | None:
    """Export the Memories the database holds, then drop the Memory tables; return the export folder.

    The export is written first and the tables are dropped in one
    transaction afterwards, so a failure leaves the tables in place for the
    next start. A database without Memories is not exported.
    """
    async with connection.execute("SELECT COUNT(*) FROM memories") as cursor:
        row = await cursor.fetchone()
    count = int(row[0]) if row else 0
    folder = None
    if count:
        folder = _export_folder(db_path)
        await asyncio.to_thread(export_memories, db_path, folder)
    # Dropping a table deletes its rows first; the tables name each other,
    # so the drop runs without foreign key enforcement, which a transaction
    # cannot change.
    await connection.execute("PRAGMA foreign_keys = OFF")
    try:
        await connection.execute("BEGIN IMMEDIATE")
        try:
            for table in MEMORY_TABLES_OF_THE_CUT:
                await connection.execute(f"DROP TABLE IF EXISTS {table}")
            await connection.commit()
        except BaseException:
            await connection.rollback()
            raise
    finally:
        await connection.execute("PRAGMA foreign_keys = ON")
    if count:
        logger.warning(
            "Removed the %d Memories an earlier release kept: this edition does not derive, search or serve "
            "Memories. They are exported to %s.",
            count,
            folder,
        )
    else:
        logger.info("Removed the empty Memory tables an earlier release kept.")
    return folder
