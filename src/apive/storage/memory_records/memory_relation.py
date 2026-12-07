"""Memory relation records: one closed label per Memory pair, as storage keeps it.

A relation annotates both Memories for readers; it never changes either
Memory's lifecycle. Discovery, which judges the pairs, is the Memory module's.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum

from apive.sources.time import parse_source_time, reported_source_time


class MemoryRelationLabel(str, Enum):
    NONE = "none"
    EQUIVALENT = "equivalent"
    UPDATES = "updates"
    CONTRADICTS = "contradicts"


class MemoryRelationDecider(str, Enum):
    """Who decided a stored relation: the classifier or a person's confirmed Review."""

    CLASSIFIER = "classifier"
    REVIEW = "review"


def pair_key(first_memory_id: str, second_memory_id: str) -> tuple[str, str]:
    """The stored order of a pair: the lower Memory id first."""

    if first_memory_id == second_memory_id:
        raise ValueError("a relation needs two different Memories")
    return (
        (first_memory_id, second_memory_id)
        if first_memory_id < second_memory_id
        else (second_memory_id, first_memory_id)
    )


def pair_counterpart(memory_low_id: str, memory_high_id: str, memory_id: str) -> str:
    """The other Memory of a stored pair."""

    if memory_id == memory_low_id:
        return memory_high_id
    if memory_id == memory_high_id:
        return memory_low_id
    raise ValueError(f"{memory_id} is not part of this pair")


def _evidence_instant(evidence_time: str | None) -> datetime | None:
    """An Evidence time as a UTC instant; None when it is unknown or holds no instant."""

    try:
        return parse_source_time(evidence_time)
    except ValueError:
        return None


def _evidence_date(evidence_time: str | None) -> date | None:
    """The UTC calendar date of an Evidence time, whether it holds an instant or only a date."""

    instant = _evidence_instant(evidence_time)
    if instant is not None:
        return instant.date()
    try:
        return date.fromisoformat(evidence_time) if evidence_time else None
    except ValueError:
        return None


def newer_memory_by_evidence_time(
    memory_low_id: str,
    memory_high_id: str,
    low_evidence_time: str | None,
    high_evidence_time: str | None,
) -> str | None:
    """The Memory whose Evidence the source recorded later, or None when the times do not order the pair.

    Discovery gives each Memory the instant its source recorded the Evidence,
    so two statements of one day are ordered by their instants. A relation
    keeps the times it was decided on, and relations decided by earlier
    classifier contracts hold UTC calendar dates; a pair is compared at the
    precision both of its times hold, so two times are ordered by instant only
    when both are instants. Equal or unknown times do not order the pair.
    """

    low_instant = _evidence_instant(low_evidence_time)
    high_instant = _evidence_instant(high_evidence_time)
    if low_instant is not None and high_instant is not None:
        low, high = low_instant, high_instant
    else:
        low, high = _evidence_date(low_evidence_time), _evidence_date(high_evidence_time)
    if low is None or high is None or low == high:
        return None
    return memory_low_id if low > high else memory_high_id


def recorded_relation_label(
    label: MemoryRelationLabel,
    memory_low_id: str,
    memory_high_id: str,
    low_evidence_time: str | None,
    high_evidence_time: str | None,
) -> MemoryRelationLabel:
    """The label a relation is recorded with.

    The program, not the classifier, orders an ``updates`` pair, by the same
    Evidence times the classifier saw (``RelationSubject.evidence_time``). A
    pair those times do not order, because either is unknown or both are the
    same, is recorded as ``contradicts``.
    """

    if label is MemoryRelationLabel.UPDATES and (
        newer_memory_by_evidence_time(memory_low_id, memory_high_id, low_evidence_time, high_evidence_time) is None
    ):
        return MemoryRelationLabel.CONTRADICTS
    return label


def _check_recorded_relation(
    label: MemoryRelationLabel,
    memory_low_id: str,
    memory_high_id: str,
    low_evidence_time: str | None,
    high_evidence_time: str | None,
) -> None:
    if memory_low_id >= memory_high_id:
        raise ValueError("a relation pair must be stored lower Memory id first")
    if label is MemoryRelationLabel.NONE:
        raise ValueError("a none judgment is not stored as a relation")
    if recorded_relation_label(label, memory_low_id, memory_high_id, low_evidence_time, high_evidence_time) is not label:
        raise ValueError("an updates relation needs Evidence times that order the pair")


@dataclass(frozen=True, slots=True)
class MemoryRelationRecord:
    """One relation a discovery run found, bound to the two contents it judged.

    ``low_evidence_time`` and ``high_evidence_time`` are the Evidence times the
    classifier saw for each Memory; they order an ``updates`` pair.
    """

    memory_low_id: str
    memory_high_id: str
    label: MemoryRelationLabel
    low_content_hash: str
    high_content_hash: str
    low_evidence_time: str | None
    high_evidence_time: str | None
    relation_run_id: str
    discovery_work_id: str
    classifier_version: str

    def __post_init__(self) -> None:
        _check_recorded_relation(
            self.label,
            self.memory_low_id,
            self.memory_high_id,
            self.low_evidence_time,
            self.high_evidence_time,
        )

    def counterpart_of(self, memory_id: str) -> str:
        return pair_counterpart(self.memory_low_id, self.memory_high_id, memory_id)


