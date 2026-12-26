"""An installation upgraded past Memory gets its Memories exported and their tables removed (OSS ADR 0062).

The upgrade test of the Memory module move: a database of the cut that holds
Memories opens after a recovery point, writes them to an export folder beside
the database, drops the Memory tables and searches passages. The export of
the fixture database below matches the files stored in
``tests/fixtures/memory_export``; a change to the export format changes
those files and the format's version together. The Memory tables are created
from ``tests/fixtures/memory_tables_of_the_cut.sql``, the Memory part of a
database at core schema 138.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apive.config import AppConfig
from apive.storage.memory_export import (
    EXPORT_SCHEMA,
    HAND_MADE_DIR,
    MEMORIES_FILE,
    MemoryExportError,
    export_memories,
)
from apive.models import DocumentRecord
from apive.storage.database import Database

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
EXPECTED = FIXTURES / "memory_export"
MEMORY_TABLES = (FIXTURES / "memory_tables_of_the_cut.sql").read_text(encoding="utf-8")
WHEN = datetime(2026, 11, 2, 9, 30, tzinfo=timezone.utc)


def _document(doc_id: str, source: str, title: str, *, client: str | None = None) -> DocumentRecord:
    return DocumentRecord(
        doc_id=doc_id,
        source=source,
        source_url=f"https://wiki.example.test/{doc_id}",
        title=title,
        space_or_project="KES",
        author="dev",
        last_modified=WHEN,
        labels=[],
        version="1",
        content_hash=hashlib.sha256(doc_id.encode()).hexdigest(),
        token_count=10,
        last_synced=WHEN,
        client=client,
    )


async def _seed(path: Path) -> None:
    """A database the cut left: Memories from a Source with Evidence, an agent's note and its correction, a Relation and a Review."""

    db = Database(str(path))
    await db.connect()
    try:
        await db.db.executescript(MEMORY_TABLES)
        await db.upsert_source("src-wiki", "confluence", "Wiki", "{}", access_policy="workspace", owner_user_id="dev")
        await db.upsert_document(_document("wiki-1", "src-wiki", "Release process"))
        await db.upsert_document(_document("user-memory-mem-c", "user_memory", "User memory mem-c", client="codex"))
        await db.upsert_document(_document("correction-mem-d", "user_correction", "Correction mem-d"))
        statements = [
            (
                """INSERT INTO memories (id, memory_type, content, content_hash, visibility, owner_user_id, project_key,
                                         status, superseded_by, superseded_at, replacement_kind, replacement_reason,
                                         created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                # mem-a names mem-b as its replacement, so mem-b goes in first.
                [
                    (
                        "mem-b",
                        "fact",
                        "Releases ship on Wednesdays.",
                        "hash-b",
                        "workspace",
                        None,
                        "KES",
                        "active",
                        None,
                        None,
                        None,
                        None,
                        "2026-11-03T10:00:00+00:00",
                        "2026-11-03T10:00:00+00:00",
                    ),
                    (
                        "mem-a",
                        "fact",
                        "Releases ship on Tuesdays.",
                        "hash-a",
                        "workspace",
                        None,
                        "KES",
                        "superseded",
                        "mem-b",
                        "2026-11-03T10:00:00+00:00",
                        "revision",
                        "The release day moved.",
                        "2026-11-01T08:00:00+00:00",
                        "2026-11-03T10:00:00+00:00",
                    ),
                    (
                        "mem-d",
                        "convention",
                        "Name branches after the ticket key in lower case.",
                        "hash-d",
                        "private",
                        "dev",
                        "UNSORTED",
                        "active",
                        None,
                        None,
                        None,
                        None,
                        "2026-11-05T08:00:00+00:00",
                        "2026-11-05T08:00:00+00:00",
                    ),
                    (
                        "mem-c",
                        "convention",
                        "Name branches after the ticket key.",
                        "hash-c",
                        "private",
                        "dev",
                        "UNSORTED",
                        "superseded",
                        "mem-d",
                        "2026-11-05T08:00:00+00:00",
                        "revision",
                        "Branch names are lower case.",
                        "2026-11-04T12:00:00+00:00",
                        "2026-11-05T08:00:00+00:00",
                    ),
                ],
            ),
            (
                """INSERT INTO memory_sources (memory_id, doc_id, source_id, source_type, excerpt, support_kind,
                                               added_at, source_updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        "mem-a",
                        "wiki-1",
                        "src-wiki",
                        "confluence",
                        "We release on Tuesdays.",
                        "extracted",
                        "2026-11-01T08:00:00+00:00",
                        "2026-11-01T07:00:00+00:00",
                    ),
                    (
                        "mem-b",
                        "wiki-1",
                        "src-wiki",
                        "confluence",
                        "We release on Wednesdays.",
                        "extracted",
                        "2026-11-03T10:00:00+00:00",
                        "2026-11-03T09:00:00+00:00",
                    ),
                    (
                        "mem-c",
                        "user-memory-mem-c",
                        "user_memory",
                        "user_memory",
                        "Agreed in the team chat on 4 November.",
                        "extracted",
                        "2026-11-04T12:00:00+00:00",
                        "2026-11-04T12:00:00+00:00",
                    ),
                    (
                        "mem-d",
                        "correction-mem-d",
                        "user_correction",
                        "user_correction",
                        "The release manager asked for lower case.",
                        "extracted",
                        "2026-11-05T08:00:00+00:00",
                        "2026-11-05T08:00:00+00:00",
                    ),
                ],
            ),
            (
                """INSERT INTO source_units (id, source_id, unit_type, provider_key, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [("unit-wiki-1", "src-wiki", "document", "wiki-1", "2026-11-03T09:00:00+00:00")],
            ),
            (
                """INSERT INTO source_observations (id, source_id, source_unit_id, observation_type, provider_key,
                                                    updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [("obs-body", "src-wiki", "unit-wiki-1", "body", "body", "2026-11-03T09:00:00+00:00")],
            ),
            (
                """INSERT INTO source_observation_revisions (id, observation_id, semantic_hash, content, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    ("rev-body-1", "obs-body", "sem-1", "We release on Tuesdays.", "2026-11-01T07:00:00+00:00"),
                    ("rev-body-2", "obs-body", "sem-2", "We release on Wednesdays.", "2026-11-03T09:00:00+00:00"),
                ],
            ),
            (
                """INSERT INTO evidence_units (id, source_id, doc_id, doc_revision_id, source_type, observed_at,
                                               content, excerpt, evidence_provenance, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        "eu-1",
                        "src-wiki",
                        "wiki-1",
                        "rev-body-1",
                        "confluence",
                        "2026-11-01T07:00:00+00:00",
                        "We release on Tuesdays.",
                        "We release on Tuesdays.",
                        "projection",
                        "2026-11-01T08:00:00+00:00",
                        "2026-11-01T08:00:00+00:00",
                    ),
                    (
                        "eu-2",
                        "src-wiki",
                        "wiki-1",
                        "rev-body-2",
                        "confluence",
                        "2026-11-03T09:00:00+00:00",
                        "We release on Wednesdays.",
                        "We release on Wednesdays.",
                        "projection",
                        "2026-11-03T10:00:00+00:00",
                        "2026-11-03T10:00:00+00:00",
                    ),
                ],
            ),
            (
                """INSERT INTO evidence_references (id, evidence_unit_id, role, anchor_kind, observation_id,
                                                    observation_revision_id, range_start, range_end, excerpt,
                                                    display_text, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        "ref-1",
                        "eu-1",
                        "primary",
                        "text_range",
                        "obs-body",
                        "rev-body-1",
                        0,
                        23,
                        "We release on Tuesdays.",
                        None,
                        "2026-11-01T08:00:00+00:00",
                    ),
                    (
                        "ref-2",
                        "eu-2",
                        "primary",
                        "text_range",
                        "obs-body",
                        "rev-body-2",
                        0,
                        25,
                        "We release on Wednesdays.",
                        "We release on Wednesdays.",
                        "2026-11-03T10:00:00+00:00",
                    ),
                    (
                        "ref-ctx",
                        None,
                        "context",
                        "text_range",
                        "obs-body",
                        "rev-body-2",
                        0,
                        7,
                        "We release",
                        None,
                        "2026-11-03T10:00:00+00:00",
                    ),
                ],
            ),
            (
                """INSERT INTO evidence_context_associations (id, evidence_unit_id, evidence_reference_id, active,
                                                             created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [("ctx-1", "eu-2", "ref-ctx", 1, "2026-11-03T10:00:00+00:00", "2026-11-03T10:00:00+00:00")],
            ),
            (
                """INSERT INTO memory_unit_support_assertions (id, memory_id, evidence_unit_id, source_id,
                                                               access_context_hash, active, created_at, removed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        "sup-a",
                        "mem-a",
                        "eu-1",
                        "src-wiki",
                        "ctx",
                        0,
                        "2026-11-01T08:00:00+00:00",
                        "2026-11-03T10:00:00+00:00",
                    ),
                    ("sup-b", "mem-b", "eu-2", "src-wiki", "ctx", 1, "2026-11-03T10:00:00+00:00", None),
                ],
            ),
            (
                """INSERT INTO cross_document_relations (memory_low_id, memory_high_id, label, low_content_hash,
                                                         high_content_hash, low_evidence_time, high_evidence_time,
                                                         decided_by, decided_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        "mem-a",
                        "mem-b",
                        "updates",
                        "hash-a",
                        "hash-b",
                        "2026-11-01T07:00:00+00:00",
                        "2026-11-03T09:00:00+00:00",
                        "classifier",
                        "2026-11-03T10:05:00+00:00",
                    )
                ],
            ),
            (
                """INSERT INTO memory_reviews (id, kind, status, incumbent_memory_id, challenger_memory_id, reason,
                                               review_note, reviewer, replacement_kind, created_at, resolved_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        "rev-1",
                        "supersession",
                        "approved",
                        "mem-a",
                        "mem-b",
                        "The page changed the release day.",
                        "Confirmed with the release manager.",
                        "dev",
                        "revision",
                        "2026-11-03T09:30:00+00:00",
                        "2026-11-03T10:00:00+00:00",
                    )
                ],
            ),
        ]
        for sql, rows in statements:
            await db.db.executemany(sql, rows)
        await db.db.commit()
    finally:
        await db.close()


@pytest.fixture
def upgraded(tmp_path) -> Path:
    path = tmp_path / "db" / "apive.db"
    path.parent.mkdir()
    asyncio.run(_seed(path))
    return path


def _files(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_the_export_of_the_fixture_database_matches_the_stored_files(upgraded, tmp_path) -> None:
    out = tmp_path / "export"
    result = export_memories(upgraded, out)

    assert (result.memories, result.hand_made) == (4, 1)
    exported = _files(out)
    # The replaced note mem-c is left out of hand-made/; the correction that replaced it is written.
    assert set(exported) == {MEMORIES_FILE, f"{HAND_MADE_DIR}/mem-d.md"}
    assert exported == _files(EXPECTED)
    assert all(f'"schema": "{EXPORT_SCHEMA}"' in line for line in exported[MEMORIES_FILE].splitlines())


def test_the_export_never_writes_the_database_and_a_second_run_writes_the_same_files(upgraded, tmp_path) -> None:
    before = upgraded.read_bytes()
    first = _files(export_memories(upgraded, tmp_path / "first").out_dir)
    second = _files(export_memories(upgraded, tmp_path / "first").out_dir)

    assert first == second
    assert upgraded.read_bytes() == before
    assert not list(upgraded.parent.glob("*-wal")) or upgraded.with_name("apive.db-wal").stat().st_size == 0


def test_a_database_this_release_has_not_upgraded_is_refused(upgraded, tmp_path) -> None:
    with sqlite3.connect(upgraded) as connection:
        connection.execute("DELETE FROM schema_migrations WHERE version >= 138")

    with pytest.raises(MemoryExportError, match="Open it once with an Apive 0.4 release"):
        export_memories(upgraded, tmp_path / "out")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("content", [b"not a database", b""], ids=["not_sqlite", "empty"])
def test_a_file_that_is_not_an_apive_database_is_refused(tmp_path, content) -> None:
    path = tmp_path / "apive.db"
    path.write_bytes(content)

    with pytest.raises(MemoryExportError):
        export_memories(path, tmp_path / "out")


def test_a_database_a_newer_release_wrote_is_refused(upgraded, tmp_path) -> None:
    import sqlite3

    with sqlite3.connect(upgraded) as connection:
        connection.execute(
            "INSERT INTO schema_migrations (version, description, applied_at)"
            " SELECT MAX(version) + 1, 'newer', '2027-01-01T00:00:00+00:00' FROM schema_migrations"
        )

    with pytest.raises(MemoryExportError, match="newer release"):
        export_memories(upgraded, tmp_path / "out")


def test_an_upgraded_database_exports_its_memories_drops_their_tables_and_searches_passages(upgraded, tmp_path) -> None:
    import sqlite3

    from apive.server.admin_api import create_admin_app
    from apive.storage.recovery_points import RecoveryPoints

    config = AppConfig(base_dir=tmp_path / "apive")
    config.storage.db_path = str(upgraded)
    config.sync.worker_enabled = False
    config.sync.scheduler_enabled = False

    with TestClient(create_admin_app(config=config)) as client:
        searched = client.post("/api/v1/memories/search", json={"query": "release day", "top_k": 5})
        memory_route = client.get("/api/v1/memories/mem-b")

    assert searched.status_code == 200, searched.text
    assert all(row["kind"] == "passage" for row in searched.json()["results"])
    assert memory_route.status_code == 404
    with sqlite3.connect(upgraded) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name LIKE 'memor%'").fetchall() == []
    [folder] = (upgraded.parent / "memory-export").iterdir()
    assert _files(folder) == _files(EXPECTED)
    [point] = RecoveryPoints.for_config(config).list()
    [receipt_path] = (config.base_dir / "receipts").glob("*.json")
    receipt = json.loads(receipt_path.read_text())
    assert receipt["operations"] == ["remove_dormant_memory_tables"]
    assert receipt["status"] == "succeeded"
    assert receipt["memory_export_dir"] == str(folder.resolve())
    assert receipt["backup_point_id"] == point.id
    manifest = json.loads((config.base_dir / "manifest.json").read_text())
    assert manifest["last_migration_receipt"] == receipt["receipt_id"]
    assert receipt["manifest_sha256_after"] == manifest["sha256"]
    with sqlite3.connect(point.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM memories").fetchone() == (4,)


def test_a_second_start_finds_no_memory_tables_and_exports_nothing(upgraded, tmp_path) -> None:
    async def open_twice() -> None:
        for _ in range(2):
            database = Database(str(upgraded))
            await database.connect()
            await database.close()

    asyncio.run(open_twice())

    assert len(list((upgraded.parent / "memory-export").iterdir())) == 1


def test_memory_tables_a_memory_module_owns_are_left_alone(upgraded, tmp_path) -> None:
    import sqlite3

    with sqlite3.connect(upgraded) as connection:
        connection.execute(
            "INSERT INTO schema_migrations (module, version, description, applied_at) "
            "VALUES ('memory', 1, 'adopted by a Memory module', '2026-12-07T00:00:00+00:00')"
        )

    async def open_core() -> None:
        database = Database(str(upgraded))
        await database.connect()
        await database.close()

    asyncio.run(open_core())

    with sqlite3.connect(upgraded) as connection:
        assert connection.execute("SELECT COUNT(*) FROM memories").fetchone()[0] > 0
    assert not (upgraded.parent / "memory-export").exists()


@pytest.mark.parametrize("recorded", [137, None])
def test_a_database_below_the_cut_is_refused_unchanged_and_names_the_upgrade_stop(tmp_path, recorded) -> None:
    from apive.storage.database import CUT_SCHEMA_VERSION, SchemaBelowUpgradeStop

    path = tmp_path / "apive.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE sources (id TEXT PRIMARY KEY)")
        if recorded is not None:
            connection.execute(
                "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, description TEXT NOT NULL, "
                "applied_at TEXT NOT NULL)"
            )
            connection.execute("INSERT INTO schema_migrations VALUES (?, 'before the cut', '2026-12-01')", (recorded,))
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    async def open_core() -> None:
        db = Database(str(path))
        await db.connect()

    with pytest.raises(
        SchemaBelowUpgradeStop, match=rf"schema {recorded or 0}\b.*0\.4\.0b3.*schema {CUT_SCHEMA_VERSION}"
    ):
        asyncio.run(open_core())
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
