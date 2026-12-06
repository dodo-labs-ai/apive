"""Convert a workspace's Cross-Source Conflict Reviews into memory relations.

Relation discovery records relations and creates no Review, so the Reviews
it created before are converted once per workspace. A decided Review
converts by its relation label: ``contradicts`` when confirmed and ``none`` when
dismissed, unless the report and apply requests relabel it by Review id.

| Review | Becomes |
| --- | --- |
| labeled ``contradicts``, ``updates`` or ``equivalent``, both Memories unchanged | relation of that label decided by review; ``updates`` is recorded as ``contradicts`` when the Evidence times do not order the pair |
| labeled ``none``, both Memories unchanged | Relation Dismissals of ``contradicts`` and ``updates`` for both contents |
| labeled ``none``, a Memory changed | nothing; a dismissal of old content hides nothing |
| labeled otherwise with a changed Memory, pending or stale | re-run of the challenger's discovery |

A Review converts by its Memories' content and never reads their Sources: a
relation and a dismissal are read under the reader's access to both Memories,
so a private, changing or deleted Source never holds back the conversion. A
relation records each Memory's Evidence time as discovery would show it to the
classifier, and an ``updates`` pair is ordered by those times as discovery
orders it.

A Review labeled ``none`` found that both statements hold, so it dismisses both
labels that say they cannot. A person who has already undone such a dismissal
keeps that decision: the conversion never writes a dismissal again for a pair,
label and contents that one was recorded for.

Exhausted discovery work is re-run as well, and the relation rows that earlier
discovery wrote into the Evidence Unit relation projection are removed, because
only Lifecycle writes belong there.

The conversion has three separately approved steps. The report is read-only and
names its complete plan, labels included, by ``report_id``. Applying a report
computes the plan again from the same relabels, refuses a different one, and writes it in one transaction with every row
guarded by the content it was planned for; applying the same report again
returns the recorded receipt. Deleting the converted Review rows requires a
receipt whose written counts equal its planned counts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict
import hashlib
import json
from typing import Protocol

from apive.storage.memory_records.cross_source_review import (
    ConvertedReviewDecision,
    CrossSourceReviewConversionConflict,
    CrossSourceReviewConversionPlan,
    CrossSourceReviewConversionReceipt,
)
from apive.memory.memory_relation import RelationSubjectStore, load_relation_subjects
from apive.storage.memory_records.memory_relation import (
    MemoryRelationLabel,
    pair_key,
    recorded_relation_label,
)
from apive.memory.cross_source_conflict_reviews import (
    CrossSourceConflictReviewStore,
    decided_review_labels,
    list_cross_source_conflict_reviews,
    review_memories_unchanged,
)
from apive.storage.memory_records.relation_discovery_contract import (
    RelationDiscoveryWork,
    RelationDiscoveryWorkSelection,
    RelationDiscoveryWorkState,
    relation_discovery_work_rerunnable,
)
from apive.models import Memory, MemoryReview

_PAGE_SIZE = 100


class CrossSourceReviewConversionStore(CrossSourceConflictReviewStore, RelationSubjectStore, Protocol):
    async def list_memories_by_ids(self, memory_ids: Sequence[str]) -> list[Memory]: ...

    async def get_latest_relation_discovery_work(
        self,
        memory_id: str,
        expected_content_hash: str,
    ) -> RelationDiscoveryWork | None: ...

    async def list_relation_discovery_work(
        self,
        selection: RelationDiscoveryWorkSelection,
        *,
        limit: int,
        offset: int = 0,
    ) -> tuple[RelationDiscoveryWork, ...]: ...

    async def count_legacy_discovery_evidence_relations(self) -> int: ...

    async def get_cross_source_review_conversion(
        self,
        report_id: str,
    ) -> CrossSourceReviewConversionReceipt | None: ...

    async def apply_cross_source_review_conversion(
        self,
        plan: CrossSourceReviewConversionPlan,
        *,
        actor: str,
    ) -> CrossSourceReviewConversionReceipt: ...

    async def delete_cross_source_conflict_reviews(
        self,
        receipt: CrossSourceReviewConversionReceipt,
        *,
        actor: str,
    ) -> int: ...


async def build_conversion_plan(
    store: CrossSourceReviewConversionStore,
    *,
    label_overrides: Mapping[str, MemoryRelationLabel],
    max_attempts: int,
) -> CrossSourceReviewConversionPlan:
    """Classify every Cross-Source Conflict Review and the exhausted discovery work.

    ``label_overrides`` relabels decided Reviews by id; naming any other Review
    raises ``ReviewLabelOverrideError``.
    """

    reviews = sorted(await list_cross_source_conflict_reviews(store), key=lambda review: review.id)
    labels = decided_review_labels(reviews, label_overrides)
    memories = {
        memory.id: memory
        for memory in await store.list_memories_by_ids(
            [memory_id for review in reviews for memory_id in (review.challenger_memory_id, review.incumbent_memory_id)]
        )
    }
    decided: list[tuple[MemoryReview, MemoryRelationLabel, Memory, Memory]] = []
    dismissals: list[ConvertedReviewDecision] = []
    discarded: list[str] = []
    rerun: list[str] = []
    nothing_to_rerun: list[str] = []
    rerun_work_ids: list[str] = []
    for review in reviews:
        challenger = memories.get(review.challenger_memory_id)
        incumbent = memories.get(review.incumbent_memory_id)
        label = labels.get(review.id)
        if (
            label is not None
            and challenger is not None
            and incumbent is not None
            and review_memories_unchanged(review, challenger=challenger, incumbent=incumbent)
        ):
            if label is MemoryRelationLabel.NONE:
                dismissals.append(_converted_decision(review, label, challenger, incumbent))
            else:
                decided.append((review, label, challenger, incumbent))
            continue
        if label is MemoryRelationLabel.NONE:
            discarded.append(review.id)
            continue
        work = (
            await store.get_latest_relation_discovery_work(challenger.id, challenger.content_hash)
            if challenger is not None
            else None
        )
        if work is not None and relation_discovery_work_rerunnable(work, max_attempts=max_attempts):
            rerun.append(review.id)
            rerun_work_ids.append(work.request.id)
        else:
            nothing_to_rerun.append(review.id)
    subjects = await load_relation_subjects(
        store,
        [memory for _review, _label, challenger, incumbent in decided for memory in (challenger, incumbent)],
    )
    relations = [
        _converted_decision(
            review,
            label,
            challenger,
            incumbent,
            evidence_times={memory_id: subjects[memory_id].evidence_time for memory_id in (challenger.id, incumbent.id)},
        )
        for review, label, challenger, incumbent in decided
    ]
    exhausted_work_ids = tuple(sorted(work.request.id for work in await _list_exhausted_work(store, max_attempts)))
    fields = {
        "review_ids": tuple(review.id for review in reviews),
        "relations": tuple(relations),
        "dismissals": tuple(dismissals),
        "discarded_review_ids": tuple(discarded),
        "rerun_review_ids": tuple(rerun),
        "nothing_to_rerun_review_ids": tuple(nothing_to_rerun),
        "exhausted_work_ids": exhausted_work_ids,
        "rerun_work_ids": tuple(dict.fromkeys((*rerun_work_ids, *exhausted_work_ids))),
        "legacy_discovery_relation_count": await store.count_legacy_discovery_evidence_relations(),
        "max_attempts": max_attempts,
    }
    return CrossSourceReviewConversionPlan(report_id=_report_id(fields), **fields)


async def apply_conversion(
    store: CrossSourceReviewConversionStore,
    *,
    report_id: str,
    label_overrides: Mapping[str, MemoryRelationLabel],
    actor: str,
    max_attempts: int,
) -> CrossSourceReviewConversionReceipt:
    """Apply the reported plan once; applying the same report again returns its receipt.

    ``label_overrides`` must be the relabels the report was made with, or the
    plan differs from the report and is refused.
    """

    applied = await store.get_cross_source_review_conversion(report_id)
    if applied is not None:
        return applied
    plan = await build_conversion_plan(store, label_overrides=label_overrides, max_attempts=max_attempts)
    if plan.report_id != report_id:
        raise CrossSourceReviewConversionConflict("conversion report changed; report again before applying")
    return await store.apply_cross_source_review_conversion(plan, actor=actor)


async def delete_converted_reviews(
    store: CrossSourceReviewConversionStore,
    *,
    report_id: str,
    actor: str,
) -> int:
    """Delete the Review rows of an applied conversion whose writes all landed."""

    receipt = await store.get_cross_source_review_conversion(report_id)
    if receipt is None:
        raise CrossSourceReviewConversionConflict("conversion report has not been applied")
    if not receipt.complete:
        raise CrossSourceReviewConversionConflict(
            "applied counts differ from the report; report and apply again before deleting Reviews"
        )
    return await store.delete_cross_source_conflict_reviews(receipt, actor=actor)


def _converted_decision(
    review: MemoryReview,
    label: MemoryRelationLabel,
    challenger: Memory,
    incumbent: Memory,
    *,
    evidence_times: Mapping[str, str | None] | None = None,
) -> ConvertedReviewDecision:
    by_id = {challenger.id: challenger, incumbent.id: incumbent}
    low_id, high_id = pair_key(challenger.id, incumbent.id)
    times = evidence_times or {}
    low_time, high_time = times.get(low_id), times.get(high_id)
    return ConvertedReviewDecision(
        review_id=review.id,
        label=(
            label
            if label is MemoryRelationLabel.NONE
            else recorded_relation_label(label, low_id, high_id, low_time, high_time)
        ),
        memory_low_id=low_id,
        memory_high_id=high_id,
        low_content_hash=by_id[low_id].content_hash,
        high_content_hash=by_id[high_id].content_hash,
        low_evidence_time=low_time,
        high_evidence_time=high_time,
        reviewer=review.reviewer,
        resolved_at=review.resolved_at.isoformat() if review.resolved_at else None,
        note=review.review_note,
    )


def _report_id(fields: Mapping[str, object]) -> str:
    canonical = json.dumps(
        {
            key: [asdict(item) if isinstance(item, ConvertedReviewDecision) else item for item in value]
            if isinstance(value, tuple)
            else value
            for key, value in fields.items()
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return "csrc-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _list_exhausted_work(
    store: CrossSourceReviewConversionStore,
    max_attempts: int,
) -> list[RelationDiscoveryWork]:
    selection = RelationDiscoveryWorkSelection(
        state=RelationDiscoveryWorkState.EXHAUSTED,
        max_attempts=max_attempts,
    )
    work: list[RelationDiscoveryWork] = []
    while True:
        page = await store.list_relation_discovery_work(selection, limit=_PAGE_SIZE, offset=len(work))
        work.extend(page)
        if len(page) < _PAGE_SIZE:
            return work
