"""The core transactions take part of a module's storage, or run alone (OSS ADR 0062)."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing

import pytest

from apive.storage.adapters.context import local_owner_scope
from apive.storage.database import Database
from apive.storage.database import CORE
from apive.storage.participants import NO_HOLD, DocumentHold
from apive.storage.schema.__main__ import write_files
from apive.storage.schema.runner import Baseline, Migration, SchemaModule
from tests.support.source_passage_fixture import page_projection


def recording_module(directory) -> SchemaModule:
    """A module that keeps one table of its own, with its lock and sum files in ``directory``."""
    module = SchemaModule(
        name="recording",
        baseline=Baseline(
            1,
            "The recorded operations",
            ["CREATE TABLE module_rows (operation TEXT NOT NULL, subject TEXT NOT NULL)"],
            below="Not reached.",
        ),
        migrations=(
            Migration(2, "Index the subjects", ["CREATE INDEX idx_module_rows_subject ON module_rows(subject)"]),
        ),
        directory=directory,
    )
    assert write_files([CORE, module]) == []
    return module


@pytest.fixture(autouse=True)
def _recording_module(tmp_path_factory, monkeypatch) -> None:
    monkeypatch.setattr(
        RecordingParticipant,
        "schema_module",
        recording_module(tmp_path_factory.mktemp("recording-module")),
        raising=False,
    )


class RecordingParticipant:
    """A module whose rows live in a table of its own and which records every call."""

    schema_module: SchemaModule

    def __init__(self, database: Database, *, fail_on: str | None = None, hold: DocumentHold = NO_HOLD) -> None:
        self._database = database
        self._fail_on = fail_on
        self._hold = hold
        self.calls: list[tuple[object, ...]] = []

    async def _write(self, operation: str, *args: object) -> None:
        self.calls.append((operation, *args))
        await self._database.db.execute(
            "INSERT INTO module_rows (operation, subject) VALUES (?, ?)", (operation, str(args[0]))
        )
        if operation == self._fail_on:
            raise RuntimeError(f"{operation} failed")

    async def document_written(self, doc_id: str) -> None:
        await self._write("document_written", doc_id)

    async def document_hold(self, doc_id: str, *, source_id: str) -> DocumentHold:
        self.calls.append(("document_hold", doc_id, source_id))
        return self._hold

    async def document_deleted(self, doc_id: str) -> None:
        await self._write("document_deleted", doc_id)

    async def source_written(self, source_id: str, *, name: str) -> None:
        await self._write("source_written", source_id, name)

    async def source_retiring(self, source_id: str, *, now: str) -> Sequence[str]:
        await self._write("source_retiring", source_id)
        return ("item-1",)

    async def artifact_referenced(self, artifact_uri: str, *, source_id: str) -> bool:
        self.calls.append(("artifact_referenced", artifact_uri, source_id))
        return artifact_uri == "s3://held"

    async def access_transition_size(self, source_id: str) -> int:
        self.calls.append(("access_transition_size", source_id))
        return 7

    async def project_deleting(self, project_key: str, *, moved_to: str, item_ids: Sequence[str]) -> None:
        await self._write("project_deleting", project_key, moved_to, tuple(item_ids))

    async def vector_corpus_size(self, corpus: str) -> int | None:
        return 3 if corpus == "module" else None

    async def source_access_changing(
        self,
        operation_id: str,
        *,
        source_id: str,
        reverting: bool,
        visibility: str,
        owner_user_id: str | None,
    ) -> Sequence[str]:
        await self._write("source_access_changing", source_id, visibility, owner_user_id, reverting)
        return ("item-1", "item-2", "item-1")

    async def project_items(self, project_key: str) -> Sequence[str]:
        self.calls.append(("project_items", project_key))
        return ("item-1",) if project_key == "PAYR" else ()

    async def count_by_source(self, source_id: str, *, owner_user_id: str | None) -> int:
        return 5 if owner_user_id else 4

    async def count_by_source_project(self, source_id: str, *, owner_user_id: str | None) -> Mapping[str, int]:
        return {"Payroll": 2, "Nowhere": 9}

    async def count_by_resolved_project(
        self, source_id: str, *, owner_user_id: str | None
    ) -> Sequence[tuple[str, int]]:
        return [("PAYR", 2), ("", 3)]

    async def count_by_project(self, *, scope) -> Mapping[str, int]:
        return {"PAYR": 2}


async def _open(tmp_path, *, participant_factory=None) -> tuple[Database, RecordingParticipant | None]:
    holder: list[RecordingParticipant] = []

    database = Database(str(tmp_path / "participants.db"), participants=())
    if participant_factory is not None:
        participant = participant_factory(database)
        holder.append(participant)
        database._participants = (participant,)
    await database.connect()
    await database.upsert_source("src-1", "notion", "Handbook", "{}", "workspace", "alice", created_by_user_id="alice")
    return database, (holder[0] if holder else None)


def _module_rows(database: Database) -> list[tuple[str, str]]:
    with closing(sqlite3.connect(database.db_path)) as connection:
        return connection.execute("SELECT operation, subject FROM module_rows ORDER BY rowid").fetchall()


async def _source_status(database: Database) -> str:
    source = await database.get_source("src-1")
    assert source is not None
    return str(source["status"])


async def test_without_participants_a_source_removal_is_a_core_transaction(tmp_path) -> None:
    database, _ = await _open(tmp_path)
    try:
        result = await database.delete_source_cascade("src-1")
        assert result.retired_memory_ids == ()
        assert await _source_status(database) == "retired"
    finally:
        await database.close()


async def test_a_participant_retires_its_items_in_the_source_removal(tmp_path) -> None:
    database, participant = await _open(tmp_path, participant_factory=RecordingParticipant)
    try:
        result = await database.delete_source_cascade("src-1")
        assert result.retired_memory_ids == ("item-1",)
        assert await _source_status(database) == "retired"
        assert ("source_retiring", "src-1") in _module_rows(database)
    finally:
        await database.close()


async def test_a_failing_participant_rolls_the_source_removal_back(tmp_path) -> None:
    database, _ = await _open(
        tmp_path, participant_factory=lambda db: RecordingParticipant(db, fail_on="source_retiring")
    )
    try:
        with pytest.raises(RuntimeError, match="source_retiring failed"):
            await database.delete_source_cascade("src-1")
        assert await _source_status(database) == "active"
        assert ("source_retiring", "src-1") not in _module_rows(database)
    finally:
        await database.close()


async def test_a_failing_participant_rolls_the_source_write_back(tmp_path) -> None:
    database, participant = await _open(tmp_path, participant_factory=RecordingParticipant)
    assert participant is not None
    participant._fail_on = "source_written"
    try:
        with pytest.raises(RuntimeError, match="source_written failed"):
            await database.upsert_source(
                "src-1", "notion", "Renamed", "{}", "workspace", "alice", created_by_user_id="alice"
            )
        source = await database.get_source("src-1")
        assert source is not None and source["name"] == "Handbook"
    finally:
        await database.close()


async def test_a_project_deletion_moves_the_participants_items_in_its_transaction(tmp_path) -> None:
    database, participant = await _open(tmp_path, participant_factory=RecordingParticipant)
    try:
        project = await database.create_project(key="PAYR", name="Payroll")
        await database.commit_project_deletion(project.id, ["item-1"])
        assert participant is not None
        assert ("project_deleting", "PAYR", "UNSORTED", ("item-1",)) in participant.calls
        assert await database.get_project(project.id) is None
    finally:
        await database.close()


async def test_a_failing_participant_keeps_the_project(tmp_path) -> None:
    database, _ = await _open(
        tmp_path, participant_factory=lambda db: RecordingParticipant(db, fail_on="project_deleting")
    )
    try:
        project = await database.create_project(key="PAYR", name="Payroll")
        with pytest.raises(RuntimeError, match="project_deleting failed"):
            await database.commit_project_deletion(project.id, ["item-1"])
        assert await database.get_project(project.id) is not None
    finally:
        await database.close()


async def test_a_document_the_participant_still_names_for_the_source_is_not_removed(tmp_path) -> None:
    hold = DocumentHold(by_removing_source=True, named=True, source_ids=frozenset({"src-1"}))
    database, _ = await _open(tmp_path, participant_factory=lambda db: RecordingParticipant(db, hold=hold))
    try:
        await database.record_source_projection(page_projection("run-1", "rev-1"))
        with pytest.raises(ValueError, match="active document support remains"):
            await database.delete_projected_document("doc-1", source_id="src-1")
    finally:
        await database.close()


async def test_a_stored_object_a_participant_names_stays_referenced(tmp_path) -> None:
    database, _ = await _open(tmp_path, participant_factory=RecordingParticipant)
    try:
        assert await database.source_artifact_uri_is_referenced("s3://held", source_id="src-1")
        assert not await database.source_artifact_uri_is_referenced("s3://free", source_id="src-1")
    finally:
        await database.close()
    bare, _ = await _open(tmp_path / "bare")
    try:
        assert not await bare.source_artifact_uri_is_referenced("s3://held", source_id="src-1")
    finally:
        await bare.close()


async def test_an_access_change_counts_the_participants_items(tmp_path) -> None:
    database, _ = await _open(tmp_path, participant_factory=RecordingParticipant)
    try:
        transition = await database.create_source_access_transition(
            operation_id="op-1",
            source_id="src-1",
            idempotency_key="once",
            actor_user_id="alice",
            target_policy="private",
        )
        assert transition["total_memories"] == 7
    finally:
        await database.close()


async def test_an_access_change_moves_the_passages_and_the_participants_rows_together(tmp_path) -> None:
    database, _ = await _open(tmp_path, participant_factory=RecordingParticipant)
    try:
        await database.record_source_projection(page_projection("run-1", "rev-1"))
        await database.create_source_access_transition(
            operation_id="op-1",
            source_id="src-1",
            idempotency_key="once",
            actor_user_id="alice",
            target_policy="private",
        )
        changed = await database.reconcile_source_access(
            operation_id="op-1", source_id="src-1", target_policy="private", source_owner_user_id="alice"
        )
        assert changed == ["item-1", "item-2"]
        transition = await database.get_source_access_transition("op-1")
        assert transition is not None and transition["total_memories"] == 2
        assert ("source_access_changing", "src-1") in _module_rows(database)
        with closing(sqlite3.connect(database.db_path)) as connection:
            visibilities = {row[0] for row in connection.execute("SELECT visibility FROM source_passages")}
        assert visibilities == {"private"}
    finally:
        await database.close()


async def test_a_failing_participant_keeps_the_passages_access(tmp_path) -> None:
    database, _ = await _open(
        tmp_path, participant_factory=lambda db: RecordingParticipant(db, fail_on="source_access_changing")
    )
    try:
        await database.record_source_projection(page_projection("run-1", "rev-1"))
        await database.create_source_access_transition(
            operation_id="op-1",
            source_id="src-1",
            idempotency_key="once",
            actor_user_id="alice",
            target_policy="private",
        )
        with pytest.raises(RuntimeError, match="source_access_changing failed"):
            await database.reconcile_source_access(
                operation_id="op-1", source_id="src-1", target_policy="private", source_owner_user_id="alice"
            )
        with closing(sqlite3.connect(database.db_path)) as connection:
            visibilities = {row[0] for row in connection.execute("SELECT visibility FROM source_passages")}
        assert visibilities == {"workspace"}
    finally:
        await database.close()


async def test_without_participants_an_access_change_moves_only_the_passages(tmp_path) -> None:
    database, _ = await _open(tmp_path)
    try:
        await database.record_source_projection(page_projection("run-1", "rev-1"))
        await database.create_source_access_transition(
            operation_id="op-1",
            source_id="src-1",
            idempotency_key="once",
            actor_user_id="alice",
            target_policy="private",
        )
        assert (
            await database.reconcile_source_access(
                operation_id="op-1", source_id="src-1", target_policy="private", source_owner_user_id="alice"
            )
            == []
        )
        with closing(sqlite3.connect(database.db_path)) as connection:
            visibilities = {row[0] for row in connection.execute("SELECT visibility FROM source_passages")}
        assert visibilities == {"private"}
    finally:
        await database.close()


async def test_the_core_counts_items_through_the_participants(tmp_path) -> None:
    database, _ = await _open(tmp_path, participant_factory=RecordingParticipant)
    try:
        await database.record_source_projection(page_projection("run-1", "rev-1"))
        project = await database.create_project(key="PAYR", name="Payroll")
        assert await database.count_source_items("src-1") == 4
        assert await database.count_source_items("src-1", include_private=True, owner_user_id="alice") == 5
        assert await database.list_resolved_projects_for_source("src-1") == [("UNSORTED", 3), ("PAYR", 2)]
        assert await database.count_project_items(scope=local_owner_scope()) == {"PAYR": 2}
        assert await database.list_project_item_ids(project.id) == ["item-1"]
    finally:
        await database.close()


async def test_without_participants_the_core_counts_no_items(tmp_path) -> None:
    database, _ = await _open(tmp_path)
    try:
        await database.record_source_projection(page_projection("run-1", "rev-1"))
        project = await database.create_project(key="PAYR", name="Payroll")
        assert await database.count_source_items("src-1", include_private=True, owner_user_id="alice") == 0
        assert await database.list_resolved_projects_for_source("src-1") == []
        assert await database.count_project_items(scope=local_owner_scope()) == {}
        assert await database.list_project_item_ids(project.id) == []
    finally:
        await database.close()


async def test_the_ledger_records_the_module_of_each_migration(tmp_path) -> None:
    database, _ = await _open(tmp_path)
    try:
        await database.db.execute(
            "INSERT INTO schema_migrations (module, version, description, applied_at) "
            "VALUES ('memory', 100000, 'A module migration', '2026-12-07T00:00:00Z')"
        )
        await database.db.commit()
    finally:
        await database.close()
    reopened = Database(str(tmp_path / "participants.db"), participants=())
    await reopened.connect()
    try:
        async with reopened.db.execute("SELECT DISTINCT module FROM schema_migrations ORDER BY module") as cursor:
            assert [row[0] async for row in cursor] == ["core", "memory"]
    finally:
        await reopened.close()


async def test_a_module_names_its_own_vector_corpus(tmp_path) -> None:
    database, _ = await _open(tmp_path, participant_factory=RecordingParticipant)
    try:
        assert await database._vector_corpus_item_count_unlocked("module") == 3
        with pytest.raises(ValueError, match="No vector corpus"):
            await database._vector_corpus_item_count_unlocked("unknown")
    finally:
        await database.close()
