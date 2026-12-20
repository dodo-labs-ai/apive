"""Passage time breaks score ties both within a channel and across fused items."""

from __future__ import annotations

import pytest

from apive.config import RetrievalConfig
from apive.retrieval.passage_ranking import PassageRanking
from apive.retrieval.query_embedding import QueryEmbedder
from apive.retrieval.search import SearchEngine
from apive.source_structure.source_passages import passage_id
from apive.storage.adapters.context import AccessScope
from apive.storage.adapters.sqlite import SqlitePassageStore, SqliteVectorStore
from apive.storage.database import Database
from tests.support.embedding_fixture import unconfigured_embedding
from tests.support.source_passage_fixture import page_projection


class Neighbors:
    def __init__(self, hits):
        self.hits = hits

    async def query(self, embedding, scope, limit, *, source_filter, time_range):
        return self.hits[:limit]

    async def get_embeddings(self, passage_ids):
        return {}


@pytest.mark.parametrize("mode", ["keyword", "vector", "fusion", "cutoff", "unequal"])
async def test_time_only_breaks_ties_before_paging(tmp_path, mode):
    db = Database(str(tmp_path / "test.db"))
    await db.connect()
    try:
        await db.upsert_source("manual", "notion", "Guide", "{}", "workspace", "alice", created_by_user_id="alice")
        old, new = sorted(("one", "two"), key=lambda rev: passage_id(rev, 0))
        first, second = passage_id(old, 0), passage_id(new, 0)
        for revision, stamp in [(old, "2020-01-01T00:00:00Z"), (new, "2026-01-01T00:00:00Z")]:
            body = "orchid"
            if mode in {"fusion", "cutoff", "unequal"} and revision == old:
                body = "orchid orchid orchid"
            await db.record_source_projection(page_projection(
                revision, revision, f"# Guide\n\n{body}.\n", unit=revision, source_id="manual", observed_at=stamp,
            ))
        hits = [(second, 1.0), (first, 0.5)] if mode in {"fusion", "cutoff"} else []
        if mode == "vector":
            hits = [(first, 1.0), (second, 1.0)]
        engine = SearchEngine(
            memories=None, passages=PassageRanking(SqlitePassageStore(db), Neighbors(hits)),
            embedder=QueryEmbedder(unconfigured_embedding(), SqliteVectorStore(None), provider=lambda _: [1.]),
            config=RetrievalConfig(rank_window_size=1 if mode == "cutoff" else 2),
        )
        expected = [first, second] if mode == "unequal" else [second, first]
        for offset in (0, 1):
            result = await engine.search(
                "violet" if mode == "vector" else "orchid", top_k=1, offset=offset,
                scope=AccessScope(user_id="alice", include_private=False, active_project=None, scope_mode="workspace"),
            )
            assert [hit.passage.id for hit in result["results"]] == [expected[offset]]
    finally:
        await db.close()
