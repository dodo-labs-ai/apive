"""Agent runtime events, the offline agent evaluation and agent assessments."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import Mapping

from apive.evals.agent_evaluation import (
    AgentAssessment,
    AgentAssessmentQuery,
    AgentRuntimeEvent,
    AgentRuntimeEventQuery,
)
from apive.storage.memory_records.evaluation import (
    AcceptedGroundTruthRevision,
    AgentEvaluationCandidate,
    AgentEvaluationCase,
    AgentEvaluationCohort,
    AgentEvaluationContentPolicy,
    AgentEvaluationExecutionState,
    AgentEvaluationResult,
    AgentEvaluationRun,
    AgentEvaluationRunExecution,
    AgentEvaluationRunStatus,
    ExternalAnnotationTask,
    ExternalAnnotationTaskState,
    accepted_ground_truth_from_payload,
    accepted_ground_truth_to_payload,
    agent_evaluation_candidate_from_payload,
    agent_evaluation_candidate_to_payload,
    agent_evaluation_case_from_payload,
    agent_evaluation_case_to_payload,
    agent_evaluation_cohort_from_payload,
    agent_evaluation_cohort_to_payload,
    agent_evaluation_content_policy_from_payload,
    agent_evaluation_content_policy_to_payload,
    agent_evaluation_result_from_payload,
    agent_evaluation_result_to_payload,
    agent_evaluation_run_execution_from_payload,
    agent_evaluation_run_execution_to_payload,
    agent_evaluation_run_from_payload,
    agent_evaluation_run_to_payload,
    external_annotation_task_from_payload,
    external_annotation_task_identity,
    external_annotation_task_to_payload,
    validate_external_annotation_task_transition,
)


from apive.storage.database.rows import (
    _canonical_json,
    _utc_iso,
)

logger = logging.getLogger(__name__)



class EvaluationMixin:
    """The ``Database`` methods of: agent runtime events, the offline agent evaluation and agent assessments."""


    async def record_agent_runtime_events(
        self,
        events: tuple[AgentRuntimeEvent, ...],
    ) -> None:
        """Append content-free events; deterministic IDs make replay idempotent."""

        if not events:
            return
        async with self._write_lock:
            try:
                await self._insert_agent_runtime_events_unlocked(events)
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def _insert_agent_runtime_events_unlocked(
        self,
        events: tuple[AgentRuntimeEvent, ...],
    ) -> None:
        if not events:
            return
        statement = (
            """INSERT INTO agent_runtime_events (
                    event_id, schema_version, operation_id, execution_id,
                    contract_version, payload_hash, operation_input_hash,
                    execution_owner_id, event_name, outcome, reason_code,
                    occurred_at, deployment_revision, source_id, source_type,
                    doc_id, source_unit_id, base_unit_revision_id, target_unit_revision_id,
                    projection_run_id, derivation_id, batch_id, batch_attempt,
                    extraction_contract_version, operation, provider, model, prompt_hash,
                    candidate_hash, observation_id, observation_revision_id,
                    range_start, range_end, block_hash, quote_hash, quote_chars,
                    localization_mode, attempt_count, duration_ms, recovered,
                    incumbent_count, relation_pair_count, mutation_count,
                    review_count, model_call_count, retry_count, fallback_count,
                    attempt_index, structured_mode, schema_transport,
                    requested_max_tokens, terminal_category, error_code,
                    finish_reason, stop_reason, provider_request_id,
                    prompt_tokens, completion_tokens, total_tokens,
                    response_chars, response_hash, validation_location,
                    validation_rule, json_error_line, json_error_column,
                    candidate_count, rejected_count, occurrence_count,
                    trace_id, span_id, trace_flags
                ) VALUES ("""
            + ", ".join("?" for _ in range(71))
            + ") ON CONFLICT(event_id) DO NOTHING"
        )
        for event in events:
            cursor = await self.db.execute(
                statement,
                (
                        event.event_id,
                        event.schema_version,
                        event.operation_id,
                        event.execution_id,
                        event.contract_version,
                        event.payload_hash,
                        event.operation_input_hash,
                        event.execution_owner_id,
                        event.event_name,
                        event.outcome,
                        event.reason_code,
                        _utc_iso(event.occurred_at),
                        event.deployment_revision,
                        event.source_id,
                        event.source_type,
                        event.doc_id,
                        event.source_unit_id,
                        event.base_unit_revision_id,
                        event.target_unit_revision_id,
                        event.projection_run_id,
                        event.derivation_id,
                        event.batch_id,
                        event.batch_attempt,
                        event.extraction_contract_version,
                        event.operation,
                        event.provider,
                        event.model,
                        event.prompt_hash,
                        event.candidate_hash,
                        event.observation_id,
                        event.observation_revision_id,
                        event.range_start,
                        event.range_end,
                        event.block_hash,
                        event.quote_hash,
                        event.quote_chars,
                        event.localization_mode,
                        event.attempt_count,
                        event.duration_ms,
                        int(event.recovered) if event.recovered is not None else None,
                        event.incumbent_count,
                        event.relation_pair_count,
                        event.mutation_count,
                        event.review_count,
                        event.model_call_count,
                        event.retry_count,
                        event.fallback_count,
                        event.attempt_index,
                        event.structured_mode,
                        event.schema_transport,
                        event.requested_max_tokens,
                        event.terminal_category,
                        event.error_code,
                        event.finish_reason,
                        event.stop_reason,
                        event.provider_request_id,
                        event.prompt_tokens,
                        event.completion_tokens,
                        event.total_tokens,
                        event.response_chars,
                        event.response_hash,
                        event.validation_location,
                        event.validation_rule,
                        event.json_error_line,
                        event.json_error_column,
                        event.candidate_count,
                        event.rejected_count,
                        event.occurrence_count,
                        event.trace_id,
                        event.span_id,
                        event.trace_flags,
                ),
            )
            if cursor.rowcount:
                continue
            existing = await self.db.execute(
                "SELECT payload_hash FROM agent_runtime_events WHERE event_id = ?",
                (event.event_id,),
            )
            row = await existing.fetchone()
            stored_hash = row["payload_hash"] if row is not None else None
            if stored_hash != event.payload_hash:
                raise ValueError(
                    "conflicting agent runtime event payload "
                    f"event_id={event.event_id}"
                )

    async def list_agent_runtime_events(
        self,
        query: AgentRuntimeEventQuery,
    ) -> list[AgentRuntimeEvent]:
        """Return one deterministic, bounded online evaluation cohort."""

        clauses = ["E.occurred_at >= ?", "E.occurred_at < ?"]
        params: list[object] = [
            _utc_iso(query.occurred_from),
            _utc_iso(query.occurred_to),
        ]
        clauses.append(
            "((S.access_state = 'active' AND (S.access_policy = 'workspace' OR "
            "(? = 1 AND S.access_policy = 'private' AND S.owner_user_id = ?))) OR "
            "(S.access_state = 'changing' AND ? = 1 AND S.owner_user_id = ?))"
        )
        params.extend(
            (
                int(query.include_private),
                query.requesting_user_id,
                int(query.include_private),
                query.requesting_user_id,
            )
        )
        for column, value in (
            ("event_id", query.event_id),
            ("operation_id", query.operation_id),
            ("execution_id", query.execution_id),
            ("source_id", query.source_id),
            ("source_type", query.source_type),
            ("event_name", query.event_name),
            ("outcome", query.outcome),
            ("reason_code", query.reason_code),
            ("trace_id", query.trace_id),
            ("model", query.model),
            ("provider", query.provider),
            ("deployment_revision", query.deployment_revision),
            ("extraction_contract_version", query.extraction_contract_version),
            ("contract_version", query.contract_version),
        ):
            if value is not None:
                clauses.append(f"E.{column} = ?")
                params.append(value)
        params.extend((query.limit, query.offset))
        sql = (
            "SELECT E.* FROM agent_runtime_events E "
            "JOIN sources S ON S.id = E.source_id WHERE "
            + " AND ".join(clauses)
            + " ORDER BY occurred_at "
            + ("DESC, event_id DESC" if query.newest_first else "ASC, event_id ASC")
            + " LIMIT ? OFFSET ?"
        )
        rows = await self.db.execute_fetchall(sql, tuple(params))
        return [self._row_to_agent_runtime_event(row) for row in rows]

    async def purge_agent_runtime_events(
        self,
        *,
        occurred_before: datetime,
        limit: int,
    ) -> int:
        """Delete one deterministic retention batch before an exclusive cutoff."""

        if occurred_before.tzinfo is None or occurred_before.utcoffset() is None:
            raise ValueError("agent runtime retention cutoff requires a timezone")
        if not 1 <= limit <= 10_000:
            raise ValueError("agent runtime retention limit must be between 1 and 10000")
        cutoff = occurred_before.astimezone(timezone.utc).isoformat()
        async with self._write_lock:
            try:
                rows = await self.db.execute_fetchall(
                    """SELECT event_id FROM agent_runtime_events
                       WHERE occurred_at < ?
                       ORDER BY occurred_at, event_id
                       LIMIT ?""",
                    (cutoff, limit),
                )
                event_ids = tuple(str(row["event_id"]) for row in rows)
                if event_ids:
                    placeholders = ",".join("?" for _ in event_ids)
                    await self.db.execute(
                        f"DELETE FROM agent_runtime_events WHERE event_id IN ({placeholders})",
                        event_ids,
                    )
                await self.db.commit()
                return len(event_ids)
            except Exception:
                await self.db.rollback()
                raise

    @staticmethod
    def _row_to_agent_runtime_event(row: Mapping[str, object]) -> AgentRuntimeEvent:
        return AgentRuntimeEvent(
            event_id=str(row["event_id"]),
            schema_version=str(row["schema_version"]),
            operation_id=row["operation_id"],  # type: ignore[arg-type]
            execution_id=row["execution_id"],  # type: ignore[arg-type]
            contract_version=row["contract_version"],  # type: ignore[arg-type]
            payload_hash=row["payload_hash"],  # type: ignore[arg-type]
            operation_input_hash=row["operation_input_hash"],  # type: ignore[arg-type]
            execution_owner_id=row["execution_owner_id"],  # type: ignore[arg-type]
            event_name=str(row["event_name"]),
            outcome=str(row["outcome"]),  # type: ignore[arg-type]
            reason_code=str(row["reason_code"]),
            occurred_at=datetime.fromisoformat(str(row["occurred_at"]).replace("Z", "+00:00")),
            deployment_revision=row["deployment_revision"],  # type: ignore[arg-type]
            source_id=str(row["source_id"]),
            source_type=str(row["source_type"]),
            doc_id=str(row["doc_id"]),
            source_unit_id=str(row["source_unit_id"]),
            base_unit_revision_id=row["base_unit_revision_id"],  # type: ignore[arg-type]
            target_unit_revision_id=str(row["target_unit_revision_id"]),
            projection_run_id=str(row["projection_run_id"]),
            derivation_id=row["derivation_id"],  # type: ignore[arg-type]
            batch_id=row["batch_id"],  # type: ignore[arg-type]
            batch_attempt=row["batch_attempt"],  # type: ignore[arg-type]
            extraction_contract_version=row["extraction_contract_version"],  # type: ignore[arg-type]
            operation=row["operation"],  # type: ignore[arg-type]
            provider=row["provider"],  # type: ignore[arg-type]
            model=row["model"],  # type: ignore[arg-type]
            prompt_hash=row["prompt_hash"],  # type: ignore[arg-type]
            candidate_hash=row["candidate_hash"],  # type: ignore[arg-type]
            observation_id=row["observation_id"],  # type: ignore[arg-type]
            observation_revision_id=row["observation_revision_id"],  # type: ignore[arg-type]
            range_start=row["range_start"],  # type: ignore[arg-type]
            range_end=row["range_end"],  # type: ignore[arg-type]
            block_hash=row["block_hash"],  # type: ignore[arg-type]
            quote_hash=row["quote_hash"],  # type: ignore[arg-type]
            quote_chars=row["quote_chars"],  # type: ignore[arg-type]
            localization_mode=row["localization_mode"],  # type: ignore[arg-type]
            attempt_count=row["attempt_count"],  # type: ignore[arg-type]
            duration_ms=row["duration_ms"],  # type: ignore[arg-type]
            recovered=(
                bool(row["recovered"]) if row["recovered"] is not None else None
            ),
            incumbent_count=row["incumbent_count"],  # type: ignore[arg-type]
            relation_pair_count=row["relation_pair_count"],  # type: ignore[arg-type]
            mutation_count=row["mutation_count"],  # type: ignore[arg-type]
            review_count=row["review_count"],  # type: ignore[arg-type]
            model_call_count=row["model_call_count"],  # type: ignore[arg-type]
            retry_count=row["retry_count"],  # type: ignore[arg-type]
            fallback_count=row["fallback_count"],  # type: ignore[arg-type]
            attempt_index=row["attempt_index"],  # type: ignore[arg-type]
            structured_mode=row["structured_mode"],  # type: ignore[arg-type]
            schema_transport=row["schema_transport"],  # type: ignore[arg-type]
            requested_max_tokens=row["requested_max_tokens"],  # type: ignore[arg-type]
            terminal_category=row["terminal_category"],  # type: ignore[arg-type]
            error_code=row["error_code"],  # type: ignore[arg-type]
            finish_reason=row["finish_reason"],  # type: ignore[arg-type]
            stop_reason=row["stop_reason"],  # type: ignore[arg-type]
            provider_request_id=row["provider_request_id"],  # type: ignore[arg-type]
            prompt_tokens=row["prompt_tokens"],  # type: ignore[arg-type]
            completion_tokens=row["completion_tokens"],  # type: ignore[arg-type]
            total_tokens=row["total_tokens"],  # type: ignore[arg-type]
            response_chars=row["response_chars"],  # type: ignore[arg-type]
            response_hash=row["response_hash"],  # type: ignore[arg-type]
            validation_location=row["validation_location"],  # type: ignore[arg-type]
            validation_rule=row["validation_rule"],  # type: ignore[arg-type]
            json_error_line=row["json_error_line"],  # type: ignore[arg-type]
            json_error_column=row["json_error_column"],  # type: ignore[arg-type]
            candidate_count=row["candidate_count"],  # type: ignore[arg-type]
            rejected_count=row["rejected_count"],  # type: ignore[arg-type]
            occurrence_count=int(row["occurrence_count"]),
            trace_id=row["trace_id"],  # type: ignore[arg-type]
            span_id=row["span_id"],  # type: ignore[arg-type]
            trace_flags=row["trace_flags"],  # type: ignore[arg-type]
        )

    # ==================================================================
    # Offline agent evaluation
    # ==================================================================

    async def authorize_agent_evaluation_source(
        self,
        source_id: str,
        actor_user_id: str,
    ) -> None:
        if not actor_user_id:
            raise PermissionError("offline evaluation requires an authenticated actor")
        rows = await self.db.execute_fetchall(
            """SELECT access_policy, access_state, owner_user_id FROM sources
               WHERE id = ?""",
            (source_id,),
        )
        if not rows:
            raise KeyError(f"unknown evaluation source: {source_id}")
        source = rows[0]
        if source["access_state"] != "active":
            raise PermissionError("source access transition blocks offline evaluation")
        if source["access_policy"] == "private" and source["owner_user_id"] != actor_user_id:
            raise PermissionError("private evaluation source requires its owner")

    async def record_agent_evaluation_case(self, case: AgentEvaluationCase) -> None:
        payload = _canonical_json(agent_evaluation_case_to_payload(case))
        async with self._write_lock:
            await self.db.execute(
                """INSERT OR IGNORE INTO agent_evaluation_cases (
                       case_id, source_id, case_kind, manifest_hash, created_at, payload_json
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    case.case_id,
                    case.source_id,
                    case.case_kind.value,
                    case.manifest_hash,
                    case.created_at,
                    payload,
                ),
            )
            await self._assert_immutable_payload(
                "agent_evaluation_cases", "case_id", case.case_id, payload
            )
            await self.db.commit()

    async def get_agent_evaluation_case(self, case_id: str) -> AgentEvaluationCase | None:
        row = await self.db.execute_fetchall(
            "SELECT payload_json FROM agent_evaluation_cases WHERE case_id = ?",
            (case_id,),
        )
        return agent_evaluation_case_from_payload(json.loads(row[0]["payload_json"])) if row else None

    async def record_agent_evaluation_content_policy(
        self,
        policy: AgentEvaluationContentPolicy,
    ) -> None:
        payload = _canonical_json(agent_evaluation_content_policy_to_payload(policy))
        async with self._write_lock:
            await self.db.execute(
                """INSERT OR IGNORE INTO agent_evaluation_content_policies (
                       content_policy_id, source_id, profile, policy_version,
                       approved_at, payload_json
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    policy.content_policy_id,
                    policy.source_id,
                    policy.profile.value,
                    policy.policy_version,
                    policy.approved_at,
                    payload,
                ),
            )
            await self._assert_immutable_payload(
                "agent_evaluation_content_policies",
                "content_policy_id",
                policy.content_policy_id,
                payload,
            )
            await self.db.commit()

    async def get_agent_evaluation_content_policy(
        self,
        content_policy_id: str,
    ) -> AgentEvaluationContentPolicy | None:
        row = await self.db.execute_fetchall(
            """SELECT payload_json FROM agent_evaluation_content_policies
               WHERE content_policy_id = ?""",
            (content_policy_id,),
        )
        return (
            agent_evaluation_content_policy_from_payload(json.loads(row[0]["payload_json"]))
            if row
            else None
        )

    async def record_agent_evaluation_candidate(
        self,
        candidate: AgentEvaluationCandidate,
    ) -> None:
        payload = _canonical_json(agent_evaluation_candidate_to_payload(candidate))
        async with self._write_lock:
            await self.db.execute(
                """INSERT OR IGNORE INTO agent_evaluation_candidates (
                       candidate_id, case_id, output_hash, provenance_hash,
                       created_at, payload_json
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    candidate.candidate_id,
                    candidate.case_id,
                    candidate.output_hash,
                    candidate.provenance_hash,
                    candidate.created_at,
                    payload,
                ),
            )
            await self._assert_immutable_payload(
                "agent_evaluation_candidates",
                "candidate_id",
                candidate.candidate_id,
                payload,
            )
            await self.db.commit()

    async def get_agent_evaluation_candidate(
        self,
        candidate_id: str,
    ) -> AgentEvaluationCandidate | None:
        rows = await self.db.execute_fetchall(
            "SELECT payload_json FROM agent_evaluation_candidates WHERE candidate_id = ?",
            (candidate_id,),
        )
        return (
            agent_evaluation_candidate_from_payload(json.loads(rows[0]["payload_json"]))
            if rows
            else None
        )

    async def admit_external_annotation_task(
        self,
        task: ExternalAnnotationTask,
    ) -> ExternalAnnotationTask:
        payload = _canonical_json(external_annotation_task_to_payload(task))
        async with self._write_lock:
            try:
                await self.db.execute(
                    """INSERT OR IGNORE INTO external_annotation_tasks (
                           task_id, result_id, candidate_id, content_policy_id, provider,
                           provider_project_ref, queue_id, observation_id,
                           queue_item_id, provider_score_id, state, lease_token,
                           lease_expires_at, created_at, updated_at, payload_json
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    self._external_annotation_task_values(task, payload),
                )
                existing = await self._get_external_annotation_task_unlocked(task.task_id)
                if existing is None:
                    raise RuntimeError("external annotation task admission failed")
                if external_annotation_task_identity(existing) != (
                    external_annotation_task_identity(task)
                ):
                    raise ValueError("conflicting external annotation task identity")
                await self.db.commit()
                return existing
            except Exception:
                await self.db.rollback()
                raise

    async def get_external_annotation_task(
        self,
        task_id: str,
    ) -> ExternalAnnotationTask | None:
        return await self._get_external_annotation_task_unlocked(task_id)

    async def _get_external_annotation_task_unlocked(
        self,
        task_id: str,
    ) -> ExternalAnnotationTask | None:
        rows = await self.db.execute_fetchall(
            "SELECT payload_json FROM external_annotation_tasks WHERE task_id = ?",
            (task_id,),
        )
        return (
            external_annotation_task_from_payload(json.loads(rows[0]["payload_json"]))
            if rows
            else None
        )

    async def claim_external_annotation_task(
        self,
        *,
        task_id: str,
        lease_owner: str,
        now: str,
        lease_expires_at: str,
    ) -> ExternalAnnotationTask | None:
        if not lease_owner or lease_expires_at <= now:
            raise ValueError("external annotation claim requires a future lease")
        async with self._write_lock:
            try:
                current = await self._get_external_annotation_task_unlocked(task_id)
                if current is None or current.state in {
                    ExternalAnnotationTaskState.IMPORTED,
                    ExternalAnnotationTaskState.CONFLICT,
                }:
                    await self.db.commit()
                    return current
                if current.lease_expires_at is not None and current.lease_expires_at > now:
                    await self.db.commit()
                    return None
                claimed = replace(
                    current,
                    lease_owner=lease_owner,
                    lease_token=uuid.uuid4().hex,
                    lease_expires_at=lease_expires_at,
                    updated_at=now,
                )
                changed = await self._update_external_annotation_task_unlocked(
                    claimed,
                    expected_lease_token=current.lease_token,
                    expected_lease_expires_at=current.lease_expires_at,
                )
                if not changed:
                    await self.db.rollback()
                    return None
                await self.db.commit()
                return claimed
            except Exception:
                await self.db.rollback()
                raise

    async def update_external_annotation_task(
        self,
        task: ExternalAnnotationTask,
        *,
        expected_lease_token: str,
    ) -> bool:
        async with self._write_lock:
            try:
                changed = await self._update_external_annotation_task_unlocked(
                    task,
                    expected_lease_token=expected_lease_token,
                )
                await self.db.commit()
                return changed
            except Exception:
                await self.db.rollback()
                raise

    async def record_external_annotation_import(
        self,
        task: ExternalAnnotationTask,
        assessment: AgentAssessment,
        *,
        expected_lease_token: str,
    ) -> bool:
        if task.state is not ExternalAnnotationTaskState.IMPORTED:
            raise ValueError("external annotation import requires imported task state")
        if task.assessment_id != assessment.assessment_id:
            raise ValueError("external annotation import assessment identity mismatch")
        async with self._write_lock:
            try:
                current = await self._get_external_annotation_task_unlocked(task.task_id)
                if current is not None and current.state is ExternalAnnotationTaskState.IMPORTED:
                    await self.db.commit()
                    return current.assessment_id == assessment.assessment_id
                await self._insert_agent_assessments_unlocked((assessment,))
                changed = await self._update_external_annotation_task_unlocked(
                    task,
                    expected_lease_token=expected_lease_token,
                )
                if not changed:
                    raise ValueError("external annotation import lease is stale")
                await self.db.commit()
                return True
            except Exception:
                await self.db.rollback()
                raise

    async def _update_external_annotation_task_unlocked(
        self,
        task: ExternalAnnotationTask,
        *,
        expected_lease_token: str | None,
        expected_lease_expires_at: str | None = None,
    ) -> bool:
        current = await self._get_external_annotation_task_unlocked(task.task_id)
        if current is None:
            return False
        if external_annotation_task_identity(current) != (
            external_annotation_task_identity(task)
        ):
            raise ValueError("external annotation task identity is immutable")
        validate_external_annotation_task_transition(current.state, task.state)
        if current.lease_token != expected_lease_token:
            return False
        if (
            expected_lease_expires_at is not None
            and current.lease_expires_at != expected_lease_expires_at
        ):
            return False
        payload = _canonical_json(external_annotation_task_to_payload(task))
        cursor = await self.db.execute(
            """UPDATE external_annotation_tasks SET
                   observation_id = ?, queue_item_id = ?, provider_score_id = ?,
                   state = ?, lease_token = ?, lease_expires_at = ?,
                   updated_at = ?, payload_json = ?
               WHERE task_id = ? AND lease_token IS ?""",
            (
                task.observation_id,
                task.queue_item_id,
                task.provider_score_id,
                task.state.value,
                task.lease_token,
                task.lease_expires_at,
                task.updated_at,
                payload,
                task.task_id,
                expected_lease_token,
            ),
        )
        return cursor.rowcount == 1

    @staticmethod
    def _external_annotation_task_values(
        task: ExternalAnnotationTask,
        payload: str,
    ) -> tuple[object, ...]:
        return (
            task.task_id,
            task.result_id,
            task.candidate_id,
            task.content_policy_id,
            task.provider,
            task.provider_project_ref,
            task.queue_id,
            task.observation_id,
            task.queue_item_id,
            task.provider_score_id,
            task.state.value,
            task.lease_token,
            task.lease_expires_at,
            task.created_at,
            task.updated_at,
            payload,
        )

    async def record_accepted_ground_truth_revision(
        self,
        revision: AcceptedGroundTruthRevision,
    ) -> None:
        payload = _canonical_json(accepted_ground_truth_to_payload(revision))
        async with self._write_lock:
            await self.db.execute(
                """INSERT OR IGNORE INTO accepted_ground_truth_revisions (
                       ground_truth_revision_id, case_id, rubric_hash, accepted_at, payload_json
                   ) VALUES (?, ?, ?, ?, ?)""",
                (
                    revision.ground_truth_revision_id,
                    revision.case_id,
                    revision.rubric_hash,
                    revision.accepted_at,
                    payload,
                ),
            )
            await self._assert_immutable_payload(
                "accepted_ground_truth_revisions",
                "ground_truth_revision_id",
                revision.ground_truth_revision_id,
                payload,
            )
            await self.db.commit()

    async def get_accepted_ground_truth_revision(
        self,
        revision_id: str,
    ) -> AcceptedGroundTruthRevision | None:
        row = await self.db.execute_fetchall(
            """SELECT payload_json FROM accepted_ground_truth_revisions
               WHERE ground_truth_revision_id = ?""",
            (revision_id,),
        )
        return accepted_ground_truth_from_payload(json.loads(row[0]["payload_json"])) if row else None

    async def record_agent_evaluation_cohort(self, cohort: AgentEvaluationCohort) -> None:
        payload = _canonical_json(agent_evaluation_cohort_to_payload(cohort))
        async with self._write_lock:
            await self.db.execute(
                """INSERT OR IGNORE INTO agent_evaluation_cohorts (
                       cohort_id, manifest_hash, created_at, payload_json
                   ) VALUES (?, ?, ?, ?)""",
                (cohort.cohort_id, cohort.manifest_hash, cohort.created_at, payload),
            )
            await self._assert_immutable_payload(
                "agent_evaluation_cohorts", "cohort_id", cohort.cohort_id, payload
            )
            await self.db.commit()

    async def get_agent_evaluation_cohort(
        self,
        cohort_id: str,
    ) -> AgentEvaluationCohort | None:
        row = await self.db.execute_fetchall(
            "SELECT payload_json FROM agent_evaluation_cohorts WHERE cohort_id = ?",
            (cohort_id,),
        )
        return agent_evaluation_cohort_from_payload(json.loads(row[0]["payload_json"])) if row else None

    async def record_agent_evaluation_run(self, run: AgentEvaluationRun) -> None:
        async with self._write_lock:
            await self._record_agent_evaluation_run_locked(run)
            await self.db.commit()

    async def _record_agent_evaluation_run_locked(self, run: AgentEvaluationRun) -> None:
        payload = _canonical_json(agent_evaluation_run_to_payload(run))
        existing_rows = await self.db.execute_fetchall(
            "SELECT payload_json FROM agent_evaluation_runs WHERE run_id = ?",
            (run.run_id,),
        )
        if existing_rows:
            existing = agent_evaluation_run_from_payload(
                json.loads(existing_rows[0]["payload_json"])
            )
            if (
                existing.cohort_id != run.cohort_id
                or existing.candidate_manifest_hash != run.candidate_manifest_hash
                or existing.evaluator_suite != run.evaluator_suite
                or existing.evaluator_version != run.evaluator_version
                or existing.replicate_count != run.replicate_count
            ):
                raise ValueError(f"conflicting evaluation run payload run_id={run.run_id}")
            if (
                existing.status is not run.status
                and existing.status is not AgentEvaluationRunStatus.RUNNING
            ):
                raise ValueError("terminal evaluation run cannot transition state")
            await self.db.execute(
                """UPDATE agent_evaluation_runs SET
                       status = ?, completed_at = ?, payload_json = ?
                   WHERE run_id = ?""",
                (run.status.value, run.completed_at, payload, run.run_id),
            )
            return
        await self.db.execute(
            """INSERT INTO agent_evaluation_runs (
                   run_id, cohort_id, status, candidate_manifest_hash,
                   created_at, completed_at, payload_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                run.run_id,
                run.cohort_id,
                run.status.value,
                run.candidate_manifest_hash,
                run.created_at,
                run.completed_at,
                payload,
            ),
        )

    async def get_agent_evaluation_run(self, run_id: str) -> AgentEvaluationRun | None:
        rows = await self.db.execute_fetchall(
            "SELECT payload_json FROM agent_evaluation_runs WHERE run_id = ?",
            (run_id,),
        )
        return agent_evaluation_run_from_payload(json.loads(rows[0]["payload_json"])) if rows else None

    async def admit_agent_evaluation_run(
        self,
        run: AgentEvaluationRun,
        execution: AgentEvaluationRunExecution,
    ) -> None:
        if run.run_id != execution.run_id:
            raise ValueError("evaluation run admission identity mismatch")
        if execution.state is not AgentEvaluationExecutionState.QUEUED:
            raise ValueError("new evaluation run admission must be queued")
        payload = _canonical_json(agent_evaluation_run_execution_to_payload(execution))
        async with self._write_lock:
            try:
                await self._record_agent_evaluation_run_locked(run)
                existing = await self.db.execute_fetchall(
                    """SELECT payload_json FROM agent_evaluation_run_executions
                       WHERE run_id = ?""",
                    (run.run_id,),
                )
                if not existing:
                    await self.db.execute(
                        """INSERT INTO agent_evaluation_run_executions (
                               run_id, state, worker_id, lease_token,
                               lease_expires_at, attempt_count, created_at,
                               updated_at, payload_json
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            execution.run_id,
                            execution.state.value,
                            execution.worker_id,
                            execution.lease_token,
                            execution.lease_expires_at,
                            execution.attempt_count,
                            execution.created_at,
                            execution.updated_at,
                            payload,
                        ),
                    )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def get_agent_evaluation_run_execution(
        self,
        run_id: str,
    ) -> AgentEvaluationRunExecution | None:
        rows = await self.db.execute_fetchall(
            """SELECT payload_json FROM agent_evaluation_run_executions
               WHERE run_id = ?""",
            (run_id,),
        )
        if not rows:
            return None
        return agent_evaluation_run_execution_from_payload(
            json.loads(rows[0]["payload_json"])
        )

    async def claim_agent_evaluation_run(
        self,
        *,
        worker_id: str,
        now: str,
        lease_expires_at: str,
    ) -> AgentEvaluationRunExecution | None:
        if not worker_id or lease_expires_at <= now:
            raise ValueError("evaluation run claim requires a worker and future lease")
        async with self._write_lock:
            try:
                rows = await self.db.execute_fetchall(
                    """SELECT payload_json FROM agent_evaluation_run_executions
                       WHERE state = 'queued'
                          OR (state = 'leased' AND lease_expires_at <= ?)
                       ORDER BY created_at ASC, run_id ASC
                       LIMIT 1""",
                    (now,),
                )
                if not rows:
                    await self.db.commit()
                    return None
                current = agent_evaluation_run_execution_from_payload(
                    json.loads(rows[0]["payload_json"])
                )
                claimed = replace(
                    current,
                    state=AgentEvaluationExecutionState.LEASED,
                    worker_id=worker_id,
                    lease_token=uuid.uuid4().hex,
                    lease_expires_at=lease_expires_at,
                    attempt_count=current.attempt_count + 1,
                    updated_at=now,
                )
                payload = _canonical_json(
                    agent_evaluation_run_execution_to_payload(claimed)
                )
                cursor = await self.db.execute(
                    """UPDATE agent_evaluation_run_executions SET
                           state = ?, worker_id = ?, lease_token = ?,
                           lease_expires_at = ?, attempt_count = ?,
                           updated_at = ?, payload_json = ?
                       WHERE run_id = ?
                         AND (
                           state = 'queued'
                           OR (state = 'leased' AND lease_expires_at <= ?)
                         )""",
                    (
                        claimed.state.value,
                        claimed.worker_id,
                        claimed.lease_token,
                        claimed.lease_expires_at,
                        claimed.attempt_count,
                        claimed.updated_at,
                        payload,
                        claimed.run_id,
                        now,
                    ),
                )
                if cursor.rowcount != 1:
                    await self.db.rollback()
                    return None
                await self.db.commit()
                return claimed
            except Exception:
                await self.db.rollback()
                raise

    async def heartbeat_agent_evaluation_run(
        self,
        *,
        run_id: str,
        lease_token: str,
        now: str,
        lease_expires_at: str,
    ) -> bool:
        if lease_expires_at <= now:
            raise ValueError("evaluation heartbeat requires a future lease")
        async with self._write_lock:
            rows = await self.db.execute_fetchall(
                """SELECT payload_json FROM agent_evaluation_run_executions
                   WHERE run_id = ?""",
                (run_id,),
            )
            if not rows:
                return False
            current = agent_evaluation_run_execution_from_payload(
                json.loads(rows[0]["payload_json"])
            )
            if (
                current.state is not AgentEvaluationExecutionState.LEASED
                or current.lease_token != lease_token
                or not current.lease_expires_at
                or current.lease_expires_at <= now
            ):
                return False
            renewed = replace(
                current,
                lease_expires_at=lease_expires_at,
                updated_at=now,
            )
            cursor = await self.db.execute(
                """UPDATE agent_evaluation_run_executions SET
                       lease_expires_at = ?, updated_at = ?, payload_json = ?
                   WHERE run_id = ? AND state = 'leased'
                     AND lease_token = ? AND lease_expires_at > ?""",
                (
                    renewed.lease_expires_at,
                    renewed.updated_at,
                    _canonical_json(
                        agent_evaluation_run_execution_to_payload(renewed)
                    ),
                    run_id,
                    lease_token,
                    now,
                ),
            )
            await self.db.commit()
            return cursor.rowcount == 1

    async def finish_agent_evaluation_run(
        self,
        run: AgentEvaluationRun,
        *,
        lease_token: str,
        finished_at: str,
    ) -> bool:
        if run.status not in {
            AgentEvaluationRunStatus.COMPLETED,
            AgentEvaluationRunStatus.FAILED,
        }:
            raise ValueError("evaluation execution can finish only with a terminal run")
        terminal_state = (
            AgentEvaluationExecutionState.COMPLETED
            if run.status is AgentEvaluationRunStatus.COMPLETED
            else AgentEvaluationExecutionState.FAILED
        )
        async with self._write_lock:
            try:
                rows = await self.db.execute_fetchall(
                    """SELECT payload_json FROM agent_evaluation_run_executions
                       WHERE run_id = ?""",
                    (run.run_id,),
                )
                if not rows:
                    return False
                current = agent_evaluation_run_execution_from_payload(
                    json.loads(rows[0]["payload_json"])
                )
                if (
                    current.state is not AgentEvaluationExecutionState.LEASED
                    or current.lease_token != lease_token
                ):
                    return False
                finished = replace(
                    current,
                    state=terminal_state,
                    worker_id=None,
                    lease_token=None,
                    lease_expires_at=None,
                    updated_at=finished_at,
                )
                await self._record_agent_evaluation_run_locked(run)
                await self.db.execute(
                    """UPDATE agent_evaluation_run_executions SET
                           state = ?, worker_id = NULL, lease_token = NULL,
                           lease_expires_at = NULL, updated_at = ?, payload_json = ?
                       WHERE run_id = ?""",
                    (
                        finished.state.value,
                        finished.updated_at,
                        _canonical_json(
                            agent_evaluation_run_execution_to_payload(finished)
                        ),
                        finished.run_id,
                    ),
                )
                await self.db.commit()
                return True
            except Exception:
                await self.db.rollback()
                raise

    async def record_agent_evaluation_result(
        self,
        result: AgentEvaluationResult,
        assessments: tuple[AgentAssessment, ...] = (),
    ) -> None:
        if any(assessment.target_result_id != result.result_id for assessment in assessments):
            raise ValueError("offline assessment target must match evaluation result")
        payload = _canonical_json(agent_evaluation_result_to_payload(result))
        async with self._write_lock:
            try:
                await self.db.execute(
                    """INSERT OR IGNORE INTO agent_evaluation_results (
                           result_id, run_id, case_id, ground_truth_revision_id,
                           candidate_output_key, status, created_at, payload_json
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        result.result_id,
                        result.run_id,
                        result.case_id,
                        result.ground_truth_revision_id,
                        result.candidate_output_key,
                        result.status.value,
                        result.created_at,
                        payload,
                    ),
                )
                await self._assert_immutable_payload(
                    "agent_evaluation_results", "result_id", result.result_id, payload
                )
                await self._insert_agent_assessments_unlocked(assessments)
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def get_agent_evaluation_result(
        self,
        result_id: str,
    ) -> AgentEvaluationResult | None:
        rows = await self.db.execute_fetchall(
            "SELECT payload_json FROM agent_evaluation_results WHERE result_id = ?",
            (result_id,),
        )
        return agent_evaluation_result_from_payload(json.loads(rows[0]["payload_json"])) if rows else None

    async def get_cached_agent_evaluation_output(
        self,
        candidate_output_key: str,
    ) -> AgentEvaluationResult | None:
        rows = await self.db.execute_fetchall(
            """SELECT payload_json FROM agent_evaluation_results
               WHERE candidate_output_key = ? AND status = 'completed'
               ORDER BY created_at, result_id LIMIT 1""",
            (candidate_output_key,),
        )
        return agent_evaluation_result_from_payload(json.loads(rows[0]["payload_json"])) if rows else None

    async def list_agent_evaluation_results(
        self,
        run_id: str,
    ) -> list[AgentEvaluationResult]:
        rows = await self.db.execute_fetchall(
            """SELECT payload_json FROM agent_evaluation_results
               WHERE run_id = ? ORDER BY case_id, result_id""",
            (run_id,),
        )
        return [agent_evaluation_result_from_payload(json.loads(row["payload_json"])) for row in rows]

    async def list_agent_assessments_for_run(
        self,
        run_id: str,
    ) -> list[AgentAssessment]:
        rows = await self.db.execute_fetchall(
            """SELECT A.* FROM agent_assessments A
               JOIN agent_evaluation_results R ON R.result_id = A.target_result_id
               WHERE R.run_id = ? ORDER BY R.case_id, A.assessment_id""",
            (run_id,),
        )
        return [self._row_to_agent_assessment(row) for row in rows]

    async def get_cached_agent_assessment(
        self,
        input_fingerprint: str,
    ) -> AgentAssessment | None:
        rows = await self.db.execute_fetchall(
            """SELECT * FROM agent_assessments
               WHERE input_fingerprint = ? AND annotator_kind = 'llm'
                 AND status = 'completed'
               ORDER BY created_at, assessment_id LIMIT 1""",
            (input_fingerprint,),
        )
        return self._row_to_agent_assessment(rows[0]) if rows else None

    async def _assert_immutable_payload(
        self,
        table: str,
        id_column: str,
        record_id: str,
        expected_payload: str,
    ) -> None:
        allowed = {
            ("agent_evaluation_cases", "case_id"),
            ("agent_evaluation_content_policies", "content_policy_id"),
            ("agent_evaluation_candidates", "candidate_id"),
            ("accepted_ground_truth_revisions", "ground_truth_revision_id"),
            ("agent_evaluation_cohorts", "cohort_id"),
            ("agent_evaluation_results", "result_id"),
        }
        if (table, id_column) not in allowed:
            raise ValueError("unsupported immutable evaluation record")
        rows = await self.db.execute_fetchall(
            f"SELECT payload_json FROM {table} WHERE {id_column} = ?",
            (record_id,),
        )
        if not rows or rows[0]["payload_json"] != expected_payload:
            raise ValueError(f"conflicting immutable evaluation payload id={record_id}")

    # ==================================================================
    # Agent assessments
    # ==================================================================

    async def record_agent_assessments(
        self,
        assessments: tuple[AgentAssessment, ...],
    ) -> None:
        """Append versioned judgments; deterministic IDs make replay idempotent."""

        if not assessments:
            return
        async with self._write_lock:
            try:
                await self._insert_agent_assessments_unlocked(assessments)
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def _insert_agent_assessments_unlocked(
        self,
        assessments: tuple[AgentAssessment, ...],
    ) -> None:
        if not assessments:
            return
        await self.db.executemany(
            """INSERT OR IGNORE INTO agent_assessments (
                   assessment_id, schema_version, target_event_id, target_result_id,
                   target_candidate_id, criterion,
                   status, label, reason_code, annotator_kind, evaluator_name,
                   evaluator_version, annotator_id, content_policy_id, input_fingerprint,
                   confidence, reused_from_assessment_id, created_at, occurrence_count
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    assessment.assessment_id,
                    assessment.schema_version,
                    assessment.target_event_id,
                    assessment.target_result_id,
                    assessment.target_candidate_id,
                    assessment.criterion,
                    assessment.status,
                    assessment.label,
                    assessment.reason_code,
                    assessment.annotator_kind,
                    assessment.evaluator_name,
                    assessment.evaluator_version,
                    assessment.annotator_id,
                    assessment.content_policy_id,
                    assessment.input_fingerprint,
                    assessment.confidence,
                    assessment.reused_from_assessment_id,
                    _utc_iso(assessment.created_at),
                    assessment.occurrence_count,
                )
                for assessment in assessments
            ],
        )
        for assessment in assessments:
            existing = await self.get_agent_assessment(assessment.assessment_id)
            if existing != assessment:
                raise ValueError(
                    "conflicting immutable agent assessment "
                    f"assessment_id={assessment.assessment_id}"
                )

    async def get_agent_assessment(
        self,
        assessment_id: str,
    ) -> AgentAssessment | None:
        rows = await self.db.execute_fetchall(
            "SELECT * FROM agent_assessments WHERE assessment_id = ?",
            (assessment_id,),
        )
        return self._row_to_agent_assessment(rows[0]) if rows else None

    async def list_agent_assessments_for_result(
        self,
        result_id: str,
    ) -> list[AgentAssessment]:
        rows = await self.db.execute_fetchall(
            """SELECT * FROM agent_assessments
               WHERE target_result_id = ? ORDER BY created_at, assessment_id""",
            (result_id,),
        )
        return [self._row_to_agent_assessment(row) for row in rows]

    async def list_agent_assessments_for_candidate(
        self,
        candidate_id: str,
    ) -> list[AgentAssessment]:
        rows = await self.db.execute_fetchall(
            """SELECT * FROM agent_assessments
               WHERE target_candidate_id = ? ORDER BY created_at, assessment_id""",
            (candidate_id,),
        )
        return [self._row_to_agent_assessment(row) for row in rows]

    async def list_agent_assessments(
        self,
        query: AgentAssessmentQuery,
    ) -> list[AgentAssessment]:
        """Return visible online or explicitly targeted offline assessments."""

        if query.target_result_id is not None:
            return await self._list_offline_agent_assessments(query)

        clauses = ["E.occurred_at >= ?", "E.occurred_at < ?"]
        params: list[object] = [
            _utc_iso(query.occurred_from),
            _utc_iso(query.occurred_to),
        ]
        clauses.append(
            "((S.access_state = 'active' AND (S.access_policy = 'workspace' OR "
            "(? = 1 AND S.access_policy = 'private' AND S.owner_user_id = ?))) OR "
            "(S.access_state = 'changing' AND ? = 1 AND S.owner_user_id = ?))"
        )
        params.extend(
            (
                int(query.include_private),
                query.requesting_user_id,
                int(query.include_private),
                query.requesting_user_id,
            )
        )
        for expression, value in (
            ("A.assessment_id", query.assessment_id),
            ("A.target_event_id", query.target_event_id),
            ("E.source_id", query.source_id),
            ("A.criterion", query.criterion),
            ("A.status", query.status),
            ("A.label", query.label),
            ("A.evaluator_name", query.evaluator_name),
        ):
            if value is not None:
                clauses.append(f"{expression} = ?")
                params.append(value)
        params.extend((query.limit, query.offset))
        rows = await self.db.execute_fetchall(
            "SELECT A.* FROM agent_assessments A "
            "JOIN agent_runtime_events E ON E.event_id = A.target_event_id "
            "JOIN sources S ON S.id = E.source_id WHERE "
            + " AND ".join(clauses)
            + " ORDER BY E.occurred_at "
            + (
                "DESC, A.assessment_id DESC"
                if query.newest_first
                else "ASC, A.assessment_id ASC"
            )
            + " LIMIT ? OFFSET ?",
            tuple(params),
        )
        return [self._row_to_agent_assessment(row) for row in rows]

    @staticmethod
    def _row_to_agent_assessment(row: Mapping[str, object]) -> AgentAssessment:
        return AgentAssessment(
            assessment_id=str(row["assessment_id"]),
            schema_version=str(row["schema_version"]),
            target_event_id=(str(row["target_event_id"]) if row["target_event_id"] is not None else None),
            target_result_id=(
                str(row["target_result_id"]) if row["target_result_id"] is not None else None
            ),
            target_candidate_id=(
                str(row["target_candidate_id"])
                if row["target_candidate_id"] is not None
                else None
            ),
            criterion=str(row["criterion"]),
            status=str(row["status"]),  # type: ignore[arg-type]
            label=row["label"],  # type: ignore[arg-type]
            reason_code=str(row["reason_code"]),
            annotator_kind=str(row["annotator_kind"]),  # type: ignore[arg-type]
            evaluator_name=str(row["evaluator_name"]),
            evaluator_version=str(row["evaluator_version"]),
            annotator_id=(
                str(row["annotator_id"]) if row["annotator_id"] is not None else None
            ),
            content_policy_id=(
                str(row["content_policy_id"])
                if row["content_policy_id"] is not None
                else None
            ),
            input_fingerprint=(
                str(row["input_fingerprint"])
                if row["input_fingerprint"] is not None
                else None
            ),
            confidence=row["confidence"],  # type: ignore[arg-type]
            reused_from_assessment_id=(
                str(row["reused_from_assessment_id"])
                if row["reused_from_assessment_id"] is not None
                else None
            ),
            created_at=datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00")),
            occurrence_count=int(row["occurrence_count"]),
        )

    async def _list_offline_agent_assessments(
        self,
        query: AgentAssessmentQuery,
    ) -> list[AgentAssessment]:
        clauses = ["A.target_result_id = ?", "A.created_at >= ?", "A.created_at < ?"]
        params: list[object] = [
            query.target_result_id,
            _utc_iso(query.occurred_from),
            _utc_iso(query.occurred_to),
        ]
        clauses.append(
            "((S.access_state = 'active' AND (S.access_policy = 'workspace' OR "
            "(? = 1 AND S.access_policy = 'private' AND S.owner_user_id = ?))) OR "
            "(S.access_state = 'changing' AND ? = 1 AND S.owner_user_id = ?))"
        )
        params.extend(
            (
                int(query.include_private),
                query.requesting_user_id,
                int(query.include_private),
                query.requesting_user_id,
            )
        )
        for expression, value in (
            ("A.assessment_id", query.assessment_id),
            ("C.source_id", query.source_id),
            ("A.criterion", query.criterion),
            ("A.status", query.status),
            ("A.label", query.label),
            ("A.evaluator_name", query.evaluator_name),
        ):
            if value is not None:
                clauses.append(f"{expression} = ?")
                params.append(value)
        params.extend((query.limit, query.offset))
        rows = await self.db.execute_fetchall(
            "SELECT A.* FROM agent_assessments A "
            "JOIN agent_evaluation_results R ON R.result_id = A.target_result_id "
            "JOIN agent_evaluation_cases C ON C.case_id = R.case_id "
            "JOIN sources S ON S.id = C.source_id WHERE "
            + " AND ".join(clauses)
            + " ORDER BY A.created_at "
            + ("DESC, A.assessment_id DESC" if query.newest_first else "ASC, A.assessment_id ASC")
            + " LIMIT ? OFFSET ?",
            tuple(params),
        )
        return [self._row_to_agent_assessment(row) for row in rows]

