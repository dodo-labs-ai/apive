"""Local agent jobs, leases and devices."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping

from apive.local_agent.device_report import (
    DeviceBrowserCapability,
    DeviceReport,
    DeviceSourceReadiness,
    LocalAgentDevice,
)
from apive.local_agent.readiness import LOCAL_AGENT_DEVICE_STALE_SECONDS
from apive.local_agent.source_contract import (
    DOCUMENT_ACQUISITION_OPERATION,
    LOCAL_AGENT_SETUP_LANE,
    LOCAL_AGENT_SYNC_LANE,
    LOCAL_AGENT_SYNC_OPERATIONS,
    REPROCESS_PAYLOAD_FIELD,
    LocalAgentLane,
    LocalAgentLease,
    local_agent_completion_status,
    local_agent_retry_delay,
    local_agent_source_config_revision,
    local_agent_sync_job_payload,
    source_collection_operation,
)
from apive.sources.activity import (
    SOURCE_SYNC_CANCELLED_BY_SOURCE_CHANGE,
    SOURCE_SYNC_CANCELLED_BY_USER,
    SourceCollectionJobActive,
    SourceSyncRunActive,
)
from apive.sources.sync_progress import normalize_sync_progress_snapshot
from apive.storage.admin_source import (
    SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES,
)


from apive.storage.database.rows import (
    _local_agent_job_from_row,
    _parse_utc_iso,
    _source_from_row,
    _utc_iso,
)

logger = logging.getLogger(__name__)



class LocalAgentMixin:
    """The ``Database`` methods of: local agent jobs, leases and devices."""

    async def insert_local_agent_job(
        self,
        *,
        job_id: str,
        source_id: str,
        source_type: str,
        operation: str,
        payload: Mapping[str, Any],
        created_by_user_id: str,
        execution_owner_user_id: str,
        workspace_id: str,
        device_id: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Queue a setup job; ``device_id`` names the one device of the owner that may lease it.

        Unpinned Teams jobs prefer a device with a working session or browser.
        """

        now_iso = _utc_iso(now)
        async with self._write_lock:
            cursor = await self.db.execute(
                """INSERT OR IGNORE INTO local_agent_jobs (
                    job_id, workspace_id, source_id, source_type, operation,
                    payload_json, created_by_user_id, execution_owner_user_id,
                    device_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    job_id,
                    workspace_id,
                    source_id,
                    source_type,
                    operation,
                    json.dumps(dict(payload), sort_keys=True),
                    created_by_user_id,
                    execution_owner_user_id,
                    device_id,
                    now_iso,
                    now_iso,
                ),
            )
            await self.db.commit()
        return bool(cursor.rowcount)

    async def enqueue_local_agent_job(
        self,
        *,
        job_id: str,
        source_id: str,
        source_type: str,
        operation: str,
        payload: Mapping[str, Any],
        created_by_user_id: str,
        execution_owner_user_id: str,
        workspace_id: str,
        device_id: str | None = None,
        trigger: str = "manual",
        retry_job_id: str | None = None,
        next_attempt_at: datetime | None = None,
    ) -> tuple[str, bool]:
        """Queue a local-agent job, or coalesce it with the Source's current one.

        ``device_id`` is the one device that may lease the job; a
        ``document_acquisition`` job names its Source's execution device, and
        coalesces only with a job that names the same device.
        ``next_attempt_at`` is the earliest time a daemon may lease a job this
        call creates; a job it coalesces with keeps its own.
        """
        async with self._write_lock:
            try:
                result = await self._enqueue_local_agent_job_locked(
                    job_id=job_id,
                    source_id=source_id,
                    source_type=source_type,
                    operation=operation,
                    payload=payload,
                    created_by_user_id=created_by_user_id,
                    execution_owner_user_id=execution_owner_user_id,
                    workspace_id=workspace_id,
                    device_id=device_id,
                    trigger=trigger,
                    retry_job_id=retry_job_id,
                    now_iso=_utc_iso(None),
                    next_attempt_at=_utc_iso(next_attempt_at) if next_attempt_at is not None else None,
                )
                await self.db.commit()
                return result
            except Exception:
                await self.db.rollback()
                raise

    async def _enqueue_local_agent_job_locked(
        self,
        *,
        job_id: str,
        source_id: str,
        source_type: str,
        operation: str,
        payload: Mapping[str, Any],
        created_by_user_id: str,
        execution_owner_user_id: str,
        workspace_id: str,
        trigger: str,
        now_iso: str,
        device_id: str | None = None,
        retry_job_id: str | None = None,
        next_attempt_at: str | None = None,
    ) -> tuple[str, bool]:
        """Coalesce work inside the caller's source-write transaction.

        A dry run coalesces only with another dry run, and a collection only
        with another collection, so neither takes the other's place. A
        reprocess, whose payload names its Documents, never coalesces: it is
        refused with :class:`SourceCollectionJobActive` while another job of
        the Source is queued or leased, and a collection requested while it is
        open becomes a job that runs after it.
        """
        source_lock = await self.db.execute(
            "UPDATE sources SET status = status WHERE id = ?",
            (source_id,),
        )
        if source_lock.rowcount != 1:
            raise ValueError(f"Source not found: {source_id}")
        source = await self.get_source(source_id)
        if source["status"] != "active":
            raise ValueError(f"Source is not active: {source_id}")

        if retry_job_id is not None:
            target = await self.get_local_agent_job(retry_job_id)
            if target is None or any(
                target[key] != value
                for key, value in (
                    ("workspace_id", workspace_id),
                    ("source_id", source_id),
                    ("operation", operation),
                    ("execution_owner_user_id", execution_owner_user_id),
                )
            ):
                raise ValueError("local agent retry target does not match source and owner")
            if target["status"] != "queued":
                return retry_job_id, False
            if target["payload"].get("source_config_revision") != local_agent_source_config_revision(source):
                raise ValueError("local agent retry target configuration is stale")
            if trigger != "manual":
                raise ValueError("targeted retry requires manual intent")
            await self.db.execute(
                """UPDATE local_agent_jobs SET next_attempt_at = NULL, updated_at = ?
                   WHERE job_id = ? AND status = 'queued'""",
                (now_iso, retry_job_id),
            )
            return retry_job_id, False

        # A job for another device was planned for an executor the Source has left.
        async with self.db.execute(
            """SELECT * FROM local_agent_jobs
               WHERE workspace_id = ? AND source_id = ? AND operation = ?
                 AND execution_owner_user_id = ? AND device_id IS ? AND status IN ('queued', 'leased')
               ORDER BY created_at""",
            (workspace_id, source_id, operation, execution_owner_user_id, device_id),
        ) as cursor:
            existing = None
            async for row in cursor:
                open_payload = json.loads(row["payload_json"] or "{}")
                if payload.get(REPROCESS_PAYLOAD_FIELD):
                    raise SourceCollectionJobActive(
                        f"Source {source_id} has an open job: {row['job_id']}", job_id=str(row["job_id"])
                    )
                if not open_payload.get(REPROCESS_PAYLOAD_FIELD) and bool(open_payload.get("dry_run")) == bool(
                    payload.get("dry_run")
                ):
                    existing = row
                    break
        if existing is not None:
            existing_payload = json.loads(existing["payload_json"] or "{}")
            if existing["status"] == "queued":
                replacement = dict(payload)
                for flag in ("force_full_sync", "retry_failed_items"):
                    if bool(existing_payload.get(flag)):
                        replacement[flag] = True
                await self.db.execute(
                    """UPDATE local_agent_jobs SET payload_json = ?, updated_at = ?,
                           next_attempt_at = CASE WHEN ? THEN NULL ELSE next_attempt_at END
                       WHERE job_id = ? AND status = 'queued'""",
                    (json.dumps(replacement, sort_keys=True), now_iso, trigger == "manual", existing["job_id"]),
                )
                return str(existing["job_id"]), False
            same_revision = existing_payload.get("source_config_revision") == payload.get("source_config_revision")
            if same_revision and all(
                not payload.get(flag) or existing_payload.get(flag)
                for flag in ("force_full_sync", "retry_failed_items")
            ):
                return str(existing["job_id"]), False
        await self.db.execute(
            """INSERT INTO local_agent_jobs (
                job_id, workspace_id, source_id, source_type, operation,
                payload_json, created_by_user_id, execution_owner_user_id,
                device_id, next_attempt_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (job_id, workspace_id, source_id, source_type, operation,
             json.dumps(dict(payload), sort_keys=True), created_by_user_id,
             execution_owner_user_id, device_id, next_attempt_at, now_iso, now_iso),
        )
        return job_id, True

    async def get_local_agent_job(self, job_id: str) -> dict[str, Any] | None:
        async with self.db.execute("SELECT * FROM local_agent_jobs WHERE job_id = ?", (job_id,)) as cursor:
            row = await cursor.fetchone()
        return _local_agent_job_from_row(row) if row else None

    async def list_current_local_agent_jobs(
        self,
        *,
        workspace_id: str,
        user_id: str,
    ) -> list[dict[str, Any]]:
        operations = sorted(LOCAL_AGENT_SYNC_OPERATIONS)
        placeholders = ",".join("?" for _ in operations)
        async with self.db.execute(
            f"""SELECT * FROM local_agent_jobs
               WHERE workspace_id = ? AND execution_owner_user_id = ? AND source_id <> ''
               AND operation IN ({placeholders})
               ORDER BY CASE WHEN status IN ('queued', 'leased') THEN 0 ELSE 1 END,
                        created_at DESC LIMIT 200""",
            (workspace_id, user_id, *operations),
        ) as cursor:
            rows = await cursor.fetchall()
        latest_by_source: dict[str, dict[str, Any]] = {}
        for row in rows:
            job = _local_agent_job_from_row(row)
            latest_by_source.setdefault(str(job["source_id"]), job)
        return list(latest_by_source.values())

    async def _online_teams_devices(
        self, owner: str, requester: DeviceReport, now: datetime
    ) -> dict[str, DeviceBrowserCapability | None]:
        cutoff = _utc_iso(now - timedelta(seconds=LOCAL_AGENT_DEVICE_STALE_SECONDS))
        rows = await self.db.execute_fetchall(
            "SELECT device_id, browser_json FROM local_agent_devices WHERE user_id = ? AND last_seen_at >= ?",
            (owner, cutoff),
        )
        online = {
            row["device_id"]: DeviceBrowserCapability.from_payload(json.loads(row["browser_json"]))
            if row["browser_json"]
            else None
            for row in rows
        }
        online[requester.device_id] = requester.browser
        return online

    async def _teams_lease_allowed(
        self,
        owner: str,
        requester: DeviceReport,
        job: Mapping[str, Any],
        online: dict[str, DeviceBrowserCapability | None],
    ) -> bool:
        """Choose a working session first. A failed or expired attempt yields to another online device."""
        if len(online) <= 1 or not any(online.values()):
            return True
        if job["operation"] == "teams_auth":
            return (
                requester.browser is None
                or requester.browser.can_renew_teams
                or not any(value is None or value.can_renew_teams for value in online.values())
            )
        eligible = {key: value for key, value in online.items() if key != job["lease_device_id"]}
        if requester.device_id not in eligible:
            return False
        capable = sorted(key for key, value in eligible.items() if value and value.can_renew_teams)
        history = await self.db.execute_fetchall(
            """SELECT lease_device_id FROM local_agent_jobs
               WHERE execution_owner_user_id = ? AND status = 'succeeded' AND lease_device_id IS NOT NULL
                 AND (operation IN ('teams_sync', 'teams_auth')
                      OR (operation = 'teams_auth_check' AND json_type(result_json, '$.authenticated') = 'true'))
               ORDER BY (operation = 'teams_sync' AND source_id = ? AND workspace_id = ?) DESC,
                        finished_at DESC, job_id DESC LIMIT 1""",
            (owner, job["source_id"], job["workspace_id"]),
        )
        if history and history[0][0] in eligible:
            return history[0][0] == requester.device_id
        return requester.browser is None or not capable or requester.device_id == capable[0]

    async def lease_local_agent_jobs(
        self,
        *,
        user_id: str,
        device: DeviceReport,
        acquisition_contracts: Mapping[str, int],
        limit: int,
        lease_seconds: int,
        lane: LocalAgentLane | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Lease the device up to ``limit`` of its user's due jobs of ``lane`` (ADR 0059).

        A job that names a device is leased only by that device; a
        ``document_acquisition`` job names its Source's execution device, and
        is leased only while that device's report names the Source ready and
        its acquisition contract for the type equals ``acquisition_contracts``,
        the server's. The attempt records that contract. Any other device leaves such a
        job waiting, queued, without counting an attempt. Each leased attempt
        records the device that holds it. The ``setup`` lane leases only setup
        jobs and the ``sync`` lane only sync jobs, each oldest first; with no
        lane, a setup job is leased before any sync job.
        """

        lease_time = now or datetime.now(timezone.utc)
        now_iso = _utc_iso(lease_time)
        leased_until = _utc_iso(lease_time + timedelta(seconds=lease_seconds))
        acquiring_types = {
            source_type: contract
            for source_type, contract in acquisition_contracts.items()
            if device.acquires(source_type, acquisition_contracts)
        }
        routing = (
            device.device_id,
            DOCUMENT_ACQUISITION_OPERATION,
            json.dumps(sorted(device.ready_source_ids())),
            json.dumps(sorted(acquiring_types)),
        )
        sync_operations = json.dumps(sorted(LOCAL_AGENT_SYNC_OPERATIONS))
        in_lane = {
            None: "1 = 1",
            LOCAL_AGENT_SETUP_LANE: "j.operation NOT IN (SELECT value FROM json_each(?))",
            LOCAL_AGENT_SYNC_LANE: "j.operation IN (SELECT value FROM json_each(?))",
        }[lane]
        lane_args = () if lane is None else (sync_operations,)
        leased_ids: list[str] = []
        async with self._write_lock:
            async with self.db.execute(
                f"""SELECT j.job_id, j.operation, j.source_type, j.workspace_id, j.source_id, j.device_id, j.lease_device_id
                   FROM local_agent_jobs j
                   WHERE j.execution_owner_user_id = ?
                     AND {in_lane}
                     AND ((j.status = 'queued' AND (j.next_attempt_at IS NULL OR j.next_attempt_at <= ?)) OR
                          (j.status = 'leased' AND j.leased_until <= ?))
                     AND (j.device_id IS NULL OR j.device_id = ?)
                     AND (j.operation <> ?
                          OR (j.device_id IS NOT NULL
                              AND j.source_id IN (SELECT value FROM json_each(?))
                              AND j.source_type IN (SELECT value FROM json_each(?))))
                     AND NOT EXISTS (
                         SELECT 1 FROM local_agent_jobs active
                         WHERE active.workspace_id = j.workspace_id
                           AND active.source_id = j.source_id
                           AND active.operation = j.operation
                           AND active.execution_owner_user_id = j.execution_owner_user_id
                           AND active.status = 'leased'
                           AND active.leased_until > ?
                           AND active.job_id <> j.job_id
                     )
                   ORDER BY j.operation IN (SELECT value FROM json_each(?)), j.created_at, j.job_id""",
                (user_id, *lane_args, now_iso, now_iso, *routing, now_iso, sync_operations),
            ) as cursor:
                rows = []
                online = None
                async for candidate in cursor:
                    if len(rows) >= limit:
                        break
                    if candidate["device_id"] is None and candidate["operation"] in (
                        "teams_auth",
                        "teams_auth_check",
                        "teams_browse",
                        "teams_sync",
                    ):
                        if online is None:
                            online = await self._online_teams_devices(user_id, device, lease_time)
                        if not await self._teams_lease_allowed(user_id, device, candidate, online):
                            continue
                    rows.append(candidate)
            for row in rows:
                contract = (
                    acquiring_types[str(row["source_type"])]
                    if row["operation"] == DOCUMENT_ACQUISITION_OPERATION
                    else None
                )
                cursor = await self.db.execute(
                    """UPDATE local_agent_jobs SET status = 'leased',
                       lease_owner_user_id = ?, lease_device_id = ?, leased_at = ?, leased_until = ?,
                       acquisition_contract = ?,
                       attempt_count = attempt_count + 1, result_json = NULL,
                       last_error = NULL, next_attempt_at = NULL, finished_at = NULL, updated_at = ?
                       WHERE job_id = ? AND execution_owner_user_id = ?
                         AND ((status = 'queued' AND (next_attempt_at IS NULL OR next_attempt_at <= ?)) OR
                              (status = 'leased' AND leased_until <= ?))
                         AND NOT EXISTS (
                             SELECT 1 FROM local_agent_jobs active
                             WHERE active.workspace_id = local_agent_jobs.workspace_id
                               AND active.source_id = local_agent_jobs.source_id
                               AND active.operation = local_agent_jobs.operation
                               AND active.execution_owner_user_id = local_agent_jobs.execution_owner_user_id
                               AND active.status = 'leased'
                               AND active.leased_until > ?
                               AND active.job_id <> local_agent_jobs.job_id
                         )""",
                    (
                        user_id,
                        device.device_id,
                        now_iso,
                        leased_until,
                        contract,
                        now_iso,
                        row["job_id"],
                        user_id,
                        now_iso,
                        now_iso,
                        now_iso,
                    ),
                )
                if cursor.rowcount:
                    leased_ids.append(str(row["job_id"]))
            await self.db.commit()
        jobs = [await self.get_local_agent_job(job_id) for job_id in leased_ids]
        return [job for job in jobs if job is not None]

    async def heartbeat_local_agent_job(
        self,
        *,
        job_id: str,
        user_id: str,
        attempt_count: int,
        lease_seconds: int,
        device: DeviceReport,
        progress: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Keep the device's report and extend the attempt's lease while this device still holds it."""

        heartbeat_at = now or datetime.now(timezone.utc)
        now_iso = _utc_iso(heartbeat_at)
        leased_until = _utc_iso(heartbeat_at + timedelta(seconds=lease_seconds))
        async with self._write_lock:
            await self._record_local_agent_device(user_id=user_id, device=device, seen_at=now_iso)
            result_json = None
            if progress is not None:
                result_json = json.dumps(
                    {"progress": normalize_sync_progress_snapshot(progress)},
                    sort_keys=True,
                    separators=(",", ":"),
                )
            cursor = await self.db.execute(
                """UPDATE local_agent_jobs SET leased_until = ?,
                       result_json = COALESCE(?, result_json), updated_at = ?
                   WHERE job_id = ? AND status = 'leased'
                     AND lease_owner_user_id = ? AND lease_device_id = ? AND attempt_count = ?""",
                (leased_until, result_json, now_iso, job_id, user_id, device.device_id, attempt_count),
            )
            await self.db.commit()
        return bool(cursor.rowcount)

    async def complete_local_agent_job(
        self,
        *,
        job_id: str,
        user_id: str,
        device_id: str,
        attempt_count: int,
        status: str,
        result: Mapping[str, Any],
        error: str | None,
        retryable: bool = False,
        now: datetime | None = None,
    ) -> bool:
        """End the attempt ``device_id`` holds; ``False`` when that device no longer holds it."""

        completed_at = now or datetime.now(timezone.utc)
        now_iso = _utc_iso(completed_at)
        async with self._write_lock:
            async with self.db.execute(
                """SELECT uncounted_attempt_count FROM local_agent_jobs
                   WHERE job_id = ? AND status = 'leased' AND lease_owner_user_id = ?
                     AND lease_device_id = ? AND attempt_count = ?""",
                (job_id, user_id, device_id, attempt_count),
            ) as cursor:
                leased = await cursor.fetchone()
            if leased is None:
                return False
            # Only the attempts that count toward the job's retry budget decide whether it retries.
            counted_attempts = attempt_count - int(leased["uncounted_attempt_count"])
            stored_status = local_agent_completion_status(
                status,
                retryable=retryable,
                attempt_count=counted_attempts,
            )
            delay = local_agent_retry_delay(status, retryable=retryable, attempt_count=counted_attempts)
            next_attempt_at = _utc_iso(completed_at + delay) if delay is not None else None
            finished_at = None if stored_status == "queued" else now_iso
            cursor = await self.db.execute(
                """UPDATE local_agent_jobs SET status = ?, result_json = ?,
                   last_error = ?, lease_owner_user_id = NULL,
                   lease_device_id = CASE WHEN operation IN ('teams_sync','teams_auth','teams_auth_check','teams_browse')
                                          THEN lease_device_id END,
                   leased_until = NULL, next_attempt_at = ?, finished_at = ?, updated_at = ?
                   WHERE job_id = ? AND status = 'leased'
                     AND lease_owner_user_id = ? AND lease_device_id = ? AND attempt_count = ?""",
                (
                    stored_status,
                    json.dumps(dict(result), sort_keys=True),
                    error,
                    next_attempt_at,
                    finished_at,
                    now_iso,
                    job_id,
                    user_id,
                    device_id,
                    attempt_count,
                ),
            )
            await self.db.commit()
        return bool(cursor.rowcount)

    async def stop_local_agent_source_jobs(
        self,
        *,
        source_id: str,
        now: datetime | None = None,
    ) -> list[str]:
        """Fail the Source's queued and leased sync jobs as stopped by a person; return their ids.

        The jobs are not retried. A daemon collecting one learns at its next
        heartbeat that the job is no longer leased to it and stops, and the
        server refuses its uploads and completion.
        """

        stopped_at = _utc_iso(now)
        operations = sorted(LOCAL_AGENT_SYNC_OPERATIONS)
        placeholders = ",".join("?" for _ in operations)
        selection = f"source_id = ? AND operation IN ({placeholders}) AND status IN ('queued', 'leased')"
        params = (source_id, *operations)
        async with self._write_lock:
            try:
                async with self.db.execute(
                    f"SELECT job_id FROM local_agent_jobs WHERE {selection} ORDER BY created_at, job_id",
                    params,
                ) as cursor:
                    job_ids = [str(row["job_id"]) async for row in cursor]
                await self.db.execute(
                    f"""UPDATE local_agent_jobs SET status = 'failed', last_error = ?,
                           lease_owner_user_id = NULL, lease_device_id = NULL, leased_until = NULL,
                           next_attempt_at = NULL, finished_at = ?, updated_at = ?
                       WHERE {selection}""",
                    (SOURCE_SYNC_CANCELLED_BY_USER, stopped_at, stopped_at, *params),
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return job_ids

    async def requeue_local_agent_job_uncounted(
        self,
        *,
        job_id: str,
        attempt_count: int,
        now: datetime | None = None,
    ) -> bool:
        """Queue a leased attempt's job again without counting the attempt toward its retry budget.

        A ``document_acquisition`` attempt whose submission comes under an
        acquisition contract the server no longer has ends this way: the job
        waits for a device whose contract matches. Returns whether that
        attempt was still leased.
        """

        now_iso = _utc_iso(now)
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE local_agent_jobs SET status = 'queued',
                       uncounted_attempt_count = uncounted_attempt_count + 1,
                       lease_owner_user_id = NULL, lease_device_id = NULL, leased_until = NULL, acquisition_contract = NULL,
                       next_attempt_at = NULL, updated_at = ?
                   WHERE job_id = ? AND status = 'leased' AND attempt_count = ?""",
                (now_iso, job_id, attempt_count),
            )
            await self.db.commit()
        return bool(cursor.rowcount)

    async def current_local_agent_lease(
        self,
        *,
        job_id: str,
        attempt_count: int,
        source_id: str,
        lease_owner_user_id: str,
        source_config_revision: str,
    ) -> LocalAgentLease | None:
        """The attempt's lease while it is current for this Source, owner and configuration, else ``None``."""

        job = await self.get_local_agent_job(job_id)
        if job is None:
            return None
        leased_until = _parse_utc_iso(job.get("leased_until"))
        leased_at = _parse_utc_iso(job.get("leased_at"))
        if (
            job.get("status") != "leased"
            or job.get("source_id") != source_id
            or job.get("lease_owner_user_id") != lease_owner_user_id
            or int(job.get("attempt_count") or 0) != attempt_count
            or (job.get("payload") or {}).get("source_config_revision") != source_config_revision
            or leased_until is None
            or leased_until <= datetime.now(timezone.utc)
            or leased_at is None
        ):
            return None
        return LocalAgentLease(
            payload=dict(job.get("payload") or {}),
            leased_at=leased_at,
            device_id=job.get("lease_device_id"),
            acquisition_contract=job.get("acquisition_contract"),
        )

    async def leased_document_acquisition_job(self, source_id: str) -> str | None:
        """The id of a ``document_acquisition`` job of the Source a daemon holds unexpired, if any."""

        async with self.db.execute(
            """SELECT job_id FROM local_agent_jobs
               WHERE source_id = ? AND operation = ? AND status = 'leased' AND leased_until > ?
               ORDER BY created_at, job_id LIMIT 1""",
            (source_id, DOCUMENT_ACQUISITION_OPERATION, _utc_iso(None)),
        ) as cursor:
            row = await cursor.fetchone()
        return str(row["job_id"]) if row is not None else None

    async def cancel_queued_source_jobs(
        self,
        source_id: str,
        *,
        execution_device_id: str | None,
        now: datetime | None = None,
    ) -> list[str]:
        """Fail the Source's queued jobs planned for another executor as cancelled by a Source change; return them.

        These are its queued sync jobs, and its queued setup jobs that name a
        device other than ``execution_device_id``, the Source's execution
        device, or any device when it has none.
        """

        cancelled_at = _utc_iso(now)
        operations = sorted(LOCAL_AGENT_SYNC_OPERATIONS)
        placeholders = ",".join("?" for _ in operations)
        queued = f"""source_id = ? AND status = 'queued'
            AND (operation IN ({placeholders}) OR (device_id IS NOT NULL AND device_id IS NOT ?))"""
        queued_args = (source_id, *operations, execution_device_id)
        async with self._write_lock:
            try:
                async with self.db.execute(
                    f"SELECT job_id FROM local_agent_jobs WHERE {queued} ORDER BY created_at, job_id",
                    queued_args,
                ) as cursor:
                    cancelled = [str(row["job_id"]) async for row in cursor]
                await self.db.execute(
                    f"""UPDATE local_agent_jobs SET status = 'failed', last_error = ?,
                           next_attempt_at = NULL, finished_at = ?, updated_at = ?
                       WHERE {queued}""",
                    (SOURCE_SYNC_CANCELLED_BY_SOURCE_CHANGE, cancelled_at, cancelled_at, *queued_args),
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return cancelled

    async def record_local_agent_device(
        self, *, user_id: str, device: DeviceReport, now: datetime | None = None
    ) -> None:
        """Keep the device's latest report, once for each lease request (ADR 0059)."""

        seen_at = _utc_iso(now or datetime.now(timezone.utc))
        async with self._write_lock:
            await self._record_local_agent_device(user_id=user_id, device=device, seen_at=seen_at)
            await self.db.commit()

    async def _record_local_agent_device(self, *, user_id: str, device: DeviceReport, seen_at: str) -> None:
        """Keep the device's latest report; the caller holds the write lock and commits."""

        await self.db.execute(
            """INSERT INTO local_agent_devices (
                   user_id, device_id, name, version, acquisition_contracts_json, sources_json, last_seen_at, browser_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id, device_id) DO UPDATE SET
                   name = excluded.name, version = excluded.version,
                   acquisition_contracts_json = excluded.acquisition_contracts_json,
                   sources_json = excluded.sources_json, last_seen_at = excluded.last_seen_at,
                   browser_json = excluded.browser_json""",
            (
                user_id,
                device.device_id,
                device.name,
                device.version,
                json.dumps(dict(sorted(device.acquisition_contracts.items()))),
                json.dumps(device.to_payload()["sources"]),
                seen_at,
                json.dumps(device.browser.to_payload()) if device.browser else None,
            ),
        )

    async def list_local_agent_devices(self, user_id: str) -> list[LocalAgentDevice]:
        """Each device of the user, as its latest report left it, most recently seen first."""

        async with self.db.execute(
            """SELECT * FROM local_agent_devices WHERE user_id = ?
               ORDER BY last_seen_at DESC, device_id""",
            (user_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            LocalAgentDevice(
                user_id=str(row["user_id"]),
                report=DeviceReport(
                    device_id=str(row["device_id"]),
                    name=str(row["name"]),
                    version=str(row["version"]),
                    acquisition_contracts=json.loads(row["acquisition_contracts_json"]),
                    browser=DeviceBrowserCapability.from_payload(json.loads(row["browser_json"]))
                    if row["browser_json"] is not None
                    else None,
                    sources={
                        str(source_id): DeviceSourceReadiness.from_payload(readiness)
                        for source_id, readiness in json.loads(row["sources_json"]).items()
                    },
                ),
                last_seen_at=datetime.fromisoformat(str(row["last_seen_at"])),
            )
            for row in rows
        ]

    async def remove_local_agent_device(self, user_id: str, device_id: str) -> list[str]:
        """Forget one of the user's devices and fail its jobs as cancelled; return those jobs.

        These are the queued jobs that name it, the ``document_acquisition``
        jobs of the Sources it executed included, and the attempts it holds,
        whose submissions the server then refuses. Raises ``LookupError``
        when the user has no such device.
        """

        removed_at = _utc_iso(None)
        async with self._write_lock:
            try:
                deleted = await self.db.execute(
                    "DELETE FROM local_agent_devices WHERE user_id = ? AND device_id = ?", (user_id, device_id)
                )
                if not deleted.rowcount:
                    raise LookupError("local_agent_device_not_found")
                held = """execution_owner_user_id = ? AND (
                    (status = 'queued' AND device_id = ?) OR (status = 'leased' AND lease_device_id = ?))"""
                held_args = (user_id, device_id, device_id)
                async with self.db.execute(
                    f"SELECT job_id FROM local_agent_jobs WHERE {held} ORDER BY created_at, job_id",
                    held_args,
                ) as cursor:
                    cancelled = [str(row["job_id"]) async for row in cursor]
                await self.db.execute(
                    f"""UPDATE local_agent_jobs SET status = 'failed', last_error = ?, leased_until = NULL,
                           next_attempt_at = NULL, finished_at = ?, updated_at = ?
                       WHERE {held}""",
                    (SOURCE_SYNC_CANCELLED_BY_SOURCE_CHANGE, removed_at, removed_at, *held_args),
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return cancelled

    async def release_execution_device(self, execution_owner_user_id: str, device_id: str) -> list[str]:
        """Clear a removed device as the execution device of the owner's Sources; return those Sources.

        They run nothing until their owner chooses another device.
        """

        async with self._write_lock:
            try:
                async with self.db.execute(
                    """SELECT id FROM sources WHERE execution_owner_user_id = ? AND execution_device_id = ?
                       ORDER BY id""",
                    (execution_owner_user_id, device_id),
                ) as cursor:
                    source_ids = [str(row["id"]) async for row in cursor]
                await self.db.execute(
                    """UPDATE sources SET execution_device_id = NULL
                       WHERE execution_owner_user_id = ? AND execution_device_id = ?""",
                    (execution_owner_user_id, device_id),
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return source_ids

    async def count_active_teams_sources(self, owner_user_id: str) -> int:
        rows = await self.db.execute_fetchall(
            "SELECT COUNT(*) FROM sources WHERE type = 'teams' AND execution_owner_user_id = ? AND status = 'active'",
            (owner_user_id,),
        )
        return rows[0][0]

    async def list_device_sources(
        self, execution_owner_user_id: str, *, device_id: str | None = None
    ) -> list[dict[str, Any]]:
        """The Sources whose acquisition runs on a device of this execution owner, by id.

        With ``device_id``, only the Sources that device executes.
        """

        async with self.db.execute(
            """SELECT * FROM sources
               WHERE executor = 'device' AND execution_owner_user_id = ? AND status <> 'retired'
                 AND (? IS NULL OR execution_device_id = ?)
               ORDER BY id""",
            (execution_owner_user_id, device_id, device_id),
        ) as cursor:
            rows = await cursor.fetchall()
        return [_source_from_row(row) for row in rows]

    async def change_source_executor(
        self,
        source_id: str,
        *,
        executor: str,
        config_json: str,
        execution_owner_user_id: str | None = None,
        execution_device_id: str | None = None,
    ) -> None:
        """Move where the Source's acquisition runs, keeping everything it holds.

        The executor and the execution device are not part of the Source's
        scope: the change opens no scope transition, and leaves its Documents,
        Units, Memories, cursor, failure ledger and an open transition as they
        are. ``config_json`` is the configuration with the credentials the new
        executor's server side holds. ``execution_owner_user_id`` becomes the
        Source's execution owner; ``None`` keeps the current one.
        ``execution_device_id`` is the device of that owner that runs a device
        Source, and is cleared for a server Source.

        The change waits for the Source's sync: it raises
        :class:`SourceSyncRunActive` while a run is pending or running. The
        Source's local-agent jobs are its job store's; the caller cancels the
        ones planned for the previous executor. Raises ``LookupError`` for an
        unknown Source.
        """

        async with self._write_lock:
            try:
                source_lock = await self.db.execute("UPDATE sources SET status = status WHERE id = ?", (source_id,))
                if not source_lock.rowcount:
                    raise LookupError("source_not_found")
                async with self.db.execute(
                    """SELECT run_id FROM source_sync_runs
                       WHERE source_id = ? AND status IN ('pending', 'running')
                       ORDER BY created_at LIMIT 1""",
                    (source_id,),
                ) as cursor:
                    active_run = await cursor.fetchone()
                if active_run is not None:
                    raise SourceSyncRunActive(
                        f"source sync run already active: {active_run['run_id']}", run_id=str(active_run["run_id"])
                    )
                await self.db.execute(
                    """UPDATE sources SET executor = ?, config = ?,
                           execution_owner_user_id = COALESCE(?, execution_owner_user_id),
                           execution_device_id = ?
                       WHERE id = ?""",
                    (
                        executor,
                        config_json,
                        execution_owner_user_id,
                        execution_device_id if executor == "device" else None,
                        source_id,
                    ),
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise

    async def enqueue_due_local_agent_jobs(
        self,
        *,
        device_acquisition_payload: Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]],
        now: datetime | None = None,
        limit: int = 50,
        workspace_id: str,
    ) -> int:
        """Queue the scheduled job of each due Source collected on its execution owner's device.

        A device Source's job is ``document_acquisition``, whose payload
        ``device_acquisition_payload`` builds from the Source as of now; a
        Source on its type's local-agent path gets that type's operation.
        Returns how many jobs were created.
        """

        claim_time = now or datetime.now(timezone.utc)
        due_at = _utc_iso(claim_time)
        enqueued = 0
        # Each job's payload is read before the write transaction; the schedule
        # update below claims a Source only while its due time and configuration are unchanged.
        async with self.db.execute(
            """SELECT * FROM sources s WHERE status = 'active'
               AND sync_schedule_enabled = 1
               AND sync_schedule_next_at IS NOT NULL
               AND sync_schedule_next_at <= ?
               ORDER BY s.sync_schedule_next_at, s.created_at LIMIT ?""",
            (due_at, limit),
        ) as cursor:
            rows = [dict(row) async for row in cursor]
        operations = {
            row["id"]: operation for row in rows if (operation := source_collection_operation(row)) is not None
        }
        payloads = {
            row["id"]: (
                await device_acquisition_payload(_source_from_row(row))
                if operations[row["id"]] == DOCUMENT_ACQUISITION_OPERATION
                else await local_agent_sync_job_payload(self, row)
            )
            for row in rows
            if row["id"] in operations
        }
        async with self._write_lock:
            try:
                for row in rows:
                    operation = operations.get(row["id"])
                    if operation is None:
                        continue
                    owner = str(row.get("execution_owner_user_id") or "").strip()
                    expected_due = str(row["sync_schedule_next_at"])
                    interval = int(
                        row.get("sync_schedule_interval_minutes") or SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES
                    )
                    # A device Source without an execution device runs nothing until its owner chooses one.
                    if not owner or (operation == DOCUMENT_ACQUISITION_OPERATION and not row.get("execution_device_id")):
                        await self.db.execute(
                            """UPDATE sources SET sync_schedule_next_at = ?,
                               sync_schedule_updated_at = ?
                               WHERE id = ? AND status = 'active'
                                 AND sync_schedule_enabled = 1
                                 AND sync_schedule_next_at = ?""",
                            (
                                _utc_iso(claim_time + timedelta(minutes=interval)),
                                due_at,
                                row["id"],
                                expected_due,
                            ),
                        )
                        continue
                    job_id = (
                        "laj-schedule-"
                        + uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            f"apive:{workspace_id}:{row['id']}:{expected_due}",
                        ).hex
                    )
                    # A configuration saved or a device chosen since the payload
                    # was read leaves the Source due, for the next pass to read it again.
                    cursor = await self.db.execute(
                        """UPDATE sources SET sync_schedule_next_at = ?,
                           sync_schedule_updated_at = ?
                           WHERE id = ? AND status = 'active'
                             AND sync_schedule_enabled = 1
                             AND sync_schedule_next_at = ?
                             AND config = ?
                             AND execution_device_id IS ?""",
                        (
                            _utc_iso(claim_time + timedelta(minutes=interval)),
                            due_at,
                            row["id"],
                            expected_due,
                            row["config"],
                            row.get("execution_device_id"),
                        ),
                    )
                    if cursor.rowcount:
                        _, created = await self._enqueue_local_agent_job_locked(
                            job_id=job_id, workspace_id=workspace_id, source_id=row["id"],
                            source_type=row["type"], operation=operation,
                            payload=payloads[row["id"]], created_by_user_id=owner,
                            execution_owner_user_id=owner, now_iso=due_at, trigger="scheduled",
                            device_id=(
                                row.get("execution_device_id")
                                if operation == DOCUMENT_ACQUISITION_OPERATION
                                else None
                            ),
                        )
                        enqueued += int(created)
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return enqueued

