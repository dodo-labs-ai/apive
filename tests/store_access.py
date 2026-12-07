"""Store reads and writes only tests make.

Production reaches these rows through the operations that own them; a test
seeds or reads them directly. Each function is what the store's method of the
same name did before the store stopped exposing it.
"""

from __future__ import annotations

from collections.abc import Sequence
import json

from apive.storage.memory_records.evidence import LifecycleAction, ReviewCase
from apive.storage.database import (
    Database,
    AuthorityCase,
    Entity,
    EntityAlias,
    EvidenceRelationRecord,
    EvidenceUnit,
    Memory,
    MemorySource,
    RelationCandidateRecord,
    RelationDirection,
    RelationOutcomeBundle,
    RelationRunRecord,
    RelationType,
    ReplacementKind,
    SourceActivityLease,
    SyncState,
    _assert_relation_run_retry_matches,
    _entity_from_row,
    _now_iso,
    _parse_dt,
    _relation_result_memory_id,
    _with_empty_relation_snapshot_audit,
    normalize_memory_status,
    normalize_project_key,
    validate_persisted_evidence_relation,
)


async def list_current_document_provider_keys(db: Database, source_id: str) -> dict[str, str]:
    """The provider key of the current Source Unit of each Document the Source holds."""
    rows = await db.db.execute_fetchall(
        """SELECT lineage.document_id, su.provider_key
             FROM source_unit_document_lineage_history lineage
             JOIN source_units su ON su.id = lineage.source_unit_id
            WHERE lineage.source_id = ? AND lineage.is_current = 1
            ORDER BY lineage.document_id, lineage.last_seen_at DESC, su.id""",
        (source_id,),
    )
    keys: dict[str, str] = {}
    for row in rows:
        keys.setdefault(str(row["document_id"]), str(row["provider_key"]))
    return keys


async def upsert_evidence_unit(db: Database, unit: EvidenceUnit,
    *,
    source_activity: SourceActivityLease | None = None,
) -> None:
    """Persist one scoped evidence item before relation classification."""
    metadata_json = json.dumps(dict(unit.source_metadata), sort_keys=True)
    provenance = unit.evidence_provenance.value
    async with db._write_lock:
        try:
            await db._assert_source_activity_fence_unlocked(
                unit.source_id,
                source_activity,
            )
            now = _now_iso()
            await db.db.execute(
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
                    metadata_json,
                    normalize_project_key(unit.project_key),
                    unit.visibility,
                    unit.owner_user_id,
                    unit.observed_at,
                    unit.extractor_run_id,
                    unit.access_context_hash,
                    unit.content,
                    unit.excerpt,
                    provenance,
                    unit.part_set_digest,
                    now,
                    now,
                ),
            )
            await db._assert_source_activity_fence_unlocked(
                unit.source_id,
                source_activity,
            )
            await db.db.commit()
        except Exception:
            await db.db.rollback()
            raise


