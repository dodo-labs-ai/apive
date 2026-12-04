"""Stand-ins that fix the order search ranks in: a Memory vector collection and a passage vector index."""

from __future__ import annotations

from collections.abc import Sequence

from memforge.storage.adapters.context import AccessScope


class MemoryCollection:
    """The Memory vector collection: every seeded Memory, nearest first in the order the test seeded them."""

    def __init__(self) -> None:
        self.ids: list[str] = []

    def query(self, *, query_embeddings, n_results, **_):
        ids = self.ids[:n_results]
        return {
            "ids": [ids for _ in query_embeddings],
            "distances": [[0.01 * (rank + 1) for rank in range(len(ids))] for _ in query_embeddings],
        }

    def upsert(self, **_):
        pass

    def delete(self, **_):
        pass

    def get(self, **_):
        return {"ids": []}


class PassageVectors:
    """A passage vector index that returns ``nearest``, best first, and holds ``embeddings``."""

    def __init__(self, nearest: Sequence[str] = (), embeddings: dict[str, list[float]] | None = None) -> None:
        self.nearest = list(nearest)
        self.embeddings = dict(embeddings or {})

    async def query(
        self, embedding: Sequence[float], scope: AccessScope, limit: int, *, source_filter, time_range
    ) -> list[tuple[str, float]]:
        return [(pid, 0.9 - 0.01 * rank) for rank, pid in enumerate(self.nearest[:limit])]

    async def get_embeddings(self, passage_ids: Sequence[str]) -> dict[str, list[float]]:
        return {pid: self.embeddings[pid] for pid in passage_ids if pid in self.embeddings}
