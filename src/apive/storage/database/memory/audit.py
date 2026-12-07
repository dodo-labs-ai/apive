"""The Memory audit ledger."""

from __future__ import annotations

import json
import logging
from typing import Sequence

from apive.storage.memory_records.audit import AuditFailureCount, MemoryAuditEvent


from apive.storage.database.rows import (
    _utc_iso,
)

logger = logging.getLogger(__name__)



class MemoryAuditMixin:
    """The ``Database`` methods of: the Memory audit ledger."""


    async def insert_memory_audit_event(self, event: MemoryAuditEvent) -> None:
        """Append one memory audit event."""
        async with self._write_lock:
            await self._insert_memory_audit_event_unlocked(event)
            await self.db.commit()

    async def _insert_memory_audit_event_unlocked(
        self,
        event: MemoryAuditEvent,
    ) -> None:
        await self.db.execute(
            """INSERT INTO memory_audit_events (
                event_id, operation_id, parent_event_id, occurred_at,
                actor_type, actor_id, run_id, trace_id, source_id, doc_id,
                memory_id, candidate_id, review_id, support_kind,
                event_type, decision, reason, payload_class,
                before_snapshot, after_snapshot, evidence_refs,
                model, prompt_hash, config_hash, thresholds,
                status, payload, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event.event_id,
                event.operation_id,
                event.parent_event_id,
                _utc_iso(event.occurred_at),
                event.actor_type,
                event.actor_id,
                event.run_id,
                event.trace_id,
                event.source_id,
                event.doc_id,
                event.memory_id,
                event.candidate_id,
                event.review_id,
                event.support_kind,
                event.event_type,
                event.decision,
                event.reason,
                event.payload_class,
                json.dumps(event.before_snapshot) if event.before_snapshot is not None else None,
                json.dumps(event.after_snapshot) if event.after_snapshot is not None else None,
                json.dumps(event.evidence_refs),
                event.model,
                event.prompt_hash,
                event.config_hash,
                json.dumps(event.thresholds) if event.thresholds is not None else None,
                event.status,
                json.dumps(event.payload),
                event.error,
            ),
        )

    async def list_memory_audit_events(
        self,
        *,
        operation_id: str | None = None,
        memory_id: str | None = None,
        event_type: str | None = None,
        limit: int = 100,
    ) -> list[MemoryAuditEvent]:
        """List audit events for tests, reporting, and evaluation bundles."""
        clauses = ["1=1"]
        params: list = []
        if operation_id:
            clauses.append("operation_id = ?")
            params.append(operation_id)
        if memory_id:
            clauses.append("memory_id = ?")
            params.append(memory_id)
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        params.append(limit)
        query = (
            "SELECT * FROM memory_audit_events WHERE "
            + " AND ".join(clauses)
            + " ORDER BY occurred_at ASC, event_id ASC LIMIT ?"
        )

        rows: list[MemoryAuditEvent] = []
        async with self.db.execute(query, params) as cursor:
            async for row in cursor:
                rows.append(self._row_to_audit_event(row))
        return rows

    async def count_failed_memory_audit_events(
        self,
        event_types: Sequence[str],
        *,
        since: str,
    ) -> list[AuditFailureCount]:
        """Count the failed events of each given type at or after ``since``, in event type order."""
        if not event_types:
            return []
        placeholders = ", ".join("?" for _ in event_types)
        async with self.db.execute(
            f"""SELECT event_type, COUNT(*), MAX(occurred_at)
                FROM memory_audit_events
                WHERE event_type IN ({placeholders})
                  AND occurred_at >= ?
                  AND (status = 'failed' OR error IS NOT NULL)
                GROUP BY event_type
                ORDER BY event_type""",
            (*event_types, since),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            AuditFailureCount(event_type=str(row[0]), count=int(row[1]), last_seen_at=row[2])
            for row in rows
        ]

    async def redact_memory_audit_payloads(self, memory_id: str) -> None:
        """Remove sensitive payload fields for a purged memory while preserving event metadata."""
        async with self._write_lock:
            await self.db.execute(
                """UPDATE memory_audit_events SET
                    before_snapshot = NULL,
                    after_snapshot = NULL,
                    evidence_refs = ?,
                    thresholds = NULL,
                    payload = ?,
                    error = NULL
                   WHERE memory_id = ?""",
                (json.dumps([]), json.dumps({"redacted": True}), memory_id),
            )
            await self.db.commit()

