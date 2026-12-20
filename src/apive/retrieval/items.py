"""Item fusion: one ranked list of items over the Memory ranking and the passage channels.

An item is a Source Passage, with the Memories whose Evidence it holds, or a
Memory alone. The Memory ranking takes part as one channel whose items are
the Memories' items, each at the best rank of its Memories. Weighted
reciprocal rank fusion then ranks the items over that channel and the two
passage channels. Near-duplicate passages merge within their document.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

import numpy as np

from apive.retrieval.passage_ranking import PASSAGE_BM25_CHANNEL, PASSAGE_VECTOR_CHANNEL
from apive.retrieval.rank_fusion import RankContribution, RankedChannelItem, weighted_reciprocal_rank_fusion
from apive.storage.adapters.protocols import PassageRecord, RangeRef
from apive.storage.passage_time import passage_time_key

__all__ = [
    "ITEM_FUSION_K",
    "MEMORY_CHANNEL",
    "NEAR_DUPLICATE_SIMILARITY",
    "Item",
    "fuse_items",
    "merge_near_duplicates",
    "passage_of_each_memory",
]

MEMORY_CHANNEL = "memory"
ITEM_FUSION_K = 20
_ITEM_WEIGHTS = {MEMORY_CHANNEL: 1.0, PASSAGE_VECTOR_CHANNEL: 1.0, PASSAGE_BM25_CHANNEL: 1.0}
NEAR_DUPLICATE_SIMILARITY = 0.95


@dataclass(frozen=True, slots=True)
class Item:
    """One fused item: a passage with the Memories it holds, or a Memory alone."""

    passage_id: str | None
    memory_ids: tuple[str, ...]
    score: float
    contributions: tuple[RankContribution, ...]


def passage_of_each_memory(
    references: Mapping[str, Sequence[RangeRef]],
    passages: Mapping[RangeRef, str],
) -> dict[str, str]:
    """Each Memory's passage: the one its first reference that maps to a readable passage falls in."""
    mapped: dict[str, str] = {}
    for memory_id, refs in references.items():
        passage_id = next((passages[ref] for ref in refs if ref in passages), None)
        if passage_id is not None:
            mapped[memory_id] = passage_id
    return mapped


def fuse_items(
    memory_ids: Sequence[str],
    memory_passages: Mapping[str, str],
    passage_channels: Mapping[str, Sequence[RankedChannelItem]],
) -> list[Item]:
    """Rank the items of the Memory window and the passage channels, best first."""
    members: dict[str, list[str]] = {}
    memory_channel: list[RankedChannelItem] = []
    for rank, memory_id in enumerate(memory_ids, start=1):
        key = _passage_key(memory_passages[memory_id]) if memory_id in memory_passages else _memory_key(memory_id)
        if key not in members:
            members[key] = []
            memory_channel.append(RankedChannelItem(item_id=key, score=0.0, rank=rank))
        members[key].append(memory_id)
    channels = {MEMORY_CHANNEL: memory_channel} if memory_channel else {}
    for name, ranked in passage_channels.items():
        channels[name] = [replace(item, item_id=_passage_key(item.item_id)) for item in ranked]
    fused = weighted_reciprocal_rank_fusion(channels=channels, weights=_ITEM_WEIGHTS, k=ITEM_FUSION_K)
    return [
        Item(
            passage_id=_passage_id(item.item_id),
            memory_ids=tuple(members.get(item.item_id, ())),
            score=item.score,
            contributions=item.contributions,
        )
        for item in fused
    ]


def merge_near_duplicates(
    items: Sequence[Item],
    embeddings: Mapping[str, Sequence[float]],
    records: Mapping[str, PassageRecord],
) -> list[Item]:
    """Group readable passages within each document, preserving global rank order."""
    groups: list[_MergeGroup] = []
    by_document: dict[tuple[str, str], list[_MergeGroup]] = {}
    for item in items:
        pid = item.passage_id
        vector = embeddings.get(pid) if pid is not None else None
        if pid is None or vector is None:
            groups.append(_MergeGroup(None, [item]))
            continue

        record = records[pid]
        document = (record.source_id, record.source_unit_id)
        candidates = by_document.setdefault(document, [])
        match = next((group for group in candidates if group.matches(vector)), None)
        if match is not None:
            match.members.append(item)
        else:
            group = _MergeGroup(vector, [item])
            candidates.append(group)
            groups.append(group)

    return [group.representative(records) for group in groups]


@dataclass
class _MergeGroup:
    """Compare with the rank leader even when a later passage represents the group."""

    leader_vector: Sequence[float] | None
    members: list[Item]

    def matches(self, vector: Sequence[float]) -> bool:
        return self.leader_vector is not None and _cosine(vector, self.leader_vector) >= NEAR_DUPLICATE_SIMILARITY

    def representative(self, records: Mapping[str, PassageRecord]) -> Item:
        first = self.members[0]
        if len(self.members) == 1:
            return first
        shown = max(
            (member.passage_id for member in self.members if member.passage_id is not None),
            key=lambda pid: passage_time_key(records[pid].document_time),
        )
        memory_ids = tuple(dict.fromkeys(memory_id for member in self.members for memory_id in member.memory_ids))
        return replace(first, passage_id=shown, memory_ids=memory_ids)


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    a = np.asarray(left, dtype=float)
    b = np.asarray(right, dtype=float)
    norm = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(a @ b / norm) if norm else 0.0


def _passage_key(passage_id: str) -> str:
    return f"passage:{passage_id}"


def _memory_key(memory_id: str) -> str:
    return f"memory:{memory_id}"


def _passage_id(item_key: str) -> str | None:
    kind, _, identifier = item_key.partition(":")
    return identifier if kind == "passage" else None
