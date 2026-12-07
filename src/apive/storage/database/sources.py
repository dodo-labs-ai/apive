"""Sources, their access transitions, schedules and per-user preferences."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Mapping

from apive.local_agent.source_contract import (
    source_collection_operation,
)
from apive.models import (
    UNSORTED_PROJECT_KEY,
    SourceSyncRun,
)
from apive.sources.activity import (
    SourceSyncRunActive,
)
from apive.sources.projection import (
    ProjectionScopeTransition,
    ProjectionScopeTransitionStale,
    ProjectionScopeTransitionStatus,
)
from apive.storage import passages as passage_rows
from apive.storage.admin_source import (
    SOURCE_LIST_DEFAULT_SORT_MODE,
    SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES,
    SOURCE_SYNC_SCHEDULE_MAX_INTERVAL_MINUTES,
    SOURCE_SYNC_SCHEDULE_MIN_INTERVAL_MINUTES,
    SourceListSortMode,
    is_pause_only_source_update,
    validate_source_list_sort_mode,
)


from apive.storage.database.rows import (
    _now_iso,
    _source_from_row,
)

if TYPE_CHECKING:
    from apive.storage.adapters.context import AccessScope

logger = logging.getLogger(__name__)



class SourcesMixin:
    """The ``Database`` methods of: sources, their access transitions, schedules and per-user preferences."""


    async def upsert_source(
        self,
        id: str,
        type: str,
        name: str,
        config_json: str,
        access_policy: str,
        owner_user_id: str,
        access_state: str = "active",
        status: str | None = None,
        project_binding: Mapping[str, Any] | None = None,
        created_by_user_id: str | None = None,
        execution_owner_user_id: str | None = None,
        projection_scope_transition: ProjectionScopeTransition | None = None,
        expected_open_transition_id: str | None = None,
        executor: str | None = None,
        execution_device_id: str | None = None,
    ) -> None:
        """Insert or update a source row.

        `executor` is where the Source's acquisition runs, `server` or
        `device`; `None` keeps the current one, and a new Source runs on the
        server. `execution_device_id` is the device of the execution owner
        that runs a device Source; `None` keeps the current one.

        `project_binding` is the structured rule the project resolver
        consults when memories are extracted from this source. `None`
        leaves the source unbound and resolves writes to `UNSORTED`.

        `projection_scope_transition` opens that pending transition in the
        same transaction; a retry with the same transition is accepted. The
        Source may hold no other open transition, unless
        `expected_open_transition_id` names it: that transition is then
        superseded and its member rows are deleted. A new transition must
        name it as its predecessor; without one, the Source returns to the
        superseded transition's previous scope and no transition is open.
        When the open transition is not the one the caller expected (``None``
        expects none), the update raises `ProjectionScopeTransitionStale`
        and nothing is written, so the caller can read the Source again.
        """
        from apive.sources.access import memory_visibility_for_source

        memory_visibility_for_source(
            {
                "access_policy": access_policy,
                "owner_user_id": owner_user_id,
                "access_state": access_state,
            }
        )
        binding_json = json.dumps(dict(project_binding)) if project_binding else None
        if projection_scope_transition is not None and projection_scope_transition.source_id != id:
            raise ValueError("projection scope transition source mismatch")
        if (
            projection_scope_transition is not None
            and projection_scope_transition.status is not ProjectionScopeTransitionStatus.PENDING
        ):
            raise ValueError("new projection scope transition must be pending")
        if (
            expected_open_transition_id is not None
            and projection_scope_transition is not None
            and projection_scope_transition.predecessor_transition_id != expected_open_transition_id
        ):
            raise ValueError("a superseding projection scope transition must name the superseded one")
        async with self._write_lock:
            try:
                source_lock = await self.db.execute(
                    "UPDATE sources SET status = status WHERE id = ?",
                    (id,),
                )
                if source_lock.rowcount:
                    async with self.db.execute(
                        """SELECT type, name, config, project_binding,
                                  created_by_user_id, owner_user_id, access_policy,
                                  access_state, execution_owner_user_id
                           FROM sources WHERE id = ?""",
                        (id,),
                    ) as cursor:
                        current_source = await cursor.fetchone()
                    async with self.db.execute(
                        """SELECT run_id FROM source_sync_runs
                           WHERE source_id = ? AND status IN ('pending', 'running')
                           ORDER BY created_at LIMIT 1""",
                        (id,),
                    ) as cursor:
                        active_run = await cursor.fetchone()
                    if active_run is not None:
                        current_creator = current_source["created_by_user_id"]
                        current_execution_owner = current_source["execution_owner_user_id"]
                        pause_only = is_pause_only_source_update(
                            current={
                                "type": current_source["type"],
                                "name": current_source["name"],
                                "config": current_source["config"],
                                "project_binding": current_source["project_binding"],
                                "created_by_user_id": current_creator,
                                "owner_user_id": current_source["owner_user_id"],
                                "access_policy": current_source["access_policy"],
                                "access_state": current_source["access_state"],
                                "execution_owner_user_id": current_execution_owner,
                            },
                            proposed={
                                "type": type,
                                "name": name,
                                "config": config_json,
                                "project_binding": binding_json,
                                "created_by_user_id": current_creator or created_by_user_id,
                                "owner_user_id": owner_user_id,
                                "access_policy": access_policy,
                                "access_state": access_state,
                                "execution_owner_user_id": current_execution_owner or execution_owner_user_id,
                            },
                            requested_status=status,
                        )
                        if not pause_only:
                            raise SourceSyncRunActive(
                                f"source sync run already active: {active_run['run_id']}",
                                run_id=str(active_run["run_id"]),
                            )
            except Exception:
                await self.db.rollback()
                raise
            try:
                await self.db.execute(
                    """INSERT INTO sources (
                       id, type, name, config, status, project_binding,
                       created_by_user_id, owner_user_id, access_policy,
                       access_state, execution_owner_user_id, executor, execution_device_id
                   )
                   VALUES (?, ?, ?, ?, COALESCE(?, 'active'), ?, ?, ?, ?, ?, ?, COALESCE(?, 'server'), ?)
                   ON CONFLICT(id) DO UPDATE SET
                   type=excluded.type,
                   name=excluded.name,
                   config=excluded.config,
                   status=CASE
                       WHEN ? IS NULL THEN sources.status
                       ELSE excluded.status
                   END,
                   project_binding=excluded.project_binding,
                   created_by_user_id=COALESCE(sources.created_by_user_id, excluded.created_by_user_id),
                   owner_user_id=excluded.owner_user_id,
                   access_policy=excluded.access_policy,
                   access_state=excluded.access_state,
                   execution_owner_user_id=COALESCE(
                       sources.execution_owner_user_id,
                       excluded.execution_owner_user_id
                   ),
                   executor=CASE
                       WHEN ? IS NULL THEN sources.executor
                       ELSE excluded.executor
                   END,
                   execution_device_id=COALESCE(excluded.execution_device_id, sources.execution_device_id)""",
                    (
                        id,
                        type,
                        name,
                        config_json,
                        status,
                        binding_json,
                        created_by_user_id,
                        owner_user_id,
                        access_policy,
                        access_state,
                        execution_owner_user_id,
                        executor,
                        execution_device_id,
                        status,
                        executor,
                    ),
                )
                if projection_scope_transition is not None or expected_open_transition_id is not None:
                    async with self.db.execute(
                        """SELECT id FROM projection_scope_transitions
                           WHERE source_id = ?
                             AND status IN ('pending', 'running', 'failed')
                           ORDER BY created_at, id LIMIT 1""",
                        (id,),
                    ) as cursor:
                        open_transition = await cursor.fetchone()
                    open_transition_id = open_transition["id"] if open_transition is not None else None
                    retried = projection_scope_transition is not None and open_transition_id == projection_scope_transition.id
                    if not retried:
                        if open_transition_id != expected_open_transition_id:
                            raise ProjectionScopeTransitionStale()
                        if open_transition_id is not None:
                            await self._supersede_projection_scope_transition_unlocked(open_transition_id)
                    if projection_scope_transition is not None:
                        await self._insert_projection_scope_transition_unlocked(projection_scope_transition)
                for participant in self._participants:
                    await participant.source_written(id, name=name)
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def get_source(self, source_id: str) -> dict | None:
        async with self.db.execute("SELECT * FROM sources WHERE id = ?", (source_id,)) as cursor:
            row = await cursor.fetchone()
            return _source_from_row(row) if row else None

    async def create_source_access_transition(
        self,
        *,
        operation_id: str,
        source_id: str,
        idempotency_key: str,
        actor_user_id: str,
        target_policy: str,
    ) -> dict[str, Any]:
        """Start one fail-closed, idempotent Source access transition."""
        from apive.sources.access import SourceAccessPolicy, source_access_policy

        target = SourceAccessPolicy(target_policy)
        now = _now_iso()
        async with self._write_lock:
            try:
                source_lock = await self.db.execute(
                    "UPDATE sources SET status = status WHERE id = ?",
                    (source_id,),
                )
                if source_lock.rowcount != 1:
                    raise LookupError("source_not_found")
                async with self.db.execute(
                    """SELECT run_id FROM source_sync_runs
                       WHERE source_id = ? AND status IN ('pending', 'running')
                       ORDER BY created_at LIMIT 1""",
                    (source_id,),
                ) as cursor:
                    active_run = await cursor.fetchone()
                if active_run is not None:
                    raise ValueError(f"source sync run already active: {active_run['run_id']}")
                async with self.db.execute(
                    "SELECT * FROM source_access_transitions WHERE source_id = ? AND idempotency_key = ?",
                    (source_id, idempotency_key),
                ) as cursor:
                    existing = await cursor.fetchone()
                if existing:
                    transition = dict(existing)
                    if transition["target_policy"] != target.value:
                        raise ValueError("idempotency_key_reused_for_different_target")
                    return transition

                async with self.db.execute(
                    "SELECT * FROM sources WHERE id = ?",
                    (source_id,),
                ) as cursor:
                    source_row = await cursor.fetchone()
                if source_row is None:
                    raise LookupError("source_not_found")
                source = dict(source_row)
                previous = source_access_policy(source)
                if previous is target:
                    raise ValueError("source_access_policy_unchanged")
                if source.get("access_state") != "active":
                    raise RuntimeError("source_access_transition_already_active")
                async with self.db.execute(
                    "SELECT operation_id FROM source_access_transitions "
                    "WHERE source_id = ? AND status IN ('queued', 'running', 'failed') LIMIT 1",
                    (source_id,),
                ) as cursor:
                    active = await cursor.fetchone()
                if active:
                    raise RuntimeError("source_access_transition_already_active")

                total = 0
                for participant in self._participants:
                    total += await participant.access_transition_size(source_id)
                await self.db.execute(
                    """INSERT INTO source_access_transitions (
                           operation_id, source_id, idempotency_key, actor_user_id,
                           previous_policy, target_policy, previous_source_status,
                           status, total_memories, processed_memories,
                           created_at, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, 0, ?, ?)""",
                    (
                        operation_id,
                        source_id,
                        idempotency_key,
                        actor_user_id,
                        previous.value,
                        target.value,
                        source["status"],
                        total,
                        now,
                        now,
                    ),
                )
                await self.db.execute(
                    "UPDATE sources SET access_state = 'changing', status = 'paused' WHERE id = ?",
                    (source_id,),
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        transition = await self.get_source_access_transition(operation_id)
        assert transition is not None
        return transition

    async def get_source_access_transition(self, operation_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            "SELECT * FROM source_access_transitions WHERE operation_id = ?",
            (operation_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_active_source_access_transition(self, source_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            """SELECT * FROM source_access_transitions
               WHERE source_id = ? AND status IN ('queued', 'running', 'failed')
               ORDER BY created_at DESC LIMIT 1""",
            (source_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def mark_source_access_transition_running(self, operation_id: str) -> None:
        async with self._write_lock:
            await self.db.execute(
                """UPDATE source_access_transitions
                   SET status = 'running', error_code = NULL, error_message = NULL,
                       updated_at = ?
                   WHERE operation_id = ? AND status IN ('queued', 'failed', 'running')""",
                (_now_iso(), operation_id),
            )
            await self.db.commit()

    async def mark_source_access_transition_failed(
        self,
        operation_id: str,
        *,
        error_code: str,
        error_message: str,
    ) -> None:
        async with self._write_lock:
            await self.db.execute(
                """UPDATE source_access_transitions
                   SET status = 'failed', error_code = ?, error_message = ?, updated_at = ?
                   WHERE operation_id = ? AND status <> 'completed'""",
                (error_code[:100], error_message[:500], _now_iso(), operation_id),
            )
            await self.db.commit()

    async def advance_source_access_transition_progress(self, operation_id: str) -> None:
        """Record one relational/vector access projection as converged."""
        async with self._write_lock:
            await self.db.execute(
                """UPDATE source_access_transitions
                   SET processed_memories = MIN(total_memories, processed_memories + 1),
                       updated_at = ?
                   WHERE operation_id = ? AND status = 'running'""",
                (_now_iso(), operation_id),
            )
            await self.db.commit()

    async def complete_source_access_transition(self, operation_id: str) -> None:
        """Activate a fully reconciled transition and restore Source sync state."""
        now = _now_iso()
        async with self._write_lock:
            try:
                async with self.db.execute(
                    "SELECT * FROM source_access_transitions WHERE operation_id = ?",
                    (operation_id,),
                ) as cursor:
                    row = await cursor.fetchone()
                if row is None:
                    raise LookupError("source_access_transition_not_found")
                transition = dict(row)
                if transition["status"] == "completed":
                    return
                await self.db.execute(
                    """UPDATE sources
                       SET access_policy = ?, access_state = 'active', status = ?
                       WHERE id = ?""",
                    (
                        transition["target_policy"],
                        transition["previous_source_status"],
                        transition["source_id"],
                    ),
                )
                await self.db.execute(
                    """UPDATE source_access_transitions
                       SET status = 'completed', error_code = NULL, error_message = NULL,
                           updated_at = ?, completed_at = ?
                       WHERE operation_id = ?""",
                    (now, now, operation_id),
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def mark_source_access_transition_reverted(self, operation_id: str) -> None:
        now = _now_iso()
        async with self._write_lock:
            try:
                async with self.db.execute(
                    "SELECT * FROM source_access_transitions WHERE operation_id = ?",
                    (operation_id,),
                ) as cursor:
                    row = await cursor.fetchone()
                if row is None:
                    raise LookupError("source_access_transition_not_found")
                transition = dict(row)
                await self.db.execute(
                    """UPDATE sources
                       SET access_policy = ?, access_state = 'active', status = ?
                       WHERE id = ?""",
                    (
                        transition["previous_policy"],
                        transition["previous_source_status"],
                        transition["source_id"],
                    ),
                )
                await self.db.execute(
                    """UPDATE source_access_transitions
                       SET status = 'reverted', error_code = NULL, error_message = NULL,
                           updated_at = ?, completed_at = ?
                       WHERE operation_id = ?""",
                    (now, now, operation_id),
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def list_sources(self) -> list[dict]:
        results: list[dict] = []
        async with self.db.execute(
            "SELECT * FROM sources WHERE status <> 'retired' ORDER BY created_at"
        ) as cursor:
            async for row in cursor:
                results.append(_source_from_row(row))
        return results

    async def list_searchable_source_ids_for_user(
        self,
        source_ids: list[str],
        user_id: str,
    ) -> set[str]:
        if not source_ids:
            return set()
        ordered_unique = tuple(dict.fromkeys(source_ids))
        placeholders = ", ".join("?" for _ in ordered_unique)
        async with self.db.execute(
            f"""SELECT s.id
               FROM sources s
               LEFT JOIN source_subscriptions ss
                 ON ss.source_id = s.id AND ss.user_id = ?
               WHERE s.id IN ({placeholders})
                 AND s.status = 'active'
                 AND COALESCE(ss.enabled, 1) = 1""",
            (user_id, *ordered_unique),
        ) as cursor:
            return {str(row["id"]) async for row in cursor}

    async def set_source_sync_schedule(
        self,
        source_id: str,
        *,
        enabled: bool,
        interval_minutes: int,
        next_run_at: datetime | None = None,
    ) -> None:
        if interval_minutes < SOURCE_SYNC_SCHEDULE_MIN_INTERVAL_MINUTES:
            raise ValueError(
                f"source sync schedule interval must be at least {SOURCE_SYNC_SCHEDULE_MIN_INTERVAL_MINUTES} minutes"
            )
        if interval_minutes > SOURCE_SYNC_SCHEDULE_MAX_INTERVAL_MINUTES:
            raise ValueError(
                f"source sync schedule interval must be at most {SOURCE_SYNC_SCHEDULE_MAX_INTERVAL_MINUTES} minutes"
            )
        async with self._write_lock:
            async with self.db.execute(
                """SELECT sync_schedule_enabled, sync_schedule_interval_minutes,
                          sync_schedule_next_at
                   FROM sources WHERE id = ?""",
                (source_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                raise ValueError(f"Source not found: {source_id}")
            existing = dict(row)
            existing_enabled = bool(existing.get("sync_schedule_enabled"))
            existing_interval = int(
                existing.get("sync_schedule_interval_minutes") or SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES
            )
            existing_next_at = existing.get("sync_schedule_next_at")
            if not enabled:
                stored_next_at = None
            elif next_run_at is not None:
                stored_next_at = next_run_at.isoformat()
            elif existing_enabled and existing_interval == interval_minutes and existing_next_at:
                stored_next_at = existing_next_at
            else:
                stored_next_at = (datetime.now(timezone.utc) + timedelta(minutes=interval_minutes)).isoformat()
            await self.db.execute(
                """UPDATE sources SET
                   sync_schedule_enabled = ?,
                   sync_schedule_interval_minutes = ?,
                   sync_schedule_next_at = ?,
                   sync_schedule_updated_at = ?
                   WHERE id = ?""",
                (
                    int(enabled),
                    interval_minutes,
                    stored_next_at,
                    _now_iso(),
                    source_id,
                ),
            )
            await self.db.commit()

    async def enqueue_due_source_sync_runs(
        self,
        *,
        now: datetime | None = None,
        limit: int = 50,
        workspace_id: str = "default",
        exclude_source_ids: set[str] | None = None,
    ) -> list[SourceSyncRun]:
        claim_time = now or datetime.now(timezone.utc)
        due_at = claim_time.isoformat()
        exclude_ids = tuple(sorted(exclude_source_ids or ()))
        exclude_sql = ""
        if exclude_ids:
            exclude_sql = " AND id NOT IN (" + ", ".join("?" for _ in exclude_ids) + ")"
        runs: list[SourceSyncRun] = []
        async with self._write_lock:
            try:
                async with self.db.execute(
                    f"""SELECT * FROM sources
                       WHERE status = 'active'
                         AND sync_schedule_enabled = 1
                         AND sync_schedule_next_at IS NOT NULL
                         AND sync_schedule_next_at <= ?
                         {exclude_sql}
                       ORDER BY sync_schedule_next_at, created_at
                       LIMIT ?""",
                    (due_at, *exclude_ids, limit),
                ) as cursor:
                    rows = [dict(row) async for row in cursor]
                for row in rows:
                    if source_collection_operation(row) is not None:
                        continue
                    interval_minutes = int(
                        row.get("sync_schedule_interval_minutes") or SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES
                    )
                    next_at = claim_time + timedelta(minutes=interval_minutes)
                    updated_at = _now_iso()
                    update_cursor = await self.db.execute(
                        """UPDATE sources SET
                           sync_schedule_next_at = ?,
                           sync_schedule_updated_at = ?
                           WHERE id = ?
                             AND status = 'active'
                             AND sync_schedule_enabled = 1
                             AND sync_schedule_next_at = ?""",
                        (
                            next_at.isoformat(),
                            updated_at,
                            row["id"],
                            row["sync_schedule_next_at"],
                        ),
                    )
                    if not update_cursor.rowcount:
                        continue
                    runs.append(
                        await self._enqueue_source_sync_run_locked(
                            source_id=str(row["id"]),
                            workspace_id=workspace_id,
                            trigger="schedule",
                            now=updated_at,
                        )
                    )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return runs

    async def advance_source_sync_schedule(
        self,
        source_id: str,
        *,
        expected_next_run_at: str,
        now: datetime | None = None,
    ) -> bool:
        claim_time = now or datetime.now(timezone.utc)
        async with self._write_lock:
            async with self.db.execute(
                "SELECT sync_schedule_interval_minutes FROM sources WHERE id = ?",
                (source_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return False
            interval_minutes = int(
                row["sync_schedule_interval_minutes"] or SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES
            )
            next_at = claim_time + timedelta(minutes=interval_minutes)
            updated_at = _now_iso()
            cursor = await self.db.execute(
                """UPDATE sources SET
                   sync_schedule_next_at = ?,
                   sync_schedule_updated_at = ?
                   WHERE id = ?
                     AND status = 'active'
                     AND sync_schedule_enabled = 1
                     AND sync_schedule_next_at = ?""",
                (
                    next_at.isoformat(),
                    updated_at,
                    source_id,
                    expected_next_run_at,
                ),
            )
            await self.db.commit()
            return bool(cursor.rowcount)

    async def is_source_enabled_for_user(self, source_id: str, user_id: str) -> bool:
        async with self.db.execute(
            "SELECT enabled FROM source_subscriptions WHERE source_id = ? AND user_id = ?",
            (source_id, user_id),
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                return True
            return bool(row["enabled"])

    async def set_source_subscription(self, source_id: str, user_id: str, enabled: bool) -> None:
        async with self._write_lock:
            await self.db.execute(
                """INSERT INTO source_subscriptions
                   (source_id, user_id, enabled, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(source_id, user_id) DO UPDATE SET
                   enabled=excluded.enabled,
                   updated_at=excluded.updated_at""",
                (source_id, user_id, int(enabled), _now_iso()),
            )
            await self.db.commit()

    async def is_source_pinned_for_user(self, source_id: str, user_id: str) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM source_list_pins WHERE source_id = ? AND user_id = ?",
            (source_id, user_id),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def set_source_pinned_for_user(self, source_id: str, user_id: str, pinned: bool) -> None:
        async with self._write_lock:
            if pinned:
                await self.db.execute(
                    """INSERT INTO source_list_pins (source_id, user_id, pinned_at)
                       VALUES (?, ?, ?)
                       ON CONFLICT(source_id, user_id) DO NOTHING""",
                    (source_id, user_id, _now_iso()),
                )
            else:
                await self.db.execute(
                    "DELETE FROM source_list_pins WHERE source_id = ? AND user_id = ?",
                    (source_id, user_id),
                )
            await self.db.commit()

    async def get_source_list_sort_mode(self, user_id: str) -> SourceListSortMode:
        async with self.db.execute(
            "SELECT sort_mode FROM source_list_preferences WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return SOURCE_LIST_DEFAULT_SORT_MODE
        return validate_source_list_sort_mode(str(row["sort_mode"]))

    async def set_source_list_sort_mode(self, user_id: str, sort_mode: SourceListSortMode) -> None:
        normalized = validate_source_list_sort_mode(sort_mode)
        async with self._write_lock:
            await self.db.execute(
                """INSERT INTO source_list_preferences (user_id, sort_mode, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                   sort_mode=excluded.sort_mode,
                   updated_at=excluded.updated_at""",
                (user_id, normalized, _now_iso()),
            )
            await self.db.commit()

    async def list_disabled_source_ids_for_user(self, user_id: str) -> list[str]:
        results: list[str] = []
        async with self.db.execute(
            "SELECT source_id FROM source_subscriptions WHERE user_id = ? AND enabled = 0",
            (user_id,),
        ) as cursor:
            async for row in cursor:
                results.append(str(row["source_id"]))
        return results

    async def list_source_projects(
        self,
        source_id: str,
        *,
        include_private: bool = False,
        owner_user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """The projects the Documents ``source_id`` holds name, with their Documents and the items they support.

        Each item count comes from the participants and shows private items
        only to their owner, when ``include_private`` is set.
        """

        projects: list[dict[str, Any]] = []
        async with self.db.execute(
            """
            SELECT
                COALESCE(NULLIF(TRIM(d.space_or_project), ''), 'Unspecified') AS project,
                COUNT(DISTINCT d.doc_id) AS document_count,
                MAX(d.last_modified) AS last_observed_at
            FROM documents d
            JOIN (
                SELECT DISTINCT document_id FROM source_unit_document_lineage_history
                 WHERE source_id = ? AND is_current = 1
            ) held ON held.document_id = d.doc_id
            GROUP BY COALESCE(NULLIF(TRIM(d.space_or_project), ''), 'Unspecified')
            ORDER BY last_observed_at DESC, project ASC
            """,
            (source_id,),
        ) as cursor:
            async for row in cursor:
                projects.append(
                    {
                        "project": str(row["project"]),
                        "document_count": int(row["document_count"]),
                        "memory_count": 0,
                        "last_observed_at": row["last_observed_at"],
                    }
                )
        owner = owner_user_id if include_private else None
        for participant in self._participants:
            counts = await participant.count_by_source_project(source_id, owner_user_id=owner)
            for project in projects:
                project["memory_count"] += int(counts.get(project["project"], 0))
        return projects

    async def list_resolved_projects_for_source(
        self,
        source_id: str,
        *,
        include_private: bool = False,
        owner_user_id: str | None = None,
    ) -> list[tuple[str, int]]:
        """The items ``source_id`` supports, per project they are filed under, most items first.

        Distinct from `list_source_projects`, which reports the raw
        `documents.space_or_project` field as observed at sync time. This
        view reads where the participants filed each item under the active
        `project_binding`.
        """

        owner = owner_user_id if include_private else None
        totals: dict[str, int] = {}
        for participant in self._participants:
            for project_key, count in await participant.count_by_resolved_project(source_id, owner_user_id=owner):
                key = project_key or UNSORTED_PROJECT_KEY
                totals[key] = totals.get(key, 0) + int(count)
        return sorted(totals.items(), key=lambda entry: (-entry[1], entry[0]))

    async def count_source_items(
        self,
        source_id: str,
        *,
        include_private: bool = False,
        owner_user_id: str | None = None,
    ) -> int:
        """How many search-visible items the participants derived from ``source_id``."""

        owner = owner_user_id if include_private else None
        total = 0
        for participant in self._participants:
            total += await participant.count_by_source(source_id, owner_user_id=owner)
        return total

    async def count_project_items(self, *, scope: AccessScope) -> dict[str, int]:
        """How many items ``scope`` sees, per project, over every participant."""

        totals: dict[str, int] = {}
        for participant in self._participants:
            for project_key, count in (await participant.count_by_project(scope=scope)).items():
                totals[project_key] = totals.get(project_key, 0) + int(count)
        return totals

    async def reconcile_source_access(
        self,
        *,
        operation_id: str,
        source_id: str,
        target_policy: str,
        source_owner_user_id: str,
    ) -> list[str]:
        """Bring one Source's passages and the participants' rows to ``target_policy`` in one transaction.

        Returns the items the participants changed, and records their number
        as the access change's total.
        """
        from apive.sources.access import SourceAccessPolicy

        target = SourceAccessPolicy(target_policy)
        target_owner = source_owner_user_id if target is SourceAccessPolicy.PRIVATE else None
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
                changed: list[str] = []
                for participant in self._participants:
                    changed.extend(
                        await participant.source_access_changing(
                            operation_id,
                            source_id=source_id,
                            reverting=reverting,
                            visibility=target.value,
                            owner_user_id=target_owner,
                        )
                    )
                await passage_rows.set_source_access(self.db, source_id, target.value, target_owner, _now_iso())
                unique_ids = list(dict.fromkeys(changed))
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

