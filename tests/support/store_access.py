"""Store reads and writes only tests make.

Production reaches these rows through the operations that own them; a test
seeds or reads them directly. Each function is what the store's method of the
same name did before the store stopped exposing it.
"""

from __future__ import annotations

import json

from apive.models import SyncState
from apive.storage.database import Database


async def upsert_sync_state(db: Database, state: SyncState) -> None:
    async with db._write_lock:
        await db._upsert_sync_state_unlocked(state)
        await db.db.commit()


async def insert_sync_history(db: Database, source: str,
    status: str,
    docs_processed: int,
    docs_updated: int,
    docs_failed: int,
    memories_extracted: int,
    error_message: str | None,
    failed_docs: list | None,
    started_at: str,
    finished_at: str,
    run_id: str | None = None,
) -> None:
    async with db._write_lock:
        await db.db.execute(
            """INSERT INTO sync_history (
                source, status, docs_processed, docs_updated, docs_failed,
                memories_extracted, error_message, failed_docs,
                started_at, finished_at, run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                source,
                status,
                docs_processed,
                docs_updated,
                docs_failed,
                memories_extracted,
                error_message,
                json.dumps(failed_docs) if failed_docs else None,
                started_at,
                finished_at,
                run_id,
            ),
        )
        await db.db.commit()
