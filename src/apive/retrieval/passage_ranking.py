"""The Source Passage corpus as search ranks it: a vector channel and a BM25 channel.

Both channels rank only what the caller may read under the request's facets.
Each channel applies visibility, project mode and the Source and time facets
in its own query, before its limit. Source readability lives only in
relational storage, so every passage the vector index returns is checked
against relational truth before it takes part in fusion. A channel that fails is
logged and ranks nothing, so the other channels still answer.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

from apive.retrieval.contracts import RetrievalQuery
from apive.retrieval.rank_fusion import RankedChannelItem
from apive.storage.adapters.context import AccessScope
from apive.storage.passage_time import passage_time_key
from apive.storage.adapters.protocols import StoredDocument, PassageRecord, PassageStore, PassageVectorStore, RangeRef

__all__ = ["PASSAGE_BM25_CHANNEL", "PASSAGE_VECTOR_CHANNEL", "PassageRanking"]

PASSAGE_VECTOR_CHANNEL = "passage_vector"
PASSAGE_BM25_CHANNEL = "passage_bm25"

logger = logging.getLogger(__name__)


class PassageRanking:
    """The passages of one store and its vector collection."""

    def __init__(self, store: PassageStore, vectors: PassageVectorStore) -> None:
        self._store = store
        self._vectors = vectors

    async def rank(self, query: RetrievalQuery, scope: AccessScope) -> dict[str, list[RankedChannelItem]]:
        """Each channel's passages for ``query``, best first, up to the query's window."""
        names = (PASSAGE_VECTOR_CHANNEL, PASSAGE_BM25_CHANNEL)
        results = await asyncio.gather(self._vector(query, scope), self._bm25(query, scope), return_exceptions=True)
        channels: dict[str, list[RankedChannelItem]] = {}
        for name, result in zip(names, results, strict=True):
            if isinstance(result, Exception):
                logger.error("Channel %s failed: %s", name, result, exc_info=result)
                result = []
            elif isinstance(result, BaseException):
                raise result
            channels[name] = result
        return channels

    async def records(self, passage_ids: Sequence[str], scope: AccessScope) -> dict[str, PassageRecord]:
        """The passages of ``passage_ids`` the caller may read now."""
        return await self._store.get_many(passage_ids, scope)

    async def documents(self, source_unit_ids: Sequence[str], scope: AccessScope) -> dict[str, StoredDocument]:
        """The documents of ``source_unit_ids`` the caller may read now, by Source Unit id."""
        return await self._store.documents(source_unit_ids, scope)

    async def passages_for_ranges(
        self, refs: Sequence[RangeRef], query: RetrievalQuery, scope: AccessScope
    ) -> dict[RangeRef, str]:
        """The passage each position falls in, among the passages the caller may read and the query's facets admit.

        A position whose passage the facets leave out maps to nothing, so a
        Memory's item is never a passage its search excludes.
        """
        mapped = await self._store.passages_for_ranges(refs, scope)
        if query.source_filter is None and (query.time_range is None or query.time_range.is_empty()):
            return mapped
        admitted = await self._store.get_many(
            sorted(set(mapped.values())),
            scope,
            source_filter=query.source_filter,
            time_range=query.time_range,
        )
        return {ref: passage_id for ref, passage_id in mapped.items() if passage_id in admitted}

    async def embeddings(self, passage_ids: Sequence[str]) -> dict[str, list[float]]:
        """The stored vectors of ``passage_ids``; a passage not yet embedded has none.

        When the index cannot be read, no passage has a vector, so no passages merge.
        """
        try:
            return await self._vectors.get_embeddings(passage_ids)
        except Exception as error:
            logger.error("Passage vectors could not be read: %s", error, exc_info=error)
            return {}

    async def _bm25(self, query: RetrievalQuery, scope: AccessScope) -> list[RankedChannelItem]:
        # The store compares BM25 to nine decimals. Re-sorting its raw
        # floats in fusion would undo both that precision and the time tie.
        hits = await self._store.search_bm25(
            query.text, scope, source_filter=query.source_filter, time_range=query.time_range, limit=query.window,
        )
        return _ranked(hits)

    async def _vector(self, query: RetrievalQuery, scope: AccessScope) -> list[RankedChannelItem]:
        embedding = await query.embedding()
        if embedding is None:
            return []
        nearest = await self._vectors.query(
            embedding, scope, query.window, source_filter=query.source_filter, time_range=query.time_range,
        )
        readable = await self._store.get_many(
            [passage_id for passage_id, _ in nearest],
            scope,
            source_filter=query.source_filter,
            time_range=query.time_range,
        )
        # The relational record owns the original time, even if the vector
        # index still carries metadata from a previous write.
        hits = [(pid, score) for pid, score in nearest if pid in readable]
        hits.sort(key=lambda hit: (-hit[1], -passage_time_key(readable[hit[0]].document_time), hit[0]))
        return _ranked(hits)


def _ranked(hits: Sequence[tuple[str, float]]) -> list[RankedChannelItem]:
    return [
        RankedChannelItem(item_id=pid, score=score, rank=rank)
        for rank, (pid, score) in enumerate(hits, start=1)
    ]
