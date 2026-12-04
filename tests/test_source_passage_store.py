"""Source Passages in storage: written where a revision becomes current, and kept in step with their Source."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from memforge.source_access_transition import SourceAccessTransitionService
from memforge.source_adapters.contracts import MARKDOWN_STRUCTURAL_PROFILE
from memforge.source_projection import (
    ProjectionCoverage,
    SourceObservation,
    SourceObservationRevision,
    SourceProjection,
    SourceUnit,
    SourceUnitRevision,
    UnitTitle,
)
from memforge.source_structure.source_passages import PASSAGE_COMPILER_VERSION, compile_source_passages, passage_id
from memforge.storage import passages as passage_rows
from memforge.storage.database import MIGRATIONS, Database
from memforge.storage.passages import StalePassageRun

GUIDE = "# Payroll\n\nPayroll runs monthly.\n\n## Approvals\n\nA7 needs two approvers.\n"
REVISED = "# Payroll\n\nPayroll runs every two weeks.\n"


class NoVectors:
    async def reindex_memory_access(self, memory_id: str) -> None:
        raise AssertionError("no Memory is involved")


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "passages.db"))
    await database.connect()
    await database.upsert_source(
        "src-1", "notion", "Handbook", "{}", "workspace", "alice",
        created_by_user_id="alice", project_binding={"mode": "fixed", "project_key": "PAYR"},
    )
    yield database
    await database.close()


def _projection(
    run_id: str, revision_id: str | None, content: str = GUIDE, *, title: str = "Payroll guide",
    unit: str = "unit-1",
) -> SourceProjection:
    """One Notion page whose body is ``content``; with no revision the page holds no body."""

    observation = SourceObservation(
        id=f"obs-{unit}", source_id="src-1", source_unit_id=unit, observation_type="page_body",
        provider_key=f"{unit}:body", locator={},
    )
    revisions = () if revision_id is None else (SourceObservationRevision(
        id=revision_id, observation_id=observation.id, semantic_hash=revision_id, content=content,
        observed_at="2026-07-01T00:00:00Z", evidence_profile=MARKDOWN_STRUCTURAL_PROFILE,
    ),)
    return SourceProjection(
        run_id=run_id, source_id="src-1", source_type="notion", scope={},
        coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
        observations=(observation,) if revisions else (),
        observation_revisions=revisions,
        source_units=(SourceUnit(id=unit, source_id="src-1", unit_type="notion_page", provider_key=unit),),
        source_unit_revisions=(SourceUnitRevision(
            id=f"unitrev-{run_id}", source_unit_id=unit, semantic_hash=f"unit-{revision_id}",
            observation_revision_ids=tuple(revision.id for revision in revisions),
        ),),
        relations=(), deltas=(), checkpoint={},
        unit_title=UnitTitle("Notion page", (("Title", title),)),
    )


async def _rows(db: Database, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    async with db.db.execute(sql, params) as cursor:
        return [tuple(row) for row in await cursor.fetchall()]


async def _passages(db: Database) -> list[tuple[object, ...]]:
    return await _rows(db, """SELECT id, observation_revision_id, ordinal, heading_path_json, body, document_time,
                                     visibility, owner_user_id, project_key
                                FROM source_passages ORDER BY observation_revision_id, ordinal""")


async def _outbox(db: Database) -> dict[str, str]:
    return dict(await _rows(db, "SELECT passage_id, status FROM passage_vector_outbox"))


async def _marker(db: Database, revision_id: str) -> object:
    rows = await _rows(db, "SELECT passage_compiler_version FROM source_observation_revisions WHERE id = ?",
                       (revision_id,))
    return rows[0][0]


async def _complete_outbox(db: Database) -> None:
    await db.db.execute("UPDATE passage_vector_outbox SET status = 'completed'")
    await db.db.commit()


async def test_a_revision_made_current_stores_its_compiled_passages(db: Database) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))

    compiled = compile_source_passages(_projection("run-1", "rev-1").observation_revisions[0])
    ids = [passage_id("rev-1", passage.ordinal) for passage in compiled]
    assert await _passages(db) == [
        (ids[0], "rev-1", 0, '["Payroll"]', "Payroll runs monthly.", "2026-07-01T00:00:00Z",
         "workspace", None, "PAYR"),
        (ids[1], "rev-1", 1, '["Payroll", "Approvals"]', "A7 needs two approvers.", "2026-07-01T00:00:00Z",
         "workspace", None, "PAYR"),
    ]
    assert await _rows(db, "SELECT passage_id, range_start, range_end FROM source_passage_ranges ORDER BY passage_id") \
        == sorted((ids[p.ordinal], *p.ranges[0]) for p in compiled)
    assert await _rows(db, "SELECT passage_id, title, heading_path, body FROM source_passages_fts ORDER BY body") == [
        (ids[1], "Notion page\nTitle: Payroll guide", "Payroll > Approvals", "A7 needs two approvers."),
        (ids[0], "Notion page\nTitle: Payroll guide", "Payroll", "Payroll runs monthly."),
    ]
    assert await _outbox(db) == {ids[0]: "pending", ids[1]: "pending"}
    assert await _marker(db, "rev-1") == PASSAGE_COMPILER_VERSION


async def test_recording_an_unchanged_revision_again_leaves_its_passages(db: Database) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))
    before = await _passages(db)
    await _complete_outbox(db)

    await db.record_source_projection(_projection("run-2", "rev-1"))

    assert await _passages(db) == before
    assert set((await _outbox(db)).values()) == {"completed"}


async def test_a_new_revision_replaces_the_passages_of_its_observation(db: Database) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))
    old_ids = [row[0] for row in await _passages(db)]
    await _complete_outbox(db)

    await db.record_source_projection(_projection("run-2", "rev-2", REVISED))

    new_ids = [passage_id("rev-2", 0)]
    assert [(row[0], row[4]) for row in await _passages(db)] == [(new_ids[0], "Payroll runs every two weeks.")]
    assert await _rows(db, "SELECT DISTINCT passage_id FROM source_passage_ranges") == [(new_ids[0],)]
    assert await _rows(db, "SELECT passage_id FROM source_passages_fts") == [(new_ids[0],)]
    assert await _outbox(db) == {**{old: "pending" for old in old_ids}, new_ids[0]: "pending"}
    assert (await _marker(db, "rev-1"), await _marker(db, "rev-2")) == (None, PASSAGE_COMPILER_VERSION)


async def test_a_revision_that_becomes_current_again_is_compiled_again(db: Database) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))
    await db.record_source_projection(_projection("run-2", "rev-2", REVISED))

    await db.record_source_projection(_projection("run-3", "rev-1"))

    assert {row[1] for row in await _passages(db)} == {"rev-1"}
    assert len(await _passages(db)) == 2


async def test_an_observation_without_a_current_revision_has_no_passages(db: Database) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))
    await _complete_outbox(db)

    await db.record_source_projection(_projection("run-2", None))

    assert await _passages(db) == []
    assert await _rows(db, "SELECT * FROM source_passage_ranges") == []
    assert await _rows(db, "SELECT * FROM source_passages_fts") == []
    assert set((await _outbox(db)).values()) == {"pending"}
    assert await _marker(db, "rev-1") is None


async def test_a_new_unit_title_reindexes_the_units_passages(db: Database) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))
    await _complete_outbox(db)

    await db.record_source_projection(_projection("run-2", "rev-1", title="Payroll handbook"))

    assert {row[0] for row in await _rows(db, "SELECT title FROM source_passages_fts")} == {
        "Notion page\nTitle: Payroll handbook",
    }
    assert set((await _outbox(db)).values()) == {"pending"}


async def test_retiring_a_source_deletes_its_passages(db: Database) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))
    ids = [row[0] for row in await _passages(db)]
    await _complete_outbox(db)

    await db.delete_source_cascade("src-1")

    assert await _passages(db) == []
    assert await _rows(db, "SELECT * FROM source_passages_fts") == []
    assert await _outbox(db) == {identifier: "pending" for identifier in ids}
    assert await _marker(db, "rev-1") is None
    assert (await db.compile_stale_passages()).compiled_revisions == 0


async def test_an_access_transition_gives_passages_the_sources_new_access(db: Database) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))
    await _complete_outbox(db)
    service = SourceAccessTransitionService(db=db, memory_store=NoVectors())

    transition = await service.start(
        source_id="src-1", actor_user_id="alice", target_policy="private", idempotency_key="private-once",
    )
    await service.run(transition["operation_id"])

    assert {(row[6], row[7]) for row in await _passages(db)} == {("private", "alice")}
    assert set((await _outbox(db)).values()) == {"pending"}


async def test_deleting_a_project_files_its_passages_as_unsorted(db: Database) -> None:
    project = await db.create_project(key="PAYR", name="Payroll")
    await db.record_source_projection(_projection("run-1", "rev-1"))
    await _complete_outbox(db)

    await db.commit_project_deletion(project.id, [])

    assert {row[8] for row in await _passages(db)} == {"UNSORTED"}
    assert set((await _outbox(db)).values()) == {"pending"}


async def test_stale_passages_are_compiled_in_the_background(db: Database) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))
    stored = await _passages(db)
    await db.db.execute("DELETE FROM source_passages_fts")
    await db.db.execute("DELETE FROM source_passages")
    await db.db.execute("UPDATE source_observation_revisions SET passage_compiler_version = NULL")
    await db.db.commit()

    run = await db.compile_stale_passages(limit=1)

    assert (run.compiled_revisions, run.last_unit_id) == (1, "unit-1")
    assert await _passages(db) == stored
    assert await db.compile_stale_passages(after_unit_id="unit-1") == StalePassageRun(0, None)
    assert (await db.compile_stale_passages()).compiled_revisions == 0


async def test_a_unit_that_fails_to_compile_holds_up_no_other(db: Database, monkeypatch) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))
    await db.record_source_projection(_projection("run-2", "rev-2", unit="unit-2"))
    await db.db.execute("DELETE FROM source_passages_fts")
    await db.db.execute("DELETE FROM source_passages")
    await db.db.execute("UPDATE source_observation_revisions SET passage_compiler_version = NULL")
    await db.db.commit()

    def compile_or_fail(revision):
        if revision.id == "rev-1":
            raise ValueError("this revision cannot be compiled")
        return compile_source_passages(revision)

    monkeypatch.setattr(passage_rows, "compile_source_passages", compile_or_fail)
    first = await db.compile_stale_passages(limit=1)
    second = await db.compile_stale_passages(after_unit_id=first.last_unit_id, limit=1)

    assert (first.compiled_revisions, first.last_unit_id) == (0, "unit-1")
    assert second.compiled_revisions == 1
    assert {row[1] for row in await _passages(db)} == {"rev-2"}
    assert (await _marker(db, "rev-1"), await _marker(db, "rev-2")) == (None, PASSAGE_COMPILER_VERSION)


async def test_an_older_compiler_versions_passages_are_compiled_again(db: Database) -> None:
    await db.record_source_projection(_projection("run-1", "rev-1"))
    await db.db.execute("UPDATE source_observation_revisions SET passage_compiler_version = ?",
                        (PASSAGE_COMPILER_VERSION - 1,))
    await db.db.commit()
    await _complete_outbox(db)

    assert (await db.compile_stale_passages()).compiled_revisions == 1

    assert await _marker(db, "rev-1") == PASSAGE_COMPILER_VERSION
    assert len(await _passages(db)) == 2
    assert set((await _outbox(db)).values()) == {"pending"}


async def test_upgrading_to_source_passages_compiles_them_in_the_background(tmp_path) -> None:
    path = tmp_path / "upgrade.db"
    database = Database(str(path))
    await database.connect()
    await database.upsert_source("src-1", "notion", "Handbook", "{}", "workspace", "alice",
                                 created_by_user_id="alice")
    await database.record_source_projection(_projection("run-1", "rev-1", title="Old name"))
    await database.record_source_projection(_projection("run-2", "rev-1", title="New name"))
    await database.close()
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(
            """DELETE FROM schema_migrations WHERE version >= 136;
               DROP TABLE source_passages_fts;
               DROP TABLE source_passage_ranges;
               DROP TABLE source_passages;
               DROP TABLE passage_vector_outbox;
               ALTER TABLE source_units DROP COLUMN title_json;
               ALTER TABLE source_observation_revisions DROP COLUMN passage_compiler_version;"""
        )
        connection.commit()

    upgraded = Database(str(path))
    await upgraded.connect()
    try:
        rows = await _rows(upgraded, "SELECT title_json FROM source_units WHERE id = 'unit-1'")
        assert json.loads(str(rows[0][0])) == {"kind": "Notion page", "fields": [["Title", "New name"]]}
        assert await _passages(upgraded) == []

        assert (await upgraded.compile_stale_passages()).compiled_revisions == 1

        assert [row[4] for row in await _passages(upgraded)] == ["Payroll runs monthly.", "A7 needs two approvers."]
        assert {row[0] for row in await _rows(upgraded, "SELECT title FROM source_passages_fts")} == {
            "Notion page\nTitle: New name",
        }
        assert max(version for version, _description, _statements in MIGRATIONS) == 136
    finally:
        await upgraded.close()
