"""The SQLite ``Database``: connection lifecycle, migration runner and write transactions."""

from __future__ import annotations

import asyncio
import logging
import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Sequence

import aiosqlite

from apive.storage import manifest
from apive.storage.document_store import DocumentStore
from apive.storage.participants import StorageParticipant
from apive.storage.passage_time import passage_time_key
from apive.storage.recovery_points import (
    PRE_UPGRADE,
    DataRootLock,
    RecoveryPoint,
    RecoveryPointError,
    RecoveryPoints,
    UpgradeError,
    installed_release,
)


from apive.storage.database.auth_sessions import AuthSessionsMixin
from apive.storage.database.conversation_collection import ConversationCollectionMixin
from apive.storage.database.documents import DocumentsMixin
from apive.storage.database.evaluation import EvaluationMixin
from apive.storage.database.item_failures import ItemFailuresMixin
from apive.storage.database.local_agent import LocalAgentMixin
from apive.storage.database.migrations import CORE, CUT_SCHEMA_VERSION, latest_schema_version
from apive.storage.schema import runner as schema_runner
from apive.storage.schema.runner import (
    MigrationFailed,
    SchemaBelowUpgradeStop,
    SchemaModule,
    SchemaNewerThanRelease,
)
from apive.storage.schema.sqlite import SqliteDialect
from apive.storage.database.model_bindings import ModelBindingsMixin
from apive.storage.database.projection import ProjectionMixin
from apive.storage.database.projects import ProjectsMixin
from apive.storage.database.rows import (
    _BUSY_TIMEOUT_MS,
    _TRANSIENT_SQLITE_MESSAGES,
    _TRANSIENT_SQLITE_RESULT_CODES,
    _open_aiosqlite_connection,
    _truncate_write_ahead_log,
)
from apive.storage.database.source_removal import SourceRemovalMixin
from apive.storage.database.sources import SourcesMixin
from apive.storage.database.sync_runs import SyncRunsMixin
from apive.storage.database.vector_indexes import VectorIndexesMixin

logger = logging.getLogger(__name__)


