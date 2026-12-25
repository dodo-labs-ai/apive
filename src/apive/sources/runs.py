"""Starting a run of a Source, wherever the Source is collected.

A Source is collected where its execution says (ADR 0058):

- a server Source by a sync run the server's worker executes;
- a device Source by a ``document_acquisition`` job on its execution device,
  whose acquisition the server's run then processes;
- a Source on its type's local-agent path, such as Teams, by that type's
  collection job on a device of its execution owner, whose collection attempt
  the server's run then processes.

:class:`SourceRuns` is the one place that decides which for a request to
start a new sync or reprocess of a Source: a person's, and the release's retry
of the work an earlier release failed. A schedule builds the same job from the
same payload builders and under the same coalescing rule; the self-hosted
scheduler does so in the transaction that advances the schedule
(``Database.enqueue_due_local_agent_jobs``). Whoever asks says what
to run; :class:`SourceRuns` decides where it runs. The server's run of a
Source collected on a device is admitted when the device hands over what it
collected, bound to that collection (:meth:`SyncService.enqueue_source` and
:meth:`SyncService.enqueue_reprocess` with ``input_snapshot_id``), never here.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from apive.local_agent.source_contract import (
    DOCUMENT_ACQUISITION_OPERATION,
    execution_owner_user_id,
    local_agent_sync_job_payload,
    source_collection_operation,
    source_runs_on_device,
)
from apive.pipeline.collection_family import ConversationFamily, collection_family_class
from apive.pipeline.device_acquisition import document_acquisition_job_payload
from apive.release import current_release
from apive.runtime import (
    GenerationModelUnavailable,
    SourceNotActiveError,
    SourcePausedError,
    SourceSyncBoundaryError,
    SourceSyncUnsupportedError,
    SyncService,
)
from apive.sources.activity import SourceActivityConflict, SourceSyncRunActive
from apive.sources.item_failures import REMOVAL_STAGE

if TYPE_CHECKING:
    from apive.local_agent.job_store import LocalAgentJobStore
    from apive.models import SourceSyncRun
    from apive.storage.document_store import DocumentStore

__all__ = [
    "RELEASE_RECOVERY_TRIGGER",
    "CollectionJobQueued",
    "CollectionTarget",
    "ServerRunQueued",
    "SourceCollectionUnavailable",
    "SourceRunReceipt",
    "SourceRuns",
]

logger = logging.getLogger(__name__)

RELEASE_RECOVERY_TRIGGER = "release_recovery"
"""The trigger of a run or job a new release starts to retry the failed Documents an earlier release recorded."""

EXECUTION_OWNER_REQUIRED = "local_agent_sync_execution_owner_required"
EXECUTION_DEVICE_REQUIRED = "execution_device_required"


class SourceCollectionUnavailable(ValueError):
    """The Source is collected on a device, but no device can take its job; ``code`` names what is missing."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class CollectionTarget:
    """Where a Source is collected on a device: the job's operation, its execution owner, and the device if fixed.

    A device Source's ``document_acquisition`` job names its execution
    device; any device of the owner takes a job of a type's local-agent path.
    """

    operation: str
    owner: str
    device_id: str | None


@dataclass(frozen=True, slots=True)
class ServerRunQueued:
    """The server's run of the Source, queued or coalesced into its active run."""

    run: SourceSyncRun


@dataclass(frozen=True, slots=True)
class CollectionJobQueued:
    """The job that collects the Source on a device; ``created`` is false when it coalesced into an open job."""

    job_id: str
    created: bool


SourceRunReceipt = ServerRunQueued | CollectionJobQueued


def collection_target(source: Mapping[str, Any]) -> CollectionTarget | None:
    """Where the Source is collected on a device, or ``None`` when the server collects it.

    Raises :class:`SourceCollectionUnavailable` for a Source collected on a
    device that no device can take a job of yet: one without an execution
    owner, or a device Source without an execution device.
    """

    operation = source_collection_operation(source)
    if operation is None:
        return None
    owner = execution_owner_user_id(source)
    if owner is None:
        raise SourceCollectionUnavailable(EXECUTION_OWNER_REQUIRED)
    if operation != DOCUMENT_ACQUISITION_OPERATION:
        return CollectionTarget(operation, owner, None)
    if not source.get("execution_device_id"):
        raise SourceCollectionUnavailable(EXECUTION_DEVICE_REQUIRED)
    return CollectionTarget(operation, owner, str(source["execution_device_id"]))


