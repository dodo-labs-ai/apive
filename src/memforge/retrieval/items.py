"""Item fusion: one ranked list of items over the Memory ranking and the passage channels.

An item is a Source Passage, with the Memories whose Evidence it holds, or a
Memory alone. The Memory ranking takes part as one channel whose items are
the Memories' items, each at the best rank of its Memories. Weighted
reciprocal rank fusion then ranks the items over that channel and the two
passage channels, and near-duplicate passages merge into one item.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone

import numpy as np

from memforge.retrieval.passage_ranking import PASSAGE_BM25_CHANNEL, PASSAGE_VECTOR_CHANNEL
from memforge.retrieval.rank_fusion import RankContribution, RankedChannelItem, weighted_reciprocal_rank_fusion
from memforge.storage.adapters.protocols import RangeRef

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
# Passages this close in the index's vector space are one text, such as a page
# copied between spaces or an unchanged section of a new version.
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
    document_times: Mapping[str, str | None],
) -> list[Item]:
    """Merge each passage into the earlier kept passage it nearly duplicates.

    A group keeps its first member's position, score and contributions, shows
    the member with the latest document time, and holds every member's
    Memories. Memory items, and passages without a vector yet, are not merged.
    """
    kept: list[Item] = []
    groups: dict[int, list[Item]] = {}
    for item in items:
        group = _group_of(item, kept, embeddings)
        if group is None:
            groups[len(kept)] = [item]
            kept.append(item)
        else:
            groups[group].append(item)
    return [_merged(kept[index], groups[index], document_times) for index in range(len(kept))]


def _group_of(item: Item, kept: Sequence[Item], embeddings: Mapping[str, Sequence[float]]) -> int | None:
    vector = embeddings.get(item.passage_id) if item.passage_id is not None else None
    if vector is None:
        return None
    for index, other in enumerate(kept):
        other_vector = embeddings.get(other.passage_id) if other.passage_id is not None else None
        if other_vector is not None and _cosine(vector, other_vector) >= NEAR_DUPLICATE_SIMILARITY:
            return index
    return None


def _merged(first: Item, members: Sequence[Item], document_times: Mapping[str, str | None]) -> Item:
    if len(members) == 1:
        return first
    shown = max(
        members,
        key=lambda member: (_instant(document_times.get(member.passage_id or "")), -members.index(member)),
    )
    memory_ids = tuple(dict.fromkeys(memory_id for member in members for memory_id in member.memory_ids))
    return replace(first, passage_id=shown.passage_id, memory_ids=memory_ids)


def _instant(document_time: str | None) -> datetime:
    """When a passage's document was last changed; a passage with no known time is the oldest."""
    if document_time:
        try:
            parsed = datetime.fromisoformat(document_time)
        except ValueError:
            return datetime.min.replace(tzinfo=timezone.utc)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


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
