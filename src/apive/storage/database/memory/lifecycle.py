"""Lifecycle plans, lifecycle Reviews and the lifecycle and Review vector outboxes."""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import nullcontext
from typing import Mapping, Sequence

from apive.evals.agent_evaluation import (
    AgentRuntimeBundle,
)
from apive.models import (
    DocumentRecord,
    Memory,
    SourceUnitInput,
    content_hash,
)
from apive.source_structure.evidence_role import EvidenceRole
from apive.sources.activity import (
    SourceActivityLease,
)
from apive.sources.project_binding import normalize_project_key
from apive.sources.projection import (
    SourceProjection,
)
from apive.storage.adapters.context import (
    allowed_search_statuses,
)
from apive.storage.adapters.protocols import (
    STORAGE_BIND_CHUNK_SIZE,
)
from apive.storage.memory_records.derivation_work import DerivationWork
from apive.storage.memory_records.evidence import (
    MemoryUnitSupportAssertion,
    evidence_context_association_id,
    memory_unit_support_assertion_id,
)
from apive.storage.memory_records.lifecycle_plan import (
    LIFECYCLE_REVIEW_CANDIDATE_KEY,
    AuthorityPlanStaleError,
    LifecycleMutationType,
    LifecyclePlan,
    LifecycleReview,
    LifecycleReviewQueueEntry,
    LifecycleReviewStatus,
    LifecycleVectorOperation,
    LifecycleVectorTask,
    LifecycleVectorTaskStatus,
    ProjectedLifecycleBlocker,
    ProjectedLifecycleDeferredError,
    ProjectedSupportInvariantError,
    RetainedSupportEdge,
    contested_supports_from_staged_evidence,
    lifecycle_plan_to_payload,
    lifecycle_review_candidate_memory_id,
    plan_requires_complete_current_support,
    plan_skips_support_revalidation,
    skipped_supports_by_memory_from_plan_payload,
)
from apive.storage.memory_records.relation_discovery_contract import (
    RelationDiscoveryRequest,
)
from apive.storage.memory_records.review_decision import ReviewVectorTask
from apive.storage.memory_records.source_derivation import (
    SOURCE_DERIVATION_COMPLETED,
    require_source_derivation_ready_for_commit,
    source_derivation_document_identity_hash,
    source_derivation_projection_identity_hash,
    source_unit_derivation_context_from_payload,
)


from apive.storage.database.rows import (
    _lifecycle_memory_version,
    _now_iso,
    _parse_date,
    _parse_dt,
    _today_iso,
)

logger = logging.getLogger(__name__)



