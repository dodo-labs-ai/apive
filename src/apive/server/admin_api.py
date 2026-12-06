"""Admin REST API for Apive.

FastAPI application providing management endpoints for memories, entities,
sources/genes, schedule, model settings, and system health/stats.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import copy
from dataclasses import asdict, dataclass, is_dataclass
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Awaitable, Callable, Literal, cast
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, BackgroundTasks, Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.routing import APIRoute
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse

from apive.api_target import CAPABILITY_PATH, Edition, capability_document
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import models_json_schema

from apive.config import DEFAULT_SEARCH_TOP_K, AppConfig
from apive.auth import browser_session
from apive.auth.jira_auth import (
    JiraAuthSessionError,
    JiraAuthSessionService,
    JIRA_PRINCIPAL_CHANGED_CODE,
    JiraPrincipalChangedError,
    canonical_jira_origin,
)
from apive.evals.agent_evaluation import (
    AgentAssessmentAnnotatorKind,
    AgentAssessmentConfidence,
    AgentAssessmentLabel,
    AgentAssessmentStatus,
    AgentIssueLabel,
    OnlineEvaluationCoveragePolicy,
    SourceEvaluationStatus,
)
from apive.evals.source_snapshots import (
    SNAPSHOT_CONFIG_FIELD,
    complete_snapshot_config,
    snapshot_reference,
    snapshot_set_dir,
)
from apive.conversations.collections import ArtifactLink, CollectedBody, StoredCollections
from apive.conversations.intake import AgentUpgradeRequired, CollectionIntake, CollectionRejected
from apive.conversations.manifest import LOCAL_AGENT_UPGRADE_REQUIRED, ManifestFormatError, request_to_payload
from apive.conversations.reader import SourceProjectionUnitReader
from apive.conversations.records import MessageIdentity, canonical_record_json
from apive.conversations.report import plan_report
from apive.source_artifact_inputs import retain_artifact_input
from apive.genes import (
    GENE_REGISTRY,
    DocumentGene,
    create_gene,
    list_available_genes,
    source_lists_scope,
    source_rediscovers_documents,
    source_type_supports_sync,
)
from apive.genes.conversation_gene import CollectionAttempt, ConversationGene
from apive.genes.family import CollectionFamilyKind
from apive.genes.atlassian_auth import release_atlassian_request_limiter
from apive.genes.base import SourceConfigurationError
from apive.genes.documentation_site import check_site
from apive.genes.github_repo_gene import GitHubRepoGene
from apive.genes.jira_gene import JIRA_AUTH_MODE_COOKIE, jira_auth_mode
from apive.genes.toolkit.config import (
    FieldIssue,
    SourceConfigInvalid,
    require_https_base_url,
    validate_tls_ca_bundle,
)
from apive.genes.toolkit.github_api import BROWSE_TREE_REQUEST_BUDGET, GitHubTreeBudgetExceeded
from apive.github_repo_utils import github_extension_allowed, github_include_extensions
from apive.storage.memory_records.audit import AuditContext
from apive.storage.memory_records.memory_relation import (
    MemoryRelationLabel,
)
from apive.memory.relation_discovery import (
    rerun_relation_discovery_failed_by_another_release,
)
from apive.storage.memory_records.lifecycle import normalize_memory_status
from apive.memory.review_presentation import (
    present_lifecycle_review,
)
from apive.model_settings import ModelSettings
from apive.llm.embedding import EmbeddingIndexMismatch
from apive.vector_index_errors import (
    REINDEX_IN_PROGRESS,
    REINDEX_IN_PROGRESS_MESSAGE,
    NoVectorIndex,
    ReindexInProgress,
    is_reindex_refusal,
)
from apive.memory.store import MemoryStore
from apive.models import (
    AbsenceCheckSkippedReason,
    ConfigCondition,
    ConfigGroupPurpose,
    ConfigFieldType,
    Memory,
    MemoryRelationContext,
    MemorySourceRef,
    MemoryStatus,
    MemoryType,
    Project,
    RESERVED_PROJECT_KEYS,
    SourceUnitInput,
    SourceExecutionKind,
    UNSORTED_PROJECT_KEY,
    comparison_string,
)
from apive.sync_progress import (
    SyncProgressPhase,
    SyncProgressUnit,
)
from apive.source_artifacts import (
    MAX_SOURCE_ARTIFACT_STORAGE_BYTES,
    SOURCE_ARTIFACT_SPOOL_MEMORY_BYTES,
    SUPPORTED_SOURCE_ARTIFACT_MEDIA_TYPES,
    normalize_source_artifact_media_type,
    parse_source_artifact_content_length,
)
from apive.provenance import (
    DocumentArtifactStore,
    document_resource_path,
    list_stored_input_artifacts,
    select_stored_input_artifact,
    source_unit_resource_path,
)
from apive.release import installed_version
from apive.retrieval.contracts import MemoryQuery
from apive.retrieval.hits import PassageHit, SearchHit
from apive.storage.filters import MemorySourceFilter, MemoryTimeRange
from apive.retrieval.intents import RankedRetrievalIntent
from apive.runtime import (
    DefaultRuntimeProvider,
    GenerationModelUnavailable,
    LOCAL_AGENT_TRIGGER,
    RuntimeHealthComponent,
    RuntimeProvider,
    SourceNotActiveError,
    SourceSyncBoundaryError,
    SourceSyncWorker,
    SourceSyncUnsupportedError,
    SyncService,
    SourcePausedError,
)
from apive.pipeline.collection_family import collection_family
from apive.pipeline.source_projection_adapters import DEFAULT_SOURCE_PROJECTION_ADAPTER
from apive.pipeline.package_migration import AWAITS_PACKAGE_MIGRATION, awaits_package_migration
from apive.pipeline.stored_document import reprocess_preview
from apive.pipeline.device_acquisition import (
    AcquisitionNotReady,
    acquisition_requests,
    held_acquired_bodies,
    ready_acquisition,
    retain_acquired_body,
    retain_acquired_input,
    stored_extras,
)
from apive.scheduler import SyncScheduler
from apive.server.model_settings_api import (
    ModelHealthResponse,
    build_model_settings_router,
    listed_native_schema,
    model_health_response,
)
from apive.source_secrets import (
    decrypt_source_config_for_runtime,
    SecretConfigurationError,
    prepare_source_config_for_storage,
    redact_source_config,
    source_secret_fields,
)
from apive.source_projection import (
    ProjectionScopeTransition,
    ProjectionScopeTransitionStale,
)
from apive.source_projection_config import (
    canonical_scope_transition,
    excluded_scope_config,
    projection_scope_transition_id,
    source_access_context,
)
from apive.source_types import (
    SOURCE_EXECUTOR_DEVICE,
    SOURCE_EXECUTOR_SERVER,
    LocalAgentCollection,
    SourceConfigPolicy,
    source_type_descriptor,
)
from apive.source_types.form import check_config, effective_value
from apive.source_activity import (
    SourceAcquisitionLeased,
    SourceActivityConflict,
    SourceActivityKind,
    SourceSyncRunActive,
)
from apive.source_runs import (
    EXECUTION_DEVICE_REQUIRED,
    CollectionJobQueued,
    ServerRunQueued,
    SourceCollectionUnavailable,
    SourceRunReceipt,
    SourceRuns,
    collection_target,
)
from apive.storage.document_store import LocalDocumentStore
from apive.storage.recovery_points import RecoveryPoints, UpgradeError
from apive.storage.source_cleanup import SourceArtifactCleanupService
from apive.server.extensions import AdminRouterDeps, AdminRouterFactory
from apive.server.passage_api import PassageCardDetail, build_passage_router, passage_card_detail
from apive.server.memory_admin_service import (
    count_project_memories,
    pick_origin_source_type,
)
from apive.server.source_admin_service import (
    ScopeChangeRemoval,
    can_manage_source,
    can_manage_workspace,
    image_documents_by_source,
    list_source_admin_rows,
    normalize_workspace_role,
    scope_change_removes,
)
from apive.source_access import source_is_discoverable
from apive.source_access_transition import (
    SourceAccessTransitionError,
    SourceAccessTransitionService,
)
from apive.local_agent.readiness import (
    DeviceState,
    SourceConnectionReason,
    SourceConnectionState,
    connection_status_from_browser_session,
    device_source_readiness,
)
from apive.local_agent.documentation_site_check import DOCUMENTATION_SITE_CHECK_OPERATION
from apive.local_agent.setup_results import SETUP_RESULT_MODELS
from apive.local_agent.document_acquisition import (
    ACQUIRED_BODY_REQUIRED,
    DOCUMENT_ACQUISITION_OPERATION,
    AcquiredInputPackage,
    AcquiredListing,
    AcquisitionAnswers,
    AcquisitionManifest,
    AcquisitionManifestTooLarge,
    acquisition_job_config,
)
from apive.local_agent.device_manifest import (
    DEVICE_MANIFEST_MAX_ITEMS,
    validate_excluded_listings_for_job,
)
from apive.local_agent.credential_check import (
    CREDENTIAL_CHECK_OPERATION,
    credential_check_job_payload,
    signs_in_with_browser_session,
    token_site,
)
from apive.local_agent.sealed_entry import (
    CREDENTIAL_KEY_EXPIRED,
    CREDENTIAL_KEY_OPERATION,
    CREDENTIAL_STORE_OPERATION,
    ENTRY_SCOPES,
    SCOPE_SITE,
    SEALED_ENTRY_KEY_SECONDS,
)
from apive.local_agent.executor_change import move_source_executor
from apive.local_agent.broker import OneWorkspace
from apive.local_agent.job_store import LocalAgentJobStore
from apive.server.local_agent_host_api import (
    LocalAgentJobResponse,
    LocalAgentJobStatus,
    build_local_agent_host_router,
    shape_local_agent_job,
)
from apive.server.principal import resolve_request_principal
from apive.local_agent.device_report import (
    DEVICE_ID_MAX_CHARS,
    LocalAgentDevice,
    declared_acquisition_contracts,
)
from apive.local_agent.source_contract import (
    ACQUISITION_CONTRACT_CHANGED,
    LOCAL_AGENT_EXCLUDED_SCOPES_PAYLOAD_FIELD,
    LOCAL_AGENT_SYNC_OPERATIONS,
    REPROCESS_PAYLOAD_FIELD,
    LocalAgentLease,
    execution_owner_user_id,
    is_local_agent_backed_source,
    local_agent_collection_attempt_id,
    local_agent_source_config_revision,
    local_agent_sync_operation,
    local_agent_sync_snapshot_id,
    source_executor,
    source_collection_operation,
    source_runs_on_device,
)
from apive.storage.adapters.protocols import RelationalStore
from apive.storage.admin_source import (
    SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES,
    SOURCE_SYNC_SCHEDULE_MAX_INTERVAL_MINUTES,
    SOURCE_SYNC_SCHEDULE_MIN_INTERVAL_MINUTES,
    SourceListSortMode,
)
from apive.storage.database import Database

logger = logging.getLogger(__name__)

# How long to wait before trying again to empty a write-ahead log a reader holds.
_KEY_ERASURE_RETRY_S = 30.0
# How long a search engine whose embedding model is not the vector index's is
# kept before it is built again for the model then in use.
_SEARCH_ENGINE_REBUILD_S = 30.0


async def _run_source_access_background(
    operation_id: str,
    action: Callable[[str], Awaitable[dict[str, Any]]],
) -> None:
    """Run a durable access command without leaking its recorded failure to ASGI."""

    try:
        await action(operation_id)
    except Exception:
        logger.exception("Background Source access operation failed: %s", operation_id)


SELF_HOSTED_WORKSPACE_ID = "local"
"""The durable run namespace of a self-hosted server, which serves one workspace."""
SOURCE_ACTIVE_STATUS = "active"
SOURCE_PAUSED_STATUS = "paused"
DEVICE_PREVIEW_UNAVAILABLE = "device_preview_unavailable"
LOCAL_AGENT_SETUP_OPERATION_SOURCE_TYPES = {
    DOCUMENTATION_SITE_CHECK_OPERATION: "documentation_website",
    "local_markdown_pick_root": "local_markdown",
    "teams_auth": "teams",
    "teams_auth_check": "teams",
    "teams_browse": "teams",
}
# Source lifecycle is deliberately closed for now. A paused source keeps its
# configuration and existing memories but cannot accept new sync work.
SOURCE_STATUSES = {SOURCE_ACTIVE_STATUS, SOURCE_PAUSED_STATUS}
# What admin reads show unless the caller asks for another lifecycle status.
ACTIVE_MEMORY_STATUSES = (MemoryStatus.ACTIVE.value,)
"""The most Reviews one page of the Review queue returns."""
INCLUDE_PRIVATE_DESCRIPTION = (
    "Include the caller's own private Memories. Other users' private Memories are never returned."
)
"""What ``include_private`` means on every Memory read that accepts it."""


def _workspace_default_scope(
    request: Request,
    *,
    include_private: bool,
    allowed_statuses: tuple[str, ...] = ACTIVE_MEMORY_STATUSES,
):
    """Build the workspace-default scope of an admin-API HTTP Memory read.

    The caller's identity is server-derived (``resolve_principal(request)``);
    active Memories are read unless the caller names other statuses; the
    caller's own private rows surface when ``include_private`` is set, and
    other users' private rows never do. Per-id
    and list readers do not receive a request-time `scope_mode`, so the scope
    mode is fixed at ``project-first``: cross-project rows stay visible and
    the ranker handles the affinity weighting.
    """
    from apive.storage.adapters.context import MemoryScope

    return MemoryScope(
        user_id=resolve_request_principal(request),
        include_private=include_private,
        allowed_statuses=allowed_statuses,
        active_project=None,
        scope_mode="project-first",
    )


def _inline_content_disposition(filename: str) -> str:
    """Return an RFC 8187 filename header with an ASCII-safe fallback."""

    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    basename = "".join(
        character for character in basename if character not in {"\r", "\n", "\x7f"} and ord(character) >= 0x20
    )
    if not basename:
        basename = "artifact"
    suffix = Path(basename).suffix
    stem = basename[: -len(suffix)] if suffix else basename
    ascii_stem = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    ascii_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", ascii_stem).strip("_-")
    ascii_suffix = unicodedata.normalize("NFKD", suffix).encode("ascii", "ignore").decode()
    ascii_suffix = re.sub(r"[^A-Za-z0-9.]+", "", ascii_suffix)
    ascii_fallback = f"{ascii_stem or 'artifact'}{ascii_suffix}"
    encoded = quote(basename, safe="!#$&+-.^_`|~")
    return f"inline; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


def _verified_artifact_chunks(
    artifact_store: DocumentArtifactStore,
    uri: str,
    *,
    expected_size: int,
    expected_sha256: str,
):
    """Yield one stored Artifact while verifying its immutable revision."""

    digest = hashlib.sha256()
    observed_size = 0
    with artifact_store.open_artifact(uri) as body:
        while chunk := body.read(256 * 1024):
            observed_size += len(chunk)
            digest.update(chunk)
            yield chunk
    if observed_size != expected_size or digest.hexdigest() != expected_sha256:
        raise RuntimeError("Source Artifact integrity mismatch during streaming")


def resolve_request_workspace_role(request: Request) -> str:
    """Resolve the caller's workspace role through the app-scoped resolver."""
    resolver = getattr(request.app.state, "workspace_role_resolver", None)
    if resolver is None:
        from apive.server.principal import resolve_workspace_role

        resolver = resolve_workspace_role
    return normalize_workspace_role(resolver(request))


async def _run_embedded_service_workers(
    sync_worker: SourceSyncWorker,
    evaluation_worker: object | None,
    *,
    poll_seconds: float,
) -> None:
    """Prioritize source lifecycle work, then claim at most one offline run."""

    interval = max(0.1, poll_seconds)
    while True:
        source_run = await sync_worker.run_once()
        if source_run is not None:
            await sync_worker.process_bounded_maintenance_once()
            await asyncio.sleep(0)
            continue
        execution = None
        if evaluation_worker is not None:
            execution = await evaluation_worker.run_once()
        await asyncio.sleep(0 if execution is not None else interval)


def _source_management_forbidden() -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={
            "error": "source_management_forbidden",
            "message": "Only the source owner or a workspace admin can manage this source.",
        },
    )


def _require_source_management(request: Request, source: dict[str, Any]) -> None:
    _require_source_discoverability(request, source)
    if not can_manage_source(
        source,
        viewer_id=resolve_request_principal(request),
        viewer_role=resolve_request_workspace_role(request),
    ):
        raise _source_management_forbidden()


def _require_source_discoverability(request: Request, source: dict[str, Any]) -> None:
    if not source_is_discoverable(
        source,
        viewer_id=resolve_request_principal(request),
    ):
        raise HTTPException(status_code=404, detail="Source not found")


def _require_local_agent_connection_management(
    request: Request,
    source: dict[str, Any],
) -> Mapping[str, Any]:
    if not is_local_agent_backed_source(source):
        return
    requester_id = resolve_request_principal(request)
    expected_owner_id = execution_owner_user_id(source)
    if expected_owner_id == requester_id:
        return
    logger.warning(
        "Rejected local source connection update from non-owner",
        extra={
            "source_id": str(source.get("id") or ""),
            "requester_user_id": requester_id,
            "execution_owner_user_id": expected_owner_id,
        },
    )
    raise HTTPException(
        status_code=403,
        detail={
            "error": "local_agent_source_connection_owner_forbidden",
            "message": "Only the local execution owner can change this source connection.",
        },
    )


def _require_source_sync_execution(
    request: Request,
    source: dict[str, Any],
) -> None:
    _require_source_discoverability(request, source)
    if not is_local_agent_backed_source(source):
        _require_source_management(request, source)
        return
    requester_id = resolve_request_principal(request)
    expected_owner_id = execution_owner_user_id(source)
    if expected_owner_id is None:
        raise HTTPException(
            status_code=409,
            detail="local_agent_sync_execution_owner_required",
        )
    if expected_owner_id == requester_id:
        return
    logger.warning(
        "Rejected local source execution from non-owner",
        extra={
            "source_id": str(source.get("id") or ""),
            "requester_user_id": requester_id,
            "execution_owner_user_id": expected_owner_id,
        },
    )
    raise HTTPException(
        status_code=403,
        detail="local_agent_sync_execution_owner_forbidden",
    )


def _require_source_sync_support(source: Mapping[str, Any]) -> None:
    if not source_type_supports_sync(str(source.get("type") or "")):
        raise HTTPException(status_code=409, detail="source_sync_not_supported")


def _job_store(request: Request) -> LocalAgentJobStore:
    """The deployment's store of local-agent jobs and devices."""
    return request.app.state.local_agent_jobs


async def _require_current_local_agent_lease(
    request: Request,
    *,
    source: Mapping[str, Any],
    job_id: str | None,
    attempt_count: int | None,
) -> LocalAgentLease:
    """The Source's job attempt while the caller holds its lease; 409 otherwise.

    The lease's payload carries the Source's current configuration revision.
    A ``document_acquisition`` attempt is current only while the device that
    holds it is still the Source's execution device.
    """
    source_id = str(source.get("id") or "").strip()
    expected_config_revision = local_agent_source_config_revision(source)
    normalized_job_id = str(job_id or "").strip()
    if not normalized_job_id or attempt_count is None:
        raise HTTPException(status_code=409, detail="local_agent_lease_context_required")
    jobs = _job_store(request)
    lease = await jobs.current_local_agent_lease(
        job_id=normalized_job_id,
        attempt_count=int(attempt_count),
        source_id=source_id,
        lease_owner_user_id=resolve_request_principal(request),
        source_config_revision=expected_config_revision,
    )
    if lease is None:
        raise HTTPException(status_code=409, detail="local_agent_lease_not_current")
    if lease.payload.get("operation") == DOCUMENT_ACQUISITION_OPERATION:
        # The job named its device when it was queued; a Source moved since
        # then no longer runs there, and the attempt's results are not its own.
        if not source_runs_on_device(source) or source.get("execution_device_id") != lease.device_id:
            raise HTTPException(status_code=409, detail="local_agent_lease_not_current")
        await _require_current_acquisition_contract(
            jobs, source=source, lease=lease, job_id=normalized_job_id, attempt_count=int(attempt_count)
        )
    return LocalAgentLease(
        payload={**lease.payload, "source_config_revision": expected_config_revision},
        leased_at=lease.leased_at,
        device_id=lease.device_id,
        acquisition_contract=lease.acquisition_contract,
    )


async def _require_current_acquisition_contract(
    jobs: LocalAgentJobStore,
    *,
    source: Mapping[str, Any],
    lease: LocalAgentLease,
    job_id: str,
    attempt_count: int,
) -> None:
    """Refuse a device run's submission made under an acquisition contract the server no longer has.

    The server interprets only what its own contract for the type describes.
    A deploy that changed the contract during the attempt queues the job
    again without counting the attempt, so a device whose contract matches
    takes it next, and answers 409 ``acquisition_contract_changed``.
    """

    descriptor = source_type_descriptor(str(source.get("type") or ""))
    if descriptor is not None and lease.acquisition_contract == descriptor.acquisition_contract:
        return
    await jobs.requeue_local_agent_job_uncounted(job_id=job_id, attempt_count=attempt_count)
    raise HTTPException(status_code=409, detail=ACQUISITION_CONTRACT_CHANGED)


def _operation_id(route: APIRoute) -> str:
    """Name an OpenAPI operation from the route name, path and first method in sorted order.

    A route that serves several methods (GET and HEAD) gets the same id on
    every run, so the published OpenAPI document is reproducible.
    """
    operation_id = re.sub(r"\W", "_", f"{route.name}{route.path_format}")
    return f"{operation_id}_{sorted(route.methods)[0].lower()}"


def _publish_setup_result_models(app: FastAPI) -> None:
    """List each local setup job's result model in the app's OpenAPI document.

    The host job route serves every operation, so its ``result`` stays a
    free-form object and FastAPI publishes no setup model of its own. Adding
    the models of ``SETUP_RESULT_MODELS`` as components lets the admin UI
    generate one result type per setup operation from the same document.
    """
    generate = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            document = generate()
            _, definitions = models_json_schema(
                [(model, "serialization") for model in SETUP_RESULT_MODELS.values()],
                ref_template="#/components/schemas/{model}",
            )
            schemas = document.setdefault("components", {}).setdefault("schemas", {})
            for name, schema in definitions["$defs"].items():
                if schemas.setdefault(name, schema) != schema:
                    raise RuntimeError(f"setup result model {name} collides with another OpenAPI component")
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]


def _require_maintenance_operator(request: Request) -> str:
    resolver = getattr(request.app.state, "maintenance_operator_resolver", None)
    if resolver is None:
        from apive.server.principal import resolve_maintenance_operator

        resolver = resolve_maintenance_operator
    if not resolver(request):
        raise HTTPException(
            status_code=403,
            detail="maintenance_operator_authority_required",
        )
    return resolve_request_principal(request)


# ---------------------------------------------------------------------------
# Pydantic request / response models
# ---------------------------------------------------------------------------


# -- Health & Stats --


class ComponentHealth(BaseModel):
    status: str
    detail: str | None = None
    payload: dict[str, Any] | None = None


class HealthResponse(BaseModel):
    status: str
    database: ComponentHealth
    vector_store: ComponentHealth
    index_consistency: ComponentHealth | None = None
    audit_failures: ComponentHealth | None = None
    genes: dict[str, ComponentHealth] = {}
    failed_items: ComponentHealth | None = Field(
        default=None,
        description=(
            "Failed Documents across Sources, as the failure ledger records them. The payload counts "
            "failed_items and retrying_after_upgrade, the rows an earlier release recorded that this "
            "release is retrying."
        ),
    )
    models: ModelHealthResponse = Field(
        description=(
            "Whether a generation model and an embedding model are configured, and the "
            "state of each. No generation model is ready unless generation.state is 'ready'."
        ),
    )


def _runtime_component_to_response(component: RuntimeHealthComponent) -> ComponentHealth:
    return ComponentHealth(
        status=component.status,
        detail=component.detail,
        payload=component.payload,
    )


class MemoryStatEntry(BaseModel):
    key: str
    count: int


class StatsResponse(BaseModel):
    total_memories: int
    memories_by_type: list[MemoryStatEntry]
    memories_by_status: list[MemoryStatEntry]
    total_entities: int
    total_sources: int


# -- Memories --


class MemoryEvidenceDocumentDetail(BaseModel):
    doc_id: str
    title: str | None = None
    source_url: str | None = None
    content_url: str | None = None
    pdf_url: str | None = None
    source_updated_at: str | None = None


class MemoryEvidenceArtifactDetail(BaseModel):
    """The Artifact an Evidence item cites; its item holds the Observation, role and digest."""

    artifact_id: str
    parent_observation_id: str
    filename: str
    content_type: str
    size_bytes: int
    url: str


class MemoryEvidenceItemDetail(BaseModel):
    authority: Literal["revision_pinned", "application_document"]
    evidence_reference_id: str | None = None
    role: Literal["primary", "required", "context"]
    kind: Literal["text", "artifact"]
    support_contribution: bool
    observation_id: str | None = None
    observation_revision_id: str | None = None
    anchor_kind: str
    fragment_id: str | None = None
    range_start: int | None = None
    range_end: int | None = None
    excerpt: str | None = None
    raw_content_sha256: str | None = None
    text: str | None = None
    presentation_sha256: str | None = None
    text_view: dict[str, Any] | None = None
    interpretation_available: bool = True
    current: bool
    artifact: MemoryEvidenceArtifactDetail | None = None
    resource_url: str | None = None


class MemoryEvidenceGroupDetail(BaseModel):
    kind: Literal["evidence_unit", "document"]
    evidence_unit_id: str | None = None
    support_ids: list[str]
    source_id: str
    source_type: str
    source_unit_id: str | None = None
    source_unit_revision_id: str | None = None
    doc_id: str | None = None
    document: MemoryEvidenceDocumentDetail | None = None
    current: bool
    items: list[MemoryEvidenceItemDetail]
    resource_url: str | None = None


# The labels a stored relation can have; none is never stored.
RelationLabelLiteral = Literal["equivalent", "updates", "contradicts"]
# Runtime events and assessments read per online evaluation window; a window
# that reaches it reports partial counts.
ONLINE_EVALUATION_ROW_LIMIT = 1000


class MemorySourceRefDetail(BaseModel):
    source_id: str
    source_type: str
    name: str | None = None


class RelatedMemoryDetail(BaseModel):
    memory_id: str
    summary: str
    content_hash: str
    sources: list[MemorySourceRefDetail] = []
    evidence_time: str | None = None


class MemoryRelationDetail(BaseModel):
    """A current Memory Relation read from this Memory."""

    label: RelationLabelLiteral
    role: Literal["newer", "older", "peer"]
    counterpart: RelatedMemoryDetail
    decided_by: Literal["classifier", "review"]


class CrossSourceReviewLabelsRequest(BaseModel):
    """Human relabels of decided Cross-Source Conflict Reviews, by Review id."""

    model_config = ConfigDict(extra="forbid")

    label_overrides: dict[str, MemoryRelationLabel] = Field(default_factory=dict)


class RelationGroupLabelsRequest(BaseModel):
    """One challenger, every candidate discovery asked about for it in discovery's order, and labels for some.

    ``content_hashes`` gives each of these Memories' content hash when the
    group was labelled.
    """

    model_config = ConfigDict(extra="forbid")

    challenger_memory_id: str = Field(min_length=1)
    candidate_memory_ids: list[str] = Field(min_length=1)
    labels: dict[str, MemoryRelationLabel] = Field(default_factory=dict)
    content_hashes: dict[str, str]


class RelationGroupCasesSeedRequest(BaseModel):
    """Labelled discovery groups of the request's workspace, named by Memory id only."""

    model_config = ConfigDict(extra="forbid")

    groups: list[RelationGroupLabelsRequest] = Field(min_length=1)
    labelled_by: str = Field(min_length=1)


class DerivationCaseRequest(BaseModel):
    """One synced Document to pin as a derivation case, by ``doc_id`` or by ``title`` within ``source_id``,
    with the rubric its extraction is checked against. ``derivation_id`` names the derivation to pin;
    without it, the Document's first derivation is pinned."""

    model_config = ConfigDict(extra="forbid")

    doc_id: str | None = Field(default=None, min_length=1)
    source_id: str | None = Field(default=None, min_length=1)
    title: str | None = Field(default=None, min_length=1)
    derivation_id: str | None = Field(default=None, min_length=1)
    rubric: dict[str, object] = Field(min_length=1)
    population: Literal["representative_control", "failure_regression"] = "representative_control"


class DerivationCasesSeedRequest(BaseModel):
    """Documents of the request's workspace to pin, and the cohort they form."""

    model_config = ConfigDict(extra="forbid")

    cases: list[DerivationCaseRequest] = Field(min_length=1)
    role: Literal["sentinel", "development", "release_holdout"] = "sentinel"
    selection_policy_version: str = Field(min_length=1)


class SupportCaseRequest(BaseModel):
    """One synced Document whose applied update to pin as a Support case, by ``doc_id`` or by ``title``
    within ``source_id``. ``derivation_id`` names the update; without it, the Document's latest applied
    update whose Support the model judged is pinned. The rubric's ``expectations`` are sentences about the
    Support verdicts, for the expectation judge."""

    model_config = ConfigDict(extra="forbid")

    doc_id: str | None = Field(default=None, min_length=1)
    source_id: str | None = Field(default=None, min_length=1)
    title: str | None = Field(default=None, min_length=1)
    derivation_id: str | None = Field(default=None, min_length=1)
    rubric: dict[str, object] = Field(min_length=1)
    population: Literal["representative_control", "failure_regression"] = "representative_control"


class SupportCasesSeedRequest(BaseModel):
    """Documents of the request's workspace whose updates to pin, and the cohort they form."""

    model_config = ConfigDict(extra="forbid")

    cases: list[SupportCaseRequest] = Field(min_length=1)
    role: Literal["sentinel", "development", "release_holdout"] = "sentinel"
    selection_policy_version: str = Field(min_length=1)


class ReconciliationCaseRequest(BaseModel):
    """One hand-written reconciliation situation imported against a synced Document, by ``doc_id`` or by
    ``title`` within ``source_id``. ``input`` names the ``candidates`` with their Evidence, the
    ``incumbents`` and each incumbent's ``support`` result; the rubric's ``expectations`` are sentences about
    the incumbents' outcomes (``kept``, ``revised`` or ``retired``)."""

    model_config = ConfigDict(extra="forbid")

    doc_id: str | None = Field(default=None, min_length=1)
    source_id: str | None = Field(default=None, min_length=1)
    title: str | None = Field(default=None, min_length=1)
    input: dict[str, object] = Field(min_length=1)
    rubric: dict[str, object] = Field(min_length=1)
    population: Literal["representative_control", "failure_regression"] = "representative_control"


class ReconciliationCasesSeedRequest(BaseModel):
    """Hand-written situations to import into the request's workspace, and the cohort they form."""

    model_config = ConfigDict(extra="forbid")

    cases: list[ReconciliationCaseRequest] = Field(min_length=1)
    role: Literal["sentinel", "development", "release_holdout"] = "sentinel"
    selection_policy_version: str = Field(min_length=1)


class MemoryResponse(BaseModel):
    id: str
    memory_type: str
    content: str
    content_hash: str
    visibility: str
    owner_user_id: str | None = None
    project_key: str | None = None
    corroboration_count: int
    valid_from: str | None = None
    valid_until: str | None = None
    superseded_by: str | None = None
    status: str
    retirement_reason: str | None = None
    retired_at: str | None = None
    superseded_at: str | None = None
    replacement_reason: str | None = None
    replacement_kind: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    # Source type for the leading glyph: the memory's extraction origin, else its
    # first attached source. None only when a memory has no remaining provenance.
    origin_source_type: str | None = None
    # The originating agent client when provenance is submitted by a client
    # plugin (e.g. 'codex' or 'claude-code').
    origin_client: str | None = None
    # The Sources this Memory comes from that the caller may read.
    sources: list[MemorySourceRefDetail] = []
    # The Memory Relations current for the caller.
    relations: list[MemoryRelationDetail] = []
    # The pending Review a Memory in ``pending_review`` waits for, so the
    # Memory opens straight into its decision.
    open_review_id: str | None = None


class SourceFacetFilterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_ids: list[str] | None = None
    repo_identifiers: list[str] | None = None

    @field_validator("source_ids")
    @classmethod
    def _validate_source_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        if not value or any(not isinstance(item, str) or not item.strip() for item in value):
            raise ValueError("source_ids must be a non-empty list of source IDs")
        return value

    def to_source_filter(self) -> MemorySourceFilter:
        return MemorySourceFilter(
            source_ids=tuple(self.source_ids or ()),
            repo_identifiers=tuple(self.repo_identifiers or ()),
        )


