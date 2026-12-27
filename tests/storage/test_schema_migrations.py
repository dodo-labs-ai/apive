"""The migration runner, the core's schema module on SQLite and the retired list (OSS ADR 0063)."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from apive.storage.database import CORE
from apive.storage.recovery_points import installed_release
from apive.storage.schema import retired as retired_objects
from apive.storage.schema.__main__ import write_files
from apive.storage.schema.lock import read_lock, read_sums, sums
from apive.storage.schema.retired import Retired
from apive.storage.schema.runner import (
    CONTRACT,
    Baseline,
    Export,
    Migration,
    MigrationFailed,
    SchemaBehindRelease,
    SchemaBelowUpgradeStop,
    SchemaMismatch,
    SchemaModule,
    SchemaNewerThanRelease,
    check_heads,
    prepare,
)
from apive.storage.schema.sqlite import SqliteDialect, catalog

# Each test applies migrations, which are verified against the lock file of a release.
pytestmark = pytest.mark.usefixtures("database_as_released")

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def _prepare(path: Path, modules) -> list[tuple[str, int]]:
    with closing(_connect(path)) as connection:
        return prepare(SqliteDialect(connection), modules, release="test")


def _applied(path: Path) -> dict[str, set[int]]:
    with closing(_connect(path)) as connection:
        return SqliteDialect(connection).applied()


def _module(directory: Path, *migrations: Migration, adopts: bool = False, adoptable=None, **fields) -> SchemaModule:
    """A module with one table, its files written for the migrations it has now."""
    directory.mkdir(exist_ok=True)
    module = SchemaModule(
        name="notes",
        baseline=Baseline(
            1,
            "Notes",
            ["CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT NOT NULL)"],
            below="Run the notes release 1 first.",
            adopts=adopts,
            adoptable=adoptable,
        ),
        migrations=migrations,
        directory=directory,
        **fields,
    )
    assert write_files([CORE, module]) == []
    return module


ADD_TAGS = Migration(2, "Add tags", ["ALTER TABLE notes ADD COLUMN tags TEXT"], requires_core=CORE.head)


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------


def test_a_new_database_gets_each_baseline_and_migration_the_core_first(tmp_path) -> None:
    module = _module(tmp_path, ADD_TAGS)

    applied = _prepare(tmp_path / "db", [CORE, module])

    assert applied == [
        ("core", 138),
        ("core", 139),
        ("core", 140),
        ("core", 141),
        ("core", 142),
        ("core", 143),
        ("notes", 1),
        ("notes", 2),
    ]
    assert _applied(tmp_path / "db") == {"core": {138, 139, 140, 141, 142, 143}, "notes": {1, 2}}
    with closing(_connect(tmp_path / "db")) as connection:
        recorded = connection.execute("SELECT DISTINCT applied_by FROM schema_migrations WHERE module = 'notes'")
        assert recorded.fetchall() == [("test",)]
    check_heads(_applied(tmp_path / "db"), [CORE, module])
    assert _prepare(tmp_path / "db", [CORE, module]) == []


def test_opening_refuses_a_database_behind_or_ahead_of_the_release(tmp_path) -> None:
    earlier = _module(tmp_path / "earlier", ADD_TAGS)
    later = _module(tmp_path / "later", ADD_TAGS, Migration(3, "Index", ["CREATE INDEX idx_notes_body ON notes(body)"]))
    _prepare(tmp_path / "db", [CORE, earlier])

    with pytest.raises(SchemaBehindRelease, match="notes 3"):
        check_heads(_applied(tmp_path / "db"), [CORE, later])

    _prepare(tmp_path / "db", [CORE, later])
    with pytest.raises(SchemaNewerThanRelease, match="notes migration 3"):
        check_heads(_applied(tmp_path / "db"), [CORE, earlier])
    with pytest.raises(SchemaNewerThanRelease):
        _prepare(tmp_path / "db", [CORE, earlier])
    # A core without the module reads only its own entries.
    check_heads(_applied(tmp_path / "db"), [CORE])


def test_a_migration_the_release_does_not_know_is_refused_even_below_its_head(tmp_path) -> None:
    module = _module(tmp_path, ADD_TAGS)
    _prepare(tmp_path / "db", [CORE])
    with closing(_connect(tmp_path / "db")) as connection:
        connection.execute(
            "INSERT INTO schema_migrations (module, version, description, applied_at) VALUES "
            "('notes', 1, 'Notes', 'then'), ('notes', 2, 'Another branch', 'then')"
        )
    gapped = replace(module, migrations=(replace(ADD_TAGS, version=3),))

    with pytest.raises(SchemaNewerThanRelease, match="notes migration 2, which this release does not know"):
        _prepare(tmp_path / "db", [CORE, gapped])


def test_a_failed_baseline_is_rolled_back_and_says_so(tmp_path) -> None:
    module = _module(tmp_path)
    broken = replace(
        module, baseline=replace(module.baseline, steps=[*module.baseline.steps, "CREATE TABLE notes (x)"])
    )

    with pytest.raises(MigrationFailed, match="notes baseline 1 failed and was rolled back"):
        _prepare(tmp_path / "db", [CORE, broken])
    assert "notes" not in _applied(tmp_path / "db")


def test_a_module_migration_needs_the_core_version_it_names(tmp_path) -> None:
    module = _module(tmp_path, replace(ADD_TAGS, requires_core=CORE.head + 1))

    with pytest.raises(MigrationFailed, match=f"needs core migration {CORE.head + 1}"):
        _prepare(tmp_path / "db", [CORE, module])
    assert _applied(tmp_path / "db")["notes"] == {1}


def test_a_failed_migration_leaves_the_module_where_it_was(tmp_path) -> None:
    def fail(connection) -> None:
        raise RuntimeError("the data fix failed")

    module = _module(tmp_path, ADD_TAGS)
    module = replace(module, migrations=(replace(ADD_TAGS, steps=[*ADD_TAGS.steps, fail]),))

    with pytest.raises(MigrationFailed, match="notes migration 2 .*stays at notes schema 1.*the data fix failed"):
        _prepare(tmp_path / "db", [CORE, module])
    with closing(_connect(tmp_path / "db")) as connection:
        assert "tags" not in {row[1] for row in connection.execute("PRAGMA table_info(notes)")}
    assert _applied(tmp_path / "db")["notes"] == {1}


def test_a_migration_that_does_not_produce_the_lock_file_rolls_back(tmp_path) -> None:
    module = _module(tmp_path, ADD_TAGS)
    drifted = replace(module, migrations=(replace(ADD_TAGS, steps=["ALTER TABLE notes ADD COLUMN labels TEXT"]),))

    with pytest.raises(SchemaMismatch, match="notes columns: missing .*tags.*unexpected .*labels"):
        _prepare(tmp_path / "db", [CORE, drifted])
    assert _applied(tmp_path / "db")["notes"] == {1}


def test_a_database_below_the_baseline_is_refused_unchanged(tmp_path) -> None:
    module = _module(tmp_path)
    _prepare(tmp_path / "db", [CORE])
    with closing(_connect(tmp_path / "db")) as connection:
        connection.execute("CREATE TABLE notes (id TEXT PRIMARY KEY)")
    before = (tmp_path / "db").read_bytes()

    with pytest.raises(SchemaBelowUpgradeStop, match="holds notes tables .*Run the notes release 1 first"):
        _prepare(tmp_path / "db", [CORE, module])
    assert (tmp_path / "db").read_bytes() == before

    with closing(_connect(tmp_path / "db")) as connection:
        connection.execute(
            "INSERT INTO schema_migrations (module, version, description, applied_at) VALUES ('notes', 0, 'old', 'now')"
        )
    with pytest.raises(SchemaBelowUpgradeStop, match="notes schema 0, below the baseline 1"):
        _prepare(tmp_path / "db", [CORE, module])


def test_adoption_records_the_baseline_only_for_tables_that_match_it(tmp_path) -> None:
    refusals: list[str] = []
    module = _module(tmp_path, ADD_TAGS, adopts=True, adoptable=lambda connection: list(refusals))
    _prepare(tmp_path / "db", [CORE])
    with closing(_connect(tmp_path / "db")) as connection:
        connection.execute("CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT)")

    with pytest.raises(SchemaMismatch, match="cannot adopt them; nothing was changed: notes columns"):
        _prepare(tmp_path / "db", [CORE, module])
    assert "notes" not in _applied(tmp_path / "db")

    with closing(_connect(tmp_path / "db")) as connection:
        connection.execute("DROP TABLE notes")
        connection.execute("CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        connection.execute("INSERT INTO notes VALUES ('n-1', 'kept')")
    refusals.append("its notes come from another release")
    with pytest.raises(SchemaMismatch, match="another release"):
        _prepare(tmp_path / "db", [CORE, module])

    refusals.clear()
    assert _prepare(tmp_path / "db", [CORE, module]) == [("notes", 1), ("notes", 2)]
    with closing(_connect(tmp_path / "db")) as connection:
        assert connection.execute("SELECT id, body, tags FROM notes").fetchall() == [("n-1", "kept", None)]


def test_two_processes_preparing_at_once_apply_each_migration_once(tmp_path) -> None:
    module = _module(tmp_path, ADD_TAGS)
    results: list[list[tuple[str, int]]] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            results.append(_prepare(tmp_path / "db", [CORE, module]))
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert sorted(step for result in results for step in result) == [
        ("core", 138),
        ("core", 139),
        ("core", 140),
        ("core", 141),
        ("core", 142),
        ("core", 143),
        ("notes", 1),
        ("notes", 2),
    ]


# ---------------------------------------------------------------------------
# The core's schema module
# ---------------------------------------------------------------------------


def test_the_core_lock_and_sum_files_are_those_of_its_migrations(tmp_path) -> None:
    directory = Path(CORE.lock_path).parent
    copy = replace(CORE, directory=tmp_path)
    (tmp_path / CORE.sum_path.name).write_text(CORE.sum_path.read_text())

    assert write_files([copy]) == [], "A merged core migration was edited: write a new migration instead."
    message = "Run `python -m apive.storage.schema apive.storage.database.migrations:CORE` and commit the result."
    assert read_lock(copy.lock_path) == read_lock(CORE.lock_path), message
    assert read_sums(CORE.sum_path) == sums(CORE), message
    assert directory == Path(__file__).resolve().parents[2] / "src" / "apive" / "storage" / "database"


def test_a_database_of_the_cut_migrates_to_the_structure_of_a_new_one(tmp_path) -> None:
    path = tmp_path / "cut.db"
    with closing(_connect(path)) as connection:
        connection.executescript((FIXTURES / "core_schema_of_the_cut.sql").read_text())
        connection.execute(
            "INSERT INTO schema_migrations (module, version, description, applied_at) VALUES ('core', 138, 'cut', 'then')"
        )
        connection.execute(
            "INSERT INTO sources (id, type, name, config, owner_user_id, access_policy) VALUES ('src-1', 'notion', 'Handbook', '{}', 'alice', 'workspace')"
        )

    assert _prepare(path, [CORE]) == [("core", 139), ("core", 140), ("core", 141), ("core", 142), ("core", 143)]
    with closing(_connect(path)) as connection:
        assert catalog(connection, read_lock(CORE.lock_path).keys()) == read_lock(CORE.lock_path)
        assert connection.execute("SELECT id FROM sources").fetchall() == [("src-1",)]
        assert connection.execute("SELECT applied_by FROM schema_migrations WHERE version = 139").fetchall() == [
            ("test",)
        ]


def test_migration_140_indexes_the_addresses_a_database_already_stores(tmp_path) -> None:
    path = tmp_path / "cut.db"
    stored = {
        "unit-page": json.dumps({"source_url": "https://www.notion.so/Guide-0123456789abcdef0123456789abcdef"}),
        "unit-file": json.dumps({"source_url": ""}),
    }
    with closing(_connect(path)) as connection:
        connection.executescript((FIXTURES / "core_schema_of_the_cut.sql").read_text())
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            "INSERT INTO schema_migrations (module, version, description, applied_at) VALUES ('core', 138, 'cut', 'then')"
        )
        connection.execute(
            "INSERT INTO sources (id, type, name, config, owner_user_id, access_policy) VALUES ('src-1', 'notion', 'Handbook', '{}', 'alice', 'workspace')"
        )
        for unit_id, item in stored.items():
            connection.execute(
                "INSERT INTO source_unit_inputs (source_unit_id, source_id, document_id, unit_revision_id, item_json,"
                " raw_content_type, recorded_at) VALUES (?, 'src-1', ?, 'rev', ?, 'text/markdown', 'then')",
                (unit_id, unit_id, item),
            )

    _prepare(path, [CORE])

    with closing(_connect(path)) as connection:
        assert dict(connection.execute("SELECT source_unit_id, address_key FROM source_unit_inputs")) == {
            "unit-page": "notion:notion/0123456789abcdef0123456789abcdef",
            "unit-file": None,
        }


def test_each_rendered_pdf_is_queued_for_cleanup_before_its_column_is_dropped(tmp_path) -> None:
    path = tmp_path / "cut.db"
    stored = {"unit-a": "docs/src-1/a/page.pdf", "unit-b": "docs/src-1/a/page.pdf", "unit-c": "", "unit-d": None}
    with closing(_connect(path)) as connection:
        connection.executescript((FIXTURES / "core_schema_of_the_cut.sql").read_text())
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            "INSERT INTO schema_migrations (module, version, description, applied_at) VALUES ('core', 138, 'cut', 'then')"
        )
        connection.execute(
            "INSERT INTO sources (id, type, name, config, owner_user_id, access_policy) VALUES ('src-1', 'confluence', 'Wiki', '{}', 'alice', 'workspace')"
        )
        for unit_id, pdf in stored.items():
            connection.execute(
                "INSERT INTO source_unit_inputs (source_unit_id, source_id, document_id, unit_revision_id, item_json,"
                " raw_content_type, pdf_content_uri, recorded_at) VALUES (?, 'src-1', ?, 'rev', '{}', 'text/html', ?, 'then')",
                (unit_id, unit_id, pdf),
            )

    _prepare(path, [CORE])

    with closing(_connect(path)) as connection:
        assert connection.execute("SELECT source_id, artifact_uri FROM source_artifact_cleanup_tasks").fetchall() == [
            ("src-1", "docs/src-1/a/page.pdf")
        ]
        columns = {row[1] for row in connection.execute("PRAGMA table_info(source_unit_inputs)")}
        assert "pdf_content_uri" not in columns
        assert connection.execute("SELECT COUNT(*) FROM source_unit_inputs").fetchone() == (len(stored),)


def test_the_core_retired_list_has_no_problems() -> None:
    assert retired_objects.problems(CORE, release=installed_release()) == []


# ---------------------------------------------------------------------------
# The retired list
# ---------------------------------------------------------------------------


def _retiring(tmp_path: Path, entry: Retired, *migrations: Migration, uses: str = "") -> SchemaModule:
    (tmp_path / "adapter.py").write_text(uses)
    return SchemaModule(
        name="notes",
        baseline=Baseline(1, "Notes", [], below=""),
        migrations=migrations,
        directory=tmp_path,
        retired=(entry,),
        sources=(tmp_path,),
    )


TAGS = Retired("notes.tags", retired_in="0.5.0", drop_from="0.6.0", derivable=True)
DROP_TAGS = Migration(2, "Drop tags", ["ALTER TABLE notes DROP COLUMN tags"], kind=CONTRACT, fulfils=("notes.tags",))


def test_a_retired_object_the_code_still_names_is_reported(tmp_path) -> None:
    module = _retiring(tmp_path, TAGS, uses='SQL = "SELECT tags FROM notes"')

    [problem] = retired_objects.problems(module, release="0.5.0")
    assert "notes.tags is retired but" in problem and "adapter.py still names it" in problem


def test_baseline_and_migration_statements_are_not_uses(tmp_path) -> None:
    module = _retiring(
        tmp_path,
        TAGS,
        uses='BASELINE = "CREATE TABLE notes (id TEXT, tags TEXT)"\nOTHER = "SELECT tags FROM labels"',
    )

    assert retired_objects.problems(module, release="0.5.0") == []


def test_a_retired_object_is_due_at_its_drop_release(tmp_path) -> None:
    module = _retiring(tmp_path, TAGS)

    assert retired_objects.problems(module, release="0.5.1") == []
    assert retired_objects.problems(module, release="0.6.0") == [
        "notes.tags is due: write a notes contract migration that fulfils it"
    ]
    assert retired_objects.problems(_retiring(tmp_path, TAGS, DROP_TAGS), release="0.6.0") == []


def test_a_drop_must_follow_a_declaration_of_an_earlier_release(tmp_path) -> None:
    early = retired_objects.problems(_retiring(tmp_path, TAGS, DROP_TAGS), release="0.5.0")
    assert early == ["notes.tags is dropped before 0.6.0: ship the drop a release after its code stopped using it"]

    same_release = replace(TAGS, retired_in="0.6.0")
    assert retired_objects.problems(_retiring(tmp_path, same_release, DROP_TAGS), release="0.6.0") == [
        "notes.tags is dropped from 0.6.0, not after 0.6.0: drop it a release later"
    ]

    undeclared = _retiring(tmp_path, TAGS, replace(DROP_TAGS, fulfils=()))
    assert any(
        "fulfils no retired entry" in problem for problem in retired_objects.problems(undeclared, release="0.5.0")
    )


def test_data_that_cannot_be_derived_is_exported_before_the_drop(tmp_path) -> None:
    kept = replace(TAGS, derivable=False, retired_in="2026-12-01", drop_from="2027-01-01")

    assert retired_objects.problems(_retiring(tmp_path, kept, DROP_TAGS), release="2027-01-02") == [
        "notes.tags cannot be derived again: add an export step before migration 2 drops it"
    ]
    export = Export(lambda connection: None, covers=("notes.tags",))
    exported = replace(DROP_TAGS, steps=[export, *DROP_TAGS.steps])
    assert retired_objects.problems(_retiring(tmp_path, kept, exported), release="2027-01-02") == []


def test_only_leading_exports_cover_the_named_retired_objects(tmp_path) -> None:
    tags = replace(TAGS, derivable=False)
    body = replace(tags, name="notes.body")
    drop = replace(DROP_TAGS, fulfils=(tags.name, body.name), steps=[*DROP_TAGS.steps, "ALTER TABLE notes DROP COLUMN body"])
    module = replace(_retiring(tmp_path, tags), retired=(tags, body))

    def problems(*steps):
        migration = replace(drop, steps=steps)
        return retired_objects.problems(replace(module, migrations=(migration,)), release="0.6.0")

    both = Export(lambda connection: None, covers=drop.fulfils)
    assert problems(both, *drop.steps) == []
    assert len(problems(*drop.steps, both)) == 2
    assert len(problems(replace(both, covers=("other.tags",)), *drop.steps)) == 2
    [missing] = problems(replace(both, covers=(tags.name,)), *drop.steps)
    assert body.name in missing


def test_failed_export_leaves_the_column_and_its_values_intact(tmp_path) -> None:
    path = tmp_path / "db"
    module = _module(tmp_path, ADD_TAGS)
    _prepare(path, [CORE, module])
    with closing(_connect(path)) as connection:
        connection.execute("INSERT INTO notes VALUES ('one', 'text', 'keep')")

    def fail(connection):
        raise RuntimeError("export unavailable")

    export = Export(fail, covers=(TAGS.name,))
    drop = replace(DROP_TAGS, version=3, steps=[export, *DROP_TAGS.steps])
    with pytest.raises(MigrationFailed, match="export unavailable"):
        _prepare(path, [CORE, replace(module, migrations=(ADD_TAGS, drop))])
    with closing(_connect(path)) as connection:
        assert connection.execute("SELECT tags FROM notes").fetchall() == [("keep",)]
    assert _applied(path)["notes"] == {1, 2}


def test_hiding_drops_what_is_retired_and_not_yet_dropped(tmp_path) -> None:
    module = _retiring(tmp_path, TAGS)
    with closing(sqlite3.connect(tmp_path / "db")) as connection:
        connection.execute("CREATE TABLE notes (id TEXT, tags TEXT)")
        retired_objects.hide(connection, [module])
        assert [row[1] for row in connection.execute("PRAGMA table_info(notes)")] == ["id"]


def test_migration_143_preserves_existing_devices_as_unknown_and_refuses_older_server(tmp_path):
    earlier = replace(CORE, migrations=tuple(m for m in CORE.migrations if m.version <= 142), directory=tmp_path)
    assert write_files([earlier]) == []
    path = tmp_path / "devices.db"
    _prepare(path, [earlier])
    with closing(_connect(path)) as db:
        db.execute("""INSERT INTO local_agent_devices
            (user_id, device_id, name, version, acquisition_contracts_json, last_seen_at)
            VALUES ('owner', 'computer', 'Computer', '0.7.0', '{}', '2026-12-24T00:00:00Z')""")
    assert _prepare(path, [CORE]) == [("core", 143)]
    with closing(_connect(path)) as db:
        assert db.execute("SELECT device_id, browser_json FROM local_agent_devices").fetchall() == [("computer", None)]
    with pytest.raises(SchemaNewerThanRelease):
        _prepare(path, [earlier])
