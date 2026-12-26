"""Ownership, compatibility and recovery of a complete local installation."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from apive.storage import manifest, recovery_points as recovery
from apive.storage.database import CORE, CUT_SCHEMA_VERSION, Database, MigrationFailed
from apive.storage.database.diagnostics import DiagnosticDatabase
from apive.storage.recovery_points import (
    MANUAL,
    DataRootBusy,
    DataRootLock,
    RecoveryPointError,
    RecoveryPoints,
    UpgradeError,
)


def stores(root: Path, *, vectors: Path | None = None, documents: Path | None = None) -> RecoveryPoints:
    return RecoveryPoints(
        root / "backups",
        db_path=root / "db/apive.db",
        chroma_path=vectors or root / "vectors/chroma",
        docs_path=documents or root / "documents",
        data_dir=root,
    )


def database(root: Path) -> Database:
    return Database(
        str(root / "db/apive.db"),
        recovery_points=stores(root),
        exclusive_owner=True,
        owner_role="web",
        owner_url="http://127.0.0.1:8765",
    )


async def initialize(root: Path) -> None:
    db = database(root)
    await db.connect()
    await db.close()


@pytest.mark.parametrize("shared", ["vectors", "documents"])
def test_distinct_databases_cannot_share_a_busy_storage_location(tmp_path, shared):
    a, b = tmp_path / "one", tmp_path / "two"
    first = stores(a).lock(role="sync")
    second = stores(b, **{shared: a / ("vectors/chroma" if shared == "vectors" else shared)}).lock()
    assert not first.probe().locked_exclusively and not a.exists()
    assert list(first.paths) == sorted(set(first.paths))
    first.acquire(exclusive=True)
    first.acquire(exclusive=True)
    try:
        assert second.probe().locked_exclusively
        with pytest.raises(DataRootBusy):
            second.acquire(exclusive=True)
        for path in set(second.paths) - set(first.paths):
            assert not DataRootLock(path, b).probe().locked_exclusively
    finally:
        first.release()
    second.acquire(exclusive=False)
    second.acquire(exclusive=False)
    assert first.probe().locked_shared
    second.release()


def test_windows_lock_transition_unlocks_and_fails_closed(monkeypatch, tmp_path):
    calls = []
    success = True

    def lock(handle, flags, reserved, low, high, overlapped):
        calls.append(("lock", flags, handle.value))
        assert (reserved, low, high) == (0, 1, 0)
        return success

    def unlock(handle, reserved, low, high, overlapped):
        calls.append(("unlock", handle.value))
        return True

    kernel = SimpleNamespace(LockFileEx=lock, UnlockFileEx=unlock)
    monkeypatch.setattr(recovery, "fcntl", None)
    monkeypatch.setattr(recovery, "msvcrt", SimpleNamespace(get_osfhandle=lambda fd: 2**34))
    monkeypatch.setattr(recovery.ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    owner = DataRootLock(tmp_path / "db.lock", tmp_path)
    owner.acquire(exclusive=False)
    owner.acquire(exclusive=False)
    owner.acquire(exclusive=True)
    owner.acquire(exclusive=True)
    assert calls == [("lock", 1, 2**34), ("unlock", 2**34), ("lock", 3, 2**34)]
    success = False
    with pytest.raises(DataRootBusy):
        owner.acquire(exclusive=False)
    assert owner._mode == "none" and not owner._handles
    assert not (tmp_path / "db.lock.owner").exists()
    assert calls[-2:] == [("unlock", 2**34), ("lock", 1, 2**34)]


def test_windows_fallback_and_no_lock_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(recovery, "fcntl", None)
    monkeypatch.setattr(recovery.ctypes, "windll", None, raising=False)
    operations = []
    monkeypatch.setattr(
        recovery,
        "msvcrt",
        SimpleNamespace(locking=lambda fd, op, length: operations.append((op, length)), LK_NBLCK=1, LK_UNLCK=2),
    )
    lock = DataRootLock(tmp_path / "db.lock", tmp_path)
    lock.acquire(exclusive=False)
    lock.release()
    assert operations == [(1, 1), (2, 1)]
    monkeypatch.setattr(recovery, "msvcrt", None)
    with pytest.raises(RuntimeError, match="No supported OS"):
        lock.acquire(exclusive=True)


async def test_exclusive_owner_survives_prepare_and_backup_then_releases(tmp_path):
    db = database(tmp_path)
    await db.connect()
    try:
        await db.take_recovery_point(MANUAL)
        probe = stores(tmp_path).lock().probe()
        assert probe.locked_exclusively and probe.owner["role"] == "web"
        assert probe.owner["url"] == "http://127.0.0.1:8765" and probe.owner["pid"] == os.getpid()
        with pytest.raises(DataRootBusy):
            await database(tmp_path).connect_diagnostic()
        with pytest.raises(DataRootBusy):
            await database(tmp_path).connect()
    finally:
        await db.close()
    assert not (tmp_path / "db/apive.db.lock.owner").exists()
    assert not stores(tmp_path).lock().probe().locked_exclusively


@pytest.mark.parametrize("issue", ["checksum", "module", "schema", "storage", "minimum_release", "format", "malformed"])
async def test_manifest_refusal_precedes_sqlite_open(tmp_path, monkeypatch, issue):
    await initialize(tmp_path)
    value = manifest.read_manifest(tmp_path)
    assert value["module_schemas"] == {"core": CORE.head}
    assert value["minimum_compatible_release"] == "0.4.0b4"
    match issue:
        case "module":
            value["module_schemas"]["unknown"] = 1
        case "schema":
            value["module_schemas"]["core"] = value["core_schema_version"] = CUT_SCHEMA_VERSION - 1
        case "storage":
            value["storage_formats"]["chroma_format"] = 2
        case "minimum_release":
            value["minimum_compatible_release"] = "9999.0"
        case "format":
            value["format"] = 2
        case "malformed":
            value["embedding_profile"] = []
    value["sha256"] = manifest.checksum(value) if issue != "checksum" else "invalid"
    manifest.write_json(tmp_path / "manifest.json", value)
    with monkeypatch.context() as patch:
        patch.setattr("apive.storage.database.core._open_aiosqlite_connection", lambda *a, **kw: pytest.fail("opened"))
        with pytest.raises(UpgradeError):
            await database(tmp_path).connect()
    db = database(tmp_path)
    await db.connect_diagnostic()
    try:
        assert db.manifest_error
    finally:
        await db.close()


async def test_diagnostics_read_live_wal_and_leave_checkpointed_data_untouched(tmp_path):
    db = database(tmp_path)
    await db.connect_diagnostic()
    assert db.schema_state == "missing" and not list(tmp_path.iterdir())
    await initialize(tmp_path)
    path = tmp_path / "db/apive.db"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("CREATE TABLE live_row (value INTEGER)")
        writer.execute("INSERT INTO live_row VALUES (11)")
        writer.commit()
        assert Path(f"{path}-wal").stat().st_size > 0
        await db.connect_diagnostic()
        try:
            assert db.schema_state == "ok" and db.core_schema_version == CORE.head
            assert (await db.db.execute_fetchall("SELECT * FROM live_row"))[0][0] == 11
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                await db.db.execute("DELETE FROM live_row")
        finally:
            await db.close()
    assert not Path(f"{path}-wal").exists()
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    await db.connect_diagnostic()
    await db.close()
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "schema, expected",
    [
        (CUT_SCHEMA_VERSION - 1, "below_upgrade_stop"),
        (CORE.head - 1, "pending_migrations"),
        (CORE.head + 1, "newer_than_release"),
    ],
)
async def test_diagnostics_do_not_prepare_other_schema_versions(tmp_path, schema, expected):
    path = tmp_path / "db/apive.db"
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE schema_migrations(version INTEGER)")
        conn.execute("INSERT INTO schema_migrations VALUES (?)", (schema,))
        conn.commit()
    db = database(tmp_path)
    await db.connect_diagnostic()
    try:
        assert db.schema_state == expected
        assert db.core_schema_version == schema
    finally:
        await db.close()
    assert not (tmp_path / "manifest.json").exists()


@pytest.mark.usefixtures("database_as_released")
async def test_failure_receipt_keeps_recovery_point_and_diagnostics(tmp_path, monkeypatch):
    await initialize(tmp_path)
    before = manifest.read_manifest(tmp_path)
    path = tmp_path / "db/apive.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version=?", (CORE.head,))
        conn.commit()

    def fail(*args):
        raise RuntimeError("migration blocked")

    monkeypatch.setattr("apive.storage.database.core._prepare_file", fail)
    with pytest.raises(MigrationFailed, match="migration blocked"):
        await database(tmp_path).connect()
    [receipt] = [json.loads(p.read_text()) for p in (tmp_path / "receipts").iterdir()]
    assert receipt["operations"] == ["schema_migrations"]
    assert receipt["status"] == "failed" and "migration blocked" in receipt["error"]
    assert receipt["counts_before"] == receipt["counts_after"] == {"sources": 0, "passages": 0}
    assert receipt["manifest_sha256_before"] == receipt["manifest_sha256_after"] == before["sha256"]
    assert stores(tmp_path).get(receipt["backup_point_id"]).schema_version == CORE.head - 1
    db = database(tmp_path)
    await db.connect_diagnostic()
    assert db.schema_state == "pending_migrations"
    await db.close()


async def test_profile_and_retention_survive_restart(tmp_path):
    db = database(tmp_path)
    await db.connect()
    try:
        profile = {"model": "sample", "dimension": 3}
        await db.record_active_vector_index(
            {"id": "v1", "profile": profile, "fingerprint": "sample", "dimension": 3, "collections": {}}
        )
        assert manifest.read_manifest(tmp_path)["embedding_profile"] == profile
        await db.db.execute("UPDATE vector_indexes SET state='retired' WHERE id='v1'")
        await db.db.commit()
        await db.commit_manifest(increment_generation=True, keep_previous_index=True)
        assert manifest.read_manifest(tmp_path)["generation"] == 2
    finally:
        await db.close()
    db = database(tmp_path)
    await db.connect()
    assert db.retained_index_ids == {"v1"}
    await db.close()


@pytest.fixture
async def backup(tmp_path):
    await initialize(tmp_path)
    (tmp_path / "documents").mkdir()
    (tmp_path / "documents/record").write_text("original")
    (tmp_path / "vectors/chroma").mkdir()
    (tmp_path / "vectors/chroma/collection").write_text("vector")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets/source-secrets.key").write_text("key-material")
    (tmp_path / "secrets/key-backend.json").write_text('{"backend":"file","secret":"key-material"}')
    (tmp_path / "config.toml").write_text('[llm]\nembedding_model="example"\nembedding_api_key="key-material"')
    points = stores(tmp_path)
    return points, points.create(MANUAL)


async def test_full_bundle_redacts_metadata_and_restores_all_stores(tmp_path, backup):
    points, point = backup
    payload = json.loads((point.path / "manifest.json").read_text())
    assert payload["format"] == 2 and payload["module_schemas"] == {"core": CORE.head}
    assert payload["documents"]["hashes_file"] == "documents_hashes.json"
    assert payload["vectors"]["hashes_file"] == "chroma_hashes.json"
    assert json.loads((point.path / "key-backend.json").read_text())["backend"] == "file"
    assert "example" in (point.path / "config.toml").read_text()
    assert all(b"key-material" not in p.read_bytes() for p in point.path.rglob("*") if p.is_file())
    assert points.check_restore(point.id, readable_schema_version=CORE.head) == point
    assert points.list() == [point]
    (tmp_path / "documents/record").unlink()
    (tmp_path / "vectors/chroma/collection").write_text("new")
    result = points.restore(point.id, readable_schema_version=CORE.head)
    assert (tmp_path / "documents/record").read_text() == "original"
    assert (tmp_path / "vectors/chroma/collection").read_text() == "vector"
    assert (result.replaced.vectors_path / "collection").read_text() == "new"
    assert manifest.read_manifest(tmp_path)["generation"] == 2
    for _ in range(4):
        points.create(MANUAL)
    assert points.prune(MANUAL) == [] and points.get(point.id) == point


@pytest.mark.parametrize(
    "target",
    [
        "chroma/collection",
        "documents/record",
        "documents/extra",
        "documents_hashes.json",
        "chroma_hashes.json",
        "data_manifest.json",
        "config.toml",
        "key-backend.json",
    ],
)
def test_integrity_failure_cannot_take_a_pre_restore_snapshot(backup, target):
    points, point = backup
    (point.path / target).write_text("tampered")
    for operation in (points.check_restore, points.restore):
        with pytest.raises(RecoveryPointError):
            operation(point.id, readable_schema_version=CORE.head)
    assert points.list() == [point]


def test_restore_space_includes_live_and_staged_data(tmp_path, backup, monkeypatch):
    points, point = backup
    live = sum(
        (tmp_path / path).stat().st_size for path in ["db/apive.db", "documents/record", "vectors/chroma/collection"]
    )
    required = int((live + point.size_bytes()) * 1.15)
    disk = SimpleNamespace(free=required - 1)
    monkeypatch.setattr(recovery.shutil, "disk_usage", lambda _: disk)
    with pytest.raises(RecoveryPointError, match="Insufficient free disk"):
        points.restore(point.id, readable_schema_version=CORE.head)
    assert points.list() == [point]
    disk.free = required
    points.check_restore(point.id, readable_schema_version=CORE.head)


async def test_interruption_after_database_swap_resumes_same_generation(tmp_path, backup, monkeypatch):
    points, point = backup
    (tmp_path / "documents/record").write_text("changed")
    original = recovery.write_json

    def interrupt(path, value):
        original(path, value)
        if path == tmp_path / "manifest.json":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "write_json", interrupt)
        with pytest.raises(KeyboardInterrupt):
            points.restore(point.id, readable_schema_version=CORE.head)
    db = database(tmp_path)
    await db.connect_diagnostic()
    assert db.schema_state == "interrupted_restore"
    await db.close()
    assert manifest.read_manifest(tmp_path)["generation"] == 2
    result = points.restore(point.id, readable_schema_version=CORE.head)
    assert manifest.read_manifest(tmp_path)["generation"] == 2
    assert (tmp_path / "documents/record").read_text() == "original"
    assert (result.replaced.documents_path / "record").read_text() == "changed"
    assert len(points.list()) == 2


def test_restore_checks_minimum_release_and_reads_legacy_format(tmp_path, backup):
    points, point = backup
    path = point.path / "manifest.json"
    bundle = json.loads(path.read_text())
    bundle["minimum_compatible_release"] = "999.1"
    manifest.write_json(path, bundle)
    with pytest.raises(RecoveryPointError, match="requires Apive"):
        points.check_restore(point.id, readable_schema_version=CORE.head)
    for key in ("minimum_compatible_release", "module_schemas", "documents", "metadata"):
        del bundle[key]
    bundle["format"] = 1
    bundle["vectors"] = {"directory": "chroma"}
    manifest.write_json(path, bundle)
    (tmp_path / "documents/record").write_text("leave me")
    points.restore(point.id, readable_schema_version=CORE.head)
    assert (tmp_path / "documents/record").read_text() == "leave me"


@pytest.mark.parametrize(
    "unsafe_file", ["manifest.json", "apive.db", "documents/record", "documents_hashes.json", "data_manifest.json"]
)
def test_linked_backup_files_are_rejected_before_restore(tmp_path, backup, unsafe_file):
    points, point = backup
    payload = point.path / unsafe_file
    other = tmp_path / "other"
    payload.rename(other)
    payload.symlink_to(other)
    with pytest.raises(RecoveryPointError):
        points.restore(point.id, readable_schema_version=CORE.head)
    assert other.is_file()
    assert not any(p.reason == recovery.PRE_RESTORE for p in points.list())


@pytest.mark.parametrize("location", ["primary", "secondary"])
def test_symbolic_lock_files_cannot_redirect_cleanup(tmp_path, location):
    points = stores(tmp_path)
    path = next(p for p in points.lock().paths if (p.name == "apive.db.lock") == (location == "primary"))
    path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "unrelated"
    target.write_text("keep")
    path.symlink_to(target)
    with pytest.raises(UpgradeError, match="symbolic link"):
        points.lock()
    assert target.read_text() == "keep"


@pytest.mark.parametrize("ledger", ["", "CREATE TABLE schema_migrations (name TEXT)"])
async def test_partial_ledger_still_allows_a_bounded_diagnostic_projection(tmp_path, ledger):
    path = tmp_path / "db/apive.db"
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE sources(id TEXT, password TEXT)")
        conn.execute("INSERT INTO sources VALUES ('manual', 'not-exported')")
        if ledger:
            conn.execute(ledger)
        conn.commit()
    db = DiagnosticDatabase(str(path), recovery_points=stores(tmp_path))
    await db.connect_diagnostic()
    try:
        assert db.schema_state == "below_upgrade_stop"
        assert await db.quick_check() == ["ok"]
        assert [row async for row in db.diagnostic_rows("sources")] == [{"id": "manual"}]
        assert [row async for row in db.diagnostic_rows("documents")] == []
        with pytest.raises(KeyError):
            _ = [row async for row in db.diagnostic_rows("schema_migrations")]
    finally:
        await db.close()


@pytest.mark.usefixtures("database_as_released")
async def test_first_migration_receipt_and_no_receipt_for_normal_reopen(tmp_path):
    path = tmp_path / "db/apive.db"
    path.parent.mkdir()
    path.touch()
    await initialize(tmp_path)
    initial = manifest.read_manifest(tmp_path)
    receipt_file = tmp_path / "receipts" / f"{initial['last_migration_receipt']}.json"
    receipt = json.loads(receipt_file.read_text())
    assert receipt["status"] == "succeeded" and receipt["operations"] == ["schema_migrations"]
    assert receipt["backup_point_id"] is None and receipt["from_schemas"] == {}
    assert receipt["to_schemas"] == {"core": CORE.head}
    assert receipt["manifest_sha256_after"] == initial["sha256"]
    await initialize(tmp_path)
    assert list(receipt_file.parent.glob("*.json")) == [receipt_file]
    assert manifest.read_manifest(tmp_path)["last_migration_receipt"] == receipt["receipt_id"]


async def test_backup_reads_only_the_explicit_configuration(tmp_path):
    from apive.config import load_config

    path = tmp_path / "explicit.toml"
    root = tmp_path / "installation"
    config = load_config(config_path=path, base_dir=root)
    await initialize(root)
    path.write_text('[server]\nadmin_api_port=8766\njwt_secret="private-material"')
    (root / "config.toml").write_text("[server]\nadmin_api_port=7777")
    point = RecoveryPoints.for_config(config).create(MANUAL)
    settings = (point.path / "config.toml").read_text()
    assert "8766" in settings and "7777" not in settings and "private-material" not in settings


def test_backup_refuses_secret_key_within_documents(backup, tmp_path, monkeypatch):
    points, _ = backup
    monkeypatch.setenv("APIVE_SECRET_KEY_FILE", str(tmp_path / "documents/custom.key"))
    with pytest.raises(RecoveryPointError, match="secret keys"):
        points.create(MANUAL)


def test_restore_can_replace_unreadable_live_manifest(backup, tmp_path):
    points, point = backup
    (tmp_path / "manifest.json").write_text("incomplete")
    points.restore(point.id, readable_schema_version=CORE.head)
    assert manifest.read_manifest(tmp_path)["generation"] == 2


def test_shared_store_cannot_delegate_to_stale_primary_owner(tmp_path):
    first = stores(tmp_path / "one").lock(role="web", url="http://127.0.0.1:8765")
    second = stores(tmp_path / "two", documents=tmp_path / "one/documents").lock()
    other = tmp_path / "two/db/apive.db.lock.owner"
    other.parent.mkdir(parents=True)
    other.write_text('{"role": "web", "url":"http://127.0.0.1:9999"}')
    first.acquire(exclusive=True)
    try:
        assert second.probe().locked_exclusively
        assert second.probe().owner is None
    finally:
        first.release()
