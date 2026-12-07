"""Row conversions and SQL fragments of Memory Relations and relation runs."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any, Mapping

from apive.storage.access_predicate import visible_sql
from apive.storage.adapters.context import (
    ACTIVE_ONLY,
    AccessScope,
    memory_scope,
)
from apive.storage.memory_records.audit import MemoryAuditEvent
from apive.storage.memory_records.evidence import (
    RelationOutcomeBundle,
    RelationRunRecord,
    relation_bundle_snapshot_audit,
)
from apive.storage.memory_records.memory_relation import (
    RELATION_READ_ORDER,
    CurrentMemoryRelation,
    MemoryRelationDecider,
    MemoryRelationDismissal,
    MemoryRelationLabel,
)



logger = logging.getLogger(__name__)

def _current_memory_relation_sql(scope: AccessScope) -> tuple[str, list[Any]]:
    """FROM and WHERE for relations current for the caller, with the relation aliased ``r``.

    Both Memories are active and visible, both contents equal the judged
    contents, and no dismissal in force hides the label.
    """

    active = memory_scope(scope, ACTIVE_ONLY)
    low_visibility_sql, low_visibility_params = visible_sql(active, "relation_low")
    high_visibility_sql, high_visibility_params = visible_sql(active, "relation_high")
    return (
        f"""FROM cross_document_relations r
            JOIN memories relation_low ON relation_low.id = r.memory_low_id
            JOIN memories relation_high ON relation_high.id = r.memory_high_id
           WHERE relation_low.status = 'active' AND relation_high.status = 'active'
             AND relation_low.content_hash = r.low_content_hash
             AND relation_high.content_hash = r.high_content_hash
             AND {low_visibility_sql}
             AND {high_visibility_sql}
             AND NOT EXISTS (
                 SELECT 1 FROM cross_document_relation_dismissals dismissal
                  WHERE dismissal.memory_low_id = r.memory_low_id
                    AND dismissal.memory_high_id = r.memory_high_id
                    AND dismissal.label = r.label
                    AND dismissal.low_content_hash = r.low_content_hash
                    AND dismissal.high_content_hash = r.high_content_hash
                    AND dismissal.restored_at IS NULL
             )""",
        [*low_visibility_params, *high_visibility_params],
    )


# Dismissals in force, aliased ``d``: not undone and bound to both current contents.
_ACTIVE_RELATION_DISMISSAL_SQL = """FROM cross_document_relation_dismissals d
    JOIN memories dismissed_low ON dismissed_low.id = d.memory_low_id
    JOIN memories dismissed_high ON dismissed_high.id = d.memory_high_id
   WHERE d.restored_at IS NULL
     AND dismissed_low.content_hash = d.low_content_hash
     AND dismissed_high.content_hash = d.high_content_hash"""


def _relation_read_order_sql(label_column: str) -> tuple[str, list[str]]:
    cases = " ".join(f"WHEN ? THEN {rank}" for rank, _label in enumerate(RELATION_READ_ORDER))
    return (
        f"CASE {label_column} {cases} ELSE {len(RELATION_READ_ORDER)} END",
        [label.value for label in RELATION_READ_ORDER],
    )


def _row_to_current_memory_relation(row: Any) -> CurrentMemoryRelation:
    return CurrentMemoryRelation(
        memory_low_id=str(row["memory_low_id"]),
        memory_high_id=str(row["memory_high_id"]),
        label=MemoryRelationLabel(row["label"]),
        low_content_hash=str(row["low_content_hash"]),
        high_content_hash=str(row["high_content_hash"]),
        low_evidence_time=row["low_evidence_time"],
        high_evidence_time=row["high_evidence_time"],
        decided_by=MemoryRelationDecider(row["decided_by"]),
        decided_at=str(row["decided_at"]),
    )


def _row_to_memory_relation_dismissal(row: Any) -> MemoryRelationDismissal:
    return MemoryRelationDismissal(
        id=str(row["id"]),
        memory_low_id=str(row["memory_low_id"]),
        memory_high_id=str(row["memory_high_id"]),
        label=MemoryRelationLabel(row["label"]),
        low_content_hash=str(row["low_content_hash"]),
        high_content_hash=str(row["high_content_hash"]),
        dismissed_by=str(row["dismissed_by"]),
        dismissed_at=str(row["dismissed_at"]),
        note=row["note"],
    )


# Relation rows that relation discovery wrote into the Evidence Unit
# projection; Lifecycle writes are the projection's only owner.
_LEGACY_DISCOVERY_RELATION_SQL = """er.is_authoritative_support = 0
AND er.relation_run_id IN (
    SELECT rr.id FROM relation_runs rr
     WHERE json_extract(rr.audit_json, '$.source') = 'relation_discovery'
)"""


def _relation_dismissal_audit_event(
    event_type: str,
    dismissal: MemoryRelationDismissal,
    *,
    memory_id: str,
    actor: str,
) -> MemoryAuditEvent:
    return MemoryAuditEvent(
        event_type=event_type,
        status="committed",
        actor_type="user",
        actor_id=actor,
        memory_id=memory_id,
        payload={
            "dismissal_id": dismissal.id,
            "memory_low_id": dismissal.memory_low_id,
            "memory_high_id": dismissal.memory_high_id,
            "label": dismissal.label.value,
            "low_content_hash": dismissal.low_content_hash,
            "high_content_hash": dismissal.high_content_hash,
            "note": dismissal.note,
        },
    )


def _with_relation_snapshot_audit(bundle: RelationOutcomeBundle) -> RelationOutcomeBundle:
    """Return a bundle whose relation-run audit contains the canonical snapshot hashes."""
    snapshot_audit = relation_bundle_snapshot_audit(candidates=bundle.candidates, relations=bundle.relations)
    audit = dict(bundle.relation_run.audit)
    for key, value in snapshot_audit.items():
        existing = audit.get(key)
        if existing is not None and existing != value:
            raise RuntimeError(
                "relation_run_id collision for "
                f"{bundle.relation_run.id}: supplied audit does not match relation snapshot ({key})"
            )
        audit[key] = value
    return replace(bundle, relation_run=replace(bundle.relation_run, audit=audit))


_RELATION_SNAPSHOT_AUDIT_KEYS = frozenset(
    {
        "candidate_snapshot_hash",
        "relation_snapshot_hash",
    }
)


def _relation_result_memory_id(run: RelationRunRecord) -> str | None:
    value = run.result_memory_id
    return value if isinstance(value, str) and value else None


def _relation_run_value(row: Mapping[str, Any], key: str) -> Any:
    return row[key]


def _relation_run_user_audit(audit: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in audit.items() if key not in _RELATION_SNAPSHOT_AUDIT_KEYS}


def _assert_relation_run_retry_matches(row: Mapping[str, Any], run: RelationRunRecord) -> None:
    lifecycle_action = run.lifecycle_action.value if run.lifecycle_action is not None else None
    review_case = run.review_case.value if run.review_case is not None else None
    expected = {
        "evidence_unit_id": run.evidence_unit_id,
        "access_context_hash": run.access_context_hash,
        "candidate_count": run.candidate_count,
        "mandatory_candidate_count": run.mandatory_candidate_count,
        "checked_candidate_count": run.checked_candidate_count,
        "incomplete_mandatory_buckets_json": json.dumps(list(run.incomplete_mandatory_buckets), sort_keys=True),
        "classifier_version": run.classifier_version,
        "lifecycle_action": lifecycle_action,
        "review_case": review_case,
        "status": run.status,
        "result_memory_id": _relation_result_memory_id(run),
    }
    mismatches = [key for key, value in expected.items() if _relation_run_value(row, key) != value]
    if mismatches:
        raise RuntimeError(
            "relation_run_id collision for "
            f"{run.id}: existing run does not match retry payload ({', '.join(mismatches)})"
        )
    existing_audit = json.loads(row["audit_json"] or "{}")
    if _relation_run_user_audit(existing_audit) != _relation_run_user_audit(dict(run.audit)):
        raise RuntimeError(
            f"relation_run_id collision for {run.id}: existing run does not match retry payload (audit_json)"
        )
    for key in _RELATION_SNAPSHOT_AUDIT_KEYS:
        if key not in existing_audit:
            raise RuntimeError(f"relation_run_id collision for {run.id}: committed audit is missing {key}")