async def replace_evidence_relations(db: Database, evidence_unit_id: str,
    relations: Sequence[EvidenceRelationRecord],
) -> None:
    """Replace the complete current relation set for one Evidence Unit."""
    async with db._write_lock:
        try:
            await db.db.execute(
                "DELETE FROM evidence_relations WHERE evidence_unit_id = ?",
                (evidence_unit_id,),
            )
            for relation in relations:
                validate_persisted_evidence_relation(relation)
                await db.db.execute(
                    """INSERT INTO evidence_relations (
                        evidence_unit_id, memory_id, relation_type, relation_direction, authority_case,
                        is_authoritative_support, source_lineage_id, confidence,
                        reason, proposed_memory_content, excerpt, classifier_version,
                        relation_run_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        evidence_unit_id,
                        relation.memory_id,
                        relation.relation_type.value,
                        relation.direction.value if relation.direction is not None else None,
                        relation.authority_case.value,
                        1 if relation.is_authoritative_support else 0,
                        relation.source_lineage_id,
                        relation.confidence,
                        relation.reason,
                        relation.proposed_memory_content,
                        relation.excerpt,
                        relation.classifier_version,
                        relation.relation_run_id,
                        relation.created_at or _now_iso(),
                    ),
                )
            await db.db.commit()
        except Exception:
            await db.db.rollback()
            raise


async def get_evidence_relations(db: Database, evidence_unit_id: str) -> list[EvidenceRelationRecord]:
    rows: list[EvidenceRelationRecord] = []
    async with db.db.execute(
        "SELECT * FROM evidence_relations WHERE evidence_unit_id = ? ORDER BY memory_id",
        (evidence_unit_id,),
    ) as cursor:
        async for row in cursor:
            rows.append(
                EvidenceRelationRecord(
                    evidence_unit_id=row["evidence_unit_id"],
                    memory_id=row["memory_id"],
                    relation_type=RelationType(row["relation_type"]),
                    direction=(
                        RelationDirection(row["relation_direction"])
                        if row["relation_direction"] is not None
                        else None
                    ),
                    authority_case=AuthorityCase(row["authority_case"]),
                    is_authoritative_support=bool(row["is_authoritative_support"]),
                    source_lineage_id=row["source_lineage_id"],
                    confidence=row["confidence"],
                    reason=row["reason"],
                    proposed_memory_content=row["proposed_memory_content"],
                    excerpt=row["excerpt"],
                    classifier_version=row["classifier_version"],
                    relation_run_id=row["relation_run_id"],
                    created_at=row["created_at"],
                )
            )
    return rows


async def has_materialized_evidence_unit(db: Database, evidence_unit_id: str) -> bool:
    """Return true once an Evidence Unit has produced any durable Memory.

    This is intentionally lifecycle-status agnostic. A superseded Memory is
    still the historical materialization of the Evidence Unit, so retrying
    the same Evidence Unit must not create a second Memory merely because
    the first materialization is no longer active.
    """
    async with db.db.execute(
        """SELECT 1
           FROM relation_runs
           WHERE evidence_unit_id = ?
             AND lifecycle_action IN (
                 'attach_support', 'create_memory', 'create_revision',
                 'supersede_memory', 'retire_memory'
             )
           LIMIT 1""",
        (evidence_unit_id,),
    ) as cursor:
        return await cursor.fetchone() is not None


async def record_relation_run(db: Database, run: RelationRunRecord) -> None:
    run = _with_empty_relation_snapshot_audit(run)
    lifecycle_action = run.lifecycle_action.value if run.lifecycle_action is not None else None
    review_case = run.review_case.value if run.review_case is not None else None
    async with db._write_lock:
        async with db.db.execute(
            "SELECT * FROM relation_runs WHERE id = ?",
            (run.id,),
        ) as cursor:
            existing_run = await cursor.fetchone()
        if existing_run is not None:
            _assert_relation_run_retry_matches(existing_run, run)
            return
        await db.db.execute(
            """INSERT INTO relation_runs (
                id, evidence_unit_id, access_context_hash, candidate_count,
                mandatory_candidate_count, checked_candidate_count,
                incomplete_mandatory_buckets_json, classifier_version,
                lifecycle_action, review_case, status, result_memory_id,
                audit_json, started_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run.id,
                run.evidence_unit_id,
                run.access_context_hash,
                run.candidate_count,
                run.mandatory_candidate_count,
                run.checked_candidate_count,
                json.dumps(list(run.incomplete_mandatory_buckets), sort_keys=True),
                run.classifier_version,
                lifecycle_action,
                review_case,
                run.status,
                _relation_result_memory_id(run),
                json.dumps(dict(run.audit), sort_keys=True),
                run.started_at or _now_iso(),
                run.completed_at,
            ),
        )
        await db.db.commit()


