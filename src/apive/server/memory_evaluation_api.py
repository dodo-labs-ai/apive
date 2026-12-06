"""The admin API routes of the offline agent evaluation, a part of the Memory module.

Every offline evaluation case replays Memory derivation, so its routes come
with the Memory module's routers (OSS ADR 0062). The online overview of the
runtime events and assessments every agent publishes stays with the core.
"""

from __future__ import annotations

import logging
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from apive.config import AppConfig
from apive.server.admin_api import (
    CrossSourceReviewLabelsRequest,
    _require_maintenance_operator,
    _require_source_management,
    get_config,
    get_db,
)
from apive.server.extensions import AdminRouterDeps
from apive.server.principal import resolve_request_principal
from apive.storage.database import Database
from apive.storage.memory_records.memory_relation import MemoryRelationLabel

logger = logging.getLogger(__name__)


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


def build_memory_evaluation_router(deps: AdminRouterDeps) -> APIRouter:
    """The offline agent evaluation routes, bound to one admin app's dependencies."""

    del deps
    evaluation_router = APIRouter(prefix="/api/v1/agent-evaluations", tags=["agent-evaluations"])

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

        from apive.evals.offline_evaluation import OfflineAgentEvaluation
        from apive.storage.memory_records.evaluation import agent_evaluation_content_policy_to_payload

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

        from apive.storage.memory_records.evaluation import external_annotation_task_to_payload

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

        from apive.storage.memory_records.evaluation import external_annotation_task_to_payload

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

        from apive.storage.memory_records.evaluation import external_annotation_task_to_payload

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

        from apive.evals.offline_evaluation import OfflineAgentEvaluation
        from apive.storage.memory_records.evaluation import AgentEvaluationPopulation, AgentEvaluationRole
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

        from apive.evals.offline_evaluation import OfflineAgentEvaluation
        from apive.storage.memory_records.evaluation import AgentEvaluationPopulation, AgentEvaluationRole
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

        from apive.evals.offline_evaluation import OfflineAgentEvaluation
        from apive.storage.memory_records.evaluation import AgentEvaluationPopulation, AgentEvaluationRole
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

        from apive.evals.offline_evaluation import OfflineAgentEvaluation, SemanticJudgeSpec
        from apive.storage.memory_records.evaluation import (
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

    return evaluation_router
