"""The search engine: one query, one caller scope, one ranked page of items.

The engine resolves the caller's scope once, embeds the query once, and asks
each installed corpus for its ranking: the Memory corpus through the
:class:`~apive.retrieval.contracts.MemoryRanking` seam, and the Source
Passage corpus through :class:`~apive.retrieval.passage_ranking.PassageRanking`.
Item fusion (``apive.retrieval.items``) makes one list of items from both,
and the engine pages it.

Passages carry no Memory type or status. A search that asks for Memories only,
is narrowed to Memory types or admits no active Memory ranks Memories alone, as
does a Source or time facet passages do not carry. Entity hints only steer the Memory ranking.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Any

from apive.config import DEFAULT_SEARCH_LIMIT, RetrievalConfig
from apive.models import SearchResult
from apive.retrieval.contracts import MemoryQuery, MemoryRanking, RankedMemories, RetrievalQuery
from apive.retrieval.hits import MemoryHit, PassageHit, SearchHit, passage_card
from apive.retrieval.items import Item, fuse_items, merge_near_duplicates, passage_of_each_memory
from apive.retrieval.passage_ranking import PASSAGE_BM25_CHANNEL, PASSAGE_VECTOR_CHANNEL, PassageRanking
from apive.retrieval.query_embedding import QueryEmbedder
from apive.retrieval.rank_fusion import RankedChannelItem
from apive.storage.adapters.context import AccessScope, local_owner_scope
from apive.storage.adapters.protocols import PassageRecord
from apive.storage.filters import SourceFilter, SearchTimeRange
from apive.storage.passage_time import passage_time_key

__all__ = ["SearchEngine"]


class SearchEngine:
    """Ranked search over the corpora the edition installs.

    Parameters
    ----------
    memories : MemoryRanking | None
        The Memory corpus, when the Memory module is installed.
    passages : PassageRanking | None
        The Source Passage corpus, when this datastore keeps passages.
    embedder : QueryEmbedder
        Embeds each query once for every vector channel.
    config : RetrievalConfig
        The ranked window size.
    """

    def __init__(
        self,
        *,
        memories: MemoryRanking | None,
        passages: PassageRanking | None = None,
        embedder: QueryEmbedder,
        config: RetrievalConfig,
    ) -> None:
        if memories is None and passages is None:
            raise ValueError("A search engine searches at least one corpus")
        self.memories = memories
        self.passages = passages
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
        source_filter: SourceFilter | None = None,
        time_range: SearchTimeRange | None = None,
        top_k: int = DEFAULT_SEARCH_LIMIT,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Rank what the caller may see for ``query`` and return one page of items.

        ``scope`` is the caller's access; without one the search runs as the
        edition's fixed principal (OSS ADR 0054). An empty query lists Memories
        by the Source and time facets instead of ranking them.

        Returns
        -------
        dict
            ``results``: the page of :data:`~apive.retrieval.hits.SearchHit`;
            ``query_analysis`` and ``retrieval_intent``: how the query was read;
            ``total_candidates``, ``has_more`` and the paging fields;
            ``retrieval_time_ms``: wall-clock milliseconds for the search.
        """
        started = time.monotonic()
        scope = scope or local_owner_scope()
        if not query.strip():
            return {**await self._listing(scope, memory, source_filter, time_range, top_k, offset),
                    "retrieval_time_ms": _elapsed_ms(started)}

        window = max(max(1, self._config.rank_window_size), top_k + offset)
        retrieval_query = RetrievalQuery(
            text=query,
            source_filter=source_filter,
            time_range=time_range,
            window=window,
            embedding=self._embedder.once(query),
        )
        passages = self.passages if _admits_passages(memory) else None
        ranking, passage_channels = await asyncio.gather(
            self._memory_ranking(retrieval_query, scope, memory),
            _passage_channels(passages, retrieval_query, scope),
        )
        memory_ids = () if ranking is None else tuple(ranking.memory_ids)
        items = fuse_items(
            memory_ids,
            await self._memory_passages(passages, ranking, retrieval_query, scope),
            passage_channels,
        )
        ranked, records = await _checked_and_merged(passages, items, scope, window)
        page = ranked[offset : offset + top_k]
        return {
            **_diagnostics(ranking, passages=passages is not None),
            "results": await self._hits(page, ranking, memory_ids, passages, records, scope),
            "total_candidates": len(items),
            "candidate_count_kind": "windowed",
            "ranking_window_size": window,
            "limit": top_k,
            "offset": offset,
            "has_more": offset + len(page) < len(ranked),
            "retrieval_time_ms": _elapsed_ms(started),
        }

    async def _memory_ranking(
        self, query: RetrievalQuery, scope: AccessScope, memory: MemoryQuery
    ) -> RankedMemories | None:
        return None if self.memories is None else await self.memories.rank(query, scope, memory)

    async def _listing(
        self,
        scope: AccessScope,
        memory: MemoryQuery,
        source_filter: SourceFilter | None,
        time_range: SearchTimeRange | None,
        top_k: int,
        offset: int,
    ) -> dict[str, Any]:
        """The page of a query without words: Memories listed by the Source and time facets."""
        if self.memories is None:
            return {
                "query_analysis": {"detected_entities": [], "strategies_used": []},
                "results": [],
                "total_candidates": 0,
                "total_count": 0,
                "candidate_count_kind": "exact",
                "ranking_window_size": 0,
                "limit": top_k,
                "offset": offset,
                "has_more": False,
            }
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
        }

    async def _memory_passages(
        self,
        passages: PassageRanking | None,
        ranking: RankedMemories | None,
        query: RetrievalQuery,
        scope: AccessScope,
    ) -> dict[str, str]:
        """Each ranked Memory's passage, among the passages the caller may read and the query's facets admit."""
        if ranking is None or passages is None or self.memories is None:
            return {}
        references = await self.memories.references(ranking)
        refs = list(dict.fromkeys(ref for memory_refs in references.values() for ref in memory_refs))
        return passage_of_each_memory(references, await passages.passages_for_ranges(refs, query, scope))

    async def _hits(
        self,
        page: Sequence[Item],
        ranking: RankedMemories | None,
        memory_ids: Sequence[str],
        passages: PassageRanking | None,
        records: dict[str, PassageRecord],
        scope: AccessScope,
    ) -> list[SearchHit]:
        rank_of = {memory_id: rank for rank, memory_id in enumerate(memory_ids)}
        wanted = sorted({m for item in page for m in item.memory_ids}, key=rank_of.__getitem__)
        cards: dict[str, SearchResult] = {}
        if ranking is not None and self.memories is not None and wanted:
            cards = {card.memory_id: card for card in await self.memories.cards(ranking, wanted, scope)}
        units = {records[item.passage_id].source_unit_id for item in page if item.passage_id is not None}
        documents = await passages.documents(sorted(units), scope) if passages is not None and units else {}
        hits: list[SearchHit] = []
        for item in page:
            memories = tuple(cards[m] for m in sorted(item.memory_ids, key=rank_of.__getitem__) if m in cards)
            if item.passage_id is None:
                if memories:
                    hits.append(MemoryHit(memory=memories[0], score=item.score, contributions=item.contributions))
                continue
            record = records[item.passage_id]
            document = documents.get(record.source_unit_id)
            if document is None:
                # Its Source stopped being readable after the ranking read the passage.
                continue
            hits.append(PassageHit(
                passage=passage_card(record, document),
                memories=memories,
                score=item.score,
                contributions=item.contributions,
            ))
        return hits


