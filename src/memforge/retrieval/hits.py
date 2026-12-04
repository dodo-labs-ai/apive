"""What a ranked search returns: one hit per item, best first."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from memforge.models import SearchResult

__all__ = ["MemoryHit", "SearchHit", "hit_memories"]


@dataclass(frozen=True, slots=True)
class MemoryHit:
    """A Memory that is an item of its own, with the item's score."""

    memory: SearchResult
    score: float


SearchHit = MemoryHit


def hit_memories(hits: Iterable[SearchHit]) -> list[SearchResult]:
    """The Memories of ``hits``, in hit order."""
    return [hit.memory for hit in hits]
