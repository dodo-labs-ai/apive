"""Vector index records, rebuild leases and passage vector tasks."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Mapping, Sequence

from apive.storage import passages as passage_rows
from apive.storage.vector_corpora import PASSAGE_CORPUS
from apive.storage.vector_index_errors import (
    REINDEX_IN_PROGRESS,
    REINDEX_NOT_REQUIRED,
    REINDEX_NOT_REQUIRED_MESSAGE,
    VectorReindexRefused,
)


from apive.storage.database.rows import (
    _CORPUS_CHANGED,
    _now_iso,
    _utc_iso,
    _vector_index_from_row,
)

logger = logging.getLogger(__name__)



class VectorIndexesMixin:
    """The ``Database`` methods of: vector index records, rebuild leases and passage vector tasks."""


    async def get_active_vector_index(self) -> dict[str, Any] | None:
        """Return the Memory vector index in use, or ``None`` when there is none."""
        async with self._index_activation:
            return await self._one_vector_index("state = 'active'")

    async def get_vector_index(self, index_id: str) -> dict[str, Any] | None:
        return await self._one_vector_index("id = ?", (index_id,))

    async def get_latest_vector_reindex(self) -> dict[str, Any] | None:
        """Return the most recent rebuild of the vector index, whatever became of it."""
        async with self._index_activation:
            return await self._one_vector_index("started_at IS NOT NULL ORDER BY started_at DESC, rowid DESC")

    async def list_vector_indexes(self, state: str) -> list[dict[str, Any]]:
        async with self.db.execute(
            "SELECT * FROM vector_indexes WHERE state = ? ORDER BY created_at, rowid",
            (state,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [_vector_index_from_row(row, await self._vector_index_collections(str(row["id"]))) for row in rows]

    async def _vector_index_collections(self, index_id: str) -> dict[str, dict[str, Any]]:
        async with self.db.execute(
            "SELECT corpus, collection_name, item_count, vector_count FROM vector_index_collections WHERE index_id = ?",
            (index_id,),
        ) as cursor:
            return {
                str(row["corpus"]): {
                    "collection_name": str(row["collection_name"]),
                    "item_count": row["item_count"],
                    "vector_count": int(row["vector_count"]),
                }
                async for row in cursor
            }

    async def _record_vector_index_collections_unlocked(
        self, index_id: str, collections: Mapping[str, Mapping[str, Any]],
    ) -> None:
        await self.db.executemany(
            """INSERT INTO vector_index_collections (index_id, corpus, collection_name, item_count, vector_count)
               VALUES (?, ?, ?, ?, ?)""",
            [
                (
                    index_id,
                    corpus,
                    str(collection["collection_name"]),
                    collection.get("item_count"),
                    int(collection.get("vector_count") or 0),
                )
                for corpus, collection in collections.items()
            ],
        )

    async def vector_reindex_running(self) -> bool:
        """Whether a rebuild of the vector index holds a current lease."""
        return await self._vector_reindex_running_unlocked()

    async def _vector_reindex_running_unlocked(self) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM vector_indexes WHERE state = 'building' AND lease_expires_epoch > ?",
            (int(time.time()),),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def _one_vector_index(self, where: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        async with self.db.execute(f"SELECT * FROM vector_indexes WHERE {where} LIMIT 1", params) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return _vector_index_from_row(row, await self._vector_index_collections(str(row["id"])))

    async def record_active_vector_index(self, record: Mapping[str, Any]) -> bool:
        """Record ``record`` as the index in use of an installation that has none.

        Returns False, recording nothing, when an index is already in use.
        """
        async with self._write_lock:
            try:
                recorded = await self._insert_active_vector_index_unlocked(record)
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
            if recorded:
                await self.commit_manifest()
            return recorded

    async def _insert_active_vector_index_unlocked(self, record: Mapping[str, Any]) -> bool:
        async with self.db.execute("SELECT 1 FROM vector_indexes WHERE state = 'active'") as cursor:
            if await cursor.fetchone() is not None:
                return False
        now = _now_iso()
        await self.db.execute(
            """INSERT INTO vector_indexes (
                   id, fingerprint, state, adopted, dimension, profile_json, created_at, activated_at
               ) VALUES (?, ?, 'active', ?, ?, ?, ?, ?)""",
            (
                record["id"],
                record["fingerprint"],
                1 if record.get("adopted") else 0,
                record["dimension"],
                json.dumps(record.get("profile") or {}, sort_keys=True),
                now,
                now,
            ),
        )
        await self._record_vector_index_collections_unlocked(str(record["id"]), record["collections"])
        return True

    async def start_vector_reindex(
        self,
        record: Mapping[str, Any],
        *,
        lease_seconds: int,
    ) -> dict[str, Any]:
        """Admit a rebuild of the vector index and record the index it builds.

        A rebuild is admitted only when no other rebuild holds a current lease,
        the index in use is not already the one the rebuild would build (an
        index built with the same fingerprint, or one held in the collection
        the rebuild would fill), and no Source activity is running. The three
        are checked and the new index is recorded in one transaction, so a
        Source activity admitted afterwards sees the rebuild, and a rebuild
        decided on before another one ended never builds over its result.
        Raises ``VectorReindexRefused`` otherwise. A rebuild whose lease has
        run out was interrupted and is recorded as failed. ``record["runner"]``
        names the process that runs the rebuild.
        """
        now = _now_iso()
        now_epoch = int(time.time())
        async with self._write_lock:
            await self.db.execute("BEGIN IMMEDIATE")
            try:
                await self._fail_interrupted_vector_reindex_unlocked(now=now, now_epoch=now_epoch)
                async with self.db.execute("SELECT 1 FROM vector_indexes WHERE state = 'building'") as cursor:
                    if await cursor.fetchone() is not None:
                        raise VectorReindexRefused(
                            REINDEX_IN_PROGRESS,
                            "The Memory vector index is already being rebuilt.",
                        )
                async with self.db.execute(
                    """SELECT 1 FROM vector_indexes i
                        WHERE i.state = 'active'
                          AND ((i.fingerprint = ? AND i.adopted = 0) OR EXISTS (
                              SELECT 1 FROM vector_index_collections c
                               WHERE c.index_id = i.id AND c.collection_name IN (SELECT value FROM json_each(?))
                          ))""",
                    (
                        record["fingerprint"],
                        json.dumps([collection["collection_name"] for collection in record["collections"].values()]),
                    ),
                ) as cursor:
                    if await cursor.fetchone() is not None:
                        raise VectorReindexRefused(REINDEX_NOT_REQUIRED, REINDEX_NOT_REQUIRED_MESSAGE)
                async with self.db.execute(
                    "SELECT 1 FROM source_activity_leases WHERE lease_until > ? LIMIT 1",
                    (_utc_iso(None),),
                ) as cursor:
                    if await cursor.fetchone() is not None:
                        raise VectorReindexRefused(
                            "sync_in_progress",
                            "A Source is syncing. Rebuild the vector index once no Source is syncing.",
                        )
                await self.db.execute(
                    """INSERT INTO vector_indexes (
                           id, fingerprint, state, adopted, dimension, profile_json,
                           binding_slot, binding_saved_at, lease_expires_epoch, runner_json, created_at, started_at
                       ) VALUES (?, ?, 'building', 0, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        record["id"],
                        record["fingerprint"],
                        record["dimension"],
                        json.dumps(record.get("profile") or {}, sort_keys=True),
                        record["binding_slot"],
                        record.get("binding_saved_at"),
                        now_epoch + max(1, lease_seconds),
                        json.dumps(record["runner"], sort_keys=True) if record.get("runner") else None,
                        now,
                        now,
                    ),
                )
                await self._record_vector_index_collections_unlocked(str(record["id"]), record["collections"])
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        started = await self.get_vector_index(str(record["id"]))
        assert started is not None
        return started

    async def fail_interrupted_vector_reindex(self) -> dict[str, Any] | None:
        """Record a rebuild whose lease has run out as failed, and return it."""
        async with self._write_lock:
            try:
                interrupted = await self._fail_interrupted_vector_reindex_unlocked(
                    now=_now_iso(),
                    now_epoch=int(time.time()),
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return None if interrupted is None else await self.get_vector_index(interrupted)

    async def _fail_interrupted_vector_reindex_unlocked(self, *, now: str, now_epoch: int) -> str | None:
        async with self.db.execute(
            "SELECT id FROM vector_indexes WHERE state = 'building' AND lease_expires_epoch <= ?",
            (now_epoch,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        await self.db.execute(
            """UPDATE vector_indexes
                  SET state = 'failed', error_code = 'interrupted', finished_at = ?,
                      lease_expires_epoch = NULL
                WHERE id = ?""",
            (now, row["id"]),
        )
        return str(row["id"])

    async def renew_vector_reindex(
        self,
        index_id: str,
        *,
        lease_seconds: int,
        corpus: str | None = None,
        item_count: int | None = None,
        vector_count: int | None = None,
    ) -> bool:
        """Extend the lease of a running rebuild and record how far it is with ``corpus``.

        Returns False when the rebuild no longer holds its lease: it ran out, or
        the rebuild was recorded as failed.
        """
        now_epoch = int(time.time())
        async with self._write_transaction():
            cursor = await self.db.execute(
                """UPDATE vector_indexes SET lease_expires_epoch = ?
                    WHERE id = ? AND state = 'building' AND lease_expires_epoch > ?""",
                (now_epoch + max(1, lease_seconds), index_id, now_epoch),
            )
            renewed = cursor.rowcount == 1
            if renewed and corpus is not None:
                await self.db.execute(
                    """UPDATE vector_index_collections
                          SET item_count = COALESCE(?, item_count), vector_count = COALESCE(?, vector_count)
                        WHERE index_id = ? AND corpus = ?""",
                    (item_count, vector_count, index_id, corpus),
                )
            await self.db.commit()
            return renewed

    async def fail_vector_reindex(self, index_id: str, *, error_code: str) -> bool:
        """Record a running rebuild as failed. The index in use is not touched."""
        async with self._write_transaction():
            cursor = await self.db.execute(
                """UPDATE vector_indexes
                      SET state = 'failed', error_code = ?, finished_at = ?, lease_expires_epoch = NULL
                    WHERE id = ? AND state = 'building'""",
                (error_code, _now_iso(), index_id),
            )
            await self.db.commit()
            return cursor.rowcount == 1

    async def activate_vector_index(
        self,
        index_id: str,
        *,
        vector_counts: Mapping[str, int],
        promote_candidate: Mapping[str, Any] | None = None,
        keep_previous_index: bool = False,
    ) -> str | None:
        """Put a verified index into use, in one transaction, and end its rebuild.

        The index in use until now is retired and the built index takes its
        place. ``promote_candidate`` names the embedding candidate the index
        was built for (``updated_at``, ``state``, ``validation``): it becomes
        the active embedding binding in the same transaction, so the binding
        in use and the index in use never disagree.

        Returns ``None`` when the switch was made, and otherwise the code of
        why nothing changed: the rebuild lost its lease, the candidate was
        saved again, or the item count of a corpus of ``vector_counts`` (the
        searchable Memories, the Source Passages) is no longer the one the
        rebuild verified for it.
        """
        now_epoch = int(time.time())
        now = _now_iso()
        async with self._index_activation, self._write_lock:
            await self.db.execute("BEGIN IMMEDIATE")
            try:
                refusal = await self._activate_vector_index_unlocked(
                    index_id,
                    vector_counts=vector_counts,
                    promote_candidate=promote_candidate,
                    now=now,
                    now_epoch=now_epoch,
                )
                if refusal is None:
                    # Publish while the switch can still roll back. A restart reconciles
                    # the manifest with SQLite before any retired collection is removed.
                    await self.commit_manifest(increment_generation=True, keep_previous_index=keep_previous_index)
                    await self.db.commit()
                else:
                    await self.db.rollback()
            except BaseException:
                await self.db.rollback()
                raise
        return refusal

    async def _vector_corpus_item_count_unlocked(self, corpus: str) -> int:
        """How many vectors the ``corpus`` collection of a complete index holds."""
        if corpus == PASSAGE_CORPUS:
            return await passage_rows.count_passages(self.db)
        for participant in self._participants:
            size = await participant.vector_corpus_size(corpus)
            if size is not None:
                return size
        raise ValueError(f"No vector corpus is named {corpus!r}")

    async def _activate_vector_index_unlocked(
        self,
        index_id: str,
        *,
        vector_counts: Mapping[str, int],
        promote_candidate: Mapping[str, Any] | None,
        now: str,
        now_epoch: int,
    ) -> str | None:
        async with self.db.execute(
            "SELECT 1 FROM vector_indexes WHERE id = ? AND state = 'building' AND lease_expires_epoch > ?",
            (index_id, now_epoch),
        ) as cursor:
            if await cursor.fetchone() is None:
                return "reindex_lease_lost"
        for corpus, vector_count in vector_counts.items():
            if await self._vector_corpus_item_count_unlocked(corpus) != vector_count:
                return _CORPUS_CHANGED[corpus]
        if promote_candidate is not None and not await self._promote_model_candidate_unlocked(
            "embedding",
            updated_at=promote_candidate["updated_at"],
            state=promote_candidate["state"],
            validation=promote_candidate["validation"],
        ):
            return "candidate_changed"
        await self.db.execute(
            "UPDATE vector_indexes SET state = 'retired', finished_at = ? WHERE state = 'active'",
            (now,),
        )
        await self.db.execute(
            """UPDATE vector_indexes
                  SET state = 'active', error_code = NULL, lease_expires_epoch = NULL, finished_at = ?, activated_at = ?
                WHERE id = ?""",
            (now, now, index_id),
        )
        await self.db.executemany(
            """UPDATE vector_index_collections SET item_count = ?, vector_count = ?
                WHERE index_id = ? AND corpus = ?""",
            [(count, count, index_id, corpus) for corpus, count in vector_counts.items()],
        )
        return None

    async def complete_passage_vector_tasks(self, passage_ids: Sequence[str], *, read_at: str) -> None:
        """Record the vector work of ``passage_ids`` as done, unless a write queued it again since ``read_at``.

        ``read_at`` is a ``SqlitePassageStore.read_time`` taken before the drain
        read the passages it wrote vectors for.
        """
        async with self._write_transaction():
            await passage_rows.complete_vector_tasks(self.db, passage_ids, read_at=read_at)
            await self.db.commit()

    async def fail_passage_vector_task(
        self, passage_id: str, *, error: str, next_attempt_at: str, read_at: str,
    ) -> None:
        """Record a failed attempt at one passage's vector work, to be retried at ``next_attempt_at``."""
        async with self._write_transaction():
            await passage_rows.fail_vector_task(
                self.db, passage_id, error=error, next_attempt_at=next_attempt_at, read_at=read_at,
            )
            await self.db.commit()

    async def delete_vector_index(self, index_id: str) -> None:
        """Forget an index that is not in use, once its vectors are deleted."""
        async with self._write_transaction():
            await self.db.execute(
                "DELETE FROM vector_indexes WHERE id = ? AND state IN ('retired', 'failed')",
                (index_id,),
            )
            await self.db.commit()