def _admits_passages(memory: MemoryQuery) -> bool:
    """Whether passages take part: the search is not for Memories alone, and it shows active Memories of every type."""
    return not memory.memories_only and not memory.memory_types and "active" in memory.allowed_statuses


async def _passage_channels(
    passages: PassageRanking | None, query: RetrievalQuery, scope: AccessScope
) -> dict[str, list[RankedChannelItem]]:
    return {} if passages is None else await passages.rank(query, scope)


async def _checked_and_merged(
    passages: PassageRanking | None, items: Sequence[Item], scope: AccessScope, window: int,
) -> tuple[list[Item], dict[str, PassageRecord]]:
    """Resolve fused ties across the window edge before merging and paging."""
    if passages is None:
        return list(items[:window]), {}
    end = min(window, len(items))
    while end < len(items) and items[end].score == items[end - 1].score:
        end += 1
    candidates = items[:end]
    passage_ids = [item.passage_id for item in candidates if item.passage_id is not None]
    records = await passages.records(passage_ids, scope)
    readable = [item for item in candidates if item.passage_id is None or item.passage_id in records]

    def order(item: Item) -> tuple[float, bool, int, str]:
        # Standalone Memories keep their existing tie precedence and relative order.
        if item.passage_id is None:
            return -item.score, False, 0, ""
        record = records[item.passage_id]
        return -item.score, True, -passage_time_key(record.document_time), item.passage_id

    readable.sort(key=order)
    readable = readable[:window]
    merged = merge_near_duplicates(
        readable,
        await passages.embeddings([pid for pid in passage_ids if pid in records]),
        {pid: record.document_time for pid, record in records.items()},
    )
    return merged, records


def _diagnostics(ranking: RankedMemories | None, *, passages: bool) -> dict[str, Any]:
    """How the query was read: the Memory ranking's analysis, with the passage channels that ran."""
    diagnostics = dict(ranking.diagnostics) if ranking is not None else {
        "query_analysis": {"detected_entities": [], "strategies_used": []},
    }
    if passages:
        analysis = dict(diagnostics["query_analysis"])
        analysis["strategies_used"] = [*analysis.get("strategies_used", []), PASSAGE_VECTOR_CHANNEL, PASSAGE_BM25_CHANNEL]
        diagnostics["query_analysis"] = analysis
    return diagnostics


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
