"""Passage terms: the terms a passage is indexed under and a query matches, the same for every store."""

from __future__ import annotations

import json
import math
import threading
from collections import Counter

import pytest

from memforge.source_structure.source_passages import passage_id
from memforge.storage.adapters.context import AccessScope
from memforge.storage.adapters.sqlite import SqlitePassageStore
from memforge.storage.database import Database
from memforge.storage.passage_terms import passage_term_counts, query_terms, query_words
from memforge.storage.passages import unit_title_text
from tests.source_passage_fixture import page_projection, table_rows

# Text that exercises every rule of the tokenizer: separators, underscores and
# apostrophes, digits, words shorter than Porter stems and longer than it
# stems, diacritics, fullwidth letters and Chinese.
CONFORMANCE_TEXT = (
    "# Deployment runbook\n\n"
    "The deployments of foo_bar failed; it's re-running at 03:00 with x2 retries.\n\n"
    "## Café naïve Ærø\n\n"
    "Approvers approve approvals. ＡＢＣ fullwidth, 中文检索 and 支付审批.\n\n"
    f"## Edge words\n\nab a i {'antidisestablishmentarianism' * 3} generalizations ponies caresses\n"
)

PROJECTION_TITLE = "Deployment guide"


def _scope(user: str) -> AccessScope:
    return AccessScope(user_id=user, include_private=False, allowed_statuses=("active",), active_project=None, scope_mode="workspace")


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "terms.db"))
    await database.connect()
    await database.upsert_source(
        "src-1", "notion", "Runbooks", "{}", "workspace", "alice",
        created_by_user_id="alice", project_binding={"mode": "fixed", "project_key": "OPS"},
    )
    await database.record_source_projection(
        page_projection("run-1", "rev-1", CONFORMANCE_TEXT, title=PROJECTION_TITLE),
    )
    yield database
    await database.close()


async def test_a_passage_is_indexed_under_the_terms_fts5_holds_for_it(db) -> None:
    await db.db.execute(
        "CREATE VIRTUAL TABLE temp.passage_tokens USING fts5vocab(main, source_passages_fts, instance)",
    )
    rows = await table_rows(
        db,
        """SELECT f.passage_id, v.term FROM temp.passage_tokens v
             JOIN source_passages_fts f ON f.rowid = v.doc""",
    )
    indexed: dict[str, Counter[str]] = {}
    for identifier, term in rows:
        indexed.setdefault(str(identifier), Counter())[str(term)] += 1
    passages = await table_rows(
        db,
        """SELECT p.id, u.title_json, p.heading_path_json, p.body
             FROM source_passages p JOIN source_units u ON u.id = p.source_unit_id
            ORDER BY p.ordinal""",
    )
    assert len(passages) > 1
    for identifier, title_json, heading_path_json, body in passages:
        counts = passage_term_counts([unit_title_text(title_json), *json.loads(heading_path_json), body])
        assert counts == dict(indexed[str(identifier)])


def test_terms_are_folded_split_and_stemmed() -> None:
    counts = passage_term_counts(["The deployments of foo_bar it's Café ＡＢＣ 中文检索"])
    assert counts == {
        "the": 1, "deploy": 1, "of": 1, "foo": 1, "bar": 1, "it": 1, "s": 1, "cafe": 1, "ａｂｃ": 1, "中文检索": 1,
    }
    assert passage_term_counts(["approvals approve", "", "approvers"]) == {"approv": 3}


def test_a_stem_cut_inside_a_character_reads_with_a_replacement_character() -> None:
    # Porter drops one of two equal trailing bytes, here the last byte of 充.
    assert query_terms("demo充ing") == {"demo\ufffd": 1}
    assert passage_term_counts(["demo充ing"]) == {"demo\ufffd": 1}
    assert query_words("demo充ing") == ["demo充ing"]


def test_words_longer_than_porter_stems_and_invalid_text_still_tokenize() -> None:
    long_word = "deployments" * 7
    assert query_terms(f"{long_word} ab") == {long_word: 1, "ab": 1}
    assert query_words("\ud800abc") == ["abc"]


def test_a_query_term_counts_once_for_each_word_stemmed_to_it() -> None:
    assert query_terms("running run Runs ran") == {"run": 3, "ran": 1}
    assert query_words("running run Runs ran") == ["running", "run", "runs", "ran"]


def test_an_underscore_separates_query_words() -> None:
    assert query_words("foo_bar") == ["foo", "bar"]
    assert query_terms("") == {} and query_words("  ;; ") == []


def test_each_thread_tokenizes_on_its_own_connection() -> None:
    results: list[dict[str, int]] = []
    threads = [threading.Thread(target=lambda: results.append(query_terms("deployments failed"))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [{"deploy": 1, "fail": 1}] * 4


async def test_bm25_matches_any_part_of_an_underscored_query_word(db) -> None:
    store = SqlitePassageStore(db)
    hits = await store.search_bm25("foo_qux", _scope("alice"), source_filter=None, time_range=None, limit=10)
    assert [identifier for identifier, _ in hits] == [passage_id("rev-1", 0)]


async def test_bm25_weighs_a_term_once_for_each_query_word_stemmed_to_it(db) -> None:
    store = SqlitePassageStore(db)
    once = await store.search_bm25("deployment", _scope("alice"), source_filter=None, time_range=None, limit=10)
    twice = await store.search_bm25("deployment deployments", _scope("alice"), source_filter=None, time_range=None, limit=10)
    assert [identifier for identifier, _ in twice] == [identifier for identifier, _ in once]
    assert [round(score, 9) for _, score in twice] == [round(2 * score, 9) for _, score in once]


async def test_bm25_over_the_term_counts_is_the_score_fts5_gives(db) -> None:
    """A store that keeps term counts scores as FTS5 does: equal field weights, k1 1.2, b 0.75, IDF floored at 1e-6."""

    passages = await table_rows(
        db,
        """SELECT p.id, u.title_json, p.heading_path_json, p.body
             FROM source_passages p JOIN source_units u ON u.id = p.source_unit_id""",
    )
    counts = {
        str(identifier): passage_term_counts([unit_title_text(title_json), *json.loads(heading_path_json), body])
        for identifier, title_json, heading_path_json, body in passages
    }
    rows = len(counts)
    average_length = sum(sum(terms.values()) for terms in counts.values()) / rows
    query = "deployment approvals approve edge naive"

    def score(terms: dict[str, int]) -> float:
        total = 0.0
        length = sum(terms.values())
        for term, occurrences in query_terms(query).items():
            hits = sum(1 for other in counts.values() if term in other)
            idf = max(math.log((rows - hits + 0.5) / (hits + 0.5)), 1e-6)
            frequency = terms.get(term, 0)
            total += occurrences * idf * frequency * 2.2 / (frequency + 1.2 * (0.25 + 0.75 * length / average_length))
        return total

    expected = sorted(
        ((identifier, score(terms)) for identifier, terms in counts.items() if score(terms) > 0),
        key=lambda hit: (-hit[1], hit[0]),
    )
    hits = await SqlitePassageStore(db).search_bm25(
        query, _scope("alice"), source_filter=None, time_range=None, limit=10,
    )
    assert [identifier for identifier, _ in hits] == [identifier for identifier, _ in expected]
    assert [round(value, 9) for _, value in hits] == [round(value, 9) for _, value in expected]
