"""Memory rows, their FTS rows and the Memory admin listing."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Sequence

from apive.models import (
    Memory,
    MemoryReview,
    ReplacementKind,
)
from apive.sources.project_binding import normalize_project_key
from apive.storage.access_predicate import visible_sql
from apive.storage.adapters.context import (
    MemoryScope,
    allowed_search_statuses,
)
from apive.storage.adapters.protocols import (
    STORAGE_BIND_CHUNK_SIZE,
)
from apive.storage.admin_memory import (
    MemoryAdminListFilters,
    MemoryAdminQueryPage,
)
from apive.storage.memory_records.evidence import (
    CandidateMemory,
    RelationOutcomeBundle,
)
from apive.storage.memory_records.lifecycle import normalize_memory_status


from apive.storage.database.rows import (
    _admin_fts_query,
    _admin_like_pattern,
    _enabled_source_visibility_condition,
    _now_iso,
    _parse_date,
    _parse_dt,
    _today_iso,
    _utc_iso,
    _validate_replacement_kind,
    _validate_visibility,
)

logger = logging.getLogger(__name__)



class MemoriesMixin:
    """The ``Database`` methods of: memory rows, their FTS rows and the Memory admin listing."""

    async def insert_memory(self, mem: Memory) -> str:
        """Insert a memory and its FTS5 row. Returns the memory id."""
        async with self._write_lock:
            try:
                await self._insert_memory_unlocked(mem)
                await self._rebuild_memory_fts_unlocked(
                    mem.id,
                    search_visible_statuses=set(allowed_search_statuses()),
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return mem.id

    async def _insert_memory_unlocked(self, mem: Memory) -> None:
        """Insert the memory row; callers link its entities, then rebuild its FTS5 row."""
        _validate_visibility(mem.visibility, mem.owner_user_id)
        project_key = normalize_project_key(mem.project_key)
        now = _now_iso()
        status = normalize_memory_status(mem.status)
        await self.db.execute(
            """INSERT INTO memories (
                id, memory_type, content, content_hash, visibility, owner_user_id,
                project_key, repo_identifier,
                corroboration_count,
                valid_from, valid_until,
                superseded_by, status, retirement_reason, retired_at,
                superseded_at, replacement_reason, replacement_kind,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                mem.id,
                mem.memory_type,
                mem.content,
                mem.content_hash,
                mem.visibility,
                mem.owner_user_id,
                project_key,
                mem.repo_identifier,
                mem.corroboration_count,
                mem.valid_from.isoformat() if mem.valid_from else None,
                mem.valid_until.isoformat() if mem.valid_until else None,
                mem.superseded_by,
                status,
                mem.retirement_reason,
                mem.retired_at.isoformat() if mem.retired_at else None,
                mem.superseded_at.isoformat() if mem.superseded_at else None,
                mem.replacement_reason,
                mem.replacement_kind,
                mem.created_at.isoformat() if mem.created_at else now,
                mem.updated_at.isoformat() if mem.updated_at else now,
            ),
        )

    async def _upsert_memory_preserving_created_at_unlocked(self, mem: Memory) -> None:
        """Create or refresh a lifecycle-produced Memory without rewriting CREATED_AT."""
        _validate_visibility(mem.visibility, mem.owner_user_id)
        project_key = normalize_project_key(mem.project_key)
        now = _now_iso()
        status = normalize_memory_status(mem.status)
        await self.db.execute(
            """INSERT INTO memories (
                id, memory_type, content, content_hash, visibility, owner_user_id,
                project_key, repo_identifier,
                corroboration_count,
                valid_from, valid_until,
                superseded_by, status, retirement_reason, retired_at,
                superseded_at, replacement_reason, replacement_kind,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                memory_type=excluded.memory_type,
                content=excluded.content,
                content_hash=excluded.content_hash,
                visibility=excluded.visibility,
                owner_user_id=excluded.owner_user_id,
                project_key=excluded.project_key,
                repo_identifier=excluded.repo_identifier,
                corroboration_count=excluded.corroboration_count,
                valid_from=excluded.valid_from,
                valid_until=excluded.valid_until,
                superseded_by=excluded.superseded_by,
                status=excluded.status,
                retirement_reason=excluded.retirement_reason,
                retired_at=excluded.retired_at,
                superseded_at=excluded.superseded_at,
                replacement_reason=excluded.replacement_reason,
                replacement_kind=excluded.replacement_kind,
                updated_at=excluded.updated_at""",
            (
                mem.id,
                mem.memory_type,
                mem.content,
                mem.content_hash,
                mem.visibility,
                mem.owner_user_id,
                project_key,
                mem.repo_identifier,
                mem.corroboration_count,
                mem.valid_from.isoformat() if mem.valid_from else None,
                mem.valid_until.isoformat() if mem.valid_until else None,
                mem.superseded_by,
                status,
                mem.retirement_reason,
                mem.retired_at.isoformat() if mem.retired_at else None,
                mem.superseded_at.isoformat() if mem.superseded_at else None,
                mem.replacement_reason,
                mem.replacement_kind,
                mem.created_at.isoformat() if mem.created_at else now,
                mem.updated_at.isoformat() if mem.updated_at else now,
            ),
        )

    async def insert_memory_with_source_and_relation(
        self,
        mem: Memory,
        *,
        doc_id: str,
        source_type: str,
        excerpt: str | None = None,
        entity_ids: Sequence[int] | None = None,
        relation_outcome: RelationOutcomeBundle | None = None,
        source_updated_at: datetime | None,
        review: MemoryReview | None = None,
    ) -> str:
        """Insert a memory, source provenance, entities, relation audit, and optional review atomically."""
        async with self._write_lock:
            try:
                await self._assert_direct_source_write_allowed_unlocked(doc_id)
                await self._upsert_memory_preserving_created_at_unlocked(mem)
                await self._add_memory_source_unlocked(
                    mem.id,
                    doc_id,
                    source_type,
                    excerpt,
                    source_updated_at=source_updated_at,
                )
                await self._link_memory_entities_unlocked(mem.id, entity_ids)
                await self._rebuild_memory_fts_unlocked(
                    mem.id,
                    search_visible_statuses=set(allowed_search_statuses()),
                )
                if relation_outcome is not None:
                    await self._record_relation_outcome_bundle_unlocked(
                        relation_outcome,
                    )
                if review is not None:
                    now = _now_iso()
                    created_at = review.created_at.isoformat() if review.created_at else now
                    await self.db.execute(
                        """INSERT INTO memory_reviews (
                            id, kind, status, incumbent_memory_id, challenger_memory_id,
                            reason, review_note, reviewer,
                            expected_incumbent_updated_at, expected_challenger_updated_at,
                            expected_support_set_hash, replacement_kind, created_at, resolved_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            kind=excluded.kind,
                            status=excluded.status,
                            incumbent_memory_id=excluded.incumbent_memory_id,
                            challenger_memory_id=excluded.challenger_memory_id,
                            reason=excluded.reason,
                            review_note=excluded.review_note,
                            reviewer=excluded.reviewer,
                            expected_incumbent_updated_at=excluded.expected_incumbent_updated_at,
                            expected_challenger_updated_at=excluded.expected_challenger_updated_at,
                            expected_support_set_hash=excluded.expected_support_set_hash,
                            replacement_kind=excluded.replacement_kind,
                            resolved_at=excluded.resolved_at
                        WHERE memory_reviews.status = 'pending'""",
                        (
                            review.id,
                            review.kind,
                            review.status,
                            review.incumbent_memory_id,
                            review.challenger_memory_id,
                            review.reason,
                            review.review_note,
                            review.reviewer,
                            review.expected_incumbent_updated_at,
                            review.expected_challenger_updated_at,
                            review.expected_support_set_hash,
                            _validate_replacement_kind(review.replacement_kind),
                            created_at,
                            review.resolved_at.isoformat() if review.resolved_at else None,
                        ),
                    )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return mem.id

    async def rebuild_memory_fts(
        self,
        memory_id: str,
        *,
        search_visible_statuses: set[str],
    ) -> bool:
        """Rebuild one memory's FTS row from SQLite's canonical memory state."""
        async with self._write_lock:
            rebuilt = await self._rebuild_memory_fts_unlocked(
                memory_id,
                search_visible_statuses=search_visible_statuses,
            )
            await self.db.commit()
            return rebuilt

    async def _rebuild_memory_fts_unlocked(
        self,
        memory_id: str,
        *,
        search_visible_statuses: set[str],
    ) -> bool:
        async with self.db.execute(
            "SELECT content, status FROM memories WHERE id = ?",
            (memory_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return False

        await self.db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
        if normalize_memory_status(row["status"]) in search_visible_statuses:
            await self.db.execute(
                "INSERT INTO memories_fts (memory_id, content, entities_text) VALUES (?, ?, ?)",
                (memory_id, row["content"], await self._memory_entities_text(memory_id)),
            )
        return True

    async def _memory_entities_text(self, memory_id: str) -> str:
        """The FTS entities text of one Memory: its entities' canonical names in entity order."""
        async with self.db.execute(
            """SELECT e.canonical_name
               FROM memory_entities me
               JOIN entities e ON me.entity_id = e.id
               WHERE me.memory_id = ?
               ORDER BY e.id""",
            (memory_id,),
        ) as cursor:
            return " ".join([row[0] async for row in cursor])

    async def memory_search_text(self, memory_id: str) -> dict[str, str] | None:
        """The content and entities text one Memory's FTS row should hold, or ``None`` without the Memory."""
        async with self.db.execute("SELECT content FROM memories WHERE id = ?", (memory_id,)) as cursor:
            row = await cursor.fetchone()
        if not row:
            return None
        return {"content": row[0], "entities_text": await self._memory_entities_text(memory_id)}

    async def list_memory_fts_entries(self) -> list[tuple[str, str, str]]:
        """Every FTS row as (memory_id, content, entities_text), duplicates included."""
        async with self.db.execute("SELECT memory_id, content, entities_text FROM memories_fts") as cursor:
            return [(row[0], row[1], row[2]) async for row in cursor]

    async def list_memory_ids(self) -> list[str]:
        """Every persisted Memory id in id order, whatever its lifecycle status."""
        return [str(row["id"]) for row in await self.db.execute_fetchall("SELECT id FROM memories ORDER BY id")]

    async def list_memory_statuses(self) -> dict[str, str]:
        """The lifecycle status of every persisted Memory, by id."""
        return {
            str(row["id"]): str(row["status"])
            for row in await self.db.execute_fetchall("SELECT id, status FROM memories")
        }

    async def _rebuild_all_memory_fts_unlocked(self) -> int:
        search_visible_statuses = set(allowed_search_statuses())
        memory_ids = await self.list_memory_ids()
        for memory_id in memory_ids:
            await self._rebuild_memory_fts_unlocked(
                memory_id,
                search_visible_statuses=search_visible_statuses,
            )
        return len(memory_ids)

    async def prune_memory_fts_orphans(self) -> int:
        """Remove FTS rows whose memory ID is not present in SQLite memories."""
        async with self._write_lock:
            cursor = await self.db.execute(
                """DELETE FROM memories_fts
                   WHERE NOT EXISTS (
                       SELECT 1 FROM memories WHERE memories.id = memories_fts.memory_id
                   )"""
            )
            await self.db.commit()
            return cursor.rowcount if cursor.rowcount is not None else 0

    async def get_memory(self, memory_id: str) -> Memory | None:
        async with self.db.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            return self._row_to_memory(row)

    async def list_memories_by_ids(self, memory_ids: Sequence[str]) -> list[Memory]:
        """Return persisted Memories in caller order, regardless of lifecycle status."""

        ordered_ids = tuple(dict.fromkeys(str(memory_id) for memory_id in memory_ids if memory_id))
        rows: dict[str, Memory] = {}
        for offset in range(0, len(ordered_ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ordered_ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            async with self.db.execute(
                f"SELECT * FROM memories WHERE id IN ({placeholders})",
                chunk,
            ) as cursor:
                async for row in cursor:
                    memory = self._row_to_memory(row)
                    rows[memory.id] = memory
        return [rows[memory_id] for memory_id in ordered_ids if memory_id in rows]

    async def list_active_memories(
        self,
        memory_ids: Sequence[str],
    ) -> list[Memory]:
        """Return active Memories in caller-provided order."""

        ordered_ids = tuple(dict.fromkeys(memory_ids))
        if not ordered_ids:
            return []
        rows: dict[str, Memory] = {}
        for offset in range(0, len(ordered_ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ordered_ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            async with self.db.execute(
                f"""SELECT m.* FROM memories AS m
                    WHERE m.id IN ({placeholders})
                      AND m.status = 'active'""",
                chunk,
            ) as cursor:
                async for row in cursor:
                    memory = self._row_to_memory(row)
                    rows[memory.id] = memory
        return [rows[memory_id] for memory_id in ordered_ids if memory_id in rows]

    async def list_active_candidate_memories(
        self,
        memory_ids: Sequence[str],
    ) -> list[CandidateMemory]:
        """Return lightweight provenance rows for active candidate IDs."""

        ordered_ids = tuple(dict.fromkeys(memory_ids))
        if not ordered_ids:
            return []
        placeholders = ", ".join("?" for _ in ordered_ids)
        candidates: list[CandidateMemory] = []
        async with self.db.execute(
            f"""SELECT m.id AS memory_id,
                       m.visibility,
                       m.owner_user_id,
                       m.repo_identifier,
                       m.created_at,
                       ms.source_id,
                       ms.doc_id,
                       ms.doc_id AS source_lineage_id,
                       NULL AS doc_revision_id,
                       NULL AS source_anchor,
                       NULL AS source_metadata_json
                  FROM memories AS m
                  LEFT JOIN memory_sources AS ms ON ms.memory_id = m.id
                 WHERE m.id IN ({placeholders})
                   AND m.status = 'active'
                 ORDER BY m.id, ms.source_id, ms.doc_id""",
            ordered_ids,
        ) as cursor:
            async for row in cursor:
                candidates.append(self._row_to_candidate_memory(row))
        return candidates

    async def get_memories_by_source_doc(
        self,
        doc_id: str,
        *,
        support_kind: str | None = "extracted",
    ) -> list[Memory]:
        results: list[Memory] = []
        params: list[str] = [doc_id]
        kind_clause = ""
        if support_kind is not None:
            kind_clause = " AND ms.support_kind = ?"
            params.append(support_kind)
        async with self.db.execute(
            """SELECT m.* FROM memories m
               JOIN memory_sources ms ON m.id = ms.memory_id
               WHERE ms.doc_id = ?"""
            + kind_clause,
            params,
        ) as cursor:
            async for row in cursor:
                results.append(self._row_to_memory(row))
        return results

    async def get_candidate_memories_by_source_doc(
        self,
        *,
        doc_id: str,
        support_kind: str | None = None,
    ) -> list[CandidateMemory]:
        """Return complete same-document candidate Memories for relation checks."""
        params: list[str] = [doc_id]
        kind_clause = ""
        if support_kind is not None:
            kind_clause = " AND ms.support_kind = ?"
            params.append(support_kind)
        candidates: list[CandidateMemory] = []
        async with self.db.execute(
            """SELECT DISTINCT
                      m.id, m.visibility, m.owner_user_id, m.repo_identifier,
                      m.status, ms.source_id, ms.doc_id
                 FROM memories m
                 JOIN memory_sources ms ON m.id = ms.memory_id
                WHERE ms.doc_id = ?
                  AND m.status = 'active'"""
            + kind_clause
            + """
                ORDER BY m.id""",
            params,
        ) as cursor:
            async for row in cursor:
                candidates.append(
                    CandidateMemory(
                        memory_id=row["id"],
                        source_id=row["source_id"],
                        doc_id=row["doc_id"],
                        source_lineage_id=row["doc_id"],
                        visibility=row["visibility"],
                        owner_user_id=row["owner_user_id"],
                        repo_identifier=row["repo_identifier"],
                    )
                )
        return candidates

    async def get_candidate_memories_by_source_anchor(
        self,
        *,
        source_id: str,
        source_anchor: str,
    ) -> list[CandidateMemory]:
        """Return complete exact-anchor candidates from current evidence relations."""
        candidates: list[CandidateMemory] = []
        async with self.db.execute(
            """SELECT DISTINCT
                      m.id AS memory_id, m.visibility, m.owner_user_id,
                      m.repo_identifier, eu.source_id, eu.doc_id,
                      eu.doc_revision_id, eu.source_anchor,
                      eu.source_lineage_id, eu.source_metadata_json
                 FROM evidence_units eu
                 JOIN evidence_relations er ON er.evidence_unit_id = eu.id
                 JOIN memories m ON m.id = er.memory_id
                WHERE eu.source_id = ?
                  AND eu.source_anchor = ?
                  AND m.status = 'active'
                ORDER BY m.id""",
            (source_id, source_anchor),
        ) as cursor:
            async for row in cursor:
                candidates.append(self._row_to_candidate_memory(row))
        return candidates

    async def get_candidate_memories_by_existing_relation_graph(
        self,
        *,
        evidence_unit_id: str,
    ) -> list[CandidateMemory]:
        """Return active candidates already related to this Evidence Unit."""
        candidates: list[CandidateMemory] = []
        async with self.db.execute(
            """SELECT DISTINCT
                      m.id AS memory_id, m.visibility, m.owner_user_id,
                      m.repo_identifier, eu.source_id, eu.doc_id,
                      eu.doc_revision_id, eu.source_anchor,
                      eu.source_lineage_id, eu.source_metadata_json
                 FROM evidence_units eu
                 JOIN evidence_relations er ON er.evidence_unit_id = eu.id
                 JOIN memories m ON m.id = er.memory_id
                WHERE eu.id = ?
                  AND m.status = 'active'
                ORDER BY m.id""",
            (evidence_unit_id,),
        ) as cursor:
            async for row in cursor:
                candidates.append(self._row_to_candidate_memory(row))
        return candidates

    async def update_memory_status(
        self,
        memory_id: str,
        status: str,
        *,
        reason: str | None = None,
    ) -> None:
        async with self._write_transaction():
            await self._update_memory_status_unlocked(memory_id, status, reason=reason)
            await self.db.commit()

    async def update_memory_status_with_relation_outcome(
        self,
        memory_id: str,
        status: str,
        *,
        reason: str | None = None,
        relation_outcome: RelationOutcomeBundle,
    ) -> None:
        async with self._write_lock:
            try:
                await self._update_memory_status_unlocked(
                    memory_id,
                    status,
                    reason=reason,
                    allowed_current_statuses=("active", "pending_review"),
                )
                await self._record_relation_outcome_bundle_unlocked(
                    relation_outcome,
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def _update_memory_status_unlocked(
        self,
        memory_id: str,
        status: str,
        *,
        reason: str | None = None,
        allowed_current_statuses: Sequence[str] | None = None,
    ) -> None:
        canonical = normalize_memory_status(status)
        if canonical != "active":
            await self._assert_no_active_source_support_unlocked(memory_id)
        now = _now_iso()
        guard_clause = ""
        guard_params: tuple[str, ...] = ()
        if allowed_current_statuses:
            placeholders = ", ".join("?" for _ in allowed_current_statuses)
            guard_clause = f" AND status IN ({placeholders})"
            guard_params = tuple(allowed_current_statuses)
        if canonical == "retired":
            cursor = await self.db.execute(
                f"""UPDATE memories SET
                    status = ?, retirement_reason = COALESCE(?, retirement_reason, 'admin_hidden'),
                    retired_at = COALESCE(retired_at, ?), updated_at = ?
                   WHERE id = ?{guard_clause}""",
                (canonical, reason, now, now, memory_id, *guard_params),
            )
        elif canonical == "active":
            cursor = await self.db.execute(
                f"""UPDATE memories SET
                    status = ?, retirement_reason = NULL, retired_at = NULL,
                    superseded_by = NULL, superseded_at = NULL,
                    replacement_reason = NULL, replacement_kind = NULL, updated_at = ?
                   WHERE id = ?{guard_clause}""",
                (canonical, now, memory_id, *guard_params),
            )
        else:
            if allowed_current_statuses:
                cursor = await self.db.execute(
                    f"UPDATE memories SET status = ?, updated_at = ? WHERE id = ?{guard_clause}",
                    (canonical, now, memory_id, *guard_params),
                )
            else:
                await self.db.execute(
                    "UPDATE memories SET status = ?, updated_at = ? WHERE id = ?",
                    (canonical, now, memory_id),
                )
                return
        if allowed_current_statuses and cursor.rowcount != 1:
            raise RuntimeError(f"memory {memory_id} cannot transition to {canonical} from its current lifecycle state")

    async def purge_memory(self, memory_id: str) -> bool:
        """Hard-delete a memory and its local indexes/provenance."""
        async with self._write_transaction():
            purged = await self._purge_memory_unlocked(memory_id)
            if purged:
                await self.db.commit()
            return purged

    async def _purge_memory_unlocked(self, memory_id: str) -> bool:
        """Delete a memory and its local indexes/provenance in the caller's transaction."""
        async with self.db.execute(
            "SELECT id FROM memories WHERE id = ?",
            (memory_id,),
        ) as cursor:
            exists = await cursor.fetchone()
        if not exists:
            return False

        now = _now_iso()
        await self.db.execute(
            """UPDATE memories SET
                superseded_by = NULL, superseded_at = NULL,
                replacement_reason = NULL, replacement_kind = NULL,
                status = 'retired',
                retirement_reason = 'privacy_removed',
                retired_at = COALESCE(retired_at, ?), updated_at = ?
               WHERE superseded_by = ?""",
            (now, now, memory_id),
        )
        await self.db.execute(
            "DELETE FROM memory_sources WHERE memory_id = ?",
            (memory_id,),
        )
        await self._delete_evidence_graph_for_memory_unlocked(memory_id)
        await self.db.execute(
            "DELETE FROM memory_entities WHERE memory_id = ?",
            (memory_id,),
        )
        await self.db.execute(
            "DELETE FROM memory_review_related_challengers WHERE challenger_memory_id = ?",
            (memory_id,),
        )
        await self.db.execute(
            """DELETE FROM memory_review_related_challengers
               WHERE review_id IN (
                   SELECT id FROM memory_reviews
                   WHERE incumbent_memory_id = ? OR challenger_memory_id = ?
               )""",
            (memory_id, memory_id),
        )
        await self.db.execute(
            """DELETE FROM memory_reviews
               WHERE incumbent_memory_id = ? OR challenger_memory_id = ?""",
            (memory_id, memory_id),
        )
        await self.db.execute(
            "DELETE FROM memories_fts WHERE memory_id = ?",
            (memory_id,),
        )
        await self.db.execute(
            "DELETE FROM memories WHERE id = ?",
            (memory_id,),
        )
        return True

    async def restore_memory_snapshot(
        self,
        memory: Memory,
        *,
        search_visible_statuses: set[str],
    ) -> None:
        """Restore one memory row and its FTS visibility from a captured snapshot."""
        _validate_visibility(memory.visibility, memory.owner_user_id)
        project_key = normalize_project_key(memory.project_key)
        entity_names = await self.get_memory_entity_names(memory.id)
        entities_text = " ".join(entity_names)
        search_visible = memory.status in search_visible_statuses
        async with self._write_transaction():
            await self.db.execute(
                """UPDATE memories SET
                    memory_type = ?, content = ?, content_hash = ?,
                    visibility = ?, owner_user_id = ?, project_key = ?,
                    repo_identifier = ?,
                    corroboration_count = ?,
                    valid_from = ?, valid_until = ?, superseded_by = ?,
                    status = ?, retirement_reason = ?, retired_at = ?,
                    superseded_at = ?, replacement_reason = ?, replacement_kind = ?,
                    updated_at = ?
                   WHERE id = ?""",
                (
                    memory.memory_type,
                    memory.content,
                    memory.content_hash,
                    memory.visibility,
                    memory.owner_user_id,
                    project_key,
                    memory.repo_identifier,
                    memory.corroboration_count,
                    memory.valid_from.isoformat() if memory.valid_from else None,
                    memory.valid_until.isoformat() if memory.valid_until else None,
                    memory.superseded_by,
                    memory.status,
                    memory.retirement_reason,
                    memory.retired_at.isoformat() if memory.retired_at else None,
                    memory.superseded_at.isoformat() if memory.superseded_at else None,
                    memory.replacement_reason,
                    memory.replacement_kind,
                    memory.updated_at.isoformat() if memory.updated_at else None,
                    memory.id,
                ),
            )
            await self.db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory.id,))
            if search_visible:
                await self.db.execute(
                    "INSERT INTO memories_fts (memory_id, content, entities_text) VALUES (?, ?, ?)",
                    (memory.id, memory.content, entities_text),
                )
            await self.db.commit()

    async def corroborate_memory(
        self,
        memory_id: str,
        doc_id: str,
        source_type: str,
        excerpt: str | None = None,
        *,
        support_kind: str = "extracted",
        source_updated_at: datetime | None,
    ) -> str:
        """Corroborate the projection owned by the persisted Document's Source.

        Secondary Configured Sources that overlap the same provider document are
        attached only through an explicit Lifecycle Plan carrying ``source_id``.
        """
        async with self._write_transaction():
            outcome = await self._corroborate_memory_unlocked(
                memory_id,
                doc_id,
                source_type,
                excerpt,
                support_kind=support_kind,
                source_updated_at=source_updated_at,
            )
            await self.db.commit()
            return outcome

    async def corroborate_memory_with_relation_outcome(
        self,
        memory_id: str,
        doc_id: str,
        source_type: str,
        excerpt: str | None = None,
        *,
        support_kind: str = "extracted",
        relation_outcome: RelationOutcomeBundle,
        source_updated_at: datetime | None,
    ) -> str:
        """Add a supporting source and its Evidence Relation audit atomically."""
        async with self._write_lock:
            try:
                outcome = await self._corroborate_memory_unlocked(
                    memory_id,
                    doc_id,
                    source_type,
                    excerpt,
                    support_kind=support_kind,
                    source_updated_at=source_updated_at,
                )
                await self._record_relation_outcome_bundle_unlocked(
                    relation_outcome,
                )
                await self.db.commit()
                return outcome
            except Exception:
                await self.db.rollback()
                raise

    async def _corroborate_memory_unlocked(
        self,
        memory_id: str,
        doc_id: str,
        source_type: str,
        excerpt: str | None = None,
        *,
        source_id: str | None = None,
        support_kind: str = "extracted",
        source_updated_at: datetime | None,
    ) -> str:
        resolved_source_id = await self._resolve_memory_source_id_unlocked(
            doc_id,
            source_id=source_id,
        )
        async with self.db.execute(
            """SELECT excerpt, support_kind, source_updated_at
               FROM memory_sources
               WHERE memory_id = ? AND source_id = ? AND doc_id = ?""",
            (memory_id, resolved_source_id, doc_id),
        ) as cursor:
            existing = await cursor.fetchone()

        if existing:
            existing_excerpt = existing["excerpt"]
            existing_kind = existing["support_kind"]
            existing_source_updated_at = existing["source_updated_at"]
            next_kind = existing_kind
            if existing_kind == "corroborated" and support_kind == "extracted":
                next_kind = "extracted"
            next_source_updated_at = _utc_iso(source_updated_at) if source_updated_at is not None else None

            should_update_excerpt = bool(
                excerpt
                and excerpt != existing_excerpt
                and (not existing_excerpt or len(excerpt) > len(existing_excerpt))
            )
            if (
                should_update_excerpt
                or next_kind != existing_kind
                or next_source_updated_at != existing_source_updated_at
            ):
                await self.db.execute(
                    """UPDATE memory_sources
                       SET source_type = ?, excerpt = ?, support_kind = ?, source_updated_at = ?
                       WHERE memory_id = ? AND source_id = ? AND doc_id = ?""",
                    (
                        source_type,
                        excerpt if should_update_excerpt else existing_excerpt,
                        next_kind,
                        next_source_updated_at,
                        memory_id,
                        resolved_source_id,
                        doc_id,
                    ),
                )
                return "updated"
            return "unchanged"

        cursor = await self.db.execute(
            """INSERT OR IGNORE INTO memory_sources (
                memory_id, doc_id, source_id, source_type, excerpt, support_kind, source_updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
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
        if cursor.rowcount:
            await self.db.execute(
                """UPDATE memories SET
                    corroboration_count = corroboration_count + 1,
                    updated_at = ?
                   WHERE id = ?""",
                (_now_iso(), memory_id),
            )
        return "inserted" if cursor.rowcount else "unchanged"

    async def _supersede_memory_unlocked(
        self,
        old_id: str,
        new_memory: Memory,
        *,
        replacement_reason: str | None = None,
        replacement_kind: ReplacementKind,
    ) -> None:
        if old_id == new_memory.id:
            raise ValueError("cannot supersede a memory with itself")
        await self._assert_no_active_source_support_unlocked(old_id)
        replacement_kind = _validate_replacement_kind(replacement_kind)
        _validate_visibility(new_memory.visibility, new_memory.owner_user_id)
        now = _now_iso()
        await self._upsert_memory_preserving_created_at_unlocked(new_memory)
        await self.db.execute(
            """UPDATE memories SET
                status = 'superseded', superseded_by = ?, valid_until = ?,
                superseded_at = ?, replacement_reason = ?, replacement_kind = ?, updated_at = ?
               WHERE id = ?""",
            (
                new_memory.id,
                _today_iso(),
                now,
                replacement_reason,
                replacement_kind,
                now,
                old_id,
            ),
        )
        await self._stale_pending_reviews_unlocked(
            (old_id,),
            now=now,
        )
        await self._rebuild_memory_fts_unlocked(
            new_memory.id,
            search_visible_statuses=set(allowed_search_statuses()),
        )

    async def _assert_no_active_source_support_unlocked(self, memory_id: str) -> None:
        async with self.db.execute(
            """SELECT 1 FROM memory_unit_support_assertions
                WHERE memory_id = ? AND active = 1 LIMIT 1""",
            (memory_id,),
        ) as cursor:
            if await cursor.fetchone() is not None:
                raise ValueError(
                    "direct terminal Memory transition rejected while active source support remains; "
                    "projected lifecycle required"
                )

    async def _consume_correction_support_set_unlocked(
        self,
        memory_id: str,
        *,
        expected_support_set_hash: str,
    ) -> None:
        actual_hash = await self._memory_unit_support_set_hash_unlocked(memory_id)
        if actual_hash != expected_support_set_hash:
            raise ValueError("memory correction support set changed")
        await self.db.execute(
            "UPDATE memory_unit_support_assertions SET active = 0, removed_at = ? "
            "WHERE memory_id = ? AND active = 1",
            (_now_iso(), memory_id),
        )

    async def _assert_direct_source_write_allowed_unlocked(self, doc_id: str) -> None:
        writers = await self._document_writer_source_ids_unlocked(doc_id)
        if not writers:
            return
        placeholders = ", ".join("?" for _ in writers)
        async with self.db.execute(
            f"SELECT 1 FROM sources WHERE id IN ({placeholders}) LIMIT 1",
            writers,
        ) as cursor:
            configured_writer = await cursor.fetchone()
        if configured_writer is not None:
            raise ValueError(
                "direct configured-source Memory write rejected; projected lifecycle required"
            )

    async def supersede_memory_with_source_and_relation(
        self,
        old_id: str,
        new_memory: Memory,
        *,
        replacement_kind: ReplacementKind,
        doc_id: str,
        source_type: str,
        excerpt: str | None = None,
        replacement_reason: str | None = None,
        carry_revision_sources: bool = False,
        entity_ids: Sequence[int] | None = None,
        relation_outcome: RelationOutcomeBundle | None = None,
        source_updated_at: datetime | None,
    ) -> None:
        """Supersede a memory and persist replacement provenance/relation audit atomically."""
        async with self._write_lock:
            try:
                await self._supersede_memory_unlocked(
                    old_id,
                    new_memory,
                    replacement_reason=replacement_reason,
                    replacement_kind=replacement_kind,
                )
                replacement_source_id = await self._resolve_memory_source_id_unlocked(
                    doc_id,
                    source_id=None,
                )
                if carry_revision_sources:
                    async with self.db.execute(
                        "SELECT * FROM memory_sources WHERE memory_id = ?",
                        (old_id,),
                    ) as cursor:
                        async for row in cursor:
                            d = dict(row)
                            if d["doc_id"] == doc_id and d["source_id"] == replacement_source_id:
                                continue
                            await self._add_memory_source_unlocked(
                                new_memory.id,
                                d["doc_id"],
                                d["source_type"],
                                d["excerpt"],
                                source_id=d["source_id"],
                                support_kind=d.get("support_kind", "extracted"),
                                source_updated_at=_parse_dt(d.get("source_updated_at")),
                            )
                await self._add_memory_source_unlocked(
                    new_memory.id,
                    doc_id,
                    source_type,
                    excerpt,
                    source_id=replacement_source_id,
                    source_updated_at=source_updated_at,
                )
                await self._link_memory_entities_unlocked(new_memory.id, entity_ids)
                await self._rebuild_memory_fts_unlocked(
                    new_memory.id,
                    search_visible_statuses=set(allowed_search_statuses()),
                )
                if relation_outcome is not None:
                    await self._record_relation_outcome_bundle_unlocked(
                        relation_outcome,
                    )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def query_memory_admin_page(
        self,
        *,
        scope: MemoryScope,
        filters: MemoryAdminListFilters,
        limit: int,
        offset: int,
    ) -> MemoryAdminQueryPage:
        predicate_sql, predicate_params = visible_sql(scope, "m")
        subscription_condition, subscription_params = _enabled_source_visibility_condition(
            await self.list_disabled_source_ids_for_user(scope.user_id)
        )
        if filters.search:
            fts_query = _admin_fts_query(filters.search)
            like_query = _admin_like_pattern(filters.search)
            conditions: list[str] = [
                predicate_sql,
                """(
                    m.id IN (
                        SELECT memory_id
                        FROM memories_fts
                        WHERE memories_fts MATCH ?
                    )
                    OR EXISTS (
                        SELECT 1
                        FROM memory_sources ms_search
                        JOIN documents d_search ON ms_search.doc_id = d_search.doc_id
                        WHERE ms_search.memory_id = m.id
                          AND (
                            d_search.doc_id LIKE ? ESCAPE '\\'
                            OR d_search.title LIKE ? ESCAPE '\\'
                            OR d_search.source_url LIKE ? ESCAPE '\\'
                          )
                    )
                )""",
            ]
            params: list[Any] = [
                *predicate_params,
                fts_query,
                like_query,
                like_query,
                like_query,
            ]
            if subscription_condition:
                conditions.append(subscription_condition)
                params.extend(subscription_params)

            if filters.source:
                conditions.append(
                    """EXISTS (
                        SELECT 1
                        FROM memory_sources ms_filter
                        WHERE ms_filter.memory_id = m.id
                          AND ms_filter.source_id = ?
                    )"""
                )
                params.append(filters.source)
            if filters.memory_type:
                conditions.append("m.memory_type = ?")
                params.append(filters.memory_type)
            if filters.status:
                conditions.append("m.status = ?")
                params.append(normalize_memory_status(filters.status))
            if filters.project:
                conditions.append("m.project_key = ?")
                params.append(filters.project)

            where_clause = " AND ".join(conditions)
            memories: list[Memory] = []
            query = (
                f"SELECT DISTINCT m.* FROM memories m WHERE {where_clause} ORDER BY m.updated_at DESC LIMIT ? OFFSET ?"
            )
            async with self.db.execute(query, [*params, limit, offset]) as cursor:
                async for row in cursor:
                    memories.append(self._row_to_memory(row))

            count_query = f"SELECT COUNT(DISTINCT m.id) FROM memories m WHERE {where_clause}"
            async with self.db.execute(count_query, params) as cursor:
                total_row = await cursor.fetchone()
                total = total_row[0] if total_row else 0
            return MemoryAdminQueryPage(memories=memories, total=total)

        query = "SELECT DISTINCT m.* FROM memories m"
        joins: list[str] = []
        conditions: list[str] = [predicate_sql]
        params = list(predicate_params)
        if subscription_condition:
            conditions.append(subscription_condition)
            params.extend(subscription_params)

        if filters.source:
            joins.append("JOIN memory_sources ms ON m.id = ms.memory_id")
            conditions.append("ms.source_id = ?")
            params.append(filters.source)
        if filters.memory_type:
            conditions.append("m.memory_type = ?")
            params.append(filters.memory_type)
        if filters.status:
            conditions.append("m.status = ?")
            params.append(normalize_memory_status(filters.status))
        if filters.project:
            conditions.append("m.project_key = ?")
            params.append(filters.project)

        join_clause = " ".join(joins)
        where_clause = " AND ".join(conditions)

        count_q = f"SELECT COUNT(DISTINCT m.id) FROM memories m {join_clause} WHERE {where_clause}"
        async with self.db.execute(count_q, params) as cursor:
            total_row = await cursor.fetchone()
            total = total_row[0] if total_row else 0

        full_q = f"{query} {join_clause} WHERE {where_clause} ORDER BY m.updated_at DESC LIMIT ? OFFSET ?"
        memories = []
        async with self.db.execute(full_q, [*params, limit, offset]) as cursor:
            async for row in cursor:
                memories.append(self._row_to_memory(row))
        return MemoryAdminQueryPage(memories=memories, total=total)

    async def count_memory_admin_projects(self, *, scope: MemoryScope) -> dict[str, int]:
        predicate_sql, predicate_params = visible_sql(scope, "m")
        conditions = [predicate_sql, "m.project_key IS NOT NULL"]
        params: list[Any] = list(predicate_params)
        subscription_condition, subscription_params = _enabled_source_visibility_condition(
            await self.list_disabled_source_ids_for_user(scope.user_id)
        )
        if subscription_condition:
            conditions.append(subscription_condition)
            params.extend(subscription_params)
        counts: dict[str, int] = {}
        async with self.db.execute(
            f"SELECT m.project_key, COUNT(*) FROM memories m WHERE {' AND '.join(conditions)} GROUP BY m.project_key",
            params,
        ) as cursor:
            async for project_key, count in cursor:
                counts[project_key] = count
        return counts

    async def count_memories(
        self,
        type: str | None = None,
        status: str | None = None,
    ) -> int:
        query = "SELECT COUNT(*) FROM memories WHERE 1=1"
        params: list = []
        if type:
            query += " AND memory_type = ?"
            params.append(type)
        if status:
            query += " AND status = ?"
            params.append(normalize_memory_status(status))
        async with self.db.execute(query, params) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def get_memories_with_deleted_sources(self) -> list[Memory]:
        """Return active memories whose source documents no longer exist."""
        results: list[Memory] = []
        async with self.db.execute(
            """SELECT m.* FROM memories m
               WHERE m.status = 'active'
               AND NOT EXISTS (
                   SELECT 1 FROM memory_sources ms
                   JOIN documents d ON ms.doc_id = d.doc_id
                   WHERE ms.memory_id = m.id
               )"""
        ) as cursor:
            async for row in cursor:
                results.append(self._row_to_memory(row))
        return results

    async def retire_expired_memories(self) -> int:
        """Retire active memories whose ``valid_until`` date has passed."""
        async with self._write_transaction():
            now = _now_iso()
            today = _today_iso()
            async with self.db.execute(
                """SELECT id FROM memories
                   WHERE status = 'active'
                     AND valid_until IS NOT NULL
                     AND valid_until < ?""",
                (today,),
            ) as rows:
                expiring_ids = tuple([str(row["id"]) async for row in rows])
            cursor = await self.db.execute(
                """UPDATE memories SET
                    status = 'retired', retirement_reason = 'expired',
                    retired_at = COALESCE(retired_at, ?), updated_at = ?
                   WHERE status = 'active'
                   AND valid_until IS NOT NULL
                   AND valid_until < ?""",
                (now, now, today),
            )
            await self._stale_pending_reviews_unlocked(
                expiring_ids,
                now=now,
            )
            await self.db.commit()
            return cursor.rowcount

    async def get_expired_memories(self) -> list[Memory]:
        """Return active memories whose valid_until date has passed."""
        results: list[Memory] = []
        today = _today_iso()
        async with self.db.execute(
            """SELECT * FROM memories
               WHERE status = 'active'
               AND valid_until IS NOT NULL
               AND valid_until < ?""",
            (today,),
        ) as cursor:
            async for row in cursor:
                results.append(self._row_to_memory(row))
        return results

    async def count_searchable_memories(self) -> int:
        """Count the Memories a search can return, each of which has one vector."""
        statuses = allowed_search_statuses()
        placeholders = ", ".join("?" for _ in statuses)
        async with self.db.execute(
            f"SELECT COUNT(*) FROM memories WHERE status IN ({placeholders})",
            statuses,
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0])

    async def count_memories_kept_without_vectors(self) -> int:
        """Count the searchable Memories that no pending vector work will give a vector.

        These are the Memories kept while the installation had no embedding
        model: only a rebuild of the vector index embeds them.
        """
        statuses = allowed_search_statuses()
        placeholders = ", ".join("?" for _ in statuses)
        async with self.db.execute(
            f"""SELECT COUNT(*) FROM memories m
                 WHERE m.status IN ({placeholders})
                   AND NOT EXISTS (
                       SELECT 1 FROM lifecycle_vector_outbox o
                        WHERE o.memory_id = m.id AND o.operation = 'upsert' AND o.status = 'pending'
                   )
                   AND NOT EXISTS (
                       SELECT 1 FROM review_vector_outbox o
                        WHERE o.memory_id = m.id AND o.operation = 'upsert' AND o.status = 'pending'
                   )""",
            statuses,
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0])

    async def list_searchable_memory_ids(self, *, after: str = "", limit: int) -> list[str]:
        """List the IDs of searchable Memories in ID order, a page at a time."""
        statuses = allowed_search_statuses()
        placeholders = ", ".join("?" for _ in statuses)
        async with self.db.execute(
            f"""SELECT id FROM memories
                 WHERE status IN ({placeholders}) AND id > ?
                 ORDER BY id LIMIT ?""",
            (*statuses, after, limit),
        ) as cursor:
            return [str(row["id"]) async for row in cursor]

    def _row_to_memory(self, row) -> Memory:
        d = dict(row)
        return Memory(
            id=d["id"],
            memory_type=d["memory_type"],
            content=d["content"],
            content_hash=d["content_hash"],
            visibility=d["visibility"],
            owner_user_id=d["owner_user_id"],
            project_key=d["project_key"],
            repo_identifier=d.get("repo_identifier"),
            corroboration_count=d["corroboration_count"],
            valid_from=_parse_date(d.get("valid_from")),
            valid_until=_parse_date(d.get("valid_until")),
            superseded_by=d.get("superseded_by"),
            status=d["status"],
            retirement_reason=d.get("retirement_reason"),
            retired_at=_parse_dt(d.get("retired_at")),
            superseded_at=_parse_dt(d.get("superseded_at")),
            replacement_reason=d.get("replacement_reason"),
            replacement_kind=d.get("replacement_kind"),
            created_at=_parse_dt(d.get("created_at")),
            updated_at=_parse_dt(d.get("updated_at")),
        )

    def _row_to_candidate_memory(self, row) -> CandidateMemory:
        d = dict(row)
        try:
            source_metadata = json.loads(d.get("source_metadata_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            source_metadata = {}
        return CandidateMemory(
            memory_id=d["memory_id"],
            source_id=d.get("source_id"),
            doc_id=d.get("doc_id"),
            source_lineage_id=d.get("source_lineage_id"),
            visibility=d["visibility"],
            owner_user_id=d.get("owner_user_id"),
            repo_identifier=d.get("repo_identifier"),
            doc_revision_id=d.get("doc_revision_id"),
            source_anchor=d.get("source_anchor"),
            source_metadata=source_metadata,
            created_at=_parse_dt(d.get("created_at")),
        )

