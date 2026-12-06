"""The admin API routes of the Memory module: Memories, Relations, Relation discovery, Reviews, Entities
and the offline agent evaluation (``apive.server.memory_evaluation_api``).

``build_memory_routers`` is a router factory that ``create_admin_app`` calls
with the app's dependencies (OSS ADR 0062). The shared search route,
``POST /api/v1/memories/search``, stays with the core.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from urllib.parse import quote
from dataclasses import asdict, dataclass
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from apive.config import AppConfig
from apive.storage.memory_records.audit import AuditContext
from apive.storage.memory_records.memory_relation import (
    MAX_RELATIONS_PER_MEMORY,
    MemoryRelationLabel,
    RelationDismissalConflict,
)
from apive.memory.cross_source_conflict_reviews import ReviewLabelOverrideError
from apive.memory.cross_source_review_conversion import (
    apply_conversion,
    build_conversion_plan,
    delete_converted_reviews,
)
from apive.storage.memory_records.cross_source_review import (
    CrossSourceReviewConversionConflict,
    CrossSourceReviewConversionReceipt,
)
from apive.memory.relation_discovery import (
    DEFAULT_RELATION_DISCOVERY_BUDGET,
)
from apive.storage.memory_records.relation_discovery_contract import (
    RelationDiscoveryWork,
    RelationDiscoveryWorkSelection,
    RelationDiscoveryWorkState,
)
from apive.memory.memory_relation_reader import (
    dismiss_relation,
    dismissed_relation_views,
    list_relation_pairs,
    read_memory_relations,
    relation_notice,
)
from apive.storage.memory_records.lifecycle import normalize_memory_status
from apive.storage.memory_records.lifecycle_plan import (
    LifecycleMutationType,
    LifecyclePlan,
    LifecycleReview,
    LifecycleReviewStatus,
    lifecycle_review_candidate_memory_id,
)
from apive.memory.lifecycle_service import (
    MaintenanceClosureEntry,
    MemoryLifecycleConflict,
    MemoryLifecycleNotFound,
    MemoryLifecycleService,
    is_source_backed,
)
from apive.memory.review_service import (
    ReviewAlreadyResolved,
    ReviewError,
    ReviewKindUnsupported,
    ReviewNotFound,
    ReviewService,
    ReviewStaleConflict,
)
from apive.memory.review_presentation import (
    ReviewPresentation,
    present_lifecycle_review,
    present_memory_review,
)
from apive.storage.memory_records.review_decision import (
    lifecycle_review_decision_fingerprint,
    memory_review_decision_fingerprint,
)
from apive.models import (
    Entity,
    Memory,
    MemoryRelationContext,
    MemoryReview,
    MemorySourceRef,
    MemoryType,
    ReviewKind,
    SourceUnitInput,
    VIRTUAL_DOCUMENT_SOURCE_IDS,
    Visibility,
    canonicalize_entity_name,
)
from apive.provenance import (
    DocumentArtifactStore,
    source_unit_content_url,
    source_unit_pdf_url,
)
from apive.storage.filters import SourceFilter
from apive.runtime import (
    DefaultRuntimeProvider,
    RuntimeProvider,
)
from apive.server.review_admin_service import (
    QueuedMemoryReview, QueuedLifecycleReview, ReviewQueue,
    is_memory_review_stale, read_open_review_ids, read_review_queue, review_access_scope, review_is_visible,
)
from apive.server.memory_admin_service import (
    list_memory_admin_page,
    pick_origin_source_type,
)
from apive.server.source_admin_service import (
    can_manage_source,
    can_manage_workspace,
)
from apive.server.principal import resolve_request_principal
from apive.storage.admin_memory import MemoryAdminListFilters
from apive.storage.filters import SearchTimeRange
from apive.storage.database import Database

from apive.server.admin_api import (
    ACTIVE_MEMORY_STATUSES,
    CrossSourceReviewLabelsRequest,
    INCLUDE_PRIVATE_DESCRIPTION,
    MemoryRelationDetail,
    MemorySourceRefDetail,
    MemoryStatEntry,
    RelatedMemoryDetail,
    RelationLabelLiteral,
    _dt_iso,
    _inline_content_disposition,
    _json_ready,
    _require_maintenance_operator,
    _require_source_discoverability,
    _require_source_management,
    _source_management_forbidden,
    _workspace_default_scope,
    get_config,
    get_db,
    get_document_store,
    get_runtime_provider,
    get_workspace_id,
    refuse_memory_writes_during_reindex,
    resolve_request_workspace_role,
)
from apive.memory.hooks import build_memory_store
from apive.memory.store import MemoryStore
from apive.server.extensions import AdminRouterDeps
from apive.server.memory_evaluation_api import build_memory_evaluation_router

logger = logging.getLogger(__name__)


async def _build_memory_store(
    db: Database,
    config: AppConfig,
    runtime_provider: RuntimeProvider | None = None,
    audit_context: AuditContext | None = None,
) -> MemoryStore:
    """Build a request-scoped memory store that embeds with the active embedding model."""

    return await build_memory_store(
        db,
        config,
        runtime_provider or DefaultRuntimeProvider(),
        audit_context=audit_context,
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

    def to_time_range(self) -> SearchTimeRange:
        return SearchTimeRange(
            after=self.start_at.astimezone(timezone.utc),
            before=self.end_at.astimezone(timezone.utc),
            date_type=self.date_type,
        )


MAX_REVIEW_PAGE_SIZE = 500


def _lifecycle_visibility_scope(request: Request):
    """Reviews and purges use caller access independently of lifecycle page filters."""
    return review_access_scope(resolve_request_principal(request))


@dataclass(frozen=True)
class _RequestCorrectionAuthority:
    actor_user_id: str
    workspace_role: str

    def can_manage_source(self, source: Mapping[str, Any]) -> bool:
        return can_manage_source(
            dict(source),
            viewer_id=self.actor_user_id,
            viewer_role=self.workspace_role,
        )

    def can_manage_workspace_memory(self) -> bool:
        return can_manage_workspace(self.workspace_role)


def _request_correction_authority(request: Request) -> _RequestCorrectionAuthority:
    return _RequestCorrectionAuthority(
        actor_user_id=resolve_request_principal(request),
        workspace_role=resolve_request_workspace_role(request),
    )


async def _require_visible_entity(
    request: Request,
    db: Database,
    entity_id: int,
    *,
    missing_detail: str = "Entity not found",
) -> tuple[Entity, int]:
    """Return the Entity and its visible linked Memory count, or 404 when the caller cannot discover it."""
    entity = await db.get_entity(entity_id)
    linked_count = await db.count_memories_for_entity(
        entity_id,
        scope=_workspace_default_scope(request, include_private=True),
    )
    if entity is None or linked_count == 0:
        raise HTTPException(status_code=404, detail=missing_detail)
    return entity, linked_count


def _require_entity_curation(request: Request) -> None:
    """Manual aliases and merges are workspace-wide, so only workspace administrators curate them."""
    if not can_manage_workspace(resolve_request_workspace_role(request)):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "entity_curation_forbidden",
                "message": "Only a workspace admin can change entity aliases or merge entities.",
            },
        )


async def _filter_visible_ids(db: Database, ids, scope) -> set[str]:
    """Return the subset of ``ids`` the caller may see under ``scope``."""
    if not hasattr(db, "db") and hasattr(db, "filter_visible_ids"):
        return await db.filter_visible_ids(list(ids), scope)

    from apive.storage.adapters.sqlite.relational import SqliteRelationalStore

    return await SqliteRelationalStore(db).filter_visible_ids(list(ids), scope)


async def _require_visible_relation_pair(
    db: Database,
    memory_id: str,
    counterpart_memory_id: str,
    scope,
) -> None:
    """Anyone who can see both Memories may act on their relation; others see no pair."""

    if memory_id == counterpart_memory_id:
        raise HTTPException(status_code=404, detail="Relation not found")
    visible = await _filter_visible_ids(db, [memory_id, counterpart_memory_id], scope)
    if {memory_id, counterpart_memory_id} - visible:
        raise HTTPException(status_code=404, detail="Relation not found")


async def _review_source_ids(
    db: Database,
    memories: list[Memory],
    *,
    cache: dict[str, tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    source_ids: list[str] = []
    for memory in memories:
        memory_source_ids = cache.get(memory.id) if cache is not None else None
        if memory_source_ids is None:
            memory_source_ids = tuple(
                source.source_id
                for source in await db.get_memory_sources(memory.id)
                if source.source_id and source.source_id not in VIRTUAL_DOCUMENT_SOURCE_IDS
            )
            if cache is not None:
                cache[memory.id] = memory_source_ids
        source_ids.extend(memory_source_ids)
    return tuple(dict.fromkeys(source_ids))


async def _require_memory_review_visibility(
    request: Request,
    db: Database,
    review: MemoryReview,
) -> tuple[Memory, Memory, tuple[Memory, ...]]:
    incumbent = await db.get_memory(review.incumbent_memory_id)
    challenger = await db.get_memory(review.challenger_memory_id)
    if incumbent is None or challenger is None:
        raise HTTPException(status_code=404, detail="Review not found")
    related_memories: list[Memory] = []
    for related in await db.list_memory_review_related_challengers(review.id):
        memory = await db.get_memory(related.challenger_memory_id)
        if memory is None:
            raise HTTPException(status_code=409, detail="Review participant is unavailable")
        related_memories.append(memory)
    participant_ids = {incumbent.id, challenger.id, *(memory.id for memory in related_memories)}
    visible = await _filter_visible_ids(
        db,
        participant_ids,
        _lifecycle_visibility_scope(request),
    )
    sources = await _memory_review_sources(db, [incumbent, challenger, *related_memories])
    if not review_is_visible(tuple(participant_ids), visible, sources, scope=_lifecycle_visibility_scope(request)):
        raise HTTPException(status_code=404, detail="Review not found")
    return incumbent, challenger, tuple(related_memories)


async def _memory_review_sources(
    db: Database,
    participants: Iterable[Memory],
) -> list[dict[str, Any] | None]:
    """Each Source behind the Review's participants, or None where the Source no longer exists."""
    return [await db.get_source(source_id) for source_id in await _review_source_ids(db, list(participants))]


def _can_decide_review(request: Request, sources: Iterable[Mapping[str, Any] | None]) -> bool:
    """A decision changes Memories of every Source behind the Review, so the caller must manage each one."""
    viewer_id = resolve_request_principal(request)
    viewer_role = resolve_request_workspace_role(request)
    return all(
        source is not None and can_manage_source(dict(source), viewer_id=viewer_id, viewer_role=viewer_role)
        for source in sources
    )


def _require_review_decision_authority(request: Request, sources: list[dict[str, Any]]) -> None:
    """Enforce `_can_decide_review`; a Source the caller cannot see is reported as missing."""
    for source in sources:
        _require_source_discoverability(request, source)
    if not _can_decide_review(request, sources):
        raise _source_management_forbidden()


async def _require_memory_review_management(
    request: Request,
    db: Database,
    review: MemoryReview,
) -> tuple[Memory, Memory, tuple[Memory, ...]]:
    participants = await _require_memory_review_visibility(request, db, review)
    incumbent, challenger, related = participants
    sources = await _memory_review_sources(db, [incumbent, challenger, *related])
    available = [source for source in sources if source is not None]
    if len(available) != len(sources):
        raise HTTPException(status_code=409, detail="Review source is unavailable")
    _require_review_decision_authority(request, available)
    return participants


