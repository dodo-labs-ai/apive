"""Source removal and Source artifact cleanup."""

from __future__ import annotations

import logging

from apive.models import (
    SourceArtifactCleanupTask,
    SourceDeletionResult,
    source_artifact_cleanup_task_id,
)
from apive.sources.activity import (
    SourceActivityLease,
)
from apive.storage import passages as passage_rows


from apive.storage.database.migrations import (
    _SOURCE_PASSAGES_MIGRATION,
)
from apive.storage.database.rows import (
    _now_iso,
    _parse_dt,
)

logger = logging.getLogger(__name__)



class SourceRemovalMixin:
    """The ``Database`` methods of: source removal and Source artifact cleanup."""

    async def delete_source_cascade(
        self,
        source_id: str,
        *,
        source_activity: SourceActivityLease | None = None,
    ) -> SourceDeletionResult:
        """Retire a Source and return Memories retired by last-support loss.

        The Source row, its Source Units with their stored input, its Evidence
        Units and their lineage stay as immutable history; its active Support
        is removed. Document rows stay: a row this Source wrote last names a
        Source that still holds the Document, when one does. Its Projection
        Scope transitions and their member rows are deleted. A missing or
        already retired Source retires nothing. A Source with a sync run, a
        local agent job or an access transition still open is refused with a
        ``ValueError`` naming that work.
        """

        async with self._write_lock:
            try:
                await self._assert_source_activity_fence_unlocked(source_id, source_activity)
                result = await self._retire_source_unlocked(source_id)
                await self._assert_source_activity_fence_unlocked(source_id, source_activity)
                await self.db.commit()
                return result
            except Exception:
                await self.db.rollback()
                raise

    async def _retire_source_unlocked(self, source_id: str) -> SourceDeletionResult:
        """Retire one Source inside the transaction the caller holds.

        This is the relational part of ``delete_source_cascade``: it neither
        takes the write lock nor commits. Each storage participant releases
        what it derived from the Source in the same transaction, after the
        Documents the Source wrote last are handed to a surviving Source; the
        Memory participant retires the Memories left without Support. A missing or already retired
        Source retires nothing. A Source with open work (a sync run pending or
        running, a local agent job queued or leased, or an access transition
        queued, running or failed) is refused with a ``ValueError`` naming that
        work, before anything changes.

        Migrations 131 and 135 also run this core, for the agent-session
        Sources and for the Sources of the type the documentation website
        replaced still active on an older database. A schema change to a table
        it reads or writes must keep both migrations replayable, from schemas
        130 and 134.
        """
        source_lock = await self.db.execute(
            "UPDATE sources SET status = status WHERE id = ?",
            (source_id,),
        )
        if source_lock.rowcount != 1:
            return SourceDeletionResult(
                retired_memory_ids=(),
                retired_search_cleanup_required=False,
            )
        async with self.db.execute(
            "SELECT status FROM sources WHERE id = ?",
            (source_id,),
        ) as cursor:
            source = await cursor.fetchone()
        if source is not None and str(source["status"]) == "retired":
            return SourceDeletionResult(
                retired_memory_ids=(),
                retired_search_cleanup_required=False,
            )

        active_work_queries = (
            (
                "source sync run already active",
                "SELECT run_id AS id FROM source_sync_runs "
                "WHERE source_id = ? AND status IN ('pending', 'running') LIMIT 1",
            ),
            (
                "local agent job already active",
                "SELECT job_id AS id FROM local_agent_jobs "
                "WHERE source_id = ? AND status IN ('queued', 'leased') LIMIT 1",
            ),
            (
                "source access transition already active",
                "SELECT operation_id AS id FROM source_access_transitions "
                "WHERE source_id = ? AND status IN ('queued', 'running', 'failed') LIMIT 1",
            ),
        )
        for message, query in active_work_queries:
            async with self.db.execute(query, (source_id,)) as cursor:
                active = await cursor.fetchone()
            if active is not None:
                raise ValueError(f"{message}: {active['id']}")

        source_document_rows = await self.db.execute_fetchall(
            "SELECT doc_id FROM documents WHERE source = ?",
            (source_id,),
        )
        surviving_document_sources: dict[str, str] = {}
        for row in source_document_rows:
            doc_id = str(row["doc_id"])
            surviving_source = await self._document_surviving_source_unlocked(
                doc_id,
                excluding_source_id=source_id,
            )
            if surviving_source is not None:
                surviving_document_sources[doc_id] = surviving_source
        now = _now_iso()
        for doc_id, surviving_source in surviving_document_sources.items():
            await self.db.execute(
                "UPDATE documents SET source = ? WHERE doc_id = ? AND source = ?",
                (surviving_source, doc_id, source_id),
            )
        retired_ids: list[str] = []
        for participant in self._participants:
            retired_ids.extend(await participant.source_retiring(source_id, now=now))

        await self.db.execute(
            """UPDATE sources
                  SET status = 'retired', sync_schedule_enabled = 0,
                      sync_schedule_next_at = NULL, doc_count = 0
                WHERE id = ?""",
            (source_id,),
        )
        if _SOURCE_PASSAGES_MIGRATION in await self._applied_migration_versions_unlocked():
            await passage_rows.delete_source_passages(self.db, source_id, now)
        await self.db.execute(
            "DELETE FROM sync_state WHERE source = ?",
            (source_id,),
        )
        await self.db.execute(
            "DELETE FROM source_item_failures WHERE source_id = ?",
            (source_id,),
        )
        # Collected message bodies hold message text; none outlives its Source.
        for table in (
            "conversation_collection_bodies",
            "conversation_collection_manifests",
            "conversation_collection_requests",
        ):
            await self.db.execute(f"DELETE FROM {table} WHERE source_id = ?", (source_id,))
        # A retired Source changes scope no more; its transitions and,
        # by cascade, their member rows go with it.
        await self.db.execute(
            "DELETE FROM projection_scope_transitions WHERE source_id = ?",
            (source_id,),
        )
        await self.db.execute(
            "DELETE FROM source_subscriptions WHERE source_id = ?",
            (source_id,),
        )
        await self.db.execute(
            "DELETE FROM source_list_pins WHERE source_id = ?",
            (source_id,),
        )
        return SourceDeletionResult(
            retired_memory_ids=tuple(retired_ids),
            retired_search_cleanup_required=bool(retired_ids),
        )

    async def source_artifact_uri_is_referenced(self, artifact_uri: str, *, source_id: str) -> bool:
        """Whether anything still names the object.

        That is a stored input of any Source Unit, a retained sync input, or a
        row of a storage participant, such as the stored input carried by a
        Memory derivation that is staged and not yet applied. Objects are
        keyed per Source, so a participant looks only at that Source's rows.
        """

        async with self.db.execute(
            """SELECT 1 FROM source_unit_inputs WHERE raw_content_uri = ?
               UNION ALL SELECT 1 FROM source_unit_inputs WHERE normalized_content_uri = ?
               UNION ALL SELECT 1 FROM source_unit_inputs WHERE pdf_content_uri = ?
               UNION ALL SELECT 1 FROM source_sync_inputs WHERE raw_uri = ?
               LIMIT 1""",
            (artifact_uri, artifact_uri, artifact_uri, artifact_uri),
        ) as cursor:
            if await cursor.fetchone() is not None:
                return True
        for participant in self._participants:
            if await participant.artifact_referenced(artifact_uri, source_id=source_id):
                return True
        return False

    async def list_source_artifact_cleanup_source_ids(self) -> list[str]:
        """The Sources with pending artifact cleanup, oldest pending task first."""

        rows = await self.db.execute_fetchall(
            """SELECT source_id FROM source_artifact_cleanup_tasks
               GROUP BY source_id ORDER BY MIN(created_at), source_id"""
        )
        return [str(row["source_id"]) for row in rows]

    async def list_source_artifact_cleanup_tasks(
        self,
        *,
        limit: int = 100,
        source_id: str | None = None,
    ) -> list[SourceArtifactCleanupTask]:
        if limit <= 0:
            return []
        tasks: list[SourceArtifactCleanupTask] = []
        source_clause = "WHERE source_id = ? " if source_id is not None else ""
        async with self.db.execute(
            "SELECT task_id, source_id, artifact_uri, attempt_count, last_error, created_at, updated_at "
            f"FROM source_artifact_cleanup_tasks {source_clause}ORDER BY created_at, task_id LIMIT ?",
            (*((source_id,) if source_id is not None else ()), limit),
        ) as cursor:
            async for row in cursor:
                tasks.append(
                    SourceArtifactCleanupTask(
                        task_id=str(row["task_id"]),
                        source_id=str(row["source_id"]),
                        artifact_uri=str(row["artifact_uri"]),
                        attempt_count=int(row["attempt_count"]),
                        last_error=row["last_error"],
                        created_at=_parse_dt(row["created_at"]),
                        updated_at=_parse_dt(row["updated_at"]),
                    )
                )
        return tasks

    async def enqueue_source_artifact_cleanup_task(
        self,
        *,
        source_id: str,
        artifact_uri: str,
    ) -> None:
        task_id = source_artifact_cleanup_task_id(source_id, artifact_uri)
        async with self._write_lock:
            await self.db.execute(
                "INSERT OR IGNORE INTO source_artifact_cleanup_tasks "
                "(task_id, source_id, artifact_uri) VALUES (?, ?, ?)",
                (task_id, source_id, artifact_uri),
            )
            await self.db.commit()

    async def complete_source_artifact_cleanup_task(self, task_id: str) -> None:
        async with self._write_lock:
            await self.db.execute(
                "DELETE FROM source_artifact_cleanup_tasks WHERE task_id = ?",
                (task_id,),
            )
            await self.db.commit()

    async def fail_source_artifact_cleanup_task(self, task_id: str, error: str) -> None:
        async with self._write_lock:
            await self.db.execute(
                "UPDATE source_artifact_cleanup_tasks SET "
                "attempt_count = attempt_count + 1, last_error = ?, updated_at = datetime('now') "
                "WHERE task_id = ?",
                (error, task_id),
            )
            await self.db.commit()

    async def update_source_doc_count(self, source_id: str, count: int) -> None:
        async with self._write_lock:
            await self.db.execute(
                "UPDATE sources SET doc_count = ? WHERE id = ?",
                (count, source_id),
            )
            await self.db.commit()

    async def reset_source_sync_cursor(self, source_id: str) -> None:
        """Force the next sync for a source to run as a full sync."""
        async with self._write_lock:
            await self.db.execute(
                "DELETE FROM sync_state WHERE source = ?",
                (source_id,),
            )
            await self.db.execute(
                "DELETE FROM sync_history WHERE source = ?",
                (source_id,),
            )
            await self.db.execute(
                "UPDATE sources SET last_sync = NULL WHERE id = ?",
                (source_id,),
            )
            await self.db.commit()

