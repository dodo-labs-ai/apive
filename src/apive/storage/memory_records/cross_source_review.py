"""Cross-Source Conflict Review records: the Review kind, and what converting those Reviews into relations writes.

The conversion itself is the Memory module's.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

from apive.storage.memory_records.memory_relation import MemoryRelationLabel

CROSS_SOURCE_CONFLICT_REVIEW_KIND = "cross_source_conflict"
CONVERSION_APPLIED_EVENT = "cross_source_review_conversion_applied"
CONVERTED_REVIEWS_DELETED_EVENT = "cross_source_reviews_deleted"
CONVERSION_RERUN_REASON = "cross_source_review_conversion"
# The labels a dismissed Review rejects: each says the two statements cannot both hold.
DISMISSED_REVIEW_LABELS = (
    MemoryRelationLabel.CONTRADICTS,
    MemoryRelationLabel.UPDATES,
)


class ConversionCount(str, Enum):
    """What an applied conversion writes, planned and written alike."""

    RELATIONS = "relations"
    DISMISSALS = "dismissals"
    RERUNS = "reruns"
    LEGACY_DISCOVERY_RELATIONS = "legacy_discovery_relations"


class CrossSourceReviewConversionConflict(RuntimeError):
    """The conversion cannot proceed from the state it was asked to act on."""


@dataclass(frozen=True, slots=True)
class ConvertedReviewDecision:
    """A person's decision on a Review, bound to both Memories' current content.

    A relation carries both Memories' Evidence times and the label it is
    recorded with; a dismissal carries no times.
    """

    review_id: str
    label: MemoryRelationLabel
    memory_low_id: str
    memory_high_id: str
    low_content_hash: str
    high_content_hash: str
    low_evidence_time: str | None
    high_evidence_time: str | None
    reviewer: str | None
    resolved_at: str | None
    note: str | None


@dataclass(frozen=True, slots=True)
class CrossSourceReviewConversionPlan:
    report_id: str
    review_ids: tuple[str, ...]
    # Decisions labeled with a relation, written as that relation.
    relations: tuple[ConvertedReviewDecision, ...]
    # Decisions labeled none, written as Relation Dismissals.
    dismissals: tuple[ConvertedReviewDecision, ...]
    discarded_review_ids: tuple[str, ...]
    rerun_review_ids: tuple[str, ...]
    # The challenger is gone, or its current discovery work has not finished and
    # will judge its pairs on its own schedule.
    nothing_to_rerun_review_ids: tuple[str, ...]
    exhausted_work_ids: tuple[str, ...]
    # Challenger work of the re-run Reviews, then exhausted work; each once.
    rerun_work_ids: tuple[str, ...]
    legacy_discovery_relation_count: int
    max_attempts: int

    @property
    def planned_counts(self) -> dict[str, int]:
        return {
            ConversionCount.RELATIONS.value: len(self.relations),
            ConversionCount.DISMISSALS.value: len(self.dismissals) * len(DISMISSED_REVIEW_LABELS),
            ConversionCount.RERUNS.value: len(self.rerun_work_ids),
            ConversionCount.LEGACY_DISCOVERY_RELATIONS.value: self.legacy_discovery_relation_count,
        }


@dataclass(frozen=True, slots=True)
class CrossSourceReviewConversionReceipt:
    report_id: str
    applied_by: str
    applied_at: str
    planned: Mapping[str, int]
    written: Mapping[str, int]
    review_ids: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return dict(self.planned) == dict(self.written)

    def to_payload(self) -> dict[str, object]:
        return {
            "report_id": self.report_id,
            "applied_by": self.applied_by,
            "applied_at": self.applied_at,
            "planned": dict(self.planned),
            "written": dict(self.written),
            "review_ids": list(self.review_ids),
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> CrossSourceReviewConversionReceipt:
        return cls(
            report_id=str(payload["report_id"]),
            applied_by=str(payload["applied_by"]),
            applied_at=str(payload["applied_at"]),
            planned={str(key): int(value) for key, value in dict(payload["planned"]).items()},  # type: ignore[arg-type]
            written={str(key): int(value) for key, value in dict(payload["written"]).items()},  # type: ignore[arg-type]
            review_ids=tuple(str(item) for item in payload["review_ids"]),  # type: ignore[union-attr]
        )
