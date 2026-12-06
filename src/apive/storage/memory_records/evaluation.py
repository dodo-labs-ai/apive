"""The stored records of the offline agent evaluation.

Storage keeps the evaluation cases, accepted ground truth, cohorts, runs,
their execution leases, results and external annotation tasks, and reads and
writes them through these records and payload codecs. Every case evaluates
Memory derivation, so the records leave with the Memory storage in stage 2 of
OSS ADR 0062; running a case is ``apive.evals.offline_evaluation``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum


OFFLINE_EVALUATION_SCHEMA_VERSION = "1"
OFFLINE_CONTENT_POLICY_SCHEMA_VERSION = "2"
ACCEPTED_GROUND_TRUTH_SCHEMA_VERSION = "2"


class AgentEvaluationCaseKind(str, Enum):
    SOURCE_UNIT_DERIVATION = "source_unit_derivation_v1"
    SOURCE_UNIT_SUPPORT = "source_unit_support_v1"
    SOURCE_UNIT_RECONCILIATION = "source_unit_reconciliation_v1"
    MEMORY_RELATION = "cross_document_relation_v1"
    MEMORY_RELATION_GROUP = "cross_document_relation_group_v1"


class AgentEvaluationPopulation(str, Enum):
    FAILURE_REGRESSION = "failure_regression"
    REPRESENTATIVE_CONTROL = "representative_control"


class AgentEvaluationRole(str, Enum):
    DEVELOPMENT = "development"
    CALIBRATION = "calibration"
    RELEASE_HOLDOUT = "release_holdout"
    SENTINEL = "sentinel"


class AgentEvaluationRunStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AgentEvaluationExecutionState(str, Enum):
    QUEUED = "queued"
    LEASED = "leased"
    COMPLETED = "completed"
    FAILED = "failed"


class AgentEvaluationResultStatus(str, Enum):
    COMPLETED = "completed"
    ERROR = "error"
    ARTIFACT_UNAVAILABLE = "artifact_unavailable"


class ExternalAnnotationTaskState(str, Enum):
    PREPARED = "prepared"
    SUBJECT_PREPARED = "subject_prepared"
    SUBJECT_READY = "subject_ready"
    QUEUED = "queued"
    IMPORTED = "imported"
    CONFLICT = "conflict"


class AgentEvaluationContentProfile(str, Enum):
    """Fixed disclosure profiles; profiles expand only through a new version."""

    HUMAN_CALIBRATION = "human_calibration_v1"
    LANGFUSE_HUMAN_CALIBRATION = "langfuse_human_calibration_v1"
    SEMANTIC_JUDGE_SHADOW = "semantic_judge_shadow_v1"


@dataclass(frozen=True, slots=True)
class AgentEvaluationCase:
    case_id: str
    case_kind: AgentEvaluationCaseKind
    source_id: str
    doc_id: str
    source_unit_id: str
    manifest: Mapping[str, object]
    manifest_hash: str
    promotion_policy_version: str
    created_by: str
    created_at: str
    source_runtime_event_id: str | None = None
    supersedes_case_id: str | None = None
    schema_version: str = OFFLINE_EVALUATION_SCHEMA_VERSION


@dataclass(frozen=True, slots=True)
class AgentEvaluationContentPolicy:
    """One immutable approval to disclose protected evaluation content."""

    content_policy_id: str
    source_id: str
    profile: AgentEvaluationContentProfile
    policy_version: str
    approved_by: str
    approved_at: str
    recipient_provider: str | None = None
    recipient_model: str | None = None
    recipient_queue_id: str | None = None
    schema_version: str = OFFLINE_CONTENT_POLICY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        recipients = (
            self.recipient_provider,
            self.recipient_model,
            self.recipient_queue_id,
        )
        if self.profile is AgentEvaluationContentProfile.SEMANTIC_JUDGE_SHADOW:
            if (
                self.recipient_provider is None
                or not self.recipient_provider.strip()
                or self.recipient_model is None
                or not self.recipient_model.strip()
                or self.recipient_queue_id is not None
            ):
                raise ValueError("semantic judge policy requires provider and model recipients")
        elif self.profile is AgentEvaluationContentProfile.LANGFUSE_HUMAN_CALIBRATION:
            if (
                self.recipient_provider != "langfuse"
                or self.recipient_model is not None
                or self.recipient_queue_id is None
                or not self.recipient_queue_id.strip()
            ):
                raise ValueError(
                    "Langfuse calibration policy requires its provider and queue recipient"
                )
        elif any(value is not None for value in recipients):
            raise ValueError("human calibration policy cannot name a model recipient")


@dataclass(frozen=True, slots=True)
class AgentEvaluationCandidate:
    """One immutable candidate output awaiting human calibration."""

    candidate_id: str
    case_id: str
    output: Mapping[str, object]
    output_hash: str
    provenance: Mapping[str, object]
    provenance_hash: str
    created_by: str
    created_at: str
    schema_version: str = OFFLINE_EVALUATION_SCHEMA_VERSION


@dataclass(frozen=True, slots=True)
class ExternalAnnotationTask:
    """Content-free durable bridge to one external human-review task."""

    task_id: str
    result_id: str | None
    content_policy_id: str
    criterion: str
    rubric_version: str
    reviewer_id: str
    provider: str
    provider_project_ref: str
    provider_reviewer_id: str
    queue_id: str
    score_config_id: str
    score_config_fingerprint: str
    trace_id: str
    protected_payload_hash: str
    state: ExternalAnnotationTaskState
    created_at: str
    updated_at: str
    observation_id: str | None = None
    queue_item_id: str | None = None
    lease_owner: str | None = None
    lease_token: str | None = None
    lease_expires_at: str | None = None
    error_code: str | None = None
    provider_score_id: str | None = None
    provider_score_updated_at: str | None = None
    provider_score_fingerprint: str | None = None
    assessment_id: str | None = None
    candidate_id: str | None = None
    schema_version: str = "2"

    def __post_init__(self) -> None:
        for name in (
            "task_id",
            "content_policy_id",
            "criterion",
            "rubric_version",
            "reviewer_id",
            "provider",
            "provider_project_ref",
            "provider_reviewer_id",
            "queue_id",
            "score_config_id",
        ):
            _required(name, str(getattr(self, name)))
        if (self.result_id is None) == (self.candidate_id is None):
            raise ValueError(
                "external annotation task requires exactly one result or candidate target"
            )
        if self.result_id is not None:
            _required("result_id", self.result_id)
        if self.candidate_id is not None:
            _required("candidate_id", self.candidate_id)
        _require_hex_digest("score_config_fingerprint", self.score_config_fingerprint)
        _require_hex_digest("protected_payload_hash", self.protected_payload_hash)
        if len(self.trace_id) != 32 or any(
            char not in "0123456789abcdef" for char in self.trace_id
        ):
            raise ValueError("trace_id must be 32 lowercase hexadecimal characters")
        lease = (self.lease_owner, self.lease_token, self.lease_expires_at)
        if any(value is None for value in lease) and any(value is not None for value in lease):
            raise ValueError("external annotation lease fields must be set together")
        if self.state is ExternalAnnotationTaskState.PREPARED:
            if self.observation_id is not None or self.queue_item_id is not None:
                raise ValueError("prepared annotation task cannot have provider objects")
        elif self.observation_id is None:
            raise ValueError("delivered annotation task requires an observation")
        if self.state in {
            ExternalAnnotationTaskState.QUEUED,
            ExternalAnnotationTaskState.IMPORTED,
        } and self.queue_item_id is None:
            raise ValueError("queued annotation task requires a queue item")
        if self.state is ExternalAnnotationTaskState.IMPORTED:
            if any(
                value is None
                for value in (
                    self.provider_score_id,
                    self.provider_score_updated_at,
                    self.provider_score_fingerprint,
                    self.assessment_id,
                )
            ):
                raise ValueError("imported annotation task requires score provenance")
            if any(value is not None for value in lease):
                raise ValueError("imported annotation task cannot remain leased")
            _require_hex_digest(
                "provider_score_fingerprint",
                str(self.provider_score_fingerprint),
            )
        if self.state is ExternalAnnotationTaskState.CONFLICT:
            if self.error_code is None or any(value is not None for value in lease):
                raise ValueError("conflicted annotation task requires an error and no lease")


def external_annotation_task_identity(
    task: ExternalAnnotationTask,
) -> tuple[object, ...]:
    """Return the immutable identity shared by every storage adapter."""

    return (
        task.task_id,
        task.result_id,
        task.candidate_id,
        task.content_policy_id,
        task.criterion,
        task.rubric_version,
        task.reviewer_id,
        task.provider,
        task.provider_project_ref,
        task.provider_reviewer_id,
        task.queue_id,
        task.score_config_id,
        task.score_config_fingerprint,
        task.trace_id,
        task.protected_payload_hash,
    )


def validate_external_annotation_task_transition(
    current: ExternalAnnotationTaskState,
    target: ExternalAnnotationTaskState,
) -> None:
    """Enforce the provider-neutral delivery state machine."""

    allowed = {
        ExternalAnnotationTaskState.PREPARED: {
            ExternalAnnotationTaskState.SUBJECT_PREPARED,
        },
        ExternalAnnotationTaskState.SUBJECT_PREPARED: {
            ExternalAnnotationTaskState.SUBJECT_READY,
        },
        ExternalAnnotationTaskState.SUBJECT_READY: {
            ExternalAnnotationTaskState.QUEUED,
            ExternalAnnotationTaskState.CONFLICT,
        },
        ExternalAnnotationTaskState.QUEUED: {
            ExternalAnnotationTaskState.IMPORTED,
        },
        ExternalAnnotationTaskState.IMPORTED: set(),
        ExternalAnnotationTaskState.CONFLICT: set(),
    }
    if target is not current and target not in allowed[current]:
        raise ValueError(
            f"invalid external annotation transition: {current.value} -> {target.value}"
        )


@dataclass(frozen=True, slots=True)
class AcceptedGroundTruthRevision:
    ground_truth_revision_id: str
    case_id: str
    rubric: Mapping[str, object]
    rubric_hash: str
    accepted_by: str
    accepted_at: str
    supporting_assessment_ids: tuple[str, ...] = ()
    acceptance_policy_version: str | None = None
    adjudication_note: str | None = None
    schema_version: str = ACCEPTED_GROUND_TRUTH_SCHEMA_VERSION


@dataclass(frozen=True, slots=True)
class AgentEvaluationCohortItem:
    case_id: str
    ground_truth_revision_id: str
    population: AgentEvaluationPopulation
    role: AgentEvaluationRole
    group_key: str
    weight: float = 1.0

    def __post_init__(self) -> None:
        if not self.group_key:
            raise ValueError("cohort item requires group_key")
        if self.weight <= 0:
            raise ValueError("cohort item weight must be positive")


@dataclass(frozen=True, slots=True)
class AgentEvaluationCohort:
    cohort_id: str
    items: tuple[AgentEvaluationCohortItem, ...]
    selection_policy_version: str
    manifest_hash: str
    created_by: str
    created_at: str
    schema_version: str = OFFLINE_EVALUATION_SCHEMA_VERSION


@dataclass(frozen=True, slots=True)
class AgentEvaluationRun:
    run_id: str
    cohort_id: str
    candidate_manifest: Mapping[str, object]
    candidate_manifest_hash: str
    evaluator_suite: str
    evaluator_version: str
    replicate_count: int
    status: AgentEvaluationRunStatus
    created_by: str
    created_at: str
    completed_at: str | None = None
    baseline_run_id: str | None = None
    semantic_judge_manifest: Mapping[str, object] | None = None
    expectation_judge_manifest: Mapping[str, object] | None = None
    schema_version: str = OFFLINE_EVALUATION_SCHEMA_VERSION


@dataclass(frozen=True, slots=True)
class AgentEvaluationRunExecution:
    """Durable worker ownership metadata for one Agent Evaluation Run."""

    run_id: str
    state: AgentEvaluationExecutionState
    created_at: str
    updated_at: str
    worker_id: str | None = None
    lease_token: str | None = None
    lease_expires_at: str | None = None
    attempt_count: int = 0
    schema_version: str = OFFLINE_EVALUATION_SCHEMA_VERSION


@dataclass(frozen=True, slots=True)
class AgentEvaluationResult:
    result_id: str
    run_id: str
    case_id: str
    ground_truth_revision_id: str
    replicate_ordinal: int
    candidate_output_key: str
    status: AgentEvaluationResultStatus
    output: Mapping[str, object] | None
    output_hash: str | None
    duration_ms: int
    created_at: str
    error_code: str | None = None
    reused_from_result_id: str | None = None
    schema_version: str = OFFLINE_EVALUATION_SCHEMA_VERSION


def agent_evaluation_cohort_item_to_payload(item: AgentEvaluationCohortItem) -> dict[str, object]:
    return {
        "case_id": item.case_id,
        "ground_truth_revision_id": item.ground_truth_revision_id,
        "population": item.population.value,
        "role": item.role.value,
        "group_key": item.group_key,
        "weight": item.weight,
    }


def agent_evaluation_case_to_payload(case: AgentEvaluationCase) -> dict[str, object]:
    return {
        "case_id": case.case_id,
        "case_kind": case.case_kind.value,
        "source_id": case.source_id,
        "doc_id": case.doc_id,
        "source_unit_id": case.source_unit_id,
        "manifest": dict(case.manifest),
        "manifest_hash": case.manifest_hash,
        "promotion_policy_version": case.promotion_policy_version,
        "created_by": case.created_by,
        "created_at": case.created_at,
        "source_runtime_event_id": case.source_runtime_event_id,
        "supersedes_case_id": case.supersedes_case_id,
        "schema_version": case.schema_version,
    }


def agent_evaluation_case_from_payload(payload: Mapping[str, object]) -> AgentEvaluationCase:
    return AgentEvaluationCase(
        case_id=str(payload["case_id"]),
        case_kind=AgentEvaluationCaseKind(str(payload["case_kind"])),
        source_id=str(payload["source_id"]),
        doc_id=str(payload["doc_id"]),
        source_unit_id=str(payload["source_unit_id"]),
        manifest=_mapping(payload, "manifest"),
        manifest_hash=str(payload["manifest_hash"]),
        promotion_policy_version=str(payload["promotion_policy_version"]),
        created_by=str(payload["created_by"]),
        created_at=str(payload["created_at"]),
        source_runtime_event_id=_optional_str(payload.get("source_runtime_event_id")),
        supersedes_case_id=_optional_str(payload.get("supersedes_case_id")),
        schema_version=str(payload.get("schema_version") or OFFLINE_EVALUATION_SCHEMA_VERSION),
    )


def agent_evaluation_content_policy_to_payload(
    policy: AgentEvaluationContentPolicy,
) -> dict[str, object]:
    return {
        "content_policy_id": policy.content_policy_id,
        "source_id": policy.source_id,
        "profile": policy.profile.value,
        "policy_version": policy.policy_version,
        "approved_by": policy.approved_by,
        "approved_at": policy.approved_at,
        "recipient_provider": policy.recipient_provider,
        "recipient_model": policy.recipient_model,
        "recipient_queue_id": policy.recipient_queue_id,
        "schema_version": policy.schema_version,
    }


def agent_evaluation_content_policy_from_payload(
    payload: Mapping[str, object],
) -> AgentEvaluationContentPolicy:
    return AgentEvaluationContentPolicy(
        content_policy_id=str(payload["content_policy_id"]),
        source_id=str(payload["source_id"]),
        profile=AgentEvaluationContentProfile(str(payload["profile"])),
        policy_version=str(payload["policy_version"]),
        approved_by=str(payload["approved_by"]),
        approved_at=str(payload["approved_at"]),
        recipient_provider=_optional_str(payload.get("recipient_provider")),
        recipient_model=_optional_str(payload.get("recipient_model")),
        recipient_queue_id=_optional_str(payload.get("recipient_queue_id")),
        schema_version=str(
            payload.get("schema_version") or OFFLINE_CONTENT_POLICY_SCHEMA_VERSION
        ),
    )


def agent_evaluation_candidate_to_payload(
    candidate: AgentEvaluationCandidate,
) -> dict[str, object]:
    return {name: getattr(candidate, name) for name in candidate.__dataclass_fields__}


def agent_evaluation_candidate_from_payload(
    payload: Mapping[str, object],
) -> AgentEvaluationCandidate:
    return AgentEvaluationCandidate(
        candidate_id=str(payload["candidate_id"]),
        case_id=str(payload["case_id"]),
        output=_canonical_mapping(_mapping(payload, "output")),
        output_hash=str(payload["output_hash"]),
        provenance=_canonical_mapping(_mapping(payload, "provenance")),
        provenance_hash=str(payload["provenance_hash"]),
        created_by=str(payload["created_by"]),
        created_at=str(payload["created_at"]),
        schema_version=str(
            payload.get("schema_version") or OFFLINE_EVALUATION_SCHEMA_VERSION
        ),
    )


def external_annotation_task_to_payload(
    task: ExternalAnnotationTask,
) -> dict[str, object]:
    payload = {name: getattr(task, name) for name in task.__dataclass_fields__}
    payload["state"] = task.state.value
    return payload


def external_annotation_task_from_payload(
    payload: Mapping[str, object],
) -> ExternalAnnotationTask:
    return ExternalAnnotationTask(
        task_id=str(payload["task_id"]),
        result_id=_optional_str(payload.get("result_id")),
        content_policy_id=str(payload["content_policy_id"]),
        criterion=str(payload["criterion"]),
        rubric_version=str(payload["rubric_version"]),
        reviewer_id=str(payload["reviewer_id"]),
        provider=str(payload["provider"]),
        provider_project_ref=str(payload["provider_project_ref"]),
        provider_reviewer_id=str(payload["provider_reviewer_id"]),
        queue_id=str(payload["queue_id"]),
        score_config_id=str(payload["score_config_id"]),
        score_config_fingerprint=str(payload["score_config_fingerprint"]),
        trace_id=str(payload["trace_id"]),
        protected_payload_hash=str(payload["protected_payload_hash"]),
        state=ExternalAnnotationTaskState(str(payload["state"])),
        created_at=str(payload["created_at"]),
        updated_at=str(payload["updated_at"]),
        observation_id=_optional_str(payload.get("observation_id")),
        queue_item_id=_optional_str(payload.get("queue_item_id")),
        lease_owner=_optional_str(payload.get("lease_owner")),
        lease_token=_optional_str(payload.get("lease_token")),
        lease_expires_at=_optional_str(payload.get("lease_expires_at")),
        error_code=_optional_str(payload.get("error_code")),
        provider_score_id=_optional_str(payload.get("provider_score_id")),
        provider_score_updated_at=_optional_str(
            payload.get("provider_score_updated_at")
        ),
        provider_score_fingerprint=_optional_str(
            payload.get("provider_score_fingerprint")
        ),
        assessment_id=_optional_str(payload.get("assessment_id")),
        candidate_id=_optional_str(payload.get("candidate_id")),
        schema_version=str(payload.get("schema_version") or "1"),
    )


def accepted_ground_truth_to_payload(
    revision: AcceptedGroundTruthRevision,
) -> dict[str, object]:
    return {
        "ground_truth_revision_id": revision.ground_truth_revision_id,
        "case_id": revision.case_id,
        "rubric": dict(revision.rubric),
        "rubric_hash": revision.rubric_hash,
        "accepted_by": revision.accepted_by,
        "accepted_at": revision.accepted_at,
        "supporting_assessment_ids": list(revision.supporting_assessment_ids),
        "acceptance_policy_version": revision.acceptance_policy_version,
        "adjudication_note": revision.adjudication_note,
        "schema_version": revision.schema_version,
    }


def accepted_ground_truth_from_payload(
    payload: Mapping[str, object],
) -> AcceptedGroundTruthRevision:
    return AcceptedGroundTruthRevision(
        ground_truth_revision_id=str(payload["ground_truth_revision_id"]),
        case_id=str(payload["case_id"]),
        rubric=_mapping(payload, "rubric"),
        rubric_hash=str(payload["rubric_hash"]),
        accepted_by=str(payload["accepted_by"]),
        accepted_at=str(payload["accepted_at"]),
        supporting_assessment_ids=tuple(
            str(value) for value in payload.get("supporting_assessment_ids", [])
        ),
        acceptance_policy_version=_optional_str(payload.get("acceptance_policy_version")),
        adjudication_note=_optional_str(payload.get("adjudication_note")),
        schema_version=str(payload.get("schema_version") or OFFLINE_EVALUATION_SCHEMA_VERSION),
    )


def agent_evaluation_cohort_to_payload(
    cohort: AgentEvaluationCohort,
) -> dict[str, object]:
    return {
        "cohort_id": cohort.cohort_id,
        "items": [agent_evaluation_cohort_item_to_payload(item) for item in cohort.items],
        "selection_policy_version": cohort.selection_policy_version,
        "manifest_hash": cohort.manifest_hash,
        "created_by": cohort.created_by,
        "created_at": cohort.created_at,
        "schema_version": cohort.schema_version,
    }


def agent_evaluation_cohort_from_payload(
    payload: Mapping[str, object],
) -> AgentEvaluationCohort:
    return AgentEvaluationCohort(
        cohort_id=str(payload["cohort_id"]),
        items=tuple(
            AgentEvaluationCohortItem(
                case_id=str(item["case_id"]),
                ground_truth_revision_id=str(item["ground_truth_revision_id"]),
                population=AgentEvaluationPopulation(str(item["population"])),
                role=AgentEvaluationRole(str(item["role"])),
                group_key=str(item["group_key"]),
                weight=float(item.get("weight") or 1.0),
            )
            for item in _mapping_list(payload, "items")
        ),
        selection_policy_version=str(payload["selection_policy_version"]),
        manifest_hash=str(payload["manifest_hash"]),
        created_by=str(payload["created_by"]),
        created_at=str(payload["created_at"]),
        schema_version=str(payload.get("schema_version") or OFFLINE_EVALUATION_SCHEMA_VERSION),
    )


def agent_evaluation_run_to_payload(run: AgentEvaluationRun) -> dict[str, object]:
    return {
        "run_id": run.run_id,
        "cohort_id": run.cohort_id,
        "candidate_manifest": dict(run.candidate_manifest),
        "candidate_manifest_hash": run.candidate_manifest_hash,
        "evaluator_suite": run.evaluator_suite,
        "evaluator_version": run.evaluator_version,
        "replicate_count": run.replicate_count,
        "status": run.status.value,
        "created_by": run.created_by,
        "created_at": run.created_at,
        "completed_at": run.completed_at,
        "baseline_run_id": run.baseline_run_id,
        "semantic_judge_manifest": (
            dict(run.semantic_judge_manifest)
            if run.semantic_judge_manifest is not None
            else None
        ),
        "expectation_judge_manifest": (
            dict(run.expectation_judge_manifest)
            if run.expectation_judge_manifest is not None
            else None
        ),
        "schema_version": run.schema_version,
    }


def agent_evaluation_run_from_payload(payload: Mapping[str, object]) -> AgentEvaluationRun:
    return AgentEvaluationRun(
        run_id=str(payload["run_id"]),
        cohort_id=str(payload["cohort_id"]),
        candidate_manifest=_mapping(payload, "candidate_manifest"),
        candidate_manifest_hash=str(payload["candidate_manifest_hash"]),
        evaluator_suite=str(payload["evaluator_suite"]),
        evaluator_version=str(payload["evaluator_version"]),
        replicate_count=int(payload["replicate_count"]),
        status=AgentEvaluationRunStatus(str(payload["status"])),
        created_by=str(payload["created_by"]),
        created_at=str(payload["created_at"]),
        completed_at=_optional_str(payload.get("completed_at")),
        baseline_run_id=_optional_str(payload.get("baseline_run_id")),
        semantic_judge_manifest=(
            _mapping(payload, "semantic_judge_manifest")
            if payload.get("semantic_judge_manifest") is not None
            else None
        ),
        expectation_judge_manifest=(
            _mapping(payload, "expectation_judge_manifest")
            if payload.get("expectation_judge_manifest") is not None
            else None
        ),
        schema_version=str(payload.get("schema_version") or OFFLINE_EVALUATION_SCHEMA_VERSION),
    )


def agent_evaluation_run_execution_to_payload(
    execution: AgentEvaluationRunExecution,
) -> dict[str, object]:
    return {
        "run_id": execution.run_id,
        "state": execution.state.value,
        "created_at": execution.created_at,
        "updated_at": execution.updated_at,
        "worker_id": execution.worker_id,
        "lease_token": execution.lease_token,
        "lease_expires_at": execution.lease_expires_at,
        "attempt_count": execution.attempt_count,
        "schema_version": execution.schema_version,
    }


def agent_evaluation_run_execution_from_payload(
    payload: Mapping[str, object],
) -> AgentEvaluationRunExecution:
    return AgentEvaluationRunExecution(
        run_id=str(payload["run_id"]),
        state=AgentEvaluationExecutionState(str(payload["state"])),
        created_at=str(payload["created_at"]),
        updated_at=str(payload["updated_at"]),
        worker_id=_optional_str(payload.get("worker_id")),
        lease_token=_optional_str(payload.get("lease_token")),
        lease_expires_at=_optional_str(payload.get("lease_expires_at")),
        attempt_count=int(payload.get("attempt_count") or 0),
        schema_version=str(payload.get("schema_version") or OFFLINE_EVALUATION_SCHEMA_VERSION),
    )


def agent_evaluation_result_to_payload(
    result: AgentEvaluationResult,
) -> dict[str, object]:
    return {
        "result_id": result.result_id,
        "run_id": result.run_id,
        "case_id": result.case_id,
        "ground_truth_revision_id": result.ground_truth_revision_id,
        "replicate_ordinal": result.replicate_ordinal,
        "candidate_output_key": result.candidate_output_key,
        "status": result.status.value,
        "output": dict(result.output) if result.output is not None else None,
        "output_hash": result.output_hash,
        "duration_ms": result.duration_ms,
        "created_at": result.created_at,
        "error_code": result.error_code,
        "reused_from_result_id": result.reused_from_result_id,
        "schema_version": result.schema_version,
    }


def agent_evaluation_result_from_payload(
    payload: Mapping[str, object],
) -> AgentEvaluationResult:
    output = payload.get("output")
    if output is not None and not isinstance(output, Mapping):
        raise ValueError("evaluation result output must be an object")
    return AgentEvaluationResult(
        result_id=str(payload["result_id"]),
        run_id=str(payload["run_id"]),
        case_id=str(payload["case_id"]),
        ground_truth_revision_id=str(payload["ground_truth_revision_id"]),
        replicate_ordinal=int(payload["replicate_ordinal"]),
        candidate_output_key=str(payload["candidate_output_key"]),
        status=AgentEvaluationResultStatus(str(payload["status"])),
        output=output,
        output_hash=_optional_str(payload.get("output_hash")),
        duration_ms=int(payload["duration_ms"]),
        created_at=str(payload["created_at"]),
        error_code=_optional_str(payload.get("error_code")),
        reused_from_result_id=_optional_str(payload.get("reused_from_result_id")),
        schema_version=str(payload.get("schema_version") or OFFLINE_EVALUATION_SCHEMA_VERSION),
    )


def _mapping(payload: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = payload.get(key)
    if not isinstance(value, Mapping):
        raise ValueError(f"{key} must be an object")
    return value


def _mapping_list(payload: Mapping[str, object], key: str) -> list[Mapping[str, object]]:
    value = payload.get(key)
    if not isinstance(value, list) or not all(isinstance(item, Mapping) for item in value):
        raise ValueError(f"{key} must be a list of objects")
    return list(value)


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _required(name: str, value: str) -> str:
    if not value:
        raise ValueError(f"{name} is required")
    return value


def _require_hex_digest(name: str, value: str) -> None:
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest")


def _canonical_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    return json.loads(_canonical_json(value))


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
