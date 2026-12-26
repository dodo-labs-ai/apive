"""Scheduled sync integration."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from apive.genes import source_type_supports_sync
from apive.pipeline.device_acquisition import document_acquisition_job_payload
from apive.runtime import SyncService
from apive.storage.resources import ResourceGuardBlocked
from apive.storage.document_store import DocumentStore, LocalDocumentStore
from apive.storage.source_cleanup import SourceArtifactCleanupService

if TYPE_CHECKING:
    from apive.storage.database import Database

logger = logging.getLogger(__name__)

SOURCE_SCHEDULE_SCAN_JOB_ID = "apive-source-schedule-scan"
AGENT_RUNTIME_RETENTION_JOB_ID = "apive-agent-runtime-retention"
ARTIFACT_CLEANUP_JOB_ID = "apive-artifact-cleanup"
# Tasks processed per run; the Cloud workspace worker uses the same batch.
ARTIFACT_CLEANUP_BATCH_SIZE = 100


class SyncScheduler:
    """Owns the APScheduler jobs for due source syncs and workspace maintenance."""

    def __init__(
        self,
        db: "Database",
        sync_service: SyncService,
        *,
        document_store: DocumentStore | None = None,
    ) -> None:
        self.db = db
        self.sync_service = sync_service
        self.document_store = document_store or LocalDocumentStore(sync_service.config.storage.docs_path)
        self.scheduler = AsyncIOScheduler()
        self._running_jobs: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        self.scheduler.start()
        self._ensure_source_schedule_scan_job()
        self._ensure_agent_runtime_retention_job()
        self._ensure_artifact_cleanup_job()

    def _ensure_source_schedule_scan_job(self) -> None:
        if self.scheduler.get_job(SOURCE_SCHEDULE_SCAN_JOB_ID):
            return
        self.scheduler.add_job(
            self._run_tracked,
            trigger=CronTrigger(minute="*", timezone="UTC"),
            id=SOURCE_SCHEDULE_SCAN_JOB_ID,
            args=(self._sync_due_sources,),
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )

    def _ensure_agent_runtime_retention_job(self) -> None:
        if self.scheduler.get_job(AGENT_RUNTIME_RETENTION_JOB_ID):
            return
        self.scheduler.add_job(
            self._run_tracked,
            trigger=CronTrigger(hour=1, minute=0, timezone="UTC"),
            id=AGENT_RUNTIME_RETENTION_JOB_ID,
            args=(self._purge_agent_runtime_events,),
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )

    def _ensure_artifact_cleanup_job(self) -> None:
        if self.scheduler.get_job(ARTIFACT_CLEANUP_JOB_ID):
            return
        self.scheduler.add_job(
            self._run_tracked,
            trigger=CronTrigger(minute="*", timezone="UTC"),
            id=ARTIFACT_CLEANUP_JOB_ID,
            args=(self._clean_up_released_artifacts,),
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )

    async def _run_tracked(self, operation: Callable[[], Awaitable[Any]]) -> Any:
        task = asyncio.current_task()
        assert task is not None
        self._running_jobs.add(task)
        try:
            return await operation()
        finally:
            self._running_jobs.discard(task)

    async def _sync_due_sources(self) -> None:
        # A due Source stays due while its derivation lacks the generation model it needs, and
        # its run starts with the first scan after one can.
        try:
            await self.sync_service.check_ingestion_allowed()
        except ResourceGuardBlocked as exc:
            logger.warning("Scheduled sync paused: %s", exc, extra={"code": exc.code, "reasons": exc.reasons})
            return
        if not await self.sync_service.sync_model_available():
            return
        try:
            await self.db.enqueue_due_local_agent_jobs(
                device_acquisition_payload=lambda source: document_acquisition_job_payload(
                    self.db, self.document_store, source
                ),
                limit=50,
                workspace_id=self.sync_service.workspace_id,
            )
        except Exception:
            logger.exception("Scheduled local-agent job scan failed")
        try:
            unsupported_source_ids = {
                str(source.get("id") or "")
                for source in await self.db.list_sources()
                if source.get("id")
                and not source_type_supports_sync(str(source.get("type") or ""))
            }
            await self.db.enqueue_due_source_sync_runs(
                limit=50,
                workspace_id=self.sync_service.workspace_id,
                exclude_source_ids=unsupported_source_ids,
            )
        except Exception:
            logger.exception("Scheduled server source sync scan failed")

    async def _clean_up_released_artifacts(self) -> None:
        try:
            cleaned = await SourceArtifactCleanupService(self.db, self.document_store).run_pending(
                limit=ARTIFACT_CLEANUP_BATCH_SIZE,
            )
        except Exception:
            logger.exception("Released artifact cleanup failed")
            return
        if cleaned:
            logger.info("Completed %d artifact cleanup tasks", cleaned)

    async def _purge_agent_runtime_events(self) -> None:
        policy = self.sync_service.config.agent_evaluation
        cutoff = datetime.now(timezone.utc) - timedelta(
            days=policy.runtime_event_retention_days
        )
        purged = await self.db.purge_agent_runtime_events(
            occurred_before=cutoff,
            limit=policy.runtime_event_purge_batch_size,
        )
        if purged:
            logger.info("Purged %d expired agent runtime events", purged)

    async def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.pause()
            # A job may already have been submitted to AsyncIOExecutor but not
            # entered _run_tracked yet. Give submitted coroutines one turn to
            # register before waiting for the stable active set.
            await asyncio.sleep(0)
            while self._running_jobs:
                await asyncio.gather(*tuple(self._running_jobs), return_exceptions=True)
            self.scheduler.shutdown(wait=False)
            # AsyncIOScheduler.shutdown() posts its state transition onto the
            # event loop rather than awaiting it.
            await asyncio.sleep(0)
