"""What a ranked search returns: one hit per item, best first.

An item is a Source Passage with the Memories whose Evidence it holds, or a
Memory alone. ``score`` is the item-fusion score that sets the order; a
Memory card's own ``relevance_score`` keeps meaning the Memory's ranking.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from memforge.models import SearchResult
from memforge.retrieval.rank_fusion import RankContribution
from memforge.storage.adapters.protocols import PassageRecord

__all__ = ["MemoryHit", "PassageCard", "PassageHit", "SearchHit", "memories_in_item_order", "passage_card"]


@dataclass(frozen=True, slots=True)
class PassageCard:
    """A Source Passage as a search result shows it."""

    id: str
    source_id: str
    title: str
    heading_path: tuple[str, ...]
    text: str
    document_time: str | None


def passage_card(record: PassageRecord) -> PassageCard:
    """The card of a stored passage."""
    return PassageCard(
        id=record.id,
        source_id=record.source_id,
        title=record.title,
        heading_path=record.heading_path,
        text=record.body,
        document_time=record.document_time,
    )


@dataclass(frozen=True, slots=True)
class PassageHit:
    """A passage, with the Memories whose Evidence it holds, best ranked first."""

    passage: PassageCard
    memories: tuple[SearchResult, ...]
    score: float
    contributions: tuple[RankContribution, ...] = ()


@dataclass(frozen=True, slots=True)
class MemoryHit:
    """A Memory that is an item of its own: no passage the caller can read and the query admits holds its Evidence."""

    memory: SearchResult
    score: float
    contributions: tuple[RankContribution, ...] = ()


SearchHit = PassageHit | MemoryHit


def memories_in_item_order(hits: Iterable[SearchHit]) -> list[SearchResult]:
    """Every Memory of ``hits``: a Memory hit's Memory and a passage hit's Memories, in item order."""
    memories: list[SearchResult] = []
    for hit in hits:
        memories.extend(hit.memories if isinstance(hit, PassageHit) else (hit.memory,))
    return memories
