"""Planning, running and assembling the Memory derivation of a Source Unit.

The staging records it writes and their payloads are
``apive.storage.memory_records.source_derivation``.
"""

from __future__ import annotations


import hashlib
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from typing import Protocol

from apive.llm.failure_trace import failure_trace_context
from apive.derivation_work import DerivationWorkStore
from apive.storage.memory_records.extraction import (
    MemoryExtractionResult,
    PROJECTION_EXTRACTION_CONTRACT_VERSION,
    RawMemory,
)
from apive.evals.agent_evaluation import (
    AgentAssessment,
    AgentAssessmentSink,
    AgentRuntimeEvent,
    NoOpRuntimeEventTraceSink,
    QualitySignal,
    QualitySignalCollector,
    RuntimeEventTraceSink,
    assessment_sink_for_runtime_sink,
    bind_quality_signals,
    evaluate_runtime_events,
    publish_agent_assessments,
    publish_runtime_events,
    quality_signal_scope,
    runtime_trace_id,
)
from apive.pipeline.bounded_work import collect_bounded
from apive.release import current_deployment_revision, current_release
from apive.pipeline.extraction_contract import PROJECTION_FRAGMENT_MODEL_PRESENTATION_POLICY_VERSION
from apive.pipeline.projection_context import (
    CommittedSourceUnitSnapshot,
    ExtractionAuthority,
    ExtractionPlan,
    ExtractionRequest,
    PROJECTION_AUTHORITY_SEGMENTATION_POLICY_VERSION,
    ProjectionEvidencePlanningFailure,
    ProjectionEvidencePlanningFailureCode,
    observation_is_inference_eligible,
    plan_projection_evidence_work,
)
from apive.pipeline.revision_assessment import REVISION_INPUT_POLICY
from apive.source_artifacts import SOURCE_ARTIFACT_OBSERVATION_TYPE
from apive.storage.memory_records.source_derivation import (
    EVIDENCE_AUTHORITY_PLANNING_FAILED,
    EVIDENCE_TELEMETRY_COUNTS,
    SourceDerivationAttempt,
    SourceDerivationBatchManifest,
    SourceDerivationManifest,
    SourceDerivationStage,
    SourceUnitDerivationContext,
    canonical_json,
    safe_evidence_telemetry,
    source_derivation_context_identity_hash,
    source_derivation_projection_identity_hash,
    source_unit_derivation_context_to_payload,
)
from apive.source_projection import (
    SourceObservationRevision,
    SourceProjection,
    require_stored_revision_identity,
    source_projection_to_payload,
)


logger = logging.getLogger(__name__)


class SourceDerivationRecoveryDisposition(str, Enum):
    """How current-policy work relates to one stored recovery attempt."""

    RESUME_EXACT_DERIVATION = "resume_exact_derivation"
    COMMIT_POLICY_REPLACEMENT = "commit_policy_replacement"


@dataclass(frozen=True, slots=True)
class SourceDerivationRecoveryCommit:
    """Exact derivation identities for one readable recovery commit."""

    disposition: SourceDerivationRecoveryDisposition
    applied_derivation_id: str
    superseded_derivation_id: str | None


def plan_source_derivation_recovery_commit(
    *,
    stored_derivation_id: str,
    produced_derivation_id: str | None,
) -> SourceDerivationRecoveryCommit:
    """Classify exact replay versus a current-policy replacement."""

    if not stored_derivation_id or not produced_derivation_id:
        raise ValueError("Source derivation recovery requires both identities")
    if produced_derivation_id == stored_derivation_id:
        return SourceDerivationRecoveryCommit(
            disposition=(
                SourceDerivationRecoveryDisposition.RESUME_EXACT_DERIVATION
            ),
            applied_derivation_id=stored_derivation_id,
            superseded_derivation_id=None,
        )
    return SourceDerivationRecoveryCommit(
        disposition=(
            SourceDerivationRecoveryDisposition.COMMIT_POLICY_REPLACEMENT
        ),
        applied_derivation_id=produced_derivation_id,
        superseded_derivation_id=stored_derivation_id,
    )


