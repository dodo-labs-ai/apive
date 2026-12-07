"""Memory Relations and their dismissals."""

from __future__ import annotations

import logging
import uuid
from typing import Collection, Mapping, Sequence

from apive.storage.access_predicate import visible_sql
from apive.storage.adapters.context import (
    ACTIVE_ONLY,
    AccessScope,
    memory_scope,
)
from apive.storage.adapters.protocols import (
    STORAGE_BIND_CHUNK_SIZE,
)
from apive.storage.memory_records.memory_relation import (
    MAX_RELATIONS_PER_MEMORY,
    CurrentMemoryRelation,
    MemoryRelationDismissal,
    MemoryRelationLabel,
    RelationDismissalConflict,
    pair_key,
)


from apive.storage.database.memory.rows import (
    _ACTIVE_RELATION_DISMISSAL_SQL,
    _current_memory_relation_sql,
    _relation_dismissal_audit_event,
    _relation_read_order_sql,
    _row_to_current_memory_relation,
    _row_to_memory_relation_dismissal,
)
from apive.storage.database.rows import (
    _now_iso,
)

logger = logging.getLogger(__name__)



class MemoryRelationsMixin:
    """The ``Database`` methods of: memory Relations and their dismissals."""

    async def list_memory_relations(
        self,
        memory_ids: Sequence[str],
        scope: AccessScope,
    ) -> Mapping[str, tuple[CurrentMemoryRelation, ...]]:
        """Return the current relations of each Memory, most consequential label first."""

        ordered_ids = tuple(dict.fromkeys(str(memory_id) for memory_id in memory_ids if memory_id))
        relations: dict[str, list[CurrentMemoryRelation]] = {
            memory_id: [] for memory_id in ordered_ids
        }
        current_sql, current_params = _current_memory_relation_sql(scope)
        order_sql, order_params = _relation_read_order_sql("sides.label")
        for start in range(0, len(ordered_ids), STORAGE_BIND_CHUNK_SIZE):
            batch = ordered_ids[start : start + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in batch)
            rows = await self.db.execute_fetchall(
                f"""
                WITH current_relations AS (
                    SELECT r.* {current_sql}
                       AND (r.memory_low_id IN ({placeholders}) OR r.memory_high_id IN ({placeholders}))
                ), sides AS (
                    SELECT cr.memory_low_id AS memory_id, cr.*
                      FROM current_relations cr WHERE cr.memory_low_id IN ({placeholders})
                    UNION ALL
                    SELECT cr.memory_high_id AS memory_id, cr.*
                      FROM current_relations cr WHERE cr.memory_high_id IN ({placeholders})
                ), ranked AS (
                    SELECT sides.*,
                           ROW_NUMBER() OVER (
                               PARTITION BY sides.memory_id
                               ORDER BY {order_sql}, sides.decided_at DESC,
                                        sides.memory_low_id, sides.memory_high_id
                           ) AS position
                      FROM sides
                )
                SELECT * FROM ranked
                 WHERE position <= ?
                 ORDER BY memory_id, position
                """,
                [
                    *current_params,
                    *batch,
                    *batch,
                    *batch,
                    *batch,
                    *order_params,
                    MAX_RELATIONS_PER_MEMORY,
                ],
            )
            for row in rows:
                relations[str(row["memory_id"])].append(_row_to_current_memory_relation(row))
        return {memory_id: tuple(items) for memory_id, items in relations.items()}

    async def list_current_memory_relations(
        self,
        scope: AccessScope,
        *,
        labels: Collection[MemoryRelationLabel] | None = None,
    ) -> tuple[CurrentMemoryRelation, ...]:
        """Every relation current for the caller, newest decision first.

        ``labels`` keeps the relations stored with one of these labels.
        """

        current_sql, current_params = _current_memory_relation_sql(scope)
        label_sql, label_params = "", []
        if labels is not None:
            label_sql = f"AND r.label IN ({', '.join('?' for _ in labels)})"
            label_params = [label.value for label in labels]
        rows = await self.db.execute_fetchall(
            f"""SELECT r.* {current_sql} {label_sql}
                 ORDER BY r.decided_at DESC, r.memory_low_id, r.memory_high_id""",
            [*current_params, *label_params],
        )
        return tuple(_row_to_current_memory_relation(row) for row in rows)

    async def record_memory_relation_dismissal(
        self,
        *,
        memory_id: str,
        counterpart_memory_id: str,
        label: MemoryRelationLabel,
        expected_content_hash: str,
        counterpart_expected_content_hash: str,
        actor: str,
        note: str | None = None,
    ) -> MemoryRelationDismissal:
        """Dismiss one relation label for both Memories' current content.

        Dismissing the same label for the same content again returns the
        dismissal already in force.
        """

        if label is MemoryRelationLabel.NONE:
            raise ValueError("a none label is not a relation to dismiss")
        low_id, high_id = pair_key(memory_id, counterpart_memory_id)
        expected = {
            memory_id: expected_content_hash,
            counterpart_memory_id: counterpart_expected_content_hash,
        }
        async with self._write_lock:
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                current = await self._current_content_hashes_unlocked((low_id, high_id))
                if set(current) != {low_id, high_id}:
                    raise LookupError("relation Memory not found")
                if current != expected:
                    raise RelationDismissalConflict("memory_content_changed")
                existing = await self.db.execute_fetchall(
                    """SELECT * FROM cross_document_relation_dismissals
                        WHERE memory_low_id = ? AND memory_high_id = ? AND label = ?
                          AND low_content_hash = ? AND high_content_hash = ?
                          AND restored_at IS NULL""",
                    (low_id, high_id, label.value, current[low_id], current[high_id]),
                )
                if existing:
                    await self.db.rollback()
                    return _row_to_memory_relation_dismissal(existing[0])
                dismissal = MemoryRelationDismissal(
                    id=f"rdm-{uuid.uuid4().hex}",
                    memory_low_id=low_id,
                    memory_high_id=high_id,
                    label=label,
                    low_content_hash=current[low_id],
                    high_content_hash=current[high_id],
                    dismissed_by=actor,
                    dismissed_at=_now_iso(),
                    note=note,
                )
                await self.db.execute(
                    """INSERT INTO cross_document_relation_dismissals (
                           id, memory_low_id, memory_high_id, label,
                           low_content_hash, high_content_hash,
                           dismissed_by, dismissed_at, note
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        dismissal.id,
                        dismissal.memory_low_id,
                        dismissal.memory_high_id,
                        dismissal.label.value,
                        dismissal.low_content_hash,
                        dismissal.high_content_hash,
                        dismissal.dismissed_by,
                        dismissal.dismissed_at,
                        dismissal.note,
                    ),
                )
                await self._insert_memory_audit_event_unlocked(
                    _relation_dismissal_audit_event(
                        "cross_document_relation_dismissed",
                        dismissal,
                        memory_id=memory_id,
                        actor=actor,
                    )
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return dismissal

    async def restore_memory_relation_dismissals(
        self,
        *,
        memory_id: str,
        counterpart_memory_id: str,
        actor: str,
    ) -> tuple[MemoryRelationDismissal, ...]:
        """Undo the dismissals in force for one pair; returns the ones undone."""

        low_id, high_id = pair_key(memory_id, counterpart_memory_id)
        async with self._write_lock:
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                rows = await self.db.execute_fetchall(
                    f"""SELECT d.* {_ACTIVE_RELATION_DISMISSAL_SQL}
                          AND d.memory_low_id = ? AND d.memory_high_id = ?
                        ORDER BY d.dismissed_at, d.id""",
                    (low_id, high_id),
                )
                restored = tuple(_row_to_memory_relation_dismissal(row) for row in rows)
                restored_at = _now_iso()
                for dismissal in restored:
                    await self.db.execute(
                        """UPDATE cross_document_relation_dismissals
                              SET restored_by = ?, restored_at = ?
                            WHERE id = ? AND restored_at IS NULL""",
                        (actor, restored_at, dismissal.id),
                    )
                    await self._insert_memory_audit_event_unlocked(
                        _relation_dismissal_audit_event(
                            "cross_document_relation_restored",
                            dismissal,
                            memory_id=memory_id,
                            actor=actor,
                        )
                    )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return restored

    async def list_active_memory_relation_dismissals(
        self,
        memory_id: str,
        scope: AccessScope,
        *,
        limit: int,
    ) -> tuple[MemoryRelationDismissal, ...]:
        """The dismissals in force for one Memory's pairs, newest first.

        In force means not undone and bound to both current contents; both
        Memories are active and visible to the caller.
        """

        active = memory_scope(scope, ACTIVE_ONLY)
        low_visibility_sql, low_visibility_params = visible_sql(active, "dismissed_low")
        high_visibility_sql, high_visibility_params = visible_sql(active, "dismissed_high")
        rows = await self.db.execute_fetchall(
            f"""SELECT d.* {_ACTIVE_RELATION_DISMISSAL_SQL}
                  AND ? IN (d.memory_low_id, d.memory_high_id)
                  AND dismissed_low.status = 'active' AND dismissed_high.status = 'active'
                  AND {low_visibility_sql}
                  AND {high_visibility_sql}
                 ORDER BY d.dismissed_at DESC, d.id
                 LIMIT ?""",
            (memory_id, *low_visibility_params, *high_visibility_params, limit),
        )
        return tuple(_row_to_memory_relation_dismissal(row) for row in rows)

    async def _current_content_hashes_unlocked(self, memory_ids: Sequence[str]) -> dict[str, str]:
        hashes: dict[str, str] = {}
        for offset in range(0, len(memory_ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = tuple(memory_ids[offset : offset + STORAGE_BIND_CHUNK_SIZE])
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self.db.execute_fetchall(
                f"SELECT id, content_hash FROM memories WHERE id IN ({placeholders})",
                chunk,
            )
            hashes.update({str(row["id"]): str(row["content_hash"]) for row in rows})
        return hashes