class MemoryLifecycleMixin:
    """The ``Database`` methods of: lifecycle plans, lifecycle Reviews and the lifecycle and Review vector outboxes."""

    async def get_lifecycle_plan_status(self, plan_id: str) -> str | None:
        async with self.db.execute(
            "SELECT status FROM lifecycle_plans WHERE id = ?",
            (plan_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return row["status"] if row is not None else None

    async def apply_source_projection_lifecycle(
        self,
        projection: SourceProjection,
        plan: LifecyclePlan,
        *,
        document: DocumentRecord | None = None,
        unit_input: SourceUnitInput | None = None,
        derivation_id: str | None = None,
        derivation_context_identity_hash: str | None = None,
        required_derivation_work_ids: tuple[str, ...] = (),
        source_activity: SourceActivityLease | None = None,
        runtime_bundle: AgentRuntimeBundle | None = None,
        scope_transition_id: str | None = None,
    ) -> None:
        """Advance Source Projection and Memory lifecycle in one transaction.

        ``document`` updates the shared Document row and ``unit_input`` records
        the stored input of the committed Unit revision. ``scope_transition_id``
        records the committed Document as a member of that open transition, as
        ``record_source_projection`` does.
        """

        if required_derivation_work_ids and derivation_id is None:
            raise ValueError("assessment work requires its derivation root at commit")
        if projection.source_id != plan.scope.source_id:
            raise ValueError("projection and lifecycle plan belong to different sources")
        if document is not None and document.source != projection.source_id:
            raise ValueError("Document snapshot and projection belong to different sources")
        if len(projection.deltas) != 1:
            raise ValueError("atomic projected lifecycle requires exactly one Revision Delta")
        delta = projection.deltas[0]
        if (
            delta.source_unit_id != plan.scope.source_unit_id
            or delta.current_unit_revision_id != plan.scope.target_unit_revision_id
        ):
            raise ValueError("projection and lifecycle plan target different Source Unit revisions")
        if runtime_bundle is not None:
            event = runtime_bundle.event
            if (
                event.outcome == "failed"
                or event.source_id != projection.source_id
                or event.source_unit_id != delta.source_unit_id
                or event.target_unit_revision_id != delta.current_unit_revision_id
                or event.projection_run_id != projection.run_id
            ):
                raise ValueError("runtime bundle and projected lifecycle outcome do not match")
        async with self._write_lock:
            try:
                # The derivation base check and lifecycle apply must observe one
                # serialized Source snapshot across SQLite processes.
                await self._acquire_source_writer_fence_unlocked(
                    projection.source_id
                )
                await self._assert_source_activity_fence_unlocked(
                    projection.source_id,
                    source_activity,
                )
                if derivation_id is not None:
                    if document is None:
                        raise ValueError("Source derivation lifecycle commit requires its staged Document")
                    if derivation_context_identity_hash is None:
                        raise ValueError("Source derivation lifecycle commit requires its context identity")
                    async with self.db.execute(
                        """SELECT source_id, source_unit_id,
                                  base_unit_revision_id,
                                  target_unit_revision_id, status,
                                  projection_identity_hash,
                                  context_payload_json,
                                  context_identity_hash,
                                  extraction_contract_version,
                                  terminal_reason_code
                           FROM source_derivation_attempts
                           WHERE id = ?""",
                        (derivation_id,),
                    ) as cursor:
                        derivation = await cursor.fetchone()
                    if derivation is None:
                        raise ValueError("unknown Source derivation")
                    if (
                        derivation["source_id"] != projection.source_id
                        or derivation["source_unit_id"] != delta.source_unit_id
                        or derivation["target_unit_revision_id"] != delta.current_unit_revision_id
                        or derivation["status"]
                        not in {
                            SOURCE_DERIVATION_COMPLETED,
                            "applied",
                        }
                    ):
                        raise ValueError("Source derivation is not ready for lifecycle commit")
                    require_source_derivation_ready_for_commit(
                        status=derivation["status"],
                        extraction_contract_version=derivation["extraction_contract_version"],
                        terminal_reason_code=derivation["terminal_reason_code"],
                    )
                    if derivation["projection_identity_hash"] != (
                        source_derivation_projection_identity_hash(projection)
                    ):
                        raise ValueError("Source derivation projection identity mismatch")
                    if derivation["context_identity_hash"] != (derivation_context_identity_hash):
                        raise ValueError("Source derivation context identity mismatch")
                    for work_id in required_derivation_work_ids:
                        async with self.db.execute("SELECT payload_json FROM source_derivation_work WHERE derivation_id = ? AND work_id = ?", (derivation_id, work_id)) as cursor:
                            work_row = await cursor.fetchone()
                        if work_row is None:
                            raise ValueError("required derivation work missing at commit")
                        work = DerivationWork.from_payload(json.loads(work_row["payload_json"]))
                        if work.status != "completed" or work.kind not in {"support_finalize", "candidate_admission", "claim_assess"}:
                            raise ValueError("required derivation work incomplete at commit")
                    staged_context = source_unit_derivation_context_from_payload(
                        json.loads(derivation["context_payload_json"])
                    )
                    if source_derivation_document_identity_hash(
                        staged_context.document
                    ) != source_derivation_document_identity_hash(document):
                        raise ValueError("Source derivation Document identity mismatch")
                    async with self.db.execute(
                        "SELECT current_revision_id FROM source_units WHERE id = ?",
                        (delta.source_unit_id,),
                    ) as cursor:
                        current_unit = await cursor.fetchone()
                    current_revision_id = (
                        current_unit["current_revision_id"]
                        if current_unit is not None
                        else None
                    )
                    if current_revision_id != derivation["base_unit_revision_id"]:
                        raise AuthorityPlanStaleError(
                            "authority plan is stale: Source Unit base revision changed"
                        )
                if document is not None:
                    await self._assert_document_source_writable_unlocked(
                        document.source,
                        require_configured_source=True,
                    )
                    await self._upsert_document_unlocked(document)
                await self.record_source_projection(
                    projection,
                    unit_input=unit_input,
                    source_activity=source_activity,
                    scope_transition_id=scope_transition_id,
                    _manage_transaction=False,
                )
                await self._apply_lifecycle_plan(plan, _manage_transaction=False)
                if derivation_id is not None:
                    now = _now_iso()
                    await self.db.execute(
                        """UPDATE source_derivation_attempts
                           SET status = 'applied', updated_at = ?,
                               applied_at = COALESCE(applied_at, ?)
                           WHERE id = ?""",
                        (now, now, derivation_id),
                    )
                if runtime_bundle is not None:
                    await self._insert_agent_runtime_events_unlocked(runtime_bundle.events)
                    await self._insert_agent_assessments_unlocked(runtime_bundle.assessments)
                await self._assert_source_activity_fence_unlocked(
                    projection.source_id,
                    source_activity,
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def apply_lifecycle_plan(
        self,
        plan: LifecyclePlan,
    ) -> None:
        await self._apply_lifecycle_plan(plan, _manage_transaction=True)

    async def _apply_lifecycle_plan(
        self,
        plan: LifecyclePlan,
        *,
        _manage_transaction: bool,
    ) -> None:
        """Validate stale guards and commit the complete lifecycle plan once."""

        plan.validate()
        payload = lifecycle_plan_to_payload(plan)
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        transaction_lock = self._write_lock if _manage_transaction else nullcontext()
        async with transaction_lock:
            try:
                await self.db.execute(
                    "UPDATE sources SET status = status WHERE id = ?",
                    (plan.scope.source_id,),
                )
                async with self.db.execute(
                    "SELECT payload_hash, status FROM lifecycle_plans WHERE id = ?",
                    (plan.id,),
                ) as cursor:
                    existing = await cursor.fetchone()
                if existing is not None:
                    if existing["payload_hash"] != payload_hash:
                        raise ValueError("lifecycle plan retry payload mismatch")
                    if existing["status"] == "applied":
                        if _manage_transaction:
                            await self.db.commit()
                        return
                    raise ValueError(f"lifecycle plan is already {existing['status']}")

                async with self.db.execute(
                    "SELECT current_revision_id FROM source_units WHERE id = ?",
                    (plan.scope.source_unit_id,),
                ) as cursor:
                    unit = await cursor.fetchone()
                current_unit_revision = unit["current_revision_id"] if unit is not None else None
                if current_unit_revision != plan.scope.target_unit_revision_id:
                    raise ValueError("lifecycle plan Source Unit revision stale guard failed")
                if plan.stale_guard.observation_revision_ids:
                    placeholders = ", ".join("?" for _ in plan.stale_guard.observation_revision_ids)
                    async with self.db.execute(
                        f"""SELECT COUNT(*) AS count FROM source_observations
                            WHERE current_revision_id IN ({placeholders})""",
                        tuple(plan.stale_guard.observation_revision_ids),
                    ) as cursor:
                        current_count = int((await cursor.fetchone())["count"])
                    if current_count != len(set(plan.stale_guard.observation_revision_ids)):
                        raise ValueError("lifecycle plan observation revision stale guard failed")
                for memory_id, expected_hash in plan.stale_guard.support_set_hashes.items():
                    actual_hash = await self._memory_unit_support_set_hash_unlocked(memory_id)
                    if actual_hash != expected_hash:
                        raise ValueError(f"lifecycle plan support stale guard failed: {memory_id}")
                for memory_id, expected_version in plan.stale_guard.memory_versions.items():
                    async with self.db.execute(
                        "SELECT status, content_hash, updated_at FROM memories WHERE id = ?",
                        (memory_id,),
                    ) as cursor:
                        memory_row = await cursor.fetchone()
                    actual_version = _lifecycle_memory_version(memory_row)
                    if actual_version != expected_version:
                        raise ValueError(f"lifecycle plan Memory stale guard failed: {memory_id}")

                now = _now_iso()
                await self.db.execute(
                    """INSERT INTO lifecycle_plans (
                        id, reconciliation_scope_id, source_id, source_unit_id,
                        target_unit_revision_id, status, payload_json, payload_hash,
                        created_at, applied_at, error
                    ) VALUES (?, ?, ?, ?, ?, 'staged', ?, ?, ?, NULL, NULL)""",
                    (
                        plan.id,
                        plan.scope.id,
                        plan.scope.source_id,
                        plan.scope.source_unit_id,
                        plan.scope.target_unit_revision_id,
                        payload_json,
                        payload_hash,
                        now,
                    ),
                )
                await self._stage_lifecycle_evidence_unlocked(plan, now=now)
                for mutation in plan.mutations:
                    await self._apply_lifecycle_mutation_unlocked(
                        plan.id,
                        mutation,
                        source_unit_id=plan.scope.source_unit_id,
                        now=now,
                    )
                for request in plan.relation_discovery_requests:
                    await self._enqueue_relation_discovery_work_unlocked(
                        plan.id,
                        request,
                        now=now,
                    )
                for memory_id in {mutation.memory_id for mutation in plan.mutations}:
                    async with self.db.execute(
                        "SELECT COUNT(*) AS total FROM memory_sources WHERE memory_id = ?",
                        (memory_id,),
                    ) as cursor:
                        source_count = await cursor.fetchone()
                    await self.db.execute(
                        "UPDATE memories SET corroboration_count = ? WHERE id = ?",
                        (int(source_count["total"] or 0), memory_id),
                    )
                await self._validate_projected_support_invariant_unlocked(plan)
                await self.db.execute(
                    "UPDATE lifecycle_plans SET status = 'applied', applied_at = ? WHERE id = ?",
                    (now, plan.id),
                )
                if _manage_transaction:
                    await self.db.commit()
            except Exception:
                if _manage_transaction:
                    await self.db.rollback()
                raise

    async def _validate_projected_support_invariant_unlocked(
        self,
        plan: LifecyclePlan,
    ) -> None:
        """Fail closed when committed source support is not current, stable lineage.

        A pending Review intentionally preserves only its exact incumbent edge
        while a human decides, as long as the Source Unit revision of the Plan
        that staged it remains current. An insufficient assessment may also
        preserve the exact old Support recorded on this Plan's KEEP decision.
        Unrelated historical Support cannot block a non-destructive write; a
        destructive write that depends on stale Support in another Source Unit
        is deferred until that Unit's revision commits. Stale Support that the
        Plan of the other Unit's current revision kept by a skipped KEEP is
        that Unit's settled state and does not defer. Newly activated Memories
        and new attachments still need current Unit support.
        """

        created_ids = {
            mutation.memory_id
            for mutation in plan.mutations
            if mutation.mutation_type is LifecycleMutationType.CREATE_MEMORY
        }
        candidate_ids = (
            set(plan.coverage_proof.mandatory_incumbent_ids)
            | created_ids
            | {
                mutation.memory_id
                for mutation in plan.mutations
                if mutation.mutation_type is LifecycleMutationType.ATTACH_SUPPORT
            }
        )
        contested = await self._durable_pending_review_contested_supports_unlocked(
            source_id=plan.scope.source_id,
            memory_ids=candidate_ids,
        )
        all_deferred_blockers: list[ProjectedLifecycleBlocker] = []
        for memory_id in sorted(candidate_ids):
            async with self.db.execute(
                "SELECT status FROM memories WHERE id = ?",
                (memory_id,),
            ) as cursor:
                memory = await cursor.fetchone()
            if memory is None or memory["status"] != "active":
                continue
            supports = await self.db.execute_fetchall(
                """SELECT msa.evidence_unit_id, eu.source_id AS evidence_source_id,
                          eu.source_lineage_id, eu.doc_revision_id,
                          su.source_id AS unit_source_id,
                          su.current_revision_id AS current_unit_revision_id,
                          COUNT(er.id) AS supporting_part_count,
                          SUM(CASE WHEN er.role = 'primary' THEN 1 ELSE 0 END)
                              AS primary_count,
                          SUM(CASE WHEN er.observation_revision_id != so.current_revision_id
                                   THEN 1 ELSE 0 END) AS stale_part_count,
                          SUM(CASE WHEN so.id IS NULL
                                     OR sor.id IS NULL
                                     OR sor.observation_id != er.observation_id
                                     OR so.source_id != eu.source_id
                                     OR so.source_unit_id != eu.source_lineage_id
                                   THEN 1 ELSE 0 END) AS broken_lineage_part_count,
                          CASE WHEN EXISTS (
                              SELECT 1 FROM memory_sources ms
                               WHERE ms.memory_id = msa.memory_id
                                 AND ms.source_id = msa.source_id
                                 AND ms.doc_id = eu.doc_id
                          ) THEN 1 ELSE 0 END AS has_source_provenance
                   FROM memory_unit_support_assertions msa
                   LEFT JOIN evidence_units eu ON eu.id = msa.evidence_unit_id
                   LEFT JOIN source_units su ON su.id = eu.source_lineage_id
                   LEFT JOIN evidence_references er
                     ON er.evidence_unit_id = msa.evidence_unit_id
                    AND er.role IN ('primary', 'required')
                   LEFT JOIN source_observations so ON so.id = er.observation_id
                   LEFT JOIN source_observation_revisions sor
                     ON sor.id = er.observation_revision_id
                  WHERE msa.memory_id = ? AND msa.source_id = ? AND msa.active = 1
                  GROUP BY msa.evidence_unit_id, eu.source_id,
                           eu.source_lineage_id, eu.doc_revision_id,
                           su.source_id, su.current_revision_id""",
                (memory_id, plan.scope.source_id),
            )
            accepted = []
            current_scope_count = 0
            deferred_blockers: list[ProjectedLifecycleBlocker] = []
            invalid_support = False
            requires_complete_support = plan_requires_complete_current_support(
                plan,
                memory_id,
            )
            for support in supports:
                structurally_valid = (
                    support["evidence_source_id"] == plan.scope.source_id
                    and support["unit_source_id"] == plan.scope.source_id
                    and int(support["primary_count"] or 0) == 1
                    and int(support["supporting_part_count"] or 0) >= 1
                    and int(support["broken_lineage_part_count"] or 0) == 0
                    and int(support["has_source_provenance"] or 0) == 1
                )
                current = (
                    structurally_valid
                    and int(support["stale_part_count"] or 0) == 0
                )
                if current and support["source_lineage_id"] == plan.scope.source_unit_id:
                    current_scope_count += 1
                contested_edge = RetainedSupportEdge(
                    memory_id=memory_id,
                    source_id=plan.scope.source_id,
                    source_unit_id=str(support["source_lineage_id"]),
                    evidence_unit_id=str(support["evidence_unit_id"]),
                )
                unrelated_cross_unit_support = (
                    structurally_valid
                    and support["source_lineage_id"]
                    != plan.scope.source_unit_id
                )
                skipped = structurally_valid and plan_skips_support_revalidation(
                    plan, memory_id,
                    source_unit_id=str(support["source_lineage_id"]),
                    support_id=str(support["evidence_unit_id"]),
                )
                if current or skipped or (structurally_valid and contested_edge in contested):
                    accepted.append(support)
                elif unrelated_cross_unit_support and not requires_complete_support:
                    accepted.append(support)
                elif unrelated_cross_unit_support:
                    deferred_blockers.append(
                        ProjectedLifecycleBlocker(
                            memory_id=memory_id,
                            source_unit_id=str(support["source_lineage_id"]),
                            evidence_unit_id=str(support["evidence_unit_id"]),
                            supported_unit_revision_id=str(
                                support["doc_revision_id"]
                            ),
                            current_unit_revision_id=str(
                                support["current_unit_revision_id"]
                            ),
                        )
                    )
                else:
                    invalid_support = True
            if memory_id in created_ids and current_scope_count == 0:
                raise ProjectedSupportInvariantError(
                    f"projected lifecycle activated Memory without complete Unit support: {memory_id}"
                )
            if invalid_support:
                raise ProjectedSupportInvariantError(
                    f"projected lifecycle left stale or incomplete Unit support: {memory_id}"
                )
            if deferred_blockers:
                all_deferred_blockers.extend(deferred_blockers)
        if all_deferred_blockers:
            settled = await self._current_revision_skipped_supports_unlocked(
                source_id=plan.scope.source_id,
                source_unit_ids={
                    blocker.source_unit_id for blocker in all_deferred_blockers
                },
            )
            all_deferred_blockers = [
                blocker
                for blocker in all_deferred_blockers
                if RetainedSupportEdge(
                    memory_id=blocker.memory_id,
                    source_id=plan.scope.source_id,
                    source_unit_id=blocker.source_unit_id,
                    evidence_unit_id=blocker.evidence_unit_id,
                )
                not in settled
            ]
        if all_deferred_blockers:
            raise ProjectedLifecycleDeferredError(
                "projected lifecycle depends on stale cross-Unit Support",
                all_deferred_blockers,
            )

    async def _current_revision_skipped_supports_unlocked(
        self,
        *,
        source_id: str,
        source_unit_ids: set[str],
    ) -> frozenset[RetainedSupportEdge]:
        """Load the old Support each Memory's latest current-revision decision kept skipped.

        Every applied Plan on a Unit's current revision, including a Review's
        approval Plan that decides one incumbent, is folded in apply order, so
        each Memory keeps only the skipped Support of its latest decision.
        """

        ordered_unit_ids = sorted(source_unit_ids)
        if not ordered_unit_ids:
            return frozenset()
        placeholders = ", ".join("?" for _ in ordered_unit_ids)
        rows = await self.db.execute_fetchall(
            f"""SELECT lp.source_unit_id, lp.payload_json
                  FROM lifecycle_plans lp
                  JOIN source_units su ON su.id = lp.source_unit_id
                 WHERE lp.status = 'applied'
                   AND lp.source_id = ?
                   AND su.source_id = lp.source_id
                   AND lp.target_unit_revision_id = su.current_revision_id
                   AND lp.source_unit_id IN ({placeholders})
                 ORDER BY lp.applied_at, lp.id""",
            (source_id, *ordered_unit_ids),
        )
        latest: dict[tuple[str, str], frozenset[RetainedSupportEdge]] = {}
        for row in rows:
            payload = json.loads(row["payload_json"])
            if not isinstance(payload, Mapping):
                raise ValueError("applied lifecycle plan requires a payload object")
            source_unit_id = str(row["source_unit_id"])
            decided = skipped_supports_by_memory_from_plan_payload(
                payload,
                source_id=source_id,
                source_unit_id=source_unit_id,
            )
            for memory_id, skipped in decided.items():
                latest[(source_unit_id, memory_id)] = skipped
        return frozenset(edge for skipped in latest.values() for edge in skipped)

    async def _durable_pending_review_contested_supports_unlocked(
        self,
        *,
        source_id: str,
        memory_ids: set[str],
    ) -> frozenset[RetainedSupportEdge]:
        """Load exact contested edges from previously applied pending Reviews."""

        ordered_memory_ids = sorted(memory_ids)
        if not ordered_memory_ids:
            return frozenset()
        placeholders = ", ".join("?" for _ in ordered_memory_ids)
        rows = await self.db.execute_fetchall(
            f"""SELECT lr.incumbent_memory_id,
                       lp.source_id AS plan_source_id,
                       lp.source_unit_id AS plan_source_unit_id,
                       lr.staged_evidence_json
                  FROM lifecycle_reviews lr
                  JOIN lifecycle_plans lp ON lp.id = lr.lifecycle_plan_id
                  JOIN source_units su ON su.id = lp.source_unit_id
                 WHERE lr.status = 'pending'
                   AND lp.status = 'applied'
                   AND lp.source_id = ?
                   AND su.source_id = lp.source_id
                   AND lp.target_unit_revision_id = su.current_revision_id
                   AND lr.incumbent_memory_id IN ({placeholders})""",
            (source_id, *ordered_memory_ids),
        )
        contested: set[RetainedSupportEdge] = set()
        for row in rows:
            staged = json.loads(row["staged_evidence_json"] or "{}")
            if not isinstance(staged, Mapping):
                raise ValueError("pending lifecycle review requires staged_evidence")
            contested.update(
                contested_supports_from_staged_evidence(
                    incumbent_memory_id=row["incumbent_memory_id"],
                    source_id=row["plan_source_id"],
                    source_unit_id=row["plan_source_unit_id"],
                    staged_evidence=staged,
                )
            )
        return frozenset(contested)

    async def _stage_lifecycle_evidence_unlocked(
        self,
        plan: LifecyclePlan,
        *,
        now: str,
    ) -> None:
        """Stage revision-pinned Evidence inside the Lifecycle Plan transaction."""

        for unit in plan.evidence_units:
            await self.db.execute(
                """INSERT INTO evidence_units (
                    id, source_id, doc_id, doc_revision_id, source_type, client,
                    repo_identifier, source_anchor, source_lineage_id,
                    source_metadata_json, project_key, visibility, owner_user_id,
                    observed_at, extractor_run_id, access_context_hash, content,
                    excerpt, evidence_provenance, part_set_digest,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    observed_at=excluded.observed_at,
                    access_context_hash=excluded.access_context_hash,
                    updated_at=excluded.updated_at""",
                (
                    unit.id,
                    unit.source_id,
                    unit.doc_id,
                    unit.doc_revision_id,
                    unit.source_type,
                    unit.client,
                    unit.repo_identifier,
                    unit.source_anchor,
                    unit.source_lineage_id,
                    json.dumps(dict(unit.source_metadata), sort_keys=True),
                    normalize_project_key(unit.project_key),
                    unit.visibility,
                    unit.owner_user_id,
                    unit.observed_at,
                    unit.extractor_run_id,
                    unit.access_context_hash,
                    unit.content,
                    unit.excerpt,
                    unit.evidence_provenance.value,
                    unit.part_set_digest,
                    now,
                    now,
                ),
            )
        for reference in plan.evidence_references:
            anchor = reference.anchor
            await self.db.execute(
                """INSERT OR IGNORE INTO evidence_references (
                    id, evidence_unit_id, role, part_kind, anchor_kind,
                    observation_id, observation_revision_id, fragment_id,
                    range_start, range_end, raw_content_sha256,
                    presentation_sha256, excerpt, artifact_metadata_json,
                    created_at, text_view_json, display_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    reference.id,
                    (
                        None
                        if reference.role is EvidenceRole.CONTEXT
                        else reference.evidence_unit_id
                    ),
                    reference.role.value,
                    reference.kind.value if reference.kind is not None else None,
                    anchor.kind.value,
                    anchor.observation_id,
                    anchor.observation_revision_id,
                    anchor.fragment_id,
                    anchor.range_start,
                    anchor.range_end,
                    reference.raw_content_sha256,
                    reference.presentation_sha256,
                    reference.excerpt,
                    json.dumps(
                        dict(reference.artifact_metadata),
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    now,
                            json.dumps(reference.text_view.payload(), sort_keys=True, separators=(",", ":")) if reference.text_view else None,
                            reference.display_text,
                ),
            )
            if reference.role is EvidenceRole.CONTEXT:
                assert reference.evidence_unit_id is not None
                await self.db.execute(
                    """INSERT INTO evidence_context_associations (
                           id, evidence_unit_id, evidence_reference_id,
                           active, created_at, updated_at, removed_at
                       ) VALUES (?, ?, ?, 1, ?, ?, NULL)
                       ON CONFLICT(evidence_unit_id, evidence_reference_id)
                       DO UPDATE SET active = 1,
                                     updated_at = excluded.updated_at,
                                     removed_at = NULL""",
                    (
                        evidence_context_association_id(
                            reference.evidence_unit_id,
                            str(reference.id),
                        ),
                        reference.evidence_unit_id,
                        reference.id,
                        now,
                        now,
                    ),
                )
        for unit in plan.evidence_units:
            desired_context_ids = tuple(
                str(reference.id)
                for reference in plan.evidence_references
                if reference.role is EvidenceRole.CONTEXT
                and reference.evidence_unit_id == unit.id
            )
            if desired_context_ids:
                placeholders = ", ".join("?" for _ in desired_context_ids)
                await self.db.execute(
                    f"""UPDATE evidence_context_associations
                           SET active = 0, updated_at = ?, removed_at = ?
                         WHERE evidence_unit_id = ? AND active = 1
                           AND evidence_reference_id NOT IN ({placeholders})""",
                    (now, now, unit.id, *desired_context_ids),
                )
            else:
                await self.db.execute(
                    """UPDATE evidence_context_associations
                          SET active = 0, updated_at = ?, removed_at = ?
                        WHERE evidence_unit_id = ? AND active = 1""",
                    (now, now, unit.id),
                )

    async def _apply_lifecycle_mutation_unlocked(
        self,
        plan_id: str,
        mutation,
        *,
        source_unit_id: str,
        now: str,
    ) -> None:
        mutation_type = mutation.mutation_type
        if mutation_type is LifecycleMutationType.CREATE_MEMORY:
            raw = mutation.payload.get("memory")
            if not isinstance(raw, Mapping):
                raise ValueError("create_memory mutation requires memory payload")
            content = str(raw.get("content") or "")
            memory = Memory(
                id=mutation.memory_id,
                memory_type=str(raw.get("memory_type") or "fact"),
                content=content,
                content_hash=str(raw.get("content_hash") or content_hash(content)),
                visibility=str(raw.get("visibility") or "workspace"),
                owner_user_id=raw.get("owner_user_id") if isinstance(raw.get("owner_user_id"), str) else None,
                project_key=raw.get("project_key") if isinstance(raw.get("project_key"), str) else None,
                repo_identifier=raw.get("repo_identifier") if isinstance(raw.get("repo_identifier"), str) else None,
                entity_refs=[str(value) for value in raw.get("entity_refs", [])],
                valid_from=_parse_date(raw.get("valid_from")),
                valid_until=_parse_date(raw.get("valid_until")),
            )
            await self._insert_memory_unlocked(memory)
            await self._link_memory_entities_unlocked(
                memory.id,
                [int(value) for value in raw.get("entity_ids", [])],
            )
            await self._rebuild_memory_fts_unlocked(
                memory.id,
                search_visible_statuses=set(allowed_search_statuses()),
            )
            document_source = raw.get("document_source")
            if isinstance(document_source, Mapping):
                doc_id = document_source.get("doc_id")
                source_type = document_source.get("source_type")
                if not isinstance(doc_id, str) or not doc_id:
                    raise ValueError("create_memory document_source requires doc_id")
                if not isinstance(source_type, str) or not source_type:
                    raise ValueError("create_memory document_source requires source_type")
                await self._add_memory_source_unlocked(
                    memory.id,
                    doc_id,
                    source_type,
                    (str(document_source.get("excerpt")) if document_source.get("excerpt") is not None else None),
                    source_id=mutation.source_id,
                    source_updated_at=_parse_dt(document_source.get("source_updated_at")),
                )
            await self._enqueue_lifecycle_vector_task_unlocked(
                plan_id,
                memory.id,
                LifecycleVectorOperation.UPSERT,
                now=now,
            )
            return
        if mutation_type is LifecycleMutationType.ATTACH_SUPPORT:
            access_hash = mutation.payload.get("access_context_hash")
            if not isinstance(access_hash, str) or not access_hash:
                raise ValueError("attach_support mutation requires access_context_hash")
            for evidence_unit_id in mutation.evidence_unit_ids:
                async with self.db.execute(
                    """SELECT source_id, doc_id, source_type, excerpt, observed_at
                       FROM evidence_units WHERE id = ?""",
                    (evidence_unit_id,),
                ) as cursor:
                    unit = await cursor.fetchone()
                if unit is None or unit["source_id"] != mutation.source_id:
                    raise ValueError("attach_support Evidence Unit belongs to another source")
                assertion = MemoryUnitSupportAssertion(
                    id=memory_unit_support_assertion_id(
                        memory_id=mutation.memory_id,
                        evidence_unit_id=evidence_unit_id,
                        source_id=mutation.source_id,
                        access_context_hash=access_hash,
                    ),
                    memory_id=mutation.memory_id,
                    evidence_unit_id=evidence_unit_id,
                    source_id=mutation.source_id,
                    access_context_hash=access_hash,
                    created_at=now,
                )
                await self._insert_memory_unit_support_unlocked(assertion)
                await self.db.execute(
                    "UPDATE memory_unit_support_assertions SET validation_plan_id = ? "
                    "WHERE id = ? AND EXISTS (SELECT 1 FROM lifecycle_plans "
                    "WHERE id = ? AND target_unit_revision_id IS NOT NULL)",
                    (plan_id, assertion.id, plan_id),
                )
                await self._corroborate_memory_unlocked(
                    mutation.memory_id,
                    str(unit["doc_id"]),
                    str(unit["source_type"]),
                    unit["excerpt"],
                    source_id=mutation.source_id,
                    support_kind="corroborated",
                    source_updated_at=_parse_dt(mutation.payload.get("source_updated_at")),
                )
            return
        if mutation_type is LifecycleMutationType.REMOVE_SUPPORT:
            placeholders = ", ".join("?" for _ in mutation.evidence_unit_ids)
            rows = await self.db.execute_fetchall(
                f"""SELECT msa.evidence_unit_id, eu.source_lineage_id, eu.doc_id
                     FROM memory_unit_support_assertions msa
                     JOIN evidence_units eu ON eu.id = msa.evidence_unit_id
                    WHERE msa.memory_id = ? AND msa.source_id = ? AND msa.active = 1
                      AND msa.evidence_unit_id IN ({placeholders})""",
                (
                    mutation.memory_id,
                    mutation.source_id,
                    *mutation.evidence_unit_ids,
                ),
            )
            if len(rows) != len(set(mutation.evidence_unit_ids)):
                raise ValueError("remove_support did not match complete active Evidence Units")
            if any(str(row["source_lineage_id"]) != source_unit_id for row in rows):
                raise ValueError("remove_support Evidence Unit belongs to another Source Unit")
            support_doc_ids = {
                str(row["doc_id"]) for row in rows if row["doc_id"]
            }
            cursor = await self.db.execute(
                f"""UPDATE memory_unit_support_assertions
                       SET active = 0, removed_at = ?
                     WHERE memory_id = ? AND source_id = ? AND active = 1
                       AND evidence_unit_id IN ({placeholders})""",
                (
                    now,
                    mutation.memory_id,
                    mutation.source_id,
                    *mutation.evidence_unit_ids,
                ),
            )
            if cursor.rowcount != len(set(mutation.evidence_unit_ids)):
                raise ValueError("remove_support did not remove complete Evidence Units")
            for document_id in sorted(support_doc_ids):
                await self.db.execute(
                    """DELETE FROM memory_sources
                        WHERE memory_id = ? AND doc_id = ? AND source_id = ?
                          AND NOT EXISTS (
                              SELECT 1 FROM memory_unit_support_assertions msa
                              JOIN evidence_units eu ON eu.id = msa.evidence_unit_id
                              WHERE msa.memory_id = memory_sources.memory_id
                                AND msa.source_id = memory_sources.source_id
                                AND msa.active = 1
                                AND eu.doc_id = memory_sources.doc_id
                          )""",
                    (mutation.memory_id, document_id, mutation.source_id),
                )
                await self._refresh_memory_metadata_fts_unlocked(
                    mutation.memory_id,
                    document_id,
                )
            return
        if mutation_type is LifecycleMutationType.SUPERSEDE_MEMORY:
            assert mutation.replacement_memory_id is not None
            async with self.db.execute(
                """SELECT 1 FROM memory_unit_support_assertions
                    WHERE memory_id = ? AND active = 1 LIMIT 1""",
                (mutation.memory_id,),
            ) as cursor:
                if await cursor.fetchone() is not None:
                    raise ValueError("cannot supersede Memory while active support remains")
            async with self.db.execute(
                "SELECT 1 FROM memories WHERE id = ?",
                (mutation.replacement_memory_id,),
            ) as cursor:
                if await cursor.fetchone() is None:
                    raise ValueError("supersede replacement Memory does not exist in plan")
            cursor = await self.db.execute(
                """UPDATE memories SET status = 'superseded', superseded_by = ?,
                    valid_until = ?, superseded_at = ?, replacement_reason = ?,
                    replacement_kind = ?, updated_at = ?
                    WHERE id = ? AND status = 'active'""",
                (
                    mutation.replacement_memory_id,
                    _today_iso(),
                    now,
                    str(mutation.payload.get("reason") or "authoritative source replacement"),
                    str(mutation.payload.get("replacement_kind") or "supersession"),
                    now,
                    mutation.memory_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("supersede Memory stale guard failed")
            await self._stale_pending_reviews_unlocked(
                (mutation.memory_id,),
                now=now,
            )
            await self._rebuild_memory_fts_unlocked(
                mutation.memory_id,
                search_visible_statuses=set(allowed_search_statuses()),
            )
            await self._enqueue_lifecycle_vector_task_unlocked(
                plan_id,
                mutation.memory_id,
                LifecycleVectorOperation.DELETE,
                now=now,
            )
            return
        if mutation_type is LifecycleMutationType.RETIRE_MEMORY:
            async with self.db.execute(
                """SELECT 1 FROM memory_unit_support_assertions
                    WHERE memory_id = ? AND active = 1 LIMIT 1""",
                (mutation.memory_id,),
            ) as cursor:
                if await cursor.fetchone() is not None:
                    raise ValueError("cannot retire Memory while active support remains")
            cursor = await self.db.execute(
                """UPDATE memories SET status = 'retired', retirement_reason = ?,
                    retired_at = ?, valid_until = ?, updated_at = ?
                    WHERE id = ? AND status = 'active'""",
                (
                    str(mutation.payload.get("reason") or "support_removed"),
                    now,
                    _today_iso(),
                    now,
                    mutation.memory_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("retire Memory stale guard failed")
            await self._stale_pending_reviews_unlocked(
                (mutation.memory_id,),
                now=now,
            )
            await self._rebuild_memory_fts_unlocked(
                mutation.memory_id,
                search_visible_statuses=set(allowed_search_statuses()),
            )
            await self._enqueue_lifecycle_vector_task_unlocked(
                plan_id,
                mutation.memory_id,
                LifecycleVectorOperation.DELETE,
                now=now,
            )
            return
        if mutation_type is LifecycleMutationType.RESOLVE_REVIEW:
            review_id = mutation.payload.get("review_id")
            status = mutation.payload.get("status")
            if not isinstance(review_id, str) or not review_id:
                raise ValueError("resolve_review mutation requires review_id")
            if status not in {
                LifecycleReviewStatus.APPROVED.value,
                LifecycleReviewStatus.REJECTED.value,
                LifecycleReviewStatus.STALE.value,
            }:
                raise ValueError(f"lifecycle review cannot be resolved as {status}")
            cursor = await self.db.execute(
                "UPDATE lifecycle_reviews SET status = ?, resolved_at = ?, "
                "reviewer = ?, review_note = ? "
                "WHERE id = ? AND incumbent_memory_id = ? AND status = 'pending'",
                (
                    status,
                    now,
                    mutation.payload.get("reviewer"),
                    mutation.payload.get("review_note"),
                    review_id,
                    mutation.memory_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"lifecycle review resolution stale guard failed: {review_id}")
            return
        if mutation_type is LifecycleMutationType.REFRESH_MEMORY_INDEX:
            async with self.db.execute(
                "SELECT 1 FROM memories WHERE id = ? AND status = 'active'",
                (mutation.memory_id,),
            ) as cursor:
                if await cursor.fetchone() is None:
                    raise ValueError("refresh_memory_index requires an active Memory")
            await self._enqueue_lifecycle_vector_task_unlocked(
                plan_id,
                mutation.memory_id,
                LifecycleVectorOperation.UPSERT,
                now=now,
            )
            return
        raise ValueError(f"unsupported lifecycle mutation: {mutation_type.value}")

    async def _stale_pending_reviews_unlocked(
        self,
        memory_ids: Sequence[str],
        *,
        now: str,
    ) -> None:
        """Close all review work whose decision target became terminal."""
        unique_ids = tuple(sorted(set(memory_ids)))
        if not unique_ids:
            return
        placeholders = ", ".join("?" for _ in unique_ids)
        await self.db.execute(
            f"""UPDATE memory_reviews
                   SET status = 'stale', resolved_at = COALESCE(resolved_at, ?)
                 WHERE status = 'pending'
                   AND (
                       incumbent_memory_id IN ({placeholders})
                       OR challenger_memory_id IN ({placeholders})
                       OR id IN (
                           SELECT review_id
                             FROM memory_review_related_challengers
                            WHERE challenger_memory_id IN ({placeholders})
                       )
                   )""",
            (now, *unique_ids, *unique_ids, *unique_ids),
        )
        await self.db.execute(
            f"""UPDATE lifecycle_reviews
                   SET status = 'stale', resolved_at = COALESCE(resolved_at, ?)
                 WHERE status = 'pending'
                   AND incumbent_memory_id IN ({placeholders})
                   AND incumbent_memory_id IN (
                       SELECT id FROM memories
                        WHERE status IN ('retired', 'superseded')
                   )""",
            (now, *unique_ids),
        )

    async def _enqueue_lifecycle_vector_task_unlocked(
        self,
        plan_id: str,
        memory_id: str,
        operation: LifecycleVectorOperation,
        *,
        now: str,
    ) -> None:
        task_id = (
            "lvout-" + hashlib.sha256(f"{plan_id}\x1f{memory_id}\x1f{operation.value}".encode("utf-8")).hexdigest()[:20]
        )
        await self.db.execute(
            """INSERT OR IGNORE INTO lifecycle_vector_outbox (
                   id, lifecycle_plan_id, memory_id, operation, status,
                   attempts, error, created_at, updated_at
               ) VALUES (?, ?, ?, ?, 'pending', 0, NULL, ?, ?)""",
            (task_id, plan_id, memory_id, operation.value, now, now),
        )

    async def _enqueue_review_vector_task_unlocked(
        self,
        review_id: str,
        memory_id: str,
        operation: LifecycleVectorOperation,
        *,
        now: str,
    ) -> None:
        task_id = (
            "rvout-"
            + hashlib.sha256(f"{review_id}\x1f{memory_id}\x1f{operation.value}".encode("utf-8")).hexdigest()[:20]
        )
        await self.db.execute(
            """INSERT OR IGNORE INTO review_vector_outbox (
                   id, review_id, memory_id, operation, status,
                   attempts, error, next_attempt_at, created_at, updated_at
               ) VALUES (?, ?, ?, ?, 'pending', 0, NULL, NULL, ?, ?)""",
            (task_id, review_id, memory_id, operation.value, now, now),
        )

    async def _enqueue_relation_discovery_work_unlocked(
        self,
        lifecycle_plan_id: str,
        request: RelationDiscoveryRequest,
        *,
        now: str,
    ) -> None:
        await self.db.execute(
            """INSERT OR IGNORE INTO relation_discovery_work (
                   id, lifecycle_plan_id, memory_id, expected_content_hash,
                   source_id, source_unit_id, source_unit_revision_id, doc_id,
                   actor_user_id, entity_ids_json, status, attempts,
                   lease_owner, lease_token, lease_until, error,
                   created_at, updated_at, completed_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0,
                         NULL, NULL, NULL, NULL, ?, ?, NULL)""",
            (
                request.id,
                lifecycle_plan_id,
                request.memory_id,
                request.expected_content_hash,
                request.source_id,
                request.source_unit_id,
                request.source_unit_revision_id,
                request.doc_id,
                request.actor_user_id,
                json.dumps(list(request.entity_ids)),
                now,
                now,
            ),
        )

    async def get_lifecycle_plan_payload(self, lifecycle_plan_id: str) -> Mapping[str, object] | None:
        async with self.db.execute(
            "SELECT payload_json FROM lifecycle_plans WHERE id = ?", (lifecycle_plan_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return json.loads(row["payload_json"]) if row is not None else None

    async def get_lifecycle_review(self, review_id: str) -> LifecycleReview | None:
        async with self.db.execute(
            "SELECT lr.*, lp.source_id AS source_id FROM lifecycle_reviews lr "
            "JOIN lifecycle_plans lp ON lp.id = lr.lifecycle_plan_id WHERE lr.id = ?",
            (review_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_lifecycle_review(row) if row is not None else None

    async def list_lifecycle_reviews(
        self,
        source_id: str | None = None,
        *,
        status: LifecycleReviewStatus | None = None,
        limit: int | None = None,
        offset: int = 0,
        newest_first: bool = False,
    ) -> list[LifecycleReview]:
        if offset < 0:
            raise ValueError("lifecycle review offset must not be negative")
        if limit is not None and limit < 1:
            raise ValueError("lifecycle review limit must be positive")
        if limit is None and offset:
            raise ValueError("lifecycle review offset requires a limit")

        conditions: list[str] = []
        params: list[object] = []
        if source_id is not None:
            conditions.append("lp.source_id = ?")
            params.append(source_id)
        if status is not None:
            conditions.append("lr.status = ?")
            params.append(status.value)
        direction = "DESC" if newest_first else "ASC"
        query = (
            "SELECT lr.*, lp.source_id AS source_id FROM lifecycle_reviews lr "
            "JOIN lifecycle_plans lp ON lp.id = lr.lifecycle_plan_id"
        )
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += f" ORDER BY lr.created_at {direction}, lr.id {direction}"
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        rows = await self.db.execute_fetchall(
            query,
            tuple(params),
        )
        return [self._row_to_lifecycle_review(row) for row in rows]

    async def list_lifecycle_review_queue_entries(
        self,
        source_id: str | None = None,
        *,
        status: LifecycleReviewStatus | None = None,
        memory_ids: Sequence[str] | None = None,
    ) -> list[LifecycleReviewQueueEntry]:
        """Every matching Lifecycle Review, newest first, without its staged evidence.

        The candidate Memory is read from the staged evidence inside the query,
        so the evidence itself never leaves the database.
        """

        if memory_ids is not None:
            ids = tuple(dict.fromkeys(memory_id for memory_id in memory_ids if memory_id))
            if not ids:
                return []
            if len(ids) > STORAGE_BIND_CHUNK_SIZE:
                by_id: dict[str, LifecycleReviewQueueEntry] = {}
                for offset in range(0, len(ids), STORAGE_BIND_CHUNK_SIZE):
                    entries = await self.list_lifecycle_review_queue_entries(
                        source_id, status=status, memory_ids=ids[offset : offset + STORAGE_BIND_CHUNK_SIZE],
                    )
                    by_id.update((entry.id, entry) for entry in entries)
                return sorted(by_id.values(), key=lambda entry: (entry.created_at or "", entry.id), reverse=True)
        conditions: list[str] = []
        params: list[object] = [f"$.{LIFECYCLE_REVIEW_CANDIDATE_KEY}"]
        if source_id is not None:
            conditions.append("lp.source_id = ?")
            params.append(source_id)
        if status is not None:
            conditions.append("lr.status = ?")
            params.append(status.value)
        if memory_ids is not None:
            placeholders = ", ".join("?" for _ in ids)
            conditions.append(f"lr.incumbent_memory_id IN ({placeholders})")
            params.extend(ids)
        query = (
            "SELECT lr.id, lr.status, lr.incumbent_memory_id, lr.created_at, lp.source_id AS source_id, "
            "json_extract(lr.staged_evidence_json, ?) AS candidate_memory_id "
            "FROM lifecycle_reviews lr JOIN lifecycle_plans lp ON lp.id = lr.lifecycle_plan_id"
        )
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY lr.created_at DESC, lr.id DESC"
        rows = await self.db.execute_fetchall(query, tuple(params))
        return [
            LifecycleReviewQueueEntry(
                id=row["id"],
                status=LifecycleReviewStatus(row["status"]),
                incumbent_memory_id=row["incumbent_memory_id"],
                candidate_memory_id=lifecycle_review_candidate_memory_id(
                    {LIFECYCLE_REVIEW_CANDIDATE_KEY: row["candidate_memory_id"]}
                ),
                source_id=row["source_id"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    async def list_lifecycle_reviews_by_ids(self, review_ids: Sequence[str]) -> list[LifecycleReview]:
        """The Lifecycle Reviews with these ids, in the order given; unknown ids are left out."""

        ordered_ids = tuple(dict.fromkeys(str(review_id) for review_id in review_ids if review_id))
        by_id: dict[str, LifecycleReview] = {}
        for offset in range(0, len(ordered_ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ordered_ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self.db.execute_fetchall(
                "SELECT lr.*, lp.source_id AS source_id FROM lifecycle_reviews lr "
                f"JOIN lifecycle_plans lp ON lp.id = lr.lifecycle_plan_id WHERE lr.id IN ({placeholders})",
                chunk,
            )
            for row in rows:
                review = self._row_to_lifecycle_review(row)
                by_id[review.id] = review
        return [by_id[review_id] for review_id in ordered_ids if review_id in by_id]

    async def count_lifecycle_reviews(
        self,
        source_id: str | None = None,
        *,
        status: LifecycleReviewStatus | None = None,
    ) -> int:
        conditions: list[str] = []
        params: list[object] = []
        if source_id is not None:
            conditions.append("lp.source_id = ?")
            params.append(source_id)
        if status is not None:
            conditions.append("lr.status = ?")
            params.append(status.value)
        query = "SELECT COUNT(*) FROM lifecycle_reviews lr JOIN lifecycle_plans lp ON lp.id = lr.lifecycle_plan_id"
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        async with self.db.execute(query, tuple(params)) as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def resolve_lifecycle_review(
        self,
        review_id: str,
        status: LifecycleReviewStatus,
        *,
        reviewer: str | None = None,
        review_note: str | None = None,
    ) -> LifecycleReview:
        if status not in {LifecycleReviewStatus.REJECTED, LifecycleReviewStatus.STALE}:
            raise ValueError("direct lifecycle review resolution must be rejected or stale")
        async with self._write_lock:
            cursor = await self.db.execute(
                "UPDATE lifecycle_reviews SET status = ?, resolved_at = ?, reviewer = ?, review_note = ? "
                "WHERE id = ? AND status = 'pending'",
                (status.value, _now_iso(), reviewer, review_note, review_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("lifecycle review is not pending")
            await self.db.commit()
        review = await self.get_lifecycle_review(review_id)
        assert review is not None
        return review

    async def list_lifecycle_vector_tasks(
        self,
        *,
        source_id: str | None = None,
        lifecycle_plan_id: str | None = None,
        limit: int = 100,
    ) -> list[LifecycleVectorTask]:
        conditions = "WHERE lvo.status IN ('pending', 'failed')"
        params: list[object] = []
        if source_id is not None:
            conditions += " AND lp.source_id = ?"
            params.append(source_id)
        if lifecycle_plan_id is not None:
            conditions += " AND lvo.lifecycle_plan_id = ?"
            params.append(lifecycle_plan_id)
        selects = [
            f"""SELECT lvo.id, lvo.lifecycle_plan_id, lvo.memory_id,
                       lvo.operation, lvo.status, lvo.attempts, lvo.error,
                       lvo.created_at, lvo.updated_at
                  FROM lifecycle_vector_outbox lvo
                  JOIN lifecycle_plans lp ON lp.id = lvo.lifecycle_plan_id
                  {conditions}"""
        ]
        if lifecycle_plan_id is None:
            deletion_conditions = "WHERE status IN ('pending', 'failed')"
            if source_id is not None:
                deletion_conditions += " AND source_id = ?"
                params.append(source_id)
            selects.append(
                f"""SELECT id, 'source-delete:' || source_id AS lifecycle_plan_id,
                           memory_id, 'delete' AS operation, status, attempts,
                           error, created_at, updated_at
                      FROM source_deletion_vector_outbox
                      {deletion_conditions}"""
            )
        params.append(limit)
        rows = await self.db.execute_fetchall(
            "SELECT * FROM (" + " UNION ALL ".join(selects) + ") "
            "ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, "
            "CASE status WHEN 'failed' THEN updated_at ELSE created_at END, id LIMIT ?",
            tuple(params),
        )
        return [
            LifecycleVectorTask(
                id=row["id"],
                lifecycle_plan_id=row["lifecycle_plan_id"],
                memory_id=row["memory_id"],
                operation=LifecycleVectorOperation(row["operation"]),
                status=LifecycleVectorTaskStatus(row["status"]),
                attempts=int(row["attempts"]),
                error=row["error"],
            )
            for row in rows
        ]

    async def list_ready_lifecycle_vector_tasks(
        self,
        *,
        source_id: str | None = None,
        lifecycle_plan_id: str | None = None,
        limit: int = 100,
        max_attempts: int,
        now: str | None = None,
    ) -> list[LifecycleVectorTask]:
        if limit < 1 or max_attempts < 1:
            raise ValueError("lifecycle vector readiness requires positive bounds")
        ready_at = now or _now_iso()
        conditions = """WHERE (
            lvo.status = 'pending'
            OR (
                lvo.status = 'failed' AND lvo.attempts < ?
                AND (lvo.next_attempt_at IS NULL OR lvo.next_attempt_at <= ?)
            )
        )"""
        params: list[object] = [max_attempts, ready_at]
        if source_id is not None:
            conditions += " AND lp.source_id = ?"
            params.append(source_id)
        if lifecycle_plan_id is not None:
            conditions += " AND lvo.lifecycle_plan_id = ?"
            params.append(lifecycle_plan_id)
        selects = [
            f"""SELECT lvo.id, lvo.lifecycle_plan_id, lvo.memory_id,
                       lvo.operation, lvo.status, lvo.attempts, lvo.error,
                       lvo.created_at, lvo.updated_at
                  FROM lifecycle_vector_outbox lvo
                  JOIN lifecycle_plans lp ON lp.id = lvo.lifecycle_plan_id
                  {conditions}"""
        ]
        if lifecycle_plan_id is None:
            deletion_conditions = """WHERE (
                status = 'pending'
                OR (
                    status = 'failed' AND attempts < ?
                    AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                )
            )"""
            params.extend((max_attempts, ready_at))
            if source_id is not None:
                deletion_conditions += " AND source_id = ?"
                params.append(source_id)
            selects.append(
                f"""SELECT id, 'source-delete:' || source_id AS lifecycle_plan_id,
                           memory_id, 'delete' AS operation, status, attempts,
                           error, created_at, updated_at
                      FROM source_deletion_vector_outbox
                      {deletion_conditions}"""
            )
        params.append(limit)
        rows = await self.db.execute_fetchall(
            "SELECT * FROM (" + " UNION ALL ".join(selects) + ") "
            "ORDER BY CASE status WHEN 'failed' THEN updated_at ELSE created_at END, id LIMIT ?",
            tuple(params),
        )
        return [
            LifecycleVectorTask(
                id=row["id"],
                lifecycle_plan_id=row["lifecycle_plan_id"],
                memory_id=row["memory_id"],
                operation=LifecycleVectorOperation(row["operation"]),
                status=LifecycleVectorTaskStatus(row["status"]),
                attempts=int(row["attempts"]),
                error=row["error"],
            )
            for row in rows
        ]

    async def complete_lifecycle_vector_task(self, task_id: str) -> None:
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE lifecycle_vector_outbox
                   SET status = 'completed', attempts = attempts + 1,
                       next_attempt_at = NULL, updated_at = ?
                   WHERE id = ? AND status IN ('pending', 'failed')""",
                (_now_iso(), task_id),
            )
            if cursor.rowcount != 1:
                cursor = await self.db.execute(
                    """UPDATE source_deletion_vector_outbox
                       SET status = 'completed', attempts = attempts + 1,
                           next_attempt_at = NULL, updated_at = ?
                       WHERE id = ? AND status IN ('pending', 'failed')""",
                    (_now_iso(), task_id),
                )
            if cursor.rowcount != 1:
                rows = await self.db.execute_fetchall(
                    """SELECT status FROM lifecycle_vector_outbox WHERE id = ?
                       UNION ALL
                       SELECT status FROM source_deletion_vector_outbox WHERE id = ?""",
                    (task_id, task_id),
                )
                if not rows or rows[0]["status"] != "completed":
                    raise ValueError("lifecycle vector task is not pending")
            await self.db.commit()

    async def fail_lifecycle_vector_task(
        self,
        task_id: str,
        error: str,
        *,
        next_attempt_at: str | None = None,
    ) -> None:
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE lifecycle_vector_outbox
                   SET status = 'failed', attempts = attempts + 1,
                       error = COALESCE(error, ?), next_attempt_at = ?, updated_at = ?
                   WHERE id = ? AND status IN ('pending', 'failed')""",
                (error[:4000], next_attempt_at, _now_iso(), task_id),
            )
            if cursor.rowcount != 1:
                cursor = await self.db.execute(
                    """UPDATE source_deletion_vector_outbox
                       SET status = 'failed', attempts = attempts + 1,
                           error = COALESCE(error, ?), next_attempt_at = ?, updated_at = ?
                       WHERE id = ? AND status IN ('pending', 'failed')""",
                    (error[:4000], next_attempt_at, _now_iso(), task_id),
                )
            if cursor.rowcount != 1:
                rows = await self.db.execute_fetchall(
                    """SELECT status FROM lifecycle_vector_outbox WHERE id = ?
                       UNION ALL
                       SELECT status FROM source_deletion_vector_outbox WHERE id = ?""",
                    (task_id, task_id),
                )
                if not rows or rows[0]["status"] != "completed":
                    raise ValueError("lifecycle vector task is not pending")
            await self.db.commit()

    async def list_review_vector_tasks(
        self,
        *,
        review_id: str | None = None,
        limit: int = 100,
    ) -> list[ReviewVectorTask]:
        conditions = "WHERE status IN ('pending', 'failed')"
        params: list[object] = []
        if review_id is not None:
            conditions += " AND review_id = ?"
            params.append(review_id)
        params.append(limit)
        rows = await self.db.execute_fetchall(
            "SELECT * FROM review_vector_outbox "
            + conditions
            + " ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, "
            "CASE status WHEN 'failed' THEN updated_at ELSE created_at END, id LIMIT ?",
            tuple(params),
        )
        return [
            ReviewVectorTask(
                id=str(row["id"]),
                review_id=str(row["review_id"]),
                memory_id=str(row["memory_id"]),
                operation=row["operation"],
                status=row["status"],
                attempts=int(row["attempts"]),
                error=row["error"],
            )
            for row in rows
        ]

    async def list_ready_review_vector_tasks(
        self,
        *,
        review_id: str | None = None,
        limit: int = 100,
        max_attempts: int,
        now: str | None = None,
    ) -> list[ReviewVectorTask]:
        if limit < 1 or max_attempts < 1:
            raise ValueError("Review vector readiness requires positive bounds")
        ready_at = now or _now_iso()
        conditions = """WHERE (
            status = 'pending'
            OR (status = 'failed' AND attempts < ?
                AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
        )"""
        params: list[object] = [max_attempts, ready_at]
        if review_id is not None:
            conditions += " AND review_id = ?"
            params.append(review_id)
        params.append(limit)
        rows = await self.db.execute_fetchall(
            "SELECT * FROM review_vector_outbox "
            + conditions
            + " ORDER BY CASE status WHEN 'failed' THEN updated_at ELSE created_at END, id LIMIT ?",
            tuple(params),
        )
        return [
            ReviewVectorTask(
                id=str(row["id"]),
                review_id=str(row["review_id"]),
                memory_id=str(row["memory_id"]),
                operation=row["operation"],
                status=row["status"],
                attempts=int(row["attempts"]),
                error=row["error"],
            )
            for row in rows
        ]

    async def complete_review_vector_task(self, task_id: str) -> None:
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE review_vector_outbox
                   SET status = 'completed', attempts = attempts + 1,
                       next_attempt_at = NULL, updated_at = ?
                   WHERE id = ? AND status IN ('pending', 'failed')""",
                (_now_iso(), task_id),
            )
            if cursor.rowcount != 1:
                rows = await self.db.execute_fetchall(
                    "SELECT status FROM review_vector_outbox WHERE id = ?",
                    (task_id,),
                )
                if not rows or rows[0]["status"] != "completed":
                    raise ValueError("Review vector task is not pending")
            await self.db.commit()

    async def fail_review_vector_task(
        self,
        task_id: str,
        error: str,
        *,
        next_attempt_at: str | None = None,
    ) -> None:
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE review_vector_outbox
                   SET status = 'failed', attempts = attempts + 1,
                       error = COALESCE(error, ?), next_attempt_at = ?, updated_at = ?
                   WHERE id = ? AND status IN ('pending', 'failed')""",
                (error[:4000], next_attempt_at, _now_iso(), task_id),
            )
            if cursor.rowcount != 1:
                rows = await self.db.execute_fetchall(
                    "SELECT status FROM review_vector_outbox WHERE id = ?",
                    (task_id,),
                )
                if not rows or rows[0]["status"] != "completed":
                    raise ValueError("Review vector task is not pending")
            await self.db.commit()

    def _row_to_lifecycle_review(self, row) -> LifecycleReview:
        return LifecycleReview(
            id=row["id"],
            lifecycle_plan_id=row["lifecycle_plan_id"],
            incumbent_memory_id=row["incumbent_memory_id"],
            status=LifecycleReviewStatus(row["status"]),
            staged_evidence=json.loads(row["staged_evidence_json"] or "{}"),
            reason=row["reason"],
            review_note=row["review_note"],
            reviewer=row["reviewer"],
            created_at=row["created_at"],
            resolved_at=row["resolved_at"],
            source_id=row["source_id"] if "source_id" in row.keys() else None,
        )

