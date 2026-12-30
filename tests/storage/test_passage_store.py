"""The PassageStore contract on SQLite: the passage reads search makes, each under the caller's scope."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from apive.source_structure.source_passages import compile_source_passages, passage_id
from apive.storage.adapters.context import AccessScope
from apive.storage.adapters.protocols import PassageStore, PassageVectorOutbox, RangeRef
from apive.storage.adapters.sqlite import SqlitePassageStore
from apive.storage.database import Database
from apive.storage.filters import SourceFilter, SearchTimeRange
from tests.support.source_passage_fixture import GUIDE, page_projection

PRIVATE_NOTES = "# Payroll\n\nBob keeps the payroll approvers list here.\n"


def _scope(user: str, *, private: bool = False, mode: str = "project-first", project: str | None = None) -> AccessScope:
    return AccessScope(
        user_id=user, include_private=private, active_project=project, scope_mode=mode,
    )


ALICE = _scope("alice")
BOB = _scope("bob", private=True)


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "passages.db"))
    await database.connect()
    await database.upsert_source(
        "src-1", "notion", "Handbook", "{}", "workspace", "alice",
        created_by_user_id="alice", project_binding={"mode": "fixed", "project_key": "PAYR"},
    )
    await database.upsert_source(
        "src-2", "notion", "Bob's notes", "{}", "private", "bob",
        created_by_user_id="bob", project_binding={"mode": "fixed", "project_key": "PAYR"},
    )
    await database.record_source_projection(page_projection("run-1", "rev-1"))
    await database.record_source_projection(page_projection(
        "run-2", "rev-2", PRIVATE_NOTES, unit="unit-2", source_id="src-2", observed_at="2026-09-01T00:00:00Z",
    ))
    yield database
    await database.close()


@pytest.fixture
def store(db) -> SqlitePassageStore:
    return SqlitePassageStore(db)


MONTHLY, APPROVERS = passage_id("rev-1", 0), passage_id("rev-1", 1)
BOBS = passage_id("rev-2", 0)


async def _search(store, query: str, scope: AccessScope, *, source_filter=None, time_range=None, limit: int = 10):
    hits = await store.search_bm25(query, scope, source_filter=source_filter, time_range=time_range, limit=limit)
    return [identifier for identifier, _score in hits]


def test_the_sqlite_store_is_a_passage_store_and_keeps_the_vector_outbox(store) -> None:
    assert isinstance(store, PassageStore)
    assert isinstance(store, PassageVectorOutbox)


async def test_bm25_ranks_the_passages_that_match_any_word_best_first(store) -> None:
    # Each passage matches one word; the shorter passage scores higher.
    assert await _search(store, "monthly approvers", ALICE) == [MONTHLY, APPROVERS]
    assert await _search(store, "A7 approvers", ALICE) == [APPROVERS]
    hits = await store.search_bm25("approvers payroll", ALICE, source_filter=None, time_range=None, limit=10)
    assert [identifier for identifier, _ in hits] == [APPROVERS, MONTHLY]
    assert hits[0][1] > hits[1][1]


async def test_a_private_source_is_read_only_by_its_owner(store) -> None:
    assert await _search(store, "approvers", BOB) == [APPROVERS, BOBS]
    assert await _search(store, "approvers", _scope("bob")) == [APPROVERS]
    assert await _search(store, "approvers", _scope("alice", private=True)) == [APPROVERS]


async def test_a_source_the_caller_cannot_read_hides_its_passages(db, store) -> None:
    await db.set_source_subscription("src-1", "alice", False)
    assert await _search(store, "approvers", ALICE) == []
    assert await _search(store, "approvers", _scope("carol")) == [APPROVERS]

    await db.db.execute("UPDATE sources SET access_state = 'changing' WHERE id = 'src-1'")
    await db.db.commit()
    assert await _search(store, "approvers", _scope("carol")) == []
    await db.set_source_subscription("src-1", "alice", True)
    assert await _search(store, "approvers", ALICE) == [APPROVERS]


async def test_project_mode_reads_only_the_active_project(store) -> None:
    assert await _search(store, "approvers", _scope("alice", mode="project", project="OPS")) == []
    assert await _search(store, "approvers", _scope("alice", mode="project", project="PAYR")) == [APPROVERS]


async def test_the_source_and_time_facets_apply_before_the_limit(store) -> None:
    only_bobs = SourceFilter(source_ids=("src-2",))
    assert await _search(store, "approvers payroll", BOB, source_filter=only_bobs, limit=1) == [BOBS]

    since_august = SearchTimeRange(after=datetime(2026, 8, 1, tzinfo=timezone.utc))
    assert await _search(store, "approvers payroll", BOB, time_range=since_august) == [BOBS]
    # A stored "Z" time and an "+00:00" bound of the same instant compare equal.
    from_july = SearchTimeRange(after=datetime(2026, 7, 1, tzinfo=timezone.utc))
    assert set(await _search(store, "approvers", BOB, time_range=from_july)) == {APPROVERS, BOBS}
    before_july = SearchTimeRange(before=datetime(2026, 7, 1, tzinfo=timezone.utc))
    assert await _search(store, "approvers", BOB, time_range=before_july) == []


async def test_get_many_reads_only_the_passages_the_facets_admit(store) -> None:
    both = [APPROVERS, BOBS]
    assert set(await store.get_many(both, BOB, source_filter=SourceFilter(source_ids=("src-2",)))) == {BOBS}
    since_august = SearchTimeRange(after=datetime(2026, 8, 1, tzinfo=timezone.utc))
    assert set(await store.get_many(both, BOB, time_range=since_august)) == {BOBS}
    by_repository = SourceFilter(repo_identifiers=("github.example.com/acme/payroll",))
    assert await store.get_many(both, BOB, source_filter=by_repository) == {}
    memory_time = SearchTimeRange(after=datetime(2020, 1, 1, tzinfo=timezone.utc), date_type="memory_updated_at")
    assert await store.get_many(both, BOB, time_range=memory_time) == {}


async def test_a_facet_passages_do_not_carry_admits_no_passage(store) -> None:
    by_repository = SourceFilter(repo_identifiers=("github.example.com/acme/payroll",))
    assert await _search(store, "approvers", BOB, source_filter=by_repository) == []
    memory_time = SearchTimeRange(after=datetime(2020, 1, 1, tzinfo=timezone.utc), date_type="memory_updated_at")
    assert await _search(store, "approvers", BOB, time_range=memory_time) == []


async def test_a_query_without_words_or_room_finds_nothing(store) -> None:
    assert await _search(store, "  ?! ", ALICE) == []
    assert await _search(store, "approvers", ALICE, limit=0) == []
    # Query syntax is read as words, never as FTS5 operators.
    assert await _search(store, 'approvers" OR "monthly', ALICE) == [MONTHLY, APPROVERS]


async def test_get_many_returns_the_passages_the_caller_may_read(store) -> None:
    read = await store.get_many([APPROVERS, BOBS, "missing"], ALICE)

    assert set(read) == {APPROVERS}
    passage = read[APPROVERS]
    assert (passage.source_id, passage.observation_revision_id, passage.ordinal) == ("src-1", "rev-1", 1)
    assert passage.title == "Notion page\nTitle: Payroll guide"
    assert passage.heading_path == ("Payroll", "Approvals")
    assert passage.body == "A7 needs two approvers."
    assert (passage.document_time, passage.visibility, passage.project_key) == (
        "2026-07-01T00:00:00Z", "workspace", "PAYR",
    )
    assert set(await store.get_many([APPROVERS, BOBS], BOB)) == {APPROVERS, BOBS}
    assert await store.get_many([], BOB) == {}


async def test_a_position_maps_to_the_passage_it_falls_in(store) -> None:
    monthly, approvers = compile_source_passages(page_projection("run-1", "rev-1").observation_revisions[0])
    inside = RangeRef("rev-1", approvers.ranges[0][0] + 1)
    heading = RangeRef("rev-1", 0)
    past_the_end = RangeRef("rev-1", len(GUIDE) + 10)
    no_range = RangeRef("rev-1", None)
    replaced = RangeRef("rev-old", 3)
    private = RangeRef("rev-2", 0)

    mapped = await store.passages_for_ranges([inside, heading, past_the_end, no_range, replaced, private], ALICE)

    assert mapped == {
        inside: APPROVERS,
        # A heading before the first range maps to the passage that starts next.
        heading: MONTHLY,
        past_the_end: MONTHLY,
        no_range: MONTHLY,
    }
    assert monthly.ranges[0][0] > 0
    assert (await store.passages_for_ranges([private], BOB)) == {private: BOBS}
    assert await store.passages_for_ranges([], BOB) == {}


async def test_a_position_in_a_unit_cut_at_the_ceiling_maps_to_its_first_piece(db, store) -> None:
    long_section = (
        "# Payroll\n\nA short introduction.\n\n## Runbook\n\n"
        + " ".join(f"step{index} restarts the payroll worker" for index in range(700))
        + "\n"
    )
    await db.record_source_projection(page_projection("run-3", "rev-3", long_section, unit="unit-3"))
    pieces = compile_source_passages(page_projection("run-3", "rev-3", long_section, unit="unit-3").observation_revisions[0])
    shared = [piece for piece in pieces if piece.ranges == pieces[1].ranges]
    # The long unit is cut into pieces that share its range, after the introduction.
    assert [piece.ordinal for piece in shared][:2] == [1, 2]

    position = RangeRef("rev-3", pieces[1].ranges[0][0] + 1)

    assert await store.passages_for_ranges([position], ALICE) == {position: passage_id("rev-3", shared[0].ordinal)}


@pytest.mark.parametrize("same_time", [True, False])
async def test_bm25_breaks_ties_by_original_instant_then_id_before_limit(db, store, same_time) -> None:
    revisions = sorted(("tie-a", "tie-b", "tie-c"), key=lambda rev: passage_id(rev, 0))
    missing, earlier, later = revisions
    for rev, stamp in [
        (missing, None),
        (earlier, "2026-01-02T00:00:00.000001+08:00"),
        (later, "2026-01-01T16:00:00.000001Z" if same_time else "2026-01-01T16:00:00.000002Z"),
    ]:
        await db.record_source_projection(page_projection(
            rev, rev, "# Guide\n\nMarigold deployment.\n", unit=rev, observed_at=stamp,
        ))
    order = [earlier, later, missing] if same_time else [later, earlier, missing]
    expected = [passage_id(rev, 0) for rev in order]
    for limit in (1, 3):
        assert await _search(store, "marigold", ALICE, limit=limit) == expected[:limit]
