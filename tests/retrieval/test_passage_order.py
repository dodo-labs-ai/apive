"""Passage ordering and document-local deduplication before paging."""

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
    def __init__(self, hits, embeddings=None):
        self.embeddings = embeddings or {}
        self.hits = hits

    async def query(self, embedding, scope, limit, *, source_filter, time_range):
        return self.hits[:limit]

    async def get_embeddings(self, passage_ids):
        return {pid: self.embeddings[pid] for pid in passage_ids if pid in self.embeddings}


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


@pytest.mark.parametrize(
    ("same_page_vector", "merges"), [([1., 0.], True), ([0., 1.], False), (None, False)],
    ids=["duplicate", "distinct", "missing"],
)
async def test_only_duplicates_in_the_same_document_collapse_before_paging(tmp_path, same_page_vector, merges):
    db = Database(str(tmp_path / "pages.db"))
    await db.connect()
    try:
        await db.upsert_source("manual", "notion", "Guide", "{}", "workspace", "alice", created_by_user_id="alice")
        for page, stamp in [("one", "2024-01-01T00:00:00Z"), ("two", "2026-01-01T00:00:00Z")]:
            await db.record_source_projection(page_projection(
                page, page, unit=page, source_id="manual", observed_at=stamp,
            ))
        first, other, last = passage_id("one", 0), passage_id("two", 0), passage_id("one", 1)
        vectors = {first: [1., 0.], other: [1., 0.]}
        if same_page_vector is not None:
            vectors[last] = same_page_vector
        neighbors = Neighbors([(first, 0.9), (other, 0.8), (last, 0.7)], vectors)
        engine = SearchEngine(
            memories=None, passages=PassageRanking(SqlitePassageStore(db), neighbors),
            embedder=QueryEmbedder(unconfigured_embedding(), SqliteVectorStore(None), provider=lambda _: [1., 0.]),
            config=RetrievalConfig(),
        )
        scope = AccessScope(user_id="alice", include_private=False, active_project=None, scope_mode="workspace")
        result = await engine.search("violet", scope=scope, top_k=1)
        rest = await engine.search("violet", scope=scope, top_k=5, offset=1)

        assert [hit.passage.id for hit in result["results"]] == [first]
        assert result["has_more"]
        expected = [other] if merges else [other, last]
        assert [hit.passage.id for hit in rest["results"]] == expected
        assert not rest["has_more"]
    finally:
        await db.close()
