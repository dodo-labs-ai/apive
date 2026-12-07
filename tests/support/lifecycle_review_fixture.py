"""A Lifecycle Review as an earlier version stored it.

No revision raises a Lifecycle Review. One that an earlier version raised held
one old Memory's decided mutations, and the creation of its replacement, as
staged evidence beside the Plan that decided everything else. Such a Review
stays readable and, while pending, decidable, and it contests the exact Support
it staged for removal. Tests of those paths build the stored rows here from the
direct Plan the planner commits today.
"""
from __future__ import annotations
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from apive.storage.memory_records.lifecycle_plan import (
    LifecycleMutation,
    LifecycleReview,
)
from apive.storage.database import Database
@dataclass(frozen=True, slots=True)
class StoredLifecycleReview:
    """The creating Plan's stored payload and the Review row it held."""

    plan_payload: Mapping[str, object]
    review: LifecycleReview


async def store_lifecycle_review(db: Database, stored: StoredLifecycleReview) -> LifecycleReview:
    """Write the applied creating Plan and its pending Review, and read the Review back."""

    payload_json = json.dumps(stored.plan_payload, sort_keys=True)
    scope = stored.plan_payload["scope"]
    assert isinstance(scope, Mapping)
    now = datetime.now(timezone.utc).isoformat()
    await db.db.execute(
        """INSERT INTO lifecycle_plans (
               id, reconciliation_scope_id, source_id, source_unit_id,
               target_unit_revision_id, status, payload_json, payload_hash,
               created_at, applied_at
           ) VALUES (?, ?, ?, ?, ?, 'applied', ?, ?, ?, ?)""",
        (
            stored.review.lifecycle_plan_id,
            scope["id"],
            scope["source_id"],
            scope["source_unit_id"],
            scope["target_unit_revision_id"],
            payload_json,
            hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
            now,
            now,
        ),
    )
    await db.db.execute(
        """INSERT INTO lifecycle_reviews (
               id, lifecycle_plan_id, incumbent_memory_id, status,
               staged_evidence_json, reason, created_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            stored.review.id,
            stored.review.lifecycle_plan_id,
            stored.review.incumbent_memory_id,
            stored.review.status.value,
            json.dumps(stored.review.staged_evidence, sort_keys=True),
            stored.review.reason,
            now,
        ),
    )
    await db.db.commit()
    review = await db.get_lifecycle_review(stored.review.id)
    assert review is not None
    return review


def _serialize(mutation: LifecycleMutation) -> dict[str, object]:
    return {
        "mutation_type": mutation.mutation_type.value,
        "memory_id": mutation.memory_id,
        "source_id": mutation.source_id,
        "evidence_unit_ids": list(mutation.evidence_unit_ids),
        "replacement_memory_id": mutation.replacement_memory_id,
        "payload": dict(mutation.payload),
    }


