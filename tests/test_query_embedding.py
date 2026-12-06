from __future__ import annotations

import logging

import pytest

from apive.llm.embedding import EmbeddingNotConfigured
from apive.retrieval.query_embedding import QueryEmbedder


class _Runtime:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def embeds_for(self, fingerprint: str | None) -> bool | None:
        return None

    async def embed_query(self, text: str) -> list[float]:
        raise self._error


class _Index:
    async def index_fingerprint(self) -> str | None:
        return None


@pytest.mark.asyncio
async def test_a_query_without_an_embedding_model_is_keyword_only_and_logs_no_error(caplog) -> None:
    embedder = QueryEmbedder(_Runtime(EmbeddingNotConfigured("not configured")), _Index())

    with caplog.at_level(logging.DEBUG, logger="apive.retrieval.query_embedding"):
        assert await embedder.embed("deploy steps") is None

    assert not caplog.records


@pytest.mark.asyncio
async def test_a_failed_query_embedding_is_logged_with_its_error(caplog) -> None:
    embedder = QueryEmbedder(_Runtime(RuntimeError("provider down")), _Index())

    with caplog.at_level(logging.ERROR, logger="apive.retrieval.query_embedding"):
        assert await embedder.embed("deploy steps") is None

    assert [record.message for record in caplog.records] == ["Embedding computation failed for query"]
