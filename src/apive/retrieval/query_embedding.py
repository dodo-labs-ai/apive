"""Embed a search query in the vector space of the index in use."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from apive.llm.embedding import (
    EmbeddingIndexMismatch,
    EmbeddingNotConfigured,
    EmbeddingRuntime,
    embed_query_for_index,
)
from apive.storage.adapters.protocols import VectorStore

logger = logging.getLogger(__name__)


class QueryEmbedder:
    """Embeds queries for the vector index, or reports that it cannot.

    ``serves_another_index`` says whether the latest query found the index
    built with another embedding model than this embedder's. Whoever keeps the
    embedder builds it again when the model in use has changed since.
    """

    def __init__(
        self,
        embedding: EmbeddingRuntime,
        index: VectorStore,
        *,
        provider: Callable[[str], list[float] | None] | None = None,
    ) -> None:
        self._embedding = embedding
        self._index = index
        self._provider = provider
        self.serves_another_index = False

    def once(self, text: str) -> Callable[[], Awaitable[list[float] | None]]:
        """A function that embeds ``text`` on its first call and returns the same vector after.

        Callers that ask at the same time share the one computation.
        """
        computed: list[asyncio.Future[list[float] | None]] = []

        async def embedding() -> list[float] | None:
            if not computed:
                computed.append(asyncio.ensure_future(self.embed(text)))
            return await computed[0]

        return embedding

    async def embed(self, text: str) -> list[float] | None:
        """Return the query's vector, or ``None`` when it cannot be embedded.

        Without a vector a search ranks from its other channels.
        """
        if self._provider is not None:
            try:
                return self._provider(text)
            except Exception:
                logger.exception("Injected embedding provider failed for query")
                return None

        try:
            vector = await embed_query_for_index(self._embedding, self._index, text)
            self.serves_another_index = False
            return vector
        except EmbeddingIndexMismatch:
            if not self.serves_another_index:
                logger.warning(
                    "Vector search is off: the vector index was built with another embedding model. "
                    "Searches answer from their other channels until the index is rebuilt."
                )
            self.serves_another_index = True
        except EmbeddingNotConfigured:
            # Without an embedding model search is keyword-only by design.
            pass
        except Exception:
            logger.exception("Embedding computation failed for query")
        return None
