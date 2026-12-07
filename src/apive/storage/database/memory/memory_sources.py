"""Memory Sources, metadata FTS and the Memory side of Source access and projects."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from apive.models import (
    VIRTUAL_DOCUMENT_SOURCE_IDS,
    MemorySource,
    MemorySourceRef,
    Visibility,
)
from apive.retrieval.metadata_text import metadata_alias_text, metadata_compact_text
from apive.storage import passages as passage_rows
from apive.storage.access_predicate import readable_source_sql
from apive.storage.adapters.context import (
    allowed_search_statuses,
)
from apive.storage.adapters.protocols import (
    STORAGE_BIND_CHUNK_SIZE,
)
from apive.storage.memory_records.origin import references_source_row


from apive.storage.database.rows import (
    _now_iso,
    _parse_dt,
    _utc_iso,
)

logger = logging.getLogger(__name__)



class MemorySourcesMixin:
    """The ``Database`` methods of: memory Sources, metadata FTS and the Memory side of Source access and projects."""


    async def add_memory_source(
        self,
        memory_id: str,
        doc_id: str,
        source_type: str,
        excerpt: str | None = None,
        *,
        support_kind: str = "extracted",
        source_updated_at: datetime | None,
    ) -> None:
        """Attach the projection owned by the persisted Document's Source.

        This convenience API must not infer a secondary overlapping Configured
        Source; explicit cross-source attachment belongs to a Lifecycle Plan.
        """
        async with self._write_lock:
            await self._add_memory_source_unlocked(
                memory_id,
                doc_id,
                source_type,
                excerpt,
                support_kind=support_kind,
                source_updated_at=source_updated_at,
            )
            await self.db.commit()

    async def _add_memory_source_unlocked(
        self,
        memory_id: str,
        doc_id: str,
        source_type: str,
        excerpt: str | None = None,
        *,
        source_id: str | None = None,
        support_kind: str = "extracted",
        source_updated_at: datetime | None,
    ) -> None:
        resolved_source_id = await self._resolve_memory_source_id_unlocked(
            doc_id,
            source_id=source_id,
        )
        await self.db.execute(
            """INSERT INTO memory_sources (
                memory_id, doc_id, source_id, source_type, excerpt, support_kind, source_updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(memory_id, source_id, doc_id) DO UPDATE SET
                source_type = excluded.source_type,
                excerpt = excluded.excerpt,
                support_kind = excluded.support_kind,
                source_updated_at = excluded.source_updated_at""",
            (
                memory_id,
                doc_id,
                resolved_source_id,
                source_type,
                excerpt,
                support_kind,
                _utc_iso(source_updated_at) if source_updated_at is not None else None,
            ),
        )
        await self._refresh_memory_metadata_fts_unlocked(memory_id, doc_id)

    async def _resolve_memory_source_id_unlocked(
        self,
        doc_id: str,
        *,
        source_id: str | None,
    ) -> str:
        """Resolve an exact edge identity or the single Source that holds the Document.

        A Document that one Source holds belongs to that Source. A Document no
        Source syncs (a user memory or correction) belongs to the writer its
        row names. A Document several Sources hold needs an explicit
        ``source_id``.
        """

        if source_id is not None:
            if not source_id:
                raise ValueError("memory source projection requires source_id")
            return source_id
        writers = await self._document_writer_source_ids_unlocked(doc_id)
        if len(writers) > 1:
            raise ValueError("memory source projection requires source_id for a Document several Sources hold")
        if not writers:
            raise ValueError("memory source projection requires a persisted document source")
        return writers[0]

    async def _document_writer_source_ids_unlocked(self, doc_id: str) -> tuple[str, ...]:
        """The Sources a direct Memory write on this Document belongs to.

        These are the Sources that hold the Document through a current Source
        Unit, or, for a Document no Source holds, the writer its row names.
        """

        holders = await self.db.execute_fetchall(
            """SELECT DISTINCT source_id FROM source_unit_document_lineage_history
                WHERE document_id = ? AND is_current = 1
                ORDER BY source_id""",
            (doc_id,),
        )
        if holders:
            return tuple(str(row["source_id"]) for row in holders)
        async with self.db.execute(
            "SELECT source FROM documents WHERE doc_id = ?",
            (doc_id,),
        ) as cursor:
            document = await cursor.fetchone()
        writer = str(document["source"] or "") if document is not None else ""
        return (writer,) if writer else ()

    async def _refresh_memory_metadata_fts_unlocked(self, memory_id: str, doc_id: str) -> None:
        await self.db.execute(
            "DELETE FROM memory_search_metadata_fts WHERE memory_id = ? AND doc_id = ?",
            (memory_id, doc_id),
        )
        await self.db.execute(
            "DELETE FROM memory_search_metadata_alias_fts WHERE memory_id = ? AND doc_id = ?",
            (memory_id, doc_id),
        )
        await self.db.execute(
            "DELETE FROM memory_search_metadata_trigram WHERE memory_id = ? AND doc_id = ?",
            (memory_id, doc_id),
        )
        rows = await self.db.execute_fetchall(
            """SELECT
                   ms.memory_id,
                   ms.source_id,
                   ms.doc_id,
                   ms.source_type,
                   d.title,
                   d.source_url,
                   d.space_or_project,
                   d.labels,
                   s.name AS source_name
               FROM memory_sources ms
               JOIN documents d ON d.doc_id = ms.doc_id
               LEFT JOIN sources s ON s.id = ms.source_id
              WHERE ms.memory_id = ? AND ms.doc_id = ?""",
            (memory_id, doc_id),
        )
        if not rows:
            return
        for record in rows:
            labels_text = ""
            try:
                labels = json.loads(record["labels"] or "[]")
                if isinstance(labels, list):
                    labels_text = " ".join(str(label) for label in labels)
            except json.JSONDecodeError:
                labels_text = str(record["labels"] or "")
            await self.db.execute(
                """INSERT INTO memory_search_metadata_fts (
                   memory_id,
                   source_id,
                   doc_id,
                   source_type,
                   metadata_title_tokens,
                   metadata_external_id_tokens,
                   metadata_path_tokens,
                   metadata_source_name_tokens,
                   metadata_label_context_tokens
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record["memory_id"],
                    record["source_id"],
                    record["doc_id"],
                    record["source_type"],
                    record["title"] or "",
                    record["doc_id"] or "",
                    " ".join(part for part in (record["space_or_project"] or "", record["source_url"] or "") if part),
                    record["source_name"] or "",
                    labels_text,
                ),
            )
            metadata_values = (
                record["title"] or "",
                record["doc_id"] or "",
                record["space_or_project"] or "",
                record["source_url"] or "",
                record["source_name"] or "",
                labels_text,
            )
            await self.db.execute(
                """INSERT INTO memory_search_metadata_alias_fts (
                   memory_id,
                   source_id,
                   doc_id,
                   source_type,
                   metadata_alias_tokens
               ) VALUES (?, ?, ?, ?, ?)""",
                (
                    record["memory_id"],
                    record["source_id"],
                    record["doc_id"],
                    record["source_type"],
                    metadata_alias_text(metadata_values),
                ),
            )
            await self.db.execute(
                """INSERT OR REPLACE INTO memory_search_metadata_trigram (
                   memory_id,
                   source_id,
                   doc_id,
                   source_type,
                   metadata_compact
               ) VALUES (?, ?, ?, ?, ?)""",
                (
                    record["memory_id"],
                    record["source_id"],
                    record["doc_id"],
                    record["source_type"],
                    metadata_compact_text(metadata_values),
                ),
            )

    async def _refresh_metadata_fts_for_doc_unlocked(self, doc_id: str) -> None:
        rows = await self.db.execute_fetchall(
            "SELECT memory_id FROM memory_sources WHERE doc_id = ?",
            (doc_id,),
        )
        for row in rows:
            await self._refresh_memory_metadata_fts_unlocked(row["memory_id"], doc_id)

    async def _refresh_metadata_fts_for_source_unlocked(self, source_id: str) -> None:
        rows = await self.db.execute_fetchall(
            "SELECT memory_id, doc_id FROM memory_sources WHERE source_id = ?",
            (source_id,),
        )
        for row in rows:
            await self._refresh_memory_metadata_fts_unlocked(
                row["memory_id"],
                row["doc_id"],
            )

    async def rebuild_memory_metadata_fts(self) -> None:
        """Rebuild the source-metadata FTS projection from durable support rows."""
        async with self._write_lock:
            await self._rebuild_memory_metadata_fts_unlocked()
            await self.db.commit()

    async def _rebuild_memory_metadata_fts_unlocked(self) -> None:
        await self.db.execute("DELETE FROM memory_search_metadata_fts")
        await self.db.execute("DELETE FROM memory_search_metadata_alias_fts")
        await self.db.execute("DELETE FROM memory_search_metadata_trigram")
        rows = await self.db.execute_fetchall(
            "SELECT DISTINCT memory_id, doc_id FROM memory_sources ORDER BY memory_id, doc_id"
        )
        for row in rows:
            await self._refresh_memory_metadata_fts_unlocked(
                row["memory_id"],
                row["doc_id"],
            )

    async def _link_memory_entities_unlocked(
        self,
        memory_id: str,
        entity_ids: Sequence[int] | None,
    ) -> None:
        for entity_id in entity_ids or ():
            await self.db.execute(
                "INSERT OR IGNORE INTO memory_entities (memory_id, entity_id) VALUES (?, ?)",
                (memory_id, entity_id),
            )

    async def restore_memory_source_snapshot(self, source: MemorySource) -> None:
        """Restore one memory source row from a captured snapshot."""
        async with self._write_lock:
            await self.db.execute(
                """INSERT INTO memory_sources (
                    memory_id, doc_id, source_id, source_type, excerpt, support_kind, added_at, source_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(memory_id, source_id, doc_id) DO UPDATE SET
                    source_type=excluded.source_type,
                    excerpt=excluded.excerpt,
                    support_kind=excluded.support_kind,
                    added_at=excluded.added_at,
                    source_updated_at=excluded.source_updated_at""",
                (
                    source.memory_id,
                    source.doc_id,
                    source.source_id,
                    source.source_type,
                    source.excerpt,
                    source.support_kind,
                    source.added_at.isoformat() if source.added_at else _now_iso(),
                    _utc_iso(source.source_updated_at) if source.source_updated_at else None,
                ),
            )
            await self.db.commit()

    async def get_memory_sources(self, memory_id: str) -> list[MemorySource]:
        results: list[MemorySource] = []
        async with self.db.execute(
            """SELECT ms.*, EXISTS (
                   SELECT 1 FROM memory_unit_support_assertions msa
                   JOIN evidence_units eu ON eu.id = msa.evidence_unit_id
                   WHERE msa.memory_id = ms.memory_id
                     AND eu.source_id = ms.source_id AND eu.doc_id = ms.doc_id
               ) AS has_unit_support FROM memory_sources ms
               WHERE ms.memory_id = ?
               ORDER BY
                   CASE WHEN support_kind = 'extracted' THEN 0 ELSE 1 END,
                   added_at DESC,
                   doc_id ASC,
                   source_id ASC""",
            (memory_id,),
        ) as cursor:
            async for row in cursor:
                d = dict(row)
                results.append(
                    MemorySource(
                        memory_id=d["memory_id"],
                        doc_id=d["doc_id"],
                        source_type=d["source_type"],
                        source_id=d.get("source_id"),
                        excerpt=d["excerpt"],
                        support_kind=d.get("support_kind", "extracted"),
                        added_at=_parse_dt(d["added_at"]),
                        source_updated_at=_parse_dt(d.get("source_updated_at")),
                        has_unit_support=bool(d["has_unit_support"]),
                    )
                )
        return results

    async def get_memory_source_ids_many(
        self,
        memory_ids: Sequence[str],
    ) -> Mapping[str, tuple[str, ...]]:
        """Return configured Source IDs for many Memories in bounded queries."""

        ids = tuple(dict.fromkeys(str(memory_id) for memory_id in memory_ids if memory_id))
        grouped: dict[str, list[str]] = {memory_id: [] for memory_id in ids}
        for offset in range(0, len(ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            async with self.db.execute(
                f"""SELECT memory_id, source_id FROM memory_sources
                    WHERE memory_id IN ({placeholders}) AND source_id IS NOT NULL
                    ORDER BY memory_id, source_id""",
                chunk,
            ) as cursor:
                async for row in cursor:
                    source_id = str(row["source_id"])
                    if source_id and references_source_row(source_id):
                        grouped[str(row["memory_id"])].append(source_id)
        return {memory_id: tuple(dict.fromkeys(grouped[memory_id])) for memory_id in ids}

    async def get_memory_source_refs_many(
        self,
        memory_ids: Sequence[str],
        scope,
    ) -> Mapping[str, tuple[MemorySourceRef, ...]]:
        """Return the Sources of many Memories that the caller may read."""

        ids = tuple(dict.fromkeys(str(memory_id) for memory_id in memory_ids if memory_id))
        grouped: dict[str, list[MemorySourceRef]] = {memory_id: [] for memory_id in ids}
        readable_sql, readable_params = readable_source_sql(scope, "source")
        virtual_ids = sorted(VIRTUAL_DOCUMENT_SOURCE_IDS)
        virtual_placeholders = ", ".join("?" for _ in virtual_ids)
        for offset in range(0, len(ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self.db.execute_fetchall(
                f"""SELECT ms.memory_id, ms.source_id, MIN(ms.source_type) AS source_type,
                           source.name AS source_name
                      FROM memory_sources ms
                      LEFT JOIN sources source ON source.id = ms.source_id
                     WHERE ms.memory_id IN ({placeholders})
                       AND (
                           ms.source_id IN ({virtual_placeholders})
                           OR (source.id IS NOT NULL AND {readable_sql})
                       )
                     GROUP BY ms.memory_id, ms.source_id, source.name
                     ORDER BY ms.memory_id, ms.source_id""",
                [*chunk, *virtual_ids, *readable_params],
            )
            for row in rows:
                grouped[str(row["memory_id"])].append(
                    MemorySourceRef(
                        source_id=str(row["source_id"]),
                        source_type=str(row["source_type"]),
                        name=row["source_name"],
                    )
                )
        return {memory_id: tuple(refs) for memory_id, refs in grouped.items()}

    async def get_memory_ids_for_doc(self, doc_id: str) -> list[str]:
        ids: list[str] = []
        async with self.db.execute(
            "SELECT memory_id FROM memory_sources WHERE doc_id = ?",
            (doc_id,),
        ) as cursor:
            async for row in cursor:
                ids.append(str(row[0]))
        return list(dict.fromkeys(ids))

    async def reconcile_source_memory_access(
        self,
        *,
        operation_id: str,
        source_id: str,
        target_policy: str,
        source_owner_user_id: str,
    ) -> list[str]:
        """Atomically move one Source's support into its target access context."""
        from apive.sources.access import SourceAccessPolicy

        target = SourceAccessPolicy(target_policy)
        target_visibility = target.value
        target_owner = source_owner_user_id if target is SourceAccessPolicy.PRIVATE else None
        affected_ids: list[str] = []
        async with self._write_lock:
            try:
                async with self.db.execute(
                    "SELECT previous_policy FROM source_access_transitions WHERE operation_id = ?",
                    (operation_id,),
                ) as cursor:
                    transition_row = await cursor.fetchone()
                if transition_row is None:
                    raise LookupError("source_access_transition_not_found")
                reverting = str(transition_row["previous_policy"]) == target.value
                async with self.db.execute(
                    """SELECT original_memory_id, target_memory_id
                       FROM source_access_transition_memory_map
                       WHERE operation_id = ?""",
                    (operation_id,),
                ) as cursor:
                    split_by_target = {
                        str(row["target_memory_id"]): str(row["original_memory_id"]) async for row in cursor
                    }
                target_by_original = {
                    original_memory_id: target_memory_id
                    for target_memory_id, original_memory_id in split_by_target.items()
                }
                async with self.db.execute(
                    "SELECT DISTINCT memory_id FROM memory_sources WHERE source_id = ? ORDER BY memory_id",
                    (source_id,),
                ) as cursor:
                    memory_ids = [str(row["memory_id"]) async for row in cursor]

                for memory_id in memory_ids:
                    memory = await self.get_memory(memory_id)
                    if memory is None:
                        continue
                    original_memory_id = split_by_target.get(memory_id) if reverting else None
                    if original_memory_id is not None:
                        await self.db.execute(
                            """INSERT OR IGNORE INTO memory_sources (
                                   memory_id, doc_id, source_id, source_type, excerpt,
                                   support_kind, added_at, source_updated_at
                               )
                               SELECT ?, doc_id, source_id, source_type, excerpt,
                                      support_kind, added_at, source_updated_at
                               FROM memory_sources
                               WHERE memory_id = ? AND source_id = ?""",
                            (original_memory_id, memory_id, source_id),
                        )
                        await self.db.execute(
                            "DELETE FROM memory_sources WHERE memory_id = ? AND source_id = ?",
                            (memory_id, source_id),
                        )
                        await self.db.execute(
                            """INSERT OR REPLACE INTO evidence_relations (
                                   evidence_unit_id, memory_id, relation_type, relation_direction,
                                   authority_case, is_authoritative_support,
                                   source_lineage_id, confidence, reason,
                                   proposed_memory_content, excerpt, classifier_version,
                                   relation_run_id, created_at
                               )
                               SELECT er.evidence_unit_id, ?, er.relation_type, er.relation_direction,
                                      er.authority_case, er.is_authoritative_support,
                                      er.source_lineage_id, er.confidence, er.reason,
                                      er.proposed_memory_content, er.excerpt,
                                      er.classifier_version, er.relation_run_id, er.created_at
                               FROM evidence_relations er
                               JOIN evidence_units eu ON eu.id = er.evidence_unit_id
                               WHERE er.memory_id = ? AND eu.source_id = ?""",
                            (original_memory_id, memory_id, source_id),
                        )
                        await self.db.execute(
                            """DELETE FROM evidence_relations
                               WHERE memory_id = ? AND evidence_unit_id IN (
                                   SELECT id FROM evidence_units WHERE source_id = ?
                               )""",
                            (memory_id, source_id),
                        )
                        await self.db.execute(
                            """UPDATE relation_runs SET result_memory_id = ?
                               WHERE result_memory_id = ? AND evidence_unit_id IN (
                                   SELECT id FROM evidence_units WHERE source_id = ?
                               )""",
                            (original_memory_id, memory_id, source_id),
                        )
                        await self._refresh_memory_support_state_unlocked(
                            original_memory_id,
                            retire_reason="source_access_transition_revert",
                        )
                        await self._refresh_memory_support_state_unlocked(
                            memory_id,
                            retire_reason="source_access_transition_revert",
                        )
                        affected_ids.extend([original_memory_id, memory_id])
                        continue
                    if reverting and memory_id in target_by_original:
                        affected_ids.extend([memory_id, target_by_original[memory_id]])
                        continue
                    if not reverting and memory_id in split_by_target:
                        affected_ids.extend([split_by_target[memory_id], memory_id])
                        continue
                    context_matches = memory.visibility == target_visibility and memory.owner_user_id == target_owner
                    async with self.db.execute(
                        "SELECT COUNT(*) AS total FROM memory_sources WHERE memory_id = ? AND source_id <> ?",
                        (memory_id, source_id),
                    ) as cursor:
                        other_row = await cursor.fetchone()
                    has_other_support = bool(other_row and int(other_row["total"]) > 0)

                    target_memory_id = memory_id
                    if not context_matches and has_other_support:
                        target_memory_id = (
                            "mem-access-"
                            + uuid.uuid5(
                                uuid.NAMESPACE_URL,
                                f"{operation_id}:{source_id}:{memory_id}",
                            ).hex[:24]
                        )
                        if await self.get_memory(target_memory_id) is None:
                            target_memory = replace(
                                memory,
                                id=target_memory_id,
                                visibility=target_visibility,
                                owner_user_id=target_owner,
                                corroboration_count=1,
                                created_at=datetime.now(timezone.utc),
                                updated_at=datetime.now(timezone.utc),
                            )
                            await self._insert_memory_unlocked(target_memory)
                            await self.db.execute(
                                "INSERT OR IGNORE INTO memory_entities (memory_id, entity_id) "
                                "SELECT ?, entity_id FROM memory_entities WHERE memory_id = ?",
                                (target_memory_id, memory_id),
                            )
                        await self.db.execute(
                            """INSERT OR IGNORE INTO source_access_transition_memory_map (
                                   operation_id, source_id, original_memory_id, target_memory_id
                               ) VALUES (?, ?, ?, ?)""",
                            (operation_id, source_id, memory_id, target_memory_id),
                        )
                        await self.db.execute(
                            "UPDATE memory_sources SET memory_id = ? WHERE memory_id = ? AND source_id = ?",
                            (target_memory_id, memory_id, source_id),
                        )
                        await self.db.execute(
                            """INSERT OR REPLACE INTO evidence_relations (
                                   evidence_unit_id, memory_id, relation_type, relation_direction,
                                   authority_case, is_authoritative_support,
                                   source_lineage_id, confidence, reason,
                                   proposed_memory_content, excerpt, classifier_version,
                                   relation_run_id, created_at
                               )
                               SELECT er.evidence_unit_id, ?, er.relation_type, er.relation_direction,
                                      er.authority_case, er.is_authoritative_support,
                                      er.source_lineage_id, er.confidence, er.reason,
                                      er.proposed_memory_content, er.excerpt,
                                      er.classifier_version, er.relation_run_id, er.created_at
                               FROM evidence_relations er
                               JOIN evidence_units eu ON eu.id = er.evidence_unit_id
                               WHERE er.memory_id = ? AND eu.source_id = ?""",
                            (target_memory_id, memory_id, source_id),
                        )
                        await self.db.execute(
                            """DELETE FROM evidence_relations
                               WHERE memory_id = ? AND evidence_unit_id IN (
                                   SELECT id FROM evidence_units WHERE source_id = ?
                               )""",
                            (memory_id, source_id),
                        )
                        await self.db.execute(
                            """UPDATE relation_runs SET result_memory_id = ?
                               WHERE result_memory_id = ? AND evidence_unit_id IN (
                                   SELECT id FROM evidence_units WHERE source_id = ?
                               )""",
                            (target_memory_id, memory_id, source_id),
                        )
                        await self._refresh_memory_support_state_unlocked(
                            memory_id,
                            retire_reason="source_access_transition",
                        )
                    elif not context_matches:
                        await self.db.execute(
                            """UPDATE memories
                               SET visibility = ?, owner_user_id = ?, updated_at = ?
                               WHERE id = ?""",
                            (target_visibility, target_owner, _now_iso(), memory_id),
                        )

                    await self._refresh_memory_support_state_unlocked(
                        target_memory_id,
                        retire_reason="source_access_transition",
                    )
                    affected_ids.extend([memory_id, target_memory_id])

                await self.db.execute(
                    """UPDATE evidence_units
                       SET visibility = ?, owner_user_id = ?, access_context_hash = NULL,
                           updated_at = ?
                       WHERE source_id = ?""",
                    (target_visibility, target_owner, _now_iso(), source_id),
                )
                await passage_rows.set_source_access(
                    self.db, source_id, target_visibility, target_owner, _now_iso()
                )
                unique_ids = list(dict.fromkeys(affected_ids))
                for affected_id in unique_ids:
                    await self._rebuild_memory_fts_unlocked(
                        affected_id,
                        search_visible_statuses=set(allowed_search_statuses()),
                    )
                await self.db.execute(
                    """UPDATE source_access_transitions
                       SET total_memories = ?, processed_memories = 0, updated_at = ?
                       WHERE operation_id = ?""",
                    (len(unique_ids), _now_iso(), operation_id),
                )
                await self.db.commit()
                return unique_ids
            except Exception:
                await self.db.rollback()
                raise

    async def count_source_memories(
        self,
        source_id: str,
        *,
        include_private: bool = False,
        owner_user_id: str | None = None,
    ) -> int:
        visible_statuses = allowed_search_statuses(False)
        if not visible_statuses:
            return 0
        status_placeholders = ", ".join("?" for _ in visible_statuses)
        visibility_sql = "m.visibility <> ?"
        params: list[Any] = [source_id, *visible_statuses, Visibility.PRIVATE.value]
        if include_private and owner_user_id:
            visibility_sql = "(m.visibility <> ? OR m.owner_user_id = ?)"
            params = [source_id, *visible_statuses, Visibility.PRIVATE.value, owner_user_id]
        async with self.db.execute(
            f"""
            SELECT COUNT(DISTINCT ms.memory_id)
            FROM memory_sources ms
            JOIN memories m ON m.id = ms.memory_id
            WHERE ms.source_id = ?
              AND m.status IN ({status_placeholders})
              AND {visibility_sql}
            """,
            params,
        ) as cursor:
            row = await cursor.fetchone()
            return int(row[0]) if row else 0

    async def list_project_memory_ids(self, project_id: str) -> list[str]:
        """Return memory ids attached to a project, validating that the
        project is real and not a reserved bucket.

        Pairs with `commit_project_deletion`: the caller (the project
        delete handler) reads the affected ids first, hands them to the
        owning vector service so embedding metadata moves to UNSORTED,
        then asks the database to commit the relational rebucket and
        drop the project row. Reserved keys (SHARED, UNSORTED) raise
        `ValueError`; an unknown id raises `LookupError`.
        """
        target = await self._deletable_project(project_id)
        affected_ids: list[str] = []
        async with self.db.execute("SELECT id FROM memories WHERE project_key = ?", (target.key,)) as cur:
            async for row in cur:
                affected_ids.append(row["id"])
        return affected_ids