_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class MemoryTimeRangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date_type: Literal["source_updated_at", "memory_updated_at"] = "source_updated_at"
    start_date: date | None = None
    end_date: date | None = None

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def _validate_date_only(cls, value: Any) -> Any:
        if value is None or (isinstance(value, date) and not isinstance(value, datetime)):
            return value
        if isinstance(value, str):
            if not _DATE_ONLY_RE.fullmatch(value):
                raise ValueError("date bounds must be YYYY-MM-DD dates, not datetimes")
            return value
        raise ValueError("date bounds must be YYYY-MM-DD strings")

    @model_validator(mode="after")
    def _validate_bounds(self) -> "MemoryTimeRangeRequest":
        if self.start_date is None and self.end_date is None:
            raise ValueError("time_range requires start_date or end_date")
        if self.start_date is not None and self.end_date is not None and self.start_date > self.end_date:
            raise ValueError("start_date must be on or before end_date")
        return self

    def to_time_range(self) -> MemoryTimeRange:
        after = (
            datetime(self.start_date.year, self.start_date.month, self.start_date.day, tzinfo=timezone.utc)
            if self.start_date is not None
            else None
        )
        before = (
            datetime(self.end_date.year, self.end_date.month, self.end_date.day, tzinfo=timezone.utc)
            + timedelta(days=1)
            if self.end_date is not None
            else None
        )
        return MemoryTimeRange(after=after, before=before, date_type=self.date_type)


class RecentMemoryTimeRangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date_type: Literal["source_updated_at", "memory_updated_at"] = "source_updated_at"
    start_at: datetime
    end_at: datetime

    @field_validator("start_at", "end_at")
    @classmethod
    def _require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("recent-memory time bounds require an explicit UTC offset")
        return value

    @model_validator(mode="after")
    def _validate_half_open_window(self) -> "RecentMemoryTimeRangeRequest":
        if self.start_at >= self.end_at:
            raise ValueError("time_range.start_at must be before end_at")
        return self

    def to_time_range(self) -> MemoryTimeRange:
        return MemoryTimeRange(
            after=self.start_at.astimezone(timezone.utc),
            before=self.end_at.astimezone(timezone.utc),
            date_type=self.date_type,
        )


class RecentMemoryListRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_ids: list[str] | None = None
    time_range: RecentMemoryTimeRangeRequest
    memory_types: list[str] | None = None
    page_size: int = Field(default=50, ge=1, le=50)
    cursor: str | None = None
    include_private: bool = Field(default=True, description=INCLUDE_PRIVATE_DESCRIPTION)

    @field_validator("source_ids")
    @classmethod
    def _validate_source_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        if not value or any(not item.strip() for item in value):
            raise ValueError("source_ids must be a non-empty list")
        return list(dict.fromkeys(item.strip() for item in value))

    @field_validator("memory_types")
    @classmethod
    def _validate_memory_types(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        allowed = {item.value for item in MemoryType}
        if not value or any(item not in allowed for item in value):
            raise ValueError("memory_types must exactly match supported memory types")
        return list(dict.fromkeys(value))

    @field_validator("cursor")
    @classmethod
    def _validate_cursor(cls, value: str | None) -> str | None:
        if value is None:
            return value
        normalized = value.strip()
        if not normalized:
            raise ValueError("cursor must not be empty")
        return normalized


class MemorySearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = ""
    intent: RankedRetrievalIntent | None = None
    memory_types: list[str] | None = None
    time_range: MemoryTimeRangeRequest | None = None
    entities: list[str] | None = None
    include_superseded: bool = False
    top_k: int = Field(default=DEFAULT_SEARCH_TOP_K, ge=1, le=50)
    offset: int = Field(default=0, ge=0)
    active_project: str | None = None
    active_repo_identifier: str | None = None
    scope_mode: Literal["project", "project-first", "workspace"] = "project-first"
    include_private: bool = Field(default=True, description=INCLUDE_PRIVATE_DESCRIPTION)
    status: str | None = None
    source_filter: SourceFacetFilterRequest | None = None
    # NO user_id field. The caller's identity is server-derived from
    # resolve_principal(request); a body-supplied user_id is never used as
    # access authority.

    @field_validator("memory_types")
    @classmethod
    def _validate_memory_types(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        allowed = {item.value for item in MemoryType}
        invalid = [item for item in value if item not in allowed]
        if invalid:
            raise ValueError("memory_types must exactly match supported memory types: " + ", ".join(sorted(allowed)))
        return value

    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: str | None) -> str | None:
        if value is None:
            return value
        allowed = {item.value for item in MemoryStatus}
        if value not in allowed:
            raise ValueError("status must exactly match supported memory statuses: " + ", ".join(sorted(allowed)))
        return value

    @model_validator(mode="after")
    def _validate_query_or_deterministic_filter(self) -> "MemorySearchRequest":
        if self.query.strip():
            return self
        if self.intent is not None:
            raise ValueError("intent requires a ranked query")
        has_source_filter = self.source_filter is not None and bool(
            (self.source_filter.source_ids or [])
            or (self.source_filter.repo_identifiers or [])
        )
        has_time_range = self.time_range is not None
        if not has_source_filter and not has_time_range:
            raise ValueError("query may be omitted only when source_filter or time_range is provided")
        return self

    @model_validator(mode="after")
    def _coerce_scope_without_active_project(self) -> "MemorySearchRequest":
        """Project-aware ranking requires an active project. When the caller
        asks for a project-aware mode without one, fall through to the flat
        workspace ranking so the contract stays "default just works"."""
        if self.scope_mode in ("project", "project-first") and self.active_project is None:
            logger.info("Search request omitted active_project; falling back to flat workspace ranking.")
            self.scope_mode = "workspace"
        return self


class MemorySearchResultDetail(BaseModel):
    """One ranked Memory, as ``SearchResult`` (apive.models) carries it.

    ``relevance_score`` is the Memory's own ranking score; the order of a
    result page is set by the item's ``score``.
    """

    memory_id: str
    memory_type: str
    summary: str
    relevance_score: float
    corroborated_by: int
    last_observed_at: str | None = None
    freshness: str
    relation_notice: str | None = None
    relations: list[MemoryRelationDetail] = []
    status: str
    repo_identifier: str | None = None
    retrieval_evidence: dict[str, Any] | None = None


class ItemContributionDetail(BaseModel):
    """One retrieval channel's share of an item's fusion score."""

    channel: str
    rank: int
    channel_weight: float
    multiplier: float
    weighted_score: float


_ITEM_SCORE_DESCRIPTION = "Item-fusion score; sets the order."
_ITEM_CONTRIBUTIONS_DESCRIPTION = "The retrieval channels that ranked the item, with what each added to its score."


class MemoryHitDetail(MemorySearchResultDetail):
    """A Memory that is an item of its own: no passage the caller can read and the query admits holds its Evidence."""

    kind: Literal["memory"]
    score: float = Field(description=_ITEM_SCORE_DESCRIPTION)
    contributions: list[ItemContributionDetail] = Field(description=_ITEM_CONTRIBUTIONS_DESCRIPTION)


class PassageHitDetail(BaseModel):
    """A Source Passage, with the Memories whose Evidence it holds, best ranked first."""

    kind: Literal["passage"]
    passage: PassageCardDetail
    memories: list[MemorySearchResultDetail]
    score: float = Field(description=_ITEM_SCORE_DESCRIPTION)
    contributions: list[ItemContributionDetail] = Field(description=_ITEM_CONTRIBUTIONS_DESCRIPTION)


SearchHitDetail = Annotated[MemoryHitDetail | PassageHitDetail, Field(discriminator="kind")]


def _search_hit_detail(hit: SearchHit) -> MemoryHitDetail | PassageHitDetail:
    """The response row of one search hit."""
    contributions = _json_ready(hit.contributions)
    if isinstance(hit, PassageHit):
        return PassageHitDetail.model_validate({
            "kind": "passage",
            "passage": passage_card_detail(hit.passage),
            "memories": _json_ready(hit.memories),
            "score": hit.score,
            "contributions": contributions,
        })
    return MemoryHitDetail.model_validate({
        **_json_ready(hit.memory),
        "kind": "memory",
        "score": hit.score,
        "contributions": contributions,
    })


class MemorySearchResponse(BaseModel):
    """The search engine's result page: one row per item, best first.

    A row is a Source Passage with the Memories whose Evidence it holds
    (``kind`` ``passage``) or a Memory alone (``kind`` ``memory``); a queryless
    listing returns Memory rows only. The route leaves unset fields out, so a
    queryless listing and a ranked search each keep their own shape: only a
    listing reports ``total_count``, only a ranked search reports
    ``retrieval_intent``.
    """

    query_analysis: dict[str, Any]
    retrieval_intent: dict[str, str | None] | None = None
    results: list[SearchHitDetail]
    total_candidates: int
    total_count: int | None = None
    candidate_count_kind: Literal["exact", "windowed"]
    ranking_window_size: int
    limit: int
    offset: int
    has_more: bool
    retrieval_time_ms: int


# -- Entities --


# -- Sources / Genes --


class GeneMetadataResponse(BaseModel):
    name: str
    display_name: str
    description: str
    default_sync_interval_minutes: int
    auth_method: str
    data_shape: str
    execution_kinds: list[SourceExecutionKind]
    executors: list[Literal["server", "device"]] | None = Field(
        description=(
            "Where a document Source of the type can run, which Configure offers as Where it runs; "
            "null for a conversation type."
        ),
    )
    device_location_fields: list[str] = Field(
        default=[],
        description=(
            "The configuration fields that name a folder on the Source's execution device, which the folder picker "
            "of the device chosen in Where it runs fills."
        ),
    )
    shares_site_token: bool = Field(
        description=(
            "Whether a device keeps the type's tokens per site: the device Sources of the type at one origin share "
            "one token there. The server names a Source's site, config-check's credential_site for a configuration "
            "and execution.credential_site for a saved Source, and the site is not known until a configuration "
            "names it; false when the type keeps each token per Source."
        ),
    )


class ConfigConditionResponse(BaseModel):
    field: str
    values: list[str]


class ConfigOptionResponse(BaseModel):
    value: str
    label: str
    help_text: str = ""
    visible_when: list[ConfigConditionResponse] = []


class ConfigPanelResponse(BaseModel):
    name: str
    visible_when: list[ConfigConditionResponse] = []


class ConfigFieldResponse(BaseModel):
    key: str
    label: str
    field_type: str
    required: bool = Field(default=True, description="Required while the field is visible.")
    placeholder: str = ""
    help_text: str = ""
    group: str = "general"
    order: int = 0
    default: str = ""
    choices: list[ConfigOptionResponse] = []
    visible_when: list[ConfigConditionResponse] = []
    widget: str | None = None
    advanced: bool = False
    scope: bool = Field(default=False, description="Changing it changes which items the Source holds.")
    namespace: bool = Field(
        default=False,
        description="It names what the Source reads, such as its site, and cannot be changed after the Source is created.",
    )
    # Deprecated (admin-ui-v1): V1 setup reads bare option values; removed with V1.
    options: list[str] = Field(default=[], deprecated=True, description="The values of `choices`.")


class ConfigGroupResponse(BaseModel):
    key: str
    label: str
    order: int = 0
    description: str = ""
    purpose: ConfigGroupPurpose = "content"
    panels: list[ConfigPanelResponse] = []


class GeneConfigSchemaResponse(BaseModel):
    groups: list[ConfigGroupResponse] = []
    fields: list[ConfigFieldResponse] = []
    project_field: str | None = None


class ConfigCheckRequest(BaseModel):
    """A configuration to check against the executor its save will use.

    ``executor`` is where the Source runs once saved; without it, a stored
    Source keeps its own executor and a new Source runs on the server.
    """

    config: dict[str, Any]
    source_id: str | None = None
    executor: Literal["server", "device"] | None = None


class ConfigFactResponse(BaseModel):
    label: str
    value: str


class FieldIssueResponse(BaseModel):
    key: str | None
    message: str


class ConfigCheckResponse(BaseModel):
    derived: dict[str, Any] = Field(
        description="Declared non-secret fields whose effective value the save would change, as it would store them."
    )
    facts: list[ConfigFactResponse]
    issues: list[FieldIssueResponse]
    credential_site: str | None = Field(
        description=(
            "The origin of the site whose token a device keeps for a Source with this configuration, as the save "
            "would complete and normalize it, also while the Gene's own field checks report issues (not when the "
            "type's input or TLS checks refuse it first): the scheme and host in lower case, the default port left "
            "out. The device Sources of the type at that origin share one token. Null when the type keeps each "
            "token per Source, the configuration names no site yet, or it signs in with a browser session."
        ),
    )
    suggested_name: str | None = Field(
        description=(
            "A name for a new Source from what the configuration reads, such as a Confluence space key or a "
            "repository and its first include path, else the host of its site. Null while the configuration "
            "names nothing to read."
        ),
    )


class DocumentationSiteCheckRequest(BaseModel):
    """A documentation site's URL, as the person pasted it: any page of the site."""

    url: str = Field(min_length=1, max_length=2048)


class DocumentationSiteCheckResponse(BaseModel):
    """Whether a documentation site opens for a reader without credentials, and how setup goes on.

    ``opens``: the site is read as a documentation website from ``site_url``,
    its root, and ``sitemap_url`` is its sitemap when one answers.
    ``github_sign_in``: a GitHub Pages site that needs a GitHub sign-in, read
    as a GitHub repository; ``repo_url`` names it when the URL does.
    ``sign_in``: another sign-in, which a documentation website cannot use.
    ``unreachable``: no answer, or another status. ``status`` is the HTTP
    status that decided the outcome. A member is null where it does not apply.
    """

    outcome: Literal["opens", "github_sign_in", "sign_in", "unreachable"]
    site_url: str | None
    sitemap_url: str | None
    repo_url: str | None
    status: int | None


class DiscoveryPreviewRequest(BaseModel):
    """A configuration to preview where its save will run it.

    ``executor`` is where the Source runs once saved; without it, a stored
    Source keeps its own executor and a new Source runs on the server.
    """

    source_id: str | None = None
    config: dict[str, Any]
    executor: Literal["server", "device"] | None = None
    limit: int = Field(default=50, ge=1, le=200)


class DiscoveryPreviewItemResponse(BaseModel):
    item_id: str
    title: str
    source_url: str
    last_modified: str | None = None


class DiscoveryPreviewResponse(BaseModel):
    source_type: str
    count: int
    truncated: bool
    items: list[DiscoveryPreviewItemResponse]


class GitHubRepoTreeRequest(BaseModel):
    """The repository to list, and the page of a GitHub Pages site built from it that setup was opened with."""

    source_id: str | None = None
    config: dict[str, Any]
    limit: int = Field(default=2_000, ge=1, le=10_000)
    page_url: str | None = None


class GitHubRepoTreeItemResponse(BaseModel):
    path: str
    type: Literal["tree", "blob"]
    size: int | None = None


class GitHubRepoPagesSourceResponse(BaseModel):
    """Where the Pages site keeps its pages: the folder to suggest, and the file that builds the pasted page.

    ``folder`` is MkDocs' ``docs_dir``, else ``docs`` when the repository
    has one, else null for the whole repository. ``page_file`` is null when
    the tree holds no Markdown file at the page's path.
    """

    folder: str | None
    page_file: str | None


class GitHubRepoTreeResponse(BaseModel):
    """The repository's paths at ``ref``; with a request's ``page_url``, where its Pages site keeps its pages."""

    source_type: Literal["github_repo"] = "github_repo"
    ref: str
    count: int
    truncated: bool
    items: list[GitHubRepoTreeItemResponse]
    pages_source: GitHubRepoPagesSourceResponse | None = None


class JiraSessionUploadRequest(BaseModel):
    base_url: str
    cookie_header: str
    browser: str | None = None
    confirm_principal_change: bool = False


class JiraSessionExpireRequest(BaseModel):
    base_url: str
    error: str = "client reported the session expired"


class JiraSessionStatusResponse(BaseModel):
    provider: str = "jira"
    origin: str
    status: str
    principal_id: str | None = None
    principal_name: str | None = None
    principal_email: str | None = None
    browser: str | None = None
    captured_at: str | None = None
    validated_at: str | None = None
    last_error: str | None = None
    principal_changed: bool = False
    sources_reset: list[str] = []


class SourceSyncScheduleResponse(BaseModel):
    enabled: bool = False
    interval_minutes: int = SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES
    next_run_at: str | None = None
    updated_at: str | None = None


class SourceSyncScheduleRequest(BaseModel):
    enabled: bool = False
    interval_minutes: int = Field(
        default=SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES,
        ge=SOURCE_SYNC_SCHEDULE_MIN_INTERVAL_MINUTES,
        le=SOURCE_SYNC_SCHEDULE_MAX_INTERVAL_MINUTES,
    )


SourceAccessPolicyValue = Literal["private", "workspace"]
SourceViewerRole = Literal["owner", "workspace_admin", "member", "viewer"]
SourceSyncRunStatus = Literal["pending", "running", "success", "failed"]
SourceSyncStatus = Literal["pending", "running", "recovering", "success", "partial", "failed"]


class SourceSyncProgressAmountResponse(BaseModel):
    completed: int
    total: int | None = None
    unit: SyncProgressUnit


class SourceSyncProgressTimeRangeResponse(BaseModel):
    start: str | None = None
    end: str | None = None


class SourceSyncProgressCountsResponse(BaseModel):
    changed: int | None = None
    failed: int | None = None
    memories_created: int | None = None


class SourceSyncProgressResponse(BaseModel):
    """The public sync progress snapshot (see ``normalize_sync_progress_snapshot``)."""

    schema_version: Literal[1]
    phase: SyncProgressPhase
    progress: SourceSyncProgressAmountResponse | None = None
    source_time_range: SourceSyncProgressTimeRangeResponse | None = None
    counts: SourceSyncProgressCountsResponse | None = None


class SourceSyncFailedDocResponse(BaseModel):
    doc_id: str
    title: str
    error: str


class SourceFailedItemResponse(BaseModel):
    """One failed Document of a Source, as the failure ledger records it."""

    document_id: str
    title: str | None
    stage: str = Field(description="The step that failed, such as fetch, normalize, projection or derivation.")
    error_code: str | None
    message: str
    retryable: bool = Field(description="Whether a scheduled sync of the same release retries the Document.")
    release: str = Field(description="The release whose code failed.")
    failures_in_release: int
    first_failed_at: str
    last_failed_at: str
    retrying_after_upgrade: bool = Field(
        description="An earlier release recorded the failure, and this release retries the Document once.",
    )


class SourceFailedItemsResponse(BaseModel):
    """The Source's failed Documents: retried by the failure ledger, not by holding back the sync cursor.

    ``items`` lists the most recently failed first and is bounded; ``count`` is
    the total. A sync of the Source retries every one of them.
    """

    count: int
    retrying_after_upgrade: int
    items: list[SourceFailedItemResponse]


class SourceSyncStatusResponse(BaseModel):
    """A Source's latest sync, read from one of three places.

    An active durable run carries the run fields (``run_id``, ``trigger``,
    ``force_full_sync``, ``created_at``, ``next_attempt_at``,
    ``recovery_count``, ``progress_revision``, ``progress_updated_at``, and
    ``stop_requested_at`` once a person asked to stop it). A run a person
    stopped ends ``failed`` with ``error_message`` ``cancelled_by_user``. A
    sync running in this process carries its live counters (``phase``,
    ``docs_*``, ``memories_*``, ``current_title``). The last recorded sync
    carries its totals, ``run_id``, ``failed_docs``,
    ``absence_check_skipped_reason``, which names the step that kept that run
    from removing anything although its scope listing was due,
    ``unlisted_present_count``, the Documents its scope listing left out that
    the provider confirmed it still has or hides (``null`` when the run
    confirmed none), and ``skipped_reading_group_count``, the parts of its
    Documents the generation model could not read. Fields outside the chosen
    shape are absent.
    """

    status: SourceSyncStatus
    started_at: str | None
    finished_at: str | None
    error_message: str | None
    progress: SourceSyncProgressResponse | None
    run_id: str | None = None
    trigger: str | None = None
    force_full_sync: bool | None = None
    created_at: str | None = None
    next_attempt_at: str | None = None
    recovery_count: int | None = None
    progress_revision: int | None = None
    progress_updated_at: str | None = None
    stop_requested_at: str | None = None
    phase: str | None = None
    current_title: str | None = None
    docs_processed: int | None = None
    docs_total: int | None = None
    docs_updated: int | None = None
    docs_failed: int | None = None
    docs_stored: int | None = None
    memories_extracted: int | None = None
    memories_stored: int | None = None
    failed_docs: list[SourceSyncFailedDocResponse] | None = None
    absence_check_skipped_reason: AbsenceCheckSkippedReason | None = None
    unlisted_present_count: int | None = None
    skipped_reading_group_count: int | None = None


class SourceAccessTransitionResponse(BaseModel):
    """One durable change of a Source's access policy across its whole history.

    The operation is ``queued`` until its worker starts, ``running`` while it
    re-projects the Source's Memories, and ends ``completed``. A ``failed``
    operation leaves the Source paused until its owner retries it or reverts
    it to ``previous_policy``, which ends it ``reverted``.
    ``processed_memories`` counts the Memories re-projected so far, out of
    ``total_memories``.
    """

    operation_id: str
    source_id: str
    previous_policy: SourceAccessPolicyValue
    target_policy: SourceAccessPolicyValue
    status: Literal["queued", "running", "failed", "completed", "reverted"]
    total_memories: int
    processed_memories: int
    error_code: str | None = None
    error_message: str | None = None
    created_at: str
    updated_at: str
    completed_at: str | None = None


class SourceOwnershipResponse(BaseModel):
    created_by_user_id: str | None
    owner_user_id: str
    execution_owner_user_id: str | None
    viewer_is_execution_owner: bool = Field(
        description="Whether the viewer is the execution owner, whose device collects a Source collected on a device.",
    )
    viewer_role: SourceViewerRole
    viewer_relationship: SourceViewerRole


class SourceCapabilitiesResponse(BaseModel):
    """The viewer's authority over one Source; clients render row actions from it."""

    can_subscribe: bool
    can_configure: bool
    can_configure_connection: bool
    can_sync: bool
    can_force_resync: bool
    can_delete: bool
    can_change_access: bool


class SourceNotReadyReasonResponse(BaseModel):
    """What the execution device lacks to run the Source, from its latest report."""

    kind: Literal["credential", "location"] = Field(
        description=(
            "credential: no stored value for a secret field, or no browser session; location: the folder of a "
            "device location field is missing or unreadable on the device."
        ),
    )
    field: str | None = Field(default=None, description="For location: the configuration field naming the folder.")
    path: str | None = Field(default=None, description="For location: the path the device did not find.")


class TokenSharingSourceResponse(BaseModel):
    id: str
    name: str


class SourceTokenInUseResponse(BaseModel):
    """The token the execution device runs a device Source with, and the other Sources that share it."""

    scope: Literal["site", "source"] = Field(
        description="site: the token the device holds for the Source's site; source: the Source's own token.",
    )
    check: Literal["accepted", "refused", "pending"] | None = Field(
        description=(
            "For a site's token, whether it has signed in with this Source's configuration: accepted, refused, or "
            "pending until the device has the provider's answer; null for the Source's own token."
        ),
    )
    shared_with: list[TokenSharingSourceResponse] = Field(
        description=(
            "The other Sources the viewer sees that use the site's token on the device, by name: every one whose "
            "check is not refused. For the Source's own token, the Sources a token stored for the site would change."
        ),
    )
    other_sources: int = Field(
        description="How many more Sources use that token on the device, such as Sources of other workspaces.",
    )


class SourceExecutionDeviceResponse(BaseModel):
    """The execution device of a device Source, from its latest device report."""

    id: str = Field(description="The device's id, which Where it runs chooses.")
    name: str | None = Field(
        description="The device's name; null for a viewer other than the execution owner.",
    )
    state: DeviceState = Field(
        description=(
            "online: it can take the Source's job; offline: no recent report; update_required: online, "
            "but its acquisition contract for the type differs from the server's."
        ),
    )
    installed_version: str = Field(description="The Apive version the device runs.")
    required_version: str = Field(description="The server's Apive version, which `apive upgrade` installs.")
    credential: Literal["secret", "browser_session"] = Field(
        description=(
            "How the Source's credential reaches its device: secret, entered in Configure and sealed to the device "
            "by credential_key and credential_store jobs; browser_session, captured from the device's browser by "
            "a credential_check job."
        ),
    )
    token: SourceTokenInUseResponse | None = Field(
        description=(
            "The token the device runs the Source with, from its latest report; null when it holds none for the "
            "Source, has not reported it yet, or the viewer is not the execution owner."
        ),
    )
    not_ready: list[SourceNotReadyReasonResponse] = Field(
        description=(
            "What the device's latest report says it lacks to run the Source; empty when it is ready, not yet "
            "reported, or the viewer is not the execution owner."
        ),
    )


class SourceExecutionResponse(BaseModel):
    kind: Literal["server", "local_agent"]
    operation: str | None
    credential_site: str | None = Field(
        description=(
            "The origin of the site whose token a device keeps for the Source, from its saved configuration, on the "
            "server or a device: the device Sources of its type at that origin share one token there, entered once "
            "for the site. Null when its type keeps each token per Source, its configuration names no site, or it "
            "signs in with a browser session."
        ),
    )
    device: SourceExecutionDeviceResponse | None = Field(
        default=None,
        description=(
            "The execution device of a Source whose acquisition runs on a device; null while it has none, which "
            "shows Finish setup until its owner chooses one."
        ),
    )


class SourceSubscriptionResponse(BaseModel):
    enabled: bool


class SourceConnectionStatusResponse(BaseModel):
    state: SourceConnectionState
    reason: SourceConnectionReason | None = None


class SourceScopeTransitionResponse(BaseModel):
    """The scope change a Source is applying.

    A change of what a Source syncs opens a transition from the last applied
    scope to the new one. ``removes`` says when what the new scope leaves
    out is removed:

    - ``at_completion`` (a document Source): its syncs commit the items the
      new scope lists, and once every listed item has committed, the change
      completes and what the new scope leaves out is removed. Until then
      nothing is removed. ``members_committed`` of ``listed_count`` items
      have committed; the count is ``null`` until a sync lists the new scope
      in full. ``failing_items`` are the failed items not yet committed under
      the change; one the new scope lists keeps it open until a sync commits
      it, and one only the previous scope held is settled when the change
      completes.
    - ``next_sync`` (a conversation Source): the next sync removes the
      conversations the new selection leaves out, and the change completes
      once every selected conversation is synced. Nothing is listed, so
      ``listed_count`` stays ``null``.

    Saving ``restore_config`` with ``PUT /sources/{id}``, with this
    transition's ``id`` as ``expected_scope_transition_id``, returns to the
    previous scope: it replaces the change in progress, and nothing the
    previous scope synced is removed. It is ``null`` when the viewer cannot
    change the configuration, or the change already returns to the previous
    scope.
    """

    id: str
    status: Literal["pending", "running", "failed"] = Field(
        description=(
            "pending: no sync has worked on the change yet; running: a sync is working on it; "
            "failed: the latest sync left it open, as ``error`` says."
        ),
    )
    previous_scope: dict[str, Any] | None = Field(
        description="The canonical scope fields of the last applied scope; null when the viewer cannot read the configuration.",
    )
    target_scope: dict[str, Any] | None = Field(
        description=(
            "The canonical scope fields of the new scope; null when the viewer cannot read the configuration. "
            "Equal to ``previous_scope`` while the Source returns to its previous scope."
        ),
    )
    created_at: str
    updated_at: str
    members_committed: int
    listed_count: int | None
    excluded_scopes_due: bool = Field(
        description="Every listed item has committed, and the next sync lists what the previous scope held.",
    )
    error: str | None = Field(description="Why the latest sync left the change open; null before one did.")
    failing_items: SourceFailedItemsResponse
    restore_config: dict[str, Any] | None
    removes: ScopeChangeRemoval = Field(
        description=(
            "When the change removes what the new scope leaves out: at_completion, once every listed item "
            "has committed (a document Source); next_sync, the deselected conversations in the next sync "
            "(a conversation Source)."
        ),
    )


class SourceResponse(BaseModel):
    """One Source as the viewer sees it in the Source List."""

    id: str
    type: str
    name: str
    config: dict[str, Any] = Field(
        description="Redacted configuration; empty when the viewer cannot configure the Source.",
    )
    status: Literal["active", "paused"]
    owner_user_id: str
    access_policy: SourceAccessPolicyValue
    access_state: Literal["active", "changing", "orphaned_private"]
    access_transition: SourceAccessTransitionResponse | None
    last_sync: str | None = None
    doc_count: int
    memory_count: int
    created_at: str | None = None
    project_binding: dict[str, Any] | None = Field(
        default=None,
        description="Project routing rule; null leaves the Source's Memories unmapped.",
    )
    sync_schedule: SourceSyncScheduleResponse | None = None
    sync: SourceSyncStatusResponse | None
    failed_items: SourceFailedItemsResponse | None = Field(
        description="The Source's failed Documents; null for a Source that does not sync.",
    )
    scope_transition: SourceScopeTransitionResponse | None = Field(
        description="The scope change the Source is applying; null when none is in progress.",
    )
    connection_status: SourceConnectionStatusResponse | None = Field(
        default=None,
        description=(
            "Readiness of the connection: a browser session's on the server, or, for a device Source, its "
            "execution device's latest report: authentication while a credential is missing, configuration while "
            "a device location is missing or no execution device is chosen. Absent until the device reports on the "
            "Source, and for Sources without such a dependency."
        ),
    )
    ownership: SourceOwnershipResponse
    capabilities: SourceCapabilitiesResponse
    execution: SourceExecutionResponse
    subscription: SourceSubscriptionResponse
    enabled_for_me: bool
    pinned_for_me: bool


class SourceListResponse(BaseModel):
    data: list[SourceResponse]


class SourceSyncRunReceiptResponse(BaseModel):
    """Admission receipt for a server-side sync run."""

    ok: bool
    message: str
    source_id: str
    run_id: str
    status: SourceSyncRunStatus
    created_at: str
    coalesced: bool


class SourceSyncStopResponse(BaseModel):
    """What stopping a Source's sync reached.

    ``outcome`` is ``stopping`` while the running server run ``run_id`` has
    yet to see the request: its worker stops at its next heartbeat, within
    about 30 seconds, and the run then fails with ``cancelled_by_user``.
    ``stopped`` means everything found has ended: a pending run, and the local
    daemon jobs in ``local_agent_job_ids``. ``not_running`` means the Source
    had nothing to stop. Asking again is harmless.
    """

    source_id: str
    outcome: Literal["stopping", "stopped", "not_running"]
    run_id: str | None
    local_agent_job_ids: list[str]


class LocalCollectionReceiptResponse(BaseModel):
    """Admission receipt for a sync that the execution owner's local daemon collects."""

    ok: bool
    message: str
    source_id: str
    job_id: str
    status: Literal["queued"]
    coalesced: bool


class SourceSyncRunStateResponse(BaseModel):
    """Where one admitted sync run stands, read without advancing it."""

    run_id: str
    status: SourceSyncRunStatus


class SourceCreatedResponse(BaseModel):
    id: str
    name: str
    type: str
    access_policy: SourceAccessPolicyValue


class SourceUpdatedResponse(BaseModel):
    ok: bool
    id: str


class SourceExecutorChangeRequest(BaseModel):
    """Where a document Source's acquisition runs from now on (ADR 0058)."""

    executor: Literal["server", "device"] = Field(
        description="server: the server reaches the provider; device: one of the changer's own devices does.",
    )
    execution_device_id: str | None = Field(
        default=None,
        description=(
            "The changer's device that runs the Source from now on, from their device reports. Required for "
            "device, refused for server. Choosing another device moves the Source to it."
        ),
    )
    secrets: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "The secret fields of the type's form, which the server holds from now on. Required to move to "
            "the server, as the form requires them; refused otherwise."
        ),
    )


class SourceExecutorChangeResponse(BaseModel):
    """The Source's executor after the change, and the queued sync jobs it cancelled."""

    id: str
    executor: Literal["server", "device"]
    execution_owner_user_id: str | None = Field(
        description="Whose device runs the Source; the person who moved it to the device.",
    )
    execution_device_id: str | None = Field(
        description="The execution owner's device that runs the Source; null for a server Source.",
    )
    cancelled_job_ids: list[str] = Field(
        description="The Source's queued sync jobs, which were planned for the previous executor.",
    )


class SourcePinResponse(BaseModel):
    """Whether the Source is now pinned in the caller's Source List."""

    source_id: str
    pinned: bool


class SourceSubscriptionChangeResponse(BaseModel):
    """The caller's subscription to the Source after the change."""

    ok: bool
    source_id: str
    subscription: SourceSubscriptionResponse


class SourceCurrentAccessTransitionResponse(BaseModel):
    """The Source's unfinished access operation, or ``null`` when there is none."""

    transition: SourceAccessTransitionResponse | None


class SourceAccessTransitionOperationResponse(BaseModel):
    transition: SourceAccessTransitionResponse


class SourceAccessTransitionQueuedResponse(BaseModel):
    """A retry or revert admitted for the operation's worker."""

    operation_id: str
    status: Literal["queued"]


class SourceProjectResponse(BaseModel):
    project: str
    document_count: int
    memory_count: int
    last_observed_at: str | None = None


class SourceProjectsResponse(BaseModel):
    source_id: str
    projects: list[SourceProjectResponse]


class ResolvedProjectResponse(BaseModel):
    """Where memories from a source actually landed after the resolver ran."""

    project_key: str
    memory_count: int


class ResolvedProjectsResponse(BaseModel):
    source_id: str
    projects: list[ResolvedProjectResponse]


# Wire/storage translation: `kind` ("normal" | "shared") rides over the wire,
# `is_shared` lives in the column. Translation happens in `_project_to_response`
# (storage to wire) and inline in the create/update handlers (wire to storage).
# Deprecated (admin-ui-v1): ranking and access read only the reserved SHARED
# key, so `kind` changes a label and nothing else. It is removed with the V1
# admin UI, together with `is_shared` in storage.
# The schema flag marks the field in OpenAPI without a runtime warning on V1 calls.
PROJECT_KIND_SCHEMA = {"deprecated": True}