async def _require_lifecycle_review_visibility(
    request: Request,
    db: Database,
    review: Any,
) -> None:
    candidate_id, _ = _lifecycle_candidate_payload(review.staged_evidence)
    participant_ids = [review.incumbent_memory_id]
    if candidate_id is not None and await db.get_memory(candidate_id) is not None:
        participant_ids.append(candidate_id)
    visible = await _filter_visible_ids(
        db,
        participant_ids,
        _lifecycle_visibility_scope(request),
    )
    participants = await db.list_memories_by_ids(participant_ids)
    sources = await _memory_review_sources(db, participants)
    if not review_is_visible(participant_ids, visible, sources, scope=_lifecycle_visibility_scope(request)):
        raise HTTPException(status_code=404, detail="Review not found")


def _require_workspace_memory_administration(request: Request) -> None:
    if not can_manage_workspace(resolve_request_workspace_role(request)):
        raise HTTPException(status_code=403, detail="workspace_admin_authority_required")


def _request_audit_context(request: Request) -> AuditContext:
    return AuditContext(actor_type="user", actor_id=resolve_request_principal(request))


# A dismissal note is a short explanation, not a document.
RELATION_DISMISSAL_NOTE_MAX_CHARS = 2000


class DismissedRelationDetail(BaseModel):
    """The Relation Dismissals in force for one pair; undoing them shows the relations again."""

    counterpart: RelatedMemoryDetail
    labels: list[RelationLabelLiteral]
    dismissed_by: str
    dismissed_at: str
    note: str | None = None


class RelationPairDetail(BaseModel):
    label: RelationLabelLiteral
    newer_memory_id: str | None = None
    decided_by: Literal["classifier", "review"]
    decided_at: str
    memories: list[RelatedMemoryDetail]


class RelationListResponse(BaseModel):
    data: list[RelationPairDetail]
    total: int
    limit: int
    offset: int


class RelationDismissalRequest(BaseModel):
    """Dismiss the relation the caller sees, bound to both contents it was shown for."""

    model_config = ConfigDict(extra="forbid")

    label: RelationLabelLiteral
    expected_content_hash: str = Field(min_length=1)
    counterpart_expected_content_hash: str = Field(min_length=1)
    note: str | None = Field(default=None, max_length=RELATION_DISMISSAL_NOTE_MAX_CHARS)


class RelationDismissalResponse(BaseModel):
    dismissal_id: str
    memory_low_id: str
    memory_high_id: str
    label: RelationLabelLiteral
    dismissed_by: str
    dismissed_at: str


class RelationRestoreResponse(BaseModel):
    restored_dismissal_ids: list[str]


class RelationDiscoveryWorkDetail(BaseModel):
    id: str
    memory_id: str
    source_id: str
    source_unit_id: str
    status: str
    attempts: int
    run_generation: int
    error: str | None = None
    error_code: str | None = None
    classifier_version: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    completed_at: str | None = None


class RelationDiscoveryWorkListResponse(BaseModel):
    data: list[RelationDiscoveryWorkDetail]
    total: int
    limit: int
    offset: int


class RelationDiscoveryWorkFilter(BaseModel):
    """Which finished discovery work an operator re-runs."""

    model_config = ConfigDict(extra="forbid")

    state: Literal["exhausted", "completed"]
    error_code: str | None = None
    updated_from: datetime | None = None
    updated_to: datetime | None = None
    classifier_version: str | None = None


class RelationDiscoveryRerunResponse(BaseModel):
    rerun_count: int


class CrossSourceReviewConversionReportResponse(BaseModel):
    report_id: str
    review_count: int
    # The relation each converted Review becomes, by Review id.
    relation_labels: dict[str, MemoryRelationLabel]
    dismissal_review_ids: list[str]
    discarded_review_ids: list[str]
    rerun_review_ids: list[str]
    nothing_to_rerun_review_ids: list[str]
    exhausted_work_ids: list[str]
    planned: dict[str, int]
    applied: bool


class CrossSourceReviewConversionApplyRequest(CrossSourceReviewLabelsRequest):
    """Apply a report with the relabels it was made with."""

    report_id: str = Field(min_length=1)


class CrossSourceReviewConversionReceiptResponse(BaseModel):
    report_id: str
    applied_by: str
    applied_at: str
    planned: dict[str, int]
    written: dict[str, int]
    complete: bool


class CrossSourceReviewDeletionRequest(BaseModel):
    """Delete converted Reviews once their labeled evaluation cases are frozen."""

    model_config = ConfigDict(extra="forbid")

    report_id: str = Field(min_length=1)
    cohort_id: str = Field(min_length=1)


class CrossSourceReviewDeletionResponse(BaseModel):
    report_id: str
    deleted_review_count: int


class MemoryDetailResponse(MemoryResponse):
    entity_refs: list[str] = []
    evidence: list[MemoryEvidenceGroupDetail] = []
    relation_notice: str | None = None
    dismissed_relations: list[DismissedRelationDetail] = []
    # Active Source Units support this Memory, so retiring it directly is
    # refused; ``is_source_backed`` defines the rule.
    source_backed: bool = False


class MemoryListResponse(BaseModel):
    data: list[MemoryResponse]
    total: int
    limit: int
    offset: int


class MemoryStatsResponse(BaseModel):
    by_type: list[MemoryStatEntry]
    by_status: list[MemoryStatEntry]
    total: int


class MemoryUpdateRequest(BaseModel):
    content: str | None = None
    status: str | None = None  # active, superseded, retired, decayed, pending_review


class MemoryRetireRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1)
    expected_content_hash: str = Field(min_length=1)


class MemoryLifecycleResponse(BaseModel):
    memory_id: str
    status: str


class MemoryMaintenanceClosureItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memory_id: str = Field(min_length=1)
    expected_content_hash: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class MemoryMaintenanceClosureReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[MemoryMaintenanceClosureItem] = Field(min_length=1, max_length=100)


class MemoryMaintenanceClosureApplyRequest(MemoryMaintenanceClosureReportRequest):
    expected_report_id: str = Field(min_length=1)


class MemoryMaintenanceClosureReportItemResponse(BaseModel):
    memory_id: str
    disposition: str


class MemoryMaintenanceClosureReportResponse(BaseModel):
    report_id: str
    ready_count: int
    entries: list[MemoryMaintenanceClosureReportItemResponse]


class MemoryMaintenanceClosureReceiptResponse(BaseModel):
    receipt_id: str
    report_id: str
    memory_id: str
    status: str
    authority: Literal["maintenance_operator"]
    operator_actor_id: str


class MemoryMaintenanceClosureApplyResponse(BaseModel):
    report_id: str
    receipts: list[MemoryMaintenanceClosureReceiptResponse]


class MemoryCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1)
    provenance: str = Field(min_length=1)
    memory_type: Literal["fact", "decision", "convention", "procedure"] = "fact"
    client: Literal["codex", "claude-code", "mcp"] = "codex"
    repo_identifier: str | None = None
    idempotency_key: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _ignore_client_confidence(cls, value: object) -> object:
        """A Memory has no confidence; a ``confidence`` sent by released plugins is ignored."""

        if isinstance(value, Mapping) and "confidence" in value:
            return {key: item for key, item in value.items() if key != "confidence"}
        return value


class MemoryCreateResponse(BaseModel):
    memory_id: str
    status: str


class MemoryCorrectionProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    replacement_content: str = Field(min_length=1)
    provenance: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    expected_content_hash: str = Field(min_length=1)
    replacement_kind: Literal["revision", "supersession"] = "supersession"


class MemoryCorrectionProposalResponse(BaseModel):
    memory_id: str
    replacement_memory_id: str
    outcome: Literal["applied", "review_created"]
    status: str
    replacement_kind: str
    review_id: str


class EntityAliasResponse(BaseModel):
    alias: str
    alias_normalized: str
    source: str
    created_at: str | None = None


class EntityResponse(BaseModel):
    id: int
    canonical_name: str
    display_name: str
    created_at: str | None = None


class EntityDetailResponse(EntityResponse):
    aliases: list[EntityAliasResponse] = []
    linked_memory_count: int = 0
    can_curate: bool = False


class EntityListResponse(BaseModel):
    data: list[EntityResponse]
    total: int


class MergeEntitiesRequest(BaseModel):
    source_id: int
    target_id: int


class AddAliasRequest(BaseModel):
    alias: str


class MergedEntitiesResponse(BaseModel):
    """The two Entities a merge joined: the source is gone, the target holds its references."""

    source_id: int
    source_name: str
    target_id: int
    target_name: str


class EntityMergeResponse(BaseModel):
    ok: bool
    merged: MergedEntitiesResponse


class EntityAliasListResponse(BaseModel):
    data: list[EntityAliasResponse]


class EntityAliasAddedResponse(BaseModel):
    """The manual alias as given and the normalised form that matching reads."""

    ok: bool
    alias: str
    alias_normalized: str


class OkResponse(BaseModel):
    """A change that reports only that it was made."""

    ok: bool


class MemoryReviewMemorySummary(BaseModel):
    id: str
    memory_type: str
    content: str
    corroboration_count: int
    status: str
    entity_refs: list[str] = []
    evidence: list[MemoryEvidenceGroupDetail] = []
    created_at: str | None = None
    updated_at: str | None = None
    origin_source_type: str | None = None
    origin_client: str | None = None


class ReviewActionPresentationResponse(BaseModel):
    key: Literal[
        "use_latest_state",
        "keep_current_state",
    ]
    decision: Literal["approve", "reject"]
    label: str
    consequence: str
    requires_note: bool


class ReviewPresentationResponse(BaseModel):
    decision_label: Literal["Updated", "Support removed"]
    summary: str
    why_human: str
    current_label: str
    proposed_label: str
    proposed_empty_text: str
    actions: list[ReviewActionPresentationResponse]
    technical_reason: str | None = None


class MemoryReviewResponse(BaseModel):
    id: str
    kind: str
    status: str
    review_origin: Literal["memory", "lifecycle"] = "memory"
    source_id: str | None = None
    source_name: str | None = None
    incumbent_memory_id: str
    challenger_memory_id: str | None
    reason: str | None = None
    review_note: str | None = None
    reviewer: str | None = None
    expected_incumbent_updated_at: str | None = None
    expected_challenger_updated_at: str | None = None
    replacement_kind: str = "supersession"
    created_at: str | None = None
    resolved_at: str | None = None
    is_stale: bool = False
    decision_fingerprint: str
    presentation: ReviewPresentationResponse
    can_decide: bool = Field(
        description=(
            "Whether the caller has the authority to decide this Review: it manages every Source behind it. "
            "The status says whether a decision is still open."
        ),
    )


class MemoryReviewListItemResponse(MemoryReviewResponse):
    incumbent: MemoryReviewMemorySummary | None = None
    challenger: MemoryReviewMemorySummary | None = None


class MemoryReviewListResponse(BaseModel):
    data: list[MemoryReviewListItemResponse]
    total: int
    limit: int
    offset: int


class MemoryReviewDetailResponse(MemoryReviewResponse):
    incumbent: MemoryReviewMemorySummary | None = None
    challenger: MemoryReviewMemorySummary | None = None
    related_challengers: list[MemoryReviewMemorySummary] = Field(default_factory=list)


class MemoryReviewDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_fingerprint: str = Field(min_length=1)
    note: str | None = None


class MemoryReviewManifestDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_id: str = Field(min_length=1)
    decision: Literal["approve", "reject"]
    expected_fingerprint: str = Field(min_length=1)
    note: str | None = None
    rationale: str | None = Field(default=None, max_length=2000)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    risk: Literal["low", "medium", "high"] = "medium"


class MemoryReviewDecisionManifestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decisions: list[MemoryReviewManifestDecision] = Field(min_length=1, max_length=50)
    validation_receipt: str | None = Field(default=None, min_length=1)

    @field_validator("decisions")
    @classmethod
    def _unique_review_ids(
        cls,
        decisions: list[MemoryReviewManifestDecision],
    ) -> list[MemoryReviewManifestDecision]:
        review_ids = [item.review_id for item in decisions]
        if len(set(review_ids)) != len(review_ids):
            raise ValueError("decision manifest contains duplicate review_id values")
        return decisions


