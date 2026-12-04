"""The search engine: one query, one caller scope, one ranked page.

The engine resolves the caller's scope once, embeds the query once, asks each
corpus for its ranked window, and pages the result. The Memory corpus reaches
it through the :class:`~memforge.retrieval.contracts.MemoryRanking` seam.
"""

from __future__ import annotations

import time
from typing import Any

from memforge.config import DEFAULT_SEARCH_TOP_K, RetrievalConfig
from memforge.retrieval.contracts import MemoryQuery, MemoryRanking, RetrievalQuery
from memforge.retrieval.hits import MemoryHit
from memforge.storage.filters import MemorySourceFilter, MemoryTimeRange
from memforge.retrieval.query_embedding import QueryEmbedder
from memforge.storage.adapters.context import AccessScope, local_owner_scope

__all__ = ["SearchEngine"]


class SearchEngine:
    """Ranked search over the corpora the edition installs.

    Parameters
    ----------
    memories : MemoryRanking
        The Memory corpus.
    embedder : QueryEmbedder
        Embeds each query once for every vector channel.
    config : RetrievalConfig
        The ranked window size.
    """

    def __init__(
        self,
        *,
        memories: MemoryRanking,
        embedder: QueryEmbedder,
        config: RetrievalConfig,
    ) -> None:
        self.memories = memories
        self._embedder = embedder
        self._config = config

    @property
    def serves_another_index(self) -> bool:
        """Whether the latest query found the vector index built with another embedding model."""
        return self._embedder.serves_another_index

    async def search(
        self,
        query: str,
        *,
        scope: AccessScope | None = None,
        memory: MemoryQuery = MemoryQuery(),
        source_filter: MemorySourceFilter | None = None,
        time_range: MemoryTimeRange | None = None,
        top_k: int = DEFAULT_SEARCH_TOP_K,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Rank what the caller may see for ``query`` and return one page.

        ``scope`` is the caller's access; without one the search runs as the
        edition's fixed principal (OSS ADR 0054). An empty query lists Memories
        by the Source and time facets instead of ranking them.

        Returns
        -------
        dict
            ``results``: the page of :data:`~memforge.retrieval.hits.SearchHit`;
            ``query_analysis`` and ``retrieval_intent``: how the query was read;
            ``total_candidates``, ``has_more`` and the paging fields;
            ``retrieval_time_ms``: wall-clock milliseconds for the search.
        """
        started = time.monotonic()
        scope = scope or local_owner_scope()
        if not query.strip():
            listing = await self.memories.list_by_source_and_time(
                source_filter=source_filter,
                time_range=time_range,
                scope=scope,
                options=memory,
                limit=top_k,
                offset=offset,
            )
            return {
                **listing,
                "results": [MemoryHit(memory=card, score=card.relevance_score) for card in listing["results"]],
                "retrieval_time_ms": _elapsed_ms(started),
            }

        configured_window = max(1, self._config.rank_window_size)
        window = max(configured_window, top_k + offset)
        ranking = await self.memories.rank(
            RetrievalQuery(
                text=query,
                source_filter=source_filter,
                time_range=time_range,
                window=window,
                embedding=self._embedder.once(query),
            ),
            scope,
            memory,
        )
        page = ranking.memory_ids[offset : offset + top_k]
        results = [
            MemoryHit(memory=card, score=card.relevance_score)
            for card in await self.memories.cards(ranking, page, scope)
        ]
        return {
            **ranking.diagnostics,
            "results": results,
            "total_candidates": ranking.total_candidates,
            "candidate_count_kind": "windowed",
            "ranking_window_size": window,
            "limit": top_k,
            "offset": offset,
            "has_more": offset + len(results) < len(ranking.memory_ids),
            "retrieval_time_ms": _elapsed_ms(started),
        }


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