class SourceDerivationStore(DerivationWorkStore, Protocol):
    async def stage_source_derivation(
        self,
        manifest: SourceDerivationManifest,
        *,
        runtime_events: tuple[AgentRuntimeEvent, ...] = (),
        agent_assessments: tuple[AgentAssessment, ...] = (),
    ) -> SourceDerivationStage:
        """Create once with audit facts, or validate and return an exact replay."""
        ...

    async def get_completed_source_derivation_batch_results(
        self,
        *,
        derivation_id: str,
    ) -> dict[str, MemoryExtractionResult]: ...

    async def record_source_derivation_batch_result(
        self,
        *,
        derivation_id: str,
        batch_id: str,
        result: MemoryExtractionResult,
        runtime_events: tuple[AgentRuntimeEvent, ...] = (),
        agent_assessments: tuple[AgentAssessment, ...] = (),
    ) -> SourceDerivationAttempt: ...

    async def supersede_source_derivation(
        self,
        derivation_id: str,
        *,
        reason_code: str | None = None,
    ) -> None: ...

    async def get_source_observation_revisions(
        self,
        revision_ids: Collection[str],
    ) -> Mapping[str, SourceObservationRevision]: ...


@dataclass(frozen=True, slots=True)
class SourceUnitDerivationRequest:
    projection: SourceProjection
    context: SourceUnitDerivationContext
    # Plans the Claim Extraction requests of the planned authority; each request
    # is one durable derivation batch.
    plan_requests: Callable[
        [ExtractionAuthority],
        Awaitable[ExtractionPlan | ProjectionEvidencePlanningFailure],
    ]
    extract_request: Callable[
        [ExtractionRequest],
        Awaitable[MemoryExtractionResult],
    ]
    max_concurrent: int
    committed_base_snapshot: CommittedSourceUnitSnapshot | None = None
    access_context_hash: str | None = None
    inference_capability_hash: str | None = None
    # Whether the model deriving the Unit sees images; its
    # ``inference_capability_hash`` records the same.
    reads_images: bool = True


@dataclass(frozen=True, slots=True)
class SourceUnitDerivationResult:
    derivation: SourceDerivationAttempt
    extraction: MemoryExtractionResult
    reused_batch_count: int
    executed_batch_count: int


def _plan_source_unit_derivation_work(
    request: SourceUnitDerivationRequest,
) -> ExtractionAuthority | ProjectionEvidencePlanningFailure:
    """Plan Evidence work once for production and offline replay."""

    if not request.access_context_hash or not request.inference_capability_hash:
        return ProjectionEvidencePlanningFailure(
            code=(
                ProjectionEvidencePlanningFailureCode.EVIDENCE_WORK_IDENTITY_INCOMPLETE
            ),
            observation_id=None,
            observation_revision_id=None,
            representation_profile=None,
        )
    if (
        request.context.reprocess_all_current_observations
        and not request.context.reprocess_operation_id
    ):
        return ProjectionEvidencePlanningFailure(
            code=(
                ProjectionEvidencePlanningFailureCode.REPROCESS_AUTHORIZATION_MISSING
            ),
            observation_id=None,
            observation_revision_id=None,
            representation_profile=None,
        )
    return plan_projection_evidence_work(
        request.projection,
        committed_base_snapshot=request.committed_base_snapshot,
        reprocess_all_current_observations=(
            request.context.reprocess_all_current_observations
        ),
    )


def _planning_failure_extraction(
    failure: ProjectionEvidencePlanningFailure,
    *,
    offline_replay: bool = False,
) -> MemoryExtractionResult:
    metadata: dict[str, object] = {
        "safe_error_code": failure.code.value,
        "llm_invoked": False,
        "lifecycle_mutation_skipped": True,
        "representation_profile": failure.representation_profile,
    }
    if offline_replay:
        metadata["offline_replay"] = True
    return MemoryExtractionResult(
        error_type=EVIDENCE_AUTHORITY_PLANNING_FAILED,
        error=failure.diagnostic,
        metadata=metadata,
    )


