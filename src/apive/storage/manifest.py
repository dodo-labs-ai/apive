"""Compatibility boundary and durable accounting for a local data generation."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from packaging.version import Version

from apive.release import UNINSTALLED_VERSION, installed_version

MINIMUM_COMPATIBLE_RELEASE = "0.4.0b4"
STORAGE_FORMATS = {"sqlite_schema_format": 1, "chroma_format": 1, "document_format": 1}


class UpgradeError(RuntimeError):
    """Apive cannot open its local data with this release."""


class CoreSchemaTooNew(UpgradeError):
    def __init__(self, version: int) -> None:
        self.version = version
        super().__init__(f"Core schema {version} is newer than this release supports.")


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def sync_directory(directory: Path) -> None:
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    staging = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        staging.replace(path)
        sync_directory(path.parent)
    finally:
        staging.unlink(missing_ok=True)


def checksum(value: Mapping[str, Any]) -> str:
    payload = {key: field for key, field in value.items() if key != "sha256"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def require_release(minimum: str) -> None:
    try:
        required = Version(minimum)
        installed = installed_version()
        if installed != UNINSTALLED_VERSION and Version(installed) < required:
            raise UpgradeError(f"This data requires Apive {minimum} or newer. Install it before opening the data.")
    except (ValueError, TypeError) as exc:
        raise UpgradeError("Invalid minimum compatible release in the data manifest.") from exc


def validate_schemas(schemas: Any, *, module_heads: Mapping[str, int] | None = None) -> None:
    from apive.storage.database.migrations import CORE, CUT_SCHEMA_VERSION
    from apive.storage.schema.runner import SchemaBelowUpgradeStop, SchemaNewerThanRelease

    if (
        not isinstance(schemas, dict)
        or "core" not in schemas
        or any(type(version) is not int or version < 1 for version in schemas.values())
    ):
        raise UpgradeError("Invalid module schemas in the data manifest.")
    supported = module_heads or {"core": CORE.head}
    for module, version in schemas.items():
        if module == "memory" and module not in supported:
            continue
        if module not in supported:
            raise UpgradeError(f"Unsupported schema module {module} in the data manifest.")
        if version > supported[module]:
            if module == "core":
                raise CoreSchemaTooNew(version)
            raise SchemaNewerThanRelease(f"The {module} schema {version} is newer than this release supports.")
    if schemas["core"] < CUT_SCHEMA_VERSION:
        raise SchemaBelowUpgradeStop(
            f"This data is below schema {CUT_SCHEMA_VERSION}. Open it with Apive 0.4.0b3 first."
        )


def read_manifest(
    data_dir: Path,
    *,
    module_heads: Mapping[str, int] | None = None,
    filename: str = "manifest.json",
) -> dict[str, Any] | None:
    path = data_dir / filename
    if path.is_symlink():
        raise UpgradeError(f"Refusing a symbolic link at the data manifest {path}.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("sha256") != checksum(value):
            raise UpgradeError(f"Invalid data manifest checksum in {path}. Restore a verified recovery point.")
        if type(value["format"]) is not int or value["format"] != 1:
            raise UpgradeError(f"Unsupported manifest format in {path}. Install a compatible release.")
        formats = value["storage_formats"]
        if formats != STORAGE_FORMATS or any(type(number) is not int for number in formats.values()):
            raise UpgradeError("Unsupported storage format. A major storage upgrade requires an explicit migration.")
        if (
            type(value["generation"]) is not int
            or value["generation"] < 1
            or not isinstance(value["embedding_profile"], (dict, type(None)))
            or not isinstance(value["last_migration_receipt"], (str, type(None)))
            or not isinstance(value.get("retained_index_ids", []), list)
            or any(not isinstance(entry, str) for entry in value.get("retained_index_ids", []))
            or type(value["core_schema_version"]) is not int
            or value["core_schema_version"] != value["module_schemas"]["core"]
        ):
            raise ValueError("invalid generation, embedding profile, receipt or core schema")
        datetime.fromisoformat(value["updated_at"])
        Version(value["application_release"])
        require_release(value["minimum_compatible_release"])
        validate_schemas(value["module_schemas"], module_heads=module_heads)
        return value
    except FileNotFoundError:
        return None
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise UpgradeError(f"Unreadable data manifest {path}: {exc}. Restore a verified recovery point.") from exc


def build_manifest(
    schemas: Mapping[str, int],
    profile: dict | None,
    *,
    generation: int,
    receipt: str | None,
    retained: set[str] | None = None,
) -> dict[str, Any]:
    value = {
        "format": 1,
        "application_release": installed_version(),
        "core_schema_version": schemas["core"],
        "module_schemas": dict(schemas),
        "minimum_compatible_release": MINIMUM_COMPATIBLE_RELEASE,
        "storage_formats": STORAGE_FORMATS,
        "generation": generation,
        "last_migration_receipt": receipt,
        "embedding_profile": profile,
        "updated_at": timestamp(),
    }
    if retained:
        value["retained_index_ids"] = sorted(retained)
    value["sha256"] = checksum(value)
    return value


def schema_versions(applied: Mapping[str, set[int]]) -> dict[str, int]:
    return {name: max(versions) for name, versions in applied.items() if versions}


async def row_counts(connection: Any) -> dict[str, int]:
    counts = {}
    for name, table in (("sources", "sources"), ("passages", "source_passages")):
        rows = await connection.execute_fetchall("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,))
        counts[name] = (await connection.execute_fetchall(f"SELECT COUNT(*) FROM {table}"))[0][0] if rows else 0
    return counts


async def start_receipt(
    connection: Any, before: dict, applied: Mapping[str, set[int]], operations: list[str], point_id: str | None
) -> dict[str, Any]:
    return {
        "receipt_id": uuid.uuid4().hex,
        "operations": operations,
        "from_release": before.get("application_release"),
        "to_release": installed_version(),
        "from_schemas": schema_versions(applied),
        "backup_point_id": point_id,
        "memory_export_dir": None,
        "manifest_sha256_before": before.get("sha256"),
        "counts_before": await row_counts(connection),
        "started_at": timestamp(),
    }
