"""Relation discovery work and cross-source Review conversion."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from apive.storage.adapters.protocols import (
    STORAGE_BIND_CHUNK_SIZE,
)
from apive.storage.memory_records.audit import MemoryAuditEvent
from apive.storage.memory_records.cross_source_review import (
    CONVERSION_APPLIED_EVENT,
    CONVERSION_RERUN_REASON,
    CONVERTED_REVIEWS_DELETED_EVENT,
    CROSS_SOURCE_CONFLICT_REVIEW_KIND,
    DISMISSED_REVIEW_LABELS,
    ConversionCount,
    ConvertedReviewDecision,
    CrossSourceReviewConversionConflict,
    CrossSourceReviewConversionPlan,
    CrossSourceReviewConversionReceipt,
)
from apive.storage.memory_records.evidence import (
    RelationOutcomeBundle,
)
from apive.storage.memory_records.memory_relation import (
    MemoryRelationDecider,
    MemoryRelationOutcome,
    pair_key,
)
from apive.storage.memory_records.relation_discovery_contract import (
    RELATION_DISCOVERY_ERROR_MAX_CHARS,
    RELATION_DISCOVERY_LEASE_EXPIRED,
    RELATION_DISCOVERY_LEASE_EXPIRED_ERROR,
    RELATION_DISCOVERY_RERUN_EVENT,
    RelationDiscoveryRequest,
    RelationDiscoveryWork,
    RelationDiscoveryWorkSelection,
    RelationDiscoveryWorkStatus,
    relation_discovery_work_selection_sql,
    rerunnable_relation_discovery_work_sql,
    resolve_relation_discovery_actor_user_id,
)


from apive.storage.database.memory.rows import (
    _LEGACY_DISCOVERY_RELATION_SQL,
    _with_relation_snapshot_audit,
)
from apive.storage.database.rows import (
    _now_iso,
)

logger = logging.getLogger(__name__)



class RelationDiscoveryMixin:
    """The ``Database`` methods of: relation discovery work and cross-source Review conversion."""

    async def has_ready_relation_discovery_work(self, *, max_attempts: int) -> bool:
        """Return whether durable relation work is ready for a lease attempt or for exhaustion.

        Work whose lease expired is ready either way: with an attempt left it is
        leased again, and on its last attempt it is recorded as exhausted.
        """

        if max_attempts < 1:
            raise ValueError("relation discovery readiness requires positive max attempts")
        now = _now_iso()
        rows = await self.db.execute_fetchall(
            """SELECT 1 AS ready FROM relation_discovery_work
               WHERE (status = 'running' AND lease_until < ?)
                  OR (attempts < ? AND (
                         status = 'pending'
                      OR (status = 'failed' AND next_attempt_at <= ?)
                  ))
               LIMIT 1""",
            (now, max_attempts, now),
        )
        return bool(rows)

    async def exhaust_expired_relation_discovery_work(self, *, max_attempts: int, release: str) -> int:
        """Record work whose lease expired on its last attempt as exhausted; returns how many.

        The worker that held such work stopped before it finished, and no
        attempt is left to lease it again. ``release`` is the release that
        records the failure.
        """

        if max_attempts < 1:
            raise ValueError("relation discovery exhaustion requires positive max attempts")
        now = _now_iso()
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE relation_discovery_work
                      SET status = 'failed', lease_owner = NULL, lease_token = NULL,
                          lease_until = NULL, next_attempt_at = NULL,
                          error = ?, error_code = ?, release = ?, updated_at = ?
                    WHERE status = 'running' AND attempts >= ? AND lease_until < ?""",
                (
                    RELATION_DISCOVERY_LEASE_EXPIRED_ERROR,
                    RELATION_DISCOVERY_LEASE_EXPIRED,
                    release,
                    now,
                    max_attempts,
                    now,
                ),
            )
            await self.db.commit()
        return int(cursor.rowcount or 0)

    async def lease_relation_discovery_work(
        self,
        *,
        worker_id: str,
        limit: int,
        lease_seconds: int,
        max_attempts: int,
        source_id: str | None = None,
    ) -> list[RelationDiscoveryWork]:
        if not worker_id or limit < 1 or lease_seconds < 1 or max_attempts < 1:
            raise ValueError("relation discovery lease requires positive bounds and worker id")
        if source_id is not None and not source_id:
            raise ValueError("relation discovery source scope must be non-empty")
        now = _now_iso()
        lease_until = (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)).isoformat()
        source_clause = " AND source_id = ?" if source_id is not None else ""
        source_params = (source_id,) if source_id is not None else ()
        leased: list[RelationDiscoveryWork] = []
        async with self._write_lock:
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                rows = await self.db.execute_fetchall(
                    f"""SELECT * FROM relation_discovery_work
                       WHERE attempts < ?
                         AND (
                           status = 'pending'
                           OR (status = 'failed' AND next_attempt_at <= ?)
                           OR (status = 'running' AND lease_until < ?)
                         )
                         {source_clause}
                       ORDER BY created_at, id
                       LIMIT ?""",
                    (max_attempts, now, now, *source_params, limit),
                )
                for row in rows:
                    lease_token = uuid.uuid4().hex
                    cursor = await self.db.execute(
                        """UPDATE relation_discovery_work
                              SET status = 'running', attempts = attempts + 1,
                                  lease_owner = ?, lease_token = ?, lease_until = ?,
                                  updated_at = ?
                            WHERE id = ? AND attempts = ?
                              AND (
                                status = 'pending'
                                OR (status = 'failed' AND next_attempt_at <= ?)
                                OR (status = 'running' AND lease_until < ?)
                              )""",
                        (
                            worker_id,
                            lease_token,
                            lease_until,
                            now,
                            row["id"],
                            row["attempts"],
                            now,
                            now,
                        ),
                    )
                    if cursor.rowcount != 1:
                        continue
                    leased.append(
                        self._row_to_relation_discovery_work(
                            {
                                **dict(row),
                                "status": RelationDiscoveryWorkStatus.RUNNING.value,
                                "attempts": int(row["attempts"]) + 1,
                                "lease_owner": worker_id,
                                "lease_token": lease_token,
                                "lease_until": lease_until,
                                "next_attempt_at": row["next_attempt_at"],
                                "updated_at": now,
                            }
                        )
                    )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return leased

    async def complete_relation_discovery_work(
        self,
        work_id: str,
        *,
        worker_id: str,
        lease_token: str,
        relation_run: RelationOutcomeBundle,
        memory_relations: MemoryRelationOutcome,
    ) -> None:
        """Atomically record one discovery run's relations and fence its leased work."""

        async with self._write_lock:
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                row = await self._relation_discovery_lease_row_unlocked(
                    work_id,
                    worker_id=worker_id,
                    lease_token=lease_token,
                )
                await self._assert_relation_discovery_outcome_current_unlocked(
                    row,
                    relation_run,
                    memory_relations,
                )
                bundle = _with_relation_snapshot_audit(relation_run)
                if not await self._relation_run_recorded_unlocked(bundle):
                    await self._insert_relation_run_unlocked(bundle)
                    await self._record_memory_relations_unlocked(work_id, memory_relations)
                completed_at = _now_iso()
                cursor = await self.db.execute(
                    """UPDATE relation_discovery_work
                          SET status = 'completed', lease_owner = NULL,
                              lease_token = NULL, lease_until = NULL,
                              next_attempt_at = NULL, error = NULL, error_code = NULL,
                              release = NULL, classifier_version = ?,
                              updated_at = ?, completed_at = ?
                        WHERE id = ? AND status = 'running'
                          AND lease_owner = ? AND lease_token = ?""",
                    (
                        bundle.relation_run.classifier_version,
                        completed_at,
                        completed_at,
                        work_id,
                        worker_id,
                        lease_token,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ValueError("relation discovery lease was lost")
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def _delete_work_classifier_relations_unlocked(self, work_id: str) -> None:
        await self.db.execute(
            "DELETE FROM cross_document_relations WHERE discovery_work_id = ? AND decided_by = ?",
            (work_id, MemoryRelationDecider.CLASSIFIER.value),
        )

    async def _record_memory_relations_unlocked(
        self,
        work_id: str,
        outcome: MemoryRelationOutcome,
    ) -> None:
        """Make one discovery run the record of what its work decided.

        The run replaces every relation the classifier recorded for this work,
        so a pair the work no longer judges keeps no relation from it. The
        completion guard has checked that both contents of every judged pair
        are current. A pair is judged only from its later Memory, so the run's
        label replaces the stored relation, and a pair judged none loses it,
        unless a person confirmed the stored relation for these same contents.
        """

        await self._delete_work_classifier_relations_unlocked(work_id)
        found = {(record.memory_low_id, record.memory_high_id): record for record in outcome.relations}
        decided_at = _now_iso()
        for memory_id, judged_content_hash in outcome.judged_content_hashes.items():
            low_id, high_id = pair_key(outcome.challenger_id, memory_id)
            hashes = {outcome.challenger_id: outcome.challenger_content_hash, memory_id: judged_content_hash}
            record = found.get((low_id, high_id))
            if record is None:
                await self.db.execute(
                    """DELETE FROM cross_document_relations
                        WHERE memory_low_id = ? AND memory_high_id = ?
                          AND NOT (decided_by = ? AND low_content_hash = ? AND high_content_hash = ?)""",
                    (
                        low_id,
                        high_id,
                        MemoryRelationDecider.REVIEW.value,
                        hashes[low_id],
                        hashes[high_id],
                    ),
                )
                continue
            await self.db.execute(
                """INSERT INTO cross_document_relations (
                       memory_low_id, memory_high_id, label, low_content_hash, high_content_hash,
                       low_evidence_time, high_evidence_time,
                       classifier_version, relation_run_id, discovery_work_id,
                       decided_by, decided_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(memory_low_id, memory_high_id) DO UPDATE SET
                       label = excluded.label,
                       low_content_hash = excluded.low_content_hash,
                       high_content_hash = excluded.high_content_hash,
                       low_evidence_time = excluded.low_evidence_time,
                       high_evidence_time = excluded.high_evidence_time,
                       classifier_version = excluded.classifier_version,
                       relation_run_id = excluded.relation_run_id,
                       discovery_work_id = excluded.discovery_work_id,
                       decided_by = excluded.decided_by,
                       decided_at = excluded.decided_at
                   WHERE NOT (
                       cross_document_relations.decided_by = ?
                       AND cross_document_relations.low_content_hash = excluded.low_content_hash
                       AND cross_document_relations.high_content_hash = excluded.high_content_hash
                   )""",
                (
                    record.memory_low_id,
                    record.memory_high_id,
                    record.label.value,
                    record.low_content_hash,
                    record.high_content_hash,
                    record.low_evidence_time,
                    record.high_evidence_time,
                    record.classifier_version,
                    record.relation_run_id,
                    record.discovery_work_id,
                    MemoryRelationDecider.CLASSIFIER.value,
                    decided_at,
                    MemoryRelationDecider.REVIEW.value,
                ),
            )

    async def fail_relation_discovery_work(
        self,
        work_id: str,
        *,
        worker_id: str,
        lease_token: str,
        error: str,
        error_code: str,
        next_attempt_at: str | None,
        exhausted: bool,
        release: str,
    ) -> None:
        """Record a failure of ``release``; exhausted work is not retried, other work is retried at ``next_attempt_at``."""

        if not exhausted and next_attempt_at is None:
            raise ValueError("retried relation discovery work requires its next attempt time")
        await self._finish_relation_discovery_work(
            work_id,
            worker_id=worker_id,
            lease_token=lease_token,
            status=RelationDiscoveryWorkStatus.FAILED,
            message=error,
            error_code=error_code,
            next_attempt_at=None if exhausted else next_attempt_at,
            release=release,
        )

    async def count_relation_discovery_work(self, selection: RelationDiscoveryWorkSelection) -> int:
        predicate, params = relation_discovery_work_selection_sql(selection)
        rows = await self.db.execute_fetchall(
            f"SELECT COUNT(*) AS work_count FROM relation_discovery_work WHERE {predicate}",
            params,
        )
        return int(rows[0]["work_count"])

    async def list_relation_discovery_work(
        self,
        selection: RelationDiscoveryWorkSelection,
        *,
        limit: int,
        offset: int = 0,
    ) -> tuple[RelationDiscoveryWork, ...]:
        """Selected work, most recently updated first."""

        if limit < 1 or offset < 0:
            raise ValueError("relation discovery listing requires a positive limit and non-negative offset")
        predicate, params = relation_discovery_work_selection_sql(selection)
        rows = await self.db.execute_fetchall(
            f"""SELECT * FROM relation_discovery_work WHERE {predicate}
                ORDER BY updated_at DESC, id LIMIT ? OFFSET ?""",
            (*params, limit, offset),
        )
        return tuple(self._row_to_relation_discovery_work(row) for row in rows)

    async def get_latest_relation_discovery_work(
        self,
        memory_id: str,
        expected_content_hash: str,
    ) -> RelationDiscoveryWork | None:
        """The newest work for one Memory content, whatever its state."""

        rows = await self.db.execute_fetchall(
            """SELECT * FROM relation_discovery_work
                WHERE memory_id = ? AND expected_content_hash = ?
                ORDER BY created_at DESC, id DESC LIMIT 1""",
            (memory_id, expected_content_hash),
        )
        return self._row_to_relation_discovery_work(rows[0]) if rows else None

    async def rerun_relation_discovery_work(
        self,
        selection: RelationDiscoveryWorkSelection,
        *,
        actor: str,
        reason: str | None = None,
    ) -> int:
        """Queue the selected completed or exhausted work again; returns how many."""

        if not selection.rerunnable:
            raise ValueError("only completed or exhausted relation discovery work can be re-run")
        predicate, params = relation_discovery_work_selection_sql(selection)
        async with self._write_lock:
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                rows = await self.db.execute_fetchall(
                    f"SELECT * FROM relation_discovery_work WHERE {predicate} ORDER BY id",
                    params,
                )
                rerun = await self._rerun_relation_discovery_work_unlocked(
                    rows,
                    actor=actor,
                    operation_id=f"relation-rerun-{uuid.uuid4().hex}",
                    reason=reason,
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return rerun

    async def _rerun_relation_discovery_work_unlocked(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        actor: str,
        operation_id: str,
        reason: str | None,
    ) -> int:
        """Record each work item's last state, then queue it as a new generation."""

        now = _now_iso()
        for row in rows:
            await self._insert_memory_audit_event_unlocked(
                MemoryAuditEvent(
                    event_type=RELATION_DISCOVERY_RERUN_EVENT,
                    status="committed",
                    operation_id=operation_id,
                    actor_type="maintenance_operator",
                    actor_id=actor,
                    memory_id=str(row["memory_id"]),
                    reason=reason,
                    before_snapshot={
                        key: row[key]
                        for key in (
                            "status",
                            "error",
                            "error_code",
                            "attempts",
                            "run_generation",
                            "classifier_version",
                        )
                    },
                    payload={"work_id": str(row["id"])},
                )
            )
            cursor = await self.db.execute(
                """UPDATE relation_discovery_work
                      SET status = 'pending', attempts = 0, run_generation = run_generation + 1,
                          lease_owner = NULL, lease_token = NULL, lease_until = NULL,
                          next_attempt_at = NULL, error = NULL, error_code = NULL,
                          release = NULL, completed_at = NULL, updated_at = ?
                    WHERE id = ? AND status = ? AND attempts = ? AND run_generation = ?""",
                (now, row["id"], row["status"], row["attempts"], row["run_generation"]),
            )
            if cursor.rowcount != 1:
                raise ValueError("relation discovery work changed while it was re-run")
        return len(rows)

    async def count_legacy_discovery_evidence_relations(self) -> int:
        """Relation rows that discovery wrote into the Evidence Unit projection."""

        rows = await self.db.execute_fetchall(
            f"SELECT COUNT(*) AS relation_count FROM evidence_relations er WHERE {_LEGACY_DISCOVERY_RELATION_SQL}"
        )
        return int(rows[0]["relation_count"])

    async def get_cross_source_review_conversion(
        self,
        report_id: str,
    ) -> CrossSourceReviewConversionReceipt | None:
        rows = await self.db.execute_fetchall(
            """SELECT payload FROM memory_audit_events
                WHERE event_type = ? AND operation_id = ?
                ORDER BY occurred_at LIMIT 1""",
            (CONVERSION_APPLIED_EVENT, report_id),
        )
        return CrossSourceReviewConversionReceipt.from_payload(json.loads(rows[0]["payload"])) if rows else None

    async def apply_cross_source_review_conversion(
        self,
        plan: CrossSourceReviewConversionPlan,
        *,
        actor: str,
    ) -> CrossSourceReviewConversionReceipt:
        """Write one conversion plan atomically, each row guarded by its planned content."""

        async with self._write_lock:
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                if await self.db.execute_fetchall(
                    "SELECT 1 FROM memory_audit_events WHERE event_type = ? AND operation_id = ? LIMIT 1",
                    (CONVERSION_APPLIED_EVENT, plan.report_id),
                ):
                    raise CrossSourceReviewConversionConflict("conversion report is already applied")
                decisions = (*plan.relations, *plan.dismissals)
                current = await self._current_content_hashes_unlocked(
                    tuple(
                        dict.fromkeys(
                            memory_id
                            for decision in decisions
                            for memory_id in (decision.memory_low_id, decision.memory_high_id)
                        )
                    )
                )

                def unchanged(decision: ConvertedReviewDecision) -> bool:
                    return (
                        current.get(decision.memory_low_id) == decision.low_content_hash
                        and current.get(decision.memory_high_id) == decision.high_content_hash
                    )

                applied_at = _now_iso()
                relations_written = 0
                for decision in plan.relations:
                    if not unchanged(decision):
                        continue
                    await self.db.execute(
                        """INSERT INTO cross_document_relations (
                               memory_low_id, memory_high_id, label, low_content_hash, high_content_hash,
                               low_evidence_time, high_evidence_time, decided_by, decided_at
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(memory_low_id, memory_high_id) DO UPDATE SET
                               label = excluded.label,
                               low_content_hash = excluded.low_content_hash,
                               high_content_hash = excluded.high_content_hash,
                               low_evidence_time = excluded.low_evidence_time,
                               high_evidence_time = excluded.high_evidence_time,
                               classifier_version = NULL,
                               relation_run_id = NULL,
                               discovery_work_id = NULL,
                               decided_by = excluded.decided_by,
                               decided_at = excluded.decided_at""",
                        (
                            decision.memory_low_id,
                            decision.memory_high_id,
                            decision.label.value,
                            decision.low_content_hash,
                            decision.high_content_hash,
                            decision.low_evidence_time,
                            decision.high_evidence_time,
                            MemoryRelationDecider.REVIEW.value,
                            decision.resolved_at or applied_at,
                        ),
                    )
                    relations_written += 1
                dismissals_written = 0
                for decision in plan.dismissals:
                    if not unchanged(decision):
                        continue
                    for label in DISMISSED_REVIEW_LABELS:
                        # A dismissal already recorded for this pair, label and
                        # contents stands, including one a person has undone.
                        await self.db.execute(
                            """INSERT INTO cross_document_relation_dismissals (
                                   id, memory_low_id, memory_high_id, label,
                                   low_content_hash, high_content_hash,
                                   dismissed_by, dismissed_at, note
                               )
                               SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?
                                WHERE NOT EXISTS (
                                    SELECT 1 FROM cross_document_relation_dismissals
                                     WHERE memory_low_id = ? AND memory_high_id = ? AND label = ?
                                       AND low_content_hash = ? AND high_content_hash = ?
                                )""",
                            (
                                f"rdm-{uuid.uuid4().hex}",
                                decision.memory_low_id,
                                decision.memory_high_id,
                                label.value,
                                decision.low_content_hash,
                                decision.high_content_hash,
                                decision.reviewer or actor,
                                decision.resolved_at or applied_at,
                                decision.note,
                                decision.memory_low_id,
                                decision.memory_high_id,
                                label.value,
                                decision.low_content_hash,
                                decision.high_content_hash,
                            ),
                        )
                        dismissals_written += 1
                rerun_rows: list[Any] = []
                rerunnable, rerunnable_params = rerunnable_relation_discovery_work_sql(plan.max_attempts)
                for offset in range(0, len(plan.rerun_work_ids), STORAGE_BIND_CHUNK_SIZE):
                    chunk = plan.rerun_work_ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
                    placeholders = ", ".join("?" for _ in chunk)
                    rerun_rows.extend(
                        await self.db.execute_fetchall(
                            f"""SELECT * FROM relation_discovery_work
                                WHERE id IN ({placeholders}) AND {rerunnable} ORDER BY id""",
                            (*chunk, *rerunnable_params),
                        )
                    )
                reruns_written = await self._rerun_relation_discovery_work_unlocked(
                    rerun_rows,
                    actor=actor,
                    operation_id=plan.report_id,
                    reason=CONVERSION_RERUN_REASON,
                )
                cursor = await self.db.execute(
                    f"DELETE FROM evidence_relations AS er WHERE {_LEGACY_DISCOVERY_RELATION_SQL}"
                )
                receipt = CrossSourceReviewConversionReceipt(
                    report_id=plan.report_id,
                    applied_by=actor,
                    applied_at=applied_at,
                    planned=plan.planned_counts,
                    written={
                        ConversionCount.RELATIONS.value: relations_written,
                        ConversionCount.DISMISSALS.value: dismissals_written,
                        ConversionCount.RERUNS.value: reruns_written,
                        ConversionCount.LEGACY_DISCOVERY_RELATIONS.value: max(cursor.rowcount, 0),
                    },
                    review_ids=plan.review_ids,
                )
                await self._insert_memory_audit_event_unlocked(
                    MemoryAuditEvent(
                        event_type=CONVERSION_APPLIED_EVENT,
                        status="committed",
                        operation_id=plan.report_id,
                        actor_type="maintenance_operator",
                        actor_id=actor,
                        payload={
                            **receipt.to_payload(),
                            "relations": [asdict(item) for item in plan.relations],
                            "dismissals": [asdict(item) for item in plan.dismissals],
                            "discarded_review_ids": list(plan.discarded_review_ids),
                            "rerun_review_ids": list(plan.rerun_review_ids),
                            "nothing_to_rerun_review_ids": list(plan.nothing_to_rerun_review_ids),
                            "rerun_work_ids": [str(row["id"]) for row in rerun_rows],
                        },
                    )
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return receipt

    async def delete_cross_source_conflict_reviews(
        self,
        receipt: CrossSourceReviewConversionReceipt,
        *,
        actor: str,
    ) -> int:
        """Delete the Cross-Source Conflict Review rows an applied conversion names."""

        async with self._write_lock:
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                deleted = 0
                for offset in range(0, len(receipt.review_ids), STORAGE_BIND_CHUNK_SIZE):
                    chunk = receipt.review_ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
                    placeholders = ", ".join("?" for _ in chunk)
                    kind_filter = f"SELECT id FROM memory_reviews WHERE kind = ? AND id IN ({placeholders})"
                    await self.db.execute(
                        f"DELETE FROM memory_review_related_challengers WHERE review_id IN ({kind_filter})",
                        (CROSS_SOURCE_CONFLICT_REVIEW_KIND, *chunk),
                    )
                    cursor = await self.db.execute(
                        f"DELETE FROM memory_reviews WHERE kind = ? AND id IN ({placeholders})",
                        (CROSS_SOURCE_CONFLICT_REVIEW_KIND, *chunk),
                    )
                    deleted += max(cursor.rowcount, 0)
                await self._insert_memory_audit_event_unlocked(
                    MemoryAuditEvent(
                        event_type=CONVERTED_REVIEWS_DELETED_EVENT,
                        status="committed",
                        operation_id=receipt.report_id,
                        actor_type="maintenance_operator",
                        actor_id=actor,
                        payload={"review_ids": list(receipt.review_ids), "deleted": deleted},
                    )
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return deleted

    async def obsolete_relation_discovery_work(
        self,
        work_id: str,
        *,
        worker_id: str,
        lease_token: str,
        reason: str,
    ) -> None:
        await self._finish_relation_discovery_work(
            work_id,
            worker_id=worker_id,
            lease_token=lease_token,
            status=RelationDiscoveryWorkStatus.OBSOLETE,
            message=reason,
            error_code=None,
            next_attempt_at=None,
            release=None,
        )

    async def _finish_relation_discovery_work(
        self,
        work_id: str,
        *,
        worker_id: str,
        lease_token: str,
        status: RelationDiscoveryWorkStatus,
        message: str,
        error_code: str | None,
        next_attempt_at: str | None,
        release: str | None,
    ) -> None:
        """Fence and finish leased work; each failure replaces the recorded error and its release.

        An obsolete finish records its reason only when no failure is recorded,
        and removes the relations the classifier recorded for the work: work
        that no longer decides anything keeps no relation from an earlier run.
        """
        if status not in {
            RelationDiscoveryWorkStatus.FAILED,
            RelationDiscoveryWorkStatus.OBSOLETE,
        }:
            raise ValueError("invalid relation discovery terminal status")
        failed = status is RelationDiscoveryWorkStatus.FAILED
        now = _now_iso()
        async with self._write_lock:
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                cursor = await self.db.execute(
                    """UPDATE relation_discovery_work
                          SET status = ?, lease_owner = NULL, lease_token = NULL,
                              lease_until = NULL, next_attempt_at = ?,
                              error = CASE WHEN ? THEN ? ELSE COALESCE(error, ?) END,
                              error_code = CASE WHEN ? THEN ? ELSE error_code END,
                              release = CASE WHEN ? THEN ? ELSE release END,
                              updated_at = ?,
                              completed_at = CASE WHEN ? = 'obsolete' THEN ? ELSE NULL END
                        WHERE id = ? AND status = 'running'
                          AND lease_owner = ? AND lease_token = ?
                          AND lease_until > ?""",
                    (
                        status.value,
                        next_attempt_at,
                        failed,
                        message[:RELATION_DISCOVERY_ERROR_MAX_CHARS],
                        message[:RELATION_DISCOVERY_ERROR_MAX_CHARS],
                        failed,
                        error_code,
                        failed,
                        release,
                        now,
                        status.value,
                        now,
                        work_id,
                        worker_id,
                        lease_token,
                        now,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ValueError("relation discovery lease was lost")
                if status is RelationDiscoveryWorkStatus.OBSOLETE:
                    await self._delete_work_classifier_relations_unlocked(work_id)
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def _relation_discovery_lease_row_unlocked(
        self,
        work_id: str,
        *,
        worker_id: str,
        lease_token: str,
    ):
        now = _now_iso()
        async with self.db.execute(
            """SELECT * FROM relation_discovery_work
               WHERE id = ? AND status = 'running'
                 AND lease_owner = ? AND lease_token = ?
                 AND lease_until > ?""",
            (work_id, worker_id, lease_token, now),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise ValueError("relation discovery lease was lost")
        return row

    async def _assert_relation_discovery_outcome_current_unlocked(
        self,
        work_row,
        outcome: RelationOutcomeBundle,
        memory_relations: MemoryRelationOutcome,
    ) -> None:
        """Fence a run by the contents it judged and the challenger's current evidence.

        A newer Source Unit revision that leaves the challenger's evidence
        current does not make the run stale: relations bind to Memory content.
        """
        async with self.db.execute(
            """SELECT status, content_hash, visibility, owner_user_id,
                      repo_identifier
                 FROM memories WHERE id = ?""",
            (work_row["memory_id"],),
        ) as cursor:
            challenger = await cursor.fetchone()
        if (
            challenger is None
            or challenger["status"] != "active"
            or challenger["content_hash"] != work_row["expected_content_hash"]
            or memory_relations.challenger_id != work_row["memory_id"]
            or memory_relations.challenger_content_hash != work_row["expected_content_hash"]
        ):
            raise ValueError("relation discovery challenger is stale")
        unit = outcome.evidence_unit
        if (
            unit.id != outcome.relation_run.evidence_unit_id
            or unit.source_id != work_row["source_id"]
            or unit.source_lineage_id != work_row["source_unit_id"]
        ):
            raise ValueError("relation discovery evidence lineage is stale")
        async with self.db.execute(
            "SELECT * FROM evidence_units WHERE id = ?",
            (unit.id,),
        ) as cursor:
            persisted_unit_row = await cursor.fetchone()
        if persisted_unit_row is None or self._row_to_evidence_unit(persisted_unit_row) != unit:
            raise ValueError("relation discovery evidence snapshot is stale")
        current_unit = await self.get_current_relation_evidence_unit(
            str(work_row["memory_id"]),
            source_id=str(work_row["source_id"]),
            source_unit_id=str(work_row["source_unit_id"]),
        )
        if current_unit is None or current_unit.id != unit.id:
            raise ValueError("relation discovery evidence is no longer current")
        candidate_ids = tuple(dict.fromkeys(candidate.memory_id for candidate in outcome.candidates))
        if not set(memory_relations.judged_content_hashes).issubset(candidate_ids):
            raise ValueError("relation discovery judged a Memory outside its candidates")
        if not candidate_ids:
            return
        expected_support_hashes = dict(outcome.expected_candidate_support_set_hashes)
        if set(expected_support_hashes) != set(candidate_ids):
            raise ValueError("relation discovery candidate Support fence is incomplete")
        current_support = await self.get_active_memory_support_states(candidate_ids)
        if any(
            current_support[memory_id].current_support_set_hash != expected_support_hashes[memory_id]
            for memory_id in candidate_ids
        ):
            raise ValueError("relation discovery candidate current Support is stale")
        placeholders = ", ".join("?" for _ in candidate_ids)
        rows = await self.db.execute_fetchall(
            f"""SELECT id, status, content_hash, visibility, owner_user_id, repo_identifier
                  FROM memories WHERE id IN ({placeholders})""",
            candidate_ids,
        )
        by_id = {row["id"]: row for row in rows}
        for memory_id in candidate_ids:
            candidate = by_id.get(memory_id)
            judged_content_hash = memory_relations.judged_content_hashes.get(memory_id)
            if (
                candidate is None
                or candidate["status"] != "active"
                or candidate["visibility"] != challenger["visibility"]
                or candidate["owner_user_id"] != challenger["owner_user_id"]
                or candidate["repo_identifier"] != challenger["repo_identifier"]
                or (judged_content_hash is not None and candidate["content_hash"] != judged_content_hash)
            ):
                raise ValueError("relation discovery candidate is stale")
        selected_provenance = {
            (
                item.memory_id,
                item.source_id,
                item.doc_id,
                item.source_lineage_id,
                item.visibility,
                item.owner_user_id,
                item.repo_identifier,
                item.doc_revision_id,
                item.source_anchor,
                json.dumps(dict(item.source_metadata), sort_keys=True),
            )
            for item in outcome.candidate_provenance
        }
        if {item.memory_id for item in outcome.candidate_provenance} != set(candidate_ids):
            raise ValueError("relation discovery candidate provenance is incomplete")
        provenance_rows = await self.db.execute_fetchall(
            f"""SELECT m.id AS memory_id, m.visibility, m.owner_user_id,
                       m.repo_identifier, ms.source_id, ms.doc_id,
                       ms.doc_id AS source_lineage_id, NULL AS doc_revision_id,
                       NULL AS source_anchor, NULL AS source_metadata_json
                  FROM memories AS m
                  LEFT JOIN memory_sources AS ms ON ms.memory_id = m.id
                 WHERE m.id IN ({placeholders}) AND m.status = 'active'""",
            candidate_ids,
        )
        current_provenance = {
            (
                item.memory_id,
                item.source_id,
                item.doc_id,
                item.source_lineage_id,
                item.visibility,
                item.owner_user_id,
                item.repo_identifier,
                item.doc_revision_id,
                item.source_anchor,
                json.dumps(dict(item.source_metadata), sort_keys=True),
            )
            for item in (self._row_to_candidate_memory(row) for row in provenance_rows)
        }
        if not selected_provenance.issubset(current_provenance):
            raise ValueError("relation discovery candidate provenance is stale")
        actor_user_id = resolve_relation_discovery_actor_user_id(
            visibility=str(challenger["visibility"]),
            owner_user_id=challenger["owner_user_id"],
            requested_actor_user_id=work_row["actor_user_id"],
        )
        if actor_user_id:
            disabled_rows = await self.db.execute_fetchall(
                "SELECT source_id FROM source_subscriptions WHERE user_id = ? AND enabled = 0",
                (actor_user_id,),
            )
            disabled_source_ids = {str(row["source_id"]) for row in disabled_rows}
            if any(
                item.source_id in disabled_source_ids
                for item in outcome.candidate_provenance
                if item.source_id is not None
            ):
                raise ValueError("relation discovery candidate source access is stale")

    @staticmethod
    def _row_to_relation_discovery_work(row: Mapping[str, Any]) -> RelationDiscoveryWork:
        request = RelationDiscoveryRequest(
            id=str(row["id"]),
            memory_id=str(row["memory_id"]),
            expected_content_hash=str(row["expected_content_hash"]),
            source_id=str(row["source_id"]),
            source_unit_id=str(row["source_unit_id"]),
            source_unit_revision_id=row["source_unit_revision_id"],
            doc_id=str(row["doc_id"]),
            actor_user_id=row["actor_user_id"],
            entity_ids=tuple(int(value) for value in json.loads(row["entity_ids_json"])),
        )
        return RelationDiscoveryWork(
            request=request,
            lifecycle_plan_id=str(row["lifecycle_plan_id"]),
            status=RelationDiscoveryWorkStatus(row["status"]),
            attempts=int(row["attempts"]),
            lease_owner=row["lease_owner"],
            lease_token=row["lease_token"],
            lease_until=row["lease_until"],
            next_attempt_at=row["next_attempt_at"],
            error=row["error"],
            error_code=row["error_code"],
            run_generation=int(row["run_generation"]),
            classifier_version=row["classifier_version"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
            release=row["release"],
        )