def _authority_plan_identity(
    request: SourceUnitDerivationRequest,
) -> Mapping[str, object]:
    delta = request.projection.deltas[0]
    transition = (
        "reprocess"
        if request.context.reprocess_all_current_observations
        else (
            "initial"
            if delta.previous_unit_revision_id is None
            else "incremental"
        )
    )
    profiles = []
    for revision in sorted(
        request.projection.observation_revisions,
        key=lambda item: (item.observation_id, item.id),
    ):
        profile = revision.evidence_profile
        profiles.append(
            {
                "observation_id": revision.observation_id,
                "name": profile.name if profile is not None else None,
                "version": profile.version if profile is not None else None,
                "coordinate_space": (
                    profile.coordinate_space.value
                    if profile is not None
                    else None
                ),
                "schema_name": profile.schema_name if profile is not None else None,
                "schema_version": (
                    profile.schema_version if profile is not None else None
                ),
            }
        )
    return {
        "transition": transition,
        "base_unit_revision_id": _authority_base_unit_revision_id(request),
        "target_unit_revision_id": delta.current_unit_revision_id,
        "representation_profiles": profiles,
        "access_context_hash": request.access_context_hash,
        "inference_capability_hash": request.inference_capability_hash,
        "semantic_input_policy": REVISION_INPUT_POLICY,
        "authority_policy_version": (
            PROJECTION_AUTHORITY_SEGMENTATION_POLICY_VERSION
        ),
        "extraction_contract_version": PROJECTION_EXTRACTION_CONTRACT_VERSION,
        "reprocess_operation_id": request.context.reprocess_operation_id,
    }


def _authority_base_unit_revision_id(
    request: SourceUnitDerivationRequest,
) -> str | None:
    if (
        request.context.reprocess_all_current_observations
        and request.committed_base_snapshot is not None
    ):
        return request.committed_base_snapshot.unit_revision.id
    return request.projection.deltas[0].previous_unit_revision_id