class SourceRuns:
    """Starts the runs of one workspace's Sources, each where the Source is collected.

    ``sync_service`` admits the server's runs, ``jobs`` keeps the devices'
    jobs, and ``document_store`` holds what a device run's job payload reads.
    """

    def __init__(
        self,
        sync_service: SyncService,
        *,
        jobs: LocalAgentJobStore,
        document_store: DocumentStore,
    ) -> None:
        self.sync_service = sync_service
        self.db = sync_service.db
        self.workspace_id = sync_service.workspace_id
        self.jobs = jobs
        self.document_store = document_store

    async def sync(
        self,
        source: Mapping[str, Any],
        *,
        requested_by: str | None,
        trigger: str = "manual",
        force_full_sync: bool = False,
        dry_run: bool = False,
        retry_job_id: str | None = None,
    ) -> SourceRunReceipt:
        """Sync the Source where it is collected.

        ``requested_by`` is the person who asked, whose sync retries every
        failed Document of the Source; ``None`` is the server's own sync,
        which retries the failed Documents its rule retries
        (:class:`~apive.sources.item_failures.FailedItemRetry`). ``trigger``
        names why the server runs it. ``dry_run`` asks a collection job to
        report what its attempt would change, and ``retry_job_id`` names the
        queued job a person retries now. Where the runtime provider's
        derivation needs a generation model, a job is refused while none can be
        called, unless it is a dry run, since its run would keep nothing it
        collects.
        """

        source = await self.sync_service.ensure_source_can_sync(str(source["id"]))
        if dry_run and collection_family_class(str(source["type"])) is not ConversationFamily:
            raise ValueError("dry_run_requires_a_new_conversation_collection")
        target = collection_target(source)
        if target is None:
            if dry_run or retry_job_id is not None:
                raise ValueError("a server run of a Source is neither a dry run nor a job retry")
            run = await self.sync_service.enqueue_source(
                str(source["id"]), trigger=trigger, force_full_sync=force_full_sync
            )
            return ServerRunQueued(run)
        await self.sync_service.check_ingestion_allowed()
        request = {
            "force_full_sync": force_full_sync,
            **({"retry_failed_items": True} if requested_by is not None else {}),
            **({"dry_run": True} if dry_run else {}),
        }
        if target.operation == DOCUMENT_ACQUISITION_OPERATION:
            payload = await document_acquisition_job_payload(self.db, self.document_store, source, request)
        else:
            payload = await local_agent_sync_job_payload(self.db, source, request)
        return await self._enqueue_job(
            source, target, payload, requested_by=requested_by, trigger=trigger, retry_job_id=retry_job_id
        )

    async def reprocess(
        self,
        source: Mapping[str, Any],
        document_ids: Collection[str],
        *,
        requested_by: str | None,
    ) -> SourceRunReceipt:
        """Reprocess the Source Units of these Documents with the current adapter and compiler.

        The server reprocesses a Source whose provider it reaches or whose
        stored input it holds. A device Source's provider is reached only by
        its device, so its reprocess is a ``document_acquisition`` job that
        acquires just these Documents, and its run is the reprocess. As on
        the server, it is refused while another run or job of the Source is
        open (:class:`~apive.sources.activity.SourceActivityConflict`).
        ``requested_by`` is the person who asked, or ``None`` for the server.
        """

        source_id = str(source["id"])
        if not source_runs_on_device(source):
            return ServerRunQueued(await self.sync_service.enqueue_reprocess(source_id, tuple(document_ids)))
        await self.sync_service.check_ingestion_allowed()
        source = await self.sync_service.require_reprocessable(source_id, document_ids)
        # A device Source is collected by ``document_acquisition``.
        target = collection_target(source)
        assert target is not None
        # The server's reprocess, which the job hands over to, is refused again
        # while a run is open (:meth:`SyncService.enqueue_reprocess`); this
        # check only spares the device a job whose run could not start.
        latest = await self.db.get_latest_source_sync_run(source_id=source_id, workspace_id=self.workspace_id)
        if latest is not None and latest.status in {"pending", "running"}:
            raise SourceSyncRunActive(f"Source {source_id} has an active sync run: {latest.run_id}", run_id=latest.run_id)
        payload = await document_acquisition_job_payload(
            self.db, self.document_store, source, reprocess_document_ids=document_ids
        )
        return await self._enqueue_job(source, target, payload, requested_by=requested_by, trigger="reprocess")

    async def retry_failures_of_earlier_releases(self) -> int:
        """Retry once, with this release, each failed Document another release recorded; return the Sources started.

        Each such Document is retried without waiting for a scheduled sync,
        so a Source without a schedule recovers too. The Source's collection
        family says how (:attr:`~apive.pipeline.collection_family.CollectionFamily.reads_failed_documents_alone`):
        a family whose run reads a failed Document alone reprocesses just
        those Documents, once the Source has a sync cursor for the reprocess
        to keep; otherwise the Source syncs, and its run retries every failed
        Document of an earlier release. Either starts where the Source is
        collected, so a device Source's retry waits for its device.

        A reprocess waits for an open scope transition, and a transition run
        retries no failed Document, so a Source with one keeps its rows for the
        first sync after the transition completes. A Source that is paused,
        inactive, cannot sync or has no device to take its job keeps its rows
        too. So does one with a run or job already
        open: an open sync retries every failed Document of an earlier
        release, and after an open reprocess of other Documents the next sync
        does.
        """

        release = current_release()
        failed_by_source: dict[str, list[str]] = {}
        for failure in await self.db.list_source_item_failures():
            if failure.recorded_by_another_release(release) and failure.stage != REMOVAL_STAGE:
                failed_by_source.setdefault(failure.source_id, []).append(failure.document_id)
        if failed_by_source and not await self.sync_service.sync_model_available():
            logger.info(
                "Release %s queued no retry for the failed Documents of %d Source(s): no generation model their derivation needs can be called",
                release,
                len(failed_by_source),
            )
            return 0
        started = 0
        for source_id, document_ids in sorted(failed_by_source.items()):
            try:
                source = await self.sync_service.ensure_source_can_sync(source_id)
                if collection_family_class(str(source["type"])).reads_failed_documents_alone and (
                    await self.sync_service.has_sync_cursor(source_id)
                ):
                    if await self.db.get_open_projection_scope_transition(source_id) is not None:
                        logger.info(
                            "Release %s leaves %d failed Document(s) of %s to the first sync after its scope "
                            "transition",
                            release,
                            len(document_ids),
                            source_id,
                        )
                        continue
                    await self.reprocess(source, document_ids, requested_by=None)
                else:
                    await self.sync(source, requested_by=None, trigger=RELEASE_RECOVERY_TRIGGER)
            except SourceActivityConflict:
                logger.info(
                    "Release %s leaves %d failed Document(s) of %s to its open run or job",
                    release,
                    len(document_ids),
                    source_id,
                )
                continue
            except (
                ValueError,
                SourcePausedError,
                SourceNotActiveError,
                SourceSyncBoundaryError,
                SourceSyncUnsupportedError,
                GenerationModelUnavailable,
            ) as exc:
                logger.info("Release %s cannot retry the failed Documents of %s yet: %s", release, source_id, exc)
                continue
            started += 1
            logger.info(
                "Release %s queued a retry of %d failed Document(s) of %s recorded by another release",
                release,
                len(document_ids),
                source_id,
            )
        return started

    async def _enqueue_job(
        self,
        source: Mapping[str, Any],
        target: CollectionTarget,
        payload: Mapping[str, Any],
        *,
        requested_by: str | None,
        trigger: str,
        retry_job_id: str | None = None,
    ) -> CollectionJobQueued:
        if not payload.get("dry_run"):
            await self.sync_service.require_sync_model()
        job_id, created = await self.jobs.enqueue_local_agent_job(
            job_id=f"laj-{uuid.uuid4().hex}",
            workspace_id=self.workspace_id,
            source_id=str(source["id"]),
            source_type=str(source["type"]),
            operation=target.operation,
            payload=payload,
            created_by_user_id=requested_by or target.owner,
            execution_owner_user_id=target.owner,
            device_id=target.device_id,
            # A person's request is leased at once, past any retry delay.
            trigger="manual" if requested_by is not None else trigger,
            retry_job_id=retry_job_id,
        )
        return CollectionJobQueued(job_id, created)