class ProjectCreateRequest(BaseModel):
    name: str
    key: str | None = None
    kind: Literal["normal", "shared"] | None = Field(default=None, json_schema_extra=PROJECT_KIND_SCHEMA)


class ProjectUpdateRequest(BaseModel):
    name: str | None = None
    kind: Literal["normal", "shared"] | None = Field(default=None, json_schema_extra=PROJECT_KIND_SCHEMA)


class ProjectResponse(BaseModel):
    id: str
    key: str
    name: str
    kind: Literal["normal", "shared"] = Field(json_schema_extra=PROJECT_KIND_SCHEMA)
    created_at: str | None = None


class ProjectListItemResponse(ProjectResponse):
    memory_count: int = Field(
        description=(
            "Active memories in this project that the caller can see, including the caller's private memories."
        )
    )


class ProjectListResponse(BaseModel):
    data: list[ProjectListItemResponse]
    can_manage: bool = Field(
        description=(
            "Whether the caller may create, rename and delete projects. Built-in projects are never renamed or deleted."
        )
    )


class ProjectDeletionImpactResponse(BaseModel):
    """What deleting the project changes, counted across the whole workspace."""

    memory_count: int = Field(description="Memories in the project, in every status, that move to UNSORTED.")
    source_count: int = Field(
        description=(
            "Sources that stop writing to the project. A fixed binding to it is removed; a field binding "
            "drops its mappings to it, and its default moves to UNSORTED if it pointed to the project."
        ),
    )


class ProjectDeleteResponse(BaseModel):
    id: str
    rebucketed_count: int
    rebucketed_memory_ids: list[str]
    released_source_count: int = Field(
        description=(
            "Sources that stopped writing to the project. A fixed binding to it was removed; a field binding "
            "dropped its mappings to it, and its default moved to UNSORTED if it pointed to the project."
        ),
    )


class CreateSourceRequest(BaseModel):
    type: str
    name: str
    access_policy: Literal["private", "workspace"]
    config: dict
    executor: Literal["server", "device"] = Field(
        default="server",
        description=(
            "server: the server reaches the provider with the secrets in config; device: one of the creator's own "
            "devices does, with the credential stored there, so config holds no secret."
        ),
    )
    execution_device_id: str | None = Field(
        default=None,
        description=(
            "The creator's device that runs a device Source, from their device reports. Required for device, "
            "refused for server."
        ),
    )
    project_binding: dict | None = None
    sync_schedule: SourceSyncScheduleRequest | None = None


class SourceAccessTransitionRequest(BaseModel):
    target_policy: Literal["private", "workspace"]


class SourceSyncRetryTarget(BaseModel):
    execution_kind: Literal["source_sync_run"]
    execution_id: str = Field(min_length=1, max_length=255)


class SourceSyncRequest(BaseModel):
    force_full_sync: bool = False
    dry_run: bool = Field(
        default=False,
        description=(
            "For a conversation Source with stored Units, to verify a migration: collect, then report what the "
            "attempt would change without processing it."
        ),
    )
    sync_snapshot_id: str | None = None
    local_agent_job_id: str | None = None
    local_agent_attempt_count: int | None = Field(default=None, ge=1)
    retry_target: SourceSyncRetryTarget | None = None


class SourceReprocessRequest(BaseModel):
    document_ids: list[str] = Field(
        default_factory=list,
        description="The Documents to reprocess; leave it empty with all_documents.",
    )
    all_documents: bool = Field(
        default=False,
        description="Reprocess every current Document of the Source instead of document_ids.",
    )
    dry_run: bool = False


class ReprocessUnitPreviewResponse(BaseModel):
    """What reprocessing one Document would read; an unavailable one has only its reason."""

    document_id: str
    available: bool
    reason: str | None = None
    detail: str | None = None
    source_unit_id: str | None = None
    unit_revision_id: str | None = None
    artifact_count: int | None = None
    active_memory_count: int | None = None
    support_reading_count: int | None = None
    reading_group_count: int | None = None
    extraction_item_count: int | None = None
    reading_chars: int | None = None
    estimated_model_calls: int | None = None


class ReprocessPreviewResponse(BaseModel):
    """What a reprocess would read, answered to a dry run."""

    source_id: str
    units: list[ReprocessUnitPreviewResponse]
    available_unit_count: int
    unavailable_unit_count: int
    estimated_model_calls: int


class SourceReprocessQueuedResponse(BaseModel):
    """The reprocess run queued for the Documents."""

    ok: bool
    message: str
    source_id: str
    run_id: str
    status: str
    created_at: str
    document_ids: list[str]


class SourceReprocessJobQueuedResponse(BaseModel):
    """The job queued to reprocess a device Source's Documents on its device; its run is the reprocess."""

    ok: bool
    message: str
    source_id: str
    job_id: str
    status: Literal["queued"]
    document_ids: list[str]


class ImageDocumentsResponse(BaseModel):
    """The current Documents with an image a model can read, in the Sources the caller can reprocess."""

    document_count: int
    source_count: int


class UnqueuedSource(BaseModel):
    source_id: str
    reason: Literal[
        "source_busy",
        "source_paused",
        "source_not_active",
        "source_not_synced",
        "source_missing",
        "source_device_missing",
        "projection_scope_transition_open",
    ] = Field(
        description=(
            "Why the Source's reprocess was not queued: another run or job is open, the "
            "Source is paused or no longer active, it has not completed a sync, it was deleted "
            "meanwhile, no device is set to run it, or its projection scope is changing."
        ),
    )


class ImageDocumentsReprocessResponse(BaseModel):
    """The reprocess runs queued for the Documents with an image, one per Source."""

    document_count: int = Field(description="The Documents whose reprocess was queued.")
    source_count: int = Field(description="The Sources a reprocess run was queued for.")
    unqueued: list[UnqueuedSource] = Field(default_factory=list)


class LocalAgentJobCreateRequest(BaseModel):
    source_id: str = ""
    source_type: str
    operation: str
    payload: dict[str, Any] = Field(default_factory=dict)
    retry_job_id: str | None = Field(default=None, min_length=1, max_length=255)
    device_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=DEVICE_ID_MAX_CHARS,
        description=(
            "The requester's device that runs a device-bound setup job: the device chosen in Where it runs, "
            "whose folder picker picks a device location. Without one, a saved device Source's setup jobs run on "
            "its execution device. A credential check or token entry of a saved device Source runs on its "
            "execution device, which the request may name but not change."
        ),
    )


class LocalAgentJobCreateResponse(BaseModel):
    job_id: str
    status: LocalAgentJobStatus
    coalesced: bool
    created_at: str | None = Field(
        default=None,
        description="Present for sync jobs, which may coalesce into an existing job.",
    )


class LocalAgentJobListResponse(BaseModel):
    data: list[LocalAgentJobResponse]


class SourceSubscriptionRequest(BaseModel):
    enabled: bool


class SourceListPreferenceRequest(BaseModel):
    sort_mode: SourceListSortMode


class SourceListPreferencesResponse(BaseModel):
    sort_mode: SourceListSortMode


class UpdateSourceRequest(BaseModel):
    name: str | None = None
    config: dict | None = None
    status: str | None = None
    project_binding: dict | None = None
    sync_schedule: SourceSyncScheduleRequest | None = None
    expected_scope_transition_id: str | None = Field(
        default=None,
        description=(
            "The scope change the caller saw in progress. The save answers 409 "
            "``projection_scope_transition_stale`` when another one, or none, is in progress."
        ),
    )


class SourceScopeChangePreviewRequest(BaseModel):
    config: dict[str, Any] = Field(description="The configuration the Source would be saved with.")


class SourceScopeChangeRefusalResponse(BaseModel):
    """Why saving the configuration would be refused (409)."""

    code: str = Field(
        description=(
            "scope_change_requires_listing, transition_requires_listing or source_provider_namespace_immutable."
        ),
    )
    mode: str | None = Field(default=None, description="The configured mode that cannot list its scope.")
    message: str | None = None


class SourceScopeChangePreviewResponse(BaseModel):
    """What saving a configuration would do to the Source's scope, decided as ``PUT /sources/{id}`` decides it.

    - ``unchanged``: the scope stays as it is.
    - ``opens_transition``: a scope change opens.
    - ``supersedes_transition``: the change replaces the scope change in progress with a change
      from the last applied scope to the new one.
    - ``restores_previous_scope``: the change returns to the last applied scope, which the
      configuration cannot list. The change in progress closes, none opens, and nothing is removed.
    - ``returns_to_previous_scope``: the change returns to the last applied scope and replaces the
      change in progress with a change back to it. Nothing that scope synced is removed; what only
      the replaced change added is removed as ``removes`` says.
    - ``refused``: saving answers 409, as ``refusal`` says.

    ``removes`` says when a change that opens removes what its new scope leaves out:
    ``at_completion`` for a document Source, where nothing is removed until a sync lists the new
    scope in full and every listed item has committed; ``next_sync`` for a conversation Source,
    whose next sync removes the conversations the new selection leaves out.

    ``open_transition`` says whether a scope change is in progress now.
    """

    outcome: Literal[
        "unchanged",
        "opens_transition",
        "supersedes_transition",
        "restores_previous_scope",
        "returns_to_previous_scope",
        "refused",
    ]
    open_transition: bool
    removes: ScopeChangeRemoval = Field(
        description=(
            "When a change that opens removes what the new scope leaves out: at_completion (a document Source) "
            "or next_sync (a conversation Source)."
        ),
    )
    refusal: SourceScopeChangeRefusalResponse | None = None


def _request_includes_field(model: BaseModel, field_name: str) -> bool:
    fields_set = getattr(model, "model_fields_set", None)
    if fields_set is None:
        fields_set = getattr(model, "__fields_set__", set())
    return field_name in fields_set


def _validate_source_project_binding(binding: dict | None) -> None:
    if binding is None:
        return
    mode = binding.get("mode")
    if mode == "fixed":
        project_key = str(binding.get("project_key") or "").strip()
        if not project_key:
            raise ValueError("fixed project binding requires project_key")
        return
    if mode == "by_field":
        field = str(binding.get("field") or "").strip()
        default = str(binding.get("default") or "").strip()
        if not field or not default:
            raise ValueError("field project binding requires field and default")
        return
    raise ValueError("project binding mode must be fixed or by_field")


def _validate_source_status(status: str | None) -> None:
    if status is None:
        return
    if status not in SOURCE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=(f"Invalid source status: {status}. Expected one of {', '.join(sorted(SOURCE_STATUSES))}"),
        )


def _source_sync_running_http_error(source_id: str, run_id: str) -> HTTPException:
    """The answer to a Source change that waits for the Source's sync run to end."""

    return HTTPException(
        status_code=409,
        detail={
            "code": "source_sync_running",
            "run_id": run_id,
            "message": (
                "A sync of this Source is running. Stop it with "
                f"POST /api/v1/sources/{source_id}/sync/stop, wait for it to end, and save again."
            ),
        },
    )


def _source_acquisition_leased_http_error(source_id: str, job_id: str) -> HTTPException:
    """The answer to a Source change that waits for the device that holds the Source's acquisition job."""

    return HTTPException(
        status_code=409,
        detail={
            "code": "source_sync_running",
            "local_agent_job_id": job_id,
            "message": (
                "A device is reading this Source for its sync. Stop it with "
                f"POST /api/v1/sources/{source_id}/sync/stop, wait for it to end, and save again."
            ),
        },
    )


def _require_package_migration_done(source: Mapping[str, Any]) -> None:
    """Refuse to change the configuration or executor of a Source whose stored inputs await the package migration.

    Only the migration moves such a Source: it rewrites the stored inputs
    to the Gene's form before the Source's configuration leaves the package
    path, so the Gene continues the stored Units instead of extracting
    every item again beside them.
    """

    if awaits_package_migration(source):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "source_awaits_package_migration",
                "message": f"{AWAITS_PACKAGE_MIGRATION} You can change its configuration and where it runs after the move.",
            },
        )