class SourceUnitDeriver:
    """Own durable, idempotent derivation for one immutable Source Unit target."""

    def __init__(
        self,
        store: SourceDerivationStore,
        *,
        runtime_event_trace_sink: RuntimeEventTraceSink | None = None,
        agent_assessment_sink: AgentAssessmentSink | None = None,
    ) -> None:
        self._store = store
        self._runtime_event_trace_sink = runtime_event_trace_sink or NoOpRuntimeEventTraceSink()
        self._agent_assessment_sink = agent_assessment_sink or assessment_sink_for_runtime_sink(
            self._runtime_event_trace_sink
        )

    async def derive(
        self,
        request: SourceUnitDerivationRequest,
    ) -> SourceUnitDerivationResult:
        # A projection that cannot be recorded is refused before it is staged,
        # so it costs no model call.
        stored_revisions = await self._store.get_source_observation_revisions(
            tuple(revision.id for revision in request.projection.observation_revisions)
        )
        require_stored_revision_identity(request.projection, stored_revisions)
        planned_work = _plan_source_unit_derivation_work(request)
        plan = None
        if isinstance(planned_work, ExtractionAuthority):
            plan = await request.plan_requests(planned_work)
            if isinstance(plan, ProjectionEvidencePlanningFailure):
                planned_work = plan
        authority_plan_identity = _authority_plan_identity(request)
        evidence_work_identity_hash = (
            None
            if isinstance(planned_work, ProjectionEvidencePlanningFailure)
            and planned_work.code
            is ProjectionEvidencePlanningFailureCode.EVIDENCE_WORK_IDENTITY_INCOMPLETE
            else _evidence_work_identity_hash(
                access_context_hash=request.access_context_hash,
                inference_capability_hash=request.inference_capability_hash,
            )
        )
        if isinstance(planned_work, ProjectionEvidencePlanningFailure):
            manifest = source_derivation_manifest(
                request.projection,
                (),
                context=request.context,
                terminal_reason_code=planned_work.code.value,
                evidence_work_identity_hash=evidence_work_identity_hash,
                authority_plan_identity=authority_plan_identity,
                committed_base_unit_revision_id=(
                    _authority_base_unit_revision_id(request)
                ),
            )
            revision_by_observation = {
                revision.observation_id: revision.id
                for revision in request.projection.observation_revisions
            }
            events = bind_quality_signals(
                (
                    QualitySignal(
                        event_name="evidence_authority_planning",
                        outcome="failed",
                        reason_code=planned_work.code.value,
                        error_code=planned_work.code.value,
                        operation=str(authority_plan_identity["transition"]),
                        model_call_count=0,
                        mutation_count=0,
                        candidate_count=planned_work.authorized_structure_count,
                        rejected_count=planned_work.changed_structure_count,
                        observation_id=planned_work.observation_id,
                        observation_revision_id=(
                            planned_work.observation_revision_id
                        ),
                    ),
                ),
                source_id=request.projection.source_id,
                source_type=request.projection.source_type,
                doc_id=request.context.document.doc_id,
                source_unit_id=manifest.source_unit_id,
                target_unit_revision_id=manifest.target_unit_revision_id,
                projection_run_id=request.projection.run_id,
                derivation_id=manifest.id,
                batch_id="authority-planning",
                batch_attempt=1,
                extraction_contract_version=PROJECTION_EXTRACTION_CONTRACT_VERSION,
                base_unit_revision_id=manifest.base_unit_revision_id,
                occurred_at=datetime.now().astimezone(),
                deployment_revision=current_deployment_revision(),
                observation_revision_ids=revision_by_observation,
            )
            assessments = evaluate_runtime_events(events)
            stage = await self._store.stage_source_derivation(
                manifest,
                runtime_events=events,
                agent_assessments=assessments,
            )
            if stage.created:
                publish_runtime_events(self._runtime_event_trace_sink, events)
                publish_agent_assessments(
                    self._agent_assessment_sink,
                    assessments,
                    events,
                )
            return SourceUnitDerivationResult(
                derivation=stage.attempt,
                extraction=_planning_failure_extraction(planned_work),
                reused_batch_count=0,
                executed_batch_count=0,
            )
        assert isinstance(plan, ExtractionPlan)
        batches = plan.requests
        manifest = source_derivation_manifest(
            request.projection,
            batches,
            context=request.context,
            evidence_work_identity_hash=evidence_work_identity_hash,
            authority_plan_identity=authority_plan_identity,
            committed_base_unit_revision_id=(
                _authority_base_unit_revision_id(request)
            ),
        )
        derivation = (await self._store.stage_source_derivation(manifest)).attempt
        completed_results = await self._store.get_completed_source_derivation_batch_results(
            derivation_id=derivation.id,
        )
        pending_batches = tuple(batch for batch in batches if batch.id not in completed_results)

        async def extract_and_persist(
            batch: ExtractionRequest,
        ) -> MemoryExtractionResult:
            quality_signals = QualitySignalCollector()
            batch_record = next(record for record in derivation.batches if record.batch_id == batch.id)
            with quality_signal_scope(quality_signals), failure_trace_context(
                source_id=request.projection.source_id, source_type=request.projection.source_type,
                doc_id=request.context.document.doc_id, source_unit_id=request.projection.source_unit_revisions[0].source_unit_id,
                target_unit_revision_id=request.projection.source_unit_revisions[0].id,
                projection_run_id=request.projection.run_id, derivation_id=derivation.id,
                batch_id=batch.id, batch_attempt=batch_record.attempt_count + 1,
                trace_id=runtime_trace_id(derivation_id=derivation.id, batch_id=batch.id,
                    batch_attempt=batch_record.attempt_count + 1),
            ):
                result = await request.extract_request(batch)
            try:
                quality_signals.record(
                    QualitySignal(
                        event_name="extraction_batch_outcome",
                        outcome="failed" if result.error_type else "expected",
                        reason_code=result.error_type or (
                            "candidates_extracted" if result.memories else "zero_candidates"
                        ),
                        error_code=_safe_diagnostic_label(result.metadata.get("safe_error_code")),
                        candidate_count=len(result.memories),
                    )
                )
            except (TypeError, ValueError):
                logger.warning(
                    "agent runtime batch outcome was not recordable for derivation=%s batch=%s",
                    derivation.id,
                    batch.id,
                )
            revision_by_observation = {
                revision.observation_id: revision.id
                for revision in request.projection.observation_revisions
            }
            extraction_model = _safe_model_identifier(
                result.metadata.get("extraction_model")
            )
            signals = tuple(
                replace(signal, model=str(extraction_model))
                if signal.model is None and extraction_model
                else signal
                for signal in quality_signals.snapshot()
            )
            batch_record = next(
                record for record in derivation.batches if record.batch_id == batch.id
            )
            events = bind_quality_signals(
                signals,
                source_id=request.projection.source_id,
                source_type=request.projection.source_type,
                doc_id=request.context.document.doc_id,
                source_unit_id=batch.source_unit_id,
                target_unit_revision_id=derivation.target_unit_revision_id,
                projection_run_id=request.projection.run_id,
                derivation_id=derivation.id,
                batch_id=batch.id,
                batch_attempt=batch_record.attempt_count + 1,
                extraction_contract_version=derivation.extraction_contract_version,
                occurred_at=datetime.now().astimezone(),
                deployment_revision=current_deployment_revision(),
                observation_revision_ids=revision_by_observation,
            )
            assessments = evaluate_runtime_events(events)
            await self._store.record_source_derivation_batch_result(
                derivation_id=derivation.id,
                batch_id=batch.id,
                result=result,
                runtime_events=events,
                agent_assessments=assessments,
            )
            publish_runtime_events(self._runtime_event_trace_sink, events)
            publish_agent_assessments(
                self._agent_assessment_sink,
                assessments,
                events,
            )
            return result

        pending_results = await collect_bounded(
            pending_batches,
            extract_and_persist,
            max_concurrent=request.max_concurrent,
        )
        derivation = (await self._store.stage_source_derivation(manifest)).attempt
        new_results_by_batch_id = {
            batch.id: result
            for batch, result in zip(
                pending_batches,
                pending_results,
                strict=True,
            )
        }
        ordered_results = tuple(
            completed_results.get(batch.id) or new_results_by_batch_id[batch.id] for batch in batches
        )
        extraction = assemble_source_derivation_results(
            projection=request.projection,
            plan=plan,
            results=ordered_results,
            reads_images=request.reads_images,
        )
        extraction.metadata = {
            **extraction.metadata,
            "reused_derivation_batch_count": len(completed_results),
            "executed_derivation_batch_count": len(pending_batches),
        }
        return SourceUnitDerivationResult(
            derivation=derivation,
            extraction=extraction,
            reused_batch_count=len(completed_results),
            executed_batch_count=len(pending_batches),
        )


