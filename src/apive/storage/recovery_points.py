"""Verified recovery bundles and exclusive ownership of the stores they protect."""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tomllib
import uuid
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from apive.release import installed_version
from apive.storage.manifest import (
    MINIMUM_COMPATIBLE_RELEASE,
    UpgradeError,
    build_manifest,
    read_manifest,
    require_release,
    sync_directory,
    timestamp,
    validate_schemas,
    write_json,
)

try:
    import msvcrt
except ImportError:
    msvcrt = None

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

if TYPE_CHECKING:
    from apive.config import AppConfig

logger = logging.getLogger(__name__)

__all__ = [
    "BACKUPS_DIRECTORY",
    "DataRootBusy",
    "DataRootLock",
    "MANUAL",
    "PRE_UPDATE",
    "LockProbe",
    "PRE_MIGRATION",
    "PRE_RESTORE",
    "PRE_UPGRADE",
    "RETAINED_RECOVERY_POINTS",
    "RecoveryPoint",
    "RecoveryPointError",
    "RecoveryPoints",
    "RestoreResult",
    "UpgradeError",
    "installed_release",
]

BACKUPS_DIRECTORY = "backups"
PRE_UPGRADE = "pre-upgrade"
PRE_RESTORE = "pre-restore"
PRE_MIGRATION = "pre-migration"
RETAINED_RECOVERY_POINTS = 3

MANUAL = "manual"
PRE_UPDATE = "pre-update"
_MANIFEST_FILE = "manifest.json"
_DATABASE_FILE = "apive.db"
_VECTORS_DIRECTORY = "chroma"
_MANIFEST_FORMAT = 2
_PARTIAL_PREFIX = ".partial-"
_RESTORE_IN_PROGRESS_FILE = ".restore-in-progress.json"
_REASONS = (PRE_UPGRADE, PRE_RESTORE, PRE_MIGRATION, PRE_UPDATE, MANUAL)


class DataRootBusy(UpgradeError):
    """Another Apive process has the data open."""


class RecoveryPointError(UpgradeError):
    """A recovery point is missing, damaged, or cannot be restored by this release."""


def installed_release() -> str:
    return installed_version()


@dataclass(frozen=True)
class RecoveryPoint:
    """One complete recovery point, as its manifest describes it."""

    id: str
    path: Path
    reason: str
    created_at: datetime
    schema_version: int
    taken_by_release: str
    database_sha256: str
    includes_vectors: bool
    upgrade_to: dict[str, int] | None = None
    """For a point taken before an upgrade, the ledger heads of every module the upgrade brings the data to."""
    format: int = 1
    includes_documents: bool = False

    @property
    def database_path(self) -> Path:
        return self.path / _DATABASE_FILE

    @property
    def vectors_path(self) -> Path | None:
        return self.path / _VECTORS_DIRECTORY if self.includes_vectors else None

    @property
    def documents_path(self) -> Path | None:
        return self.path / "documents" if self.includes_documents else None

    def size_bytes(self) -> int:
        return sum(entry.stat().st_size for entry in self.path.rglob("*") if entry.is_file())


@dataclass(frozen=True)
class RestoreResult:
    restored: RecoveryPoint
    replaced: RecoveryPoint | None


@dataclass(frozen=True)
class LockProbe:
    locked_exclusively: bool
    locked_shared: bool
    owner: dict | None


class _Overlapped(ctypes.Structure):
    _fields_ = [
        ("internal", ctypes.c_size_t),
        ("internal_high", ctypes.c_size_t),
        ("offset", ctypes.c_uint32),
        ("offset_high", ctypes.c_uint32),
        ("event", ctypes.c_void_p),
    ]


def _file_lock(fd: int, *, exclusive: bool = False, unlock: bool = False) -> None:
    if fcntl is not None:
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(fd, fcntl.LOCK_UN if unlock else operation | fcntl.LOCK_NB)
        return
    if msvcrt is None:
        raise RuntimeError("No supported OS file-locking mechanism is available for DataRootLock")
    kernel = getattr(getattr(ctypes, "windll", None), "kernel32", None)
    if not hasattr(kernel, "LockFileEx") or not hasattr(kernel, "UnlockFileEx"):
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError from exc
        return
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
    offset = _Overlapped()
    if unlock:
        ok = kernel.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(offset))
    else:
        # LOCKFILE_FAIL_IMMEDIATELY and, for writers, LOCKFILE_EXCLUSIVE_LOCK.
        ok = kernel.LockFileEx(handle, 3 if exclusive else 1, 0, 1, 0, ctypes.byref(offset))
    if not ok:
        raise BlockingIOError