class MemoryReviewDecisionResult(BaseModel):
    review_id: str
    decision: Literal["approve", "reject"]
    outcome: Literal[
        "ready",
        "applied",
        "already_applied",
        "stale",
        "forbidden",
        "not_found",
        "invalid",
        "failed",
    ]
    status: str | None = None
    message: str | None = None
    decision_label: str | None = None
    consequence: str | None = None


class MemoryReviewDecisionManifestResponse(BaseModel):
    mode: Literal["validate", "apply"]
    results: list[MemoryReviewDecisionResult]
    ready: int = 0
    applied: int = 0
    already_applied: int = 0
    stale: int = 0
    forbidden: int = 0
    failed: int = 0
    validation_receipt: str | None = None


def _memory_evidence_document_detail(
    doc_id: str,
    doc: Any | None,
    source_row: Any | None,
    unit_input: SourceUnitInput | None,
    config: AppConfig | None = None,
    artifact_store: DocumentArtifactStore | None = None,
) -> MemoryEvidenceDocumentDetail:
    """Describe the Document of one Evidence group; its links read the supporting Unit's stored input."""
    content_url = source_unit_content_url(unit_input, config, artifact_store)
    pdf_url = source_unit_pdf_url(unit_input, config, artifact_store)
    return MemoryEvidenceDocumentDetail(
        doc_id=doc_id,
        title=doc.title if doc else None,
        source_url=doc.source_url if doc else None,
        content_url=content_url,
        pdf_url=pdf_url,
        source_updated_at=(
            _dt_iso(source_row.source_updated_at)
            if source_row is not None
            else None
        ),
    )


def _application_document_evidence_detail(
    source_row: Any,
    *,
    document: MemoryEvidenceDocumentDetail,
) -> MemoryEvidenceGroupDetail:
    excerpt = source_row.excerpt
    digest = (
        hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
        if isinstance(excerpt, str)
        else None
    )
    return MemoryEvidenceGroupDetail(
        kind="document",
        support_ids=[],
        source_id=str(source_row.source_id),
        source_type=source_row.source_type,
        doc_id=source_row.doc_id,
        document=document,
        current=True,
        items=[
            MemoryEvidenceItemDetail(
                authority="application_document",
                role="primary",
                kind="text",
                support_contribution=True,
                anchor_kind="document",
                excerpt=excerpt,
                raw_content_sha256=digest,
                presentation_sha256=digest,
                current=True,
            )
        ],
    )


async def _memory_evidence_details(
    db: Database,
    memory_id: str,
    *,
    request: Request,
    config: AppConfig | None,
    artifact_store: DocumentArtifactStore | None,
) -> list[MemoryEvidenceGroupDetail]:
    """Build the sole visibility-safe Memory provenance projection."""

    raw_sources = await db.get_memory_sources(memory_id)
    raw_source_by_key = {
        (str(source.source_id), source.doc_id): source for source in raw_sources
    }
    details: list[MemoryEvidenceGroupDetail] = []
    seen_source_keys: set[tuple[str, str]] = set()
    for group in await db.get_memory_evidence_units(memory_id):
        if not group.visible_to(resolve_request_principal(request)):
            continue
        source = await db.get_source(group.source_id)
        if source is None:
            continue
        try:
            _require_source_discoverability(request, source)
        except HTTPException:
            # An unreadable supporting item omits the complete Unit.
            continue
        source_row = (
            raw_source_by_key.get((group.source_id, group.doc_id))
            if group.doc_id is not None
            else None
        )
        document = None
        if group.doc_id is not None:
            seen_source_keys.add((group.source_id, group.doc_id))
            doc = await db.get_document(group.doc_id)
            unit_input = await db.get_source_unit_input(group.source_unit_id)
            if unit_input is not None and unit_input.unit_revision_id != group.source_unit_revision_id:
                # A latest-input document link is navigation, not proof of this
                # historical Evidence. Keep the pinned excerpt, never substitute
                # another revision as its supporting content/PDF.
                unit_input = None
            document = _memory_evidence_document_detail(
                group.doc_id,
                doc,
                source_row,
                unit_input,
                config,
                artifact_store,
            )
        details.append(
            _memory_evidence_unit_detail(group, document=document, memory_id=memory_id)
        )

    for source_row in raw_sources:
        if source_row.has_unit_support:
            # Unit-backed provenance is emitted only through the verified Unit,
            # including its complete supporting parts and visibility checks.
            continue
        source_id = str(source_row.source_id)
        key = (source_id, source_row.doc_id)
        if key in seen_source_keys:
            continue
        if source_id not in VIRTUAL_DOCUMENT_SOURCE_IDS:
            source = await db.get_source(source_id)
            if source is None:
                continue
            try:
                _require_source_discoverability(request, source)
            except HTTPException:
                continue
        doc = await db.get_document(source_row.doc_id)
        source_unit = (
            await db.find_source_unit_by_document_id(source_id, source_row.doc_id, current_only=True)
            if source_id not in VIRTUAL_DOCUMENT_SOURCE_IDS
            else None
        )
        document = _memory_evidence_document_detail(
            source_row.doc_id,
            doc,
            source_row,
            await db.get_source_unit_input(source_unit.id) if source_unit is not None else None,
            config,
            artifact_store,
        )
        details.append(
            _application_document_evidence_detail(
                source_row,
                document=document,
            )
        )
        seen_source_keys.add(key)
    return details


async def _origin_source_types(db: Database, memory_ids: list[str]) -> dict[str, tuple[str, str | None]]:
    """Map memory id -> (origin_source_type, origin_client) for a batch of memories in one query.
    Memories with no source are omitted."""
    grouped = await db.get_origin_source_pairs(memory_ids)
    origins: dict[str, tuple[str, str | None]] = {}
    for mid, pairs in grouped.items():
        source_type, client = _pick_origin_source_type(pairs)
        if source_type is not None:
            origins[mid] = (source_type, client)
    return origins


def _review_to_response(
    review: MemoryReview,
    *,
    incumbent: Memory | None = None,
    challenger: Memory | None = None,
    related_challengers: tuple[Memory, ...] = (),
    can_decide: bool,
) -> MemoryReviewResponse:
    return MemoryReviewResponse(
        id=review.id,
        kind=review.kind,
        status=review.status,
        incumbent_memory_id=review.incumbent_memory_id,
        challenger_memory_id=review.challenger_memory_id,
        reason=review.reason,
        review_note=review.review_note,
        reviewer=review.reviewer,
        expected_incumbent_updated_at=review.expected_incumbent_updated_at,
        expected_challenger_updated_at=review.expected_challenger_updated_at,
        replacement_kind=review.replacement_kind,
        created_at=_dt_iso(review.created_at),
        resolved_at=_dt_iso(review.resolved_at),
        is_stale=is_memory_review_stale(review, incumbent, challenger),
        decision_fingerprint=memory_review_decision_fingerprint(review, related_challengers),
        presentation=_presentation_response(
            present_memory_review(
                reason=review.reason,
                source_backed_correction=review.expected_support_set_hash is not None,
            )
        ),
        can_decide=can_decide,
    )


def _relation_discovery_selection(
    *,
    state: str,
    error_code: str | None,
    updated_from: datetime | None,
    updated_to: datetime | None,
    classifier_version: str | None,
) -> RelationDiscoveryWorkSelection:
    return RelationDiscoveryWorkSelection(
        state=RelationDiscoveryWorkState(state),
        max_attempts=DEFAULT_RELATION_DISCOVERY_BUDGET.max_attempts,
        error_code=error_code,
        updated_from=updated_from,
        updated_to=updated_to,
        classifier_version=classifier_version,
    )


def _relation_discovery_work_detail(work: RelationDiscoveryWork) -> RelationDiscoveryWorkDetail:
    return RelationDiscoveryWorkDetail(
        id=work.request.id,
        memory_id=work.request.memory_id,
        source_id=work.request.source_id,
        source_unit_id=work.request.source_unit_id,
        status=work.status.value,
        attempts=work.attempts,
        run_generation=work.run_generation,
        error=work.error,
        error_code=work.error_code,
        classifier_version=work.classifier_version,
        created_at=work.created_at,
        updated_at=work.updated_at,
        completed_at=work.completed_at,
    )


def _conversion_receipt_response(
    receipt: CrossSourceReviewConversionReceipt,
) -> CrossSourceReviewConversionReceiptResponse:
    return CrossSourceReviewConversionReceiptResponse(
        report_id=receipt.report_id,
        applied_by=receipt.applied_by,
        applied_at=receipt.applied_at,
        planned=dict(receipt.planned),
        written=dict(receipt.written),
        complete=receipt.complete,
    )


async def _get_supersede_review(db: Database, review_id: str) -> MemoryReview | None:
    """The workbench Review with this id; supersede is the only Memory Review kind."""

    review = await db.get_memory_review(review_id)
    return review if review is not None and review.kind == ReviewKind.SUPERSEDE.value else None


def _presentation_response(value: ReviewPresentation) -> ReviewPresentationResponse:
    return ReviewPresentationResponse.model_validate(value.to_dict())


async def _build_memory_summary(
    db: Database,
    memory: Memory,
    request: Request,
    config: AppConfig | None = None,
    artifact_store: DocumentArtifactStore | None = None,
) -> MemoryReviewMemorySummary:
    """Hydrate a memory with provenance and entity refs for the review detail view."""
    evidence = await _memory_evidence_details(
        db,
        memory.id,
        request=request,
        config=config,
        artifact_store=artifact_store,
    )
    entity_names = await db.get_memory_entity_names(memory.id)

    return MemoryReviewMemorySummary(
        id=memory.id,
        memory_type=memory.memory_type,
        content=memory.content,
        corroboration_count=memory.corroboration_count,
        status=memory.status,
        entity_refs=entity_names,
        evidence=evidence,
        created_at=_dt_iso(memory.created_at),
        updated_at=_dt_iso(memory.updated_at),
    )


async def _memory_review_detail_response(
    db: Database,
    review: MemoryReview,
    *,
    request: Request,
    incumbent: Memory | None,
    challenger: Memory | None,
    related_challengers: tuple[Memory, ...],
    config: AppConfig | None = None,
    artifact_store: DocumentArtifactStore | None = None,
) -> MemoryReviewDetailResponse:
    participants = [memory for memory in (incumbent, challenger, *related_challengers) if memory is not None]
    base = _review_to_response(
        review,
        incumbent=incumbent,
        challenger=challenger,
        related_challengers=related_challengers,
        can_decide=_can_decide_review(request, await _memory_review_sources(db, participants)),
    )

    async def summary(memory: Memory | None) -> MemoryReviewMemorySummary | None:
        return await _build_memory_summary(db, memory, request, config, artifact_store) if memory else None

    return MemoryReviewDetailResponse(
        **base.model_dump(),
        incumbent=await summary(incumbent),
        challenger=await summary(challenger),
        related_challengers=[
            await _build_memory_summary(db, related, request, config, artifact_store)
            for related in related_challengers
        ],
    )


def _build_memory_review_list_summary(
    memory: Memory,
    *,
    origin_source_type: str | None = None,
    origin_client: str | None = None,
) -> MemoryReviewMemorySummary:
    """Build the review-queue list snapshot without full provenance hydration."""
    return MemoryReviewMemorySummary(
        id=memory.id,
        memory_type=memory.memory_type,
        content=memory.content,
        corroboration_count=memory.corroboration_count,
        status=memory.status,
        created_at=_dt_iso(memory.created_at),
        updated_at=_dt_iso(memory.updated_at),
        origin_source_type=origin_source_type,
        origin_client=origin_client,
    )