async def replay_source_unit_derivation(
    request: SourceUnitDerivationRequest,
) -> MemoryExtractionResult:
    """Execute one derivation manifest without durable product-side effects.

    Offline evaluation deliberately reuses the production work planner and
    extraction callback, but it does not stage a Source Derivation, emit runtime
    events, or write Source/Memory lifecycle state.
    """

    planned_work = _plan_source_unit_derivation_work(request)
    plan = None
    if isinstance(planned_work, ExtractionAuthority):
        plan = await request.plan_requests(planned_work)
        if isinstance(plan, ProjectionEvidencePlanningFailure):
            planned_work = plan
    if isinstance(planned_work, ProjectionEvidencePlanningFailure):
        return _planning_failure_extraction(
            planned_work,
            offline_replay=True,
        )
    assert isinstance(plan, ExtractionPlan)
    results = await collect_bounded(
        plan.requests,
        request.extract_request,
        max_concurrent=request.max_concurrent,
    )
    extraction = assemble_source_derivation_results(
        projection=request.projection,
        plan=plan,
        results=tuple(results),
        reads_images=request.reads_images,
    )
    extraction.metadata = {
        **extraction.metadata,
        "reused_derivation_batch_count": 0,
        "executed_derivation_batch_count": len(plan.requests),
        "offline_replay": True,
    }
    return extraction


