"""What the search engine asks of each corpus it searches.

The engine resolves the caller's scope, embeds the query once, and pages the
ranked result. A corpus ranks under that scope and never builds a scope of its
own. Options that only Memories have travel in :class:`MemoryQuery`, which the
engine hands to the Memory ranking without reading it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from memforge.models import SearchResult
from memforge.storage.filters import MemorySourceFilter, MemoryTimeRange
from memforge.retrieval.intents import RankedRetrievalIntent
from memforge.storage.adapters.context import AccessScope
from memforge.storage.adapters.protocols import RangeRef


@dataclass(frozen=True, slots=True)
class RetrievalQuery:
    """One ranked query, as every corpus receives it.

    ``embedding`` returns the query vector, computed at most once per query,
    or ``None`` when the query cannot be embedded; a corpus then ranks from
    its other channels. ``window`` is how many items each channel returns.
    """

    text: str
    source_filter: MemorySourceFilter | None
    time_range: MemoryTimeRange | None
    window: int
    embedding: Callable[[], Awaitable[list[float] | None]]


@dataclass(frozen=True, slots=True)
class MemoryQuery:
    """Search options that only Memories have."""

    memory_types: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    intent: RankedRetrievalIntent | None = None


class RankedMemories(Protocol):
    """The ordered Memory window of one query.

    ``diagnostics`` holds the query analysis and the resolved intent that the
    search response reports.
    """

    memory_ids: Sequence[str]
    total_candidates: int
    diagnostics: Mapping[str, Any]


class MemoryRanking(Protocol):
    """The Memory module as a searchable corpus.

    The search engine depends on this seam, never on the Memory module itself,
    so an edition without Memories searches without it. Besides ranking, the
    corpus lists its Memories by exact predicates: by Source and time for a
    query without words, and by recent change for agent context.
    """

    async def rank(
        self,
        query: RetrievalQuery,
        scope: AccessScope,
        options: MemoryQuery,
    ) -> RankedMemories: ...

    async def references(self, ranking: RankedMemories) -> Mapping[str, Sequence[RangeRef]]:
        """Where each ranked Memory's Evidence starts: its Primary, then its Required references, in stored order.

        These are the Memory's own facts; which passage holds each position,
        and whether the caller may read it, is the passage corpus's to say.
        """
        ...

    async def cards(
        self,
        ranking: RankedMemories,
        memory_ids: Sequence[str],
        scope: AccessScope,
    ) -> list[SearchResult]: ...

    async def list_by_source_and_time(
        self,
        *,
        source_filter: MemorySourceFilter | None,
        time_range: MemoryTimeRange | None,
        scope: AccessScope,
        options: MemoryQuery,
        limit: int,
        offset: int,
    ) -> dict[str, Any]: ...

    async def list_recent_memories(
        self,
        *,
        source_filter: MemorySourceFilter | None,
        time_range: MemoryTimeRange,
        memory_types: list[str] | None = None,
        page_size: int = 50,
        cursor: str | None = None,
        scope: AccessScope | None = None,
    ) -> dict[str, Any]: ...