async def get_relation_run(db: Database, relation_run_id: str) -> RelationRunRecord | None:
    async with db.db.execute(
        "SELECT * FROM relation_runs WHERE id = ?",
        (relation_run_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return None
    lifecycle_action = LifecycleAction(row["lifecycle_action"]) if row["lifecycle_action"] is not None else None
    review_case = ReviewCase(row["review_case"]) if row["review_case"] is not None else None
    return RelationRunRecord(
        id=row["id"],
        evidence_unit_id=row["evidence_unit_id"],
        access_context_hash=row["access_context_hash"],
        candidate_count=row["candidate_count"],
        mandatory_candidate_count=row["mandatory_candidate_count"],
        checked_candidate_count=row["checked_candidate_count"],
        incomplete_mandatory_buckets=tuple(json.loads(row["incomplete_mandatory_buckets_json"] or "[]")),
        classifier_version=row["classifier_version"],
        lifecycle_action=lifecycle_action,
        review_case=review_case,
        status=row["status"],
        result_memory_id=row["result_memory_id"],
        audit=json.loads(row["audit_json"] or "{}"),
        started_at=row["started_at"],
        completed_at=row["completed_at"],
    )


async def replace_relation_candidates(db: Database, relation_run_id: str,
    candidates: Sequence[RelationCandidateRecord],
) -> None:
    """Replace the auditable candidate universe for one relation run."""
    async with db._write_lock:
        try:
            await db.db.execute(
                "DELETE FROM relation_candidates WHERE relation_run_id = ?",
                (relation_run_id,),
            )
            for candidate in candidates:
                await db.db.execute(
                    """INSERT INTO relation_candidates (
                        relation_run_id, evidence_unit_id, memory_id, bucket,
                        bucket_rank, candidate_rank, score, is_mandatory,
                        bucket_complete, was_checked, reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        relation_run_id,
                        candidate.evidence_unit_id,
                        candidate.memory_id,
                        candidate.bucket.value,
                        candidate.bucket_rank,
                        candidate.candidate_rank,
                        candidate.score,
                        1 if candidate.is_mandatory else 0,
                        1 if candidate.bucket_complete else 0,
                        1 if candidate.was_checked else 0,
                        candidate.reason,
                    ),
                )
            await db.db.commit()
        except Exception:
            await db.db.rollback()
            raise


async def get_relation_candidates(db: Database, relation_run_id: str,
) -> list[RelationCandidateRecord]:
    return await db._get_relation_candidates_unlocked(relation_run_id)


async def record_relation_outcome_bundle(db: Database, bundle: RelationOutcomeBundle) -> None:
    """Persist one complete relation outcome in a single transaction."""
    async with db._write_lock:
        try:
            await db._record_relation_outcome_bundle_unlocked(
                bundle,
            )
            await db.db.commit()
        except Exception:
            await db.db.rollback()
            raise


async def get_memories_by_entity(db: Database, entity_id: int) -> list[Memory]:
    results: list[Memory] = []
    async with db.db.execute(
        """SELECT m.* FROM memories m
           JOIN memory_entities me ON m.id = me.memory_id
           WHERE me.entity_id = ?""",
        (entity_id,),
    ) as cursor:
        async for row in cursor:
            results.append(db._row_to_memory(row))
    return results


async def supersede_memory(db: Database, old_id: str,
    new_memory: Memory,
    *,
    replacement_reason: str | None = None,
    replacement_kind: ReplacementKind,
) -> None:
    """Mark old memory as superseded and insert the new one."""
    async with db._write_lock:
        try:
            await db._supersede_memory_unlocked(
                old_id,
                new_memory,
                replacement_reason=replacement_reason,
                replacement_kind=replacement_kind,
            )
            await db.db.commit()
        except Exception:
            await db.db.rollback()
            raise


async def resolve_current_memory_id(db: Database, memory_id: str) -> str | None:
    """Return the active head of a memory supersession chain.

    Memory IDs are immutable version IDs. Callers that hold an older ID can
    use this resolver to reach the current version without guessing through
    search results.
    """
    current = memory_id
    seen: set[str] = set()
    while current:
        if current in seen:
            raise RuntimeError(f"Memory supersession chain contains a cycle at {current}")
        seen.add(current)
        memory = await db.get_memory(current)
        if memory is None:
            return None
        if memory.status != "superseded" or not memory.superseded_by:
            return memory.id
        current = memory.superseded_by
    return None


async def list_memories(db: Database, type: str | None = None,
    status: str | None = None,
    source: str | None = None,
    project: str | None = None,
    limit: int = 50,
) -> list[Memory]:
    query = "SELECT DISTINCT m.* FROM memories m"
    joins: list[str] = []
    conditions: list[str] = ["1=1"]
    params: list = []

    if source:
        joins.append("JOIN memory_sources ms ON m.id = ms.memory_id")
        conditions.append("ms.source_id = ?")
        params.append(source)
    if type:
        conditions.append("m.memory_type = ?")
        params.append(type)
    if status:
        conditions.append("m.status = ?")
        params.append(normalize_memory_status(status))
    if project:
        conditions.append("m.project_key = ?")
        params.append(project)

    join_clause = " ".join(joins)
    where_clause = " AND ".join(conditions)
    query = f"{query} {join_clause} WHERE {where_clause} ORDER BY m.updated_at DESC LIMIT ?"
    params.append(limit)

    results: list[Memory] = []
    async with db.db.execute(query, params) as cursor:
        async for row in cursor:
            results.append(db._row_to_memory(row))
    return results


async def get_corroborated_sources_by_doc(db: Database, doc_id: str) -> list[MemorySource]:
    results: list[MemorySource] = []
    async with db.db.execute(
        """SELECT * FROM memory_sources
           WHERE doc_id = ? AND support_kind = 'corroborated'""",
        (doc_id,),
    ) as cursor:
        async for row in cursor:
            d = dict(row)
            results.append(
                MemorySource(
                    memory_id=d["memory_id"],
                    doc_id=d["doc_id"],
                    source_type=d["source_type"],
                    source_id=d.get("source_id"),
                    excerpt=d["excerpt"],
                    support_kind=d.get("support_kind", "corroborated"),
                    added_at=_parse_dt(d["added_at"]),
                    source_updated_at=_parse_dt(d.get("source_updated_at")),
                )
            )
    return results


async def get_entity_by_canonical(db: Database, canonical_name: str) -> Entity | None:
    async with db.db.execute("SELECT * FROM entities WHERE canonical_name = ?", (canonical_name,)) as cursor:
        row = await cursor.fetchone()
        if not row:
            return None
        return _entity_from_row(dict(row))


async def get_entity_by_alias(db: Database, alias_normalized: str) -> EntityAlias | None:
    async with db.db.execute(
        """SELECT * FROM entity_aliases
            WHERE alias_normalized = ? AND access_context_hash = ''
              AND source IN ('manual', 'admin_manual', 'deterministic')
            LIMIT 1""",
        (alias_normalized,),
    ) as cursor:
        row = await cursor.fetchone()
        if not row:
            return None
        d = dict(row)
        return EntityAlias(
            alias=d["alias"],
            alias_normalized=d["alias_normalized"],
            canonical_id=d["canonical_id"],
            source=d["source"],
            access_context_hash=d["access_context_hash"] or None,
            created_at=_parse_dt(d["created_at"]),
        )


async def upsert_sync_state(db: Database, state: SyncState) -> None:
    async with db._write_lock:
        await db._upsert_sync_state_unlocked(state)
        await db.db.commit()


async def insert_sync_history(db: Database, source: str,
    status: str,
    docs_processed: int,
    docs_updated: int,
    docs_failed: int,
    memories_extracted: int,
    error_message: str | None,
    failed_docs: list | None,
    started_at: str,
    finished_at: str,
    run_id: str | None = None,
) -> None:
    async with db._write_lock:
        await db.db.execute(
            """INSERT INTO sync_history (
                source, status, docs_processed, docs_updated, docs_failed,
                memories_extracted, error_message, failed_docs,
                started_at, finished_at, run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                source,
                status,
                docs_processed,
                docs_updated,
                docs_failed,
                memories_extracted,
                error_message,
                json.dumps(failed_docs) if failed_docs else None,
                started_at,
                finished_at,
                run_id,
            ),
        )
        await db.db.commit()
