"""Memory Reviews, corrections and Review resolution."""

from __future__ import annotations

import json
import logging
from typing import Sequence

from apive.models import (
    DocumentRecord,
    Memory,
    MemoryReview,
    MemoryReviewRelatedChallenger,
    ReviewKind,
    ReviewStatus,
)
from apive.storage.access_predicate import visible_sql
from apive.storage.adapters.context import (
    MemoryScope,
    allowed_search_statuses,
)
from apive.storage.adapters.protocols import (
    STORAGE_BIND_CHUNK_SIZE,
)
from apive.storage.memory_records.audit import MemoryAuditEvent
from apive.storage.memory_records.lifecycle_plan import (
    LifecycleVectorOperation,
)


from apive.storage.database.rows import (
    _now_iso,
    _parse_dt,
    _today_iso,
    _validate_replacement_kind,
)

logger = logging.getLogger(__name__)



class MemoryReviewsMixin:
    """The ``Database`` methods of: memory Reviews, corrections and Review resolution."""


    async def get_memory_review(self, review_id: str) -> MemoryReview | None:
        async with self.db.execute(
            "SELECT * FROM memory_reviews WHERE id = ?",
            (review_id,),
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            return self._row_to_review(row)

    async def list_memory_review_related_challengers(
        self,
        review_id: str,
    ) -> list[MemoryReviewRelatedChallenger]:
        results: list[MemoryReviewRelatedChallenger] = []
        async with self.db.execute(
            """SELECT * FROM memory_review_related_challengers
               WHERE review_id = ?
               ORDER BY created_at, challenger_memory_id""",
            (review_id,),
        ) as cursor:
            async for row in cursor:
                d = dict(row)
                results.append(
                    MemoryReviewRelatedChallenger(
                        review_id=d["review_id"],
                        challenger_memory_id=d["challenger_memory_id"],
                        reason=d["reason"],
                        created_at=_parse_dt(d["created_at"]),
                    )
                )
        return results

    async def list_memory_review_related_challengers_many(
        self,
        review_ids: Sequence[str],
    ) -> list[MemoryReviewRelatedChallenger]:
        """Load related Review participants in bounded queries."""

        ids = tuple(dict.fromkeys(str(review_id) for review_id in review_ids if review_id))
        results: list[MemoryReviewRelatedChallenger] = []
        for offset in range(0, len(ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            async with self.db.execute(
                f"""SELECT * FROM memory_review_related_challengers
                    WHERE review_id IN ({placeholders})
                    ORDER BY review_id, created_at, challenger_memory_id""",
                chunk,
            ) as cursor:
                async for row in cursor:
                    results.append(
                        MemoryReviewRelatedChallenger(
                            review_id=row["review_id"],
                            challenger_memory_id=row["challenger_memory_id"],
                            reason=row["reason"],
                            created_at=_parse_dt(row["created_at"]),
                        )
                    )
        return results

    async def list_memory_reviews(
        self,
        status: str | None = None,
        kind: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[MemoryReview]:
        query = "SELECT * FROM memory_reviews WHERE 1=1"
        params: list = []
        if status:
            if status == "open":
                query += " AND status = 'pending'"
            else:
                query += " AND status = ?"
                params.append(status)
        if kind:
            query += " AND kind = ?"
            params.append(kind)
        query += " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        results: list[MemoryReview] = []
        async with self.db.execute(query, params) as cursor:
            async for row in cursor:
                results.append(self._row_to_review(row))
        return results

    async def filter_visible_ids(self, ids: Sequence[str], scope: MemoryScope) -> set[str]:
        """Return caller-visible ids through the canonical Memory predicate."""
        ordered_ids = tuple(dict.fromkeys(ids))
        visible: set[str] = set()
        predicate, predicate_params = visible_sql(scope, "m")
        for offset in range(0, len(ordered_ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ordered_ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self.db.execute_fetchall(
                f"SELECT m.id FROM memories m WHERE m.id IN ({placeholders}) AND {predicate}",
                (*chunk, *predicate_params),
            )
            visible.update(row["id"] for row in rows)
        return visible

    async def list_pending_memory_reviews_for_memories(self, memory_ids: Sequence[str]) -> list[MemoryReview]:
        """All pending supersede candidates involving the requested Memories."""
        ids = tuple(dict.fromkeys(memory_id for memory_id in memory_ids if memory_id))
        reviews: dict[str, MemoryReview] = {}
        for offset in range(0, len(ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self.db.execute_fetchall(
                f"""SELECT mr.* FROM memory_reviews mr
                    WHERE mr.status = ? AND mr.kind = ? AND (
                        mr.incumbent_memory_id IN ({placeholders})
                        OR mr.challenger_memory_id IN ({placeholders})
                        OR EXISTS (
                            SELECT 1 FROM memory_review_related_challengers rc
                            WHERE rc.review_id = mr.id
                              AND rc.challenger_memory_id IN ({placeholders})
                        )
                    ) ORDER BY mr.created_at DESC, mr.id DESC""",
                (ReviewStatus.PENDING.value, ReviewKind.SUPERSEDE.value, *chunk, *chunk, *chunk),
            )
            for row in rows:
                review = self._row_to_review(row)
                reviews[review.id] = review
        return list(reviews.values())

    async def resolve_memory_review(
        self,
        review_id: str,
        *,
        status: str,
        reviewer: str | None,
        review_note: str | None,
    ) -> None:
        async with self._write_lock:
            now = _now_iso()
            cursor = await self.db.execute(
                """UPDATE memory_reviews SET
                    status = ?, reviewer = ?, review_note = ?, resolved_at = ?
                   WHERE id = ? AND status = 'pending'""",
                (status, reviewer, review_note, now, review_id),
            )
            if cursor.rowcount != 1:
                await self.db.rollback()
                raise ValueError("memory review is not pending")
            await self.db.commit()

    async def apply_memory_review_resolution(
        self,
        review: MemoryReview,
        *,
        status: str,
        reviewer: str | None,
        review_note: str | None,
        incumbent: Memory,
        challenger: Memory,
        related_challengers: Sequence[Memory],
    ) -> None:
        """Commit one destructive workbench decision as one relational transaction."""

        if review.kind != "supersede":
            raise ValueError("atomic workbench resolution only supports supersede Reviews")
        if status not in {"approved", "rejected"}:
            raise ValueError("unsupported memory review resolution status")
        if incumbent.updated_at is None or challenger.updated_at is None:
            raise ValueError("review participants require persisted versions")
        expected_related = {memory.id: memory for memory in related_challengers}
        if len(expected_related) != len(related_challengers):
            raise ValueError("duplicate related Review participant")

        async with self._write_lock:
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                async with self.db.execute(
                    "SELECT * FROM memory_reviews WHERE id = ?",
                    (review.id,),
                ) as cursor:
                    stored_review = await cursor.fetchone()
                if (
                    stored_review is None
                    or stored_review["status"] != "pending"
                    or stored_review["kind"] != review.kind
                    or stored_review["incumbent_memory_id"] != incumbent.id
                    or stored_review["challenger_memory_id"] != challenger.id
                    or stored_review["expected_support_set_hash"]
                    != review.expected_support_set_hash
                ):
                    raise ValueError("memory review is not pending")

                related_rows = await self.db.execute_fetchall(
                    "SELECT challenger_memory_id FROM memory_review_related_challengers "
                    "WHERE review_id = ? ORDER BY challenger_memory_id",
                    (review.id,),
                )
                if {str(row["challenger_memory_id"]) for row in related_rows} != set(expected_related):
                    raise ValueError("memory review related participants changed")

                now = _now_iso()

                if status == "approved" and review.expected_support_set_hash is not None:
                    await self._consume_correction_support_set_unlocked(
                        incumbent.id,
                        expected_support_set_hash=review.expected_support_set_hash,
                    )
                    terminal_participants = related_challengers
                else:
                    terminal_participants = (
                        (incumbent, *related_challengers)
                        if status == "approved"
                        else (challenger, *related_challengers)
                    )
                for memory in terminal_participants:
                    await self._assert_no_active_source_support_unlocked(memory.id)

                async def guarded_status_update(
                    sql: str,
                    params: Sequence[object],
                    *,
                    participant: str,
                ) -> None:
                    cursor = await self.db.execute(sql, tuple(params))
                    if cursor.rowcount != 1:
                        raise ValueError(f"memory review participant changed: {participant}")

                if status == "approved":
                    await guarded_status_update(
                        """UPDATE memories SET
                               status = 'active', retirement_reason = NULL, retired_at = NULL,
                               superseded_by = NULL, superseded_at = NULL,
                               replacement_reason = NULL, replacement_kind = NULL,
                               updated_at = ?
                             WHERE id = ? AND status = 'pending_review' AND updated_at = ?""",
                        (now, challenger.id, challenger.updated_at.isoformat()),
                        participant=challenger.id,
                    )
                    await guarded_status_update(
                        """UPDATE memories SET
                               status = 'superseded', superseded_by = ?, superseded_at = ?,
                               valid_until = ?, replacement_reason = ?, replacement_kind = ?,
                               updated_at = ?
                             WHERE id = ? AND status = 'active' AND updated_at = ?""",
                        (
                            challenger.id,
                            now,
                            _today_iso(),
                            review.reason,
                            _validate_replacement_kind(review.replacement_kind),
                            now,
                            incumbent.id,
                            incumbent.updated_at.isoformat(),
                        ),
                        participant=incumbent.id,
                    )
                    await self.db.execute(
                        "DELETE FROM memories_fts WHERE memory_id IN (?, ?)",
                        (incumbent.id, challenger.id),
                    )
                    await self._rebuild_memory_fts_unlocked(
                        challenger.id,
                        search_visible_statuses=set(allowed_search_statuses()),
                    )
                    related_reason = "review_redundant"
                else:
                    await guarded_status_update(
                        """UPDATE memories SET
                               status = 'retired', retirement_reason = 'rejected',
                               retired_at = ?, updated_at = ?
                             WHERE id = ? AND status = 'pending_review' AND updated_at = ?""",
                        (now, now, challenger.id, challenger.updated_at.isoformat()),
                        participant=challenger.id,
                    )
                    await self.db.execute(
                        "DELETE FROM memories_fts WHERE memory_id = ?",
                        (challenger.id,),
                    )
                    related_reason = "rejected"

                for related in sorted(related_challengers, key=lambda item: item.id):
                    if related.updated_at is None:
                        raise ValueError("related Review participant requires a persisted version")
                    await guarded_status_update(
                        """UPDATE memories SET
                               status = 'retired', retirement_reason = ?,
                               retired_at = ?, updated_at = ?
                             WHERE id = ? AND status = 'pending_review' AND updated_at = ?""",
                        (
                            related_reason,
                            now,
                            now,
                            related.id,
                            related.updated_at.isoformat(),
                        ),
                        participant=related.id,
                    )
                    await self.db.execute(
                        "DELETE FROM memories_fts WHERE memory_id = ?",
                        (related.id,),
                    )

                vector_operations = (
                    (
                        (incumbent.id, LifecycleVectorOperation.DELETE),
                        (challenger.id, LifecycleVectorOperation.UPSERT),
                        *((related.id, LifecycleVectorOperation.DELETE) for related in related_challengers),
                    )
                    if status == "approved"
                    else (
                        (challenger.id, LifecycleVectorOperation.DELETE),
                        *((related.id, LifecycleVectorOperation.DELETE) for related in related_challengers),
                    )
                )
                for memory_id, operation in vector_operations:
                    await self._enqueue_review_vector_task_unlocked(
                        review.id,
                        memory_id,
                        operation,
                        now=now,
                    )

                resolution = await self.db.execute(
                    """UPDATE memory_reviews
                          SET status = ?, reviewer = ?, review_note = ?, resolved_at = ?
                        WHERE id = ? AND status = 'pending'""",
                    (status, reviewer, review_note, now, review.id),
                )
                if resolution.rowcount != 1:
                    raise ValueError("memory review is not pending")
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def apply_authorized_memory_correction(
        self,
        *,
        document: DocumentRecord,
        incumbent: Memory,
        challenger: Memory,
        provenance: str,
        review: MemoryReview,
        reviewer: str,
        review_note: str,
    ) -> None:
        """Create and approve one authorized correction in one transaction."""

        if review.kind != "supersede" or review.status != "pending":
            raise ValueError("authorized correction requires a pending supersede Review")
        if review.incumbent_memory_id != incumbent.id or review.challenger_memory_id != challenger.id:
            raise ValueError("authorized correction Review participants changed")
        if incumbent.updated_at is None or challenger.updated_at is None:
            raise ValueError("authorized correction participants require persisted versions")
        if challenger.status != "active":
            raise ValueError("authorized correction challenger must be active")
        if document.source != "user_correction":
            raise ValueError("authorized correction requires user_correction provenance")

        async with self._write_lock:
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                async with self.db.execute(
                    "SELECT status, updated_at FROM memories WHERE id = ?",
                    (incumbent.id,),
                ) as cursor:
                    stored_incumbent = await cursor.fetchone()
                if (
                    stored_incumbent is None
                    or stored_incumbent["status"] != "active"
                    or stored_incumbent["updated_at"] != incumbent.updated_at.isoformat()
                ):
                    raise ValueError("authorized correction incumbent changed")

                if review.expected_support_set_hash is None:
                    await self._assert_no_active_source_support_unlocked(incumbent.id)
                else:
                    await self._consume_correction_support_set_unlocked(
                        incumbent.id,
                        expected_support_set_hash=review.expected_support_set_hash,
                    )

                now = _now_iso()
                await self._upsert_document_unlocked(document)
                await self._upsert_memory_preserving_created_at_unlocked(challenger)
                await self._add_memory_source_unlocked(
                    challenger.id,
                    document.doc_id,
                    "user_correction",
                    provenance,
                    source_updated_at=challenger.updated_at,
                )
                update = await self.db.execute(
                    """UPDATE memories SET
                           status = 'superseded', superseded_by = ?, superseded_at = ?,
                           valid_until = ?, replacement_reason = ?, replacement_kind = ?,
                           updated_at = ?
                         WHERE id = ? AND status = 'active' AND updated_at = ?""",
                    (
                        challenger.id,
                        now,
                        _today_iso(),
                        review.reason,
                        _validate_replacement_kind(review.replacement_kind),
                        now,
                        incumbent.id,
                        incumbent.updated_at.isoformat(),
                    ),
                )
                if update.rowcount != 1:
                    raise ValueError("authorized correction incumbent changed")

                await self.db.execute(
                    "DELETE FROM memories_fts WHERE memory_id IN (?, ?)",
                    (incumbent.id, challenger.id),
                )
                await self._rebuild_memory_fts_unlocked(
                    challenger.id,
                    search_visible_statuses=set(allowed_search_statuses()),
                )
                await self._stale_pending_reviews_unlocked((incumbent.id,), now=now)
                created_at = review.created_at.isoformat() if review.created_at else now
                await self.db.execute(
                    """INSERT INTO memory_reviews (
                        id, kind, status, incumbent_memory_id, challenger_memory_id,
                        reason, review_note, reviewer,
                        expected_incumbent_updated_at, expected_challenger_updated_at,
                        expected_support_set_hash, replacement_kind, created_at, resolved_at
                    ) VALUES (?, ?, 'approved', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        review.id,
                        review.kind,
                        review.incumbent_memory_id,
                        review.challenger_memory_id,
                        review.reason,
                        review_note,
                        reviewer,
                        review.expected_incumbent_updated_at,
                        review.expected_challenger_updated_at,
                        review.expected_support_set_hash,
                        _validate_replacement_kind(review.replacement_kind),
                        created_at,
                        now,
                    ),
                )
                await self._enqueue_review_vector_task_unlocked(
                    review.id,
                    incumbent.id,
                    LifecycleVectorOperation.DELETE,
                    now=now,
                )
                await self._enqueue_review_vector_task_unlocked(
                    review.id,
                    challenger.id,
                    LifecycleVectorOperation.UPSERT,
                    now=now,
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    def _row_to_review(self, row) -> MemoryReview:
        d = dict(row)
        return MemoryReview(
            id=d["id"],
            kind=d["kind"],
            status=d["status"],
            incumbent_memory_id=d["incumbent_memory_id"],
            challenger_memory_id=d["challenger_memory_id"],
            reason=d.get("reason"),
            review_note=d.get("review_note"),
            reviewer=d.get("reviewer"),
            expected_incumbent_updated_at=d.get("expected_incumbent_updated_at"),
            expected_challenger_updated_at=d.get("expected_challenger_updated_at"),
            expected_support_set_hash=d.get("expected_support_set_hash"),
            replacement_kind=_validate_replacement_kind(d.get("replacement_kind") or "supersession"),
            created_at=_parse_dt(d.get("created_at")),
            resolved_at=_parse_dt(d.get("resolved_at")),
        )

    def _row_to_audit_event(self, row) -> MemoryAuditEvent:
        d = dict(row)

        def load_json(key: str, fallback):
            raw = d.get(key)
            if raw is None:
                return fallback
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                return fallback

        return MemoryAuditEvent(
            event_id=d["event_id"],
            operation_id=d["operation_id"],
            parent_event_id=d.get("parent_event_id"),
            occurred_at=_parse_dt(d.get("occurred_at")),
            actor_type=d.get("actor_type"),
            actor_id=d.get("actor_id"),
            run_id=d.get("run_id"),
            trace_id=d.get("trace_id"),
            source_id=d.get("source_id"),
            doc_id=d.get("doc_id"),
            memory_id=d.get("memory_id"),
            candidate_id=d.get("candidate_id"),
            review_id=d.get("review_id"),
            support_kind=d.get("support_kind"),
            event_type=d["event_type"],
            decision=d.get("decision"),
            reason=d.get("reason"),
            payload_class=d.get("payload_class"),
            before_snapshot=load_json("before_snapshot", None),
            after_snapshot=load_json("after_snapshot", None),
            evidence_refs=load_json("evidence_refs", []),
            model=d.get("model"),
            prompt_hash=d.get("prompt_hash"),
            config_hash=d.get("config_hash"),
            thresholds=load_json("thresholds", None),
            status=d["status"],
            payload=load_json("payload", {}),
            error=d.get("error"),
        )