class DataRootLock:
    """Hold every store of an installation in canonical path order."""

    def __init__(
        self,
        path: Path,
        data_root: Path,
        *,
        additional: tuple[Path, ...] = (),
        role: str = "command",
        url: str | None = None,
    ) -> None:
        self._data_root = data_root
        self._path = self._lock_path(path)
        self.paths = tuple(sorted({self._path, *(self._lock_path(entry) for entry in additional)}))
        self._owner_path = self._path.with_name(self._path.name + ".owner")
        self._role, self._url = role, url
        self._handles: list[int] = []
        self._mode: Literal["none", "shared", "exclusive"] = "none"

    @staticmethod
    def _lock_path(path: Path) -> Path:
        if path.is_symlink():
            raise UpgradeError(f"Refusing a symbolic link at the lock path {path}.")
        return path.parent.resolve() / path.name

    def _owner(self) -> dict | None:
        if self._owner_path.is_symlink():
            return None
        try:
            owner = json.loads(self._owner_path.read_text(encoding="utf-8"))
            if isinstance(owner, dict):
                return {key: owner.get(key) for key in ("pid", "role", "started_at", "release", "url")}
            return None
        except (OSError, ValueError):
            return None

    def probe(self) -> LockProbe:
        """Inspect existing lock files without creating paths or publishing an owner."""
        exclusive = shared = primary_busy = False
        for path in self.paths:
            try:
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except FileNotFoundError:
                continue
            try:
                try:
                    _file_lock(fd, exclusive=True)
                except BlockingIOError:
                    try:
                        _file_lock(fd, exclusive=False)
                    except BlockingIOError:
                        exclusive = True
                        if path == self._path:
                            primary_busy = True
                        continue
                    shared = True
                _file_lock(fd, unlock=True)
            finally:
                os.close(fd)
        return LockProbe(exclusive, shared, self._owner() if primary_busy else None)

    def acquire(self, *, exclusive: bool) -> None:
        mode = "exclusive" if exclusive else "shared"
        if self._mode == mode:
            return
        if self._mode == "exclusive":
            self._owner_path.unlink(missing_ok=True)
        try:
            for position, path in enumerate(self.paths):
                if self._mode == "none":
                    path.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
                    try:
                        _file_lock(fd, exclusive=exclusive)
                    except BaseException:
                        os.close(fd)
                        raise
                    self._handles.append(fd)
                else:
                    fd = self._handles[position]
                    if fcntl is None:
                        _file_lock(fd, unlock=True)
                    try:
                        _file_lock(fd, exclusive=exclusive)
                    except BaseException:
                        os.close(self._handles.pop(position))
                        raise
            self._mode = mode
            if exclusive:
                write_json(
                    self._owner_path,
                    {
                        "pid": os.getpid(),
                        "role": self._role,
                        "started_at": timestamp(),
                        "release": installed_release(),
                        "url": self._url,
                    },
                )
        except BaseException as exc:
            # A failed conversion can leave handles in different modes.
            self._mode = "none"
            self.release()
            if not isinstance(exc, BlockingIOError):
                raise
            owner = self._owner()
            detail = f" ({owner.get('role')}, pid {owner.get('pid')})" if owner else ""
            raise DataRootBusy(
                f"Another Apive process has the data in {self._data_root} open{detail}. "
                "Stop the Apive server and every other apive command using this data, then try again."
            ) from None

    def release(self) -> None:
        try:
            if self._mode == "exclusive":
                self._owner_path.unlink(missing_ok=True)
        finally:
            while self._handles:
                fd = self._handles.pop()
                try:
                    _file_lock(fd, unlock=True)
                except OSError:
                    logger.warning("Releasing data lock by closing the file handle")
                finally:
                    os.close(fd)
            self._mode = "none"