def _lifecycle_candidate_payload(
    staged_evidence: Mapping[str, object],
) -> tuple[str | None, Mapping[str, object] | None]:
    """The candidate Memory a Lifecycle Review proposes: its id, and the content it would have."""
    candidate = staged_evidence.get("candidate")
    candidate_payload = candidate if isinstance(candidate, Mapping) else None
    proposed = staged_evidence.get("proposed_mutations")
    if isinstance(proposed, list):
        creation = next(
            (
                raw
                for raw in proposed
                if isinstance(raw, Mapping) and raw.get("mutation_type") == LifecycleMutationType.CREATE_MEMORY.value
            ),
            None,
        )
        payload = creation.get("payload") if creation is not None else None
        memory_payload = payload.get("memory") if isinstance(payload, Mapping) else None
        if isinstance(memory_payload, Mapping):
            candidate_payload = memory_payload
    return lifecycle_review_candidate_memory_id(staged_evidence), candidate_payload


async def _lifecycle_review_response(
    db: Database,
    review: Any,
    source: Mapping[str, object],
    *,
    request: Request,
    detail: bool,
    config: AppConfig | None = None,
    artifact_store: DocumentArtifactStore | None = None,
    memory_cache: Mapping[str, Memory] | None = None,
) -> MemoryReviewListItemResponse | MemoryReviewDetailResponse:
    incumbent = (
        memory_cache.get(review.incumbent_memory_id)
        if memory_cache is not None
        else await db.get_memory(review.incumbent_memory_id)
    )
    incumbent_summary = None
    if incumbent is not None:
        incumbent_summary = (
            await _build_memory_summary(
                db, incumbent, request, config, artifact_store
            )
            if detail
            else _build_memory_review_list_summary(incumbent)
        )

    candidate_id, candidate_payload = _lifecycle_candidate_payload(review.staged_evidence)
    candidate_memory = (
        memory_cache.get(candidate_id)
        if memory_cache is not None and candidate_id
        else await db.get_memory(candidate_id)
        if candidate_id
        else None
    )
    challenger_summary = None
    if candidate_memory is not None:
        challenger_summary = (
            await _build_memory_summary(
                db, candidate_memory, request, config, artifact_store
            )
            if detail
            else _build_memory_review_list_summary(candidate_memory)
        )
    elif candidate_payload is not None and isinstance(candidate_payload.get("content"), str):
        challenger_summary = MemoryReviewMemorySummary(
            id=candidate_id or f"candidate:{review.id}",
            memory_type=str(candidate_payload.get("memory_type") or "fact"),
            content=str(candidate_payload["content"]),
            corroboration_count=0,
            status="proposed",
            origin_source_type=str(source.get("type") or "") or None,
        )

    common = {
        "id": review.id,
        "kind": "lifecycle",
        "status": review.status.value,
        "review_origin": "lifecycle",
        "source_id": str(source.get("id") or "") or None,
        "source_name": str(source.get("name") or "") or None,
        "incumbent_memory_id": review.incumbent_memory_id,
        "challenger_memory_id": candidate_id,
        "reason": review.reason,
        "review_note": getattr(review, "review_note", None),
        "reviewer": getattr(review, "reviewer", None),
        "created_at": review.created_at,
        "resolved_at": review.resolved_at,
        "is_stale": review.status.value == "stale",
        "decision_fingerprint": lifecycle_review_decision_fingerprint(review),
        "presentation": _presentation_response(
            present_lifecycle_review(
                staged_evidence=review.staged_evidence,
                reason=review.reason,
            )
        ),
        "incumbent": incumbent_summary,
        "challenger": challenger_summary,
        "can_decide": _can_decide_review(request, [source]),
    }
    if detail:
        return MemoryReviewDetailResponse(**common, related_challengers=[])
    return MemoryReviewListItemResponse(**common)


async def _review_queue_page(
    request: Request,
    db: Database,
    queue: ReviewQueue,
    page: Sequence[QueuedMemoryReview | QueuedLifecycleReview],
) -> list[MemoryReviewListItemResponse]:
    """Read the Reviews on one page in full and shape them for the queue."""
    memory_page = [queued for queued in page if isinstance(queued, QueuedMemoryReview)]
    lifecycle_page = [queued for queued in page if isinstance(queued, QueuedLifecycleReview)]
    lifecycle_reviews = (
        {review.id: review for review in await db.list_lifecycle_reviews_by_ids([q.entry.id for q in lifecycle_page])}
        if lifecycle_page
        else {}
    )
    shown_ids = (
        *(
            memory_id
            for queued in memory_page
            for memory_id in (
                queued.review.incumbent_memory_id,
                queued.review.challenger_memory_id,
                *queued.related_challenger_ids,
            )
        ),
        *(queued.entry.incumbent_memory_id for queued in lifecycle_page),
    )
    unread_ids = tuple(dict.fromkeys(memory_id for memory_id in shown_ids if memory_id not in queue.memories))
    memories = {
        **queue.memories,
        **({memory.id: memory for memory in await db.list_memories_by_ids(unread_ids)} if unread_ids else {}),
    }
    origin_ids = tuple(
        dict.fromkeys(
            memory_id
            for queued in memory_page
            for memory_id in (queued.review.incumbent_memory_id, queued.review.challenger_memory_id)
        )
    )
    origins = await _origin_source_types(db, list(origin_ids)) if origin_ids else {}

    def summary(memory: Memory) -> MemoryReviewMemorySummary:
        origin_source_type, origin_client = origins.get(memory.id, (None, None))
        return _build_memory_review_list_summary(
            memory,
            origin_source_type=origin_source_type,
            origin_client=origin_client,
        )

    responses: list[MemoryReviewListItemResponse] = []
    for queued in page:
        if isinstance(queued, QueuedLifecycleReview):
            lifecycle_review = lifecycle_reviews.get(queued.entry.id)
            if lifecycle_review is not None:
                responses.append(
                    await _lifecycle_review_response(
                        db,
                        lifecycle_review,
                        queued.source,
                        request=request,
                        detail=False,
                        memory_cache=memories,
                    )
                )
            continue
        review = queued.review
        incumbent = memories.get(review.incumbent_memory_id)
        challenger = memories.get(review.challenger_memory_id)
        related_challengers = tuple(
            memories[memory_id] for memory_id in queued.related_challenger_ids if memory_id in memories
        )
        if incumbent is None or challenger is None or len(related_challengers) != len(queued.related_challenger_ids):
            continue
        base = _review_to_response(
            review,
            incumbent=incumbent,
            challenger=challenger,
            related_challengers=related_challengers,
            can_decide=_can_decide_review(request, queued.sources),
        )
        only_source = queued.sources[0] if len(queued.sources) == 1 else None
        responses.append(
            MemoryReviewListItemResponse(
                **{
                    **base.model_dump(),
                    "source_id": str(only_source["id"]) if only_source is not None else None,
                    "source_name": str(only_source["name"]) if only_source is not None else None,
                },
                incumbent=summary(incumbent),
                challenger=summary(challenger),
            )
        )
    return responses


async def _build_review_service(
    db: Database,
    config: AppConfig,
    runtime_provider: RuntimeProvider | None = None,
) -> ReviewService:
    """Build a request-scoped review service.

    Its memory store embeds with the active embedding model, as the sync
    runtime does, so approve-time re-embedding follows the model settings.
    """
    memory_store = await _build_memory_store(db, config, runtime_provider)
    return ReviewService(db=db, memory_store=memory_store)


async def _build_lifecycle_service(
    db: Database,
    config: AppConfig,
    runtime_provider: RuntimeProvider | None = None,
    audit_context: AuditContext | None = None,
) -> MemoryLifecycleService:
    memory_store = await _build_memory_store(db, config, runtime_provider, audit_context=audit_context)
    return MemoryLifecycleService(db=db, memory_store=memory_store)


