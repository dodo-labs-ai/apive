"""Build the search engine from storage adapters and models.

This is composition: it is the one place that puts the Memory corpus behind
the engine's seam, so the retrieval package never imports the Memory module,
and that adds the Source Passage corpus where the datastore keeps passages.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from memforge.config import RetrievalConfig
from memforge.llm.embedding import EmbeddingRuntime
from memforge.memory.search import MemorySearch
from memforge.retrieval.passage_ranking import PassageRanking
from memforge.retrieval.query_embedding import QueryEmbedder
from memforge.retrieval.search import SearchEngine
from memforge.storage.adapters.protocols import KeywordSearch, RelationalStore, VectorStore


def assemble_search_engine(
    *,
    relational: RelationalStore,
    keyword: KeywordSearch,
    vector: VectorStore,
    embedding: EmbeddingRuntime,
    config: RetrievalConfig,
    structured_llm_client: Any | None = None,
    embedding_provider: Callable[[str], list[float] | None] | None = None,
    passages: PassageRanking | None = None,
) -> SearchEngine:
    """A search engine over the Memory corpus held by these adapters, and ``passages`` when given.

    ``embedding_provider`` replaces the embedding runtime for queries, for
    callers that already hold query vectors.
    """
    return SearchEngine(
        memories=MemorySearch(
            relational=relational,
            keyword=keyword,
            vector=vector,
            config=config,
            structured_llm_client=structured_llm_client,
        ),
        passages=passages,
        embedder=QueryEmbedder(embedding, vector, provider=embedding_provider),
        config=config,
    )