def _executor_change_refused(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": "executor_change_invalid", "message": message})


EXECUTION_DEVICE_INVALID = "execution_device_invalid"
EXECUTION_DEVICE_REQUIRED_DETAIL = {
    "code": "execution_device_required",
    "message": "Choose the device that runs this source in Where it runs first.",
}

SOURCE_RUN_REFUSALS = (
    SourceActivityConflict,
    SourcePausedError,
    SourceNotActiveError,
    SourceSyncBoundaryError,
    ValueError,
)
"""Why a run of a Source cannot start now; a route answers each with :func:`_source_run_http_error`'s 409."""


async def _chosen_execution_device(
    jobs: LocalAgentJobStore, *, executor: str, chooser: str, device_id: str | None
) -> str | None:
    """The device a device Source is to run on: one of the chooser's own devices, by its id.

    A server Source names none. Answers 400 ``execution_device_invalid``
    when a device Source names none, a server Source names one, or the
    chooser has no device with that id.
    """

    if executor != SOURCE_EXECUTOR_DEVICE:
        if device_id is not None:
            raise HTTPException(
                status_code=400,
                detail={"code": EXECUTION_DEVICE_INVALID, "message": "A server source runs on no device."},
            )
        return None
    return await _choosers_device(jobs, chooser=chooser, device_id=device_id)


async def _choosers_device(jobs: LocalAgentJobStore, *, chooser: str, device_id: str | None) -> str:
    """One of the chooser's own devices, by its id; 400 ``execution_device_invalid`` otherwise."""

    if not device_id:
        raise HTTPException(
            status_code=400,
            detail={"code": EXECUTION_DEVICE_INVALID, "message": "Choose the device that runs the source."},
        )
    if not any(device.report.device_id == device_id for device in await jobs.list_local_agent_devices(chooser)):
        raise HTTPException(
            status_code=400,
            detail={
                "code": EXECUTION_DEVICE_INVALID,
                "message": "Choose one of your own devices; a device appears once `apive setup` connects it.",
            },
        )
    return device_id


async def _stop_source_sync(
    request: Request,
    db: Database,
    sync_service: SyncService,
    source: Mapping[str, Any],
) -> dict[str, Any]:
    """Stop the Source's local-agent jobs, then its sync run.

    The jobs are every job a device collects or acquires for the Source:
    those of a package operation and the ``document_acquisition`` jobs of a
    document Source the device acquires with its type's Gene, including one
    waiting to acquire again after its run failed on its acquisition. The
    jobs go first, so that a job that completes meanwhile hands over a run
    that the run's stop then reaches.
    """

    source_id = str(source["id"])
    job_ids = await _job_store(request).stop_local_agent_source_jobs(source_id=source_id)
    run = await sync_service.stop_source(source_id)
    if run is not None and run.status == "running":
        outcome = "stopping"
    elif run is not None or job_ids:
        outcome = "stopped"
    else:
        outcome = "not_running"
    return {
        "source_id": source_id,
        "outcome": outcome,
        "run_id": run.run_id if run is not None else None,
        "local_agent_job_ids": job_ids,
    }


def _source_paused_http_error() -> HTTPException:
    return HTTPException(status_code=400, detail="Source is paused")


class AcquisitionAttemptRequest(BaseModel):
    """The ``document_acquisition`` job attempt an upload of a device run belongs to."""

    local_agent_job_id: str
    local_agent_attempt_count: int = Field(ge=1)


class AcquisitionManifestRequest(AcquisitionAttemptRequest):
    """A device run's manifest (:class:`~apive.local_agent.document_acquisition.AcquisitionManifest`)."""

    manifest: dict[str, Any]


class AcquiredInputRequest(AcquisitionAttemptRequest):
    """One acquired input of a device run, bound to its job attempt.

    ``body`` is the base64 of the bytes the package names by ``body_sha256``,
    or ``None`` when the Source holds them already.
    """

    package: dict[str, Any]
    body: str | None = None


class HeldAcquiredBodiesRequest(AcquisitionAttemptRequest):
    """The bodies a device run asks about before it uploads them, each by the hash of its bytes."""

    body_sha256s: list[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = Field(
        max_length=DEVICE_MANIFEST_MAX_ITEMS
    )


class AcquisitionStoredExtrasRequest(AcquisitionAttemptRequest):
    """The items of a device run whose ``fetch`` reads what the Source stored for them."""

    item_ids: list[str] = Field(max_length=DEVICE_MANIFEST_MAX_ITEMS)


class AcquisitionAnswersRequest(AcquisitionAttemptRequest):
    """A device run's answers to what its manifest response asked, bound to the manifest's digest."""

    manifest_sha256: str = Field(min_length=64, max_length=64)
    answers: dict[str, Any]


CONVERSATION_MANIFEST_MAX_MESSAGES = 200_000
CONVERSATION_RECORD_MAX_BYTES = 1_000_000


class ConversationCollectionAttemptRequest(BaseModel):
    """The local-agent job attempt an upload of a conversation collection belongs to."""

    local_agent_job_id: str
    local_agent_attempt_count: int = Field(ge=1)


class ConversationManifestRequest(ConversationCollectionAttemptRequest):
    manifest: dict[str, Any]

    @field_validator("manifest")
    @classmethod
    def _bounded(cls, manifest: dict[str, Any]) -> dict[str, Any]:
        messages = manifest.get("messages")
        if isinstance(messages, list) and len(messages) > CONVERSATION_MANIFEST_MAX_MESSAGES:
            raise ValueError(f"a Collection Manifest records at most {CONVERSATION_MANIFEST_MAX_MESSAGES} messages")
        return manifest


class ConversationArtifactLinkRequest(BaseModel):
    provider_key: str = Field(min_length=1, max_length=1024)
    provider_revision: str = Field(min_length=1, max_length=1024)
    input_sha256: str = Field(min_length=64, max_length=64)


class ConversationBodyRequest(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=512)
    message_id: str = Field(min_length=1, max_length=512)
    record: dict[str, Any]
    artifacts: list[ConversationArtifactLinkRequest] = Field(default_factory=list, max_length=100)

    @field_validator("record")
    @classmethod
    def _bounded(cls, record: dict[str, Any]) -> dict[str, Any]:
        if len(canonical_record_json(record).encode("utf-8")) > CONVERSATION_RECORD_MAX_BYTES:
            raise ValueError(f"a message record holds at most {CONVERSATION_RECORD_MAX_BYTES} bytes")
        return record


class ConversationBodiesRequest(ConversationCollectionAttemptRequest):
    bodies: list[ConversationBodyRequest] = Field(max_length=2_000)


async def _require_acquisition_lease(
    request: Request,
    db: Database,
    *,
    source: Mapping[str, Any],
    attempt: AcquisitionAttemptRequest,
) -> tuple[LocalAgentLease, str]:
    """The current ``document_acquisition`` job attempt of a document Source, and its attempt id.

    A Source of another family, and a job of another operation, answer 409
    ``document_acquisition_job_required``.
    """

    lease = await _require_current_local_agent_lease(
        request,
        source=source,
        job_id=attempt.local_agent_job_id,
        attempt_count=attempt.local_agent_attempt_count,
    )
    if (
        not _is_document_source_type(str(source.get("type") or ""))
        or lease.payload.get("operation") != DOCUMENT_ACQUISITION_OPERATION
    ):
        raise HTTPException(status_code=409, detail="document_acquisition_job_required")
    return lease, local_agent_sync_snapshot_id(attempt.local_agent_job_id, attempt.local_agent_attempt_count)


def _is_document_source_type(source_type: str) -> bool:
    """Whether Sources of this type belong to the document collection family."""

    descriptor = source_type_descriptor(source_type)
    return descriptor is not None and descriptor.family is CollectionFamilyKind.DOCUMENT


@dataclass(frozen=True)
class _ScopeChange:
    """What a scope change writes with the Source: the transition it opens and the one it supersedes.

    A change while no transition is open supersedes nothing. A return to the
    last applied scope of a configuration that cannot list supersedes the
    open transition and opens none.
    """

    transition: ProjectionScopeTransition | None
    superseded_transition_id: str | None = None


async def _plan_scope_change(
    db: Database,
    source: Mapping[str, Any],
    config: Mapping[str, Any],
    current_scope: dict[str, object],
    target_scope: dict[str, object],
) -> _ScopeChange:
    """Plan the transition of one scope change from the Source's last applied scope to ``target_scope``.

    The last applied scope is the open transition's previous scope, or the
    current scope when no transition is open. The new transition runs from
    it to the target and supersedes the open transition, which becomes its
    predecessor. For example, A→B open and a change to C opens A→C after
    A→B; a change back to A opens A→A. What only B added is removed when a
    document transition completes, and by the next sync of a conversation
    transition, which deselects every held conversation its target leaves
    out.

    A document change into a configuration that cannot list is refused (409
    ``scope_change_requires_listing``), because its transition could never
    complete. Returning to exactly the last applied scope is the exception:
    the open transition is superseded and none opens, since that scope has no
    listing to remove anything by. A conversation configuration always lists
    its selection, so neither applies to it.
    """

    source_id = str(source["id"])
    source_type = str(source["type"])
    open_transition = await db.get_open_projection_scope_transition(source_id)
    if open_transition is not None:
        open_transition = canonical_scope_transition(source_type, open_transition, current_scope)
    last_applied_scope = dict(open_transition.previous_scope) if open_transition is not None else current_scope
    superseded_transition_id = open_transition.id if open_transition is not None else None
    if _is_document_source_type(source_type) and not source_lists_scope(source_type, config):
        if open_transition is not None and target_scope == last_applied_scope:
            return _ScopeChange(transition=None, superseded_transition_id=superseded_transition_id)
        raise _scope_change_requires_listing_http_error(source_type, config)
    latest_transitions = await db.list_projection_scope_transitions(source_id, limit=1)
    return _ScopeChange(
        transition=ProjectionScopeTransition(
            id=projection_scope_transition_id(
                source_id,
                last_applied_scope,
                target_scope,
                previous_cycle_transition_id=latest_transitions[0].id if latest_transitions else None,
            ),
            source_id=source_id,
            previous_scope=last_applied_scope,
            target_scope=target_scope,
            predecessor_transition_id=superseded_transition_id,
            created_at=datetime.now(timezone.utc).isoformat(),
        ),
        superseded_transition_id=superseded_transition_id,
    )


def _scope_change_requires_listing_http_error(source_type: str, config: Mapping[str, Any]) -> HTTPException:
    """The answer to a document scope change into a configuration that cannot list its whole scope."""

    unlisted = cast(type[DocumentGene], GENE_REGISTRY[source_type]).unlisted_scope_mode(config)
    return HTTPException(
        status_code=409,
        detail={
            "code": "scope_change_requires_listing",
            "mode": unlisted.mode,
            "message": (
                f"A scope change needs a configuration that lists its whole scope, and the mode "
                f"'{unlisted.mode}' cannot, so the change could never complete. "
                f"{unlisted.suggestion} Or create a new Source for this scope."
            ),
        },
    )


async def _require_listing_while_a_transition_is_open(
    db: Database,
    source: Mapping[str, Any],
    config: Mapping[str, Any],
) -> None:
    """Refuse a change that keeps the scope but leaves a document Source unable to finish its open transition.

    A transition completes only by listing its new scope. A configuration
    change outside the scope, such as a documentation website turning off
    its complete sitemap, can make a listing configuration one that cannot
    list; while a transition is open that answers 409
    ``transition_requires_listing``.
    """

    source_type = str(source["type"])
    if (
        not _is_document_source_type(source_type)
        or not source_lists_scope(source_type, source["config"])
        or source_lists_scope(source_type, config)
        or await db.get_open_projection_scope_transition(str(source["id"])) is None
    ):
        return
    unlisted = cast(type[DocumentGene], GENE_REGISTRY[source_type]).unlisted_scope_mode(config)
    raise HTTPException(
        status_code=409,
        detail={
            "code": "transition_requires_listing",
            "mode": unlisted.mode,
            "message": (
                f"A scope change in progress completes only by listing its new scope, and the mode "
                f"'{unlisted.mode}' cannot list it. {unlisted.suggestion} Keep a configuration that lists "
                f"until the change completes, or return to the previous scope."
            ),
        },
    )


@dataclass(frozen=True, slots=True)
class _ConfigChange:
    """A requested configuration as the Source would store it, and the scope change saving it makes."""

    config: dict[str, Any]
    scope_changed: bool
    scope_change: _ScopeChange


async def _plan_config_change(
    db: Database,
    source: Mapping[str, Any],
    requested: Mapping[str, Any],
) -> _ConfigChange:
    """Prepare ``requested`` as the Source would store it, and plan the scope change saving it makes.

    Saving and previewing a configuration decide alike, and planning writes
    nothing. A configuration the
    source type rejects answers 400. A change the Source refuses answers
    409: another execution mode or provider namespace, or a scope change it
    cannot apply (:func:`_plan_scope_change`,
    :func:`_require_listing_while_a_transition_is_open`).
    """

    source_id = str(source["id"])
    source_type = str(source["type"])
    try:
        incoming_config = _complete_source_config(source_type, dict(requested), source_id, source["config"])
        _validate_source_config(
            source_type, incoming_config, existing_config=source["config"], executor=source_executor(source)
        )
        config = prepare_source_config_for_storage(
            incoming_config,
            existing_config=source["config"],
            secret_fields=_source_secret_fields(source_type),
        )
        config = _store_source_config(source_type, config)
        stored_namespace = _stored_provider_namespace(source_type, source["config"])
    except SourceConfigInvalid as exc:
        raise _config_invalid_response(exc) from exc
    except (SecretConfigurationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if _provider_namespace_config(source_type, config) != stored_namespace:
        raise HTTPException(status_code=409, detail="source_provider_namespace_immutable")
    current_scope = _sync_scope_config(source_type, source["config"])
    target_scope = _sync_scope_config(source_type, config)
    if target_scope == current_scope:
        await _require_listing_while_a_transition_is_open(db, source, config)
        return _ConfigChange(config=config, scope_changed=False, scope_change=_ScopeChange(transition=None))
    return _ConfigChange(
        config=config,
        scope_changed=True,
        scope_change=await _plan_scope_change(db, source, config, current_scope, target_scope),
    )


def _scope_change_outcome(change: _ConfigChange) -> str:
    """How a planned configuration change moves the Source's scope (``SourceScopeChangePreviewResponse``)."""

    if not change.scope_changed:
        return "unchanged"
    scope_change = change.scope_change
    if scope_change.superseded_transition_id is None:
        return "opens_transition"
    transition = scope_change.transition
    if transition is None:
        return "restores_previous_scope"
    if dict(transition.target_scope) == dict(transition.previous_scope):
        return "returns_to_previous_scope"
    return "supersedes_transition"


def _scope_change_refusal(detail: Any) -> dict[str, Any]:
    """The refusal a 409 of a configuration change carries, as its code, mode and message."""

    if isinstance(detail, Mapping):
        return {"code": str(detail.get("code")), "mode": detail.get("mode"), "message": detail.get("message")}
    return {"code": str(detail)}


def _restore_previous_scope_config(source: Mapping[str, Any], previous_scope: Mapping[str, object]) -> dict[str, Any] | None:
    """The configuration that returns a Source to the last applied scope of its open transition.

    It is the configuration the viewer reads, with its scope fields replaced
    by the previous scope's (:func:`excluded_scope_config`); secrets stay
    redacted and are kept when it is saved. Saving it replaces the change in
    progress. ``None`` when the viewer cannot change the configuration.
    """

    capabilities = source.get("capabilities") or {}
    if not (capabilities.get("can_configure") and capabilities.get("can_configure_connection")):
        return None
    return excluded_scope_config(str(source.get("type") or ""), source.get("config") or {}, previous_scope)


def _viewed_scope_transition(source: Mapping[str, Any], transition: dict[str, Any]) -> dict[str, Any]:
    """The open transition as the viewer may read it.

    Both scopes are configuration, so a viewer who cannot read the
    configuration reads neither; the status and the counts stay. A
    transition back to the previous scope, which a restore opens, offers
    no restore of its own.
    """

    if not (source.get("capabilities") or {}).get("can_configure"):
        return {**transition, "previous_scope": None, "target_scope": None, "restore_config": None}
    returning = transition["previous_scope"] == transition["target_scope"]
    return {
        **transition,
        "restore_config": None if returning else _restore_previous_scope_config(source, transition["previous_scope"]),
    }


def _complete_snapshot_config(config: Mapping[str, Any], existing_config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Check the evaluation snapshot set a configuration names (:func:`complete_snapshot_config`).

    A refusal raises ``SourceConfigInvalid`` on the snapshot field.
    """

    try:
        return complete_snapshot_config(dict(config), existing_config)
    except ValueError as exc:
        raise SourceConfigInvalid([FieldIssue(SNAPSHOT_CONFIG_FIELD, str(exc))]) from exc


def _require_snapshot_replay(config: Mapping[str, Any]) -> None:
    """Refuse, with its reason, to run a Source that replays an evaluation snapshot set this deployment cannot read.

    A set is readable only while the deployment replays snapshots; the
    refusal answers 409.
    """

    try:
        reference = snapshot_reference(config)
        if reference is not None:
            snapshot_set_dir(reference)
    except SourceConfigurationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _is_conversation_source(source: Mapping[str, Any]) -> bool:
    """Whether a Source's type is of the conversation family."""

    descriptor = source_type_descriptor(str(source.get("type") or ""))
    return descriptor is not None and descriptor.family is CollectionFamilyKind.CONVERSATION


def _conversation_gene(source: Mapping[str, Any]) -> ConversationGene | None:
    """The conversation Gene of a Source, or ``None`` for a Source of another family.

    A conversation Source that replays a snapshot set this deployment cannot
    read is refused (:func:`_require_snapshot_replay`).
    """

    if not _is_conversation_source(source):
        return None
    _require_snapshot_replay(source.get("config") or {})
    return cast(
        ConversationGene,
        create_gene(str(source["type"]), dict(source.get("config") or {}), str(source["id"])),
    )


@dataclass(frozen=True, slots=True)
class _ConversationUpload:
    """One device collection attempt of a conversation Source, as its uploads address it."""

    gene: ConversationGene
    collections: StoredCollections
    intake: CollectionIntake
    collection_attempt_id: str
    config_revision: str


def _collection_intake(db: Database, collections: StoredCollections) -> CollectionIntake:
    return CollectionIntake(reader=SourceProjectionUnitReader(db), collections=collections)


async def _require_complete_collection(intake: CollectionIntake, source_id: str, collection_attempt_id: str) -> None:
    """Refuse to plan or process an attempt before its manifest and every body it lacks are uploaded."""

    try:
        missing = await intake.missing_bodies_of(source_id, collection_attempt_id)
    except CollectionRejected as exc:
        raise HTTPException(status_code=409, detail="conversation_manifest_required") from exc
    if missing:
        raise HTTPException(status_code=409, detail="conversation_bodies_incomplete")


class AgentHookContextRequest(BaseModel):
    client: str
    hook: str
    workspace: str
    repo: str | None = None
    branch: str | None = None
    prompt: str | None = None
    touched_files: list[str] = Field(default_factory=list)
    max_memories: int = 5
    include_recent_changes: bool = True


# -- Memory reviews --


class AgentEvaluationRunCreateRequest(BaseModel):
    """Pinned inputs for admitting one durable offline evaluation run."""

    model_config = ConfigDict(extra="forbid")

    cohort_id: str = Field(min_length=1)
    candidate_manifest: dict[str, object]
    evaluator_suite: str = Field(min_length=1)
    evaluator_version: str = Field(min_length=1)
    replicate_count: int = Field(default=1, ge=1)
    baseline_run_id: str | None = None
    semantic_judge: dict[str, object] | None = None


class AgentEvaluationScopeResponse(BaseModel):
    kind: Literal["workspace"]
    source_id: str | None
    source_type: str | None


class AgentEvaluationWindowResponse(BaseModel):
    from_: str = Field(alias="from")
    to: str
    days: int


class AgentEvaluationSummaryResponse(BaseModel):
    """Occurrence counts over the effective assessments in the window."""

    total_assessments: int
    runtime_event_count: int
    eligible_assessment_count: int
    missing_assessment_count: int
    action_issue_group_count: int
    review_issue_group_count: int
    source_count: int
    affected_source_count: int = Field(
        description="Sources with failures, checks needing review, or coverage gaps.",
    )
    label_counts: dict[str, int]
    criterion_counts: dict[str, int]
    status_counts: dict[str, int]
    truncated: bool = Field(
        description="True when the window reached ``row_limit``, so counts are partial.",
    )
    row_limit: int = Field(
        description="The most runtime events, and the most assessments, that one window reads.",
    )


class AgentEvaluationCoverageResponse(BaseModel):
    """How many expected checks have a matching completed assessment."""

    policy: OnlineEvaluationCoveragePolicy
    eligible_occurrences: int
    assessed_occurrences: int
    pending_occurrences: int
    coverage_rate: float
    oldest_pending_at: str | None
    evaluator_failure_occurrences: int


class AgentEvaluationCaseResponse(BaseModel):
    """One example of an issue group: identifiers and versions only, no content."""

    assessment_id: str
    event_id: str
    label: AgentIssueLabel
    criterion: str
    reason_code: str
    occurred_at: str
    occurrence_count: int
    source_id: str
    source_type: str
    doc_id: str
    source_unit_id: str
    target_unit_revision_id: str
    observation_id: str | None
    observation_revision_id: str | None
    projection_run_id: str
    operation_id: str | None
    execution_id: str | None
    derivation_id: str | None
    batch_id: str | None
    trace_id: str | None
    provider: str | None
    model: str | None
    contract_version: str | None
    extraction_contract_version: str | None
    deployment_revision: str | None


class AgentEvaluationIssueGroupResponse(BaseModel):
    """Failed or degraded checks that share a criterion, reason and evaluator version."""

    group_id: str
    label: AgentIssueLabel
    criterion: str
    reason_code: str
    evaluator_name: str
    evaluator_version: str
    occurrence_count: int
    distinct_event_count: int
    criterion_occurrence_count: int
    criterion_rate: float
    affected_source_ids: list[str]
    affected_source_count: int
    source_types: list[str]
    first_seen_at: str
    last_seen_at: str
    representative_cases: list[AgentEvaluationCaseResponse]


class AgentEvaluationSourceHealthResponse(BaseModel):
    source_id: str
    name: str
    type: str
    source_status: str
    evaluation_status: SourceEvaluationStatus
    action_issue_group_count: int
    review_issue_group_count: int
    fail_occurrences: int
    review_occurrences: int
    coverage: AgentEvaluationCoverageResponse
    last_event_at: str | None


class AgentAssessmentResponse(BaseModel):
    """One content-free assessment, as ``assessment_public_payload`` returns it."""

    assessment_id: str
    target_event_id: str | None
    criterion: str
    status: AgentAssessmentStatus
    label: AgentAssessmentLabel | None
    reason_code: str
    annotator_kind: AgentAssessmentAnnotatorKind
    evaluator_name: str
    evaluator_version: str
    created_at: str
    target_result_id: str | None
    target_candidate_id: str | None
    annotator_id: str | None
    content_policy_id: str | None
    input_fingerprint: str | None
    confidence: AgentAssessmentConfidence | None
    reused_from_assessment_id: str | None
    occurrence_count: int
    schema_version: str


class WorkspaceAgentEvaluationResponse(BaseModel):
    """The online evaluation of the Sources the viewer can discover, over one window."""

    scope: AgentEvaluationScopeResponse
    window: AgentEvaluationWindowResponse
    summary: AgentEvaluationSummaryResponse
    coverage: AgentEvaluationCoverageResponse
    issue_groups: list[AgentEvaluationIssueGroupResponse]
    available_source_types: list[str]
    sources: list[AgentEvaluationSourceHealthResponse]
    runtime_events: list[dict[str, Any]] = Field(
        description="The latest runtime events, as ``event_public_payload`` returns them.",
    )
    assessments: list[AgentAssessmentResponse] = Field(
        description="The latest effective assessments, newest first.",
    )


class AgentEvaluationLangfusePolicyRequest(BaseModel):
    """Authorize one Source for one preconfigured reviewer queue."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1)
    policy_version: str = Field(min_length=1)
    queue_id: str = Field(min_length=1)


class AgentEvaluationLangfuseExportRequest(BaseModel):
    """Create one blinded reviewer task in an approved Langfuse queue."""

    model_config = ConfigDict(extra="forbid")

    result_id: str = Field(min_length=1)
    content_policy_id: str = Field(min_length=1)
    criterion: str = Field(min_length=1)
    rubric_version: str = Field(min_length=1)
    provider_reviewer_id: str = Field(min_length=1)
    queue_id: str = Field(min_length=1)
    score_config_id: str = Field(min_length=1)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _local_agent_collection(source_type: object) -> LocalAgentCollection | None:
    descriptor = source_type_descriptor(source_type)
    return descriptor.local_agent if descriptor is not None else None


def _config_policy(source_type: str) -> SourceConfigPolicy:
    descriptor = source_type_descriptor(source_type)
    return descriptor.config if descriptor is not None else SourceConfigPolicy()


def _type_executors(source_type: str) -> list[str] | None:
    """The executors a document type declares, in a stable order; ``None`` for a conversation type."""

    descriptor = source_type_descriptor(source_type)
    if descriptor is None or descriptor.family is not CollectionFamilyKind.DOCUMENT:
        return None
    return sorted(descriptor.executors, key=[SOURCE_EXECUTOR_SERVER, SOURCE_EXECUTOR_DEVICE].index)


def _type_device_location_fields(source_type: str) -> list[str]:
    """The configuration fields of a type that name a folder on the execution device."""

    descriptor = source_type_descriptor(source_type)
    return list(descriptor.device_location_fields) if descriptor is not None else []


def _type_shares_site_token(source_type: str) -> bool:
    """Whether a device keeps the type's tokens per site, which its ``credential_site_field`` names."""

    descriptor = source_type_descriptor(source_type)
    return descriptor is not None and descriptor.credential_site_field is not None


def _source_secret_fields(source_type: str) -> tuple[str, ...]:
    fields = set(source_secret_fields(source_type, GENE_REGISTRY))
    fields.update(_config_policy(source_type).extra_secret_fields)
    return tuple(sorted(fields))


def _complete_source_config(
    source_type: str,
    config: dict[str, Any],
    source_id: str,
    existing_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fill the values a source type derives from the Source or its stored configuration.

    An evaluation snapshot set the configuration names is checked first
    (:func:`~apive.evals.source_snapshots.complete_snapshot_config`): it is
    refused while the deployment does not replay snapshots. A refusal raises
    ``SourceConfigInvalid``, which the routes answer as 400 ``config_invalid``.
    """

    config = _complete_snapshot_config(config, existing_config)
    policy = _config_policy(source_type)
    if policy.complete is None:
        return config
    try:
        return policy.complete(dict(config), source_id, existing_config)
    except SourceConfigInvalid:
        raise
    except ValueError as exc:
        raise _unkeyed_refusal(exc) from exc


def _suggested_source_name(source_type: str, config: Mapping[str, Any], submitted: Mapping[str, Any]) -> str | None:
    """A name for a new Source: the type's own suggestion, else the host its namespace names.

    ``config`` is completed and normalized as far as its checks got, and
    ``submitted`` is the configuration as the form sent it. ``None`` while a
    namespace field, the target the Source reads, is still blank. Either may
    still hold a value its checks refused, such as a URL that does not parse;
    such a value names nothing, and the field's issue stays the answer.
    """

    descriptor = source_type_descriptor(source_type)
    if descriptor is None or any(not str(config.get(key) or "").strip() for key in descriptor.namespace_fields):
        return None
    if descriptor.config.suggested_name is not None:
        try:
            suggested = descriptor.config.suggested_name(config, submitted)
        except ValueError:
            suggested = None
        if suggested:
            return suggested
    for key in descriptor.namespace_fields:
        try:
            host = urlsplit(str(config.get(key) or "").strip()).hostname
        except ValueError:
            continue
        if host:
            return host
    return None


def _store_source_config(source_type: str, config: dict[str, Any]) -> dict[str, Any]:
    """Adjust a configuration whose secrets are encrypted before it is stored."""

    policy = _config_policy(source_type)
    if policy.store is None:
        return config
    return policy.store(dict(config))


def _source_credentials_changed(
    source_type: str,
    config: dict[str, Any],
    existing_config: dict[str, Any],
) -> bool:
    policy = _config_policy(source_type)
    return policy.credentials_changed(config, existing_config) if policy.credentials_changed else False


def _sync_scope_config(source_type: str, config: dict[str, Any]) -> dict[str, Any]:
    """Return only config fields that affect projected membership."""

    from apive.source_projection_config import canonical_projection_scope

    return canonical_projection_scope(source_type, config)


def _public_source_config(source_type: str, config: dict[str, Any]) -> dict[str, Any]:
    """The configuration a reader of the Source sees."""

    policy = _config_policy(source_type)
    return policy.public(dict(config)) if policy.public else config


def _stored_provider_namespace(source_type: str, config: Mapping[str, Any]) -> dict[str, Any]:
    """The provider namespace of a stored configuration, as the type's Gene normalizes one on save.

    A saved configuration's namespace is compared with it, so both name what
    the Gene derives alike, such as the documentation website ``base_url``
    as a folder. Only the namespace is read, and a type without namespace
    fields is not normalized at all, since it has nothing to compare: a
    stored field outside the namespace is not checked again here.
    """

    descriptor = source_type_descriptor(source_type)
    if descriptor is None or not descriptor.namespace_fields:
        return {}
    normalized = copy.deepcopy(dict(config))
    normalizer = getattr(GENE_REGISTRY.get(source_type), "normalize_config", None)
    if callable(normalizer):
        normalizer(normalized)
    return _provider_namespace_config(source_type, normalized)


def _provider_namespace_config(source_type: str, config: dict[str, Any]) -> dict[str, Any]:
    """Return immutable identity-bearing fields for one Configured Source."""

    from apive.source_projection_config import canonical_provider_namespace

    return canonical_provider_namespace(source_type, config)


def _validate_source_config(
    source_type: str,
    config: dict[str, Any],
    existing_config: dict[str, Any] | None = None,
    *,
    executor: str = SOURCE_EXECUTOR_SERVER,
) -> None:
    """Check a configuration the way a save does, normalizing it in place.

    ``executor`` is where the Source runs: a device Source's secrets are its
    device's, so the form check neither requires nor accepts them.

    The steps run in this order (``SourceConfigPolicy``): the type's
    ``validate_input`` on the configuration as given, the TLS CA bundle check,
    the Gene's ``normalize_config``, the shared form check
    (:func:`~apive.source_types.form.check_config`), the secret-origin
    guard, and the type's ``validate``. Any refusal raises
    ``SourceConfigInvalid``, a ``ValueError`` the routes answer as 400
    ``config_invalid``; a plain ``ValueError`` from a hook becomes one issue
    with no field.
    """
    existing_config = existing_config or {}
    policy = _config_policy(source_type)
    gene_cls = GENE_REGISTRY.get(source_type)
    try:
        if policy.validate_input is not None:
            policy.validate_input(config, existing_config)
        validate_tls_ca_bundle(config)
        if gene_cls:
            normalizer = getattr(gene_cls, "normalize_config", None)
            if callable(normalizer):
                normalizer(config)
            descriptor = source_type_descriptor(source_type)
            issues = check_config(
                gene_cls.config_schema(),
                config,
                existing_config,
                descriptor,
                server_holds_secrets=executor == SOURCE_EXECUTOR_SERVER,
            )
            if issues:
                raise SourceConfigInvalid(issues)
        _require_secret_origin(source_type, config)
        if policy.validate is not None:
            policy.validate(config, existing_config)
    except SourceConfigInvalid:
        raise
    except ValueError as exc:
        raise _unkeyed_refusal(exc) from exc


def _require_secret_origin(source_type: str, config: dict[str, Any]) -> None:
    """A type that stores a secret sends it only to an HTTPS ``base_url``.

    The refusal names ``base_url`` when the Gene declares that field, and no
    field when the Gene derives it.
    """
    secret_fields = _source_secret_fields(source_type)
    gene_cls = GENE_REGISTRY.get(source_type)
    has_secret_contract = bool(secret_fields) if gene_cls else _config_contains_secret(config, secret_fields)
    if not has_secret_contract:
        return
    product_name = gene_cls.metadata().display_name if gene_cls else source_type
    declares_base_url = gene_cls is not None and any(f.key == "base_url" for f in gene_cls.config_schema().fields)
    key = "base_url" if declares_base_url else None
    base_url = str(config.get("base_url") or "").strip()
    if not base_url:
        raise SourceConfigInvalid([FieldIssue(key, f"{product_name} base_url is required before storing source secrets")])
    try:
        require_https_base_url(base_url, product_name)
    except ValueError as exc:
        raise SourceConfigInvalid([FieldIssue(key, str(exc))]) from None


def _unkeyed_refusal(exc: ValueError) -> SourceConfigInvalid:
    """A plain ``ValueError`` from a configuration hook, as a refusal that names no field."""

    return SourceConfigInvalid([FieldIssue(None, str(exc))])


def _config_invalid_response(exc: SourceConfigInvalid) -> HTTPException:
    """The 400 every configuration refusal answers, keyed by field where the check knows it."""

    return HTTPException(
        status_code=400,
        detail={
            "code": "config_invalid",
            "message": str(exc),
            "fields": [{"key": issue.key, "message": issue.message} for issue in exc.issues],
        },
    )


async def _cancel_running_jira_browser_sources_for_origin(
    *,
    db: Database,
    sync_service: SyncService,
    base_url: str,
) -> None:
    origin = canonical_jira_origin(base_url)
    for source in await db.list_sources():
        if source.get("type") != "jira" or source_runs_on_device(source):
            continue
        config = source.get("config", {})
        if jira_auth_mode(config) != JIRA_AUTH_MODE_COOKIE:
            continue
        try:
            if canonical_jira_origin(str(config.get("base_url") or "")) != origin:
                continue
        except ValueError:
            continue
        if sync_service.is_running(source["id"]):
            await sync_service.cancel_source(source["id"])


def _plaintext_session_upload_allowed() -> bool:
    """Whether the deployment trusts its network enough to accept a session cookie over plaintext.

    Behind a container the source IP is not a reliable "local" signal (Docker can
    present a private gateway or the host's own public address), so a trusted local
    or dev deployment opts in explicitly instead of relying on the client IP.
    """
    return os.getenv("APIVE_ALLOW_PLAINTEXT_SESSION_UPLOAD", "").strip().lower() in {"1", "true", "yes", "on"}


def _require_secure_or_loopback(request: Request) -> None:
    """A Jira session cookie is a live credential: accept it over HTTPS, from loopback,
    or when the deployment explicitly trusts its network. Reject plaintext otherwise."""
    # x-forwarded-proto is meaningful only when a trusted TLS-terminating proxy sets it;
    # a direct plaintext client falls back to request.url.scheme ("http").
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    if proto == "https":
        return
    host = request.client.host if request.client else ""
    if host in {"127.0.0.1", "::1", "localhost", "testclient"}:
        return
    if _plaintext_session_upload_allowed():
        return
    raise HTTPException(
        status_code=400,
        detail=(
            "Refusing a Jira session cookie over plaintext from a non-local client. Use HTTPS, "
            "or set APIVE_ALLOW_PLAINTEXT_SESSION_UPLOAD=1 for a trusted local or dev deployment "
            "(for example a server reached through Docker's localhost port mapping)."
        ),
    )


def _config_contains_secret(config: dict[str, Any], secret_fields: tuple[str, ...]) -> bool:
    for field in secret_fields:
        if config.get(field) or config.get(f"{field}_encrypted") or config.get(f"{field}_configured"):
            return True
    return False


def _dt_iso(dt: date | datetime | None) -> str | None:
    """Convert a date or datetime to an ISO string, or None."""
    if dt is None:
        return None
    if isinstance(dt, date) and not isinstance(dt, datetime):
        return dt.isoformat()
    value = dt
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _github_repo_tree_items(
    entries: list[dict],
    *,
    limit: int,
    include_extensions: set[str],
) -> list[GitHubRepoTreeItemResponse]:
    folders: set[str] = set()
    blobs: dict[str, int | None] = {}
    for entry in entries:
        raw_path = str(entry.get("path") or "").strip().strip("/")
        if not raw_path:
            continue
        entry_type = str(entry.get("type") or "")
        if entry_type != "blob":
            continue
        if not github_extension_allowed(raw_path, include_extensions):
            continue
        try:
            size = int(entry["size"]) if entry.get("size") is not None else None
        except (TypeError, ValueError):
            size = None
        blobs[raw_path] = size
        parts = raw_path.split("/")[:-1]
        for index in range(1, len(parts) + 1):
            folders.add("/".join(parts[:index]))

    items = [GitHubRepoTreeItemResponse(path=path, type="tree") for path in sorted(folders)]
    items.extend(GitHubRepoTreeItemResponse(path=path, type="blob", size=size) for path, size in sorted(blobs.items()))
    return items[: limit + 1]


def _json_ready(value: Any) -> Any:
    """Convert dataclasses and datetimes into JSON-native values."""
    if is_dataclass(value) and not isinstance(value, type):
        return _json_ready(asdict(value))
    if isinstance(value, dict):
        return {k: _json_ready(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_json_ready(v) for v in value]
    if isinstance(value, datetime):
        return _dt_iso(value)
    return value


def _memory_evidence_unit_detail(
    group,
    *,
    document: MemoryEvidenceDocumentDetail | None,
    memory_id: str,
) -> MemoryEvidenceGroupDetail:
    resource_url = (
        "/api/v1/memories/" + quote(memory_id, safe="")
        + "/evidence/" + quote(group.evidence_unit_id, safe="") + "/resource"
    )
    items: list[MemoryEvidenceItemDetail] = []
    for item in group.items:
        artifact = None
        if item.kind.value == "artifact":
            metadata = dict(item.artifact_metadata)
            artifact = MemoryEvidenceArtifactDetail(
                artifact_id=str(metadata.get("artifact_id") or item.anchor.observation_id),
                parent_observation_id=str(metadata.get("parent_observation_id") or ""),
                filename=str(metadata.get("filename") or "artifact"),
                content_type=str(metadata.get("media_type") or "application/octet-stream"),
                size_bytes=int(metadata.get("size_bytes") or 0),
                url=(
                    "/api/v1/source-artifacts/"
                    + quote(item.anchor.observation_revision_id, safe="")
                ),
            )
        items.append(
            MemoryEvidenceItemDetail(
                authority="revision_pinned",
                evidence_reference_id=item.reference_id,
                role=item.role.value,
                kind=item.kind.value,
                support_contribution=item.grants_support,
                observation_id=item.anchor.observation_id,
                observation_revision_id=item.anchor.observation_revision_id,
                anchor_kind=item.anchor.kind.value,
                fragment_id=item.anchor.fragment_id,
                range_start=item.anchor.range_start,
                range_end=item.anchor.range_end,
                excerpt=item.excerpt,
                text=item.display_text if item.display_text is not None else item.excerpt,
                raw_content_sha256=item.raw_content_sha256,
                presentation_sha256=item.presentation_sha256,
                text_view=item.text_view.payload() if item.text_view else None,
                interpretation_available=item.interpretation_available,
                current=item.current,
                artifact=artifact,
                resource_url=(resource_url.removesuffix("/resource") + "/references/"
                              + quote(item.reference_id, safe="") + "/resource"),
            )
        )
    return MemoryEvidenceGroupDetail(
        kind="evidence_unit",
        evidence_unit_id=group.evidence_unit_id,
        support_ids=list(group.support_ids),
        source_id=group.source_id,
        source_type=group.source_type,
        source_unit_id=group.source_unit_id,
        source_unit_revision_id=group.source_unit_revision_id,
        doc_id=group.doc_id,
        document=document,
        current=group.current,
        items=items,
        resource_url=resource_url,
    )


def _pick_origin_source_type(pairs: list[tuple[str, str | None, str | None]]) -> tuple[str | None, str | None]:
    """Pick a memory's display source and client from its (source_type, support_kind, client) triples,
    ordered oldest-first: the extraction origin if any, else the first source.
    Returns (source_type, client). Both are None when there are no sources."""
    return pick_origin_source_type(pairs)


def _memory_to_response(
    mem: Memory,
    origin_source_type: str | None = None,
    origin_client: str | None = None,
    *,
    sources: Sequence[MemorySourceRef] = (),
    relations: Sequence[MemoryRelationContext] = (),
    open_review_id: str | None = None,
) -> MemoryResponse:
    """Convert a Memory dataclass to a Pydantic response model."""
    return MemoryResponse(
        id=mem.id,
        memory_type=mem.memory_type,
        content=mem.content,
        content_hash=mem.content_hash,
        visibility=mem.visibility,
        owner_user_id=mem.owner_user_id,
        project_key=mem.project_key,
        corroboration_count=mem.corroboration_count,
        valid_from=_dt_iso(mem.valid_from),
        valid_until=_dt_iso(mem.valid_until),
        superseded_by=mem.superseded_by,
        status=mem.status,
        retirement_reason=mem.retirement_reason,
        retired_at=_dt_iso(mem.retired_at),
        superseded_at=_dt_iso(mem.superseded_at),
        replacement_reason=mem.replacement_reason,
        replacement_kind=mem.replacement_kind,
        created_at=_dt_iso(mem.created_at),
        updated_at=_dt_iso(mem.updated_at),
        origin_source_type=origin_source_type,
        origin_client=origin_client,
        sources=[MemorySourceRefDetail(**asdict(source)) for source in sources],
        relations=[MemoryRelationDetail(**asdict(relation)) for relation in relations],
        open_review_id=open_review_id,
    )


async def _build_memory_store(
    db: Database,
    config: AppConfig,
    runtime_provider: RuntimeProvider | None = None,
    audit_context: AuditContext | None = None,
) -> MemoryStore:
    """Build a request-scoped memory store that embeds with the active embedding model."""

    from apive.storage.memory_records.audit import MemoryAuditLogger
    from apive.runtime import build_active_embedding_runtime

    provider = runtime_provider or DefaultRuntimeProvider()
    default_audit_context = audit_context or AuditContext(actor_type="admin")
    audit_logger = MemoryAuditLogger(db, default_context=default_audit_context)
    adapters = provider.build_adapters(db, config, audit_logger=audit_logger)
    return MemoryStore(
        relational=adapters.relational,
        keyword=adapters.keyword,
        vector=adapters.vector,
        embedding=await build_active_embedding_runtime(db, config, provider),
        audit_logger=audit_logger,
    )


async def _build_project_adapters(
    db: Database,
    config: AppConfig,
    runtime_provider: RuntimeProvider | None = None,
):
    """Build the storage adapters for project CRUD requests.

    The relational handle owns project rows; the vector handle is the same
    one the runtime provider hands the memory store, so the delete handler
    can update both sides in lockstep.
    """
    from apive.storage.memory_records.audit import AuditContext, MemoryAuditLogger

    provider = runtime_provider or DefaultRuntimeProvider()
    return provider.build_adapters(
        db,
        config,
        audit_logger=MemoryAuditLogger(db, default_context=AuditContext(actor_type="admin")),
    )


# Allowed character class for derived project keys: ASCII letters and digits
# only, joined by single underscores. Anything else collapses to one
# underscore. The cap matches the size of typical workspace tags so derived
# keys remain human-readable.
_PROJECT_KEY_ALLOWED_PATTERN = r"[^A-Za-z0-9]+"
_PROJECT_KEY_FALLBACK = "PROJECT"
_PROJECT_KEY_MAX_LENGTH = 32


def _derive_project_key(name: str) -> str:
    """Derive a deterministic key from a project name.

    Uppercase A-Z, 0-9, single underscores, capped at
    `_PROJECT_KEY_MAX_LENGTH`. A name that derives to a reserved key
    (SHARED, UNSORTED) is rejected by the create handler with HTTP 409.
    """
    import re

    cleaned = re.sub(_PROJECT_KEY_ALLOWED_PATTERN, "_", name).strip("_").upper()
    return (cleaned or _PROJECT_KEY_FALLBACK)[:_PROJECT_KEY_MAX_LENGTH]


def _can_manage_projects(request: Request) -> bool:
    """Projects shape the whole workspace, so only its admins may change them."""
    return can_manage_workspace(resolve_request_workspace_role(request))


def _require_project_management(request: Request) -> None:
    if not _can_manage_projects(request):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "project_management_forbidden",
                "message": "Only a workspace admin can create, change, or delete projects.",
            },
        )


def _reserved_project_conflict(key: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "error": "reserved_project",
            "message": f"{key} is a built-in project. It cannot be created, renamed, changed, or deleted.",
        },
    )


async def _require_mutable_project(relational: RelationalStore, project_id: str) -> Project:
    project = await relational.get_project(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    if project.key in RESERVED_PROJECT_KEYS:
        raise _reserved_project_conflict(project.key)
    return project


def _project_to_response(project: Project) -> ProjectResponse:
    return ProjectResponse(
        id=project.id,
        key=project.key,
        name=project.name,
        kind="shared" if project.is_shared else "normal",
        created_at=_dt_iso(project.created_at),
    )


# ---------------------------------------------------------------------------
# Dependency injection
# ---------------------------------------------------------------------------


def get_db(request: Request) -> Database:
    """FastAPI dependency: retrieve the Database instance from app.state."""
    return request.app.state.db


def get_config(request: Request) -> AppConfig:
    """FastAPI dependency: retrieve the AppConfig instance from app.state."""
    return request.app.state.config


def get_document_store(request: Request) -> DocumentArtifactStore:
    """FastAPI dependency: retrieve the configured document artifact store."""
    return request.app.state.document_store


def get_sync_service(request: Request) -> SyncService:
    """FastAPI dependency: retrieve the app-scoped sync service."""
    return request.app.state.sync_service


def get_source_runs(request: Request) -> SourceRuns:
    """FastAPI dependency: what starts a run of a Source where the Source is collected."""
    return SourceRuns(
        get_sync_service(request),
        jobs=_job_store(request),
        document_store=request.app.state.document_store,
    )


def get_workspace_id(request: Request) -> str:
    """FastAPI dependency: retrieve the app-scoped durable run namespace."""
    return request.app.state.workspace_id


def get_runtime_provider(request: Request) -> RuntimeProvider:
    """FastAPI dependency: retrieve the app-scoped runtime provider."""
    return request.app.state.runtime_provider


def get_model_settings(request: Request) -> ModelSettings:
    """FastAPI dependency: retrieve the app-scoped model settings."""
    return request.app.state.model_settings


async def _validate_models_after_startup(app: FastAPI) -> None:
    """Check the active model bindings that have not passed a check as they stand.

    The vector index is brought into order first, which asks no model: a
    rebuild that a stopped server left unfinished is ended before anything
    waits for a provider. An embedding model that passes its check here gives
    an installation without an index its first one.
    """
    await app.state.model_settings.prepare_vector_index(app.state.db)
    await app.state.model_settings.validate_unready_active_bindings(app.state.db)


async def refuse_memory_writes_during_reindex(
    request: Request,
    db: Database = Depends(get_db),
) -> None:
    """FastAPI dependency: refuse a request that changes Memories while the vector index is rebuilt.

    A rebuild embeds every searchable Memory as it stands, so Memories are
    not created, corrected, retired or decided on until it has finished.
    """
    if await request.app.state.model_settings.reindex_running(db):
        raise HTTPException(
            status_code=409,
            detail={"error": REINDEX_IN_PROGRESS, "message": REINDEX_IN_PROGRESS_MESSAGE},
        )


async def _erase_plaintext_model_keys(db: Database) -> None:
    """Empty the write-ahead log of plain-text model keys once no reader holds it."""
    while not await db.erase_plaintext_keys():
        await asyncio.sleep(_KEY_ERASURE_RETRY_S)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_admin_app(
    db: Database | None = None,
    config: AppConfig | None = None,
    runtime_provider: RuntimeProvider | None = None,
    principal_resolver: Callable[[Request], str] | None = None,
    workspace_role_resolver: Callable[[Request], str] | None = None,
    maintenance_operator_resolver: Callable[[Request], bool] | None = None,
    document_store: DocumentArtifactStore | None = None,
    local_agent_jobs: LocalAgentJobStore | None = None,
    serves_daemons: bool = True,
    langfuse_annotation_adapter: object | None = None,
    workspace_id: str = SELF_HOSTED_WORKSPACE_ID,
    extensions: Sequence[AdminRouterFactory] | None = None,
) -> FastAPI:
    """Create and configure the Apive Admin API FastAPI application.

    Parameters
    ----------
    db:
        Connected Database instance for all storage operations.
    config:
        Application configuration (paths, LLM settings, server settings).
    local_agent_jobs:
        The store of the workspace's local-agent jobs and devices; ``db``
        itself when omitted. An app that serves daemons leases them from
        ``db``, so a store passed with ``serves_daemons`` keeps its jobs
        there.
    serves_daemons:
        Whether this app answers the routes its daemons call
        (``/api/cloud/local-agent``) from ``db``. A deployment that answers
        them once in front of several workspace apps passes ``False``.
    extensions:
        Router factories whose routers the app includes after its own
        (:mod:`apive.server.extensions`). ``None`` includes the Memory
        module's routers.

    Returns
    -------
    FastAPI
        Fully configured application ready to be served by uvicorn.
    """
    if config is None:
        raise ValueError("config is required")
    runtime_provider = runtime_provider or DefaultRuntimeProvider()
    if maintenance_operator_resolver is None and (
        principal_resolver is not None or workspace_role_resolver is not None
    ):
        def deny_maintenance_operator(_request: Request) -> bool:
            return False

        maintenance_operator_resolver = deny_maintenance_operator

    owned_db: Database | None = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal owned_db

        if db is None:
            owned_db = Database(
                config.storage.db_path,
                document_store=document_store or LocalDocumentStore(config.storage.docs_path),
                recovery_points=RecoveryPoints.for_config(config),
            )
            try:
                await owned_db.connect()
            except UpgradeError as exc:
                logger.error("Apive did not start: %s", exc)
                raise
            try:
                # A database made before model bindings holds its model
                # settings in one row; this configuration completes them.
                await owned_db.translate_llm_config(config.llm)
            except BaseException:
                await owned_db.close()
                raise
            app.state.db = owned_db
            app.state.key_erasure_task = asyncio.create_task(_erase_plaintext_model_keys(owned_db))
        else:
            app.state.db = db
            app.state.key_erasure_task = None

        app.state.config = config
        app.state.workspace_id = workspace_id
        app.state.document_store = document_store or LocalDocumentStore(config.storage.docs_path)
        app.state.runtime_provider = runtime_provider
        app.state.principal_resolver = principal_resolver
        app.state.workspace_role_resolver = workspace_role_resolver
        app.state.maintenance_operator_resolver = maintenance_operator_resolver
        app.state.local_agent_jobs = local_agent_jobs or app.state.db
        if serves_daemons:
            app.state.local_agent_broker = app.state.db
            app.state.daemon_workspaces = OneWorkspace(workspace_id, app.state.db)
        app.state.langfuse_annotation_adapter = langfuse_annotation_adapter
        app.state.sync_service = SyncService(
            app.state.db,
            config,
            runtime_provider=runtime_provider,
            workspace_id=workspace_id,
        )
        # Each Document and each relation discovery work item an earlier
        # release failed is retried once by this one.
        try:
            await SourceRuns(
                app.state.sync_service,
                jobs=app.state.local_agent_jobs,
                document_store=app.state.document_store,
            ).retry_failures_of_earlier_releases()
        except Exception:
            logger.exception("Could not queue the retry of the failed Documents an earlier release recorded")
        try:
            await rerun_relation_discovery_failed_by_another_release(app.state.db)
        except Exception:
            logger.exception("Could not re-run the relation discovery work an earlier release exhausted")
        # The checks make model requests, so they run beside the server and
        # never hold up its start.
        app.state.model_validation_task = asyncio.create_task(_validate_models_after_startup(app))
        app.state.sync_scheduler = None
        if config.sync.scheduler_enabled:
            app.state.sync_scheduler = SyncScheduler(
                app.state.db,
                app.state.sync_service,
                document_store=app.state.document_store,
            )
            await app.state.sync_scheduler.start()
        app.state.sync_worker = None
        app.state.evaluation_worker = None
        app.state.sync_worker_task = None
        if config.sync.worker_enabled:
            app.state.sync_worker = SourceSyncWorker(
                app.state.db,
                config,
                runtime_provider=runtime_provider,
                worker_id="embedded-admin-worker",
                workspace_id=workspace_id,
            )
            if config.agent_evaluation.worker_enabled:
                from apive.evals.offline_runtime import (
                    build_offline_evaluation_for_run,
                )
                from apive.evals.offline_worker import OfflineEvaluationWorker

                async def evaluation_factory(run):
                    return await build_offline_evaluation_for_run(
                        app.state.db,
                        config,
                        runtime_provider,
                        run,
                        document_store=app.state.document_store,
                    )

                app.state.evaluation_worker = OfflineEvaluationWorker(
                    app.state.db,
                    evaluation_factory=evaluation_factory,
                    worker_id="embedded-admin-evaluation-worker",
                    lease_seconds=config.agent_evaluation.worker_lease_seconds,
                )
            app.state.sync_worker_task = asyncio.create_task(
                _run_embedded_service_workers(
                    app.state.sync_worker,
                    app.state.evaluation_worker,
                    poll_seconds=min(
                        config.sync.worker_poll_seconds,
                        config.agent_evaluation.worker_poll_seconds,
                    ),
                )
            )

        try:
            yield
        finally:
            for background_task in (
                app.state.model_validation_task,
                app.state.key_erasure_task,
                getattr(app.state, "sync_worker_task", None),
            ):
                if background_task is not None:
                    background_task.cancel()
                    try:
                        await background_task
                    except asyncio.CancelledError:
                        pass
            await app.state.model_settings.shutdown()
            if app.state.sync_scheduler is not None:
                await app.state.sync_scheduler.shutdown()
            await app.state.sync_service.shutdown()
            annotation_adapter = getattr(
                app.state,
                "langfuse_annotation_adapter",
                None,
            )
            if annotation_adapter is not None and hasattr(annotation_adapter, "shutdown"):
                await asyncio.to_thread(annotation_adapter.shutdown)
            if owned_db is not None:
                await owned_db.close()

    app = FastAPI(
        title="Apive Admin API",
        version="0.1.0",
        description="Management API for the Apive agent memory layer.",
        lifespan=lifespan,
        generate_unique_id_function=_operation_id,
    )
    _publish_setup_result_models(app)
    if db is not None:
        app.state.db = db
        app.state.sync_service = SyncService(
            db,
            config,
            runtime_provider=runtime_provider,
            workspace_id=workspace_id,
        )
        app.state.sync_worker = None
        app.state.evaluation_worker = None
        app.state.sync_worker_task = None
    app.state.config = config
    app.state.workspace_id = workspace_id
    app.state.document_store = document_store or LocalDocumentStore(config.storage.docs_path)
    app.state.runtime_provider = runtime_provider
    app.state.model_settings = ModelSettings(config, runtime_provider, listed_native_schema=listed_native_schema)
    app.state.principal_resolver = principal_resolver
    app.state.workspace_role_resolver = workspace_role_resolver
    app.state.maintenance_operator_resolver = maintenance_operator_resolver
    # A database the lifespan opens is its own job store, set there.
    app.state.local_agent_jobs = local_agent_jobs or db
    if serves_daemons and db is not None:
        app.state.local_agent_broker = db
        app.state.daemon_workspaces = OneWorkspace(workspace_id, db)
    app.state.langfuse_annotation_adapter = langfuse_annotation_adapter

    @app.middleware("http")
    async def resolve_workspace_context(request: Request, call_next):
        """Resolve the singleton workspace for every v1 data-plane request."""
        workspace_control_plane_paths = {
            "/api/v1/workspaces",
            "/api/v1/me/default-workspace",
        }
        if request.url.path.startswith("/api/v1/") and request.url.path not in workspace_control_plane_paths:
            current_workspace_id = str(request.app.state.workspace_id)
            requested_values = request.query_params.getlist("workspace_id")
            if len(requested_values) > 1:
                return JSONResponse(
                    status_code=400,
                    content={
                        "code": "invalid_workspace_selector",
                        "detail": "workspace_id may be supplied at most once.",
                    },
                )
            requested_workspace_id = requested_values[0].strip() if requested_values else None
            if requested_values and not requested_workspace_id:
                return JSONResponse(
                    status_code=400,
                    content={
                        "code": "invalid_workspace_selector",
                        "detail": "workspace_id must not be empty.",
                    },
                )
            if requested_workspace_id and requested_workspace_id != current_workspace_id:
                return JSONResponse(
                    status_code=404,
                    content={
                        "code": "workspace_not_found_or_inaccessible",
                        "detail": "Workspace not found or inaccessible.",
                    },
                )
            response = await call_next(request)
            response.headers["Apive-Workspace"] = current_workspace_id
            return response
        return await call_next(request)

    # -- CORS --
    # The loopback bind does not hold against the operator's own browser, so
    # only the configured origins may read responses. A wildcard answers every
    # origin and therefore never carries credentials.
    cors_origins = [origin.strip() for origin in config.server.cors_origins.split(",") if origin.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials="*" not in cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # -- Auth endpoints --
    auth_router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

    @auth_router.get("/jira-session", response_model=JiraSessionStatusResponse)
    async def get_jira_session(base_url: str, db: Database = Depends(get_db)):
        """Return redacted Jira browser-session status for a Jira origin."""
        try:
            status = await JiraAuthSessionService(db).get_status(base_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JiraSessionStatusResponse(**status)

    @auth_router.post("/jira-session", response_model=JiraSessionStatusResponse)
    async def upload_jira_session(
        req: JiraSessionUploadRequest,
        request: Request,
        db: Database = Depends(get_db),
        sync_service: SyncService = Depends(get_sync_service),
    ):
        """Store a client-captured Jira session cookie. The server validates it."""
        _require_secure_or_loopback(request)
        try:
            if req.confirm_principal_change:
                await _cancel_running_jira_browser_sources_for_origin(
                    db=db,
                    sync_service=sync_service,
                    base_url=req.base_url,
                )
            result = await JiraAuthSessionService(db).store_uploaded_session(
                base_url=req.base_url,
                cookie_header=req.cookie_header,
                browser=req.browser,
                confirm_principal_change=req.confirm_principal_change,
            )
        except JiraPrincipalChangedError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": JIRA_PRINCIPAL_CHANGED_CODE,
                    "message": str(exc),
                    "origin": exc.origin,
                    "old_principal_id": exc.old_principal_id,
                    "new_principal_id": exc.new_principal_id,
                },
            ) from exc
        except (JiraAuthSessionError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JiraSessionStatusResponse(**result)

    @auth_router.get("/jira-origins")
    async def list_jira_origins(db: Database = Depends(get_db)):
        """Known Jira origins: authenticated sessions plus configured sources."""
        origins = await browser_session.list_origins(db, "jira")
        return {"origins": origins}

    @auth_router.delete("/jira-session")
    async def forget_jira_session(base_url: str, db: Database = Depends(get_db)):
        """Delete the stored Jira session for an origin."""
        try:
            return await browser_session.forget(db, "jira", base_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @auth_router.post("/jira-session/expire")
    async def expire_jira_session(req: JiraSessionExpireRequest, db: Database = Depends(get_db)):
        """Mark a Jira session expired (the client found the browser session dead)."""
        try:
            await JiraAuthSessionService(db).mark_expired(req.base_url, req.error)
            return {"ok": True}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -- Exception handlers --

    @app.exception_handler(404)
    async def not_found_handler(request: Request, exc: HTTPException):
        return _json_error(404, str(exc.detail) if hasattr(exc, "detail") else "Not found")

    @app.exception_handler(500)
    async def server_error_handler(request: Request, exc: Exception):
        logger.exception("Unhandled server error")
        return _json_error(500, "Internal server error")

    @app.exception_handler(ReindexInProgress)
    @app.exception_handler(sqlite3.IntegrityError)
    async def refused_during_reindex_handler(request: Request, exc: Exception):
        """Answer a write the database refused during a rebuild of the vector index with its code."""
        if not is_reindex_refusal(exc):
            raise exc
        return JSONResponse(
            status_code=409,
            content={"detail": {"error": REINDEX_IN_PROGRESS, "message": REINDEX_IN_PROGRESS_MESSAGE}},
        )

    @app.exception_handler(GenerationModelUnavailable)
    async def generation_model_unavailable_handler(request: Request, exc: GenerationModelUnavailable):
        """Answer a sync that cannot start without a generation model with its code and reason."""
        return JSONResponse(status_code=409, content={"detail": {"error": exc.code, "message": str(exc)}})

    @app.exception_handler(EmbeddingIndexMismatch)
    @app.exception_handler(NoVectorIndex)
    async def waits_for_vector_index_handler(request: Request, exc: Exception):
        """Answer a write whose vector has no index to go to; it can be repeated once there is one."""
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "error": exc.code,
                    "message": (
                        "The vector index has to be rebuilt for the embedding model in use "
                        "before this change can be made."
                    ),
                }
            },
        )

    # -- Register routers --
    health_router = APIRouter(tags=["health"])
    document_router = APIRouter(prefix="/api/v1/documents", tags=["documents"])
    source_artifact_router = APIRouter(prefix="/api/v1/source-artifacts", tags=["source-artifacts"])
    source_unit_router = APIRouter(prefix="/api/v1/source-units", tags=["source-units"])
    passage_router = build_passage_router(get_db=get_db, get_config=get_config)
    # Search reads every corpus the app's engine holds; its path predates passages.
    search_router = APIRouter(prefix="/api/v1/memories", tags=["memories"])
    gene_router = APIRouter(prefix="/api/v1/genes", tags=["genes"])
    source_router = APIRouter(prefix="/api/v1/sources", tags=["sources"])
    evaluation_router = APIRouter(
        prefix="/api/v1/agent-evaluations",
        tags=["agent-evaluations"],
    )
    source_list_router = APIRouter(prefix="/api/v1/source-list", tags=["sources"])
    hook_router = APIRouter(prefix="/api/v1/hooks", tags=["hooks"])
    model_settings_router = build_model_settings_router(
        get_db=get_db,
        get_model_settings=get_model_settings,
    )
    projects_router = APIRouter(prefix="/api/v1/projects", tags=["projects"])
    # The jobs a workspace's Sources queue for a daemon; the daemon's own
    # routes are the host router's (apive.server.local_agent_host_api).
    local_agent_router = APIRouter(
        prefix="/api/v1/local-agent",
        tags=["local-agent"],
    )

    async def get_search_engine(request: Request, db: Database, config: AppConfig):
        from apive.storage.memory_records.audit import AuditContext, MemoryAuditLogger

        state = request.app.state
        engine = getattr(state, "memory_search_engine", None)
        if (
            engine is not None
            and getattr(engine, "serves_another_index", False)
            and time.monotonic() - getattr(state, "memory_search_engine_built_at", 0.0) > _SEARCH_ENGINE_REBUILD_S
        ):
            # The vector index was built with another embedding model than
            # this engine's. That model may be the one in use by now.
            engine = None
        if engine is None:
            runtime_provider = state.runtime_provider
            engine = await runtime_provider.build_search_engine(
                db,
                config,
                audit_logger=MemoryAuditLogger(db, default_context=AuditContext(actor_type="admin")),
            )
            state.memory_search_engine = engine
            state.memory_search_engine_built_at = time.monotonic()
        return engine

    # ===================================================================
    # 1. Health & Stats
    # ===================================================================

    @health_router.get(CAPABILITY_PATH)
    async def capabilities() -> JSONResponse:
        """Declare the origin-scoped OSS protocol contract."""
        return JSONResponse(
            capability_document(Edition.OSS),
            headers={
                "Cache-Control": "public, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @health_router.get("/api/v1/workspaces")
    async def list_workspaces(request: Request) -> dict[str, object]:
        """Return the single workspace exposed by a self-hosted runtime."""
        current_workspace_id = str(request.app.state.workspace_id)
        return {
            "workspaces": [
                {
                    "workspace_id": current_workspace_id,
                    "name": "Local workspace",
                    "role": "owner",
                    "status": "active",
                    "selectable": True,
                }
            ]
        }

    @health_router.get("/api/v1/health", response_model=HealthResponse)
    async def health(request: Request, db: Database = Depends(get_db)):
        """System health check through the active runtime provider."""
        runtime_provider = request.app.state.runtime_provider
        report = await runtime_provider.check_health(db, config)
        return HealthResponse(
            status=report.status,
            database=_runtime_component_to_response(report.database),
            vector_store=_runtime_component_to_response(report.vector_store),
            index_consistency=(
                _runtime_component_to_response(report.index_consistency) if report.index_consistency else None
            ),
            audit_failures=(_runtime_component_to_response(report.audit_failures) if report.audit_failures else None),
            genes={name: _runtime_component_to_response(component) for name, component in report.genes.items()},
            failed_items=(_runtime_component_to_response(report.failed_items) if report.failed_items else None),
            models=await model_health_response(request.app.state.model_settings, db),
        )

    @health_router.get("/api/v1/stats", response_model=StatsResponse)
    async def stats(db: Database = Depends(get_db)):
        """Overall system statistics: memory counts, entity counts, source counts."""
        # Memory counts by type
        type_counts: list[MemoryStatEntry] = []
        for mt in ["fact", "decision", "convention", "procedure"]:
            count = await db.count_memories(type=mt)
            type_counts.append(MemoryStatEntry(key=mt, count=count))

        # Memory counts by status
        status_counts: list[MemoryStatEntry] = []
        for st in ["active", "superseded", "retired", "pending_review"]:
            count = await db.count_memories(status=st)
            status_counts.append(MemoryStatEntry(key=st, count=count))

        total_memories = await db.count_memories()

        # Entity count
        entities = await db.get_all_entities()
        total_entities = len(entities)

        # Source count
        sources = await db.list_sources()
        total_sources = len(sources)

        return StatsResponse(
            total_memories=total_memories,
            memories_by_type=type_counts,
            memories_by_status=status_counts,
            total_entities=total_entities,
            total_sources=total_sources,
        )

    # ===================================================================
    # 1b. Source Document Artifacts
    # ===================================================================

    async def _readable_document_inputs(request: Request, db: Database, doc_id: str) -> list[SourceUnitInput]:
        """The stored copies of the Document from Sources the caller can read, most recently recorded first."""
        if await db.get_document(doc_id) is None:
            raise HTTPException(status_code=404, detail="Document not found")
        principal = resolve_request_principal(request)
        readable: list[SourceUnitInput] = []
        for unit_input in await db.list_document_source_unit_inputs(doc_id):
            source = await db.get_source(unit_input.source_id)
            if source is not None and source_is_discoverable(source, viewer_id=principal):
                readable.append(unit_input)
        return readable

    async def _document_artifact_input(
        request: Request,
        db: Database,
        doc_id: str,
        kind: str,
        artifact_store: DocumentArtifactStore,
        *,
        missing_detail: str,
    ) -> SourceUnitInput:
        """The most recently recorded readable copy whose object of this kind is still stored."""
        for unit_input in await _readable_document_inputs(request, db, doc_id):
            if select_stored_input_artifact(
                unit_input, kind, config, artifact_store, resource_path=document_resource_path(doc_id),
            ) is not None:
                return unit_input
        raise HTTPException(status_code=404, detail=missing_detail)

    async def _readable_source_unit_input(request: Request, db: Database, source_unit_id: str) -> SourceUnitInput:
        """The stored input of the Unit's current revision, when the caller can read its Source."""
        unit_input = await db.get_source_unit_input(source_unit_id)
        source = await db.get_source(unit_input.source_id) if unit_input is not None else None
        if (
            unit_input is None
            or source is None
            or not source_is_discoverable(source, viewer_id=resolve_request_principal(request))
        ):
            raise HTTPException(status_code=404, detail="Source Unit content not found")
        return unit_input

    def _artifact_manifest(
        unit_input: SourceUnitInput,
        doc: Any | None,
        *,
        resource_path: str,
        artifact_store: DocumentArtifactStore,
    ) -> dict[str, Any]:
        artifacts = list_stored_input_artifacts(
            unit_input, config, artifact_store, resource_path=resource_path,
        )
        return {
            "doc_id": unit_input.document_id,
            "source_id": unit_input.source_id,
            "source_unit_id": unit_input.source_unit_id,
            "title": doc.title if doc is not None else unit_input.item.title,
            "source_url": doc.source_url if doc is not None else unit_input.item.source_url,
            "artifacts": {kind: artifact.metadata() for kind, artifact in artifacts.items()},
        }

    def _stored_input_artifact_response(
        request: Request,
        unit_input: SourceUnitInput,
        kind: str,
        *,
        resource_path: str,
        artifact_store: DocumentArtifactStore,
        missing_detail: str,
    ) -> Response:
        artifact = select_stored_input_artifact(
            unit_input, kind, config, artifact_store, resource_path=resource_path,
        )
        if artifact is None:
            raise HTTPException(status_code=404, detail=missing_detail)
        content = b"" if request.method == "HEAD" else artifact_store.read_artifact(artifact.uri)
        return Response(
            content=content,
            media_type=artifact.media_type,
            headers={"Content-Disposition": _inline_content_disposition(artifact.filename)},
        )

    @document_router.get("/{doc_id}/artifacts")
    async def list_document_artifact_manifest(
        doc_id: str,
        request: Request,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """List service-readable artifacts of the newest readable copy of a Document that still has any."""
        resource_path = document_resource_path(doc_id)
        readable = await _readable_document_inputs(request, db, doc_id)
        if not readable:
            raise HTTPException(status_code=404, detail="Document artifact not found")
        unit_input = next(
            (
                candidate
                for candidate in readable
                if list_stored_input_artifacts(candidate, config, artifact_store, resource_path=resource_path)
            ),
            readable[0],
        )
        return _artifact_manifest(
            unit_input,
            await db.get_document(doc_id),
            resource_path=document_resource_path(doc_id),
            artifact_store=artifact_store,
        )

    @document_router.api_route("/{doc_id}/artifacts/{kind}", methods=["GET", "HEAD"])
    async def get_document_artifact(
        doc_id: str,
        kind: str,
        request: Request,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """Serve an explicit artifact kind of the newest stored copy of a Document that has it."""
        unit_input = await _document_artifact_input(
            request, db, doc_id, kind, artifact_store, missing_detail="Document artifact not found",
        )
        return _stored_input_artifact_response(
            request, unit_input, kind,
            resource_path=document_resource_path(doc_id),
            artifact_store=artifact_store,
            missing_detail="Document artifact not found",
        )

    @source_artifact_router.api_route(
        "/{observation_revision_id}",
        methods=["GET", "HEAD"],
    )
    async def get_source_artifact(
        observation_revision_id: str,
        request: Request,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """Serve one exact current Artifact revision under source access."""

        artifact = await db.get_source_artifact_revision(observation_revision_id)
        if artifact is None:
            raise HTTPException(status_code=404, detail="Source Artifact not found")
        source = await db.get_source(artifact.source_id)
        principal = resolve_request_principal(request)
        if (
            source is None
            or source.get("access_state") != "active"
            or (source.get("access_policy") == "private" and source.get("owner_user_id") != principal)
        ):
            raise HTTPException(status_code=404, detail="Source Artifact not found")
        stored = artifact_store.get_artifact(artifact.uri, artifact.media_type)
        if stored is None or stored.size_bytes is not None and stored.size_bytes != artifact.size_bytes:
            raise HTTPException(status_code=409, detail="Source Artifact integrity mismatch")
        headers = {
            "Content-Disposition": _inline_content_disposition(artifact.filename),
            "Content-Length": str(artifact.size_bytes),
            "ETag": f'"sha256:{artifact.sha256}"',
            "X-Content-SHA256": artifact.sha256,
        }
        if request.method == "HEAD":
            return Response(content=b"", media_type=artifact.media_type, headers=headers)
        return StreamingResponse(
            _verified_artifact_chunks(
                artifact_store,
                artifact.uri,
                expected_size=artifact.size_bytes,
                expected_sha256=artifact.sha256,
            ),
            media_type=artifact.media_type,
            headers=headers,
        )

    @document_router.api_route("/{doc_id}/content", methods=["GET", "HEAD"])
    async def get_document_content(
        doc_id: str,
        request: Request,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """Serve normalized source content through the API for Docker/SaaS clients."""
        unit_input = await _document_artifact_input(
            request, db, doc_id, "content", artifact_store, missing_detail="Document content artifact not found",
        )
        return _stored_input_artifact_response(
            request, unit_input, "content",
            resource_path=document_resource_path(doc_id),
            artifact_store=artifact_store,
            missing_detail="Document content artifact not found",
        )

    @document_router.api_route("/{doc_id}/pdf", methods=["GET", "HEAD"])
    async def get_document_pdf(
        doc_id: str,
        request: Request,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """Serve a stored source PDF through the API for Docker/SaaS clients."""
        unit_input = await _document_artifact_input(
            request, db, doc_id, "pdf", artifact_store, missing_detail="Document PDF artifact not found",
        )
        return _stored_input_artifact_response(
            request, unit_input, "pdf",
            resource_path=document_resource_path(doc_id),
            artifact_store=artifact_store,
            missing_detail="Document PDF artifact not found",
        )

    @source_unit_router.get("/{source_unit_id}/artifacts")
    async def list_source_unit_artifact_manifest(
        source_unit_id: str,
        request: Request,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """List service-readable artifacts of the stored input of one Source Unit."""
        unit_input = await _readable_source_unit_input(request, db, source_unit_id)
        return _artifact_manifest(
            unit_input,
            await db.get_document(unit_input.document_id),
            resource_path=source_unit_resource_path(source_unit_id),
            artifact_store=artifact_store,
        )

    @source_unit_router.api_route("/{source_unit_id}/artifacts/{kind}", methods=["GET", "HEAD"])
    async def get_source_unit_artifact(
        source_unit_id: str,
        kind: str,
        request: Request,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """Serve an explicit artifact kind of the stored input of one Source Unit."""
        unit_input = await _readable_source_unit_input(request, db, source_unit_id)
        return _stored_input_artifact_response(
            request, unit_input, kind,
            resource_path=source_unit_resource_path(source_unit_id),
            artifact_store=artifact_store,
            missing_detail="Source Unit artifact not found",
        )

    @source_unit_router.api_route("/{source_unit_id}/content", methods=["GET", "HEAD"])
    async def get_source_unit_content(
        source_unit_id: str,
        request: Request,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """Serve the normalized content one Source stored for its Unit."""
        unit_input = await _readable_source_unit_input(request, db, source_unit_id)
        return _stored_input_artifact_response(
            request, unit_input, "content",
            resource_path=source_unit_resource_path(source_unit_id),
            artifact_store=artifact_store,
            missing_detail="Source Unit content artifact not found",
        )

    @source_unit_router.api_route("/{source_unit_id}/pdf", methods=["GET", "HEAD"])
    async def get_source_unit_pdf(
        source_unit_id: str,
        request: Request,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """Serve the PDF one Source stored for its Unit."""
        unit_input = await _readable_source_unit_input(request, db, source_unit_id)
        return _stored_input_artifact_response(
            request, unit_input, "pdf",
            resource_path=source_unit_resource_path(source_unit_id),
            artifact_store=artifact_store,
            missing_detail="Source Unit PDF artifact not found",
        )

    # ===================================================================
    # 2. Memory Endpoints
    # ===================================================================

    @search_router.post("/search", response_model=MemorySearchResponse, response_model_exclude_unset=True)
    async def search_memories(
        req: MemorySearchRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        sync_service: SyncService = Depends(get_sync_service),
    ):
        """Rank the Source Passages and Memories the caller may see for one query.

        Each result row is an item: a passage with the Memories whose
        Evidence it holds, or a Memory alone. A query without words lists
        Memories by the Source and time facets instead. Local agent MCP
        proxies call this route.
        """
        from apive.storage.adapters.context import allowed_search_statuses
        from apive.storage.adapters.context import AccessScope

        try:
            engine = await get_search_engine(request, db, config)
            user_id = resolve_request_principal(request)
            if req.source_filter is not None and req.source_filter.source_ids:
                available = await db.list_searchable_source_ids_for_user(
                    req.source_filter.source_ids,
                    user_id,
                )
                if any(source_id not in available for source_id in req.source_filter.source_ids):
                    raise HTTPException(status_code=400, detail="unknown_or_unavailable_source_id")
            allowed_statuses = (
                (normalize_memory_status(req.status),)
                if req.status
                else allowed_search_statuses(req.include_superseded)
            )
            # `project-first` and `workspace` modes weight cross-project hits
            # but keep them visible at the predicate. `project` mode is the
            # only mode that narrows the workspace branch, and it narrows to
            # `{active_project, SHARED}` inside the predicate itself.
            scope = AccessScope(
                user_id=user_id,
                include_private=req.include_private,
                active_project=req.active_project,
                scope_mode=req.scope_mode,
                active_repo_identifier=req.active_repo_identifier,
            )
            result = await engine.search(
                query=req.query,
                scope=scope,
                memory=MemoryQuery(
                    memory_types=tuple(req.memory_types or ()),
                    entities=tuple(req.entities or ()),
                    intent=req.intent,
                    allowed_statuses=allowed_statuses,
                ),
                time_range=req.time_range.to_time_range() if req.time_range is not None else None,
                top_k=req.top_k,
                source_filter=(req.source_filter.to_source_filter() if req.source_filter is not None else None),
                offset=req.offset,
            )
            return {
                **_json_ready({key: value for key, value in result.items() if key != "results"}),
                "results": [_search_hit_detail(hit) for hit in result["results"]],
            }
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("Search failed: %s", e, exc_info=True)
            raise HTTPException(
                status_code=503,
                detail=f"Search unavailable: {e}",
            ) from e

    # -- Memory update (admin actions) --

    # ===================================================================
    # 3. Entity Endpoints
    # ===================================================================

    # ===================================================================
    # 4. Gene / Source Endpoints
    # ===================================================================

    @gene_router.get("", response_model=list[GeneMetadataResponse])
    async def list_genes():
        """List all available gene types from the registry."""
        genes = list_available_genes()
        return [
            GeneMetadataResponse(
                name=g.name,
                display_name=g.display_name,
                description=g.description,
                default_sync_interval_minutes=g.default_sync_interval_minutes,
                auth_method=g.auth_method,
                data_shape=g.data_shape,
                execution_kinds=list(g.execution_kinds),
                executors=_type_executors(g.name),
                device_location_fields=_type_device_location_fields(g.name),
                shares_site_token=_type_shares_site_token(g.name),
            )
            for g in genes
        ]

    @gene_router.get("/{name}/config-schema", response_model=GeneConfigSchemaResponse)
    async def get_gene_config_schema(name: str):
        """The form description of a source type, which the admin UI draws without per-type code.

        Besides what the Gene declares, each field says whether it is a scope
        field and whether it is a namespace field, from the type's descriptor.
        """
        if name not in GENE_REGISTRY:
            raise HTTPException(status_code=404, detail=f"Gene '{name}' not found")

        schema = GENE_REGISTRY[name].config_schema()
        descriptor = source_type_descriptor(name)
        scope_fields = set(descriptor.scope_fields)
        namespace_fields = set(descriptor.namespace_fields)

        def conditions(items: Iterable[ConfigCondition]) -> list[ConfigConditionResponse]:
            return [ConfigConditionResponse(field=c.field, values=list(c.values)) for c in items]

        return GeneConfigSchemaResponse(
            groups=[
                ConfigGroupResponse(
                    key=g.key,
                    label=g.label,
                    order=g.order,
                    description=g.description,
                    purpose=g.purpose,
                    panels=[ConfigPanelResponse(name=p.name, visible_when=conditions(p.visible_when)) for p in g.panels],
                )
                for g in schema.groups
            ],
            fields=[
                ConfigFieldResponse(
                    key=f.key,
                    label=f.label,
                    field_type=f.field_type.value,
                    required=f.required,
                    placeholder=f.placeholder,
                    help_text=f.help_text,
                    group=f.group,
                    order=f.order,
                    default=f.default,
                    choices=[
                        ConfigOptionResponse(
                            value=o.value,
                            label=o.label,
                            help_text=o.help_text,
                            visible_when=conditions(o.visible_when),
                        )
                        for o in f.choices
                    ],
                    visible_when=conditions(f.visible_when),
                    widget=f.widget,
                    advanced=f.advanced,
                    scope=f.key in scope_fields,
                    namespace=f.key in namespace_fields,
                    options=[o.value for o in f.choices],
                )
                for f in schema.fields
            ],
            project_field=schema.project_field,
        )

    @gene_router.post("/{name}/config-check", response_model=ConfigCheckResponse)
    async def check_gene_config(
        name: str,
        req: ConfigCheckRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """What saving this configuration would store and refuse, without saving it.

        It runs save's own steps (``complete`` and every configuration check)
        on a copy, and writes nothing: no Source, no inbox, no encrypted
        secret. ``derived`` holds the declared non-secret fields whose
        effective value the steps change, such as the page tree a pasted
        Confluence page URL names; ``facts`` states what the type can tell
        about the configuration; ``issues`` holds every refusal;
        ``suggested_name`` names a new Source from what it reads. With
        ``source_id``, the stored configuration completes the copy as it does
        on update, and the caller needs the access that update needs.
        ``executor`` is where the save puts the Source, so a stored Source
        moving between the server and a device is checked against its new
        executor: a move to the server must carry the secrets the server
        requires.
        """
        if name not in GENE_REGISTRY:
            raise HTTPException(status_code=404, detail=f"Gene '{name}' not found")
        existing_config: dict[str, Any] | None = None
        executor = req.executor or SOURCE_EXECUTOR_SERVER
        if req.source_id:
            existing = await db.get_source(req.source_id)
            if not existing:
                raise HTTPException(status_code=404, detail="Source not found")
            _require_source_management(request, existing)
            _require_local_agent_connection_management(request, existing)
            if existing["type"] != name:
                raise HTTPException(status_code=400, detail="Config-check source type does not match the existing source")
            existing_config = existing["config"]
            executor = req.executor or source_executor(existing)

        submitted = copy.deepcopy(req.config)
        config = copy.deepcopy(req.config)
        issues: tuple[FieldIssue, ...] = ()
        try:
            config = _complete_source_config(name, config, req.source_id or "config-check", existing_config)
            _validate_source_config(name, config, existing_config=existing_config, executor=executor)
        except SourceConfigInvalid as exc:
            issues = exc.issues

        descriptor = source_type_descriptor(name)
        derived: dict[str, Any] = {}
        for field in GENE_REGISTRY[name].config_schema().fields:
            if field.field_type == ConfigFieldType.SECRET:
                continue
            before = comparison_string(effective_value(field, submitted, descriptor), field.field_type)
            after = comparison_string(effective_value(field, config, descriptor), field.field_type)
            if before != after:
                derived[field.key] = config.get(field.key)

        facts: list[tuple[str, str]] = []
        if descriptor.config.facts is not None:
            facts = descriptor.config.facts(config)
        return ConfigCheckResponse(
            derived=derived,
            facts=[ConfigFactResponse(label=label, value=value) for label, value in facts],
            issues=[FieldIssueResponse(key=issue.key, message=issue.message) for issue in issues],
            credential_site=token_site(name, config),
            suggested_name=_suggested_source_name(name, config, submitted),
        )

    @gene_router.post("/documentation_website/site-check", response_model=DocumentationSiteCheckResponse)
    async def check_documentation_site(req: DocumentationSiteCheckRequest):
        """Request a documentation site's URL from the server without credentials, and say how setup goes on.

        A server Source's setup asks it here; a My computer Source's setup
        runs the ``documentation_site_check`` job on the chosen computer
        instead, so a site reachable only there is checked from there. A URL
        that is not HTTPS answers 400 ``config_invalid`` on ``base_url``.
        """
        try:
            result = await check_site(req.url)
        except ValueError as exc:
            raise _config_invalid_response(SourceConfigInvalid([FieldIssue("base_url", str(exc))])) from exc
        return DocumentationSiteCheckResponse(**asdict(result))

    @gene_router.post("/{name}/preview-discovery", response_model=DiscoveryPreviewResponse)
    async def preview_gene_discovery(
        name: str,
        req: DiscoveryPreviewRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Preview the documents a source config would discover without saving it.

        Only the server's own connection can preview. ``executor`` is where
        the save puts the Source, so a stored device Source moving to the
        server previews with the configuration the form carries. A
        configuration that runs on a device answers 409
        ``device_preview_unavailable``, because the server never reaches a
        device Source's provider.
        """
        if name not in GENE_REGISTRY:
            raise HTTPException(status_code=404, detail=f"Gene '{name}' not found")

        preview_config = dict(req.config)
        existing: dict[str, Any] | None = None
        if req.source_id:
            existing = await db.get_source(req.source_id)
            if not existing:
                raise HTTPException(status_code=404, detail="Source not found")
            _require_source_management(request, existing)
            _require_local_agent_connection_management(request, existing)
            if existing["type"] != name:
                raise HTTPException(status_code=400, detail="Preview source type does not match the existing source")
        executor = req.executor or (source_executor(existing) if existing else SOURCE_EXECUTOR_SERVER)
        if executor == SOURCE_EXECUTOR_DEVICE:
            raise HTTPException(status_code=409, detail=DEVICE_PREVIEW_UNAVAILABLE)
        if existing:
            stored_config = decrypt_source_config_for_runtime(
                existing["config"],
                secret_fields=_source_secret_fields(name),
            )
            preview_config = {**stored_config, **preview_config}
        try:
            preview_config = _complete_snapshot_config(preview_config, existing["config"] if existing else None)
        except SourceConfigInvalid as exc:
            raise _config_invalid_response(exc) from exc

        gene = None
        try:
            _validate_source_config(name, preview_config)
            preview_config["_apive_preview_limit"] = req.limit + 1
            # Browser-session sources keep the cookie in the auth store, not the
            # source config. Inject it the same way a real sync does (no-op for
            # source types that do not use a browser session).
            await browser_session.inject_cookie_for_source(db, name, preview_config)
            gene = create_gene(name, preview_config, source_id=f"preview-{name}")
            await gene.authenticate()
            items: list[DiscoveryPreviewItemResponse] = []
            count = 0
            async for item in gene.discover(since=None):
                count += 1
                if len(items) < req.limit:
                    items.append(
                        DiscoveryPreviewItemResponse(
                            item_id=item.item_id,
                            title=item.title,
                            source_url=item.source_url,
                            last_modified=_dt_iso(item.last_modified),
                        )
                    )
                if count > req.limit:
                    break
        except SourceConfigInvalid as exc:
            raise _config_invalid_response(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except browser_session.BrowserSessionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Discovery preview failed for gene %s", name)
            raise HTTPException(status_code=502, detail=f"Discovery preview failed: {exc}") from exc
        finally:
            if gene is not None:
                await gene.close()

        return DiscoveryPreviewResponse(
            source_type=name,
            count=count,
            truncated=count > len(items),
            items=items,
        )

    @gene_router.post("/github_repo/browse-tree", response_model=GitHubRepoTreeResponse)
    async def browse_github_repo_tree(
        req: GitHubRepoTreeRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """List selectable repository paths for the GitHub Repository source UI.

        The tree is read with the Source's own client and TLS. A tree GitHub
        truncates is walked folder by folder within
        ``BROWSE_TREE_REQUEST_BUDGET`` requests; a larger repository answers
        400, and its paths are typed instead. A device Source answers 409
        ``device_preview_unavailable``, because the server never reaches a
        device Source's provider. With ``page_url``, a page of a GitHub Pages
        site that needs a sign-in, the answer also says where the site keeps
        its pages (``pages_source``), which setup suggests as the include path.
        """
        gene = None
        try:
            config = dict(req.config)
            if req.source_id:
                existing = await db.get_source(req.source_id)
                if not existing:
                    raise HTTPException(status_code=404, detail="Source not found")
                _require_source_management(request, existing)
                _require_local_agent_connection_management(request, existing)
                if existing["type"] != "github_repo":
                    raise ValueError("Repository browse source type does not match the existing source")
                if source_runs_on_device(existing):
                    raise HTTPException(status_code=409, detail=DEVICE_PREVIEW_UNAVAILABLE)
                stored_config = decrypt_source_config_for_runtime(
                    existing["config"],
                    secret_fields=_source_secret_fields("github_repo"),
                )
                config = {**stored_config, **config}
            _validate_source_config("github_repo", config)
            gene = cast(GitHubRepoGene, create_gene("github_repo", config, source_id="browse-github-repo"))
            await gene.authenticate()
            github = gene.github_api()
            ref = str(config.get("ref") or "").strip()
            if not ref:
                ref = await github.default_branch()
            entries = await github.tree(ref, max_requests=BROWSE_TREE_REQUEST_BUDGET)
            items = _github_repo_tree_items(
                entries,
                limit=req.limit,
                include_extensions=github_include_extensions(config),
            )
            pages_source = await gene.pages_source(req.page_url, entries) if req.page_url else None
        except HTTPException:
            raise
        except SourceConfigInvalid as exc:
            raise _config_invalid_response(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except GitHubTreeBudgetExceeded as exc:
            raise HTTPException(
                status_code=400,
                detail=f"{exc} to browse. Type the folder or file paths to sync instead.",
            ) from exc
        except Exception as exc:
            logger.exception("GitHub Repository tree browse failed")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            if gene is not None:
                await gene.close()

        return GitHubRepoTreeResponse(
            ref=ref,
            count=len(items),
            truncated=len(items) > req.limit,
            items=items[: req.limit],
            pages_source=(
                GitHubRepoPagesSourceResponse(folder=pages_source.folder, page_file=pages_source.page_file)
                if pages_source is not None
                else None
            ),
        )

    @source_router.get("", response_model=SourceListResponse, response_model_exclude_unset=True)
    async def list_sources(
        request: Request,
        db: Database = Depends(get_db),
        sync_service: SyncService = Depends(get_sync_service),
    ):
        """List all configured sources with per-source memory counts and sync status."""
        sources = await list_source_admin_rows(
            db,
            sync_service=sync_service,
            viewer_id=resolve_request_principal(request),
            viewer_role=resolve_request_workspace_role(request),
            workspace_id=sync_service.workspace_id,
        )

        # Attach memory_count and sync status to each source
        jira_auth_service = JiraAuthSessionService(db)
        viewer_id = resolve_request_principal(request)
        owner_devices: dict[str, list[LocalAgentDevice]] = {}
        server_contracts = declared_acquisition_contracts()
        now = datetime.now(timezone.utc)
        source_names = {str(s["id"]): str(s.get("name") or "") for s in sources}
        for s in sources:
            site = token_site(str(s["type"]), s.get("config") or {})
            s["execution"] = {**s["execution"], "credential_site": site}
            if source_runs_on_device(s):
                owner = execution_owner_user_id(s) or ""
                if owner not in owner_devices:
                    owner_devices[owner] = await _job_store(request).list_local_agent_devices(owner) if owner else []
                credential = (
                    "browser_session"
                    if signs_in_with_browser_session(str(s["type"]), s.get("config") or {})
                    else "secret"
                )
                device, connection = device_source_readiness(
                    source_id=str(s["id"]),
                    source_type=str(s["type"]),
                    execution_device_id=s.get("execution_device_id"),
                    devices=owner_devices[owner],
                    server_contracts=server_contracts,
                    server_version=installed_version(),
                    now=now,
                    reveal_device=owner == viewer_id,
                    credential=credential,
                    credential_site=site,
                    source_names=source_names,
                )
                s["execution"] = {**s["execution"], "device": device}
                s["connection_status"] = connection
            original_config = s.get("config", {})
            auth_mode = jira_auth_mode(original_config) if s["type"] == "jira" else None
            if s.get("capabilities", {}).get("can_configure"):
                s["config"] = redact_source_config(
                    original_config,
                    secret_fields=_source_secret_fields(s["type"]),
                    validate_encryption=True,
                )
                s["config"] = _public_source_config(s["type"], s["config"])
            else:
                s["config"] = {}
            if s.get("scope_transition") is not None:
                s["scope_transition"] = _viewed_scope_transition(s, s["scope_transition"])
            if (
                s["type"] == "jira"
                and auth_mode == JIRA_AUTH_MODE_COOKIE
                and not source_runs_on_device(s)
                and s.get("capabilities", {}).get("can_configure_connection")
            ):
                try:
                    session = await jira_auth_service.get_status(str(s.get("config", {}).get("base_url") or ""))
                    s["connection_status"] = connection_status_from_browser_session(session)
                except ValueError:
                    s["connection_status"] = {
                        "state": "action_required",
                        "reason": "configuration",
                    }

        return {"data": sources}

    @source_router.get("/image-documents", response_model=ImageDocumentsResponse)
    async def count_image_documents(
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Count the current Documents with an image a model can read, in the Sources the caller can reprocess."""
        documents = await image_documents_by_source(
            db,
            viewer_id=resolve_request_principal(request),
            viewer_role=resolve_request_workspace_role(request),
        )
        return ImageDocumentsResponse(
            document_count=sum(len(ids) for ids in documents.values()),
            source_count=len(documents),
        )

    @source_router.post("/image-documents/reprocess", status_code=202, response_model=ImageDocumentsReprocessResponse)
    async def reprocess_image_documents(
        request: Request,
        db: Database = Depends(get_db),
        source_runs: SourceRuns = Depends(get_source_runs),
    ):
        """Queue a reprocess of the Documents with an image, one run per Source.

        It is what a model that newly reads images needs, since a sync reads only
        Documents that changed. A Source whose run cannot be queued now, such as
        one with a run already pending, is reported and left as it is. A queued
        Document that cannot be reprocessed from what was stored is recorded as
        a failed item of its run.
        """
        documents = await image_documents_by_source(
            db,
            viewer_id=resolve_request_principal(request),
            viewer_role=resolve_request_workspace_role(request),
        )
        queued_documents = 0
        queued_sources = 0
        unqueued: list[UnqueuedSource] = []
        for source_id, document_ids in documents.items():
            if await db.get_open_projection_scope_transition(source_id) is not None:
                unqueued.append(UnqueuedSource(source_id=source_id, reason="projection_scope_transition_open"))
                continue
            source = await db.get_source(source_id)
            if source is None:
                unqueued.append(UnqueuedSource(source_id=source_id, reason="source_missing"))
                continue
            try:
                await source_runs.reprocess(source, document_ids, requested_by=resolve_request_principal(request))
            except SourcePausedError:
                unqueued.append(UnqueuedSource(source_id=source_id, reason="source_paused"))
                continue
            except SourceNotActiveError:
                unqueued.append(UnqueuedSource(source_id=source_id, reason="source_not_active"))
                continue
            except SourceActivityConflict:
                unqueued.append(UnqueuedSource(source_id=source_id, reason="source_busy"))
                continue
            except SourceCollectionUnavailable:
                unqueued.append(UnqueuedSource(source_id=source_id, reason="source_device_missing"))
                continue
            except SourceSyncBoundaryError:
                unqueued.append(UnqueuedSource(source_id=source_id, reason="source_not_synced"))
                continue
            except ValueError:
                unqueued.append(UnqueuedSource(source_id=source_id, reason="source_missing"))
                continue
            queued_documents += len(document_ids)
            queued_sources += 1
        return ImageDocumentsReprocessResponse(
            document_count=queued_documents, source_count=queued_sources, unqueued=unqueued,
        )

    async def _searchable_source_rows(
        request: Request,
        db: Database,
        *,
        sync_service: SyncService,
    ) -> list[dict[str, Any]]:
        rows = await list_source_admin_rows(
            db,
            sync_service=sync_service,
            viewer_id=resolve_request_principal(request),
            viewer_role=resolve_request_workspace_role(request),
            workspace_id=sync_service.workspace_id,
        )
        searchable: list[dict[str, Any]] = []
        for row in rows:
            source_id = str(row.get("id") or "")
            if not source_id or row.get("status") != "active" or not row.get("enabled_for_me", False):
                continue
            searchable.append(
                {
                    "source_id": source_id,
                    "name": row.get("name") or "",
                    "type": row.get("type") or "",
                    "status": row.get("status") or "",
                    "doc_count": int(row.get("doc_count") or 0),
                    "memory_count": int(row.get("memory_count") or 0),
                    "last_synced_at": row.get("last_sync"),
                }
            )
        return searchable

    @source_router.get("/searchable")
    async def list_searchable_sources(
        request: Request,
        db: Database = Depends(get_db),
        sync_service: SyncService = Depends(get_sync_service),
    ):
        """List search-eligible sources for MCP/source-id discovery."""
        return {"data": await _searchable_source_rows(request, db, sync_service=sync_service)}

    def _online_evaluation_truncated(events: Sequence[object], assessments: Sequence[object]) -> bool:
        return ONLINE_EVALUATION_ROW_LIMIT in (len(events), len(assessments))

    def _online_evaluation_window(days: int) -> tuple[datetime, datetime]:
        if not 1 <= days <= 90:
            raise HTTPException(status_code=400, detail="days must be between 1 and 90")
        occurred_to = datetime.now(timezone.utc)
        return occurred_to - timedelta(days=days), occurred_to

    async def _online_evaluation_rows(
        db: Database,
        *,
        principal: str,
        occurred_from: datetime,
        occurred_to: datetime,
        source_id: str | None = None,
        source_type: str | None = None,
    ):
        from apive.evals.agent_evaluation import (
            AgentAssessmentQuery,
            AgentRuntimeEventQuery,
        )

        events = await db.list_agent_runtime_events(
            AgentRuntimeEventQuery(
                occurred_from=occurred_from,
                occurred_to=occurred_to,
                requesting_user_id=principal,
                include_private=True,
                source_id=source_id,
                source_type=source_type,
                newest_first=True,
                limit=ONLINE_EVALUATION_ROW_LIMIT,
            )
        )
        assessments = await db.list_agent_assessments(
            AgentAssessmentQuery(
                occurred_from=occurred_from,
                occurred_to=occurred_to,
                requesting_user_id=principal,
                include_private=True,
                source_id=source_id,
                newest_first=True,
                limit=ONLINE_EVALUATION_ROW_LIMIT,
            )
        )
        return events, assessments

    @evaluation_router.get("/online-overview", response_model=WorkspaceAgentEvaluationResponse)
    async def get_workspace_agent_evaluation(
        request: Request,
        days: int = 1,
        source_id: str | None = None,
        source_type: str | None = None,
        db: Database = Depends(get_db),
    ):
        """Return one authorized workspace evaluation overview."""

        from apive.evals.agent_evaluation import (
            build_workspace_online_evaluation_view,
        )

        occurred_from, occurred_to = _online_evaluation_window(days)
        principal = resolve_request_principal(request)
        discoverable_sources = [
            source
            for source in await db.list_sources()
            if source_is_discoverable(source, viewer_id=principal)
        ]
        available_source_types = sorted(
            {
                str(source.get("type") or "unknown")
                for source in discoverable_sources
            }
        )
        if source_id is not None:
            selected = [
                source
                for source in discoverable_sources
                if str(source.get("id") or "") == source_id
            ]
            if not selected:
                raise HTTPException(status_code=404, detail="Source not found")
            discoverable_sources = selected
        if source_type is not None:
            discoverable_sources = [
                source
                for source in discoverable_sources
                if str(source.get("type") or "") == source_type
            ]
        events, assessments = await _online_evaluation_rows(
            db,
            principal=principal,
            occurred_from=occurred_from,
            occurred_to=occurred_to,
            source_id=source_id,
            source_type=source_type,
        )
        view = build_workspace_online_evaluation_view(
            discoverable_sources,
            events,
            assessments,
        )
        summary = dict(view["summary"])
        summary["truncated"] = _online_evaluation_truncated(events, assessments)
        summary["row_limit"] = ONLINE_EVALUATION_ROW_LIMIT
        return {
            "scope": {
                "kind": "workspace",
                "source_id": source_id,
                "source_type": source_type,
            },
            "window": {
                "from": occurred_from.isoformat(),
                "to": occurred_to.isoformat(),
                "days": days,
            },
            "summary": summary,
            "coverage": view["coverage"],
            "issue_groups": view["issue_groups"],
            "available_source_types": available_source_types,
            "sources": view["sources"],
            "runtime_events": view["runtime_events"],
            "assessments": view["assessments"],
        }

    # Deprecated (admin-ui-v1): only the V1 per-source evaluation dialog calls
    # this route, and V1 never renders that dialog. The admin UI reads
    # GET /agent-evaluations/online-overview, scoped by source_id; this route
    # is removed with the V1 admin UI.
    @source_router.get("/{source_id}/agent-evaluation", deprecated=True)
    async def get_source_agent_evaluation(
        source_id: str,
        request: Request,
        days: int = 30,
        db: Database = Depends(get_db),
    ):
        """Return a bounded, authorized online-assessment view for one Source."""

        from apive.evals.agent_evaluation import build_source_online_evaluation_view

        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)
        occurred_from, occurred_to = _online_evaluation_window(days)
        principal = resolve_request_principal(request)
        events, assessments = await _online_evaluation_rows(
            db,
            principal=principal,
            occurred_from=occurred_from,
            occurred_to=occurred_to,
            source_id=source_id,
        )
        view = build_source_online_evaluation_view(events, assessments)
        summary = dict(view["summary"])
        summary["truncated"] = _online_evaluation_truncated(events, assessments)
        summary["row_limit"] = ONLINE_EVALUATION_ROW_LIMIT
        return {
            "source_id": source_id,
            "window": {
                "from": occurred_from.isoformat(),
                "to": occurred_to.isoformat(),
                "days": days,
            },
            "summary": summary,
            "coverage": view["coverage"],
            "issue_groups": view["issue_groups"],
            "runtime_events": view["runtime_events"],
            "assessments": view["assessments"],
        }

    async def _require_evaluation_result_management(
        result_id: str,
        request: Request,
        db: Database,
    ) -> None:
        result = await db.get_agent_evaluation_result(result_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Evaluation result not found")
        case = await db.get_agent_evaluation_case(result.case_id)
        if case is None:
            raise HTTPException(status_code=404, detail="Evaluation case not found")
        source = await db.get_source(case.source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_management(request, source)

    def _langfuse_annotation_exchange(
        request: Request,
        db: Database,
    ):
        from apive.evals.external_annotation import (
            ExternalAnnotationExchange,
            LangfuseAnnotationAdapter,
        )
        from apive.evals.offline_evaluation import OfflineAgentEvaluation

        adapter = getattr(request.app.state, "langfuse_annotation_adapter", None)
        if adapter is None:
            adapter = LangfuseAnnotationAdapter.from_env()
            request.app.state.langfuse_annotation_adapter = adapter
        return ExternalAnnotationExchange(
            db,
            OfflineAgentEvaluation(db, executors={}),
            adapter,
        )

    @evaluation_router.post("/annotation-policies/langfuse")
    async def approve_langfuse_annotation_policy(
        body: AgentEvaluationLangfusePolicyRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Approve one exact Source-to-queue protected-content disclosure."""

        from apive.evals.offline_evaluation import (
            OfflineAgentEvaluation,
            agent_evaluation_content_policy_to_payload,
        )

        source = await db.get_source(body.source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_management(request, source)
        try:
            policy = await OfflineAgentEvaluation(db, executors={}).approve_langfuse_human_calibration_content(
                source_id=body.source_id,
                policy_version=body.policy_version,
                queue_id=body.queue_id,
                approved_by=resolve_request_principal(request),
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return agent_evaluation_content_policy_to_payload(policy)

    @evaluation_router.post("/annotations/langfuse/export")
    async def export_langfuse_annotation(
        body: AgentEvaluationLangfuseExportRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Export one blinded task while retaining content-free durable state."""

        from apive.evals.offline_evaluation import external_annotation_task_to_payload

        await _require_evaluation_result_management(body.result_id, request, db)
        principal = resolve_request_principal(request)
        try:
            task = await _langfuse_annotation_exchange(request, db).export(
                result_id=body.result_id,
                content_policy_id=body.content_policy_id,
                criterion=body.criterion,
                rubric_version=body.rubric_version,
                actor_user_id=principal,
                provider_reviewer_id=body.provider_reviewer_id,
                queue_id=body.queue_id,
                score_config_id=body.score_config_id,
                lease_owner=f"api:{uuid.uuid4().hex}",
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            status = 409 if "leased" in str(exc) or "ambiguous" in str(exc) else 503
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Langfuse annotation export failed")
            raise HTTPException(status_code=502, detail="Langfuse annotation export failed") from exc
        return external_annotation_task_to_payload(task)

    @evaluation_router.get("/annotations/langfuse/{task_id}")
    async def get_langfuse_annotation_task(
        task_id: str,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Return one authorized content-free annotation bridge record."""

        from apive.evals.offline_evaluation import external_annotation_task_to_payload

        task = await db.get_external_annotation_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Annotation task not found")
        await _require_evaluation_result_management(task.result_id, request, db)
        return external_annotation_task_to_payload(task)

    @evaluation_router.post("/annotations/langfuse/{task_id}/import")
    async def import_langfuse_annotation(
        task_id: str,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Import one completed reviewer Score as an immutable assessment."""

        from apive.evals.offline_evaluation import external_annotation_task_to_payload

        task = await db.get_external_annotation_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Annotation task not found")
        await _require_evaluation_result_management(task.result_id, request, db)
        try:
            imported = await _langfuse_annotation_exchange(request, db).import_completed(
                task_id=task_id,
                submitted_by=resolve_request_principal(request),
                lease_owner=f"api:{uuid.uuid4().hex}",
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RuntimeError as exc:
            status = 409 if "leased" in str(exc) else 503
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Langfuse annotation import failed")
            raise HTTPException(status_code=502, detail="Langfuse annotation import failed") from exc
        return external_annotation_task_to_payload(imported)

    @evaluation_router.post("/relation-cases/seed")
    async def seed_relation_evaluation_cases(
        body: CrossSourceReviewLabelsRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Pin decided Cross-Source Conflict Reviews as labeled cases and freeze their cohort."""

        from apive.evals.memory_relation_cases import seed_memory_relation_cases
        from apive.evals.offline_evaluation import OfflineAgentEvaluation

        actor = _require_maintenance_operator(request)
        try:
            report = await seed_memory_relation_cases(
                db,
                OfflineAgentEvaluation(db, executors={}),
                actor=actor,
                label_overrides=body.label_overrides,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "cohort_id": report.cohort_id,
            "pinned_case_count": report.pinned_case_count,
            "label_counts": dict(report.label_counts),
            "skipped": dict(report.skipped),
        }

    @evaluation_router.post("/relation-group-cases/seed")
    async def seed_relation_group_evaluation_cases(
        body: RelationGroupCasesSeedRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Pin labelled discovery groups as relation group cases and freeze their cohort.

        The server reads every Memory and its classifier input itself; the
        request carries Memory ids, labels and the content hashes the labels
        were made for only.
        """

        from apive.evals.memory_relation_cases import (
            RelationGroupLabels,
            seed_memory_relation_group_cases,
        )
        from apive.evals.offline_evaluation import OfflineAgentEvaluation

        actor = _require_maintenance_operator(request)
        try:
            report = await seed_memory_relation_group_cases(
                db,
                OfflineAgentEvaluation(db, executors={}),
                groups=[
                    RelationGroupLabels(
                        challenger_memory_id=group.challenger_memory_id,
                        candidate_memory_ids=tuple(group.candidate_memory_ids),
                        labels=group.labels,
                        content_hashes=group.content_hashes,
                    )
                    for group in body.groups
                ],
                labelled_by=body.labelled_by,
                actor=actor,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "cohort_id": report.cohort_id,
            "pinned_group_count": report.pinned_group_count,
            "candidate_count": report.candidate_count,
            "labelled_pair_count": report.labelled_pair_count,
            "label_counts": dict(report.label_counts),
            "skipped": dict(report.skipped),
            "skipped_groups": dict(report.skipped_groups),
        }

    @evaluation_router.post("/derivation-cases/seed")
    async def seed_derivation_evaluation_cases(
        body: DerivationCasesSeedRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Pin a derivation of each named Document as a case and freeze their cohort."""

        from apive.evals.offline_evaluation import (
            AgentEvaluationPopulation,
            AgentEvaluationRole,
            OfflineAgentEvaluation,
        )
        from apive.evals.source_unit_derivation_cases import (
            DerivationCaseRequest as PinRequest,
            seed_source_unit_derivation_cases,
        )

        actor = _require_maintenance_operator(request)
        try:
            report = await seed_source_unit_derivation_cases(
                db,
                OfflineAgentEvaluation(db, executors={}),
                requests=[
                    PinRequest(
                        doc_id=case.doc_id,
                        source_id=case.source_id,
                        title=case.title,
                        derivation_id=case.derivation_id,
                        rubric=case.rubric,
                        population=AgentEvaluationPopulation(case.population),
                    )
                    for case in body.cases
                ],
                role=AgentEvaluationRole(body.role),
                selection_policy_version=body.selection_policy_version,
                actor=actor,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "cohort_id": report.cohort_id,
            "cases": [
                {
                    "doc_id": case.doc_id,
                    "case_id": case.case_id,
                    "ground_truth_revision_id": case.ground_truth_revision_id,
                    "population": case.population.value,
                }
                for case in report.cases
            ],
            "skipped": {reason: list(doc_ids) for reason, doc_ids in report.skipped.items()},
        }

    @evaluation_router.post("/support-cases/seed")
    async def seed_support_evaluation_cases(
        body: SupportCasesSeedRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Pin an applied update of each named Document as a Support case and freeze their cohort."""

        from apive.evals.offline_evaluation import (
            AgentEvaluationPopulation,
            AgentEvaluationRole,
            OfflineAgentEvaluation,
        )
        from apive.evals.source_unit_support_cases import (
            SupportCaseRequest as PinRequest,
            seed_source_unit_support_cases,
        )

        actor = _require_maintenance_operator(request)
        try:
            report = await seed_source_unit_support_cases(
                db,
                OfflineAgentEvaluation(db, executors={}),
                requests=[
                    PinRequest(
                        doc_id=case.doc_id,
                        source_id=case.source_id,
                        title=case.title,
                        derivation_id=case.derivation_id,
                        rubric=case.rubric,
                        population=AgentEvaluationPopulation(case.population),
                    )
                    for case in body.cases
                ],
                role=AgentEvaluationRole(body.role),
                selection_policy_version=body.selection_policy_version,
                actor=actor,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "cohort_id": report.cohort_id,
            "cases": [
                {
                    "doc_id": case.doc_id,
                    "derivation_id": case.derivation_id,
                    "case_id": case.case_id,
                    "ground_truth_revision_id": case.ground_truth_revision_id,
                    "population": case.population.value,
                }
                for case in report.cases
            ],
            "skipped": {reason: list(labels) for reason, labels in report.skipped.items()},
        }

    @evaluation_router.post("/reconciliation-cases/seed")
    async def seed_reconciliation_evaluation_cases(
        body: ReconciliationCasesSeedRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Import each hand-written situation as a reconciliation case and freeze their cohort."""

        from apive.evals.offline_evaluation import (
            AgentEvaluationPopulation,
            AgentEvaluationRole,
            OfflineAgentEvaluation,
        )
        from apive.evals.reconciliation_cases import (
            ReconciliationCaseRequest as ImportRequest,
            seed_reconciliation_cases,
        )

        actor = _require_maintenance_operator(request)
        try:
            report = await seed_reconciliation_cases(
                db,
                OfflineAgentEvaluation(db, executors={}),
                requests=[
                    ImportRequest(
                        doc_id=case.doc_id,
                        source_id=case.source_id,
                        title=case.title,
                        input=case.input,
                        rubric=case.rubric,
                        population=AgentEvaluationPopulation(case.population),
                    )
                    for case in body.cases
                ],
                role=AgentEvaluationRole(body.role),
                selection_policy_version=body.selection_policy_version,
                actor=actor,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "cohort_id": report.cohort_id,
            "cases": [
                {
                    "doc_id": case.doc_id,
                    "case_id": case.case_id,
                    "ground_truth_revision_id": case.ground_truth_revision_id,
                    "population": case.population.value,
                }
                for case in report.cases
            ],
            "skipped": {reason: list(labels) for reason, labels in report.skipped.items()},
        }

    @evaluation_router.post("/runs", status_code=202)
    async def admit_agent_evaluation_run(
        body: AgentEvaluationRunCreateRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
    ):
        """Admit one idempotent run; execution remains worker-owned.

        A candidate manifest without ``code_revision`` is pinned to the release
        this server runs, the code its worker replays the cohort with, so a run
        admitted after a deployment is a new run rather than the earlier one.
        One without ``model`` is pinned to the route of the generation model in
        use. The run pins the expectation judge this deployment configures, if
        any; its decisions are advisory.
        """

        from apive.evals.offline_evaluation import (
            OfflineAgentEvaluation,
            SemanticJudgeSpec,
            agent_evaluation_run_execution_to_payload,
            agent_evaluation_run_to_payload,
        )
        from apive.evals.offline_runtime import configured_expectation_judge
        from apive.release import current_release
        from apive.runtime import resolve_models

        pins: dict[str, object] = {"code_revision": current_release()}
        if "model" not in body.candidate_manifest:
            generation = (await resolve_models(db, config)).generation
            if generation is not None:
                pins["model"] = generation.route
        try:
            semantic_judge = (
                SemanticJudgeSpec.from_manifest(body.semantic_judge)
                if body.semantic_judge is not None
                else None
            )
            expectation_judge = configured_expectation_judge(config)
            run, execution = await OfflineAgentEvaluation(db, executors={}).admit_run(
                cohort_id=body.cohort_id,
                candidate_manifest={**pins, **body.candidate_manifest},
                evaluator_suite=body.evaluator_suite,
                evaluator_version=body.evaluator_version,
                created_by=resolve_request_principal(request),
                semantic_judge_spec=semantic_judge,
                expectation_judge_spec=expectation_judge[0] if expectation_judge is not None else None,
                replicate_count=body.replicate_count,
                baseline_run_id=body.baseline_run_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "run": agent_evaluation_run_to_payload(run),
            "execution": (
                agent_evaluation_run_execution_to_payload(execution)
                if execution is not None
                else None
            ),
        }

    @evaluation_router.get("/runs/{run_id}")
    async def get_agent_evaluation_run(
        run_id: str,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Return one authorized, content-free run status and report."""

        from apive.evals.offline_evaluation import (
            OfflineAgentEvaluation,
            agent_evaluation_report_public_payload,
        )

        evaluation = OfflineAgentEvaluation(db, executors={})
        try:
            report = await evaluation.read_report(
                run_id,
                requesting_user_id=resolve_request_principal(request),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        execution = await db.get_agent_evaluation_run_execution(run_id)
        return agent_evaluation_report_public_payload(report, execution)

    @evaluation_router.get("/runs/{run_id}/case-outputs")
    async def get_agent_evaluation_case_outputs(
        run_id: str,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Return each case's pinned input, accepted rubric and candidate output for failure analysis."""

        from apive.evals.offline_evaluation import (
            OfflineAgentEvaluation,
            agent_evaluation_case_outputs_payload,
        )

        actor = _require_maintenance_operator(request)
        try:
            outputs = await OfflineAgentEvaluation(db, executors={}).read_case_outputs(
                run_id,
                requesting_user_id=actor,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return agent_evaluation_case_outputs_payload(run_id, outputs)

    @source_router.get("/{source_id}/memory-lifecycle")
    async def get_source_memory_lifecycle(
        source_id: str,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Return independent scope transition, review, and delivery axes."""

        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_management(request, source)
        reviews = await db.list_lifecycle_reviews(source_id)
        vector_tasks = await db.list_lifecycle_vector_tasks(source_id=source_id, limit=200)
        scope_transitions = await db.list_projection_scope_transitions(source_id)
        return {
            "source_id": source_id,
            "scope_transitions": [
                {
                    "id": transition.id,
                    "previous_scope": dict(transition.previous_scope),
                    "target_scope": dict(transition.target_scope),
                    "status": transition.status.value,
                    "run_id": transition.run_id,
                    "error": transition.error,
                    "created_at": transition.created_at,
                    "updated_at": transition.updated_at,
                    "completed_at": transition.completed_at,
                }
                for transition in scope_transitions
            ],
            "reviews": [
                {
                    "id": review.id,
                    "lifecycle_plan_id": review.lifecycle_plan_id,
                    "incumbent_memory_id": review.incumbent_memory_id,
                    "status": review.status.value,
                    "staged_evidence": dict(review.staged_evidence),
                    "reason": review.reason,
                    "review_note": review.review_note,
                    "reviewer": review.reviewer,
                    "presentation": present_lifecycle_review(
                        staged_evidence=review.staged_evidence,
                        reason=review.reason,
                    ).to_dict(),
                    "created_at": review.created_at,
                    "resolved_at": review.resolved_at,
                }
                for review in reviews
            ],
            "vector_outbox": [
                {
                    "id": task.id,
                    "lifecycle_plan_id": task.lifecycle_plan_id,
                    "memory_id": task.memory_id,
                    "operation": task.operation.value,
                    "status": task.status.value,
                    "attempts": task.attempts,
                    "error": task.error,
                }
                for task in vector_tasks
            ],
        }

    @source_router.get("/{source_id}/projects", response_model=SourceProjectsResponse)
    async def list_source_projects(
        source_id: str,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """List project buckets observed for one source."""
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)

        projects = [
            SourceProjectResponse(
                project=str(row["project"]),
                document_count=int(row["document_count"]),
                memory_count=int(row["memory_count"]),
                last_observed_at=row.get("last_observed_at"),
            )
            for row in await db.list_source_projects(
                source_id,
                include_private=True,
                owner_user_id=resolve_request_principal(request),
            )
        ]

        return SourceProjectsResponse(source_id=source_id, projects=projects)

    @source_router.get("/{source_id}/projects/resolved", response_model=ResolvedProjectsResponse)
    async def list_source_resolved_projects(
        source_id: str,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """List the resolved `project_key` distribution for one source.

        Reflects where the project resolver actually placed writes under
        the source's current `project_binding`. The sibling
        `/projects` endpoint reports the raw `documents.space_or_project`
        observed during sync, before resolution.
        """
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)

        rows = await db.list_resolved_projects_for_source(
            source_id,
            include_private=True,
            owner_user_id=resolve_request_principal(request),
        )
        projects = [ResolvedProjectResponse(project_key=key, memory_count=count) for key, count in rows]
        return ResolvedProjectsResponse(source_id=source_id, projects=projects)

    @source_router.put("/{source_id}/subscription", response_model=SourceSubscriptionChangeResponse)
    async def set_source_subscription(
        request: Request,
        source_id: str,
        req: SourceSubscriptionRequest,
        db: Database = Depends(get_db),
    ):
        """Set the caller's per-source subscription preference."""
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)
        await db.set_source_subscription(
            source_id,
            resolve_request_principal(request),
            req.enabled,
        )
        return {
            "ok": True,
            "source_id": source_id,
            "subscription": {"enabled": req.enabled},
        }

    @source_router.put("/{source_id}/pin", response_model=SourcePinResponse)
    async def pin_source_for_viewer(
        request: Request,
        source_id: str,
        db: Database = Depends(get_db),
    ):
        """Pin one source in the authenticated viewer's Source List."""
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)
        await db.set_source_pinned_for_user(
            source_id,
            resolve_request_principal(request),
            True,
        )
        return {"source_id": source_id, "pinned": True}

    @source_router.delete("/{source_id}/pin", response_model=SourcePinResponse)
    async def unpin_source_for_viewer(
        request: Request,
        source_id: str,
        db: Database = Depends(get_db),
    ):
        """Unpin one source in the authenticated viewer's Source List."""
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)
        await db.set_source_pinned_for_user(
            source_id,
            resolve_request_principal(request),
            False,
        )
        return {"source_id": source_id, "pinned": False}

    async def _source_access_transition_service(
        db: Database,
        config: AppConfig,
        runtime_provider: RuntimeProvider,
        sync_service: SyncService,
    ) -> SourceAccessTransitionService:
        return SourceAccessTransitionService(
            db=db,
            memory_store=await _build_memory_store(db, config, runtime_provider),
            sync_service=sync_service,
        )

    @source_router.post(
        "/{source_id}/access-transitions",
        status_code=202,
        response_model=SourceAccessTransitionResponse,
    )
    async def start_source_access_transition(
        request: Request,
        source_id: str,
        req: SourceAccessTransitionRequest,
        background_tasks: BackgroundTasks,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=200),
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
        sync_service: SyncService = Depends(get_sync_service),
    ):
        """Start a durable whole-history Source access change."""
        source = await db.get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_management(request, source)
        service = await _source_access_transition_service(
            db,
            config,
            runtime_provider,
            sync_service,
        )
        try:
            transition = await service.start(
                source_id=source_id,
                actor_user_id=resolve_request_principal(request),
                target_policy=req.target_policy,
                idempotency_key=idempotency_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        background_tasks.add_task(
            _run_source_access_background,
            transition["operation_id"],
            service.run,
        )
        return transition

    @source_router.get("/{source_id}/access-transition", response_model=SourceCurrentAccessTransitionResponse)
    async def get_source_access_transition(
        request: Request,
        source_id: str,
        db: Database = Depends(get_db),
    ):
        """Return the Source's current access operation, if any."""
        source = await db.get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)
        return {"transition": await db.get_active_source_access_transition(source_id)}

    @source_router.get(
        "/{source_id}/access-transitions/{operation_id}",
        response_model=SourceAccessTransitionOperationResponse,
    )
    async def get_source_access_transition_operation(
        request: Request,
        source_id: str,
        operation_id: str,
        db: Database = Depends(get_db),
    ):
        """Return one durable access operation, including terminal history."""
        source = await db.get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)
        transition = await db.get_source_access_transition(operation_id)
        if transition is None or transition["source_id"] != source_id:
            raise HTTPException(status_code=404, detail="Access transition not found")
        return {"transition": transition}

    @source_router.post(
        "/{source_id}/access-transitions/{operation_id}/retry",
        response_model=SourceAccessTransitionQueuedResponse,
    )
    async def retry_source_access_transition(
        request: Request,
        source_id: str,
        operation_id: str,
        background_tasks: BackgroundTasks,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
        sync_service: SyncService = Depends(get_sync_service),
    ):
        """Retry a failed access operation without widening visibility."""
        source = await db.get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)
        if source.get("owner_user_id") != resolve_request_principal(request):
            raise _source_management_forbidden()
        transition = await db.get_source_access_transition(operation_id)
        if transition is None or transition["source_id"] != source_id:
            raise HTTPException(status_code=404, detail="Access transition not found")
        service = await _source_access_transition_service(
            db,
            config,
            runtime_provider,
            sync_service,
        )
        try:
            if transition["status"] != "failed":
                raise SourceAccessTransitionError("source_access_transition_not_retryable")
        except SourceAccessTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        background_tasks.add_task(
            _run_source_access_background,
            operation_id,
            service.retry,
        )
        return {"operation_id": operation_id, "status": "queued"}

    @source_router.post(
        "/{source_id}/access-transitions/{operation_id}/revert",
        response_model=SourceAccessTransitionQueuedResponse,
    )
    async def revert_source_access_transition(
        request: Request,
        source_id: str,
        operation_id: str,
        background_tasks: BackgroundTasks,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
        sync_service: SyncService = Depends(get_sync_service),
    ):
        """Restore the complete previous policy for a failed operation."""
        source = await db.get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)
        if source.get("owner_user_id") != resolve_request_principal(request):
            raise _source_management_forbidden()
        transition = await db.get_source_access_transition(operation_id)
        if transition is None or transition["source_id"] != source_id:
            raise HTTPException(status_code=404, detail="Access transition not found")
        service = await _source_access_transition_service(
            db,
            config,
            runtime_provider,
            sync_service,
        )
        if transition["status"] != "failed":
            raise HTTPException(
                status_code=409,
                detail="source_access_transition_not_revertible",
            )
        background_tasks.add_task(
            _run_source_access_background,
            operation_id,
            service.revert,
        )
        return {"operation_id": operation_id, "status": "queued"}

    @source_list_router.get("/preferences", response_model=SourceListPreferencesResponse)
    async def get_source_list_preferences(
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Return the authenticated viewer's Source List preferences."""
        sort_mode = await db.get_source_list_sort_mode(resolve_request_principal(request))
        return {"sort_mode": sort_mode}

    @source_list_router.put("/preferences", response_model=SourceListPreferencesResponse)
    async def set_source_list_preferences(
        request: Request,
        req: SourceListPreferenceRequest,
        db: Database = Depends(get_db),
    ):
        """Persist the authenticated viewer's Source List sort mode."""
        await db.set_source_list_sort_mode(
            resolve_request_principal(request),
            req.sort_mode,
        )
        return {"sort_mode": req.sort_mode}

    @source_router.post("", response_model=SourceCreatedResponse)
    async def create_source(
        request: Request,
        req: CreateSourceRequest,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
    ):
        """Create a new source (gene instance) with the given type, name, and config."""
        # Validate gene type exists
        if req.type not in GENE_REGISTRY:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown gene type '{req.type}'. Available: {', '.join(sorted(GENE_REGISTRY))}",
            )

        on_device = req.executor == SOURCE_EXECUTOR_DEVICE
        if on_device:
            descriptor = source_type_descriptor(req.type)
            executors = descriptor.executors if descriptor and descriptor.family is CollectionFamilyKind.DOCUMENT else ()
            if SOURCE_EXECUTOR_DEVICE not in executors:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "executor_invalid",
                        "message": f"A {req.type} source runs on: {', '.join(sorted(executors)) or 'server'}.",
                    },
                )
        execution_device_id = await _chosen_execution_device(
            _job_store(request),
            executor=req.executor,
            chooser=resolve_request_principal(request),
            device_id=req.execution_device_id,
        )

        source_id = f"src-{uuid.uuid4().hex[:8]}"
        try:
            incoming_config = _complete_source_config(req.type, req.config, source_id)
            _validate_source_config(req.type, incoming_config, executor=req.executor)
            source_config = prepare_source_config_for_storage(
                incoming_config,
                secret_fields=_source_secret_fields(req.type),
            )
            _validate_source_project_binding(req.project_binding)
            source_config = _store_source_config(req.type, source_config)
            check_on_create = source_type_descriptor(req.type).config.check_on_create
            # A Source that replays an evaluation snapshot set never reaches its provider.
            if check_on_create is not None and not on_device and snapshot_reference(incoming_config) is None:
                await check_on_create(incoming_config)
        except SourceConfigInvalid as exc:
            raise _config_invalid_response(exc) from exc
        except (SecretConfigurationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        creator_user_id = resolve_request_principal(request)
        source_for_classification = {"type": req.type, "config": source_config}
        await db.upsert_source(
            id=source_id,
            type=req.type,
            name=req.name,
            config_json=json.dumps(source_config),
            access_policy=req.access_policy,
            owner_user_id=creator_user_id,
            project_binding=req.project_binding,
            created_by_user_id=creator_user_id,
            execution_owner_user_id=(
                creator_user_id if on_device or is_local_agent_backed_source(source_for_classification) else None
            ),
            executor=req.executor,
            execution_device_id=execution_device_id,
        )
        if req.sync_schedule is not None:
            await db.set_source_sync_schedule(
                source_id,
                enabled=req.sync_schedule.enabled,
                interval_minutes=req.sync_schedule.interval_minutes,
            )
        return {
            "id": source_id,
            "name": req.name,
            "type": req.type,
            "access_policy": req.access_policy,
        }

    @source_router.post("/{source_id}/scope-change-preview", response_model=SourceScopeChangePreviewResponse)
    async def preview_source_scope_change(
        request: Request,
        source_id: str,
        req: SourceScopeChangePreviewRequest,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
    ):
        """What saving this configuration would do to the Source's scope, without saving it.

        The configuration form reads it before saving, to warn about a mode
        that cannot list a scope change, about replacing the change in
        progress, and about when removal happens. It decides as
        ``PUT /sources/{id}`` does, from the same stored facts; a
        configuration the source type rejects answers 400.
        """

        existing = await db.get_source(source_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_management(request, existing)
        _require_local_agent_connection_management(request, existing)
        open_transition = await db.get_open_projection_scope_transition(source_id) is not None
        removes = scope_change_removes(str(existing["type"]))
        try:
            change = await _plan_config_change(db, existing, req.config)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            return {
                "outcome": "refused",
                "open_transition": open_transition,
                "removes": removes,
                "refusal": _scope_change_refusal(exc.detail),
            }
        return {"outcome": _scope_change_outcome(change), "open_transition": open_transition, "removes": removes}

    @source_router.put("/{source_id}/executor", response_model=SourceExecutorChangeResponse)
    async def change_source_executor(
        request: Request,
        source_id: str,
        req: SourceExecutorChangeRequest,
        db: Database = Depends(get_db),
        sync_service: SyncService = Depends(get_sync_service),
    ):
        """Change where a document Source's acquisition runs, keeping everything the Source holds.

        The executor is not part of the scope: the change opens no scope
        transition and keeps the Source's Documents, Units, Memories, cursor,
        failure ledger and an open transition, so its next run is an
        ordinary incremental run. The executor must be one the type declares.

        - To ``device``: the server's copies of the Source's secrets are
          deleted, the person who changes it becomes its execution owner, and
          ``execution_device_id``, one of their own devices, its execution
          device, which then holds the credentials.
        - To another device: the same, so whoever chooses the device becomes
          the execution owner. The previous device keeps its credentials
          until its next lease answer no longer names the Source; the new
          device needs its own.
        - To ``server``: ``secrets`` must hold what the type's form requires.

        Like a scope change, it cancels the Source's pending run and queued
        sync jobs, and answers 409 ``source_sync_running`` while a run is
        running or a device holds the Source's acquisition job.
        """

        existing = await db.get_source(source_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_management(request, existing)
        source_type = str(existing["type"])
        descriptor = source_type_descriptor(source_type)
        if descriptor is None or descriptor.family is not CollectionFamilyKind.DOCUMENT:
            raise _executor_change_refused("Only a document source can change where it runs.")
        if req.executor not in descriptor.executors:
            raise _executor_change_refused(
                f"A {source_type} source runs on: {', '.join(sorted(descriptor.executors))}."
            )
        _require_package_migration_done(existing)
        secret_fields = _source_secret_fields(source_type)
        moving_to_server = req.executor == SOURCE_EXECUTOR_SERVER and source_runs_on_device(existing)
        if req.secrets and not moving_to_server:
            raise _executor_change_refused("Secrets are sent only when a source moves to the server.")
        if unknown := sorted(set(req.secrets) - set(secret_fields)):
            raise _executor_change_refused(f"Not a secret of a {source_type} source: {', '.join(unknown)}.")
        chooser = resolve_request_principal(request)
        device_id = await _chosen_execution_device(
            _job_store(request), executor=req.executor, chooser=chooser, device_id=req.execution_device_id
        )
        unchanged = req.executor == source_executor(existing) and (
            req.executor == SOURCE_EXECUTOR_SERVER
            or (existing.get("execution_device_id") == device_id and execution_owner_user_id(existing) == chooser)
        )
        if unchanged:
            return {
                "id": source_id,
                "executor": req.executor,
                "execution_owner_user_id": execution_owner_user_id(existing),
                "execution_device_id": existing.get("execution_device_id"),
                "cancelled_job_ids": [],
            }

        owner_id: str | None = None
        if req.executor == SOURCE_EXECUTOR_DEVICE:
            config = acquisition_job_config(source_type, existing["config"])
            owner_id = chooser
        else:
            config = {**existing["config"], **req.secrets}
            try:
                _validate_source_config(
                    source_type, config, existing_config=existing["config"], executor=SOURCE_EXECUTOR_SERVER
                )
                config = prepare_source_config_for_storage(
                    config, existing_config=existing["config"], secret_fields=secret_fields
                )
            except SourceConfigInvalid as exc:
                raise _config_invalid_response(exc) from exc
            except (SecretConfigurationError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        await sync_service.cancel_source(source_id)
        try:
            cancelled = await move_source_executor(
                db,
                _job_store(request),
                source_id,
                executor=req.executor,
                config_json=json.dumps(config),
                execution_owner_user_id=owner_id,
                execution_device_id=device_id,
            )
        except SourceSyncRunActive as exc:
            raise _source_sync_running_http_error(source_id, exc.run_id) from exc
        except SourceAcquisitionLeased as exc:
            raise _source_acquisition_leased_http_error(source_id, exc.job_id) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Source not found") from exc
        changed = await db.get_source(source_id)
        return {
            "id": source_id,
            "executor": req.executor,
            "execution_owner_user_id": execution_owner_user_id(changed or existing),
            "execution_device_id": (changed or existing).get("execution_device_id"),
            "cancelled_job_ids": cancelled,
        }

    @source_router.put("/{source_id}", response_model=SourceUpdatedResponse)
    async def update_source(
        request: Request,
        source_id: str,
        req: UpdateSourceRequest,
        db: Database = Depends(get_db),
        sync_service: SyncService = Depends(get_sync_service),
        config: AppConfig = Depends(get_config),
    ):
        """Update an existing source's configuration."""
        existing = await db.get_source(source_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_management(request, existing)
        if req.config is not None:
            _require_local_agent_connection_management(request, existing)
            _require_package_migration_done(existing)

        _validate_source_status(req.status)
        name = req.name or existing["name"]
        if req.config is not None:
            change = await _plan_config_change(db, existing, req.config)
        else:
            change = _ConfigChange(
                config=existing["config"],
                scope_changed=False,
                scope_change=_ScopeChange(transition=None),
            )
        src_config = change.config
        scope_changed = change.scope_changed
        scope_change = change.scope_change
        if req.expected_scope_transition_id is not None:
            # A scope change supersedes the transition it read, compared and
            # set when it is written; any other save compares what it reads.
            if scope_changed:
                seen = scope_change.superseded_transition_id
            else:
                open_transition = await db.get_open_projection_scope_transition(source_id)
                seen = open_transition.id if open_transition is not None else None
            if seen != req.expected_scope_transition_id:
                raise HTTPException(status_code=409, detail="projection_scope_transition_stale")
        auth_secret_changed = req.config is not None and _source_credentials_changed(
            existing["type"],
            req.config,
            existing["config"],
        )
        if scope_changed or auth_secret_changed:
            await sync_service.cancel_source(source_id)

        if _request_includes_field(req, "project_binding"):
            try:
                _validate_source_project_binding(req.project_binding)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            await db.upsert_source(
                id=source_id,
                type=existing["type"],
                name=name,
                config_json=json.dumps(src_config),
                access_policy=existing["access_policy"],
                owner_user_id=existing["owner_user_id"],
                access_state=existing["access_state"],
                status=req.status if _request_includes_field(req, "status") else None,
                project_binding=(
                    req.project_binding
                    if _request_includes_field(req, "project_binding")
                    else existing.get("project_binding")
                ),
                projection_scope_transition=scope_change.transition,
                expected_open_transition_id=scope_change.superseded_transition_id,
            )
        except SourceSyncRunActive as exc:
            raise _source_sync_running_http_error(source_id, exc.run_id) from exc
        except ProjectionScopeTransitionStale as exc:
            # The open transition changed after this change read it: read
            # the Source again and decide with fresh facts.
            raise HTTPException(status_code=409, detail="projection_scope_transition_stale") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if _request_includes_field(req, "status") and req.status == SOURCE_PAUSED_STATUS:
            # A pause also stops the sync in progress; the Source syncs again once resumed.
            await _stop_source_sync(request, db, sync_service, existing)
        if _request_includes_field(req, "sync_schedule"):
            schedule = req.sync_schedule or SourceSyncScheduleRequest()
            await db.set_source_sync_schedule(
                source_id,
                enabled=schedule.enabled,
                interval_minutes=schedule.interval_minutes,
            )
        reverted_to_last_applied_scope = scope_change.superseded_transition_id is not None and (
            scope_change.transition is None
        )
        if (
            auth_secret_changed
            or reverted_to_last_applied_scope
            or (scope_changed and not _is_document_source_type(existing["type"]))
        ):
            # The next run reads everything. A new credential may read what
            # the old one could not. A return to the last applied scope opens
            # no transition, while the superseded transition's runs may have
            # moved the cursor and settled failed Documents of that scope. A
            # document Source otherwise keeps its cursor through a scope
            # change: its transition runs discover the whole new scope, and
            # the run that completes it moves the cursor.
            await db.reset_source_sync_cursor(source_id)
        return {"ok": True, "id": source_id}

    @source_router.delete("/{source_id}")
    async def delete_source(
        request: Request,
        source_id: str,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        document_store: DocumentArtifactStore = Depends(get_document_store),
        sync_service: SyncService = Depends(get_sync_service),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        """Functionally remove a Source and retire Memories left unsupported."""
        existing = await db.get_source(source_id)
        if not existing or existing.get("status") == "retired":
            return {
                "ok": True,
                "deleted_source": source_id,
                "already_deleted": True,
            }
        _require_source_management(request, existing)
        await sync_service.cancel_source(source_id)
        release_atlassian_request_limiter(
            str(existing["config"].get("base_url") or ""),
            owner_id=source_id,
        )

        activity_id = f"source-delete-{uuid.uuid4().hex}"
        try:
            source_activity = await db.acquire_source_activity(
                activity_id=activity_id,
                source_id=source_id,
                kind=SourceActivityKind.MAINTENANCE,
                capability=activity_id,
                lease_seconds=900,
            )
            memory_store = await _build_memory_store(db, config, runtime_provider)
            await memory_store.delete_source_cascade(
                source_id,
                source_activity=source_activity,
            )
        except (SourceActivityConflict, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            await db.release_source_activity(
                activity_id=activity_id,
                capability=activity_id,
            )
        await SourceArtifactCleanupService(db, document_store).run_pending(limit=1000)
        return {"ok": True, "deleted_source": source_id}

    def _source_run_http_error(exc: Exception) -> HTTPException:
        """The answer to a request whose run of the Source could not start: one of :data:`SOURCE_RUN_REFUSALS`."""
        if isinstance(exc, SourcePausedError):
            return _source_paused_http_error()
        if isinstance(exc, SourceNotActiveError):
            return HTTPException(status_code=409, detail="source_not_active")
        if isinstance(exc, SourceCollectionUnavailable):
            detail = EXECUTION_DEVICE_REQUIRED_DETAIL if exc.code == EXECUTION_DEVICE_REQUIRED else exc.code
            return HTTPException(status_code=409, detail=detail)
        return HTTPException(status_code=409, detail=str(exc))

    def _source_run_receipt(source_id: str, receipt: SourceRunReceipt) -> dict[str, Any]:
        """The admission receipt of a sync: the server's run, or the job that collects the Source on a device."""
        if isinstance(receipt, CollectionJobQueued):
            return {
                "ok": True,
                "message": "Local collection enqueued",
                "source_id": source_id,
                "job_id": receipt.job_id,
                "status": "queued",
                "coalesced": not receipt.created,
            }
        run = receipt.run
        return {
            "ok": True,
            "message": "Sync enqueued",
            "source_id": source_id,
            "run_id": run.run_id,
            "status": run.status,
            "created_at": run.created_at.isoformat(),
            "coalesced": run.coalesced,
        }

    @source_router.get("/{source_id}/sync-runs/{run_id}", response_model=SourceSyncRunStateResponse)
    async def read_source_sync_run(
        request: Request,
        source_id: str,
        run_id: str,
        db: Database = Depends(get_db),
        workspace_id: str = Depends(get_workspace_id),
    ):
        """Resolve an exact admission receipt without advancing or replaying it."""
        source = await db.get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_sync_execution(request, source)
        run = await db.get_source_sync_run(run_id)
        if run is None or run.source_id != source_id or run.workspace_id != workspace_id:
            raise HTTPException(status_code=404, detail="Sync run not found")
        return {"run_id": run.run_id, "status": run.status}

    @source_router.post(
        "/{source_id}/sync",
        status_code=202,
        response_model=SourceSyncRunReceiptResponse | LocalCollectionReceiptResponse,
    )
    async def trigger_sync(
        request: Request,
        source_id: str,
        req: SourceSyncRequest | None = Body(default=None),
        db: Database = Depends(get_db),
        sync_service: SyncService = Depends(get_sync_service),
        source_runs: SourceRuns = Depends(get_source_runs),
    ):
        """Sync the Source where it is collected. Returns at once; the sync runs in the background.

        ``retry_target`` starts a pending run of the Source now, past its
        retry delay.
        """
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_sync_execution(request, source)
        _require_source_sync_support(source)
        _require_snapshot_replay(source.get("config") or {})

        retry_run_id = req.retry_target.execution_id if req and req.retry_target else None
        dry_run = bool(req and req.dry_run)
        if dry_run and (
            retry_run_id is not None or not _is_conversation_source(source) or source_collection_operation(source) is None
        ):
            # A dry run plans one new device collection of a conversation Source.
            raise HTTPException(status_code=400, detail="dry_run_requires_a_new_conversation_collection")
        try:
            if retry_run_id is not None:
                receipt: SourceRunReceipt = ServerRunQueued(
                    await sync_service.enqueue_source(source_id, trigger="manual", retry_run_id=retry_run_id)
                )
            else:
                receipt = await source_runs.sync(
                    source,
                    requested_by=resolve_request_principal(request),
                    force_full_sync=bool(req and req.force_full_sync),
                    dry_run=dry_run,
                )
        except SOURCE_RUN_REFUSALS as exc:
            raise _source_run_http_error(exc) from exc
        return _source_run_receipt(source_id, receipt)

    @source_router.post("/{source_id}/sync/stop", response_model=SourceSyncStopResponse)
    async def stop_source_sync(
        request: Request,
        source_id: str,
        db: Database = Depends(get_db),
        sync_service: SyncService = Depends(get_sync_service),
    ):
        """Stop the Source's sync in progress. The Source stays active and later syncs run as scheduled.

        A person who manages the Source, or who runs its sync, can stop it.
        A server run that has not started, and the collection jobs of the
        Source's local daemon, end at once. A running server run ends at its
        worker's next heartbeat: what it committed stays, and it removes
        nothing and does not advance the sync cursor.
        """
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)
        # Whoever can pause the Source can stop its sync, as can whoever runs it.
        if not can_manage_source(
            source,
            viewer_id=resolve_request_principal(request),
            viewer_role=resolve_request_workspace_role(request),
        ):
            _require_source_sync_execution(request, source)
        _require_source_sync_support(source)
        return await _stop_source_sync(request, db, sync_service, source)

    async def _process_acquisition(
        request: Request,
        db: Database,
        sync_service: SyncService,
        source: dict[str, Any],
        req: SourceSyncRequest | None,
        workspace_id: str,
    ) -> dict[str, Any]:
        """Enqueue the run of one device run's acquisition once it is ready, bound to its attempt."""

        source_id = str(source["id"])
        _require_source_sync_execution(request, source)
        _require_source_sync_support(source)
        if req is None or not req.local_agent_job_id or req.local_agent_attempt_count is None:
            raise HTTPException(status_code=409, detail="local_agent_lease_context_required")
        lease, snapshot_id = await _require_acquisition_lease(
            request,
            db,
            source=source,
            attempt=AcquisitionAttemptRequest(
                local_agent_job_id=req.local_agent_job_id, local_agent_attempt_count=req.local_agent_attempt_count
            ),
        )
        lease_payload = lease.payload
        if req.sync_snapshot_id and req.sync_snapshot_id != snapshot_id:
            raise HTTPException(status_code=409, detail="local agent snapshot does not match the leased job attempt")
        config_revision = str(lease_payload["source_config_revision"])
        try:
            await ready_acquisition(
                db,
                source_id=source_id,
                workspace_id=workspace_id,
                snapshot_id=snapshot_id,
                local_agent_job_id=req.local_agent_job_id,
                local_agent_attempt_count=req.local_agent_attempt_count,
                source_config_revision=config_revision,
            )
        except AcquisitionNotReady as exc:
            raise HTTPException(status_code=409, detail=exc.code) from exc
        reprocess = tuple(str(doc_id) for doc_id in lease_payload.get(REPROCESS_PAYLOAD_FIELD) or ())
        try:
            if reprocess:
                run = await sync_service.enqueue_reprocess(
                    source_id, reprocess, input_snapshot_id=snapshot_id, source_config_revision=config_revision
                )
            else:
                run = await sync_service.enqueue_source(
                    source_id,
                    trigger=LOCAL_AGENT_TRIGGER,
                    force_full_sync=bool(lease_payload.get("force_full_sync")),
                    input_snapshot_id=snapshot_id,
                    source_config_revision=config_revision,
                    predecessor_activity_id=req.local_agent_job_id,
                    retry_failed_items=bool(lease_payload.get("retry_failed_items")),
                )
        except SourcePausedError:
            raise _source_paused_http_error()
        except (SourceActivityConflict, SourceSyncBoundaryError, SourceSyncUnsupportedError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "ok": True,
            "source_id": source_id,
            "run_id": run.run_id,
            "status": run.status,
            "created_at": run.created_at.isoformat(),
            "coalesced": run.coalesced,
        }

    @source_router.post("/{source_id}/process", status_code=202)
    async def process_collected_local_source(
        request: Request,
        source_id: str,
        req: SourceSyncRequest | None = Body(default=None),
        db: Database = Depends(get_db),
        workspace_id: str = Depends(get_workspace_id),
        sync_service: SyncService = Depends(get_sync_service),
    ):
        """Enqueue server processing after the owner daemon persisted raw input.

        A document Source the device acquired with its type's own Gene is
        processed once its attempt is ready (:func:`ready_acquisition`), in
        a run bound to that attempt; a conversation Source, once its
        collection attempt is complete.
        """
        source = await db.get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        if local_agent_sync_operation(source["type"], source.get("config")) is None:
            if not _is_document_source_type(str(source.get("type") or "")):
                raise HTTPException(status_code=400, detail="source_is_not_local_agent_backed")
            return await _process_acquisition(request, db, sync_service, source, req, workspace_id)
        _require_source_sync_execution(request, source)
        _require_source_sync_support(source)
        current_source = await db.get_source(source_id)
        if current_source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        try:
            input_snapshot_id = local_agent_collection_attempt_id(
                current_source["type"],
                req.local_agent_job_id if req else None,
                req.local_agent_attempt_count if req else None,
                req.sync_snapshot_id if req else None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        current_source = await db.get_source(source_id)
        if current_source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        lease_payload = (
            await _require_current_local_agent_lease(
                request,
                source=current_source,
                job_id=req.local_agent_job_id if req else None,
                attempt_count=req.local_agent_attempt_count if req else None,
            )
        ).payload
        if lease_payload.get("dry_run"):
            # A dry run reports its plan; nothing it collected is processed.
            raise HTTPException(status_code=409, detail="dry_run_job_is_not_processed")
        await _require_complete_collection(
            _collection_intake(db, StoredCollections(db, workspace_id=workspace_id)),
            source_id,
            input_snapshot_id,
        )
        try:
            run = await sync_service.enqueue_source(
                source_id,
                trigger=LOCAL_AGENT_TRIGGER,
                force_full_sync=bool(
                    lease_payload.get("force_full_sync")
                    if "force_full_sync" in lease_payload
                    else req and req.force_full_sync
                ),
                input_snapshot_id=input_snapshot_id,
                source_config_revision=str(lease_payload["source_config_revision"]),
                predecessor_activity_id=(req.local_agent_job_id if req else None),
                retry_failed_items=bool(lease_payload.get("retry_failed_items")),
            )
        except SourcePausedError:
            raise _source_paused_http_error()
        except (
            SourceActivityConflict,
            SourceSyncUnsupportedError,
        ) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "ok": True,
            "source_id": source_id,
            "run_id": run.run_id,
            "status": run.status,
            "created_at": run.created_at.isoformat(),
            "coalesced": run.coalesced,
        }

    @source_router.post(
        "/{source_id}/force-resync",
        status_code=202,
        response_model=SourceSyncRunReceiptResponse | LocalCollectionReceiptResponse,
    )
    async def trigger_force_resync(
        request: Request,
        source_id: str,
        db: Database = Depends(get_db),
        source_runs: SourceRuns = Depends(get_source_runs),
    ):
        """Enqueue a full source sync without clearing the prior successful cursor."""
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_sync_execution(request, source)
        _require_source_sync_support(source)
        try:
            receipt = await source_runs.sync(
                source, requested_by=resolve_request_principal(request), trigger="force", force_full_sync=True
            )
        except SOURCE_RUN_REFUSALS as exc:
            raise _source_run_http_error(exc) from exc
        return _source_run_receipt(source_id, receipt)

    @source_router.post(
        "/{source_id}/reprocess",
        status_code=202,
        responses={
            200: {"model": ReprocessPreviewResponse, "description": "The dry run's preview."},
            202: {
                "model": SourceReprocessQueuedResponse | SourceReprocessJobQueuedResponse,
                "description": "The queued run, or the job that reprocesses a device Source on its device.",
            },
        },
    )
    async def reprocess_source_documents(
        request: Request,
        source_id: str,
        req: SourceReprocessRequest,
        response: Response,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
        source_runs: SourceRuns = Depends(get_source_runs),
    ):
        """Reprocess the Source Units of these Documents with the current adapter and compiler.

        A Source that can ask its provider for one Document by id reads each
        Document's current state from the provider; any other Source reads the
        stored input. A device Source reaches its provider only from its
        device, so its reprocess is a job there, and the response names the
        job. ``all_documents`` takes every current Document of the Source.
        ``dry_run`` reports what the run would read and an estimate of its
        model calls without writing or contacting the provider. A queued
        Document the run cannot reprocess is recorded as a failed item of the
        run.
        """
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_discoverability(request, source)
        _require_source_management(request, source)
        _require_source_sync_support(source)
        if req.all_documents:
            if req.document_ids:
                raise HTTPException(status_code=400, detail="document_ids_with_all_documents")
            document_ids = tuple(sorted(await db.list_indexed_doc_ids(source_id)))
            if not document_ids:
                raise HTTPException(status_code=409, detail="source_has_no_documents")
        else:
            document_ids = tuple(
                dict.fromkeys(document_id.strip() for document_id in req.document_ids if document_id.strip())
            )
            if not document_ids:
                raise HTTPException(status_code=400, detail="document_ids_required")
        if await db.get_open_projection_scope_transition(source_id) is not None:
            raise HTTPException(status_code=409, detail="projection_scope_transition_open")
        if req.dry_run:
            response.status_code = 200
            source_config = source.get("config") or {}
            try:
                gene = create_gene(
                    source["type"],
                    decrypt_source_config_for_runtime(
                        source_config,
                        secret_fields=source_secret_fields(source["type"], GENE_REGISTRY),
                    ),
                    source_id=source_id,
                )
            except (SourceConfigurationError, ValueError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            gene.bind_document_store(artifact_store)
            return asdict(await reprocess_preview(
                db, artifact_store, gene, source_id=source_id, document_ids=document_ids,
                rediscovers=source_rediscovers_documents(source["type"], source_config),
                projection_adapter=DEFAULT_SOURCE_PROJECTION_ADAPTER,
                projection_scope=_sync_scope_config(source["type"], source_config),
                access_context=source_access_context(source),
            ))
        try:
            receipt = await source_runs.reprocess(
                source, document_ids, requested_by=resolve_request_principal(request)
            )
        except SOURCE_RUN_REFUSALS as exc:
            raise _source_run_http_error(exc) from exc
        if isinstance(receipt, CollectionJobQueued):
            return {
                "ok": True,
                "message": "Reprocess enqueued on the device",
                "source_id": source_id,
                "job_id": receipt.job_id,
                "status": "queued",
                "document_ids": list(document_ids),
            }
        return {
            "ok": True,
            "message": "Reprocess enqueued",
            "source_id": source_id,
            "run_id": receipt.run.run_id,
            "status": receipt.run.status,
            "created_at": receipt.run.created_at.isoformat(),
            "document_ids": list(receipt.run.reprocess_document_ids),
        }

    @source_router.get("/{source_id}/schedule", response_model=SourceSyncScheduleResponse)
    async def get_source_sync_schedule(
        request: Request,
        source_id: str,
        db: Database = Depends(get_db),
    ):
        """Return the per-source automatic sync schedule."""
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_management(request, source)
        return SourceSyncScheduleResponse(**(source.get("sync_schedule") or {}))

    @source_router.put("/{source_id}/schedule")
    async def update_source_sync_schedule(
        request: Request,
        source_id: str,
        req: SourceSyncScheduleRequest,
        db: Database = Depends(get_db),
    ):
        """Update the per-source automatic sync schedule."""
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_management(request, source)
        if req.enabled:
            if not source_type_supports_sync(str(source.get("type") or "")):
                raise HTTPException(status_code=409, detail="source_sync_not_supported")
        await db.set_source_sync_schedule(
            source_id,
            enabled=req.enabled,
            interval_minutes=req.interval_minutes,
        )
        return {"ok": True, "source_id": source_id}

    @source_router.post("/{source_id}/adapter/artifacts")
    async def push_local_source_artifact(
        source_id: str,
        request: Request,
        source_unit_key: str,
        provider_key: str,
        provider_revision: str,
        parent_observation_type: str,
        parent_provider_key: str,
        filename: str,
        media_type: str,
        local_agent_job_id: str | None = None,
        local_agent_attempt_count: int | None = None,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
        workspace_id: str = Depends(get_workspace_id),
    ):
        """Receive one bounded binary input for a later local-source package."""

        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        package_inputs = _is_conversation_source(source)
        if not package_inputs and not _is_document_source_type(str(source.get("type") or "")):
            raise HTTPException(status_code=400, detail="source does not support local Artifact inputs")
        _require_source_sync_execution(request, source)
        _require_source_sync_support(source)
        lease_payload = (
            await _require_current_local_agent_lease(
                request,
                source=source,
                job_id=local_agent_job_id,
                attempt_count=local_agent_attempt_count,
            )
        ).payload
        if not package_inputs and lease_payload.get("operation") != DOCUMENT_ACQUISITION_OPERATION:
            # A document Source's device run uploads the artifacts its fetches describe.
            raise HTTPException(status_code=400, detail="source does not support local Artifact inputs")
        normalized_media_type = normalize_source_artifact_media_type(media_type)
        request_media_type = normalize_source_artifact_media_type(request.headers.get("content-type"))
        if normalized_media_type not in SUPPORTED_SOURCE_ARTIFACT_MEDIA_TYPES:
            raise HTTPException(status_code=400, detail="unsupported Source Artifact media type")
        if request_media_type != normalized_media_type:
            raise HTTPException(status_code=400, detail="Source Artifact Content-Type mismatch")
        required_values = {
            "source_unit_key": source_unit_key,
            "provider_key": provider_key,
            "provider_revision": provider_revision,
            "parent_observation_type": parent_observation_type,
            "parent_provider_key": parent_provider_key,
            "filename": filename,
        }
        if any(not str(value).strip() for value in required_values.values()):
            raise HTTPException(status_code=400, detail="Source Artifact identity is incomplete")
        try:
            declared_length = parse_source_artifact_content_length(request.headers.get("content-length"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if declared_length is not None and declared_length > MAX_SOURCE_ARTIFACT_STORAGE_BYTES:
            raise HTTPException(status_code=413, detail="Source Artifact exceeds storage limit")

        content = tempfile.SpooledTemporaryFile(
            max_size=SOURCE_ARTIFACT_SPOOL_MEMORY_BYTES,
            mode="w+b",
        )
        digest = hashlib.sha256()
        observed_size = 0
        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                observed_size += len(chunk)
                if observed_size > MAX_SOURCE_ARTIFACT_STORAGE_BYTES:
                    raise HTTPException(status_code=413, detail="Source Artifact exceeds storage limit")
                digest.update(chunk)
                content.write(chunk)
            if declared_length is not None and observed_size != declared_length:
                raise HTTPException(status_code=400, detail="Source Artifact transport length mismatch")
            content.seek(0)
            input_sha256 = await retain_artifact_input(
                db,
                artifact_store,
                source_id=source_id,
                workspace_id=workspace_id,
                identity={key: str(value).strip() for key, value in required_values.items()},
                media_type=normalized_media_type,
                content=content,
                size_bytes=observed_size,
                content_sha256=digest.hexdigest(),
            )
            return {
                "input_sha256": input_sha256,
                "content_sha256": digest.hexdigest(),
                "size_bytes": observed_size,
            }
        finally:
            content.close()

    async def _conversation_upload(
        request: Request,
        db: Database,
        *,
        source_id: str,
        workspace_id: str,
        attempt: ConversationCollectionAttemptRequest,
    ) -> _ConversationUpload:
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        if not _is_conversation_source(source):
            raise HTTPException(status_code=400, detail="source_is_not_a_conversation_source")
        _require_source_sync_execution(request, source)
        _require_source_sync_support(source)
        gene = cast(ConversationGene, _conversation_gene(source))
        lease_payload = (
            await _require_current_local_agent_lease(
                request,
                source=source,
                job_id=attempt.local_agent_job_id,
                attempt_count=attempt.local_agent_attempt_count,
            )
        ).payload
        collections = StoredCollections(db, workspace_id=workspace_id)
        return _ConversationUpload(
            gene=gene,
            collections=collections,
            intake=_collection_intake(db, collections),
            collection_attempt_id=local_agent_sync_snapshot_id(
                attempt.local_agent_job_id, attempt.local_agent_attempt_count
            ),
            config_revision=str(lease_payload["source_config_revision"]),
        )

    @source_router.post("/{source_id}/conversation-collection/request")
    async def conversation_collection_request(
        source_id: str,
        req: ConversationCollectionAttemptRequest,
        request: Request,
        db: Database = Depends(get_db),
        workspace_id: str = Depends(get_workspace_id),
    ):
        """The request one device collection attempt answers; asking again returns the same request.

        ``record_schema`` names the schema the server reads the attempt's
        messages in, so an executor that collects another refuses before it
        polls.
        """

        upload = await _conversation_upload(request, db, source_id=source_id, workspace_id=workspace_id, attempt=req)
        collection_request = await upload.gene.issue_collection_request(
            upload.collections, upload.collection_attempt_id, now=datetime.now(timezone.utc)
        )
        return {
            "collection_attempt_id": upload.collection_attempt_id,
            "request": request_to_payload(collection_request),
            "record_schema": upload.gene.record_schema,
        }

    @source_router.post("/{source_id}/conversation-collection/plan")
    async def plan_conversation_collection(
        source_id: str,
        req: ConversationCollectionAttemptRequest,
        request: Request,
        db: Database = Depends(get_db),
        document_store: DocumentArtifactStore = Depends(get_document_store),
        workspace_id: str = Depends(get_workspace_id),
    ):
        """What one uploaded device collection attempt would change, without processing it.

        The plan is the one a sync run would make now: the run's collection
        family binds the attempt and starts the open Projection Scope
        transition, with its removals, as the run does.
        """

        upload = await _conversation_upload(request, db, source_id=source_id, workspace_id=workspace_id, attempt=req)
        await _require_complete_collection(upload.intake, source_id, upload.collection_attempt_id)
        family = collection_family(upload.gene, db=db, doc_store=document_store, source_id=source_id)
        family.prepare(
            collection_attempt=CollectionAttempt(workspace_id, upload.collection_attempt_id),
        )
        transition = await db.get_open_projection_scope_transition(source_id)
        if transition is not None:
            family.begin_scope_transition(transition)
        return {
            "collection_attempt_id": upload.collection_attempt_id,
            **plan_report(await upload.gene.preview(), source_id=source_id),
        }

    @source_router.post("/{source_id}/conversation-collection/manifest")
    async def receive_conversation_manifest(
        source_id: str,
        req: ConversationManifestRequest,
        request: Request,
        db: Database = Depends(get_db),
        workspace_id: str = Depends(get_workspace_id),
    ):
        """Keep the Collection Manifest of one device collection attempt and name what the server lacks."""

        upload = await _conversation_upload(request, db, source_id=source_id, workspace_id=workspace_id, attempt=req)
        try:
            missing = await upload.intake.receive_manifest(
                req.manifest,
                source_id=source_id,
                collection_attempt_id=upload.collection_attempt_id,
                config_revision=upload.config_revision,
                record_schema=upload.gene.record_schema,
                received_at=datetime.now(timezone.utc),
            )
        except ManifestFormatError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except AgentUpgradeRequired as exc:
            raise HTTPException(status_code=409, detail=f"{LOCAL_AGENT_UPGRADE_REQUIRED}: {exc}") from exc
        except CollectionRejected as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "collection_attempt_id": upload.collection_attempt_id,
            "missing": [
                {
                    "conversation_id": item.identity.conversation_id,
                    "message_id": item.identity.message_id,
                    "body": item.body,
                    "artifacts": [
                        {"provider_key": artifact.provider_key, "provider_revision": artifact.provider_revision}
                        for artifact in item.artifacts
                    ],
                }
                for item in missing
            ],
        }

    @source_router.post("/{source_id}/conversation-collection/bodies")
    async def receive_conversation_bodies(
        source_id: str,
        req: ConversationBodiesRequest,
        request: Request,
        db: Database = Depends(get_db),
        workspace_id: str = Depends(get_workspace_id),
    ):
        """Keep message bodies of one device collection attempt, each matching its manifest message."""

        upload = await _conversation_upload(request, db, source_id=source_id, workspace_id=workspace_id, attempt=req)
        try:
            await upload.intake.receive_bodies(
                {
                    MessageIdentity(body.conversation_id, body.message_id): CollectedBody(
                        record=body.record,
                        artifacts=tuple(
                            ArtifactLink(
                                provider_key=link.provider_key,
                                provider_revision=link.provider_revision,
                                input_sha256=link.input_sha256,
                            )
                            for link in body.artifacts
                        ),
                    )
                    for body in req.bodies
                },
                source_id=source_id,
                collection_attempt_id=upload.collection_attempt_id,
            )
        except CollectionRejected as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"collection_attempt_id": upload.collection_attempt_id, "received": len(req.bodies)}

    @source_router.get("/{source_id}/projection-inventory")
    async def retired_projection_inventory(source_id: str):
        """Tell an agent that reads the projection inventory to upgrade: the server owns every conversation decision."""

        raise HTTPException(status_code=409, detail=LOCAL_AGENT_UPGRADE_REQUIRED)

    async def _acquisition_source(request: Request, db: Database, source_id: str) -> dict[str, Any]:
        source = await db.get_source(source_id)
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        _require_source_sync_execution(request, source)
        _require_source_sync_support(source)
        return source

    @source_router.post("/{source_id}/acquisition/manifest")
    async def submit_acquisition_manifest(
        source_id: str,
        req: AcquisitionManifestRequest,
        request: Request,
        db: Database = Depends(get_db),
        workspace_id: str = Depends(get_workspace_id),
    ):
        """Keep the manifest of one device run and answer what the server run will ask beyond discovery.

        The response's ``requests`` name the unlisted Units to confirm, the
        failed Documents to rediscover and the failed items to fetch, by the
        server run's own rules. They are computed when the attempt's manifest
        is first recorded and returned unchanged on a replay. The attempt's
        lease time is the run's start for the sync cursor. A manifest
        above the bound every device manifest has, a listing of a scope the
        job did not carry, and a reprocess that discovers or lists answer 422.
        """

        source = await _acquisition_source(request, db, source_id)
        lease, snapshot_id = await _require_acquisition_lease(request, db, source=source, attempt=req)
        lease_payload = lease.payload
        reprocess = tuple(str(doc_id) for doc_id in lease_payload.get(REPROCESS_PAYLOAD_FIELD) or ())
        try:
            manifest = AcquisitionManifest.from_payload(req.manifest)
            manifest.check_bound()
            if reprocess and (manifest.discovered or manifest.listing != AcquiredListing() or manifest.excluded_listings):
                raise ValueError("a reprocess discovers and lists nothing")
            validate_excluded_listings_for_job(
                manifest.excluded_listings,
                (
                    str(entry.get("scope_key") or "")
                    for entry in lease_payload.get(LOCAL_AGENT_EXCLUDED_SCOPES_PAYLOAD_FIELD) or ()
                    if isinstance(entry, Mapping)
                ),
            )
        except (AcquisitionManifestTooLarge, KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        requests = await acquisition_requests(db, source, manifest, reprocess_document_ids=reprocess)
        try:
            stored = await db.record_source_acquisition(
                source_id=source_id,
                workspace_id=workspace_id,
                snapshot_id=snapshot_id,
                manifest=manifest,
                requests=requests,
                started_at=lease.leased_at,
                local_agent_job_id=req.local_agent_job_id,
                local_agent_attempt_count=req.local_agent_attempt_count,
                source_config_revision=str(lease_payload["source_config_revision"]),
            )
        except (SourceActivityConflict, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "source_id": source_id,
            "snapshot_id": snapshot_id,
            "manifest_sha256": stored.manifest_sha256,
            "requests": stored.requests.to_payload(),
        }

    @source_router.post("/{source_id}/acquisition/inputs")
    async def upload_acquired_input(
        source_id: str,
        req: AcquiredInputRequest,
        request: Request,
        db: Database = Depends(get_db),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
        workspace_id: str = Depends(get_workspace_id),
    ):
        """Keep one acquired input of a device run for its job attempt.

        The device fetches each discovered item before it submits the
        manifest, so an input belongs to the attempt, not to a manifest
        digest; the run reads only the inputs of items it asks for. Each
        artifact body the input names must already be an uploaded input of
        the Source; an artifact the device could not read names its error
        instead. The input's own body travels with it unless the Source holds
        it already; an input naming a body the Source does not hold is
        answered 409 ``acquired_body_required``, and the device sends it
        again with its body. The same input uploaded again is kept once.
        """

        source = await _acquisition_source(request, db, source_id)
        _lease, snapshot_id = await _require_acquisition_lease(request, db, source=source, attempt=req)
        try:
            package = AcquiredInputPackage.from_payload(req.package)
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        artifact_hashes = tuple(
            dict.fromkeys(acquired.input_sha256 for acquired in package.artifacts if acquired.input_sha256 is not None)
        )
        if artifact_hashes:
            held = await db.get_source_sync_inputs_by_raw_hashes(
                source_id=source_id, workspace_id=workspace_id, raw_sha256s=artifact_hashes
            )
            if {held_input.raw_sha256 for held_input in held} != set(artifact_hashes):
                raise HTTPException(status_code=409, detail="acquired input names an artifact that was not uploaded")
        if req.body is not None:
            if package.body_sha256 is None:
                raise HTTPException(status_code=422, detail="a failed fetch acquired no body")
            try:
                body = base64.b64decode(req.body, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(status_code=422, detail="body is not base64") from exc
            if hashlib.sha256(body).hexdigest() != package.body_sha256:
                raise HTTPException(status_code=422, detail="body does not match body_sha256")
            await retain_acquired_body(db, artifact_store, source_id=source_id, workspace_id=workspace_id, body=body)
        elif package.body_sha256 is not None and not await held_acquired_bodies(
            db, source_id=source_id, workspace_id=workspace_id, body_sha256s=(package.body_sha256,)
        ):
            raise HTTPException(status_code=409, detail=ACQUIRED_BODY_REQUIRED)
        input_sha256 = await retain_acquired_input(
            db,
            artifact_store,
            source_id=source_id,
            workspace_id=workspace_id,
            snapshot_id=snapshot_id,
            package=package,
        )
        return {
            "source_id": source_id,
            "snapshot_id": snapshot_id,
            "doc_id": package.item.item_id,
            "input_sha256": input_sha256,
        }

    @source_router.post("/{source_id}/acquisition/held-bodies")
    async def read_held_acquired_bodies(
        source_id: str,
        req: HeldAcquiredBodiesRequest,
        request: Request,
        db: Database = Depends(get_db),
        workspace_id: str = Depends(get_workspace_id),
    ):
        """Say which of the named bodies the Source holds, so a device run uploads only the others."""

        source = await _acquisition_source(request, db, source_id)
        await _require_acquisition_lease(request, db, source=source, attempt=req)
        held = await held_acquired_bodies(db, source_id=source_id, workspace_id=workspace_id, body_sha256s=req.body_sha256s)
        return {"source_id": source_id, "held": sorted(held)}

    @source_router.post("/{source_id}/acquisition/stored-extras")
    async def read_acquisition_stored_extras(
        source_id: str,
        req: AcquisitionStoredExtrasRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Give a device run's ``fetch`` the ``stored_extra`` a server run's ``fetch`` reads.

        For each named item whose Document the Source has stored, the
        ``extra`` recorded with its Unit's stored input, so a Gene that
        reuses a fact it recorded for an unchanged provider revision does so
        on the device as on the server.
        """

        source = await _acquisition_source(request, db, source_id)
        await _require_acquisition_lease(request, db, source=source, attempt=req)
        return {"source_id": source_id, "stored_extras": await stored_extras(db, source_id, req.item_ids)}

    @source_router.post("/{source_id}/acquisition/answers")
    async def submit_acquisition_answers(
        source_id: str,
        req: AcquisitionAnswersRequest,
        request: Request,
        db: Database = Depends(get_db),
        workspace_id: str = Depends(get_workspace_id),
    ):
        """Keep a device run's answers to what its manifest response asked.

        The answers must answer exactly what the response asked, bound to the
        manifest's digest and attempt. An identical replay is accepted;
        anything else that differs from the stored answers is refused with 409.
        """

        source = await _acquisition_source(request, db, source_id)
        _lease, snapshot_id = await _require_acquisition_lease(request, db, source=source, attempt=req)
        try:
            answers = AcquisitionAnswers.from_payload(req.answers)
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            await db.record_source_acquisition_answers(
                source_id=source_id,
                workspace_id=workspace_id,
                snapshot_id=snapshot_id,
                manifest_sha256=req.manifest_sha256,
                local_agent_job_id=req.local_agent_job_id,
                local_agent_attempt_count=req.local_agent_attempt_count,
                answers=answers,
            )
        except (SourceActivityConflict, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"source_id": source_id, "snapshot_id": snapshot_id}

    # ===================================================================
    # 4b. Agent Hook Context
    # ===================================================================

    @hook_router.post("/context")
    async def build_hook_context(
        req: AgentHookContextRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
    ):
        """Return compact memory context for Codex/Claude lifecycle hooks."""
        from apive.agent_hooks import (
            AgentHookContextRequest as HookContextRequest,
            build_agent_hook_context,
        )

        principal_user_id = resolve_request_principal(request)
        engine = await get_search_engine(request, db, config)

        hook_request = HookContextRequest(
            client=req.client,
            hook=req.hook,
            workspace=req.workspace,
            repo=req.repo,
            branch=req.branch,
            prompt=req.prompt,
            touched_files=req.touched_files,
            max_memories=req.max_memories,
            include_recent_changes=req.include_recent_changes,
        )
        return await build_agent_hook_context(
            db,
            hook_request,
            principal_user_id=principal_user_id,
            search_engine=engine,
        )

    # ===================================================================
    # Projects
    # ===================================================================

    @projects_router.get("", response_model=ProjectListResponse)
    async def list_projects_route(
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        """List projects with the number of memories the caller can see in each."""
        adapters = await _build_project_adapters(db, config, runtime_provider)
        rows = await adapters.relational.list_projects()
        memory_counts = await count_project_memories(
            db,
            scope=_workspace_default_scope(request, include_private=True),
            project_keys=[project.key for project in rows],
        )
        return ProjectListResponse(
            data=[
                ProjectListItemResponse(
                    **_project_to_response(project).model_dump(),
                    memory_count=memory_counts[project.key],
                )
                for project in rows
            ],
            can_manage=_can_manage_projects(request),
        )

    @projects_router.post("", response_model=ProjectResponse, status_code=201)
    async def create_project_route(
        request: Request,
        req: ProjectCreateRequest,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        _require_project_management(request)
        key = (req.key or _derive_project_key(req.name)).strip()
        if not key:
            raise HTTPException(status_code=400, detail="project key cannot be empty")
        if key.upper() in RESERVED_PROJECT_KEYS:
            raise _reserved_project_conflict(key.upper())
        adapters = await _build_project_adapters(db, config, runtime_provider)
        try:
            created = await adapters.relational.create_project(
                key=key,
                name=req.name,
                is_shared=(req.kind == "shared"),
            )
        except ValueError:
            raise HTTPException(
                status_code=409,
                detail=f"A project with the code {key} already exists. Pick another name or code.",
            )
        return _project_to_response(created)

    @projects_router.patch("/{project_id}", response_model=ProjectResponse)
    async def update_project_route(
        request: Request,
        project_id: str,
        req: ProjectUpdateRequest,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        _require_project_management(request)
        adapters = await _build_project_adapters(db, config, runtime_provider)
        await _require_mutable_project(adapters.relational, project_id)
        is_shared: bool | None = None
        if req.kind is not None:
            is_shared = req.kind == "shared"
        updated = await adapters.relational.update_project(
            project_id,
            name=req.name,
            is_shared=is_shared,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="project not found")
        return _project_to_response(updated)

    @projects_router.get("/{project_id}/deletion-impact", response_model=ProjectDeletionImpactResponse)
    async def get_project_deletion_impact(
        request: Request,
        project_id: str,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        """Count what deleting the project changes, so the admin can confirm it knowingly."""
        _require_project_management(request)
        adapters = await _build_project_adapters(db, config, runtime_provider)
        await _require_mutable_project(adapters.relational, project_id)
        memory_ids = await adapters.relational.list_project_memory_ids(project_id)
        released_source_ids = await adapters.relational.list_sources_released_by_project_deletion(project_id)
        return ProjectDeletionImpactResponse(memory_count=len(memory_ids), source_count=len(released_source_ids))

    @projects_router.delete(
        "/{project_id}",
        response_model=ProjectDeleteResponse,
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def delete_project_route(
        request: Request,
        project_id: str,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        _require_project_management(request)
        adapters = await _build_project_adapters(db, config, runtime_provider)
        await _require_mutable_project(adapters.relational, project_id)
        try:
            affected = await adapters.relational.list_project_memory_ids(project_id)
        except LookupError:
            raise HTTPException(status_code=404, detail="project not found")
        memory_store = await _build_memory_store(db, config, runtime_provider)
        # Vector metadata moves first so a failure here aborts the
        # transaction with both stores still pointing at the original
        # project. Only after the vector channel reports success does the
        # relational transaction rebucket the memories, release the Source
        # bindings and drop the project row together.
        await memory_store.rebucket_project_memories(
            affected,
            UNSORTED_PROJECT_KEY,
        )
        released_source_ids = await adapters.relational.commit_project_deletion(project_id, affected)
        return ProjectDeleteResponse(
            id=project_id,
            rebucketed_count=len(affected),
            rebucketed_memory_ids=affected,
            released_source_count=len(released_source_ids),
        )

    # ===================================================================
    # Memory Reviews
    # ===================================================================

    @local_agent_router.post(
        "/jobs",
        status_code=201,
        response_model=LocalAgentJobCreateResponse,
        response_model_exclude_unset=True,
    )
    async def create_local_agent_job(
        req: LocalAgentJobCreateRequest,
        request: Request,
        db: Database = Depends(get_db),
        current_workspace_id: str = Depends(get_workspace_id),
    ):
        requester = resolve_request_principal(request)
        source_id = req.source_id.strip()
        payload = dict(req.payload)
        if req.retry_job_id is not None and req.operation not in LOCAL_AGENT_SYNC_OPERATIONS:
            raise HTTPException(status_code=400, detail="retry_target_requires_sync_operation")
        device_id: str | None = None
        if req.operation in LOCAL_AGENT_SYNC_OPERATIONS:
            if req.device_id is not None:
                raise HTTPException(status_code=400, detail="local_agent_sync_names_no_device")
            if not source_id:
                raise HTTPException(status_code=400, detail="local_agent_sync_requires_source_id")
            source = await db.get_source(source_id)
            if source is None:
                raise HTTPException(status_code=404, detail="local_agent_source_not_found")
            _require_source_discoverability(request, source)
            if source.get("status") != "active":
                # Checked here, where the Source is read: the job store may keep jobs elsewhere.
                raise HTTPException(status_code=409, detail="source_not_active")
            try:
                target = collection_target(source)
            except SourceCollectionUnavailable as exc:
                raise _source_run_http_error(exc) from exc
            if target is None or target.operation != req.operation or source["type"] != req.source_type:
                raise HTTPException(status_code=400, detail="local_agent_operation_source_mismatch")
            if requester != target.owner:
                raise HTTPException(status_code=403, detail="local_agent_sync_execution_owner_forbidden")
            # A sync job is a sync of its Source, whichever route a person asks it from.
            try:
                receipt = await get_source_runs(request).sync(
                    source,
                    requested_by=requester,
                    force_full_sync=bool(payload.get("force_full_sync")),
                    dry_run=bool(payload.get("dry_run")),
                    retry_job_id=req.retry_job_id,
                )
            except SOURCE_RUN_REFUSALS as exc:
                raise _source_run_http_error(exc) from exc
            if not isinstance(receipt, CollectionJobQueued):
                # The Source moved to the server since it was read.
                raise HTTPException(status_code=409, detail="local_agent_operation_source_mismatch")
            current_job = await _job_store(request).get_local_agent_job(receipt.job_id)
            return {
                "job_id": receipt.job_id,
                "status": current_job["status"],
                "created_at": current_job["created_at"],
                "coalesced": not receipt.created,
            }
        elif req.operation in {CREDENTIAL_KEY_OPERATION, CREDENTIAL_STORE_OPERATION}:
            source = await _token_entry_source(request, db, source_id, req.source_type)
            owner = requester
            device_id = _source_execution_device(source, requester, req.device_id)
            if req.operation == CREDENTIAL_KEY_OPERATION:
                payload = {"source_id": source_id, "source_type": source["type"]}
            else:
                payload = await _credential_store_payload(
                    request, source, payload, requester=requester, device_id=device_id, workspace_id=current_workspace_id
                )
        elif req.operation == CREDENTIAL_CHECK_OPERATION:
            source = await _credential_check_source(request, db, source_id, req.source_type)
            owner = requester
            payload = credential_check_job_payload(source)
            if source_runs_on_device(source):
                device_id = _source_execution_device(source, requester, req.device_id)
            elif req.device_id is not None:
                device_id = await _choosers_device(_job_store(request), chooser=requester, device_id=req.device_id)
        else:
            expected_type = LOCAL_AGENT_SETUP_OPERATION_SOURCE_TYPES.get(req.operation)
            if expected_type is None:
                raise HTTPException(status_code=400, detail="unsupported_local_agent_operation")
            if expected_type != req.source_type:
                raise HTTPException(status_code=400, detail="local_agent_operation_source_type_mismatch")
            if resolve_request_workspace_role(request) not in {"workspace_admin", "member"}:
                raise HTTPException(status_code=403, detail="local_agent_job_forbidden")
            owner = requester
            descriptor = source_type_descriptor(expected_type)
            if descriptor is not None and descriptor.device_location_fields:
                saved = await db.get_source(source_id) if source_id else None
                if source_id and saved is None:
                    raise HTTPException(status_code=404, detail="local_agent_source_not_found")
                if saved is not None:
                    _require_source_discoverability(request, saved)
                if req.device_id is not None or saved is None or not source_runs_on_device(saved):
                    # A device location is picked on the device chosen in Where it runs.
                    device_id = await _choosers_device(_job_store(request), chooser=requester, device_id=req.device_id)
                else:
                    device_id = _source_execution_device(saved, requester, None)
            elif req.device_id is not None:
                device_id = await _choosers_device(_job_store(request), chooser=requester, device_id=req.device_id)
        payload.pop("created_by_user_id", None)
        payload.pop("execution_owner_user_id", None)
        job_id = f"laj-{uuid.uuid4().hex}"
        await _job_store(request).insert_local_agent_job(
            job_id=job_id,
            workspace_id=current_workspace_id,
            source_id=source_id,
            source_type=req.source_type,
            operation=req.operation,
            payload=payload,
            created_by_user_id=requester,
            execution_owner_user_id=owner,
            device_id=device_id,
        )
        return {"job_id": job_id, "status": "queued", "coalesced": False}

    def _source_execution_device(source: Mapping[str, Any], requester: str, requested: str | None) -> str:
        """The device a setup job for a saved device Source runs on: its execution device.

        Only the Source's execution owner sets it up there, since a job runs
        only on a device of its owner (403
        ``setup_job_execution_owner_forbidden``; another member chooses their
        own device in Where it runs instead). The request may name the device
        but not change it (400 ``execution_device_invalid``); 409
        ``execution_device_required`` while the Source has none.
        """

        if execution_owner_user_id(source) != requester:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "setup_job_execution_owner_forbidden",
                    "message": "This source runs on another person's computer; choose your own in Where it runs.",
                },
            )
        device_id = source.get("execution_device_id")
        if not device_id:
            raise HTTPException(status_code=409, detail=EXECUTION_DEVICE_REQUIRED_DETAIL)
        if requested is not None and requested != device_id:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": EXECUTION_DEVICE_INVALID,
                    "message": "This source's setup runs on its execution device; move it there first.",
                },
            )
        return str(device_id)

    async def _token_entry_source(
        request: Request, db: Database, source_id: str, source_type: str
    ) -> dict[str, Any]:
        """The Source a sealed token entry stores a token for: a device Source that signs in with one.

        Its token lives on its execution device, so only its execution owner
        enters it there (``_source_execution_device``); a server Source keeps
        its token in its configuration (400 ``token_entry_requires_device_source``),
        and one that signs in with a browser session has no token
        (400 ``token_entry_requires_token``).
        """

        from apive.local_agent.device_sources import credential_fields

        if not source_id:
            raise HTTPException(
                status_code=400,
                detail={"code": "token_entry_requires_source_id", "message": "Name the source whose token you enter."},
            )
        source = await db.get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="local_agent_source_not_found")
        _require_source_discoverability(request, source)
        if source["type"] != source_type:
            raise HTTPException(status_code=400, detail="local_agent_operation_source_type_mismatch")
        if not source_runs_on_device(source):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "token_entry_requires_device_source",
                    "message": "A server source keeps its token in its configuration; enter it there.",
                },
            )
        config = source.get("config") or {}
        if signs_in_with_browser_session(source_type, config) or not credential_fields(source_type, config):
            raise HTTPException(
                status_code=400,
                detail={"code": "token_entry_requires_token", "message": "This source signs in with a browser session, not a token."},
            )
        return source

    async def _credential_store_payload(
        request: Request,
        source: Mapping[str, Any],
        entry: Mapping[str, Any],
        *,
        requester: str,
        device_id: str,
        workspace_id: str,
    ) -> dict[str, Any]:
        """The ``credential_store`` job's payload: the Source without secrets, and the sealed token it relays.

        The entry names its ``credential_key`` job, which must be this
        workspace's and this Source's, the requester's own, for the same
        device and succeeded
        (409 ``credential_key_not_ready``), less than the key's lifetime ago
        (409 ``credential_key_expired``); the device itself refuses a key it
        no longer holds. ``scope`` is ``site`` only for a Source the server
        names a site for (:func:`token_site`).
        """

        key_job_id = entry.get("key_job_id")
        scope = entry.get("scope")
        sealed = entry.get("sealed")
        parts = ("public_key", "iv", "ciphertext")
        if (
            not isinstance(key_job_id, str)
            or scope not in ENTRY_SCOPES
            or not isinstance(sealed, Mapping)
            or set(sealed) != set(parts)
            or not all(isinstance(sealed[part], str) and 0 < len(sealed[part]) <= 16384 for part in parts)
        ):
            raise HTTPException(
                status_code=400,
                detail={"code": "credential_store_entry_invalid", "message": "The sealed token is malformed. Save the token again."},
            )
        if scope == SCOPE_SITE and token_site(str(source["type"]), source.get("config") or {}) is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "credential_store_scope_invalid",
                    "message": "This source keeps its token for itself, not for a site.",
                },
            )
        key_job = await _job_store(request).get_local_agent_job(key_job_id)
        if (
            key_job is None
            or key_job.get("operation") != CREDENTIAL_KEY_OPERATION
            or key_job.get("workspace_id") != workspace_id
            or key_job.get("source_id") != source["id"]
            or key_job.get("execution_owner_user_id") != requester
            or key_job.get("device_id") != device_id
            or key_job.get("status") != "succeeded"
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "credential_key_not_ready",
                    "message": "The computer's one-time key for this token is not ready. Save the token again.",
                },
            )
        finished_at = datetime.fromisoformat(str(key_job["finished_at"]))
        if finished_at.tzinfo is None:
            finished_at = finished_at.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - finished_at).total_seconds() >= SEALED_ENTRY_KEY_SECONDS:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": CREDENTIAL_KEY_EXPIRED,
                    "message": "The computer's one-time key for this token expired. Save the token again.",
                },
            )
        return {
            **credential_check_job_payload(source),
            "key_job_id": key_job_id,
            "scope": scope,
            "sealed": {part: sealed[part] for part in parts},
        }

    async def _credential_check_source(
        request: Request, db: Database, source_id: str, source_type: str
    ) -> dict[str, Any]:
        """The Source a ``credential_check`` job checks.

        A device Source's credential lives on its execution device, so only
        its execution owner checks it, and the job runs on that device. A
        server Source's credential is checked on the server, so a job for one
        only captures a browser session, which any member who manages the
        Source may do from their own computer.
        """

        requester = resolve_request_principal(request)
        if not source_id:
            raise HTTPException(status_code=400, detail="credential_check_requires_source_id")
        source = await db.get_source(source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="local_agent_source_not_found")
        _require_source_discoverability(request, source)
        if source["type"] != source_type:
            raise HTTPException(status_code=400, detail="local_agent_operation_source_type_mismatch")
        if source_runs_on_device(source):
            if execution_owner_user_id(source) != requester:
                raise HTTPException(status_code=403, detail="credential_check_execution_owner_forbidden")
        else:
            if not signs_in_with_browser_session(source_type, source.get("config") or {}):
                raise HTTPException(status_code=400, detail="credential_check_requires_browser_session")
            if resolve_request_workspace_role(request) not in {"workspace_admin", "member"}:
                raise HTTPException(status_code=403, detail="local_agent_job_forbidden")
        return source

    @local_agent_router.get("/jobs/current", response_model=LocalAgentJobListResponse)
    async def read_current_local_agent_jobs(
        request: Request,
        db: Database = Depends(get_db),
        workspace_id: str = Depends(get_workspace_id),
    ):
        jobs = await _job_store(request).list_current_local_agent_jobs(
            workspace_id=workspace_id,
            user_id=resolve_request_principal(request),
        )
        return {"data": [shape_local_agent_job(job) for job in jobs]}

    # -- Include all routers --
    # Local tool — no auth required. All routers accessible directly.
    app.include_router(auth_router)
    app.include_router(health_router)
    app.include_router(document_router)
    app.include_router(source_artifact_router)
    app.include_router(source_unit_router)
    app.include_router(passage_router)
    app.include_router(search_router)
    app.include_router(gene_router)
    app.include_router(source_router)
    app.include_router(evaluation_router)
    app.include_router(source_list_router)
    app.include_router(hook_router)
    app.include_router(model_settings_router)
    app.include_router(projects_router)
    app.include_router(local_agent_router)
    if serves_daemons:
        app.include_router(build_local_agent_host_router())
    if extensions is None:
        from apive.server.memory_api import build_memory_routers

        extensions = (build_memory_routers,)
    deps = AdminRouterDeps(get_search_engine=get_search_engine)
    for build_routers in extensions:
        for router in build_routers(deps):
            app.include_router(router)

    return app


# ---------------------------------------------------------------------------
# JSON error helper
# ---------------------------------------------------------------------------


def _json_error(status_code: int, message: str):
    """Return a JSONResponse with an error body."""
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=status_code,
        content={"error": message, "status_code": status_code},
    )