def build_memory_routers(deps: AdminRouterDeps) -> list[APIRouter]:
    """The Memory module's routers, bound to one admin app's dependencies."""

    get_search_engine = deps.get_search_engine
    memory_router = APIRouter(prefix="/api/v1/memories", tags=["memories"])
    relation_discovery_router = APIRouter(prefix="/api/v1/relation-discovery", tags=["relation-discovery"])
    review_router = APIRouter(prefix="/api/v1/memory-reviews", tags=["memory-reviews"])
    entity_router = APIRouter(prefix="/api/v1/entities", tags=["entities"])
    source_memory_router = APIRouter(prefix="/api/v1/sources", tags=["sources"])

    @memory_router.get("/stats", response_model=MemoryStatsResponse)
    async def memory_stats(db: Database = Depends(get_db)):
        """Memory counts broken down by type and status."""
        by_type: list[MemoryStatEntry] = []
        for mt in ["fact", "decision", "convention", "procedure"]:
            count = await db.count_memories(type=mt)
            by_type.append(MemoryStatEntry(key=mt, count=count))

        by_status: list[MemoryStatEntry] = []
        for st in ["active", "superseded", "retired", "pending_review"]:
            count = await db.count_memories(status=st)
            by_status.append(MemoryStatEntry(key=st, count=count))

        total = await db.count_memories()

        return MemoryStatsResponse(by_type=by_type, by_status=by_status, total=total)

    @memory_router.post("/recent")
    async def list_recent_memories(
        req: RecentMemoryListRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
    ):
        """List current Memories in one resolved half-open time window."""
        from apive.storage.adapters.context import AccessScope

        try:
            engine = await get_search_engine(request, db, config)
            user_id = resolve_request_principal(request)
            if req.source_ids:
                available = await db.list_searchable_source_ids_for_user(req.source_ids, user_id)
                if any(source_id not in available for source_id in req.source_ids):
                    raise HTTPException(status_code=400, detail="unknown_or_unavailable_source_id")
            result = await engine.memories.list_recent_memories(
                source_filter=(SourceFilter(source_ids=tuple(req.source_ids)) if req.source_ids else None),
                time_range=req.time_range.to_time_range(),
                memory_types=req.memory_types,
                page_size=req.page_size,
                cursor=req.cursor,
                scope=AccessScope(
                    user_id=user_id,
                    include_private=req.include_private,
                    active_project=None,
                    scope_mode="workspace",
                ),
            )
            return _json_ready(result)
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.warning("Recent-memory listing failed: %s", exc, exc_info=True)
            raise HTTPException(status_code=503, detail=f"Recent-memory listing unavailable: {exc}") from exc

    @memory_router.get("/relations", response_model=RelationListResponse)
    async def list_memory_relations(
        request: Request,
        label: RelationLabelLiteral | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        db: Database = Depends(get_db),
    ):
        """List the relations current for the caller, newest decision first.

        A view, not a work queue. ``label`` filters by the recorded label.
        """

        views, total = await list_relation_pairs(
            db,
            _workspace_default_scope(request, include_private=True),
            label=MemoryRelationLabel(label) if label is not None else None,
            limit=limit,
            offset=offset,
        )
        return RelationListResponse(
            data=[RelationPairDetail(**asdict(view)) for view in views],
            total=total,
            limit=limit,
            offset=offset,
        )

    @memory_router.post(
        "/{memory_id}/relations/{counterpart_memory_id}/dismissal",
        response_model=RelationDismissalResponse,
    )
    async def dismiss_memory_relation(
        memory_id: str,
        counterpart_memory_id: str,
        body: RelationDismissalRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Hide one relation until either Memory changes; no lifecycle effect."""

        scope = _workspace_default_scope(request, include_private=True)
        try:
            dismissal = await dismiss_relation(
                db,
                memory_id=memory_id,
                counterpart_memory_id=counterpart_memory_id,
                label=MemoryRelationLabel(body.label),
                expected_content_hash=body.expected_content_hash,
                counterpart_expected_content_hash=body.counterpart_expected_content_hash,
                actor=resolve_request_principal(request),
                scope=scope,
                note=body.note,
            )
        except RelationDismissalConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Relation not found") from exc
        return RelationDismissalResponse(
            dismissal_id=dismissal.id,
            memory_low_id=dismissal.memory_low_id,
            memory_high_id=dismissal.memory_high_id,
            label=dismissal.label.value,
            dismissed_by=dismissal.dismissed_by,
            dismissed_at=dismissal.dismissed_at,
        )

    @memory_router.delete(
        "/{memory_id}/relations/{counterpart_memory_id}/dismissal",
        response_model=RelationRestoreResponse,
    )
    async def restore_memory_relation(
        memory_id: str,
        counterpart_memory_id: str,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Undo the dismissals in force for one pair of Memories."""

        scope = _workspace_default_scope(request, include_private=True)
        await _require_visible_relation_pair(db, memory_id, counterpart_memory_id, scope)
        restored = await db.restore_memory_relation_dismissals(
            memory_id=memory_id,
            counterpart_memory_id=counterpart_memory_id,
            actor=resolve_request_principal(request),
        )
        if not restored:
            raise HTTPException(status_code=404, detail="Relation dismissal not found")
        return RelationRestoreResponse(restored_dismissal_ids=[item.id for item in restored])

    @memory_router.get("/{memory_id}/evidence/{evidence_unit_id}/resource")
    @memory_router.get("/{memory_id}/evidence/{evidence_unit_id}/references/{reference_id}/resource")
    async def get_memory_evidence_resource(
        memory_id: str, evidence_unit_id: str, request: Request,
        db: Database = Depends(get_db),
        reference_id: str | None = None,
    ):
        """Read verified stored citations and the complete immutable Unit source material."""
        if memory_id not in await _filter_visible_ids(db, [memory_id], _lifecycle_visibility_scope(request)):
            raise HTTPException(status_code=404, detail="Evidence not found")
        group = next((unit for unit in await db.get_memory_evidence_units(
                         memory_id, include_historical=True, context_reference_id=reference_id)
                      if unit.evidence_unit_id == evidence_unit_id), None)
        if group is None or not group.visible_to(resolve_request_principal(request)):
            raise HTTPException(status_code=404, detail="Evidence not found")
        if reference_id is not None and not any(item.reference_id == reference_id for item in group.items):
            raise HTTPException(status_code=404, detail="Evidence not found")
        source = await db.get_source(group.source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Evidence not found")
        _require_source_discoverability(request, source)
        try:
            pinned = (await db.get_source_unit_revision_projection(group.source_unit_id, group.source_unit_revision_id)
                      if group.source_unit_revision_id is not None else None)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail={
                "code": "pinned_evidence_unavailable", "reason": "The historical Unit manifest is invalid.",
            }) from exc
        if (pinned is None or pinned.source_id != group.source_id
                or len(pinned.source_unit_revisions) != 1
                or pinned.source_unit_revisions[0].id != group.source_unit_revision_id
                or pinned.source_unit_revisions[0].source_unit_id != group.source_unit_id):
            raise HTTPException(status_code=409, detail={
                "code": "pinned_evidence_unavailable", "reason": "The exact historical Unit is unavailable.",
            })
        member_ids = {revision.id for revision in pinned.observation_revisions}
        if any(item.anchor.observation_revision_id not in member_ids
               for item in group.items if item.grants_support):
            raise HTTPException(status_code=409, detail={
                "code": "pinned_evidence_unavailable", "reason": "A supporting part is outside its Unit revision.",
            })
        material = {revision.id: revision for revision in pinned.observation_revisions}
        context_revision_ids = {item.anchor.observation_revision_id for item in group.items if not item.grants_support}
        material.update(await db.get_source_observation_revisions(context_revision_ids))
        if not context_revision_ids <= material.keys():
            raise HTTPException(status_code=409, detail={"code": "pinned_evidence_unavailable"})
        payload = {
            "memory_id": memory_id,
            "selected_reference_id": reference_id,
            "evidence": _memory_evidence_unit_detail(group, document=None, memory_id=memory_id).model_dump(),
            "source_material": [{
                "observation_id": revision.observation_id,
                "observation_revision_id": revision.id,
                "content": revision.content,
                "representation_profile": _json_ready(revision.evidence_profile),
                "support_unit_member": revision.id in member_ids,
            } for revision in sorted(material.values(), key=lambda item: item.id)],
        }
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return Response(content=body, media_type="application/json", headers={
            "Cache-Control": "private, no-store",
            "X-Content-SHA256": hashlib.sha256(body).hexdigest(),
            "Content-Disposition": _inline_content_disposition(f"evidence-{evidence_unit_id}.json"),
        })

    @memory_router.get("/{memory_id}", response_model=MemoryDetailResponse)
    async def get_memory(
        memory_id: str,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """Get full memory detail including provenance (linked source documents).

        Every lifecycle status is readable, so a superseded, retired or
        pending Memory still opens from the list, a review or its replacement.
        """
        scope = _lifecycle_visibility_scope(request)
        mem = await db.get_memory(memory_id)
        if not mem:
            raise HTTPException(status_code=404, detail="Memory not found")
        # Default-deny: a row the caller cannot see by the access predicate is
        # indistinguishable from a missing row to that caller.
        visible = await _filter_visible_ids(db, [memory_id], scope)
        if memory_id not in visible:
            raise HTTPException(status_code=404, detail="Memory not found")

        evidence_groups = await _memory_evidence_details(
            db,
            memory_id,
            request=request,
            config=config,
            artifact_store=artifact_store,
        )

        # Fetch linked entity names.
        entity_names = await db.get_memory_entity_names(memory_id)

        origin_info = (await _origin_source_types(db, [memory_id])).get(memory_id, (None, None))
        origin_source_type, origin_client = origin_info
        sources = (await db.get_memory_source_refs_many([memory_id], scope)).get(memory_id, ())
        relations = (await read_memory_relations(db, [memory_id], scope)).get(memory_id, ())
        dismissed = await dismissed_relation_views(
            db,
            memory_id,
            await db.list_active_memory_relation_dismissals(
                memory_id,
                scope,
                limit=MAX_RELATIONS_PER_MEMORY,
            ),
            scope,
        )

        return MemoryDetailResponse(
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
            entity_refs=entity_names,
            evidence=evidence_groups,
            relations=[MemoryRelationDetail(**asdict(item)) for item in relations],
            relation_notice=relation_notice(relations),
            dismissed_relations=[DismissedRelationDetail(**asdict(item)) for item in dismissed],
            origin_source_type=origin_source_type,
            origin_client=origin_client,
            sources=[MemorySourceRefDetail(**asdict(source)) for source in sources],
            source_backed=await is_source_backed(db, memory_id),
            open_review_id=(await read_open_review_ids(db, [mem], scope=_lifecycle_visibility_scope(request))).get(memory_id),
        )

    # Deprecated (admin-ui-v1): the V1 memory detail page retires through this
    # route with a fixed reason and no content hash, visibility check or actor.
    # The admin UI uses POST /memories/{id}/retire; this route is removed with
    # the V1 admin UI.
    @memory_router.put(
        "/{memory_id}",
        deprecated=True,
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def update_memory(
        memory_id: str,
        req: MemoryUpdateRequest = Body(...),
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        """Update a memory's content or status (admin override)."""
        memory = await db.get_memory(memory_id)
        if not memory:
            raise HTTPException(status_code=404, detail="Memory not found")

        if req.content:
            memory_store = await _build_memory_store(db, config, runtime_provider)
            try:
                await memory_store.update_memory(
                    memory_id,
                    new_content=req.content,
                )
            except ValueError as exc:
                if "active source support" in str(exc):
                    raise HTTPException(
                        status_code=409,
                        detail="source_backed_memory_requires_lifecycle_review",
                    ) from exc
                raise
        if req.status is not None:
            if req.status not in ("active", "superseded", "retired", "decayed", "pending_review"):
                raise HTTPException(status_code=400, detail=f"Invalid status: {req.status}")
            status = normalize_memory_status(req.status)
            memory_store = await _build_memory_store(db, config, runtime_provider)
            if status == "retired":
                try:
                    await memory_store.retire_memory(memory_id, reason="admin_hidden")
                except ValueError as exc:
                    if "active source support" in str(exc):
                        raise HTTPException(
                            status_code=409,
                            detail="source_backed_memory_requires_lifecycle_review",
                        ) from exc
                    raise
            elif status == "pending_review":
                try:
                    await memory_store.mark_pending_review(memory_id, reason="admin_hidden")
                except ValueError as exc:
                    if "active source support" in str(exc):
                        raise HTTPException(
                            status_code=409,
                            detail="source_backed_memory_requires_lifecycle_review",
                        ) from exc
                    raise
            elif status == "active":
                if memory.status != "active":
                    raise HTTPException(
                        status_code=400,
                        detail="Reactivating a hidden memory requires an explicit reindex workflow.",
                    )
            else:
                raise HTTPException(
                    status_code=400,
                    detail="Use the review workflow to supersede memories.",
                )

        return {"status": "updated", "memory_id": memory_id}

    @memory_router.post(
        "/create",
        response_model=MemoryCreateResponse,
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def create_memory_route(
        req: MemoryCreateRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        service = await _build_lifecycle_service(
            db,
            config,
            runtime_provider,
            audit_context=_request_audit_context(request),
        )
        try:
            result = await service.create_memory(
                content=req.content,
                provenance=req.provenance,
                memory_type=req.memory_type,
                owner_user_id=resolve_request_principal(request),
                client=req.client,
                repo_identifier=req.repo_identifier,
                idempotency_key=req.idempotency_key,
            )
        except MemoryLifecycleConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return MemoryCreateResponse(memory_id=result.memory_id, status=result.status)

    @memory_router.post(
        "/maintenance-closures/report",
        response_model=MemoryMaintenanceClosureReportResponse,
    )
    async def report_memory_maintenance_closures(
        req: MemoryMaintenanceClosureReportRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        operator_actor_id = _require_maintenance_operator(request)
        service = await _build_lifecycle_service(
            db,
            config,
            runtime_provider,
            audit_context=AuditContext(
                actor_type="maintenance_operator",
                actor_id=operator_actor_id,
            ),
        )
        try:
            report = await service.report_maintenance_closures(
                tuple(MaintenanceClosureEntry(**item.model_dump()) for item in req.entries),
                operator_actor_id=operator_actor_id,
            )
        except MemoryLifecycleConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return MemoryMaintenanceClosureReportResponse(
            report_id=report.id,
            ready_count=report.ready_count,
            entries=[
                MemoryMaintenanceClosureReportItemResponse(
                    memory_id=item.memory_id,
                    disposition=item.disposition,
                )
                for item in report.entries
            ],
        )

    @memory_router.post(
        "/maintenance-closures/apply",
        response_model=MemoryMaintenanceClosureApplyResponse,
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def apply_memory_maintenance_closures(
        req: MemoryMaintenanceClosureApplyRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        operator_actor_id = _require_maintenance_operator(request)
        service = await _build_lifecycle_service(
            db,
            config,
            runtime_provider,
            audit_context=AuditContext(
                actor_type="maintenance_operator",
                actor_id=operator_actor_id,
            ),
        )
        try:
            receipts = await service.apply_maintenance_closures(
                tuple(MaintenanceClosureEntry(**item.model_dump()) for item in req.entries),
                expected_report_id=req.expected_report_id,
                operator_actor_id=operator_actor_id,
            )
        except MemoryLifecycleConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return MemoryMaintenanceClosureApplyResponse(
            report_id=req.expected_report_id,
            receipts=[
                MemoryMaintenanceClosureReceiptResponse(
                    receipt_id=item.id,
                    report_id=item.report_id,
                    memory_id=item.memory_id,
                    status=item.status,
                    authority="maintenance_operator",
                    operator_actor_id=item.operator_actor_id,
                )
                for item in receipts
            ],
        )

    @memory_router.post(
        "/cross-source-review-conversion/report",
        response_model=CrossSourceReviewConversionReportResponse,
    )
    async def report_cross_source_review_conversion(
        request: Request,
        body: CrossSourceReviewLabelsRequest = Body(default_factory=CrossSourceReviewLabelsRequest),
        db: Database = Depends(get_db),
    ):
        """Classify every Cross-Source Conflict Review for conversion; writes nothing."""

        _require_maintenance_operator(request)
        try:
            plan = await build_conversion_plan(
                db,
                label_overrides=body.label_overrides,
                max_attempts=DEFAULT_RELATION_DISCOVERY_BUDGET.max_attempts,
            )
        except ReviewLabelOverrideError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return CrossSourceReviewConversionReportResponse(
            report_id=plan.report_id,
            review_count=len(plan.review_ids),
            relation_labels={item.review_id: item.label for item in plan.relations},
            dismissal_review_ids=[item.review_id for item in plan.dismissals],
            discarded_review_ids=list(plan.discarded_review_ids),
            rerun_review_ids=list(plan.rerun_review_ids),
            nothing_to_rerun_review_ids=list(plan.nothing_to_rerun_review_ids),
            exhausted_work_ids=list(plan.exhausted_work_ids),
            planned=plan.planned_counts,
            applied=await db.get_cross_source_review_conversion(plan.report_id) is not None,
        )

    @memory_router.post(
        "/cross-source-review-conversion/apply",
        response_model=CrossSourceReviewConversionReceiptResponse,
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def apply_cross_source_review_conversion(
        body: CrossSourceReviewConversionApplyRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Apply one reported conversion; the same report applies once."""

        actor = _require_maintenance_operator(request)
        try:
            receipt = await apply_conversion(
                db,
                report_id=body.report_id,
                label_overrides=body.label_overrides,
                actor=actor,
                max_attempts=DEFAULT_RELATION_DISCOVERY_BUDGET.max_attempts,
            )
        except ReviewLabelOverrideError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CrossSourceReviewConversionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _conversion_receipt_response(receipt)

    @memory_router.post(
        "/cross-source-review-conversion/delete",
        response_model=CrossSourceReviewDeletionResponse,
    )
    async def delete_converted_cross_source_reviews(
        body: CrossSourceReviewDeletionRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Delete the Review rows of a complete conversion after the evaluation set is frozen."""

        from apive.evals.memory_relation_cases import RELATION_CASE_POLICY_VERSION

        actor = _require_maintenance_operator(request)
        cohort = await db.get_agent_evaluation_cohort(body.cohort_id)
        if cohort is None or cohort.selection_policy_version != RELATION_CASE_POLICY_VERSION:
            raise HTTPException(status_code=409, detail="relation evaluation cohort not found")
        try:
            deleted = await delete_converted_reviews(db, report_id=body.report_id, actor=actor)
        except CrossSourceReviewConversionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return CrossSourceReviewDeletionResponse(report_id=body.report_id, deleted_review_count=deleted)

    @relation_discovery_router.get("/work", response_model=RelationDiscoveryWorkListResponse)
    async def list_relation_discovery_work(
        request: Request,
        state: Literal["exhausted", "completed", "failed"],
        error_code: str | None = None,
        updated_from: datetime | None = None,
        updated_to: datetime | None = None,
        classifier_version: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        db: Database = Depends(get_db),
    ):
        """List discovery work by state with its last error; exhausted work has no retry left."""

        _require_maintenance_operator(request)
        selection = _relation_discovery_selection(
            state=state,
            error_code=error_code,
            updated_from=updated_from,
            updated_to=updated_to,
            classifier_version=classifier_version,
        )
        work = await db.list_relation_discovery_work(selection, limit=limit, offset=offset)
        return RelationDiscoveryWorkListResponse(
            data=[_relation_discovery_work_detail(item) for item in work],
            total=await db.count_relation_discovery_work(selection),
            limit=limit,
            offset=offset,
        )

    @relation_discovery_router.post("/work/rerun", response_model=RelationDiscoveryRerunResponse)
    async def rerun_relation_discovery_work(
        body: RelationDiscoveryWorkFilter,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Queue selected completed or exhausted work again, auditing each item's last state."""

        actor = _require_maintenance_operator(request)
        selection = _relation_discovery_selection(**body.model_dump())
        return RelationDiscoveryRerunResponse(
            rerun_count=await db.rerun_relation_discovery_work(selection, actor=actor)
        )

    @memory_router.post(
        "/{memory_id}/retire",
        response_model=MemoryLifecycleResponse,
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def retire_memory_route(
        memory_id: str,
        req: MemoryRetireRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        visible = await _filter_visible_ids(db, [memory_id], _workspace_default_scope(request, include_private=True))
        if memory_id not in visible:
            raise HTTPException(status_code=404, detail="Memory not found")
        service = await _build_lifecycle_service(
            db,
            config,
            runtime_provider,
            audit_context=_request_audit_context(request),
        )
        try:
            result = await service.retire_memory(
                memory_id,
                reason=req.reason,
                expected_content_hash=req.expected_content_hash,
                actor_user_id=resolve_request_principal(request),
            )
        except MemoryLifecycleNotFound:
            raise HTTPException(status_code=404, detail="Memory not found")
        except MemoryLifecycleConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return MemoryLifecycleResponse(memory_id=result.memory_id, status=result.status)

    @memory_router.post(
        "/{memory_id}/corrections/propose",
        response_model=MemoryCorrectionProposalResponse,
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def propose_memory_correction_route(
        memory_id: str,
        req: MemoryCorrectionProposalRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        visible = await _filter_visible_ids(
            db,
            [memory_id],
            _workspace_default_scope(request, include_private=True),
        )
        if memory_id not in visible:
            raise HTTPException(status_code=404, detail="Memory not found")
        service = await _build_lifecycle_service(
            db,
            config,
            runtime_provider,
            audit_context=_request_audit_context(request),
        )
        try:
            result = await service.propose_memory_correction(
                memory_id,
                replacement_content=req.replacement_content,
                provenance=req.provenance,
                reason=req.reason,
                expected_content_hash=req.expected_content_hash,
                authority=_request_correction_authority(request),
                replacement_kind=req.replacement_kind,
            )
        except MemoryLifecycleNotFound:
            raise HTTPException(status_code=404, detail="Memory not found")
        except MemoryLifecycleConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return MemoryCorrectionProposalResponse(
            memory_id=result.memory_id,
            replacement_memory_id=result.replacement_memory_id,
            outcome=result.outcome,
            status=result.status,
            replacement_kind=result.replacement_kind,
            review_id=result.review_id,
        )

    @memory_router.delete(
        "/{memory_id}/purge",
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def purge_memory(
        memory_id: str,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        """Hard-purge a visible memory for privacy/compliance removal.

        Purging is irreversible: a private memory can be purged only by its
        owner, and a workspace memory only by a workspace administrator. A
        memory that an active source still supports is refused, because the
        next sync would extract it again; remove the content at the source or
        retire the source instead. Everyday removal goes through
        ``POST /memories/{memory_id}/retire``.
        """
        visible = await _filter_visible_ids(db, [memory_id], _lifecycle_visibility_scope(request))
        memory = await db.get_memory(memory_id) if memory_id in visible else None
        if memory is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        if memory.visibility == Visibility.PRIVATE.value:
            if memory.owner_user_id != resolve_request_principal(request):
                raise HTTPException(status_code=403, detail="memory_owner_authority_required")
        else:
            _require_workspace_memory_administration(request)
        support_state = (await db.get_active_memory_support_states((memory_id,)))[memory_id]
        if support_state.unit_ids:
            raise HTTPException(status_code=409, detail="source_backed_memory_requires_lifecycle_review")

        memory_store = await _build_memory_store(
            db,
            config,
            runtime_provider,
            audit_context=_request_audit_context(request),
        )
        purged = await memory_store.purge_memory(memory_id)
        if not purged:
            raise HTTPException(status_code=404, detail="Memory not found")
        return {"status": "purged", "memory_id": memory_id}

    @memory_router.get("", response_model=MemoryListResponse)
    async def list_memories(
        request: Request,
        type: str | None = None,
        status: str | None = None,
        source: str | None = None,
        project: str | None = None,
        search: str | None = None,
        include_private: bool = Query(default=True, description=INCLUDE_PRIVATE_DESCRIPTION),
        limit: int = 50,
        offset: int = 0,
        db: Database = Depends(get_db),
    ):
        """List memories with pagination and filters.

        Filters: type (fact/decision/convention/procedure), status, source,
        project, free-text search. Supports limit/offset pagination.

        Without ``status`` the list holds active Memories, so its total for a
        project equals that project's ``memory_count``; ``status`` lists the
        Memories in exactly that lifecycle status instead.

        The access predicate gates every row: workspace rows are visible
        across every project (the ranker handles project relevance, not
        the predicate), and the caller's own private rows are included
        unless ``include_private=false``. Other users' private rows are
        never listed.
        """
        scope = _workspace_default_scope(
            request,
            include_private=include_private,
            allowed_statuses=(normalize_memory_status(status),) if status else ACTIVE_MEMORY_STATUSES,
        )
        page = await list_memory_admin_page(
            db,
            scope=scope,
            filters=MemoryAdminListFilters(
                memory_type=type,
                status=status,
                source=source,
                project=project,
                search=search,
            ),
            limit=limit,
            offset=offset,
        )
        return MemoryListResponse(
            data=[
                _memory_to_response(
                    m,
                    *page.origins.get(m.id, (None, None)),
                    sources=page.sources.get(m.id, ()),
                    relations=page.relations.get(m.id, ()),
                    open_review_id=page.open_reviews.get(m.id),
                )
                for m in page.memories
            ],
            total=page.total,
            limit=limit,
            offset=offset,
        )

    @entity_router.get("", response_model=EntityListResponse)
    async def list_entities(
        request: Request,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
        db: Database = Depends(get_db),
    ):
        """List the Entities the caller can discover, with optional name search."""
        entity_rows, total = await db.list_entities(
            scope=_workspace_default_scope(request, include_private=True),
            search=search,
            limit=limit,
            offset=offset,
        )
        entities = [
            EntityResponse(
                id=ent.id,
                canonical_name=ent.canonical_name,
                display_name=ent.display_name,
                created_at=_dt_iso(ent.created_at),
            )
            for ent in entity_rows
        ]

        return EntityListResponse(data=entities, total=total)

    @entity_router.get("/{entity_id}", response_model=EntityDetailResponse)
    async def get_entity(entity_id: int, request: Request, db: Database = Depends(get_db)):
        """Get entity detail with aliases and the count of linked Memories the caller can query."""
        ent, linked_count = await _require_visible_entity(request, db, entity_id)

        aliases = await db.get_aliases_for_entity(entity_id)
        alias_responses = [
            EntityAliasResponse(
                alias=a.alias,
                alias_normalized=a.alias_normalized,
                source=a.source,
                created_at=_dt_iso(a.created_at),
            )
            for a in aliases
        ]

        return EntityDetailResponse(
            id=ent.id,
            canonical_name=ent.canonical_name,
            display_name=ent.display_name,
            created_at=_dt_iso(ent.created_at),
            aliases=alias_responses,
            linked_memory_count=linked_count,
            can_curate=can_manage_workspace(resolve_request_workspace_role(request)),
        )

    @entity_router.post("/merge", response_model=EntityMergeResponse)
    async def merge_entities(
        req: MergeEntitiesRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Merge two entities: reassign all references from source to target.

        All memory_entities rows, aliases, and document references pointing to
        source_id are moved to target_id. The source entity is then deleted.
        Both entities must be discoverable by the caller, and only a workspace
        administrator may merge.
        """
        if req.source_id == req.target_id:
            raise HTTPException(
                status_code=400,
                detail="Source and target entities must differ",
            )
        _require_entity_curation(request)
        await _require_visible_entity(request, db, req.source_id, missing_detail="Source entity not found")
        await _require_visible_entity(request, db, req.target_id, missing_detail="Target entity not found")
        try:
            merged = await db.merge_entities(
                source_id=req.source_id,
                target_id=req.target_id,
            )
        except LookupError as exc:
            detail = str(exc)
            if detail not in {"Source entity not found", "Target entity not found"}:
                detail = "Entity not found"
            raise HTTPException(status_code=404, detail=detail)

        return {
            "ok": True,
            "merged": merged,
        }

    @entity_router.get("/{entity_id}/aliases", response_model=EntityAliasListResponse)
    async def list_entity_aliases(
        entity_id: int,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """List all aliases for an entity."""
        await _require_visible_entity(request, db, entity_id)

        aliases = await db.get_aliases_for_entity(entity_id)
        return EntityAliasListResponse(
            data=[
                EntityAliasResponse(
                    alias=a.alias,
                    alias_normalized=a.alias_normalized,
                    source=a.source,
                    created_at=_dt_iso(a.created_at),
                )
                for a in aliases
            ]
        )

    @entity_router.post("/{entity_id}/aliases", response_model=EntityAliasAddedResponse)
    async def add_entity_alias(
        entity_id: int,
        req: AddAliasRequest,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Add a workspace-wide manual alias for an entity."""
        _require_entity_curation(request)
        await _require_visible_entity(request, db, entity_id)

        normalized = canonicalize_entity_name(req.alias)
        await db.insert_alias(
            alias=req.alias,
            alias_normalized=normalized,
            canonical_id=entity_id,
            source="admin_manual",
        )
        return {"ok": True, "alias": req.alias, "alias_normalized": normalized}

    @entity_router.delete("/{entity_id}/aliases/{alias}", response_model=OkResponse)
    async def remove_entity_alias(
        entity_id: int,
        alias: str,
        request: Request,
        db: Database = Depends(get_db),
    ):
        """Remove a workspace-wide alias from an entity."""
        _require_entity_curation(request)
        await _require_visible_entity(request, db, entity_id)

        normalized = canonicalize_entity_name(alias)
        removed = await db.remove_entity_alias(
            entity_id=entity_id,
            alias_normalized=normalized,
        )
        if not removed:
            raise HTTPException(status_code=404, detail="Alias not found")

        return {"ok": True}

    async def _decide_lifecycle_review(
        review: LifecycleReview,
        request: Request,
        db: Database,
        *,
        action: Literal["use_latest_state", "keep_current_state"],
        expected_fingerprint: str,
        note: str | None,
        config: AppConfig,
        runtime_provider: RuntimeProvider,
    ) -> tuple[LifecycleReview, dict[str, Any]]:
        """Decide one LifecycleReview and return it with the Source its Plan scoped.

        The Review's own Plan payload names that Source, whose management
        authority the decision requires. Repeating the decision the Review
        already records returns it unchanged.
        """
        from apive.memory.lifecycle_review import build_lifecycle_review_approval_plan

        await _require_lifecycle_review_visibility(request, db, review)
        payload = await db.get_lifecycle_plan_payload(review.lifecycle_plan_id)
        scope = payload.get("scope") if isinstance(payload, Mapping) else None
        if payload is None or not isinstance(scope, Mapping):
            raise HTTPException(status_code=409, detail="Lifecycle review plan is unavailable")
        source_id = scope.get("source_id")
        source = await db.get_source(source_id) if isinstance(source_id, str) and source_id else None
        if source is None:
            raise HTTPException(status_code=409, detail="Lifecycle review source is unavailable")
        _require_review_decision_authority(request, [source])
        if lifecycle_review_decision_fingerprint(review) != expected_fingerprint:
            raise HTTPException(status_code=409, detail="Review decision fingerprint is stale")
        target_status = (
            LifecycleReviewStatus.APPROVED if action == "use_latest_state" else LifecycleReviewStatus.REJECTED
        )
        if review.status is target_status:
            return review, source
        if review.status is not LifecycleReviewStatus.PENDING:
            raise HTTPException(
                status_code=409,
                detail=f"Lifecycle review is already {review.status.value}",
            )
        reviewer = resolve_request_principal(request)
        review_note = note.strip() if note and note.strip() else None
        if action == "keep_current_state":
            try:
                rejected = await db.resolve_lifecycle_review(
                    review.id, LifecycleReviewStatus.REJECTED, reviewer=reviewer, review_note=review_note,
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return rejected, source
        try:
            plan = build_lifecycle_review_approval_plan(
                review, payload, reviewer=reviewer, review_note=review_note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        decided = await _apply_lifecycle_review_plan(
            review, plan, db, config=config, runtime_provider=runtime_provider,
        )
        return decided, source

    async def _apply_lifecycle_review_plan(
        review: LifecycleReview,
        plan: LifecyclePlan,
        db: Database,
        *,
        config: AppConfig,
        runtime_provider: RuntimeProvider,
    ) -> LifecycleReview:
        """Apply one approval's Plan, deliver its vector changes and return the decided Review.

        An approval whose guard no longer holds marks the Review stale.
        """
        try:
            await db.apply_lifecycle_plan(plan)
        except ValueError as exc:
            detail = str(exc)
            if "stale guard" in detail or "already" in detail:
                try:
                    await db.resolve_lifecycle_review(review.id, LifecycleReviewStatus.STALE)
                except ValueError:
                    pass
            raise HTTPException(status_code=409, detail=detail) from exc
        memory_store = await _build_memory_store(db, config, runtime_provider)
        delivery = await memory_store.attempt_lifecycle_vector_delivery(plan.id)
        if delivery.pending:
            logger.warning(
                "Lifecycle review %s applied but vector delivery remains pending error_types=%s",
                review.id,
                delivery.error_types,
            )
        decided = await db.get_lifecycle_review(review.id)
        if decided is None:
            raise HTTPException(status_code=404, detail="Review not found")
        return decided

    @review_router.get("", response_model=MemoryReviewListResponse)
    async def list_memory_reviews(
        request: Request,
        status: str | None = "open",
        origin: Literal["memory", "lifecycle"] | None = None,
        source_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
        db: Database = Depends(get_db),
    ):
        """List caller-visible Reviews with an exact post-stale-filter total.

        Eligibility is evaluated across every matching candidate before exact
        pagination. Lifecycle staged evidence is hydrated only for this page;
        Memory version reads and queue enumeration still grow with the queue.
        """
        if limit < 1 or limit > MAX_REVIEW_PAGE_SIZE:
            raise HTTPException(status_code=400, detail=f"limit must be between 1 and {MAX_REVIEW_PAGE_SIZE}")
        if offset < 0:
            raise HTTPException(status_code=400, detail="offset must not be negative")
        if status not in {None, "all", "open", "pending", "stale", "approved", "rejected"}:
            raise HTTPException(status_code=400, detail="unsupported review status")

        queue = await read_review_queue(
            db,
            scope=_lifecycle_visibility_scope(request),
            status=status if status and status != "all" else None,
            origin=origin,
            source_id=source_id,
        )
        return MemoryReviewListResponse(
            data=await _review_queue_page(request, db, queue, queue.entries[offset : offset + limit]),
            total=len(queue.entries),
            limit=limit,
            offset=offset,
        )

    @review_router.get("/{review_id}", response_model=MemoryReviewDetailResponse)
    async def get_memory_review(
        review_id: str,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        review = await _get_supersede_review(db, review_id)
        lifecycle_review = await db.get_lifecycle_review(review_id)
        if review is not None and lifecycle_review is not None:
            raise HTTPException(status_code=409, detail="Review ID is ambiguous across storage origins")
        if review is None:
            if lifecycle_review is None:
                raise HTTPException(status_code=404, detail="Review not found")
            payload = await db.get_lifecycle_plan_payload(lifecycle_review.lifecycle_plan_id)
            source_id = (
                str(payload.get("scope", {}).get("source_id") or "")
                if isinstance(payload, Mapping) and isinstance(payload.get("scope"), Mapping)
                else ""
            )
            source = await db.get_source(source_id) if source_id else None
            if source is None:
                raise HTTPException(status_code=409, detail="Lifecycle review source is unavailable")
            _require_source_discoverability(request, source)
            await _require_lifecycle_review_visibility(request, db, lifecycle_review)
            return await _lifecycle_review_response(
                db,
                lifecycle_review,
                source,
                request=request,
                detail=True,
                config=config,
                artifact_store=artifact_store,
            )

        incumbent, challenger, related_memories = await _require_memory_review_visibility(
            request,
            db,
            review,
        )
        return await _memory_review_detail_response(
            db,
            review,
            request=request,
            incumbent=incumbent,
            challenger=challenger,
            related_challengers=related_memories,
            config=config,
            artifact_store=artifact_store,
        )

    @review_router.post(
        "/{review_id}/approve",
        response_model=MemoryReviewDetailResponse,
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def approve_memory_review(
        review_id: str,
        request: Request,
        req: MemoryReviewDecisionRequest,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        lifecycle_review = await db.get_lifecycle_review(review_id)
        review_before = await db.get_memory_review(review_id)
        if lifecycle_review is not None and review_before is not None:
            raise HTTPException(status_code=409, detail="Review ID is ambiguous across storage origins")
        if lifecycle_review is not None:
            decided, source = await _decide_lifecycle_review(
                lifecycle_review,
                request,
                db,
                action="use_latest_state",
                expected_fingerprint=req.expected_fingerprint,
                note=req.note,
                config=config,
                runtime_provider=runtime_provider,
            )
            return await _lifecycle_review_response(
                db,
                decided,
                source,
                request=request,
                detail=True,
                config=config,
                artifact_store=artifact_store,
            )

        if review_before is None:
            raise HTTPException(status_code=404, detail="Review not found")
        _, _, related_before = await _require_memory_review_management(request, db, review_before)
        if memory_review_decision_fingerprint(review_before, related_before) != req.expected_fingerprint:
            raise HTTPException(status_code=409, detail="Review decision fingerprint is stale")
        if review_before.status == "approved":
            return await get_memory_review(review_id, request, db, config, artifact_store)
        if review_before.status != "pending":
            raise HTTPException(status_code=409, detail=f"Review is already {review_before.status}")
        service = await _build_review_service(db, config, runtime_provider)
        try:
            result = await service.approve(
                review_id,
                reviewer=resolve_request_principal(request),
                note=req.note,
                expected_fingerprint=req.expected_fingerprint,
            )
        except ReviewNotFound:
            raise HTTPException(status_code=404, detail="Review not found")
        except ReviewAlreadyResolved as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ReviewStaleConflict as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "stale",
                    "message": str(exc),
                    "review_id": exc.review.id,
                },
            )
        except ReviewKindUnsupported as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except ReviewError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        review = result.review or await db.get_memory_review(review_id)
        assert review is not None
        _, _, related_after = await _require_memory_review_visibility(request, db, review)
        return await _memory_review_detail_response(
            db,
            review,
            request=request,
            incumbent=result.incumbent,
            challenger=result.challenger,
            related_challengers=related_after,
            config=config,
            artifact_store=artifact_store,
        )

    @review_router.post(
        "/{review_id}/reject",
        response_model=MemoryReviewDetailResponse,
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def reject_memory_review(
        review_id: str,
        request: Request,
        req: MemoryReviewDecisionRequest,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        if not req.note or not req.note.strip():
            raise HTTPException(status_code=400, detail="A note is required to keep the current state")

        lifecycle_review = await db.get_lifecycle_review(review_id)
        review_before = await db.get_memory_review(review_id)
        if lifecycle_review is not None and review_before is not None:
            raise HTTPException(status_code=409, detail="Review ID is ambiguous across storage origins")
        if lifecycle_review is not None:
            decided, source = await _decide_lifecycle_review(
                lifecycle_review,
                request,
                db,
                action="keep_current_state",
                expected_fingerprint=req.expected_fingerprint,
                note=req.note,
                config=config,
                runtime_provider=runtime_provider,
            )
            return await _lifecycle_review_response(
                db,
                decided,
                source,
                request=request,
                detail=True,
                config=config,
                artifact_store=artifact_store,
            )

        if review_before is None:
            raise HTTPException(status_code=404, detail="Review not found")
        _, _, related_before = await _require_memory_review_management(request, db, review_before)
        if memory_review_decision_fingerprint(review_before, related_before) != req.expected_fingerprint:
            raise HTTPException(status_code=409, detail="Review decision fingerprint is stale")
        if review_before.status == "rejected":
            return await get_memory_review(review_id, request, db, config, artifact_store)
        if review_before.status != "pending":
            raise HTTPException(status_code=409, detail=f"Review is already {review_before.status}")
        service = await _build_review_service(db, config, runtime_provider)
        try:
            result = await service.reject(
                review_id,
                reviewer=resolve_request_principal(request),
                note=req.note,
                expected_fingerprint=req.expected_fingerprint,
            )
        except ReviewNotFound:
            raise HTTPException(status_code=404, detail="Review not found")
        except ReviewAlreadyResolved as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ReviewStaleConflict as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "stale",
                    "message": str(exc),
                    "review_id": exc.review.id,
                },
            )
        except ReviewError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        review = result.review or await db.get_memory_review(review_id)
        assert review is not None
        _, _, related_after = await _require_memory_review_visibility(request, db, review)
        return await _memory_review_detail_response(
            db,
            review,
            request=request,
            incumbent=result.incumbent,
            challenger=result.challenger,
            related_challengers=related_after,
            config=config,
            artifact_store=artifact_store,
        )

    async def _validate_review_manifest_decision(
        item: MemoryReviewManifestDecision,
        request: Request,
        db: Database,
    ) -> MemoryReviewDecisionResult:
        memory_review = await _get_supersede_review(db, item.review_id)
        lifecycle_review = await db.get_lifecycle_review(item.review_id)
        if memory_review is not None and lifecycle_review is not None:
            return MemoryReviewDecisionResult(
                review_id=item.review_id,
                decision=item.decision,
                outcome="invalid",
                message="Review ID is ambiguous across storage origins",
            )
        if memory_review is None and lifecycle_review is None:
            return MemoryReviewDecisionResult(
                review_id=item.review_id,
                decision=item.decision,
                outcome="not_found",
                message="Review not found",
            )

        try:
            if lifecycle_review is not None:
                source_id = lifecycle_review.source_id or ""
                source = await db.get_source(source_id) if source_id else None
                if source is None:
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="invalid",
                        message="Lifecycle Review source is unavailable",
                    )
                await _require_lifecycle_review_visibility(request, db, lifecycle_review)
                _require_review_decision_authority(request, [source])
                fingerprint = lifecycle_review_decision_fingerprint(lifecycle_review)
                if fingerprint != item.expected_fingerprint:
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="stale",
                        status=lifecycle_review.status.value,
                        message="Review decision fingerprint is stale",
                    )
                target_status = "approved" if item.decision == "approve" else "rejected"
                if lifecycle_review.status.value == target_status:
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="already_applied",
                        status=target_status,
                    )
                if lifecycle_review.status.value == "stale":
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="stale",
                        status=lifecycle_review.status.value,
                        message="Lifecycle Review is stale",
                    )
                if lifecycle_review.status.value != "pending":
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="invalid",
                        status=lifecycle_review.status.value,
                        message=f"Review is already {lifecycle_review.status.value}",
                    )
                presentation = present_lifecycle_review(
                    staged_evidence=lifecycle_review.staged_evidence,
                    reason=lifecycle_review.reason,
                )
            else:
                assert memory_review is not None
                incumbent, challenger, related_challengers = await _require_memory_review_management(
                    request,
                    db,
                    memory_review,
                )
                fingerprint = memory_review_decision_fingerprint(
                    memory_review,
                    related_challengers,
                )
                if fingerprint != item.expected_fingerprint:
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="stale",
                        status=memory_review.status,
                        message="Review decision fingerprint is stale",
                    )
                target_status = "approved" if item.decision == "approve" else "rejected"
                if memory_review.status == target_status:
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="already_applied",
                        status=target_status,
                    )
                if memory_review.status != "pending":
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="invalid",
                        status=memory_review.status,
                        message=f"Review is already {memory_review.status}",
                    )
                if is_memory_review_stale(memory_review, incumbent, challenger):
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="stale",
                        status=memory_review.status,
                        message="Review participants changed after analysis",
                    )
                if (
                    memory_review.expected_support_set_hash is not None
                    and await db.get_memory_support_set_hash(memory_review.incumbent_memory_id)
                    != memory_review.expected_support_set_hash
                ):
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="stale",
                        status=memory_review.status,
                        message="The incumbent Support Set changed after the correction was proposed",
                    )
                if any(memory.status != "pending_review" for memory in related_challengers):
                    return MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="stale",
                        status=memory_review.status,
                        message="A related Review participant changed lifecycle state",
                    )
                presentation = present_memory_review(
                    reason=memory_review.reason,
                    source_backed_correction=memory_review.expected_support_set_hash is not None,
                )
        except HTTPException as exc:
            if exc.status_code == 403:
                outcome = "forbidden"
            elif exc.status_code == 404:
                outcome = "not_found"
            else:
                outcome = "invalid"
            return MemoryReviewDecisionResult(
                review_id=item.review_id,
                decision=item.decision,
                outcome=outcome,
                message=str(exc.detail),
            )

        action = next(
            (candidate for candidate in presentation.actions if candidate.decision == item.decision),
            None,
        )
        if action is None:
            return MemoryReviewDecisionResult(
                review_id=item.review_id,
                decision=item.decision,
                outcome="invalid",
                status="pending",
                message="Decision is not valid for this Review kind",
            )
        if action.requires_note and not (item.note and item.note.strip()):
            return MemoryReviewDecisionResult(
                review_id=item.review_id,
                decision=item.decision,
                outcome="invalid",
                status="pending",
                message=f"A note is required for {action.label}",
                decision_label=action.label,
                consequence=action.consequence,
            )
        return MemoryReviewDecisionResult(
            review_id=item.review_id,
            decision=item.decision,
            outcome="ready",
            status="pending",
            decision_label=action.label,
            consequence=action.consequence,
        )

    def _manifest_response(
        mode: Literal["validate", "apply"],
        results: list[MemoryReviewDecisionResult],
        *,
        validation_receipt: str | None = None,
    ) -> MemoryReviewDecisionManifestResponse:
        counts = {
            outcome: sum(item.outcome == outcome for item in results)
            for outcome in {
                "ready",
                "applied",
                "already_applied",
                "stale",
                "forbidden",
            }
        }
        failed = sum(item.outcome in {"not_found", "invalid", "failed"} for item in results)
        return MemoryReviewDecisionManifestResponse(
            mode=mode,
            results=results,
            ready=counts["ready"],
            applied=counts["applied"],
            already_applied=counts["already_applied"],
            stale=counts["stale"],
            forbidden=counts["forbidden"],
            failed=failed,
            validation_receipt=validation_receipt,
        )

    def _review_manifest_receipt(
        req: MemoryReviewDecisionManifestRequest,
        request: Request,
        config: AppConfig,
    ) -> str:
        payload = {
            "principal": resolve_request_principal(request),
            "workspace_id": get_workspace_id(request),
            "decisions": [item.model_dump(mode="json") for item in req.decisions],
        }
        canonical = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        digest = hmac.new(
            config.server.jwt_secret.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"review-manifest-v1:{digest}"

    @review_router.post(
        "/decisions/validate",
        response_model=MemoryReviewDecisionManifestResponse,
    )
    async def validate_memory_review_decisions(
        req: MemoryReviewDecisionManifestRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
    ):
        """Validate one bounded Decision Manifest without lifecycle mutation."""

        results = [await _validate_review_manifest_decision(item, request, db) for item in req.decisions]
        return _manifest_response(
            "validate",
            results,
            validation_receipt=_review_manifest_receipt(req, request, config),
        )

    @review_router.post(
        "/decisions/apply",
        response_model=MemoryReviewDecisionManifestResponse,
        dependencies=[Depends(refuse_memory_writes_during_reindex)],
    )
    async def apply_memory_review_decisions(
        req: MemoryReviewDecisionManifestRequest,
        request: Request,
        db: Database = Depends(get_db),
        config: AppConfig = Depends(get_config),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
        runtime_provider: RuntimeProvider = Depends(get_runtime_provider),
    ):
        """Apply a confirmed manifest through independent single-Review decisions."""

        expected_receipt = _review_manifest_receipt(req, request, config)
        if not req.validation_receipt or not hmac.compare_digest(
            req.validation_receipt,
            expected_receipt,
        ):
            raise HTTPException(
                status_code=409,
                detail="Decision Manifest must be validated unchanged before apply",
            )

        results: list[MemoryReviewDecisionResult] = []
        for item in req.decisions:
            validation = await _validate_review_manifest_decision(item, request, db)
            if validation.outcome != "ready":
                results.append(validation)
                continue
            try:
                decision_request = MemoryReviewDecisionRequest(
                    expected_fingerprint=item.expected_fingerprint,
                    note=item.note,
                )
                if item.decision == "approve":
                    detail = await approve_memory_review(
                        item.review_id,
                        request,
                        decision_request,
                        db,
                        config,
                        artifact_store,
                        runtime_provider,
                    )
                else:
                    detail = await reject_memory_review(
                        item.review_id,
                        request,
                        decision_request,
                        db,
                        config,
                        artifact_store,
                        runtime_provider,
                    )
                results.append(
                    MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="applied",
                        status=detail.status,
                        decision_label=validation.decision_label,
                        consequence=validation.consequence,
                    )
                )
            except HTTPException as exc:
                detail = exc.detail
                message = (
                    str(detail.get("message") or detail.get("error") or detail)
                    if isinstance(detail, Mapping)
                    else str(detail)
                )
                if exc.status_code == 403:
                    outcome = "forbidden"
                elif exc.status_code == 404:
                    outcome = "not_found"
                elif exc.status_code == 409 and "stale" in message.lower():
                    outcome = "stale"
                elif exc.status_code in {400, 409}:
                    outcome = "invalid"
                else:
                    outcome = "failed"
                results.append(
                    MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome=outcome,
                        message=message,
                    )
                )
            except Exception as exc:
                logger.exception("Review manifest item failed: %s", item.review_id)
                results.append(
                    MemoryReviewDecisionResult(
                        review_id=item.review_id,
                        decision=item.decision,
                        outcome="failed",
                        message=str(exc),
                    )
                )
        return _manifest_response("apply", results)

    @source_memory_router.get("/{source_id}/memory-lifecycle")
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

    return [
        memory_router,
        relation_discovery_router,
        review_router,
        entity_router,
        source_memory_router,
        build_memory_evaluation_router(deps),
    ]