class Database(
    AuthSessionsMixin,
    ConversationCollectionMixin,
    DocumentsMixin,
    EvaluationMixin,
    ItemFailuresMixin,
    LocalAgentMixin,
    ModelBindingsMixin,
    ProjectionMixin,
    ProjectsMixin,
    SourceRemovalMixin,
    SourcesMixin,
    SyncRunsMixin,
    VectorIndexesMixin,
):
    """Async SQLite database layer for Apive."""

    def __init__(
        self,
        db_path: str,
        *,
        document_store: DocumentStore | None = None,
        recovery_points: RecoveryPoints | None = None,
        participants: Sequence[StorageParticipant] | None = None,
        exclusive_owner: bool = False,
        owner_role: str = "command",
        owner_url: str | None = None,
    ) -> None:
        """Describe the database at ``db_path``; ``connect`` opens it.

        ``participants`` take part in the core transactions that change rows
        a module derives from (``apive.storage.participants``); left out, the
        database has those of ``_module_participants``. A module that keeps
        tables of its own in this database migrates them after the core's
        (``StorageParticipant.schema_module``).

        With ``recovery_points``, the data root is guarded: the open database
        holds its data-root lock, pending migrations of any module are refused
        while another Apive process has the data open, an existing database is
        taken as a recovery point before they apply, and the data is refused
        while a restore that stopped part-way has not been run again.
        """
        self.db_path = db_path
        self._document_store = document_store
        self.exclusive_owner = exclusive_owner
        self._owner_role = owner_role
        self._owner_url = owner_url
        self.diagnostic = False
        self.schema_state = "missing"
        self.core_schema_version = 0
        self.manifest_error: str | None = None
        self._manifest: dict = {}
        self._manifest_lock = asyncio.Lock()
        self._index_activation = asyncio.Lock()
        self._recovery_points = recovery_points
        self._data_root_lock: DataRootLock | None = None
        self._db: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        # Whether the database still holds its model settings in the llm_config
        # table, and whether its write-ahead log may still hold the plain-text
        # keys of that table (see translate_llm_config).
        self._holds_llm_config = False
        self._wal_holds_plaintext_keys = False
        self._participants: tuple[StorageParticipant, ...] = (
            self._module_participants() if participants is None else tuple(participants)
        )

    def _module_participants(self) -> tuple[StorageParticipant, ...]:
        """The participants of the modules whose tables this database keeps, when none are passed."""
        return ()

    # Whether opening to migrate removes the Memory tables an earlier release
    # left (``apive.storage.dormant_memory``). A database class whose module
    # owns those tables keeps them.
    removes_memory_tables_of_the_cut = True

    @property
    def schema_modules(self) -> tuple[SchemaModule, ...]:
        """The modules whose tables this database keeps, the core first."""
        return (CORE, *(participant.schema_module for participant in self._participants))

    async def connect(self, *, run_migrations: bool = True) -> None:
        """Prepare the database and open it, or, without ``run_migrations``, open it read-only.

        Preparing applies the pending migrations of the core and then of
        each module (``apive.storage.schema``). Opening issues no DDL: it
        refuses a database whose migrations differ from the release's, a
        newer one before anything is written. When opening fails, the
        connection and the data-root lock are released before the error is
        raised.
        """
        try:
            await self._open(run_migrations=run_migrations)
        except BaseException:
            if self._db is not None:
                await self._db.close()
                self._db = None
            self._release_data_root_lock()
            raise

    def _read_manifest(self) -> dict:
        if self._recovery_points is None:
            return {}
        return (
            manifest.read_manifest(
                self._recovery_points.data_dir,
                module_heads={module.name: module.head for module in self.schema_modules},
            )
            or {}
        )

    @property
    def retained_index_ids(self) -> frozenset[str]:
        return frozenset(self._manifest.get("retained_index_ids", ()))

    async def _active_profile(self) -> dict | None:
        if not await self._table_exists_unlocked("vector_indexes"):
            return None
        rows = await self.db.execute_fetchall("SELECT profile_json FROM vector_indexes WHERE state='active'")
        return json.loads(rows[0][0]) if rows else None

    async def commit_manifest(
        self,
        *,
        increment_generation: bool = False,
        keep_previous_index: bool = False,
        receipt: dict | None = None,
    ) -> None:
        """Publish the current ledger and embedding identity before retiring vector collections."""
        if self._recovery_points is None:
            return
        if self.diagnostic or self._data_root_lock is None:
            raise UpgradeError("A manifest can only be committed by the data owner.")
        async with self._manifest_lock:
            before = self._read_manifest()
            retained = set(before.get("retained_index_ids", ()))
            if keep_previous_index:
                rows = await self.db.execute_fetchall(
                    "SELECT id FROM vector_indexes WHERE state='retired' ORDER BY finished_at DESC, rowid DESC LIMIT 1"
                )
                if rows:
                    retained.add(rows[0][0])
            value = manifest.build_manifest(
                manifest.schema_versions(await self._applied_unlocked()),
                await self._active_profile(),
                generation=before.get("generation", 1) + int(increment_generation),
                receipt=receipt["receipt_id"] if receipt else before.get("last_migration_receipt"),
                retained=retained,
            )
            if receipt is not None:
                await self._finish_receipt(receipt, digest=value["sha256"])
            await asyncio.to_thread(manifest.write_json, self._recovery_points.data_dir / "manifest.json", value)
            self._manifest = value

    async def connect_diagnostic(self) -> None:
        """Hold the shared data lock and read any ledger without changing or preparing it."""
        self.diagnostic = True
        self.schema_state = "missing"
        self.manifest_error = None
        self._manifest = {}
        self.core_schema_version = 0
        path = Path(self.db_path).expanduser()
        try:
            lock = (
                self._recovery_points.lock(role="diagnostics")
                if self._recovery_points is not None
                else DataRootLock(path.with_name(path.name + ".lock"), path.parent)
            )
            if path.exists() or lock.probe().locked_exclusively:
                lock.acquire(exclusive=False)
                self._data_root_lock = lock
            if self._recovery_points is not None:
                try:
                    self._recovery_points.refuse_interrupted_restore()
                except RecoveryPointError:
                    self.schema_state = "interrupted_restore"
                try:
                    self._manifest = self._read_manifest()
                except UpgradeError as exc:
                    self.manifest_error = str(exc)
            if not path.is_file():
                return
            uri = f"{path.resolve().as_uri()}?mode=ro"
            # SQLite may create WAL sidecars even for a read-only open. A
            # checkpointed, locked database needs neither file. A live WAL
            # must always be read, including committed but uncheckpointed rows.
            wal = path.with_name(path.name + "-wal")
            if (not wal.exists() or wal.stat().st_size == 0) and not lock.probe().locked_exclusively:
                uri += "&immutable=1"
            self._db = await _open_aiosqlite_connection(uri, uri=True)
            self.db.row_factory = aiosqlite.Row
            await self.db.execute("PRAGMA query_only = ON")
            ledger_columns = {row[1] for row in await self.db.execute_fetchall("PRAGMA table_info(schema_migrations)")}
            applied = await self._applied_unlocked() if "version" in ledger_columns else {}
            self.core_schema_version = max(applied.get(CORE.name, ()), default=0)
            if self.schema_state == "interrupted_restore":
                return
            from apive.storage import dormant_memory

            if self.core_schema_version < CUT_SCHEMA_VERSION:
                self.schema_state = "below_upgrade_stop"
            elif self.core_schema_version > CORE.head:
                self.schema_state = "newer_than_release"
            elif schema_runner.pending(applied, self.schema_modules) or (
                self.removes_memory_tables_of_the_cut
                and "module" in ledger_columns
                and await dormant_memory.holds_memory_tables(self.db)
            ):
                self.schema_state = "pending_migrations"
            else:
                self.schema_state = "ok"
            if self._manifest:
                if manifest.schema_versions(applied) != self._manifest["module_schemas"]:
                    self.manifest_error = "The data manifest differs from the schema ledger. Run apive backup list."
                elif self.schema_state == "ok" and self._manifest["embedding_profile"] != await self._active_profile():
                    self.manifest_error = "Embedding profile differs from the active index. Run apive reindex --check."
        except BaseException:
            await self.close()
            raise

    async def _open(self, *, run_migrations: bool) -> None:
        path = Path(self.db_path).expanduser()
        self.diagnostic = not run_migrations
        if self._recovery_points is not None:
            self._data_root_lock = self._recovery_points.lock(role=self._owner_role, url=self._owner_url)
            self._data_root_lock.acquire(exclusive=self.exclusive_owner and run_migrations)
            self._recovery_points.refuse_interrupted_restore()
            try:
                self._manifest = self._read_manifest()
            except manifest.CoreSchemaTooNew as exc:
                self._refuse_newer_schema({exc.version})
                raise
        elif self.exclusive_owner and run_migrations:
            self._data_root_lock = DataRootLock(
                path.with_name(path.name + ".lock"), path.parent, role=self._owner_role, url=self._owner_url
            )
            self._data_root_lock.acquire(exclusive=True)
        if run_migrations:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = await _open_aiosqlite_connection(str(path))
        else:
            read_only_uri = f"{path.resolve().as_uri()}?mode=ro"
            self._db = await _open_aiosqlite_connection(read_only_uri, uri=True)
        self._db.row_factory = aiosqlite.Row
        await self._db.create_function("passage_time_key", 1, passage_time_key, deterministic=True)
        await self._db.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        await self._db.execute("PRAGMA foreign_keys = ON")
        applied = await self._refuse_unknown_schema()
        if run_migrations:
            await self._prepare(path, applied)
            applied = await self._applied_unlocked()
        else:
            await self._db.execute("PRAGMA query_only = ON")
        schema_runner.check_heads(applied, self.schema_modules)
        self.schema_state = "ok"
        self.core_schema_version = max(applied[CORE.name])
        self._holds_llm_config = await self._table_exists_unlocked("llm_config")

    async def _prepare(self, path: Path, applied: dict[str, set[int]]) -> None:
        """Apply the pending migrations of every module, behind a recovery point of the data before them."""
        from apive.storage import dormant_memory

        removes_memory = self.removes_memory_tables_of_the_cut and await dormant_memory.holds_memory_tables(self.db)
        recovery_point = None
        if (
            schema_runner.pending(applied, self.schema_modules) or removes_memory
        ) and self._recovery_points is not None:
            assert self._data_root_lock is not None
            self._data_root_lock.acquire(exclusive=True)
            # Another process may have upgraded the data before the lock was free.
            applied = await self._refuse_unknown_schema()
            removes_memory = removes_memory and await dormant_memory.holds_memory_tables(self.db)
            if (
                schema_runner.pending(applied, self.schema_modules) or removes_memory
            ) and await self._holds_tables_unlocked():
                recovery_point = await self._pre_upgrade_recovery_point(applied)
        pending = schema_runner.pending(applied, self.schema_modules)
        operations = []
        if pending:
            operations.append("schema_migrations")
        if removes_memory:
            operations.append("remove_dormant_memory_tables")
        receipt = None
        if operations and self._recovery_points is not None:
            receipt = await manifest.start_receipt(
                self.db, self._manifest, applied, operations, recovery_point.id if recovery_point else None
            )
            # A process exit during the migration must leave the recovery point discoverable.
            await self._finish_receipt(receipt, error=UpgradeError("Migration interrupted before verification."))
        try:
            await self.db.execute_fetchall("PRAGMA journal_mode=WAL")
            if pending:
                try:
                    await asyncio.to_thread(_prepare_file, str(path), self.schema_modules)
                except Exception as exc:
                    error = type(exc) if isinstance(exc, UpgradeError) else MigrationFailed
                    message = (
                        str(exc)
                        if isinstance(exc, UpgradeError)
                        else (f"Preparing the database failed: {type(exc).__name__}: {exc}.")
                    )
                    if recovery_point is not None:
                        message += (
                            f" The data as it was before this upgrade is kept as recovery point "
                            f"{recovery_point.id}; to go back to it, stop Apive and run "
                            f"`apive backup restore {recovery_point.id}`."
                        )
                    raise error(message) from exc
            if removes_memory:
                folder = await dormant_memory.remove_memory_tables(self.db, str(path))
                if folder and receipt:
                    receipt["memory_export_dir"] = str(folder)
            if receipt or not self._manifest or self.exclusive_owner:
                await self.commit_manifest(receipt=receipt)
        except BaseException as exc:
            if receipt:
                await self._finish_receipt(receipt, error=exc)
            raise
        if self._data_root_lock is not None and not self.exclusive_owner:
            self._data_root_lock.acquire(exclusive=False)

    async def _finish_receipt(
        self, receipt: dict, *, error: BaseException | None = None, digest: str | None = None
    ) -> None:
        assert self._recovery_points is not None
        receipt.update(
            status="failed" if error else "succeeded",
            error=str(error) if error else None,
            manifest_sha256_after=digest or self._manifest.get("sha256"),
            to_schemas=manifest.schema_versions(await self._applied_unlocked()),
            counts_after=await manifest.row_counts(self.db),
            finished_at=manifest.timestamp(),
        )
        path = self._recovery_points.data_dir / "receipts" / f"{receipt['receipt_id']}.json"
        await asyncio.to_thread(manifest.write_json, path, receipt)

    async def _refuse_unknown_schema(self) -> dict[str, set[int]]:
        """Read the ledger and refuse a database a newer release migrated or one below the cut, unchanged."""
        applied = await self._applied_unlocked()
        self._refuse_newer_schema(applied.get(CORE.name, set()))
        await self._refuse_below_upgrade_stop(applied.get(CORE.name, set()))
        schema_runner.refuse_unknown(applied, self.schema_modules)
        if applied and self._recovery_points:
            manifest.validate_schemas(
                manifest.schema_versions(applied), module_heads={m.name: m.head for m in self.schema_modules}
            )
        return applied

    def _release_data_root_lock(self) -> None:
        if self._data_root_lock is not None:
            self._data_root_lock.release()
            self._data_root_lock = None

    async def _applied_unlocked(self) -> dict[str, set[int]]:
        """The ledger's versions per module; a database below the cut records no module."""
        if not await self._table_exists_unlocked("schema_migrations"):
            return {}
        async with self.db.execute("PRAGMA table_info(schema_migrations)") as cursor:
            by_module = "module" in {str(row[1]) async for row in cursor}
        sql = (
            "SELECT module, version FROM schema_migrations"
            if by_module
            else "SELECT 'core', version FROM schema_migrations"
        )
        applied: dict[str, set[int]] = {}
        async with self.db.execute(sql) as cursor:
            async for module, version in cursor:
                applied.setdefault(str(module), set()).add(int(version))
        return applied

    async def _holds_tables_unlocked(self) -> bool:
        async with self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1") as cursor:
            return await cursor.fetchone() is not None

    def _refuse_newer_schema(self, applied: set[int]) -> None:
        """Refuse a database a newer release has migrated, naming the recovery point to restore."""
        recorded = max(applied, default=0)
        readable = latest_schema_version()
        if recorded <= readable:
            return
        message = (
            f"The database {self.db_path} has schema {recorded}, written by a newer Apive release. "
            f"This release ({installed_release()}) reads schema {readable} and older, and has not changed it. "
            "Run the newer release again"
        )
        point = None if self._recovery_points is None else self._recovery_points.newest_readable(readable)
        if point is not None:
            message += (
                f", or go back to the data as it was before that upgrade with this release: "
                f"stop Apive and run `apive backup restore {point.id}`. "
                "The restore keeps the current data as a recovery point."
            )
        elif self._recovery_points is not None:
            message += f". No recovery point in {self._recovery_points.directory} holds schema {readable} or older."
        else:
            message += "."
        raise SchemaNewerThanRelease(message)

    async def _refuse_below_upgrade_stop(self, applied: set[int]) -> None:
        """Refuse a database older than the cut, which only a release before it can migrate (OSS ADR 0062)."""
        if applied:
            recorded = max(applied)
        elif await self._holds_tables_unlocked():
            recorded = 0
        else:
            return
        if recorded >= CUT_SCHEMA_VERSION:
            return
        raise SchemaBelowUpgradeStop(
            f"The database {self.db_path} has schema {recorded}. This release ({installed_release()}) opens "
            f"schema {CUT_SCHEMA_VERSION} and newer, and has not changed it. Open it once with Apive 0.4.0b3, "
            f"which brings it to schema {CUT_SCHEMA_VERSION}, then start this release again."
        )

    async def _pre_upgrade_recovery_point(self, applied: dict[str, set[int]]) -> RecoveryPoint:
        """Return the recovery point of the data as it was before this release upgrades it.

        A start that finds an upgrade to the same ledger heads this release
        began and stopped part-way keeps the point taken before it; otherwise
        the data is taken as a new point.
        """
        assert self._recovery_points is not None
        upgrade_to = {module.name: module.head for module in self.schema_modules}
        resumed = await asyncio.to_thread(self._recovery_points.upgrade_in_progress, upgrade_to, installed_release())
        if resumed is not None:
            logger.info("Continuing the upgrade begun after recovery point %s", resumed.id)
            return resumed
        core = max(applied.get(CORE.name, set()), default=0)
        logger.info("Taking a recovery point before upgrading the database to %s", upgrade_to)
        try:
            point = await asyncio.to_thread(self._recovery_points.create, PRE_UPGRADE, upgrade_to=upgrade_to)
        except UpgradeError:
            raise
        except Exception as exc:
            raise UpgradeError(
                f"Apive could not take a recovery point in {self._recovery_points.directory} before "
                f"upgrading the database, which stays at core schema {core}: {exc}"
            ) from exc
        await asyncio.to_thread(self._recovery_points.prune, PRE_UPGRADE)
        return point

    async def _table_exists_unlocked(self, table: str) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def _truncate_wal_unlocked(self, *, wait_for_readers: bool) -> bool:
        """Move the write-ahead log into the database file and empty it.

        Returns whether the log was emptied; a reader on another connection
        prevents it. Waiting for readers takes as long as the busy timeout at
        most. The checkpoint runs on a connection of its own, so waiting never
        holds up a statement of this one.
        """
        wait_s = _BUSY_TIMEOUT_MS / 1000 if wait_for_readers else 0.0
        emptied = await asyncio.to_thread(
            _truncate_write_ahead_log,
            str(Path(self.db_path).expanduser()),
            wait_s=wait_s,
        )
        if emptied:
            self._wal_holds_plaintext_keys = False
        return emptied

    async def take_recovery_point(self, reason: str) -> RecoveryPoint:
        """Hold the data root alone and take a recovery point of the data as it is now.

        For a data migration that rewrites what Sources hold. The data root
        stays held alone until the database is closed, so nothing but this
        process changes the data after the point is taken. Raises
        ``DataRootBusy`` while another Apive process has the data open, and
        ``UpgradeError`` for a database opened without its recovery points.
        """

        if self._recovery_points is None or self._data_root_lock is None:
            raise UpgradeError(f"The database {self.db_path} was opened without its recovery points.")
        self._data_root_lock.acquire(exclusive=True)
        point = await asyncio.to_thread(self._recovery_points.create, reason)
        await asyncio.to_thread(self._recovery_points.prune, reason, keep=frozenset({point.id}))
        return point

    async def close(self) -> None:
        """Close the database connection and release the data-root lock."""
        try:
            if self._db:
                try:
                    if self._wal_holds_plaintext_keys and not self.diagnostic:
                        await self.erase_plaintext_keys()
                finally:
                    await self._db.close()
                    self._db = None
        finally:
            self._release_data_root_lock()

    @property
    def db(self) -> aiosqlite.Connection:
        assert self._db is not None, "Database not connected"
        return self._db

    def is_transient_error(self, error: BaseException) -> bool:
        """Whether an SQLite error may succeed when the work runs again.

        Only a busy or locked database is transient: another connection held
        the lock past the busy timeout. Every other SQLite error, a constraint
        violation or a missing table among them, fails the same way again.
        """

        if not isinstance(error, sqlite3.OperationalError):
            return False
        code = getattr(error, "sqlite_errorcode", None)
        if code is not None:
            return (code & 0xFF) in _TRANSIENT_SQLITE_RESULT_CODES
        return str(error).startswith(_TRANSIENT_SQLITE_MESSAGES)

    @asynccontextmanager
    async def _write_transaction(self) -> AsyncIterator[None]:
        """Hold the write lock for one transaction, which the block commits.

        When the block raises, what it wrote is rolled back and the connection
        is left outside a transaction. A write that is refused part-way, as a
        change to a Memory row is while the vector index is rebuilt, then
        neither keeps the database locked against other connections nor
        leaves its statements to the next commit.
        """
        async with self._write_lock:
            try:
                yield
            except BaseException:
                await self.db.rollback()
                raise


def _prepare_file(path: str, modules: Sequence[SchemaModule]) -> None:
    """Prepare the database at ``path`` on a connection of its own, whose transactions the runner holds."""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA foreign_keys = ON")
        schema_runner.prepare(SqliteDialect(connection), modules, release=installed_release())
    finally:
        connection.close()
