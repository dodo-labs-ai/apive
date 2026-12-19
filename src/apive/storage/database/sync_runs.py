"""Source sync runs, sync inputs, acquisitions and the sync state and history."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Mapping, Sequence

import aiosqlite

from apive.local_agent.source_contract import (
    local_agent_source_config_revision,
)
from apive.models import (
    SourceSyncInput,
    SourceSyncRun,
    SyncState,
)
from apive.sources.activity import (
    SOURCE_SYNC_CANCELLED_BY_USER,
    SourceActivityConflict,
    SourceActivityKind,
    SourceSyncHeartbeat,
    SourceSyncRunActive,
)
from apive.sources.sync_progress import normalize_sync_progress_snapshot

if TYPE_CHECKING:
    from apive.local_agent.document_acquisition import (
        AcquisitionAnswers,
        AcquisitionManifest,
        AcquisitionRequests,
        StoredAcquisition,
    )

from apive.storage.database.rows import (
    _REQUESTED_SYNC_TRIGGERS,
    _ActiveSourceSyncRunChanged,
    _non_empty_string,
    _now_iso,
    _parse_dt,
    _source_sync_input_from_row,
    _source_sync_run_from_row,
    _utc_iso,
)

logger = logging.getLogger(__name__)



class SyncRunsMixin:
    """The ``Database`` methods of: source sync runs, sync inputs, acquisitions and the sync state and history."""


    async def enqueue_source_sync_run(
        self,
        *,
        source_id: str,
        workspace_id: str = "default",
        trigger: str = "manual",
        force_full_sync: bool = False,
        input_snapshot_id: str | None = None,
        source_config_revision: str | None = None,
        predecessor_activity_id: str | None = None,
        retry_run_id: str | None = None,
        reprocess_document_ids: tuple[str, ...] = (),
        retry_failed_items: bool = False,
    ) -> SourceSyncRun:
        """Queue one sync run, or coalesce into the Source's active run.

        ``reprocess_document_ids`` queue an operator reprocess of those
        Documents instead, bound to ``input_snapshot_id`` when a device
        acquired them. It never coalesces: it is refused with
        :class:`SourceSyncRunActive` while another run is pending or running.
        A sync requested while a reprocess is active runs after it.

        A sync a person requested (``manual`` or ``force``, or
        ``retry_failed_items``) retries every failed Document of its Source.
        The request carries that into the run it coalesces into: a pending
        run takes it, and a running run that does not retry every failed
        Document gets a successor that does.
        """
        for _attempt in range(3):
            async with self._write_lock:
                try:
                    run = await self._enqueue_source_sync_run_locked(
                        source_id=source_id,
                        workspace_id=workspace_id,
                        trigger=trigger,
                        force_full_sync=force_full_sync,
                        input_snapshot_id=input_snapshot_id,
                        source_config_revision=source_config_revision,
                        predecessor_activity_id=predecessor_activity_id,
                        retry_run_id=retry_run_id,
                        reprocess_document_ids=reprocess_document_ids,
                        retry_failed_items=retry_failed_items or trigger in _REQUESTED_SYNC_TRIGGERS,
                    )
                    await self.db.commit()
                    return run
                except (_ActiveSourceSyncRunChanged, aiosqlite.IntegrityError):
                    await self.db.rollback()
                    continue
                except Exception:
                    await self.db.rollback()
                    raise
        raise RuntimeError("source sync run changed repeatedly during enqueue")

    async def _enqueue_source_sync_run_locked(
        self,
        *,
        source_id: str,
        workspace_id: str = "default",
        trigger: str = "manual",
        force_full_sync: bool = False,
        input_snapshot_id: str | None = None,
        source_config_revision: str | None = None,
        predecessor_activity_id: str | None = None,
        retry_run_id: str | None = None,
        reprocess_document_ids: tuple[str, ...] = (),
        retry_failed_items: bool = False,
        now: str | None = None,
    ) -> SourceSyncRun:
        now_iso = now or _now_iso()
        if reprocess_document_ids and (trigger != "reprocess" or force_full_sync or retry_run_id):
            raise ValueError("a reprocess run names its Documents and the attempt that acquired them only")
        normalized_snapshot_id = _non_empty_string(input_snapshot_id)
        normalized_config_revision = _non_empty_string(source_config_revision)
        normalized_predecessor_activity_id = _non_empty_string(predecessor_activity_id)
        source_lock = await self.db.execute(
            "UPDATE sources SET status = status WHERE id = ?",
            (source_id,),
        )
        if source_lock.rowcount != 1:
            raise ValueError(f"Source not found: {source_id}")
        async with self.db.execute(
            "SELECT type, config, status FROM sources WHERE id = ?",
            (source_id,),
        ) as cursor:
            source = await cursor.fetchone()
        if source is None:
            raise ValueError(f"Source not found: {source_id}")
        if source["status"] != "active":
            raise ValueError(f"Source is not active: {source_id} ({source['status']})")
        if normalized_config_revision is not None:
            actual_config_revision = local_agent_source_config_revision(
                {
                    "type": source["type"],
                    "config": json.loads(source["config"]),
                }
            )
            if actual_config_revision != normalized_config_revision:
                raise ValueError("source config revision changed before sync enqueue")
        if retry_run_id is not None:
            target = await self.get_source_sync_run(retry_run_id)
            if target is None or target.source_id != source_id or target.workspace_id != workspace_id:
                raise ValueError("source sync retry target does not match source and workspace")
            if target.status != "pending":
                return replace(target, coalesced=True)
            if trigger != "manual":
                raise ValueError("targeted retry requires manual intent")
            if target.source_config_revision is not None and target.source_config_revision != local_agent_source_config_revision(dict(source)):
                raise ValueError("source sync retry target configuration is stale")
            await self.db.execute(
                """UPDATE source_sync_runs SET next_attempt_at = NULL, retry_failed_items = 1, updated_at = ?
                   WHERE run_id = ? AND status = 'pending'""", (now_iso, retry_run_id),
            )
            current = await self.get_source_sync_run(retry_run_id)
            return replace(current, coalesced=True)

        async with self.db.execute(
            """SELECT MAX(input_generation) AS watermark
               FROM source_sync_inputs
               WHERE workspace_id = ? AND source_id = ?""",
            (workspace_id, source_id),
        ) as cursor:
            watermark_row = await cursor.fetchone()
        input_generation_watermark = (
            int(watermark_row["watermark"])
            if watermark_row is not None and watermark_row["watermark"] is not None
            else None
        )
        async with self.db.execute(
            """SELECT * FROM source_sync_runs
               WHERE workspace_id = ?
                 AND source_id = ?
                 AND status IN ('pending', 'running')
               ORDER BY created_at
               LIMIT 1""",
            (workspace_id, source_id),
        ) as cursor:
            existing = await cursor.fetchone()
        if existing and reprocess_document_ids:
            raise SourceSyncRunActive(
                f"Source {source_id} has an active sync run: {existing['run_id']}",
                run_id=str(existing["run_id"]),
            )
        if existing and existing["reprocess_document_ids_json"]:
            # A reprocess keeps its meaning; the requested sync runs after it,
            # forced when requested, as a running sync's successor is.
            cursor = await self.db.execute(
                """UPDATE source_sync_runs
                   SET rerun_requested = 1,
                       force_full_sync = CASE WHEN ? THEN 1 ELSE force_full_sync END,
                       rerun_retry_failed_items = CASE WHEN ? THEN 1 ELSE rerun_retry_failed_items END,
                       rerun_input_snapshot_id = COALESCE(?, rerun_input_snapshot_id),
                       rerun_input_generation_watermark = ?,
                       rerun_source_config_revision = COALESCE(?, rerun_source_config_revision),
                       rerun_predecessor_activity_id = COALESCE(?, rerun_predecessor_activity_id),
                       updated_at = ?
                   WHERE run_id = ? AND status IN ('pending', 'running')""",
                (
                    int(force_full_sync),
                    int(retry_failed_items),
                    normalized_snapshot_id,
                    input_generation_watermark,
                    normalized_config_revision,
                    normalized_predecessor_activity_id,
                    now_iso,
                    existing["run_id"],
                ),
            )
            if not cursor.rowcount:
                raise _ActiveSourceSyncRunChanged
            async with self.db.execute(
                "SELECT * FROM source_sync_runs WHERE run_id = ?",
                (existing["run_id"],),
            ) as cursor:
                existing = await cursor.fetchone()
            return _source_sync_run_from_row(existing, coalesced=True)
        if existing:
            existing_snapshot_id = _non_empty_string(existing["input_snapshot_id"])
            pending_snapshot_id = _non_empty_string(existing["rerun_input_snapshot_id"])
            has_new_snapshot = normalized_snapshot_id is not None and normalized_snapshot_id not in {
                existing_snapshot_id,
                pending_snapshot_id,
            }
            force_requires_rerun = force_full_sync and not bool(existing["force_full_sync"])
            retry_requires_rerun = retry_failed_items and not bool(existing["retry_failed_items"])
            mark_rerun = existing["status"] == "running" and (
                has_new_snapshot
                or (trigger == "local_agent" and normalized_snapshot_id is None)
                or force_requires_rerun
                or retry_requires_rerun
            )
            cursor = await self.db.execute(
                """UPDATE source_sync_runs
                   SET force_full_sync = CASE WHEN ? THEN 1 ELSE force_full_sync END,
                       retry_failed_items = CASE
                           WHEN status = 'pending' AND ? THEN 1 ELSE retry_failed_items
                       END,
                       rerun_retry_failed_items = CASE
                           WHEN status = 'pending' THEN 0
                           WHEN status = 'running' AND ? THEN 1
                           ELSE rerun_retry_failed_items
                       END,
                       rerun_requested = CASE
                           WHEN status = 'pending' THEN 0
                           WHEN ? THEN 1
                           ELSE rerun_requested
                       END,
                       input_snapshot_id = CASE
                           WHEN status = 'pending' AND ? IS NOT NULL THEN ?
                           ELSE input_snapshot_id
                       END,
                       rerun_input_snapshot_id = CASE
                           WHEN status = 'pending' THEN NULL
                           WHEN status = 'running' AND ? IS NOT NULL THEN ?
                           ELSE rerun_input_snapshot_id
                       END,
                       input_generation_watermark = CASE
                           WHEN status = 'pending' THEN ?
                           ELSE input_generation_watermark
                       END,
                       rerun_input_generation_watermark = CASE
                           WHEN status = 'pending' THEN NULL
                           WHEN status = 'running' AND ? THEN ?
                           ELSE rerun_input_generation_watermark
                       END,
                       source_config_revision = CASE
                           WHEN status = 'pending' AND ? IS NOT NULL THEN ?
                           ELSE source_config_revision
                       END,
                       rerun_source_config_revision = CASE
                           WHEN status = 'pending' THEN NULL
                           WHEN status = 'running' AND ? AND ? IS NOT NULL THEN ?
                           ELSE rerun_source_config_revision
                       END,
                       predecessor_activity_id = CASE
                           WHEN status = 'pending' AND ? IS NOT NULL THEN ?
                           ELSE predecessor_activity_id
                       END,
                       rerun_predecessor_activity_id = CASE
                           WHEN status = 'pending' THEN NULL
                           WHEN status = 'running' AND ? THEN ?
                           ELSE rerun_predecessor_activity_id
                       END,
                       next_attempt_at = CASE
                           WHEN status = 'pending' AND ? THEN NULL ELSE next_attempt_at END,
                       updated_at = ?
                   WHERE run_id = ? AND status IN ('pending', 'running')""",
                (
                    int(force_full_sync),
                    int(retry_failed_items),
                    int(retry_requires_rerun),
                    int(mark_rerun),
                    normalized_snapshot_id,
                    normalized_snapshot_id,
                    normalized_snapshot_id,
                    normalized_snapshot_id,
                    input_generation_watermark,
                    int(mark_rerun),
                    input_generation_watermark,
                    normalized_config_revision,
                    normalized_config_revision,
                    int(mark_rerun),
                    normalized_config_revision,
                    normalized_config_revision,
                    normalized_predecessor_activity_id,
                    normalized_predecessor_activity_id,
                    int(mark_rerun),
                    normalized_predecessor_activity_id,
                    trigger in {"manual", "force"},
                    now_iso,
                    existing["run_id"],
                ),
            )
            if not cursor.rowcount:
                raise _ActiveSourceSyncRunChanged
            async with self.db.execute(
                "SELECT * FROM source_sync_runs WHERE run_id = ?",
                (existing["run_id"],),
            ) as cursor:
                existing = await cursor.fetchone()
            return _source_sync_run_from_row(existing, coalesced=True)

        run_id = f"ssr-{uuid.uuid4().hex}"
        await self.db.execute(
            """INSERT INTO source_sync_runs (
                run_id, workspace_id, source_id, trigger, status,
                force_full_sync, input_snapshot_id, input_generation_watermark,
                source_config_revision, predecessor_activity_id, retry_failed_items,
                reprocess_document_ids_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                workspace_id,
                source_id,
                trigger,
                int(force_full_sync),
                normalized_snapshot_id,
                input_generation_watermark,
                normalized_config_revision,
                normalized_predecessor_activity_id,
                int(retry_failed_items),
                (json.dumps(sorted(set(reprocess_document_ids))) if reprocess_document_ids else None),
                now_iso,
                now_iso,
            ),
        )
        async with self.db.execute(
            "SELECT * FROM source_sync_runs WHERE run_id = ?",
            (run_id,),
        ) as cursor:
            row = await cursor.fetchone()
        assert row is not None
        return _source_sync_run_from_row(row)

    async def get_source_sync_run(self, run_id: str) -> SourceSyncRun | None:
        async with self.db.execute(
            "SELECT * FROM source_sync_runs WHERE run_id = ?",
            (run_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return _source_sync_run_from_row(row) if row else None

    async def cancel_pending_source_sync_run(
        self,
        *,
        source_id: str,
        error_message: str,
    ) -> bool:
        """Terminate an unleased durable run so source configuration can change."""

        cancelled_at = _now_iso()
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE source_sync_runs
                   SET status = 'failed',
                       rerun_requested = 0,
                       rerun_input_snapshot_id = NULL,
                       rerun_input_generation_watermark = NULL,
                       rerun_source_config_revision = NULL,
                       rerun_predecessor_activity_id = NULL,
                       rerun_retry_failed_items = 0,
                       lease_owner = NULL,
                       lease_expires_at = NULL,
                       next_attempt_at = NULL,
                       error_message = ?,
                       completed_at = ?,
                       updated_at = ?
                   WHERE source_id = ? AND status = 'pending'""",
                (
                    error_message,
                    cancelled_at,
                    cancelled_at,
                    source_id,
                ),
            )
            await self.db.commit()
        return bool(cursor.rowcount)

    async def request_source_sync_stop(
        self,
        *,
        source_id: str,
        now: datetime | None = None,
    ) -> SourceSyncRun | None:
        """Stop the Source's pending or running sync run, and return it as it now is.

        A pending run has not started: it fails here, not retryable, with
        ``SOURCE_SYNC_CANCELLED_BY_USER`` and its terminal sync history. A
        running run records the request, keeping the first one, and its worker
        stops at its next heartbeat and fails the run the same way. Either way a
        sync requested earlier and waiting to run after it is dropped. Returns
        ``None`` when the Source has no pending or running run.
        """

        requested_at = _utc_iso(now)
        async with self._write_lock:
            try:
                await self.db.execute(
                    "UPDATE sources SET status = status WHERE id = ?",
                    (source_id,),
                )
                async with self.db.execute(
                    """SELECT * FROM source_sync_runs
                       WHERE source_id = ? AND status IN ('pending', 'running')
                       ORDER BY created_at LIMIT 1""",
                    (source_id,),
                ) as cursor:
                    active = await cursor.fetchone()
                if active is None:
                    await self.db.commit()
                    return None
                pending = active["status"] == "pending"
                await self.db.execute(
                    """UPDATE source_sync_runs
                       SET status = CASE WHEN status = 'pending' THEN 'failed' ELSE status END,
                           stop_requested_at = COALESCE(stop_requested_at, ?),
                           rerun_requested = 0,
                           rerun_input_snapshot_id = NULL,
                           rerun_input_generation_watermark = NULL,
                           rerun_source_config_revision = NULL,
                           rerun_predecessor_activity_id = NULL,
                           rerun_retry_failed_items = 0,
                           next_attempt_at = CASE WHEN status = 'pending' THEN NULL ELSE next_attempt_at END,
                           error_message = CASE WHEN status = 'pending' THEN ? ELSE error_message END,
                           completed_at = CASE WHEN status = 'pending' THEN ? ELSE completed_at END,
                           updated_at = ?
                       WHERE run_id = ? AND status IN ('pending', 'running')""",
                    (
                        requested_at,
                        SOURCE_SYNC_CANCELLED_BY_USER,
                        requested_at,
                        requested_at,
                        active["run_id"],
                    ),
                )
                if pending:
                    # A run that started a scope transition and went back to
                    # pending releases it, so a later run can start it again.
                    await self.db.execute(
                        """UPDATE projection_scope_transitions
                           SET status = 'failed', error = ?, updated_at = ?
                           WHERE run_id = ? AND status = 'running'""",
                        (SOURCE_SYNC_CANCELLED_BY_USER, requested_at, active["run_id"]),
                    )
                    await self._insert_terminal_sync_history_unlocked(
                        run_id=str(active["run_id"]),
                        state=SyncState(
                            source=source_id,
                            last_sync_status="failed",
                            error_message=SOURCE_SYNC_CANCELLED_BY_USER,
                        ),
                        started_at=str(active["started_at"] or active["created_at"]),
                        finished_at=requested_at,
                    )
                async with self.db.execute(
                    "SELECT * FROM source_sync_runs WHERE run_id = ?",
                    (active["run_id"],),
                ) as cursor:
                    stopped = await cursor.fetchone()
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return _source_sync_run_from_row(stopped)

    async def get_latest_source_sync_run(
        self,
        *,
        source_id: str,
        workspace_id: str = "default",
    ) -> SourceSyncRun | None:
        async with self.db.execute(
            """SELECT * FROM source_sync_runs
               WHERE workspace_id = ? AND source_id = ?
               ORDER BY created_at DESC, run_id DESC
               LIMIT 1""",
            (workspace_id, source_id),
        ) as cursor:
            row = await cursor.fetchone()
        return _source_sync_run_from_row(row) if row else None

    async def lease_next_source_sync_run(
        self,
        *,
        worker_id: str,
        workspace_id: str | None = None,
        lease_seconds: int = 300,
        now: datetime | None = None,
    ) -> SourceSyncRun | None:
        lease_started_at = now or datetime.now(timezone.utc)
        lease_started_iso = _utc_iso(lease_started_at)
        effective_lease_seconds = max(1, lease_seconds)
        lease_expires_at = _utc_iso(lease_started_at + timedelta(seconds=effective_lease_seconds))
        conditions = [
            "((status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= ?)) "
            "OR (status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?))",
            "NOT EXISTS ("
            "SELECT 1 FROM source_activity_leases activity "
            "WHERE activity.source_id = source_sync_runs.source_id "
            "AND activity.lease_until > ?)",
        ]
        params: list[Any] = [lease_started_iso, lease_started_iso, lease_started_iso]
        if workspace_id is not None:
            conditions.append("workspace_id = ?")
            params.append(workspace_id)

        async with self._write_lock:
            try:
                async with self.db.execute(
                    "SELECT * FROM source_sync_runs WHERE " + " AND ".join(conditions) + " ORDER BY created_at LIMIT 1",
                    params,
                ) as cursor:
                    row = await cursor.fetchone()
                if not row:
                    return None

                recovery_increment = 1 if row["status"] == "running" else 0
                lease_attempt_count = int(row["lease_attempt_count"] or 0) + 1
                cursor = await self.db.execute(
                    """UPDATE source_sync_runs
                   SET status = 'running',
                       lease_owner = ?,
                       lease_expires_at = ?,
                       lease_attempt_count = lease_attempt_count + 1,
                       recovery_count = recovery_count + ?,
                       error_message = NULL,
                       next_attempt_at = NULL,
                       started_at = COALESCE(started_at, ?),
                       updated_at = ?
                   WHERE run_id = ?
                     AND (
                       (status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                       OR
                       (status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?)
                     )
                     AND NOT EXISTS (
                       SELECT 1 FROM source_activity_leases activity
                       WHERE activity.source_id = source_sync_runs.source_id
                         AND activity.lease_until > ?
                     )""",
                    (
                        worker_id,
                        lease_expires_at,
                        recovery_increment,
                        lease_started_iso,
                        lease_started_iso,
                        row["run_id"],
                        lease_started_iso,
                        lease_started_iso,
                        lease_started_iso,
                    ),
                )
                if not cursor.rowcount or await self._vector_reindex_running_unlocked():
                    # A run waits, pending, for a rebuild of the vector index to finish.
                    await self.db.rollback()
                    return None
                source_activity = await self._acquire_source_activity_unlocked(
                    activity_id=str(row["run_id"]),
                    source_id=str(row["source_id"]),
                    kind=SourceActivityKind.SYNC,
                    capability=str(lease_attempt_count),
                    lease_seconds=effective_lease_seconds,
                    now=lease_started_at,
                )
                async with self.db.execute(
                    "SELECT * FROM source_sync_runs WHERE run_id = ?",
                    (row["run_id"],),
                ) as cursor:
                    leased = await cursor.fetchone()
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return _source_sync_run_from_row(leased, source_activity=source_activity) if leased else None

    async def _source_sync_activity_is_current_unlocked(
        self,
        run: Mapping[str, Any],
        *,
        lease_attempt_count: int,
        at: str,
    ) -> bool:
        async with self.db.execute(
            """SELECT 1
               FROM source_activity_leases AS activity
               WHERE activity.id = ?
                 AND activity.source_id = ?
                 AND activity.kind = 'sync'
                 AND activity.capability = ?
                 AND activity.lease_until > ?""",
            (
                str(run["run_id"]),
                str(run["source_id"]),
                str(lease_attempt_count),
                at,
            ),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def _release_source_sync_activity_unlocked(
        self,
        run: Mapping[str, Any],
        *,
        lease_attempt_count: int,
    ) -> bool:
        cursor = await self.db.execute(
            """DELETE FROM source_activity_leases
               WHERE id = ? AND source_id = ? AND kind = 'sync'
                 AND capability = ?""",
            (
                str(run["run_id"]),
                str(run["source_id"]),
                str(lease_attempt_count),
            ),
        )
        return cursor.rowcount == 1

    async def heartbeat_source_sync_run(
        self,
        run_id: str,
        *,
        worker_id: str,
        lease_attempt_count: int,
        lease_seconds: int = 300,
        now: datetime | None = None,
    ) -> SourceSyncHeartbeat:
        """Renew the worker's lease of a running run and its Source activity.

        Answers ``STOP_REQUESTED`` once a person asked to stop the run: the
        lease is renewed, so that the worker can still fail the run.
        """
        heartbeat_at = now or datetime.now(timezone.utc)
        heartbeat_iso = _utc_iso(heartbeat_at)
        lease_expires_at = _utc_iso(heartbeat_at + timedelta(seconds=max(1, lease_seconds)))
        async with self._write_lock:
            try:
                activity = await self.db.execute(
                    """UPDATE source_activity_leases AS activity
                       SET lease_until = ?, updated_at = ?
                       WHERE activity.id = ?
                         AND activity.kind = 'sync'
                         AND activity.capability = ?
                         AND activity.lease_until > ?
                         AND EXISTS (
                           SELECT 1 FROM source_sync_runs AS run
                           WHERE run.run_id = ?
                             AND run.source_id = activity.source_id
                             AND run.status = 'running'
                             AND run.lease_owner = ?
                             AND run.lease_attempt_count = ?
                             AND run.lease_expires_at > ?
                         )""",
                    (
                        lease_expires_at,
                        heartbeat_iso,
                        run_id,
                        str(lease_attempt_count),
                        heartbeat_iso,
                        run_id,
                        worker_id,
                        lease_attempt_count,
                        heartbeat_iso,
                    ),
                )
                if activity.rowcount != 1:
                    await self.db.rollback()
                    return SourceSyncHeartbeat.LOST
                run = await self.db.execute(
                    """UPDATE source_sync_runs
                       SET lease_expires_at = ?, updated_at = ?
                       WHERE run_id = ?
                         AND status = 'running'
                         AND lease_owner = ?
                         AND lease_attempt_count = ?
                         AND lease_expires_at > ?""",
                    (
                        lease_expires_at,
                        heartbeat_iso,
                        run_id,
                        worker_id,
                        lease_attempt_count,
                        heartbeat_iso,
                    ),
                )
                if run.rowcount != 1:
                    await self.db.rollback()
                    return SourceSyncHeartbeat.LOST
                async with self.db.execute(
                    "SELECT stop_requested_at FROM source_sync_runs WHERE run_id = ?",
                    (run_id,),
                ) as cursor:
                    renewed = await cursor.fetchone()
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        if renewed["stop_requested_at"] is not None:
            return SourceSyncHeartbeat.STOP_REQUESTED
        return SourceSyncHeartbeat.RENEWED

    async def report_source_sync_run_progress(
        self,
        run_id: str,
        *,
        worker_id: str,
        lease_attempt_count: int,
        progress: Mapping[str, Any],
        now: datetime | None = None,
    ) -> bool:
        snapshot = normalize_sync_progress_snapshot(progress)
        progress_at = _utc_iso(now)
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE source_sync_runs
                   SET progress_json = ?,
                       progress_revision = progress_revision + 1,
                       progress_updated_at = ?
                   WHERE run_id = ?
                     AND status = 'running'
                     AND lease_owner = ?
                     AND lease_attempt_count = ?
                     AND lease_expires_at > ?
                     AND EXISTS (
                       SELECT 1
                       FROM source_activity_leases AS activity
                       WHERE activity.id = source_sync_runs.run_id
                         AND activity.source_id = source_sync_runs.source_id
                         AND activity.kind = 'sync'
                         AND activity.capability = ?
                         AND activity.lease_until > ?
                     )""",
                (
                    json.dumps(snapshot, sort_keys=True, separators=(",", ":")),
                    progress_at,
                    run_id,
                    worker_id,
                    lease_attempt_count,
                    progress_at,
                    str(lease_attempt_count),
                    progress_at,
                ),
            )
            await self.db.commit()
        return bool(cursor.rowcount)

    async def complete_source_sync_run(
        self,
        run_id: str,
        *,
        worker_id: str,
        lease_attempt_count: int,
        final_state: SyncState,
        completed_at: datetime | None = None,
    ) -> bool:
        completed_iso = _utc_iso(completed_at)
        if final_state.last_sync_status != "success" or final_state.last_sync_at is None:
            raise ValueError("complete_source_sync_run requires a timestamped successful final state")
        async with self._write_lock:
            try:
                await self.db.execute(
                    "UPDATE source_sync_runs SET status = status WHERE run_id = ?",
                    (run_id,),
                )
                async with self.db.execute(
                    """SELECT * FROM source_sync_runs
                       WHERE run_id = ? AND status = 'running'
                         AND lease_owner = ? AND lease_attempt_count = ?
                         AND lease_expires_at > ?""",
                    (run_id, worker_id, lease_attempt_count, completed_iso),
                ) as cursor:
                    leased_run = await cursor.fetchone()
                if leased_run is None:
                    await self.db.rollback()
                    return False
                if not await self._source_sync_activity_is_current_unlocked(
                    leased_run,
                    lease_attempt_count=lease_attempt_count,
                    at=completed_iso,
                ):
                    await self.db.rollback()
                    return False
                if final_state.source != str(leased_run["source_id"]):
                    raise ValueError("source sync final state does not belong to the leased run")
                await self._upsert_sync_state_unlocked(final_state)
                await self._insert_terminal_sync_history_unlocked(
                    run_id=run_id,
                    state=final_state,
                    started_at=str(leased_run["started_at"] or leased_run["created_at"]),
                    finished_at=completed_iso,
                )
                cursor = await self.db.execute(
                    """UPDATE source_sync_runs
                       SET status = 'success',
                           lease_owner = NULL,
                           lease_expires_at = NULL,
                           next_attempt_at = NULL,
                           error_message = ?,
                           completed_at = ?,
                           updated_at = ?
                       WHERE run_id = ? AND status = 'running'
                         AND lease_owner = ? AND lease_attempt_count = ?
                         AND lease_expires_at > ?""",
                    (
                        final_state.error_message,
                        completed_iso,
                        completed_iso,
                        run_id,
                        worker_id,
                        lease_attempt_count,
                        completed_iso,
                    ),
                )
                if not cursor.rowcount:
                    await self.db.rollback()
                    return False
                if not await self._release_source_sync_activity_unlocked(
                    leased_run,
                    lease_attempt_count=lease_attempt_count,
                ):
                    await self.db.rollback()
                    return False
                await self._enqueue_successor_for_completed_run(run_id, completed_iso)
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return True

    async def _upsert_sync_state_unlocked(self, state: SyncState) -> None:
        await self.db.execute(
            """INSERT INTO sync_state (
                source, last_sync_at, last_sync_status,
                docs_processed, docs_updated, error_message
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source) DO UPDATE SET
                last_sync_at=excluded.last_sync_at,
                last_sync_status=excluded.last_sync_status,
                docs_processed=excluded.docs_processed,
                docs_updated=excluded.docs_updated,
                error_message=excluded.error_message""",
            (
                state.source,
                state.last_sync_at.isoformat() if state.last_sync_at else None,
                state.last_sync_status,
                state.docs_processed,
                state.docs_updated,
                state.error_message,
            ),
        )
        if state.last_sync_at and state.last_sync_status == "success":
            await self.db.execute(
                "UPDATE sources SET last_sync = ? WHERE id = ?",
                (state.last_sync_at.isoformat(), state.source),
            )

    async def _insert_terminal_sync_history_unlocked(
        self,
        *,
        run_id: str,
        state: SyncState,
        started_at: str,
        finished_at: str,
    ) -> None:
        failed_docs = [
            {
                "doc_id": failed_doc.doc_id,
                "title": failed_doc.title,
                "error": failed_doc.error,
            }
            for failed_doc in state.failed_docs
        ]
        await self.db.execute(
            """INSERT INTO sync_history (
                source, status, docs_processed, docs_updated, docs_failed,
                memories_extracted, error_message, failed_docs,
                absence_check_skipped_reason, skipped_reading_group_count,
                unlisted_present_count, started_at, finished_at, run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                state.source,
                state.last_sync_status,
                state.docs_processed,
                state.docs_updated,
                state.docs_failed,
                state.memories_extracted,
                state.error_message,
                json.dumps(failed_docs) if failed_docs else None,
                state.absence_check_skipped_reason,
                state.skipped_reading_group_count,
                state.unlisted_present_count,
                started_at,
                finished_at,
                run_id,
            ),
        )

    async def fail_source_sync_run(
        self,
        run_id: str,
        *,
        worker_id: str,
        lease_attempt_count: int,
        error_message: str,
        final_state: SyncState | None = None,
        retryable: bool = True,
        failed_at: datetime | None = None,
        next_attempt_at: datetime | None = None,
    ) -> bool:
        """End the worker's attempt of a run as failed, or as waiting for its retry.

        A run a person asked to stop is not retried: a failure that would be
        retried ends it, like the stop itself, with ``SOURCE_SYNC_CANCELLED_BY_USER``
        and no final state.
        """
        if retryable and next_attempt_at is None:
            raise ValueError("retryable source sync failure requires next_attempt_at")
        failed_iso = _utc_iso(failed_at)
        status = "pending" if retryable else "failed"
        completed_at = None if retryable else failed_iso
        next_attempt_iso = _utc_iso(next_attempt_at) if retryable and next_attempt_at else None
        async with self._write_lock:
            try:
                async with self.db.execute(
                    """SELECT * FROM source_sync_runs
                       WHERE run_id = ? AND status = 'running'
                         AND lease_owner = ? AND lease_attempt_count = ?
                         AND lease_expires_at > ?""",
                    (run_id, worker_id, lease_attempt_count, failed_iso),
                ) as cursor:
                    leased_run = await cursor.fetchone()
                if leased_run is None:
                    await self.db.rollback()
                    return False
                if not await self._source_sync_activity_is_current_unlocked(
                    leased_run,
                    lease_attempt_count=lease_attempt_count,
                    at=failed_iso,
                ):
                    await self.db.rollback()
                    return False
                if retryable and leased_run["stop_requested_at"] is not None:
                    retryable = False
                    error_message = SOURCE_SYNC_CANCELLED_BY_USER
                    final_state = None
                    status, completed_at, next_attempt_iso = "failed", failed_iso, None
                if final_state is not None:
                    if final_state.last_sync_status not in {"failed", "partial"}:
                        raise ValueError("fail_source_sync_run requires a failed or partial final state")
                    if final_state.source != str(leased_run["source_id"]):
                        raise ValueError("source sync final state does not belong to the leased run")
                cursor = await self.db.execute(
                    """UPDATE source_sync_runs
                   SET status = ?,
                       input_snapshot_id = CASE
                           WHEN ? AND rerun_requested = 1
                           THEN COALESCE(rerun_input_snapshot_id, input_snapshot_id)
                           ELSE input_snapshot_id
                       END,
                       input_generation_watermark = CASE
                           WHEN ? AND rerun_requested = 1
                           THEN COALESCE(
                               rerun_input_generation_watermark,
                               input_generation_watermark
                           )
                           ELSE input_generation_watermark
                       END,
                       source_config_revision = CASE
                           WHEN ? AND rerun_requested = 1
                           THEN COALESCE(
                               rerun_source_config_revision,
                               source_config_revision
                           )
                           ELSE source_config_revision
                       END,
                       predecessor_activity_id = CASE
                           WHEN ? AND rerun_requested = 1
                           THEN COALESCE(
                               rerun_predecessor_activity_id,
                               predecessor_activity_id
                           )
                           ELSE predecessor_activity_id
                       END,
                       retry_failed_items = CASE
                           WHEN ? AND rerun_requested = 1 AND rerun_retry_failed_items = 1 THEN 1
                           ELSE retry_failed_items
                       END,
                       rerun_requested = CASE WHEN ? THEN 0 ELSE rerun_requested END,
                       rerun_input_snapshot_id = CASE
                           WHEN ? THEN NULL ELSE rerun_input_snapshot_id
                       END,
                       rerun_input_generation_watermark = CASE
                           WHEN ? THEN NULL ELSE rerun_input_generation_watermark
                       END,
                       rerun_source_config_revision = CASE
                           WHEN ? THEN NULL ELSE rerun_source_config_revision
                       END,
                       rerun_predecessor_activity_id = CASE
                           WHEN ? THEN NULL ELSE rerun_predecessor_activity_id
                       END,
                       rerun_retry_failed_items = CASE WHEN ? THEN 0 ELSE rerun_retry_failed_items END,
                       lease_owner = NULL,
                       lease_expires_at = NULL,
                       next_attempt_at = ?,
                       error_message = ?,
                       completed_at = ?,
                       updated_at = ?
                   WHERE run_id = ? AND status = 'running'
                     AND lease_owner = ? AND lease_attempt_count = ?
                     AND lease_expires_at > ?""",
                    (
                        status,
                        *(int(retryable),) * 11,
                        next_attempt_iso,
                        error_message,
                        completed_at,
                        failed_iso,
                        run_id,
                        worker_id,
                        lease_attempt_count,
                        failed_iso,
                    ),
                )
                if not cursor.rowcount:
                    await self.db.rollback()
                    return False
                if not await self._release_source_sync_activity_unlocked(
                    leased_run,
                    lease_attempt_count=lease_attempt_count,
                ):
                    await self.db.rollback()
                    return False
                if final_state is not None:
                    await self._upsert_sync_state_unlocked(final_state)
                    for bundle in final_state.runtime_bundles:
                        await self._insert_agent_runtime_events_unlocked(bundle.events)
                        await self._insert_agent_assessments_unlocked(bundle.assessments)
                if not retryable:
                    terminal_state = final_state or SyncState(
                        source=str(leased_run["source_id"]),
                        last_sync_status="failed",
                        error_message=error_message,
                    )
                    await self._insert_terminal_sync_history_unlocked(
                        run_id=run_id,
                        state=terminal_state,
                        started_at=str(leased_run["started_at"] or leased_run["created_at"]),
                        finished_at=failed_iso,
                    )
                    # A run stopped or interrupted mid-transition leaves the
                    # transition open and startable by the Source's next run.
                    await self.db.execute(
                        """UPDATE projection_scope_transitions
                           SET status = 'failed', error = ?, updated_at = ?
                           WHERE run_id = ? AND status = 'running'""",
                        (error_message, failed_iso, run_id),
                    )
                    await self._enqueue_successor_for_completed_run(run_id, failed_iso)
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return True

    async def _enqueue_successor_for_completed_run(self, run_id: str, now: str) -> None:
        async with self.db.execute(
            "SELECT * FROM source_sync_runs WHERE run_id = ?",
            (run_id,),
        ) as cursor:
            completed = await cursor.fetchone()
        if not completed or not bool(completed["rerun_requested"]):
            return
        successor_id = f"ssr-{uuid.uuid4().hex}"
        await self.db.execute(
            """INSERT INTO source_sync_runs (
                run_id, workspace_id, source_id, trigger, status,
                force_full_sync, input_snapshot_id, input_generation_watermark,
                source_config_revision, predecessor_activity_id, retry_failed_items,
                created_at, updated_at
            ) VALUES (?, ?, ?, 'rerun', 'pending', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                successor_id,
                completed["workspace_id"],
                completed["source_id"],
                int(completed["force_full_sync"]),
                completed["rerun_input_snapshot_id"],
                completed["rerun_input_generation_watermark"],
                completed["rerun_source_config_revision"],
                completed["rerun_predecessor_activity_id"],
                int(completed["rerun_retry_failed_items"]),
                now,
                now,
            ),
        )

    async def create_source_sync_input(
        self,
        *,
        source_id: str,
        workspace_id: str = "default",
        raw_uri: str,
        raw_sha256: str,
        raw_content_type: str,
        metadata: dict[str, object] | None = None,
        sync_snapshot_id: str | None = None,
    ) -> SourceSyncInput:
        now = _now_iso()
        metadata_payload = dict(metadata or {})
        snapshot_id = _non_empty_string(sync_snapshot_id)
        snapshot_doc_id = _non_empty_string(metadata_payload.get("doc_id"))
        if snapshot_id and not snapshot_doc_id:
            raise ValueError("snapshot input requires doc_id")
        async with self._write_lock:
            try:
                source_lock = await self.db.execute(
                    "UPDATE sources SET status = status WHERE id = ?",
                    (source_id,),
                )
                if source_lock.rowcount != 1:
                    raise ValueError(f"Source not found: {source_id}")
            except Exception:
                await self.db.rollback()
                raise
            try:
                async with self.db.execute(
                    """SELECT * FROM source_sync_inputs
                   WHERE workspace_id = ? AND source_id = ? AND raw_sha256 = ?""",
                    (workspace_id, source_id, raw_sha256),
                ) as cursor:
                    existing = await cursor.fetchone()
                if existing is not None:
                    if snapshot_id and snapshot_doc_id:
                        await self._record_source_sync_snapshot_item_unlocked(
                            workspace_id=workspace_id,
                            source_id=source_id,
                            snapshot_id=snapshot_id,
                            doc_id=snapshot_doc_id,
                            input_id=str(existing["input_id"]),
                            now=now,
                        )
                    await self.db.commit()
                    return _source_sync_input_from_row(existing)
                async with self.db.execute(
                    """SELECT COALESCE(MAX(input_generation), 0) + 1 AS next_generation
                   FROM source_sync_inputs
                   WHERE workspace_id = ? AND source_id = ?""",
                    (workspace_id, source_id),
                ) as cursor:
                    row = await cursor.fetchone()
                generation = int(row["next_generation"] if row else 1)
                input_id = f"ssi-{uuid.uuid4().hex}"
                await self.db.execute(
                    """INSERT INTO source_sync_inputs (
                    input_id, workspace_id, source_id, input_generation,
                    raw_uri, raw_sha256, raw_content_type, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        input_id,
                        workspace_id,
                        source_id,
                        generation,
                        raw_uri,
                        raw_sha256,
                        raw_content_type,
                        json.dumps(metadata_payload, sort_keys=True),
                        now,
                    ),
                )
                if snapshot_id and snapshot_doc_id:
                    await self._record_source_sync_snapshot_item_unlocked(
                        workspace_id=workspace_id,
                        source_id=source_id,
                        snapshot_id=snapshot_id,
                        doc_id=snapshot_doc_id,
                        input_id=input_id,
                        now=now,
                    )
                await self.db.commit()
                async with self.db.execute(
                    "SELECT * FROM source_sync_inputs WHERE input_id = ?",
                    (input_id,),
                ) as cursor:
                    inserted = await cursor.fetchone()
            except Exception:
                await self.db.rollback()
                raise
        assert inserted is not None
        return _source_sync_input_from_row(inserted)

    async def list_source_sync_inputs(
        self,
        *,
        source_id: str,
        workspace_id: str = "default",
        input_snapshot_id: str | None = None,
    ) -> list[SourceSyncInput]:
        results: list[SourceSyncInput] = []
        snapshot_id = _non_empty_string(input_snapshot_id)
        if snapshot_id:
            query = """SELECT i.* FROM source_sync_snapshot_items si
                       JOIN source_sync_inputs i ON i.input_id = si.input_id
                       WHERE si.workspace_id = ? AND si.source_id = ?
                         AND si.snapshot_id = ?
                       ORDER BY i.input_generation"""
            params: tuple[Any, ...] = (workspace_id, source_id, snapshot_id)
        else:
            query = """SELECT * FROM source_sync_inputs
                       WHERE workspace_id = ? AND source_id = ?
                       ORDER BY input_generation"""
            params = (workspace_id, source_id)
        async with self.db.execute(query, params) as cursor:
            async for row in cursor:
                results.append(_source_sync_input_from_row(row))
        return results

    async def get_source_sync_inputs_by_raw_hashes(
        self,
        *,
        source_id: str,
        workspace_id: str = "default",
        raw_sha256s: Sequence[str],
    ) -> list[SourceSyncInput]:
        """Resolve a bounded set of immutable adapter inputs in one query."""

        hashes = tuple(dict.fromkeys(str(value).strip() for value in raw_sha256s if str(value).strip()))
        if not hashes:
            return []
        placeholders = ", ".join("?" for _value in hashes)
        query = f"""SELECT * FROM source_sync_inputs
                    WHERE workspace_id = ? AND source_id = ?
                      AND raw_sha256 IN ({placeholders})
                    ORDER BY input_generation"""
        params: tuple[Any, ...] = (workspace_id, source_id, *hashes)
        results: list[SourceSyncInput] = []
        async with self.db.execute(query, params) as cursor:
            async for row in cursor:
                results.append(_source_sync_input_from_row(row))
        return results

    async def record_source_acquisition(
        self,
        *,
        source_id: str,
        workspace_id: str,
        snapshot_id: str,
        manifest: AcquisitionManifest,
        requests: AcquisitionRequests,
        started_at: datetime,
        local_agent_job_id: str,
        local_agent_attempt_count: int,
        source_config_revision: str,
    ) -> StoredAcquisition:
        """Keep the manifest one device run submitted, with what its response asks, and return what is kept.

        The manifest belongs to its job attempt. A replay of the same manifest
        by the same attempt returns the stored record, including the requests
        it was issued, without asking again; a different manifest for the
        attempt is refused. The embedded job broker's lease is checked again
        in the same transaction.
        """
        from apive.local_agent.document_acquisition import StoredAcquisition

        digest = manifest.digest()
        now = _now_iso()
        async with self._write_lock:
            try:
                async with self.db.execute(
                    """SELECT status, attempt_count, leased_until, payload_json
                       FROM local_agent_jobs
                       WHERE job_id = ? AND source_id = ?""",
                    (local_agent_job_id, source_id),
                ) as cursor:
                    job = await cursor.fetchone()
                if job is not None:
                    job_payload = json.loads(job["payload_json"] or "{}")
                    leased_until = _parse_dt(job["leased_until"])
                    if not (
                        job["status"] == "leased"
                        and int(job["attempt_count"] or 0) == local_agent_attempt_count
                        and leased_until is not None
                        and leased_until > datetime.now(timezone.utc)
                        and str(job_payload.get("source_config_revision") or "") == source_config_revision
                    ):
                        raise SourceActivityConflict("local agent lease changed")
                stored = await self._get_source_acquisition_unlocked(workspace_id, source_id, snapshot_id)
                if stored is not None:
                    if (
                        stored.manifest_sha256,
                        stored.local_agent_job_id,
                        stored.local_agent_attempt_count,
                        stored.source_config_revision,
                    ) != (digest, local_agent_job_id, local_agent_attempt_count, source_config_revision):
                        raise SourceActivityConflict("source acquisition manifest changed")
                    return stored
                await self.db.execute(
                    """INSERT INTO source_acquisition_manifests (
                        workspace_id, source_id, snapshot_id, manifest_sha256, manifest_json, requests_json,
                        acquisition_started_at, local_agent_job_id, local_agent_attempt_count,
                        source_config_revision, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        workspace_id,
                        source_id,
                        snapshot_id,
                        digest,
                        json.dumps(manifest.to_payload(), sort_keys=True),
                        json.dumps(requests.to_payload(), sort_keys=True),
                        _utc_iso(started_at),
                        local_agent_job_id,
                        local_agent_attempt_count,
                        source_config_revision,
                        now,
                    ),
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return StoredAcquisition(
            workspace_id=workspace_id,
            snapshot_id=snapshot_id,
            manifest=manifest,
            manifest_sha256=digest,
            requests=requests,
            answers=None,
            started_at=started_at,
            local_agent_job_id=local_agent_job_id,
            local_agent_attempt_count=local_agent_attempt_count,
            source_config_revision=source_config_revision,
        )

    async def record_source_acquisition_answers(
        self,
        *,
        source_id: str,
        workspace_id: str,
        snapshot_id: str,
        manifest_sha256: str,
        local_agent_job_id: str,
        local_agent_attempt_count: int,
        answers: AcquisitionAnswers,
    ) -> None:
        """Keep a device's answers to what its manifest response asked.

        The answers bind to the manifest's job attempt and digest, and must
        answer exactly what the response asked. Repeating the stored answers
        is accepted; a submission for another digest or attempt, and answers
        that differ from the stored ones, are refused, and nothing is written.
        """
        async with self._write_lock:
            try:
                stored = await self._get_source_acquisition_unlocked(workspace_id, source_id, snapshot_id)
                if stored is None:
                    raise ValueError("source acquisition manifest not found")
                if stored.manifest_sha256 != manifest_sha256:
                    raise SourceActivityConflict("acquisition answers answer another manifest digest")
                if (stored.local_agent_job_id, stored.local_agent_attempt_count) != (
                    local_agent_job_id,
                    local_agent_attempt_count,
                ):
                    raise SourceActivityConflict("acquisition answers belong to another collection attempt")
                answers.check_answers(stored.requests)
                if stored.answers is not None:
                    if stored.answers.to_payload() != answers.to_payload():
                        raise SourceActivityConflict("acquisition answers were already answered differently")
                    return
                cursor = await self.db.execute(
                    """UPDATE source_acquisition_manifests SET answers_json = ?, answered_at = ?
                       WHERE workspace_id = ? AND source_id = ? AND snapshot_id = ? AND answers_json IS NULL""",
                    (
                        json.dumps(answers.to_payload(), sort_keys=True),
                        _now_iso(),
                        workspace_id,
                        source_id,
                        snapshot_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise SourceActivityConflict("acquisition answers were answered by another submission")
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def get_source_acquisition(
        self,
        *,
        source_id: str,
        workspace_id: str,
        snapshot_id: str,
    ) -> StoredAcquisition | None:
        """The acquisition one device run's job attempt submitted, ``None`` when it submitted none."""
        return await self._get_source_acquisition_unlocked(workspace_id, source_id, snapshot_id)

    async def _get_source_acquisition_unlocked(
        self,
        workspace_id: str,
        source_id: str,
        snapshot_id: str,
    ) -> StoredAcquisition | None:
        from apive.local_agent.document_acquisition import (
            AcquisitionAnswers,
            AcquisitionManifest,
            AcquisitionRequests,
            StoredAcquisition,
        )

        async with self.db.execute(
            """SELECT * FROM source_acquisition_manifests
               WHERE workspace_id = ? AND source_id = ? AND snapshot_id = ?""",
            (workspace_id, source_id, snapshot_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        started_at = _parse_dt(row["acquisition_started_at"])
        assert started_at is not None
        return StoredAcquisition(
            workspace_id=workspace_id,
            snapshot_id=snapshot_id,
            manifest=AcquisitionManifest.from_payload(json.loads(row["manifest_json"])),
            manifest_sha256=str(row["manifest_sha256"]),
            requests=AcquisitionRequests.from_payload(json.loads(row["requests_json"])),
            answers=(
                AcquisitionAnswers.from_payload(json.loads(row["answers_json"]))
                if row["answers_json"] is not None
                else None
            ),
            started_at=started_at,
            local_agent_job_id=str(row["local_agent_job_id"]),
            local_agent_attempt_count=int(row["local_agent_attempt_count"]),
            source_config_revision=str(row["source_config_revision"]),
        )

    async def get_source_sync_snapshot_input(
        self,
        *,
        source_id: str,
        workspace_id: str,
        snapshot_id: str,
        doc_id: str,
    ) -> SourceSyncInput | None:
        """The input a collection attempt holds for one Document, ``None`` when it holds none."""
        async with self.db.execute(
            """SELECT i.* FROM source_sync_snapshot_items si
               JOIN source_sync_inputs i ON i.input_id = si.input_id
               WHERE si.workspace_id = ? AND si.source_id = ? AND si.snapshot_id = ? AND si.doc_id = ?""",
            (workspace_id, source_id, snapshot_id, doc_id),
        ) as cursor:
            row = await cursor.fetchone()
        return _source_sync_input_from_row(row) if row is not None else None

    async def list_source_sync_snapshot_doc_ids(
        self,
        *,
        source_id: str,
        workspace_id: str,
        snapshot_id: str,
    ) -> frozenset[str]:
        """The Documents a collection attempt holds an input for."""
        rows = await self.db.execute_fetchall(
            """SELECT doc_id FROM source_sync_snapshot_items
               WHERE workspace_id = ? AND source_id = ? AND snapshot_id = ?""",
            (workspace_id, source_id, snapshot_id),
        )
        return frozenset(str(row["doc_id"]) for row in rows)

    async def _record_source_sync_snapshot_item_unlocked(
        self,
        *,
        workspace_id: str,
        source_id: str,
        snapshot_id: str,
        doc_id: str,
        input_id: str,
        now: str,
    ) -> None:
        await self.db.execute(
            """INSERT INTO source_sync_snapshot_items (
                workspace_id, source_id, snapshot_id, doc_id, input_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(workspace_id, source_id, snapshot_id, doc_id)
            DO UPDATE SET input_id = excluded.input_id,
                          created_at = excluded.created_at""",
            (workspace_id, source_id, snapshot_id, doc_id, input_id, now),
        )

    async def record_source_sync_result(
        self,
        state: SyncState,
        *,
        started_at: datetime,
        finished_at: datetime,
        run_id: str,
    ) -> None:
        """Commit one non-durable pipeline result as one read-model transaction."""
        if state.last_sync_status == "success" and state.last_sync_at is None:
            raise ValueError("successful source sync result requires last_sync_at")
        async with self._write_lock:
            try:
                await self._upsert_sync_state_unlocked(state)
                await self._insert_terminal_sync_history_unlocked(
                    run_id=run_id,
                    state=state,
                    started_at=_utc_iso(started_at),
                    finished_at=_utc_iso(finished_at),
                )
                for bundle in state.runtime_bundles:
                    await self._insert_agent_runtime_events_unlocked(bundle.events)
                    await self._insert_agent_assessments_unlocked(bundle.assessments)
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise

    async def get_sync_state(self, source: str) -> SyncState | None:
        async with self.db.execute("SELECT * FROM sync_state WHERE source = ?", (source,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            d = dict(row)
            return SyncState(
                source=d["source"],
                last_sync_at=_parse_dt(d["last_sync_at"]),
                last_sync_status=d["last_sync_status"],
                docs_processed=d["docs_processed"] or 0,
                docs_updated=d["docs_updated"] or 0,
                error_message=d["error_message"],
            )

    async def get_sync_history(
        self,
        source: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        if source:
            query = "SELECT * FROM sync_history WHERE source = ? ORDER BY finished_at DESC LIMIT ?"
            params: list = [source, limit]
        else:
            query = "SELECT * FROM sync_history ORDER BY finished_at DESC LIMIT ?"
            params = [limit]

        results: list[dict] = []
        async with self.db.execute(query, params) as cursor:
            async for row in cursor:
                d = dict(row)
                d["failed_docs"] = json.loads(d["failed_docs"]) if d.get("failed_docs") else []
                results.append(d)
        return results