def _safe_diagnostic_label(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if not value or len(value) > 128 or any(
        ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-"
        for ch in value
    ):
        return None
    return value


def _safe_model_identifier(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if not value or len(value) > 256 or any(
        ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./:-"
        for ch in value
    ):
        return None
    return value


def source_derivation_manifest(
    projection: SourceProjection,
    batches: tuple[ExtractionRequest, ...],
    *,
    context: SourceUnitDerivationContext,
    terminal_reason_code: str | None = None,
    evidence_work_identity_hash: str | None = None,
    authority_plan_identity: Mapping[str, object] | None = None,
    committed_base_unit_revision_id: str | None = None,
) -> SourceDerivationManifest:
    """Build one stable manifest for an immutable target Source Unit revision.

    The release that computes the derivation is part of its identity, so work
    another release staged or cached is never resumed or replayed.
    """

    if len(projection.deltas) != 1 or len(projection.source_unit_revisions) != 1:
        raise ValueError("Source derivation requires exactly one Source Unit revision")
    delta = projection.deltas[0]
    resolved_base_unit_revision_id = (
        committed_base_unit_revision_id
        if committed_base_unit_revision_id is not None
        else delta.previous_unit_revision_id
    )
    target_revision_id = delta.current_unit_revision_id
    if not target_revision_id:
        raise ValueError("Source derivation requires a target Source Unit revision")
    if projection.source_unit_revisions[0].id != target_revision_id:
        raise ValueError("Source derivation target does not match projected Source Unit revision")
    projection_payload = source_projection_to_payload(projection)
    projection_payload_json = canonical_json(projection_payload)
    projection_payload_hash = hashlib.sha256(projection_payload_json.encode("utf-8")).hexdigest()
    projection_identity_hash = source_derivation_projection_identity_hash(projection)
    context_payload = source_unit_derivation_context_to_payload(context)
    context_payload_hash = hashlib.sha256(canonical_json(context_payload).encode("utf-8")).hexdigest()
    context_identity_hash = source_derivation_context_identity_hash(context)
    release = current_release()
    manifest_batches = tuple(
        SourceDerivationBatchManifest(
            batch_id=batch.id,
            input_payload_hash=_batch_input_payload_hash(
                target_revision_id=target_revision_id,
                batch=batch,
                evidence_work_identity_hash=evidence_work_identity_hash,
                release=release,
            ),
            primary_observation_ids=batch.primary_observation_ids,
        )
        for batch in batches
    )
    identity_payload = {
        "source_id": projection.source_id,
        "source_unit_id": delta.source_unit_id,
        "base_unit_revision_id": resolved_base_unit_revision_id,
        "target_unit_revision_id": target_revision_id,
        "projection_identity_hash": projection_identity_hash,
        "context_identity_hash": context_identity_hash,
        "extraction_contract_version": PROJECTION_EXTRACTION_CONTRACT_VERSION,
        "batch_input_hashes": [item.input_payload_hash for item in manifest_batches],
        "terminal_reason_code": terminal_reason_code,
        "evidence_work_identity_hash": evidence_work_identity_hash,
        "authority_plan_identity": authority_plan_identity,
        "release": release,
    }
    derivation_id = "sdrv-" + hashlib.sha256(canonical_json(identity_payload).encode("utf-8")).hexdigest()[:32]
    return SourceDerivationManifest(
        id=derivation_id,
        source_id=projection.source_id,
        source_unit_id=delta.source_unit_id,
        base_unit_revision_id=resolved_base_unit_revision_id,
        target_unit_revision_id=target_revision_id,
        projection_payload=projection_payload,
        projection_payload_hash=projection_payload_hash,
        projection_identity_hash=projection_identity_hash,
        context_payload=context_payload,
        context_payload_hash=context_payload_hash,
        context_identity_hash=context_identity_hash,
        extraction_contract_version=PROJECTION_EXTRACTION_CONTRACT_VERSION,
        batches=manifest_batches,
        terminal_reason_code=terminal_reason_code,
        authority_plan_identity=authority_plan_identity,
        release=release,
    )


def _evidence_work_identity_hash(
    *,
    access_context_hash: str | None,
    inference_capability_hash: str | None,
) -> str | None:
    """Bind reusable v9 work to its access and binary inference contracts."""

    if access_context_hash is None and inference_capability_hash is None:
        return None
    if not access_context_hash or not inference_capability_hash:
        raise ValueError(
            "Evidence work identity requires access and inference capability hashes"
        )
    return hashlib.sha256(
        canonical_json(
            {
                "access_context_hash": access_context_hash,
                "inference_capability_hash": inference_capability_hash,
            }
        ).encode("utf-8")
    ).hexdigest()


def _batch_input_payload_hash(
    *,
    target_revision_id: str,
    batch: ExtractionRequest,
    evidence_work_identity_hash: str | None = None,
    release: str,
) -> str:
    payload = {
        "release": release,
        "target_unit_revision_id": target_revision_id,
        "extraction_contract_version": PROJECTION_EXTRACTION_CONTRACT_VERSION,
        "evidence_work_identity_hash": evidence_work_identity_hash,
        "batch_id": batch.id,
        "catalog_digest": batch.catalog.digest,
        "prompt_sha256": batch.prompt_sha256,
        "authority_policy_version": PROJECTION_AUTHORITY_SEGMENTATION_POLICY_VERSION,
        "primary_observation_ids": list(batch.primary_observation_ids),
        "model_presentation_policy_version": (
            PROJECTION_FRAGMENT_MODEL_PRESENTATION_POLICY_VERSION
        ),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def assemble_source_derivation_results(
    *,
    projection: SourceProjection,
    plan: ExtractionPlan,
    results: tuple[MemoryExtractionResult, ...],
    reads_images: bool = True,
) -> MemoryExtractionResult:
    metrics = _aggregate_extraction_metrics(results)
    # ReadingGroups skipped for capacity, whether at planning or when a request was sent.
    metrics["skipped_reading_group_count"] += len(plan.skipped_reading_groups)
    revisions_by_observation_id = {revision.observation_id: revision for revision in projection.observation_revisions}
    protected_observation_ids = tuple(
        observation.id
        for observation in projection.observations
        if observation.observation_type == SOURCE_ARTIFACT_OBSERVATION_TYPE
        and observation.id in revisions_by_observation_id
        and not observation_is_inference_eligible(
            observation.observation_type,
            revisions_by_observation_id[observation.id].metadata,
            reads_images=reads_images,
        )
    )
    memories: list[RawMemory] = []
    failures: list[MemoryExtractionResult] = []
    for result in results:
        if result.error_type:
            failures.append(result)
            continue
        memories.extend(result.memories)
    incomplete = len(results) != len(plan.requests)
    if failures or incomplete:
        first = failures[0] if failures else None
        return MemoryExtractionResult(
            protected_source_observation_ids=protected_observation_ids,
            error_type="source_derivation_work_failure",
            error=(first.error or first.error_type) if first else "The authorized extraction work is incomplete.",
            metadata={
                **metrics,
                "batch_count": len(results),
                "failed_batch_count": len(failures),
                "extracted_count_before_failure": len(memories),
                "safe_error_code": (first.metadata.get("safe_error_code") if first else "EXTRACTION_WORK_INCOMPLETE"),
                "safe_validation_fields": (first.metadata.get("safe_validation_fields", []) if first else []),
                "lifecycle_mutation_skipped": True,
            },
        )
    return MemoryExtractionResult(
        memories=memories,
        protected_source_observation_ids=protected_observation_ids,
        metadata={
            **metrics,
            "batch_count": len(results),
            "failed_batch_count": 0,
        },
    )


def _aggregate_extraction_metrics(
    results: tuple[MemoryExtractionResult, ...],
) -> dict[str, object]:
    return aggregate_extraction_metrics(results)


def aggregate_extraction_metrics(
    results: tuple[MemoryExtractionResult, ...] | list[MemoryExtractionResult],
) -> dict[str, object]:
    """Aggregate bounded cost and evidence-quality signals across one fan-out."""

    keys = (
        "structured_llm_calls",
        "prompt_chars",
        "structured_llm_elapsed_ms",
        "extraction_queue_wait_ms",
        "input_binary_bytes",
        "multimodal_calls",
        *EVIDENCE_TELEMETRY_COUNTS,
    )
    aggregated: dict[str, object] = {
        key: sum(int((result.metadata or {}).get(key, 0) or 0) for result in results) for key in keys
    }
    aggregated["max_active_multimodal"] = max(
        (
            int(
                (result.metadata or {}).get(
                    "max_active_multimodal",
                    0,
                )
                or 0
            )
            for result in results
        ),
        default=0,
    )
    rejection_counts: dict[str, int] = {}
    for result in results:
        telemetry = safe_evidence_telemetry(result.metadata)
        for code, count in telemetry.get("fragment_selection_rejection_counts", {}).items():
            rejection_counts[code] = rejection_counts.get(code, 0) + count
    aggregated["fragment_selection_rejection_counts"] = dict(sorted(rejection_counts.items()))
    return aggregated