@dataclass(frozen=True, slots=True)
class MemoryRelationOutcome:
    """What one discovery run judged for its challenger.

    ``judged_content_hashes`` maps every judged candidate to the content it was
    judged on; a judged candidate without a relation was judged none. Storage
    records the outcome only while the challenger and every judged candidate
    still hold those contents, and the outcome replaces every relation the
    classifier recorded for the same discovery work: a pair the run did not
    judge keeps no relation from that work.
    """

    challenger_id: str
    challenger_content_hash: str
    judged_content_hashes: Mapping[str, str]
    relations: tuple[MemoryRelationRecord, ...] = ()

    def __post_init__(self) -> None:
        judged = {self.challenger_id: self.challenger_content_hash, **self.judged_content_hashes}
        for record in self.relations:
            counterpart = record.counterpart_of(self.challenger_id)
            if counterpart not in self.judged_content_hashes or (
                record.low_content_hash,
                record.high_content_hash,
            ) != (judged[record.memory_low_id], judged[record.memory_high_id]):
                raise ValueError("a relation must name a judged pair and the contents it was judged on")


# Relations shown per Memory, most consequential label first.
MAX_RELATIONS_PER_MEMORY = 10
RELATION_READ_ORDER = (
    MemoryRelationLabel.CONTRADICTS,
    MemoryRelationLabel.UPDATES,
    MemoryRelationLabel.EQUIVALENT,
)


@dataclass(frozen=True, slots=True)
class CurrentMemoryRelation:
    """A stored relation that is current for the caller.

    Current means both Memories are active and visible to the caller, both
    contents still equal the judged contents, and no active dismissal hides
    it. The Evidence times are the ones the relation was decided on; they
    order an ``updates`` pair and tell the reader when each Memory's source
    recorded it.
    """

    memory_low_id: str
    memory_high_id: str
    label: MemoryRelationLabel
    low_content_hash: str
    high_content_hash: str
    low_evidence_time: str | None
    high_evidence_time: str | None
    decided_by: MemoryRelationDecider
    decided_at: str

    def __post_init__(self) -> None:
        _check_recorded_relation(
            self.label,
            self.memory_low_id,
            self.memory_high_id,
            self.low_evidence_time,
            self.high_evidence_time,
        )

    def counterpart_of(self, memory_id: str) -> str:
        return pair_counterpart(self.memory_low_id, self.memory_high_id, memory_id)

    def evidence_time_of(self, memory_id: str) -> str | None:
        if memory_id == self.memory_low_id:
            return self.low_evidence_time
        if memory_id == self.memory_high_id:
            return self.high_evidence_time
        raise ValueError(f"{memory_id} is not part of this pair")

    @property
    def newer_memory_id(self) -> str | None:
        """The newer Memory of an ``updates`` pair; None for every other label."""

        if self.label is not MemoryRelationLabel.UPDATES:
            return None
        return newer_memory_by_evidence_time(
            self.memory_low_id,
            self.memory_high_id,
            self.low_evidence_time,
            self.high_evidence_time,
        )


@dataclass(frozen=True, slots=True)
class MemoryRelationDismissal:
    """A person's record that one relation is wrong for both current contents."""

    id: str
    memory_low_id: str
    memory_high_id: str
    label: MemoryRelationLabel
    low_content_hash: str
    high_content_hash: str
    dismissed_by: str
    dismissed_at: str
    note: str | None = None

    def counterpart_of(self, memory_id: str) -> str:
        return pair_counterpart(self.memory_low_id, self.memory_high_id, memory_id)


class RelationDismissalConflict(ValueError):
    """The dismissal names content or a relation that is no longer current."""


def source_evidence_time(value: object) -> str | None:
    """The Evidence time a stored source time gives: its UTC instant, or None when it cannot be placed in time.

    A stored ``observed_at`` is the offset-aware time the source reported for
    the content, so the Evidence time keeps its full precision; a value without
    an offset or in another format is unknown, never read as some timezone.
    """

    return reported_source_time(value)


def newest_evidence_unit_id(evidence_times: Mapping[str, str | None]) -> str | None:
    """The Evidence Unit a Memory's relation subject is read from.

    ``evidence_times`` maps each current Evidence Unit of the Memory to its
    Evidence time (``source_evidence_time``). The subject reads the Unit with
    the newest Evidence time, the time ``updates`` is ordered by; an unknown
    time ranks below every known one, and Units with the same time go to the
    lowest Evidence Unit id, so the choice is the same on every read. Storage
    applies this rule when discovery reads the challenger's Evidence in its
    Source Unit, and the subject builder applies it to every other Memory.
    """

    instants = {unit_id: _evidence_instant(time) for unit_id, time in evidence_times.items()}
    return max(
        sorted(evidence_times),
        key=lambda unit_id: (instants[unit_id] is not None, instants[unit_id] or datetime.min.replace(tzinfo=UTC)),
        default=None,
    )