class RecoveryPoints:
    """The recovery points of one data root, and the restore that puts one back."""

    def __init__(
        self,
        directory: Path,
        *,
        db_path: Path,
        chroma_path: Path,
        docs_path: Path | None = None,
        data_dir: Path | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.directory = directory
        self._db_path = db_path
        self._chroma_path = chroma_path
        self._docs_path = docs_path
        self.data_dir = data_dir or directory.parent
        self._config_path = config_path or self.data_dir / "config.toml"

    @classmethod
    def for_config(cls, config: "AppConfig") -> "RecoveryPoints":
        from apive.paths import resolve_paths

        data_dir = Path(config.base_dir).expanduser()
        paths = resolve_paths()
        return cls(
            Path(config.base_dir).expanduser() / BACKUPS_DIRECTORY,
            db_path=Path(config.storage.db_path).expanduser(),
            chroma_path=Path(config.storage.chroma_path).expanduser(),
            docs_path=Path(config.storage.docs_path).expanduser(),
            data_dir=data_dir,
            config_path=config.config_path or (paths.config_path if data_dir == paths.data_dir else None),
        )

    def lock(self, *, role: str = "command", url: str | None = None) -> DataRootLock:
        secondary = []
        for label, location in (("chroma", self._chroma_path), ("docs", self._docs_path)):
            if location is not None:
                path = location.resolve()
                digest = hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()[:12]
                secondary.append(path.parent / f".apive-{label}-{digest}.lock")
        db_path = self._db_path.resolve()
        return DataRootLock(
            db_path.with_name(f"{db_path.name}.lock"), self.data_dir, additional=tuple(secondary), role=role, url=url
        )

    # ------------------------------------------------------------------
    # Taking and listing
    # ------------------------------------------------------------------

    def _check_layout(self) -> None:
        from apive.paths import resolve_paths

        if self._db_path.is_symlink():
            raise RecoveryPointError("Set the database path to its real location before backing up or restoring.")
        paths = [self.directory.resolve(), self._db_path.resolve(), self._chroma_path.resolve()]
        if self._docs_path:
            paths.append(self._docs_path.resolve())
        secrets = self.data_dir.resolve() / "secrets"
        key_file = resolve_paths(self.data_dir).secret_key_path.resolve()
        for store in paths[2:]:
            if (
                store.is_relative_to(secrets)
                or secrets.is_relative_to(store)
                or key_file.is_relative_to(store)
                or self._config_path.resolve().is_relative_to(store)
            ):
                raise RecoveryPointError(f"Keep configuration and secret keys outside storage directory {store}.")
        for index, path in enumerate(paths):
            for other in paths[index + 1 :]:
                if path.is_relative_to(other) or other.is_relative_to(path):
                    raise RecoveryPointError(f"Recovery requires separate storage paths. Check {path} and {other}.")

    def create(self, reason: str, *, upgrade_to: Mapping[str, int] | None = None) -> RecoveryPoint:
        """Take a recovery point of the database and vector store as they are now.

        ``upgrade_to`` names the ledger heads of every module the upgrade
        about to run brings the data to, so a start that finds that upgrade
        unfinished keeps this point (``upgrade_in_progress``).

        The caller holds the data-root lock exclusively, so nothing writes the
        data while it is copied, and no other point is being taken: what an
        interrupted one left in the staging area is removed first.
        """
        if reason not in _REASONS:
            raise ValueError(f"unknown recovery point reason: {reason}")
        if reason in (MANUAL, PRE_UPDATE):
            read_manifest(self.data_dir)
        self.refuse_interrupted_restore()
        if not self._db_path.is_file():
            raise RecoveryPointError(f"No database at {self._db_path}. Run apive init first.")
        self._check_layout()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        for leftover in self.directory.glob(f"{_PARTIAL_PREFIX}*"):
            shutil.rmtree(leftover, ignore_errors=True)
        created_at = datetime.now(timezone.utc)
        staging = self.directory / f"{_PARTIAL_PREFIX}{uuid.uuid4().hex}"
        staging.mkdir(mode=0o700)
        try:
            database_copy = staging / _DATABASE_FILE
            _snapshot_database(self._db_path, database_copy)
            schemas, _ = _database_identity(database_copy)
            if reason in (MANUAL, PRE_UPDATE):
                validate_schemas(schemas)
            schema_version = schemas.get("core", 0)
            vectors = _snapshot_tree(self._chroma_path, staging, _VECTORS_DIRECTORY)
            documents = _snapshot_tree(self._docs_path, staging, "documents")
            release = installed_release()
            manifest = {
                "format": _MANIFEST_FORMAT,
                "reason": reason,
                "created_at": created_at.isoformat(),
                "schema_version": schema_version,
                "taken_by_release": release,
                "database": {"file": _DATABASE_FILE, "sha256": _sha256(database_copy)},
                "module_schemas": schemas,
                "minimum_compatible_release": MINIMUM_COMPATIBLE_RELEASE,
                "vectors": vectors,
                "documents": documents,
                "chroma_manifest_sha256": vectors["sha256"] if vectors else None,
                "documents_manifest_sha256": documents["sha256"] if documents else None,
                "metadata": _copy_metadata(self.data_dir, self._config_path, staging),
                "upgrade_to": dict(upgrade_to) if upgrade_to is not None else None,
            }
            write_json(staging / _MANIFEST_FILE, manifest)
            final = self._available_path(reason, created_at, schema_version, release)
            staging.rename(final)
            sync_directory(self.directory)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        point = _read_point(final)
        logger.info("Took recovery point %s in %s", point.id, self.directory)
        return point

    def list(self) -> list[RecoveryPoint]:
        """Return the complete recovery points, newest first."""
        if not self.directory.is_dir():
            return []
        points = []
        for entry in self.directory.iterdir():
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                continue
            try:
                points.append(_read_point(entry))
            except RecoveryPointError as exc:
                logger.warning("Skipping %s: %s", entry, exc)
        return sorted(points, key=lambda point: point.created_at, reverse=True)

    def get(self, point_id: str) -> RecoveryPoint:
        for point in self.list():
            if point.id == point_id:
                return point
        raise RecoveryPointError(
            f"There is no recovery point {point_id!r} in {self.directory}. Run `apive backup list` to see them."
        )

    def newest_readable(self, schema_version: int) -> RecoveryPoint | None:
        """Return the newest recovery point holding ``schema_version`` or an older schema."""
        return next((point for point in self.list() if point.schema_version <= schema_version), None)

    def upgrade_in_progress(self, upgrade_to: Mapping[str, int], release: str) -> RecoveryPoint | None:
        """Return the point taken before an upgrade ``release`` began to ``upgrade_to`` and has not finished.

        That is the newest recovery point when ``release`` took it before an
        upgrade to the same ledger heads: an earlier start of ``release``
        applied some of those migrations, of any module, and stopped at a
        later one. The point still holds the data as it was before that
        upgrade. An upgrade to other heads, such as a module's migrations
        after the core's, takes a point of its own.
        """
        points = self.list()
        if not points:
            return None
        newest = points[0]
        if (
            newest.reason == PRE_UPGRADE
            and newest.taken_by_release == release
            and newest.upgrade_to == dict(upgrade_to)
        ):
            return newest
        return None

    def prune(self, reason: str, *, keep: frozenset[str] = frozenset()) -> list[str]:
        """Delete the points of ``reason`` past what is retained; return their ids.

        Of ``pre-upgrade`` points, the newest of each of the
        ``RETAINED_RECOVERY_POINTS`` most recent schema versions is retained;
        of ``pre-restore``, ``pre-migration`` and ``pre-update`` points, the newest
        ``RETAINED_RECOVERY_POINTS``.
        The points named in ``keep`` are kept as well.
        """
        if reason == MANUAL:
            return []
        same_reason = [point for point in self.list() if point.reason == reason]
        retained: set[str] = set()
        if reason == PRE_UPGRADE:
            schemas: set[int] = set()
            for point in same_reason:
                if point.schema_version not in schemas and len(schemas) < RETAINED_RECOVERY_POINTS:
                    schemas.add(point.schema_version)
                    retained.add(point.id)
        else:
            retained = {point.id for point in same_reason[:RETAINED_RECOVERY_POINTS]}
        removed = []
        for point in same_reason:
            if point.id in retained or point.id in keep:
                continue
            shutil.rmtree(point.path)
            removed.append(point.id)
            logger.info("Deleted recovery point %s", point.id)
        return removed

    # ------------------------------------------------------------------
    # Restoring
    # ------------------------------------------------------------------

    def check_restore(self, point_id: str, *, readable_schema_version: int) -> RecoveryPoint:
        """Verify the complete replacement, including the space needed to keep the live data."""
        lock = self.lock(role="restore-check")
        lock.acquire(exclusive=True)
        try:
            return self.verify_point(point_id, readable_schema_version=readable_schema_version)
        finally:
            lock.release()

    def verify_point(self, point_id: str, *, readable_schema_version: int) -> RecoveryPoint:
        """Verify restore compatibility while the caller holds the exclusive data-root lock."""
        return self._verified_point(point_id, readable_schema_version)

    def _verified_point(self, point_id: str, readable_schema_version: int) -> RecoveryPoint:
        self._check_layout()
        point = self.get(point_id)
        if point.schema_version > readable_schema_version:
            raise RecoveryPointError(
                f"Recovery point {point.id} holds schema {point.schema_version}; this release reads schema "
                f"{readable_schema_version} and older. Restore it with Apive {point.taken_by_release} or newer."
            )
        try:
            bundle = json.loads((point.path / _MANIFEST_FILE).read_text(encoding="utf-8"))
            if (
                point.database_path.is_symlink()
                or bundle["database"]["file"] != _DATABASE_FILE
                or _sha256(point.database_path) != point.database_sha256
            ):
                raise RecoveryPointError(
                    f"The database copy in recovery point {point.id} does not match the digest in its manifest; "
                    "it is damaged and is not restored."
                )
            _quick_check(point.database_path)
            schemas, _ = _database_identity(point.database_path)
            validate_schemas(schemas)
            if schemas["core"] != point.schema_version:
                raise RecoveryPointError("The schema version in the bundle does not match its database.")
            if point.format == 2:
                require_release(bundle["minimum_compatible_release"])
                if schemas != bundle["module_schemas"]:
                    raise RecoveryPointError("The module schemas in the bundle do not match its database.")
                _verify_tree(point, bundle, "vectors", "chroma")
                _verify_tree(point, bundle, "documents", "documents")
                if point.includes_documents and self._docs_path is None:
                    raise RecoveryPointError("Configure the document store before restoring this backup.")
                metadata = bundle.get("metadata", {})
                if not isinstance(metadata, dict):
                    raise RecoveryPointError("Invalid recovery point metadata.")
                for key, digest in metadata.items():
                    if key not in {"data_manifest.json", "config.toml", "key-backend.json"}:
                        raise RecoveryPointError("Unknown metadata file in recovery point.")
                    if (point.path / key).is_symlink() or _sha256(point.path / key) != digest:
                        raise RecoveryPointError(f"Damaged metadata file {key} in recovery point {point.id}.")
                read_manifest(point.path, filename="data_manifest.json")
            elif point.format == 1:
                require_release(bundle.get("minimum_compatible_release", MINIMUM_COMPATIBLE_RELEASE))
                if point.vectors_path:
                    if bundle["vectors"] != {"directory": _VECTORS_DIRECTORY}:
                        raise RecoveryPointError("Invalid vector directory in legacy recovery point.")
                    _tree_hashes(point.vectors_path)
            else:
                raise RecoveryPointError(f"Unsupported recovery point format {point.format}.")
        except RecoveryPointError:
            raise
        except (OSError, TypeError, KeyError, ValueError, sqlite3.Error, UpgradeError) as exc:
            raise RecoveryPointError(f"Cannot verify recovery point {point.id}: {exc}") from exc
        live = sum(
            _size(path)
            for path in (
                self._db_path,
                self._chroma_path,
                self._docs_path,
                self._db_path.with_name(self._db_path.name + "-wal"),
            )
        )
        required = int((live + point.size_bytes()) * 1.15)
        free = shutil.disk_usage(self.data_dir).free
        if free < required:
            raise RecoveryPointError(
                f"Insufficient free disk space for restore. Required {required} bytes, available {free}."
            )
        return point

    def restore(self, point_id: str, *, readable_schema_version: int) -> RestoreResult:
        """Stage every store beside its target and publish the manifest before lifting the restore barrier."""
        lock = self.lock(role="restore")
        lock.acquire(exclusive=True)
        try:
            point = self._verified_point(point_id, readable_schema_version)
            interrupted = self._read_restore_in_progress()
            if interrupted is not None:
                if interrupted["restoring"] != point_id:
                    self.refuse_interrupted_restore()
                replaced = self.get(interrupted["replaced"]) if interrupted["replaced"] else None
            else:
                replaced = self._keep_data_before_restore(point)
            try:
                self._activate_generation(point, replaced, interrupted)
            except Exception as exc:
                kept = (
                    "" if replaced is None else f" The data it was replacing is kept as recovery point {replaced.id}."
                )
                raise RecoveryPointError(
                    f"The restore of {point.id} stopped part-way ({exc}); run it again.{kept}"
                ) from exc
            self.prune(PRE_RESTORE, keep=frozenset({point.id}))
            logger.info("Restored recovery point %s", point.id)
            return RestoreResult(restored=point, replaced=replaced)
        finally:
            lock.release()

    def _activate_generation(
        self,
        point: RecoveryPoint,
        replaced: RecoveryPoint | None,
        interrupted: dict | None,
    ) -> None:
        directories = {self._chroma_path: point.vectors_path}
        if self._docs_path is not None and point.format >= 2:
            directories[self._docs_path] = point.documents_path
        targets = [*directories, self._db_path]
        staged = {path: path.with_name(f".{path.name}.staging-{point.id}") for path in targets}
        bundle_manifest = read_manifest(point.path, filename="data_manifest.json") or {}
        # A verified bundle can recover an installation whose live manifest
        # is damaged. Only a valid generation number can advance the counter.
        previous_generation = 0
        try:
            value = json.loads((self.data_dir / "manifest.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            value = None
        if isinstance(value, dict) and type(value.get("generation")) is int:
            previous_generation = value["generation"]
        generation = int(
            (interrupted or {}).get("generation") or max(previous_generation, bundle_manifest.get("generation", 0)) + 1
        )
        for target in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            if not interrupted and (_replaced(target).exists() or _replaced(target).is_symlink()):
                raise RecoveryPointError(f"Move {_replaced(target)} aside before restoring.")
            if staged[target].exists() or staged[target].is_symlink():
                if not interrupted:
                    raise RecoveryPointError(f"Move {staged[target]} aside before restoring.")
                _discard(staged[target])
        try:
            database = staged[self._db_path]
            shutil.copyfile(point.database_path, database)
            with database.open("rb") as handle:
                os.fsync(handle.fileno())
            _quick_check(database)
            if _sha256(database) != point.database_sha256:
                raise RecoveryPointError("The staged database failed digest verification.")
            schemas, profile = _database_identity(database)
            for target, source in directories.items():
                if source:
                    hashes = _copy_tree(source, staged[target])
                    if point.format == 2 and hashes != json.loads(
                        (point.path / f"{source.name}_hashes.json").read_text()
                    ):
                        raise RecoveryPointError(f"Staged {source.name} hashes differ from the recovery point.")
            write_json(
                self._restore_in_progress_path,
                {
                    "restoring": point.id,
                    "replaced": replaced.id if replaced else None,
                    "generation": generation,
                },
            )
            for target, source in directories.items():
                _activate(staged[target] if source else None, target)
            _copy_database(database, self._db_path)
            value = build_manifest(
                schemas,
                profile,
                generation=generation,
                receipt=bundle_manifest.get("last_migration_receipt"),
                retained=set(bundle_manifest.get("retained_index_ids", ())),
            )
            write_json(self.data_dir / "manifest.json", value)
            self._restore_in_progress_path.unlink()
            sync_directory(self.directory)
            for target in targets:
                _discard(_replaced(target))
        finally:
            for path in staged.values():
                _discard(path)

    def refuse_interrupted_restore(self) -> None:
        """Raise ``RecoveryPointError`` while a restore that stopped part-way has not been run again."""
        interrupted = self._read_restore_in_progress()
        if interrupted is None:
            return
        point_id = interrupted.get("restoring") or "ID"
        raise RecoveryPointError(
            f"The restore of recovery point {point_id} stopped before it finished, so the database and the "
            f"vector index may not match each other. Run `apive backup restore {point_id}` again, then "
            "start Apive."
        )

    def _keep_data_before_restore(self, point: RecoveryPoint) -> RecoveryPoint | None:
        if not self._db_path.exists():
            return None
        try:
            return self.create(PRE_RESTORE)
        except (sqlite3.Error, OSError, RecoveryPointError) as exc:
            database = self._db_path
            raise RecoveryPointError(
                f"The restore of {point.id} has not changed anything: the current database {database} could "
                f"not be kept as a recovery point first ({exc}). If it is damaged, move {database.name} and any "
                f"{database.name}-wal and {database.name}-shm files out of {database.parent}, then run the "
                "restore again."
            ) from exc

    @property
    def _restore_in_progress_path(self) -> Path:
        return self.directory / _RESTORE_IN_PROGRESS_FILE

    def _read_restore_in_progress(self) -> dict[str, str | None] | None:
        """Return the mark of a restore in progress, naming its point and the point it kept, or ``None``."""
        try:
            marker = json.loads(self._restore_in_progress_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except ValueError:
            marker = None
        if not isinstance(marker, dict):
            return {"restoring": None, "replaced": None}
        return {
            key: None if marker.get(key) is None else str(marker[key])
            for key in ("restoring", "replaced", "generation")
        }

    def _available_path(self, reason: str, created_at: datetime, schema_version: int, release: str) -> Path:
        safe_release = re.sub(r"[^A-Za-z0-9._-]", "_", release)
        stem = f"{reason}-{created_at.strftime('%Y%m%dT%H%M%SZ')}-schema-{schema_version}-apive-{safe_release}"
        candidate = self.directory / stem
        counter = 2
        while candidate.exists():
            candidate = self.directory / f"{stem}-{counter}"
            counter += 1
        return candidate


def _read_point(path: Path) -> RecoveryPoint:
    try:
        descriptor = path / _MANIFEST_FILE
        if descriptor.is_symlink():
            raise RecoveryPointError(f"Refusing a symbolic link at {descriptor}.")
        manifest = json.loads(descriptor.read_text(encoding="utf-8"))
        if type(manifest["format"]) is not int or type(manifest["schema_version"]) is not int:
            raise ValueError("Invalid format or schema")
        if manifest.get("upgrade_to") is not None and not isinstance(manifest["upgrade_to"], dict):
            raise ValueError("Invalid upgrade target")
        if not datetime.fromisoformat(manifest["created_at"]).tzinfo:
            raise ValueError("Missing recovery point time zone")
        return RecoveryPoint(
            id=path.name,
            path=path,
            reason=str(manifest["reason"]),
            created_at=datetime.fromisoformat(str(manifest["created_at"])),
            schema_version=int(manifest["schema_version"]),
            taken_by_release=str(manifest["taken_by_release"]),
            database_sha256=str(manifest["database"]["sha256"]),
            includes_vectors=manifest.get("vectors") is not None,
            format=int(manifest["format"]),
            includes_documents=manifest.get("documents") is not None,
            upgrade_to=(
                None
                if manifest.get("upgrade_to") is None
                else {str(module): int(head) for module, head in manifest["upgrade_to"].items()}
            ),
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RecoveryPointError(f"{path.name} has no readable manifest ({exc})") from exc


def _snapshot_database(source: Path, target: Path) -> None:
    """Copy the database at ``source`` to ``target`` with the Online Backup API and verify the copy."""
    with closing(sqlite3.connect(source)) as live, closing(sqlite3.connect(target)) as copy:
        live.backup(copy)
        # A self-contained file: the copy keeps no write-ahead log beside it.
        copy.execute("PRAGMA journal_mode = DELETE")
        (check,) = copy.execute("PRAGMA quick_check").fetchone()
    if check != "ok":
        raise RecoveryPointError(f"The copy of {source} failed its integrity check: {check}")


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _tree_hashes(path: Path) -> dict[str, dict]:
    hashes = {}
    if path.is_symlink() or not path.is_dir():
        raise RecoveryPointError(f"Expected a directory at {path}.")
    for entry in sorted(path.rglob("*")):
        if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
            raise RecoveryPointError(f"Recovery points require regular files. Check {entry}.")
        if entry.is_file():
            hashes[entry.relative_to(path).as_posix()] = {"size": entry.stat().st_size, "sha256": _sha256(entry)}
    return hashes


def _copy_tree(source: Path, target: Path) -> dict[str, dict]:
    # Copy links as links so a link can never pull an external secret into a bundle.
    if source.is_symlink() or not source.is_dir():
        raise RecoveryPointError(f"Expected a directory at {source}.")
    shutil.copytree(source, target, symlinks=True)
    hashes = _tree_hashes(target)
    for name in hashes:
        with (target / name).open("rb") as handle:
            os.fsync(handle.fileno())
    for directory, _, _ in os.walk(target, topdown=False):
        sync_directory(Path(directory))
    return hashes


def _snapshot_tree(source: Path | None, staging: Path, name: str) -> dict | None:
    if source is None or (not source.exists() and not source.is_symlink()):
        return None
    hashes = _copy_tree(source, staging / name)
    index = staging / f"{name}_hashes.json"
    write_json(index, hashes)
    return {"directory": name, "hashes_file": index.name, "sha256": _sha256(index)}


def _verify_tree(point: RecoveryPoint, bundle: dict, key: str, name: str) -> None:
    record = bundle[key]
    tree = point.path / name
    index = point.path / f"{name}_hashes.json"
    if record is None:
        if tree.exists() or index.exists():
            raise RecoveryPointError(f"Unexpected {name} payload in recovery point {point.id}.")
        return
    if (
        record["directory"] != name
        or record["hashes_file"] != index.name
        or bundle.get(f"{name}_manifest_sha256", record["sha256"]) != record["sha256"]
        or index.is_symlink()
        or _sha256(index) != record["sha256"]
        or _tree_hashes(tree) != json.loads(index.read_text(encoding="utf-8"))
    ):
        raise RecoveryPointError(f"The {name} hashes do not match recovery point {point.id}.")


def _copy_metadata(data_dir: Path, config_path: Path, staging: Path) -> dict[str, str]:
    files = {}
    manifest = data_dir / "manifest.json"
    if manifest.is_symlink():
        raise RecoveryPointError(f"Refusing a symbolic link at {manifest}.")
    if manifest.is_file():
        target = staging / "data_manifest.json"
        shutil.copyfile(manifest, target)
        files[target.name] = _sha256(target)
    backend = data_dir / "secrets/key-backend.json"
    if backend.is_file():
        try:
            data = json.loads(backend.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise RecoveryPointError(f"Unreadable key backend descriptor at {backend}.") from exc
        allowed = ("version", "backend", "keyring_service", "keyring_account", "key_file")
        if not isinstance(data, dict) or data.get("backend") not in ("file", "keyring"):
            raise RecoveryPointError(f"Invalid key backend descriptor at {backend}.")
        target = staging / "key-backend.json"
        write_json(
            target, {field: data.get(field) for field in allowed if isinstance(data.get(field), (type(None), str, int))}
        )
        files[target.name] = _sha256(target)
    if config_path.is_file():
        # Only export recognised non-secret settings. Unknown extensions
        # and provider credentials stay at their configured locations.
        sections = {
            "server": ("admin_api_port", "llm_config_writable"),
            "storage": ("db_path", "chroma_path", "docs_path"),
            "llm": (
                "embedding_model",
                "enrichment_model",
                "decision_model",
                "enrichment_max_concurrent",
                "max_input_tokens",
                "context_window_tokens",
                "input_budget_fraction",
                "request_timeout_s",
                "llm_calls_per_minute",
            ),
            "sync": (
                "max_active_sources",
                "max_extraction_workers",
                "max_document_lifecycles",
                "scheduler_enabled",
                "worker_enabled",
                "worker_poll_seconds",
                "worker_retry_base_seconds",
                "worker_retry_max_seconds",
                "worker_max_attempts",
            ),
            "retrieval": (
                "default_top_k",
                "rank_window_size",
                "rrf_k",
                "recency_half_life_days",
                "embedding_cache_size",
                "enable_reranking",
                "rerank_model",
            ),
            "resource_guards": ("enabled", "min_free_disk_mb", "min_available_ram_mb", "max_vectors"),
        }
        try:
            config = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise RecoveryPointError(f"Unreadable configuration file at {config_path}.") from exc
        lines = []
        for section, fields in sections.items():
            if isinstance(config.get(section), dict):
                lines.append(f"[{section}]")
                for key in fields:
                    value = config[section].get(key)
                    if isinstance(value, (str, int, bool, float)):
                        lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
        target = staging / "config.toml"
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        files[target.name] = _sha256(target)
    return files


def _database_identity(path: Path) -> tuple[dict[str, int], dict | None]:
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
        columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(schema_migrations)")}
        schemas = {}
        if {"module", "version"} <= columns:
            schemas = dict(connection.execute("SELECT module, MAX(version) FROM schema_migrations GROUP BY module"))
        elif "version" in columns:
            schemas = {"core": core_schema_version(connection) or 0}
        vector_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(vector_indexes)")}
        if {"state", "profile_json"} <= vector_columns:
            row = connection.execute("SELECT profile_json FROM vector_indexes WHERE state='active'").fetchone()
            if row:
                return schemas, json.loads(row[0])
        return schemas, None


def _quick_check(path: Path) -> None:
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise RecoveryPointError(f"Database {path} failed its integrity check.")


def _size(path: Path | None) -> int:
    if path is None or not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(entry.stat().st_size for entry in path.rglob("*") if entry.is_file())


def _replaced(path: Path) -> Path:
    return path.with_name(f".{path.name}.apive-replaced")


def _discard(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _activate(staging: Path | None, target: Path) -> None:
    replaced = _replaced(target)
    if target.exists():
        if replaced.exists():
            _discard(target)
        else:
            target.replace(replaced)
    if staging is not None:
        staging.replace(target)
    sync_directory(target.parent)


def _copy_database(source: Path, target: Path) -> None:
    """Activate the staged, checkpointed database without replaying a previous generation's WAL."""
    for suffix in ("-wal", "-shm", "-journal"):
        target.with_name(target.name + suffix).unlink(missing_ok=True)
    _activate(source, target)


def local_schema_version(path: Path) -> int | None:
    """Zero for a new database and None when an existing ledger cannot be read."""
    if not path.exists():
        return 0
    uri = path.resolve().as_uri() + "?mode=ro"
    if not Path(f"{path}-wal").exists():
        uri += "&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            if db.execute("PRAGMA table_info(schema_migrations)").fetchone() is None:
                return 0
            return core_schema_version(db) or 0
    except (sqlite3.Error, ValueError):
        return None


def core_schema_version(connection: sqlite3.Connection) -> int | None:
    """The newest core migration ``connection``'s database records, leaving out the ledgers of modules."""

    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(schema_migrations)")}
    sql = "SELECT MAX(version) FROM schema_migrations" + (" WHERE module = 'core'" if "module" in columns else "")
    (version,) = connection.execute(sql).fetchone()
    return None if version is None else int(version)
