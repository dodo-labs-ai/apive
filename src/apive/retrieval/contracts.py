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

from apive.models import SearchResult
from apive.storage.filters import SourceFilter, SearchTimeRange
from apive.retrieval.intents import RankedRetrievalIntent
from apive.storage.adapters.context import ACTIVE_ONLY, AccessScope
from apive.storage.adapters.protocols import RangeRef


@dataclass(frozen=True, slots=True)
class RetrievalQuery:
    """One ranked query, as every corpus receives it.

    ``embedding`` returns the query vector, computed at most once per query,
    or ``None`` when the query cannot be embedded; a corpus then ranks from
    its other channels. ``window`` is how many items each channel returns.
    """

    text: str
    source_filter: SourceFilter | None
    time_range: SearchTimeRange | None
    window: int
    embedding: Callable[[], Awaitable[list[float] | None]]


@dataclass(frozen=True, slots=True)
class MemoryQuery:
    """Search options that only Memories have.

    ``memories_only`` ranks Memories without passages, so each result is a
    Memory alone.

    ``allowed_statuses`` are the Memory statuses the search shows; passages
    take part only in a search that shows active Memories.
    """

    memory_types: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    intent: RankedRetrievalIntent | None = None
    allowed_statuses: tuple[str, ...] = ACTIVE_ONLY
    memories_only: bool = False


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
        source_filter: SourceFilter | None,
        time_range: SearchTimeRange | None,
        scope: AccessScope,
        options: MemoryQuery,
        limit: int,
        offset: int,
    ) -> dict[str, Any]: ...

    async def list_recent_memories(
        self,
        *,
        source_filter: SourceFilter | None,
        time_range: SearchTimeRange,
        memory_types: list[str] | None = None,
        page_size: int = 50,
        cursor: str | None = None,
        scope: AccessScope | None = None,
    ) -> dict[str, Any]: ...
