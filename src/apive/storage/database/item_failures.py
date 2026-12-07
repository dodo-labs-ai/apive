"""The Source item-failure ledger."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Collection

from apive.models import (
    ContentItem,
)
from apive.sources.activity import (
    SourceActivityLease,
)
from apive.sources.item_failures import SourceItemFailure


from apive.storage.database.rows import (
    _non_empty_string,
)

logger = logging.getLogger(__name__)



class ItemFailuresMixin:
    """The ``Database`` methods of: the Source item-failure ledger."""


    async def upsert_source_item_failure(
        self,
        failure: SourceItemFailure,
        *,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        """Insert the ledger row, or replace the Document's row in its Source, while ``source_activity`` is current."""

        async with self._write_lock:
            try:
                await self._assert_source_activity_fence_unlocked(failure.source_id, source_activity)
                await self._upsert_source_item_failure_unlocked(failure)
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def _upsert_source_item_failure_unlocked(self, failure: SourceItemFailure) -> None:
        await self.db.execute(
            """INSERT INTO source_item_failures (
                   source_id, document_id, source_unit_id, title, stage,
                   error_code, error_class, message, retryable, release,
                   failures_in_release, item_json, first_failed_at, last_failed_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(source_id, document_id) DO UPDATE SET
                   source_unit_id = excluded.source_unit_id,
                   title = excluded.title,
                   stage = excluded.stage,
                   error_code = excluded.error_code,
                   error_class = excluded.error_class,
                   message = excluded.message,
                   retryable = excluded.retryable,
                   release = excluded.release,
                   failures_in_release = excluded.failures_in_release,
                   item_json = excluded.item_json,
                   first_failed_at = excluded.first_failed_at,
                   last_failed_at = excluded.last_failed_at""",
            (
                failure.source_id,
                failure.document_id,
                failure.source_unit_id,
                failure.title,
                failure.stage,
                failure.error_code,
                failure.error_class,
                failure.message,
                int(failure.retryable),
                failure.release,
                failure.failures_in_release,
                (
                    json.dumps(failure.item.to_payload(), sort_keys=True, separators=(",", ":"))
                    if failure.item is not None
                    else None
                ),
                failure.first_failed_at.isoformat(),
                failure.last_failed_at.isoformat(),
            ),
        )

    async def list_source_item_failures(
        self,
        *,
        source_id: str | None = None,
    ) -> tuple[SourceItemFailure, ...]:
        """The ledger rows of one Source, or of every Source, ordered by Source and Document."""

        if source_id is None:
            rows = await self.db.execute_fetchall(
                "SELECT * FROM source_item_failures ORDER BY source_id, document_id"
            )
        else:
            rows = await self.db.execute_fetchall(
                "SELECT * FROM source_item_failures WHERE source_id = ? ORDER BY document_id",
                (source_id,),
            )
        return tuple(
            SourceItemFailure(
                source_id=str(row["source_id"]),
                document_id=str(row["document_id"]),
                stage=str(row["stage"]),
                error_class=str(row["error_class"]),
                message=str(row["message"]),
                retryable=bool(row["retryable"]),
                release=str(row["release"]),
                failures_in_release=int(row["failures_in_release"]),
                first_failed_at=datetime.fromisoformat(str(row["first_failed_at"])),
                last_failed_at=datetime.fromisoformat(str(row["last_failed_at"])),
                title=_non_empty_string(row["title"]),
                error_code=_non_empty_string(row["error_code"]),
                source_unit_id=_non_empty_string(row["source_unit_id"]),
                item=(
                    ContentItem.from_payload(json.loads(row["item_json"]))
                    if row["item_json"] is not None
                    else None
                ),
            )
            for row in rows
        )

    async def delete_source_item_failures(
        self,
        source_id: str,
        document_ids: Collection[str],
        *,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        """Delete the ledger rows of these Documents of the Source while ``source_activity`` is current."""

        document_ids = tuple(dict.fromkeys(document_ids))
        if not document_ids:
            return
        async with self._write_lock:
            try:
                await self._assert_source_activity_fence_unlocked(source_id, source_activity)
                for chunk_start in range(0, len(document_ids), 500):
                    chunk = document_ids[chunk_start : chunk_start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    await self.db.execute(
                        f"DELETE FROM source_item_failures WHERE source_id = ? AND document_id IN ({placeholders})",
                        (source_id, *chunk),
                    )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

