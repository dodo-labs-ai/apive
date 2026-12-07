"""The staging records of a Source derivation and their stored payloads.

A Source derivation stages the extraction of one target Source Unit revision
before its Lifecycle Plan commits: the manifest, the batches and their
validated outputs. Storage writes and reads these records, checks a
derivation's identities under the commit fence and keeps only content-free
error diagnostics. Planning and running a derivation are the Memory module's.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from apive.source_structure.evidence_role import EvidenceRole
from apive.models import ContentItem, DocumentRecord, SourceUnitInput
from apive.sources.projection import (
    AnchorKind,
    SourceAnchor,
    SourceProjection,
    source_projection_to_payload,
)
from apive.storage.memory_records.evidence import (
    EvidencePartKind,
    ResolvedEvidencePart,
    ResolvedEvidenceSelection,
)
from apive.storage.memory_records.extraction import (
    PROJECTION_EXTRACTION_CONTRACT_VERSION,
    FragmentSelectionErrorCode,
    MemoryExtractionResult,
    RawMemory,
)
from apive.source_structure.text_view import TextEvidenceView


SOURCE_DERIVATION_PENDING = "pending"
SOURCE_DERIVATION_RETRYABLE_FAILURE = "retryable_failure"
SOURCE_DERIVATION_COMPLETED = "completed"
SOURCE_DERIVATION_APPLIED = "applied"
SOURCE_DERIVATION_SUPERSEDED = "superseded"
STAGED_DERIVATION_STATUSES = (
    SOURCE_DERIVATION_PENDING,
    SOURCE_DERIVATION_RETRYABLE_FAILURE,
    SOURCE_DERIVATION_COMPLETED,
)
"""The statuses of a staged Source derivation, which a run resumes before it reads the provider."""

DERIVATION_INPUT_SUPERSEDED = "DERIVATION_INPUT_SUPERSEDED"
# The staged derivation failed in a way that repeats on every attempt.
DERIVATION_DETERMINISTIC_FAILURE = "DERIVATION_DETERMINISTIC_FAILURE"
# Another release staged the derivation; this release derives the Unit again.
DERIVATION_RELEASE_SUPERSEDED = "DERIVATION_RELEASE_SUPERSEDED"
# The error of a derivation whose Evidence work cannot be planned.
EVIDENCE_AUTHORITY_PLANNING_FAILED = "evidence_authority_planning_failed"

SOURCE_DERIVATION_BATCH_PENDING = "pending"
SOURCE_DERIVATION_BATCH_COMPLETED = "completed"
SOURCE_DERIVATION_BATCH_RETRYABLE_FAILURE = "retryable_failure"

_SAFE_DERIVATION_DIAGNOSTIC_RE = re.compile(r"^[A-Za-z0-9_.\[\]$-]+$")
_MAX_SAFE_DERIVATION_ERROR_FIELDS = 32
# Content-free extraction diagnostics a derivation batch keeps for replay and aggregation.
EVIDENCE_TELEMETRY_COUNTS = (
    "skipped_reading_group_count",
    "rejected_fragment_selection_count",
    "selection_corrected_request_count",
    "selection_skipped_reading_group_count",
)
_FRAGMENT_SELECTION_REJECTION_CODES = frozenset(code.value for code in FragmentSelectionErrorCode)


def require_source_derivation_ready_for_commit(
    *, status: str, extraction_contract_version: str, terminal_reason_code: str | None,
) -> None:
    """A completed computation can still be a failed, noncommittable derivation.

    Check under the store's commit fence. An already applied historical result
    need not satisfy the current extraction policy; new commits must do so.
    """
    if (
        status not in {SOURCE_DERIVATION_COMPLETED, SOURCE_DERIVATION_APPLIED}
        or terminal_reason_code is not None
        or (
            status == SOURCE_DERIVATION_COMPLETED
            and extraction_contract_version != PROJECTION_EXTRACTION_CONTRACT_VERSION
        )
    ):
        raise ValueError("Source derivation is not ready for lifecycle commit")


@dataclass(frozen=True, slots=True)
class SourceDerivationBatchManifest:
    batch_id: str
    input_payload_hash: str
    primary_observation_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SourceDerivationManifest:
    id: str
    source_id: str
    source_unit_id: str
    base_unit_revision_id: str | None
    target_unit_revision_id: str
    projection_payload: Mapping[str, object]
    projection_payload_hash: str
    projection_identity_hash: str
    context_payload: Mapping[str, object]
    context_payload_hash: str
    context_identity_hash: str
    extraction_contract_version: str
    batches: tuple[SourceDerivationBatchManifest, ...]
    terminal_reason_code: str | None = None
    authority_plan_identity: Mapping[str, object] | None = None
    # The release that computes the derivation; part of its identity.
    release: str | None = None


@dataclass(frozen=True, slots=True)
class SourceDerivationBatchRecord:
    batch_id: str
    input_payload_hash: str
    primary_observation_ids: tuple[str, ...]
    status: str
    output_payload_hash: str | None
    error_type: str | None
    error_code: str | None
    error_fields: tuple[tuple[str, str], ...]
    attempt_count: int


@dataclass(frozen=True, slots=True)
class SourceDerivationAttempt:
    id: str
    source_id: str
    source_unit_id: str
    base_unit_revision_id: str | None
    target_unit_revision_id: str
    projection: SourceProjection
    projection_payload_hash: str
    projection_identity_hash: str
    context: SourceUnitDerivationContext
    context_payload_hash: str
    context_identity_hash: str
    extraction_contract_version: str
    status: str
    terminal_reason_code: str | None
    authority_plan_identity: Mapping[str, object] | None
    batches: tuple[SourceDerivationBatchRecord, ...]
    created_at: str
    updated_at: str
    completed_at: str | None
    # The release that staged the derivation; ``None`` for one staged before
    # derivations recorded their release.
    release: str | None = None


@dataclass(frozen=True, slots=True)
class SourceDerivationStage:
    """Atomic staging result distinguishing first creation from exact replay."""

    attempt: SourceDerivationAttempt
    created: bool


@dataclass(frozen=True, slots=True)
class SourceUnitDerivationContext:
    document: DocumentRecord
    doc_type: str
    project_key: str | None
    repo_identifier: str | None
    document_content: str
    update_mode: str
    changed_hunks: str | None
    update_plan_stats: Mapping[str, object] | None
    source_updated_at: str | None
    user_id: str | None
    current_changed_ranges: tuple[tuple[int, int], ...] = ()
    reprocess_all_current_observations: bool = False
    reprocess_operation_id: str | None = None
    # An operator reprocess reads every Support over the whole Unit, as if it
    # had no usable baseline.
    support_without_baseline: bool = False
    # The stored input of the target Unit revision, recorded when the
    # derivation commits.
    unit_input: SourceUnitInput | None = None


def source_unit_derivation_context_to_payload(
    context: SourceUnitDerivationContext,
) -> dict[str, object]:
    return {
        "document": _document_record_payload(context.document),
        "doc_type": context.doc_type,
        "project_key": context.project_key,
        "repo_identifier": context.repo_identifier,
        "document_content": context.document_content,
        "update_mode": context.update_mode,
        "changed_hunks": context.changed_hunks,
        "update_plan_stats": (dict(context.update_plan_stats) if context.update_plan_stats is not None else None),
        "source_updated_at": context.source_updated_at,
        "user_id": context.user_id,
        "current_changed_ranges": [[start, end] for start, end in context.current_changed_ranges],
        "reprocess_all_current_observations": (
            context.reprocess_all_current_observations
        ),
        "reprocess_operation_id": context.reprocess_operation_id,
        "support_without_baseline": context.support_without_baseline,
        "unit_input": (
            _source_unit_input_payload(context.unit_input) if context.unit_input is not None else None
        ),
    }


def _source_unit_input_payload(unit_input: SourceUnitInput) -> dict[str, object]:
    return {
        "source_unit_id": unit_input.source_unit_id,
        "unit_revision_id": unit_input.unit_revision_id,
        "source_id": unit_input.source_id,
        "document_id": unit_input.document_id,
        "item": unit_input.item.to_payload(),
        "raw_content_uri": unit_input.raw_content_uri,
        "raw_content_type": unit_input.raw_content_type,
        "raw_content_sha256": unit_input.raw_content_sha256,
        "normalized_content_uri": unit_input.normalized_content_uri,
        "normalized_content_hash": unit_input.normalized_content_hash,
        "pdf_content_uri": unit_input.pdf_content_uri,
    }


def _source_unit_input_from_payload(payload: object) -> SourceUnitInput | None:
    if not isinstance(payload, Mapping):
        return None
    item = payload.get("item")
    if not isinstance(item, Mapping):
        raise ValueError("Source derivation stored input has no item")
    return SourceUnitInput(
        source_unit_id=str(payload["source_unit_id"]),
        unit_revision_id=str(payload["unit_revision_id"]),
        source_id=str(payload["source_id"]),
        document_id=str(payload["document_id"]),
        item=ContentItem.from_payload(dict(item)),
        raw_content_uri=_optional_string(payload.get("raw_content_uri")),
        raw_content_type=str(payload.get("raw_content_type") or "application/octet-stream"),
        raw_content_sha256=_optional_string(payload.get("raw_content_sha256")),
        normalized_content_uri=_optional_string(payload.get("normalized_content_uri")),
        normalized_content_hash=_optional_string(payload.get("normalized_content_hash")),
        pdf_content_uri=_optional_string(payload.get("pdf_content_uri")),
    )


def source_derivation_projection_identity_hash(
    projection: SourceProjection,
) -> str:
    """Hash stable source truth while excluding operational observation fields."""

    payload = source_projection_to_payload(projection)
    return hashlib.sha256(canonical_json(_projection_identity_payload(payload)).encode("utf-8")).hexdigest()


def source_derivation_context_identity_hash(
    context: SourceUnitDerivationContext,
) -> str:
    """Hash the stable Document and lifecycle inputs authorized for reuse."""

    payload = source_unit_derivation_context_to_payload(context)
    return hashlib.sha256(canonical_json(_derivation_context_identity_payload(payload)).encode("utf-8")).hexdigest()


def source_derivation_document_identity_hash(
    document: DocumentRecord,
) -> str:
    """Hash the stable portion of a staged Document snapshot."""

    stable_payload = _document_record_payload(document)
    for field in ("last_synced", "created_at", "updated_at"):
        stable_payload.pop(field, None)
    return hashlib.sha256(canonical_json(stable_payload).encode("utf-8")).hexdigest()


def _document_record_payload(
    document: DocumentRecord,
) -> dict[str, object]:
    return {
        "doc_id": document.doc_id,
        "source": document.source,
        "source_url": document.source_url,
        "title": document.title,
        "space_or_project": document.space_or_project,
        "author": document.author,
        "last_modified": document.last_modified.isoformat(),
        "labels": list(document.labels),
        "version": document.version,
        "content_hash": document.content_hash,
        "token_count": document.token_count,
        "last_synced": document.last_synced.isoformat(),
        "client": document.client,
        "item_extra": dict(document.item_extra),
        "created_at": (document.created_at.isoformat() if document.created_at is not None else None),
        "updated_at": (document.updated_at.isoformat() if document.updated_at is not None else None),
    }


def source_unit_derivation_context_from_payload(
    payload: Mapping[str, object],
) -> SourceUnitDerivationContext:
    raw_document = payload.get("document")
    if not isinstance(raw_document, Mapping):
        raise ValueError("Source derivation context has no Document snapshot")
    last_modified = datetime.fromisoformat(str(raw_document["last_modified"]))
    return SourceUnitDerivationContext(
        document=DocumentRecord(
            doc_id=str(raw_document["doc_id"]),
            source=str(raw_document["source"]),
            source_url=str(raw_document.get("source_url") or ""),
            title=str(raw_document.get("title") or ""),
            space_or_project=str(raw_document.get("space_or_project") or ""),
            author=_optional_string(raw_document.get("author")),
            last_modified=last_modified,
            labels=_string_list(raw_document.get("labels")),
            version=str(raw_document.get("version") or ""),
            content_hash=str(raw_document["content_hash"]),
            token_count=(int(raw_document["token_count"]) if raw_document.get("token_count") is not None else None),
            last_synced=datetime.fromisoformat(str(raw_document["last_synced"])),
            client=_optional_string(raw_document.get("client")),
            item_extra=dict(raw_document.get("item_extra") or {}),
            created_at=(
                datetime.fromisoformat(str(raw_document["created_at"]))
                if raw_document.get("created_at") is not None
                else None
            ),
            updated_at=(
                datetime.fromisoformat(str(raw_document["updated_at"]))
                if raw_document.get("updated_at") is not None
                else None
            ),
        ),
        doc_type=str(payload["doc_type"]),
        project_key=_optional_string(payload.get("project_key")),
        repo_identifier=_optional_string(payload.get("repo_identifier")),
        document_content=str(payload.get("document_content") or ""),
        update_mode=str(payload.get("update_mode") or "full_document"),
        changed_hunks=_optional_string(payload.get("changed_hunks")),
        update_plan_stats=(
            dict(payload["update_plan_stats"]) if isinstance(payload.get("update_plan_stats"), Mapping) else None
        ),
        source_updated_at=_optional_string(payload.get("source_updated_at")),
        user_id=_optional_string(payload.get("user_id")),
        current_changed_ranges=tuple(
            (int(value[0]), int(value[1]))
            for value in payload.get("current_changed_ranges", [])
            if isinstance(value, list) and len(value) == 2
        ),
        reprocess_all_current_observations=bool(
            payload.get("reprocess_all_current_observations", False)
        ),
        reprocess_operation_id=_optional_string(
            payload.get("reprocess_operation_id")
        ),
        support_without_baseline=bool(payload.get("support_without_baseline", False)),
        unit_input=_source_unit_input_from_payload(payload.get("unit_input")),
    )


def memory_extraction_output_payload(
    result: MemoryExtractionResult,
) -> dict[str, object]:
    """Serialize only validated derivation output needed for deterministic reuse."""

    if result.error_type:
        raise ValueError("failed derivation batches have no reusable output payload")
    return {
        "memories": [_raw_memory_payload(memory) for memory in result.memories],
        "evidence_telemetry": safe_evidence_telemetry(result.metadata),
    }


def memory_extraction_result_from_output_payload(
    payload: Mapping[str, object],
) -> MemoryExtractionResult:
    """Restore one previously validated derivation batch result."""

    raw_memories = payload.get("memories")
    if not isinstance(raw_memories, list):
        raise ValueError("Source derivation output payload is invalid")
    memories = []
    for value in raw_memories:
        if not isinstance(value, Mapping):
            raise ValueError("Source derivation Memory payload is invalid")
        memories.append(
            RawMemory(
                content=str(value.get("content") or ""),
                memory_type=str(value.get("memory_type") or ""),
                entity_refs=_string_list(value.get("entity_refs")),
                valid_from=_optional_string(value.get("valid_from")),
                valid_until=_optional_string(value.get("valid_until")),
                evidence_quote=_optional_string(value.get("evidence_quote")),
                evidence_range_start=_optional_int(value.get("evidence_range_start")),
                evidence_range_end=_optional_int(value.get("evidence_range_end")),
                evidence_anchor=_optional_string(value.get("evidence_anchor")),
                source_observation_id=_optional_string(value.get("source_observation_id")),
                required_source_observation_ids=_string_list(value.get("required_source_observation_ids")),
                resolved_evidence_selection=_resolved_evidence_selection_from_payload(
                    value.get("resolved_evidence_selection")
                ),
                support_validation=(
                    dict(value.get("support_validation") or {})
                    if isinstance(value.get("support_validation"), Mapping)
                    else {}
                ),
            )
        )
    return MemoryExtractionResult(
        memories=memories,
        metadata=safe_evidence_telemetry(payload.get("evidence_telemetry")),
    )


def output_payload_hash(payload: Mapping[str, object]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def safe_derivation_error(result: MemoryExtractionResult) -> tuple[str, str | None, tuple[tuple[str, str], ...]]:
    """Return content-free error identity suitable for durable telemetry."""

    error_type = _safe_derivation_diagnostic(
        result.error_type,
        fallback="unknown_error",
    )
    raw_code = result.metadata.get("safe_error_code")
    error_code = _safe_derivation_diagnostic(raw_code)
    raw_fields = result.metadata.get("safe_validation_fields")
    fields: list[tuple[str, str]] = []
    if isinstance(raw_fields, list):
        for value in raw_fields:
            if len(fields) >= _MAX_SAFE_DERIVATION_ERROR_FIELDS:
                break
            if not isinstance(value, Mapping):
                continue
            location = _safe_derivation_diagnostic(
                value.get("location"),
            )
            kind = _safe_derivation_diagnostic(value.get("type"))
            if location and kind:
                fields.append((location, kind))
    return error_type, error_code, tuple(fields)


def _safe_derivation_diagnostic(
    value: object,
    *,
    fallback: str | None = None,
) -> str | None:
    if not isinstance(value, str):
        return fallback
    normalized = value.strip()
    if not normalized or len(normalized) > 255 or _SAFE_DERIVATION_DIAGNOSTIC_RE.fullmatch(normalized) is None:
        return fallback
    return normalized


def _raw_memory_payload(memory: RawMemory) -> dict[str, object]:
    return {
        "content": memory.content,
        "memory_type": memory.memory_type,
        "entity_refs": list(memory.entity_refs),
        "valid_from": memory.valid_from,
        "valid_until": memory.valid_until,
        "evidence_quote": memory.evidence_quote,
        "evidence_range_start": memory.evidence_range_start,
        "evidence_range_end": memory.evidence_range_end,
        "evidence_anchor": memory.evidence_anchor,
        "source_observation_id": memory.source_observation_id,
        "required_source_observation_ids": list(memory.required_source_observation_ids),
        "resolved_evidence_selection": (
            _resolved_evidence_selection_payload(memory.resolved_evidence_selection)
            if memory.resolved_evidence_selection is not None
            else None
        ),
        "support_validation": dict(memory.support_validation),
    }


def _resolved_evidence_selection_payload(
    selection: ResolvedEvidenceSelection,
) -> dict[str, object]:
    return {
        "source_id": selection.source_id,
        "source_unit_id": selection.source_unit_id,
        "target_unit_revision_id": selection.target_unit_revision_id,
        "access_context_hash": selection.access_context_hash,
        "catalog_digest": selection.catalog_digest,
        "compiler_contract_version": selection.compiler_contract_version,
        "parts": [
            {
                "role": part.role.value,
                "kind": part.kind.value,
                "anchor": {
                    "kind": part.anchor.kind.value,
                    "observation_id": part.anchor.observation_id,
                    "observation_revision_id": part.anchor.observation_revision_id,
                    "fragment_id": part.anchor.fragment_id,
                    "range_start": part.anchor.range_start,
                    "range_end": part.anchor.range_end,
                },
                "raw_content_sha256": part.raw_content_sha256,
                "presentation_sha256": part.presentation_sha256,
                "excerpt": part.excerpt,
                "artifact_metadata": dict(part.artifact_metadata),
                "text_view": part.text_view.payload() if part.text_view else None,
                "display_text": part.display_text,
            }
            for part in selection.parts
        ],
    }


def _resolved_evidence_selection_from_payload(
    value: object,
) -> ResolvedEvidenceSelection | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or not isinstance(value.get("parts"), list):
        raise ValueError("resolved Evidence selection payload is invalid")
    parts: list[ResolvedEvidencePart] = []
    for raw_part in value["parts"]:
        if not isinstance(raw_part, Mapping) or not isinstance(raw_part.get("anchor"), Mapping):
            raise ValueError("resolved Evidence part payload is invalid")
        raw_anchor = raw_part["anchor"]
        parts.append(
            ResolvedEvidencePart(
                role=EvidenceRole(str(raw_part["role"])),
                kind=EvidencePartKind(str(raw_part["kind"])),
                anchor=SourceAnchor(
                    kind=AnchorKind(str(raw_anchor["kind"])),
                    observation_id=str(raw_anchor["observation_id"]),
                    observation_revision_id=str(raw_anchor["observation_revision_id"]),
                    fragment_id=_optional_string(raw_anchor.get("fragment_id")),
                    range_start=_optional_int(raw_anchor.get("range_start")),
                    range_end=_optional_int(raw_anchor.get("range_end")),
                ),
                raw_content_sha256=str(raw_part["raw_content_sha256"]),
                presentation_sha256=str(raw_part["presentation_sha256"]),
                excerpt=_optional_string(raw_part.get("excerpt")),
                text_view=TextEvidenceView.from_payload(raw_part.get("text_view")),
                display_text=_optional_string(raw_part.get("display_text")),
                artifact_metadata=(
                    dict(raw_part["artifact_metadata"])
                    if isinstance(raw_part.get("artifact_metadata"), Mapping)
                    else {}
                ),
            )
        )
    return ResolvedEvidenceSelection(
        source_id=str(value["source_id"]),
        source_unit_id=str(value["source_unit_id"]),
        target_unit_revision_id=str(value["target_unit_revision_id"]),
        access_context_hash=str(value["access_context_hash"]),
        catalog_digest=str(value["catalog_digest"]),
        compiler_contract_version=int(value["compiler_contract_version"]),
        parts=tuple(parts),
    )


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _optional_string(value: object) -> str | None:
    return str(value) if value is not None else None


def _optional_int(value: object) -> int | None:
    return int(value) if value is not None else None


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _projection_identity_payload(
    projection_payload: Mapping[str, object],
) -> dict[str, object]:
    """Remove observation-event fields from an immutable revision identity."""

    identity = json.loads(canonical_json(projection_payload))
    identity["run_id"] = "<source-derivation>"
    identity["checkpoint"] = {}
    for collection_name in (
        "observation_revisions",
        "source_unit_revisions",
    ):
        values = identity.get(collection_name)
        if isinstance(values, list):
            for value in values:
                if isinstance(value, dict):
                    value["observed_at"] = None
    return identity


def _derivation_context_identity_payload(
    context_payload: Mapping[str, object],
) -> dict[str, object]:
    document = context_payload.get("document")
    if not isinstance(document, Mapping):
        raise ValueError("Source derivation context has no Document snapshot")
    return {
        "doc_id": document.get("doc_id"),
        "source": document.get("source"),
        "content_hash": document.get("content_hash"),
        "doc_type": context_payload.get("doc_type"),
        "project_key": context_payload.get("project_key"),
        "repo_identifier": context_payload.get("repo_identifier"),
        "document_content_sha256": hashlib.sha256(
            str(context_payload.get("document_content") or "").encode("utf-8")
        ).hexdigest(),
        "update_mode": context_payload.get("update_mode"),
        "changed_hunks_sha256": (
            hashlib.sha256(str(context_payload["changed_hunks"]).encode("utf-8")).hexdigest()
            if context_payload.get("changed_hunks") is not None
            else None
        ),
        "update_plan_stats": context_payload.get("update_plan_stats"),
        "source_updated_at": context_payload.get("source_updated_at"),
        "user_id": context_payload.get("user_id"),
        "current_changed_ranges": context_payload.get("current_changed_ranges"),
        "reprocess_all_current_observations": context_payload.get(
            "reprocess_all_current_observations",
            False,
        ),
        "reprocess_operation_id": context_payload.get(
            "reprocess_operation_id"
        ),
        "support_without_baseline": context_payload.get(
            "support_without_baseline",
            False,
        ),
    }


def safe_evidence_telemetry(value: object) -> dict[str, object]:
    """Keep only bounded, content-free evidence diagnostics across replay."""

    if not isinstance(value, Mapping):
        return {}
    telemetry: dict[str, object] = {}
    for key in EVIDENCE_TELEMETRY_COUNTS:
        if isinstance(value.get(key), int):
            telemetry[key] = max(0, value[key])
    rejection_counts = value.get("fragment_selection_rejection_counts")
    if isinstance(rejection_counts, Mapping):
        telemetry["fragment_selection_rejection_counts"] = {
            code: max(0, count)
            for code, count in sorted(rejection_counts.items())
            if code in _FRAGMENT_SELECTION_REJECTION_CODES and isinstance(count, int)
        }
    return telemetry
