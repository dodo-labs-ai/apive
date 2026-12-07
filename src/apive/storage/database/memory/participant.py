"""The Memory module's part in the core transactions of the SQLite ``Database``.

``MemoryStorageParticipant`` implements :class:`apive.storage.participants.StorageParticipant`
over the Memory tables. It runs on the database's connection inside the
transaction the core holds, and never commits.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from apive.models import Visibility
from apive.storage.adapters.context import ACTIVE_ONLY, AccessScope, allowed_search_statuses, memory_scope
from apive.storage.database.rows import _UNAPPLIED_DERIVATION_STATUSES_SQL, _today_iso
from apive.storage.participants import DocumentHold
from apive.storage.vector_corpora import MEMORY_CORPUS

if TYPE_CHECKING:
    from apive.storage.database.core import Database


class MemoryStorageParticipant:
    """The Memory rows a core transaction of one SQLite ``Database`` changes."""

    def __init__(self, database: Database) -> None:
        self._database = database

    @property
    def _db(self):
        return self._database.db

    async def document_written(self, doc_id: str) -> None:
        await self._database._refresh_metadata_fts_for_doc_unlocked(doc_id)

    async def document_hold(self, doc_id: str, *, source_id: str) -> DocumentHold:
        rows = await self._db.execute_fetchall(
            """SELECT source_id FROM memory_sources WHERE doc_id = ?
               UNION
               SELECT source_id FROM evidence_units WHERE doc_id = ?""",
            (doc_id, doc_id),
        )
        evidence_sources = frozenset(str(row["source_id"]) for row in rows)
        async with self._db.execute(
            "SELECT DISTINCT source_id FROM memory_sources WHERE doc_id = ?",
            (doc_id,),
        ) as cursor:
            naming_sources = {str(row["source_id"]) async for row in cursor}
        return DocumentHold(
            by_removing_source=source_id in naming_sources,
            named=bool(naming_sources),
            source_ids=evidence_sources,
        )

    async def document_deleted(self, doc_id: str) -> None:
        await self._db.execute("DELETE FROM memory_search_metadata_fts WHERE doc_id = ?", (doc_id,))
        await self._db.execute("DELETE FROM memory_search_metadata_alias_fts WHERE doc_id = ?", (doc_id,))
        await self._db.execute("DELETE FROM memory_search_metadata_trigram WHERE doc_id = ?", (doc_id,))

    async def source_written(self, source_id: str, *, name: str) -> None:
        stale_metadata_rows = await self._db.execute_fetchall(
            """SELECT 1
                 FROM memory_search_metadata_fts
                WHERE source_id = ?
                  AND metadata_source_name_tokens IS NOT ?
                LIMIT 1""",
            (source_id, name),
        )
        if stale_metadata_rows:
            await self._database._refresh_metadata_fts_for_source_unlocked(source_id)

    async def source_retiring(self, source_id: str, *, now: str) -> Sequence[str]:
        """Release the Source's Support and provenance, and retire the Memories left without Support.

        Each Memory it retires gets a ``source_deletion_vector_outbox`` row,
        from which the lifecycle vector worker removes it from the vector index.
        """

        db = self._db
        affected_rows = await db.execute_fetchall(
            """SELECT DISTINCT memory_id FROM memory_sources WHERE source_id = ?
               UNION
               SELECT DISTINCT memory_id FROM memory_unit_support_assertions
                WHERE source_id = ? AND active = 1""",
            (source_id, source_id),
        )
        affected_memory_ids = tuple(sorted(str(row["memory_id"]) for row in affected_rows))
        # Each Memory and Document the Source's search metadata names, read
        # before its support rows go, so each entry is rebuilt from the
        # support that remains.
        projected_rows = await db.execute_fetchall(
            "SELECT DISTINCT memory_id, doc_id FROM memory_sources WHERE source_id = ?",
            (source_id,),
        )
        projected_entries = tuple(sorted((str(row["memory_id"]), str(row["doc_id"])) for row in projected_rows))
        await db.execute(
            """UPDATE memory_unit_support_assertions
                  SET active = 0, removed_at = ?
                WHERE source_id = ? AND active = 1""",
            (now, source_id),
        )
        await db.execute("DELETE FROM memory_sources WHERE source_id = ?", (source_id,))
        for memory_id, doc_id in projected_entries:
            await self._database._refresh_memory_metadata_fts_unlocked(memory_id, doc_id)

        retired_ids: list[str] = []
        for memory_id in affected_memory_ids:
            await db.execute(
                """UPDATE memories
                      SET corroboration_count = (
                          SELECT COUNT(*) FROM memory_sources
                           WHERE memory_id = memories.id
                      ), updated_at = ?
                    WHERE id = ?""",
                (now, memory_id),
            )
            async with db.execute(
                """SELECT 1 FROM memory_unit_support_assertions
                    WHERE memory_id = ? AND active = 1 LIMIT 1""",
                (memory_id,),
            ) as cursor:
                has_support = await cursor.fetchone() is not None
            if not has_support:
                retired = await db.execute(
                    """UPDATE memories
                          SET status = 'retired', retirement_reason = 'source_deleted',
                              retired_at = ?, valid_until = ?, updated_at = ?
                        WHERE id = ? AND status = 'active'""",
                    (now, _today_iso(), now, memory_id),
                )
                if retired.rowcount:
                    retired_ids.append(memory_id)
                    await self._database._stale_pending_reviews_unlocked((memory_id,), now=now)
            await self._database._rebuild_memory_fts_unlocked(
                memory_id,
                search_visible_statuses=set(allowed_search_statuses()),
            )
        for memory_id in retired_ids:
            await db.execute(
                """INSERT INTO source_deletion_vector_outbox (
                       id, source_id, memory_id, status, created_at, updated_at
                   ) VALUES (?, ?, ?, 'pending', ?, ?)""",
                (f"source-delete-vector-{uuid.uuid4().hex}", source_id, memory_id, now, now),
            )
        return tuple(retired_ids)

    async def artifact_referenced(self, artifact_uri: str, *, source_id: str) -> bool:
        # A derivation staged and not yet applied or superseded carries the
        # stored input its next run resumes and commits.
        async with self._db.execute(
            f"""SELECT 1 FROM source_derivation_attempts
                WHERE source_id = ? AND status IN ({_UNAPPLIED_DERIVATION_STATUSES_SQL})
                  AND ? IN (
                      json_extract(context_payload_json, '$.unit_input.raw_content_uri'),
                      json_extract(context_payload_json, '$.unit_input.normalized_content_uri'),
                      json_extract(context_payload_json, '$.unit_input.pdf_content_uri')
                  )
                LIMIT 1""",
            (source_id, artifact_uri),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def access_transition_size(self, source_id: str) -> int:
        async with self._db.execute(
            "SELECT COUNT(DISTINCT memory_id) AS total FROM memory_sources WHERE source_id = ?",
            (source_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["total"] if row else 0)

    async def source_access_changing(
        self,
        operation_id: str,
        *,
        source_id: str,
        reverting: bool,
        visibility: str,
        owner_user_id: str | None,
    ) -> Sequence[str]:
        return await self._database._reconcile_source_memory_access_unlocked(
            operation_id,
            source_id=source_id,
            reverting=reverting,
            target_visibility=visibility,
            target_owner=owner_user_id,
        )

    async def project_items(self, project_key: str) -> Sequence[str]:
        async with self._db.execute("SELECT id FROM memories WHERE project_key = ?", (project_key,)) as cursor:
            return [str(row["id"]) async for row in cursor]

    async def project_deleting(self, project_key: str, *, moved_to: str, item_ids: Sequence[str]) -> None:
        if not item_ids:
            return
        placeholders = ",".join("?" for _ in item_ids)
        await self._db.execute(
            f"UPDATE memories SET project_key = ? WHERE id IN ({placeholders}) AND project_key = ?",
            (moved_to, *item_ids, project_key),
        )

    async def vector_corpus_size(self, corpus: str) -> int | None:
        if corpus != MEMORY_CORPUS:
            return None
        return await self._database.count_searchable_memories()

    def _visible_sql(self, owner_user_id: str | None) -> tuple[str, list[Any]]:
        """Search-visible Memories that are not private, or private and ``owner_user_id``'s."""

        statuses = allowed_search_statuses(False)
        placeholders = ", ".join("?" for _ in statuses)
        if owner_user_id:
            return (
                f"m.status IN ({placeholders}) AND (m.visibility <> ? OR m.owner_user_id = ?)",
                [*statuses, Visibility.PRIVATE.value, owner_user_id],
            )
        return f"m.status IN ({placeholders}) AND m.visibility <> ?", [*statuses, Visibility.PRIVATE.value]

    async def count_by_source(self, source_id: str, *, owner_user_id: str | None) -> int:
        if not allowed_search_statuses(False):
            return 0
        visible_sql, params = self._visible_sql(owner_user_id)
        async with self._db.execute(
            f"""SELECT COUNT(DISTINCT ms.memory_id)
                  FROM memory_sources ms
                  JOIN memories m ON m.id = ms.memory_id
                 WHERE ms.source_id = ? AND {visible_sql}""",
            (source_id, *params),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def count_by_source_project(self, source_id: str, *, owner_user_id: str | None) -> Mapping[str, int]:
        # The project of each Document the Source holds now, as the core's
        # view of the Source's projects reads it; any status, as that view
        # always counted.
        visibility_sql = "m.visibility <> ?"
        params: list[Any] = [source_id, source_id, Visibility.PRIVATE.value]
        if owner_user_id:
            visibility_sql = "(m.visibility <> ? OR m.owner_user_id = ?)"
            params.append(owner_user_id)
        async with self._db.execute(
            f"""SELECT COALESCE(NULLIF(TRIM(d.space_or_project), ''), 'Unspecified') AS project,
                       COUNT(DISTINCT ms.memory_id) AS memory_count
                  FROM documents d
                  JOIN (
                      SELECT DISTINCT document_id FROM source_unit_document_lineage_history
                       WHERE source_id = ? AND is_current = 1
                  ) held ON held.document_id = d.doc_id
                  JOIN memory_sources ms ON ms.doc_id = d.doc_id AND ms.source_id = ?
                  JOIN memories m ON m.id = ms.memory_id
                 WHERE {visibility_sql}
                 GROUP BY COALESCE(NULLIF(TRIM(d.space_or_project), ''), 'Unspecified')""",
            params,
        ) as cursor:
            return {str(row["project"]): int(row["memory_count"]) async for row in cursor}

    async def count_by_resolved_project(
        self, source_id: str, *, owner_user_id: str | None
    ) -> Sequence[tuple[str, int]]:
        visibility_sql = "m.visibility <> ?"
        params: list[Any] = [source_id, Visibility.PRIVATE.value]
        if owner_user_id:
            visibility_sql = "(m.visibility <> ? OR m.owner_user_id = ?)"
            params.append(owner_user_id)
        async with self._db.execute(
            f"""SELECT m.project_key AS project_key, COUNT(DISTINCT m.id) AS memory_count
                  FROM memories m
                  JOIN memory_sources ms ON ms.memory_id = m.id
                 WHERE ms.source_id = ? AND {visibility_sql}
                 GROUP BY m.project_key""",
            params,
        ) as cursor:
            return [(str(row["project_key"] or ""), int(row["memory_count"])) async for row in cursor]

    async def count_by_project(self, *, scope: AccessScope) -> Mapping[str, int]:
        return await self._database.count_memory_admin_projects(scope=memory_scope(scope, ACTIVE_ONLY))
