"""The SQLite ``Database``: connection lifecycle, migration runner and write transactions."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Sequence

import aiosqlite

from apive.storage import passages as passage_rows
from apive.storage.document_store import DocumentStore
from apive.storage.participants import StorageParticipant
from apive.storage.memory_records.evidence import (
    EVIDENCE_UNIT_SUPPORT_SCOPE,
)
from apive.storage.recovery_points import (
    PRE_UPGRADE,
    DataRootLock,
    RecoveryPoint,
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
from apive.storage.database.memory.audit import MemoryAuditMixin
from apive.storage.database.memory.derivation import MemoryDerivationMixin
from apive.storage.database.memory.entities import EntitiesMixin
from apive.storage.database.memory.evidence import MemoryEvidenceMixin
from apive.storage.database.memory.lifecycle import MemoryLifecycleMixin
from apive.storage.database.memory.memories import MemoriesMixin
from apive.storage.database.memory.participant import MemoryStorageParticipant
from apive.storage.database.memory.memory_sources import MemorySourcesMixin
from apive.storage.database.memory.relation_discovery import RelationDiscoveryMixin
from apive.storage.database.memory.relations import MemoryRelationsMixin
from apive.storage.database.memory.reviews import MemoryReviewsMixin
from apive.storage.database.memory.support import MemorySupportMixin
from apive.storage.database.migration_steps import MigrationStepsMixin
from apive.storage.database import migrations as schema_migrations
from apive.storage.database.migrations import (
    _SOURCE_PASSAGES_MIGRATION,
    MigrationFailed,
    SchemaNewerThanRelease,
    _pending_migration_versions,
    latest_schema_version,
)
from apive.storage.database.model_bindings import ModelBindingsMixin
from apive.storage.database.projection import ProjectionMixin
from apive.storage.database.projects import ProjectsMixin
from apive.storage.database.rows import (
    _BUSY_TIMEOUT_MS,
    _TRANSIENT_SQLITE_MESSAGES,
    _TRANSIENT_SQLITE_RESULT_CODES,
    REFERENCE_SCOPED_SUPPORT_UNSUPPORTED_MESSAGE,
    _now_iso,
    _open_aiosqlite_connection,
    _truncate_write_ahead_log,
)
from apive.storage.database.schema import (
    _REINDEX_WRITE_REFUSAL_TRIGGERS,
    SCHEMA,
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
    MemoryAuditMixin,
    MemoryDerivationMixin,
    EntitiesMixin,
    MemoryEvidenceMixin,
    MemoryLifecycleMixin,
    MemoriesMixin,
    MemorySourcesMixin,
    RelationDiscoveryMixin,
    MemoryRelationsMixin,
    MemoryReviewsMixin,
    MemorySupportMixin,
    MigrationStepsMixin,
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
    ) -> None:
        """Describe the database at ``db_path``; ``connect`` opens it.

        ``participants`` take part in the core transactions that change rows
        a module derives from (``apive.storage.participants``). Left out, the
        database has the Memory participant, while the Memory tables are part
        of this database.

        With ``recovery_points``, the data root is guarded: the open database
        holds its data-root lock, pending migrations are refused while another
        Apive process has the data open, an existing database is taken as a
        recovery point before they apply, and the data is refused while a
        restore that stopped part-way has not been run again.
        """
        self.db_path = db_path
        self._document_store = document_store
        self._recovery_points = recovery_points
        self._data_root_lock: DataRootLock | None = None
        self._db: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        # Whether the database still holds its model settings in the llm_config
        # table, and whether its write-ahead log may still hold the plain-text
        # keys of that table (see translate_llm_config).
        self._holds_llm_config = False
        self._wal_holds_plaintext_keys = False
        # A database opened read-only keeps the schema it has, which may have
        # no record of vector indexes; it then has no index in use.
        self._records_vector_indexes = True
        self._participants: tuple[StorageParticipant, ...] = (
            (MemoryStorageParticipant(self),) if participants is None else tuple(participants)
        )

    async def connect(self, *, run_migrations: bool = True) -> None:
        """Open the database, optionally in a non-mutating evaluation mode.

        A database that records a migration newer than this release knows is
        refused before anything is written. When opening fails, the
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

    async def _open(self, *, run_migrations: bool) -> None:
        path = Path(self.db_path).expanduser()
        if run_migrations:
            path.parent.mkdir(parents=True, exist_ok=True)
            if self._recovery_points is not None:
                self._data_root_lock = self._recovery_points.lock()
                self._data_root_lock.acquire(exclusive=False)
                self._recovery_points.refuse_interrupted_restore()
            self._db = await _open_aiosqlite_connection(str(path))
        else:
            read_only_uri = f"{path.resolve().as_uri()}?mode=ro"
            self._db = await _open_aiosqlite_connection(read_only_uri, uri=True)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        await self._db.execute("PRAGMA foreign_keys = ON")
        applied = await self._applied_migration_versions_unlocked()
        self._refuse_newer_schema(applied)
        if not run_migrations:
            await self._db.execute("PRAGMA query_only = ON")
            await self._assert_evidence_unit_support_marker()
            self._holds_llm_config = await self._table_exists_unlocked("llm_config")
            self._records_vector_indexes = await self._table_exists_unlocked("vector_indexes")
            return
        await self._refuse_reference_scoped_support_unlocked()
        recovery_point = None
        if _pending_migration_versions(applied) and self._data_root_lock is not None:
            self._data_root_lock.acquire(exclusive=True)
            # Another process may have applied them before the lock was free.
            applied = await self._applied_migration_versions_unlocked()
            self._refuse_newer_schema(applied)
            if _pending_migration_versions(applied) and await self._holds_tables_unlocked():
                recovery_point = await self._pre_upgrade_recovery_point(applied)
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.executescript(SCHEMA)
        await self._run_migrations(recovery_point=recovery_point)
        for trigger in _REINDEX_WRITE_REFUSAL_TRIGGERS:
            await self._db.execute(trigger)
        await self._assert_memory_source_ids_resolved()
        await self._assert_evidence_unit_support_marker()
        await self._db.commit()
        if self._data_root_lock is not None:
            self._data_root_lock.acquire(exclusive=False)
        self._holds_llm_config = await self._table_exists_unlocked("llm_config")

    def _release_data_root_lock(self) -> None:
        if self._data_root_lock is not None:
            self._data_root_lock.release()
            self._data_root_lock = None

    async def _applied_migration_versions_unlocked(self) -> set[int]:
        if not await self._table_exists_unlocked("schema_migrations"):
            return set()
        async with self.db.execute("PRAGMA table_info(schema_migrations)") as cursor:
            by_module = "module" in {str(row[1]) async for row in cursor}
        # A module's entries are its own ledger, which the core neither reads
        # nor treats as a newer schema (OSS ADR 0062).
        sql = "SELECT version FROM schema_migrations" + (" WHERE module = 'core'" if by_module else "")
        async with self.db.execute(sql) as cursor:
            return {int(row[0]) async for row in cursor}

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
            message += (
                f". No recovery point in {self._recovery_points.directory} holds schema {readable} or older."
            )
        else:
            message += "."
        raise SchemaNewerThanRelease(message)

    async def _pre_upgrade_recovery_point(self, applied: set[int]) -> RecoveryPoint:
        """Return the recovery point of the data as it was before this release upgrades it.

        A start that finds an upgrade this release began and stopped part-way
        keeps the point taken before it; otherwise the data is taken as a new
        point.
        """
        assert self._recovery_points is not None
        resumed = await asyncio.to_thread(
            self._recovery_points.upgrade_in_progress,
            max(applied, default=0),
            installed_release(),
        )
        if resumed is not None:
            logger.info("Continuing the upgrade begun after recovery point %s", resumed.id)
            return resumed
        logger.info(
            "Taking a recovery point of schema %d before upgrading it to schema %d",
            max(applied, default=0),
            latest_schema_version(),
        )
        try:
            point = await asyncio.to_thread(self._recovery_points.create, PRE_UPGRADE)
        except UpgradeError:
            raise
        except Exception as exc:
            raise UpgradeError(
                f"Apive could not take a recovery point in {self._recovery_points.directory} before "
                f"upgrading the database, which stays at schema {max(applied, default=0)}: {exc}"
            ) from exc
        await asyncio.to_thread(self._recovery_points.prune, PRE_UPGRADE)
        return point

    async def _table_exists_unlocked(self, table: str) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def _support_scope_marker_unlocked(self) -> str | None:
        if not await self._table_exists_unlocked("system_contract_markers"):
            return None
        async with self.db.execute(
            """SELECT marker_value FROM system_contract_markers
               WHERE marker_key = 'support_scope_version'"""
        ) as cursor:
            row = await cursor.fetchone()
        return None if row is None else str(row["marker_value"])

    async def _assert_evidence_unit_support_marker(self) -> None:
        """Refuse to serve a workspace whose Support is not Evidence Unit scoped."""

        marker = await self._support_scope_marker_unlocked()
        if marker != EVIDENCE_UNIT_SUPPORT_SCOPE:
            raise RuntimeError(
                f"support_scope_version marker is {marker!r}; this Apive version "
                f"requires {EVIDENCE_UNIT_SUPPORT_SCOPE!r}"
            )

    async def _refuse_reference_scoped_support_unlocked(self) -> None:
        """Refuse a workspace holding reference-scoped Support before changing its schema."""

        if await self._support_scope_marker_unlocked() == EVIDENCE_UNIT_SUPPORT_SCOPE:
            return
        if not await self._table_exists_unlocked("memory_support_assertions"):
            return
        async with self.db.execute("SELECT 1 FROM memory_support_assertions LIMIT 1") as cursor:
            if await cursor.fetchone() is not None:
                raise RuntimeError(REFERENCE_SCOPED_SUPPORT_UNSUPPORTED_MESSAGE)

    async def _run_migrations(self, *, recovery_point: RecoveryPoint | None = None) -> None:
        """Apply the pending schema migrations, each in a transaction of its own.

        A migration that fails is rolled back with everything it wrote, and
        the error names it and the schema the database stays at. A process
        stopped part-way through a migration leaves the same state: SQLite
        discards the uncommitted transaction, and the next start applies the
        migration again from the beginning. ``recovery_point`` is the point
        taken before these migrations, which the error names for a restore.
        """
        applied = await self._applied_migration_versions_unlocked()
        for version, description, statements in schema_migrations.MIGRATIONS:
            if version in applied:
                continue
            without_foreign_keys = version in schema_migrations._MIGRATIONS_WITHOUT_FOREIGN_KEYS
            if without_foreign_keys:
                await self.db.execute("PRAGMA foreign_keys = OFF")
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                try:
                    await self._apply_migration_unlocked(version, statements)
                    await self.db.execute(
                        "INSERT INTO schema_migrations (version, description, applied_at) VALUES (?, ?, ?)",
                        (version, description, _now_iso()),
                    )
                    await self.db.commit()
                except BaseException as exc:
                    await self.db.rollback()
                    if not isinstance(exc, Exception):
                        raise
                    message = (
                        f"Migration {version} ({description}) failed and was rolled back; the database "
                        f"stays at schema {max(applied, default=0)}. {type(exc).__name__}: {exc}."
                    )
                    if recovery_point is not None:
                        message += (
                            f" The data as it was before this upgrade is kept as recovery point "
                            f"{recovery_point.id}; to go back to it, stop Apive and run "
                            f"`apive backup restore {recovery_point.id}`."
                        )
                    raise MigrationFailed(message) from exc
            finally:
                if without_foreign_keys:
                    await self.db.execute("PRAGMA foreign_keys = ON")
                    async with self.db.execute("PRAGMA foreign_keys") as cursor:
                        foreign_keys = await cursor.fetchone()
                    if not foreign_keys or int(foreign_keys[0]) != 1:
                        raise RuntimeError("failed to restore SQLite foreign key enforcement")
            applied.add(version)
            logger.info("Applied migration %d: %s", version, description)
        await self._assert_memory_source_ids_resolved()

    async def _apply_migration_unlocked(self, version: int, statements: Sequence[str]) -> None:
        """Run one migration's statements and data steps inside the transaction the runner holds."""
        if version == 66:
            await self._assert_memory_source_ids_resolved()
        if version == 53:
            async with self.db.execute("PRAGMA table_info(memories)") as cursor:
                memory_columns = {str(row[1]) async for row in cursor}
            if "memory_level" in memory_columns:
                async with self.db.execute("SELECT id FROM memories WHERE memory_level = 'consolidated'") as cursor:
                    consolidated_memory_ids = [str(row[0]) async for row in cursor]
                for memory_id in consolidated_memory_ids:
                    # At this schema an Agent Knowledge claim may still name the Memory.
                    await self.db.execute(
                        """DELETE FROM agent_claim_citations
                           WHERE claim_id IN (SELECT id FROM agent_claims WHERE memory_id = ?)""",
                        (memory_id,),
                    )
                    await self.db.execute("DELETE FROM agent_claims WHERE memory_id = ?", (memory_id,))
                    await self._purge_memory_unlocked(memory_id)
        if version == 79:
            await self._migrate_agent_runtime_event_v3_unlocked()
        if version == 122:
            await self._name_teams_units_as_conversation_units_unlocked()
        if version == 124:
            await self._bound_teams_initial_history_unlocked()
        if version == 131:
            await self._retire_agent_session_sources_unlocked()
        if version == 133:
            await self._name_jira_auth_modes_unlocked()
        if version == 135:
            await self._remove_replaced_pages_sources_unlocked()
        for sql in statements:
            try:
                await self.db.execute(sql)
            except Exception as e:
                message = str(e).lower()
                legacy_scope_backfill = version == 15 and "no such column" in message and "scope" in sql.lower()
                if "duplicate column" in message or legacy_scope_backfill:
                    logger.debug(
                        "Migration %d: expected-absent column on this DB, skipping: %s",
                        version,
                        sql,
                    )
                else:
                    raise
        if version == 53:
            await self._drop_columns_if_present_unlocked("memories", "curation_cluster_id", "memory_level")
        if version == 96:
            await self._drop_columns_if_present_unlocked("memories", "contradiction_count")
        if version == 106:
            await self._drop_columns_if_present_unlocked("cross_document_relations", "reason")
        if version == 105:
            superseded = await self._remove_source_activity_epoch_unlocked()
            logger.info("Superseded %d unapplied derivations staged with a Source activity epoch", superseded)
        if version == 123:
            await self._drop_columns_if_present_unlocked("source_sync_snapshot_manifests", "scope_attestations_json")
        if version == 107:
            await self._drop_columns_if_present_unlocked("memories", "confidence")
            await self._drop_columns_if_present_unlocked("agent_claims", "confidence")
        if version == 121:
            await self._drop_columns_if_present_unlocked("memories", "extraction_context")
        if version == 26:
            await self._backfill_relation_run_snapshot_audit()
        if version in (30, 31, 66):
            await self._rebuild_memory_metadata_fts_unlocked()
        if version == 42:
            await self._migrate_source_access_policy_unlocked()
        if version == 45:
            await self._partition_legacy_agent_session_sources_unlocked()
        if version == 88:
            profile_report = await self._backfill_evidence_representation_profiles_unlocked()
            logger.info(
                "Evidence profile backfill scanned=%d backfilled=%d unresolved=%d",
                profile_report.scanned_revision_count,
                profile_report.backfilled_revision_count,
                len(profile_report.unresolved_revision_ids),
            )
            if profile_report.unresolved_revision_ids:
                logger.warning(
                    "Evidence profile backfill left %d revisions unselectable; "
                    "run the report method for exact revision ids",
                    len(profile_report.unresolved_revision_ids),
                )
        if version == 90:
            await self._backfill_evidence_context_associations_unlocked()
        if version == 102:
            classified = await self._classify_jira_changelog_revisions_unlocked()
            logger.info("Classified %d stored Jira changelog revisions", classified)
        if version == 103:
            superseded = await self._supersede_stored_input_reprocess_derivations_unlocked()
            logger.info("Superseded %d unapplied reprocess derivations staged from stored input", superseded)
        if version == 111:
            deactivated = await self._deactivate_context_without_declared_reply_unlocked()
            logger.info("Deactivated %d Context associations without a declared reply", deactivated)
        if version == 104:
            recorded = await self._move_stored_input_to_source_units_unlocked()
            logger.info("Recorded the stored input of %d current Source Unit revisions", recorded)
        if version == 115:
            rebuilt = await self._rebuild_all_memory_fts_unlocked()
            logger.info("Rebuilt the FTS5 rows of %d Memories", rebuilt)
        if version == _SOURCE_PASSAGES_MIGRATION:
            titled = await passage_rows.record_unit_titles_from_projection_runs(self.db)
            logger.info("Recorded the current title of %d Source Units", titled)
        if version == 137:
            await self._split_vector_index_collections_unlocked()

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
        if self._db:
            if self._wal_holds_plaintext_keys:
                await self.erase_plaintext_keys()
            await self._db.close()
            self._db = None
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

