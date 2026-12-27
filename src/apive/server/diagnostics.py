"""Read-only access to a local installation, including partially upgraded databases."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import zipfile
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

from apive.config import AppConfig
from apive.genes import GENE_REGISTRY
from apive.models import ConfigFieldType
from apive.storage.database.diagnostics import DiagnosticDatabase
from apive.storage.recovery_points import UpgradeError

_READ_ROUTES = (
    "health",
    "update-status",
    "workspaces",
    "sources",
    "projects",
    "safe-mode/diagnostics",
    "safe-mode/export",
)
_READ_TREES = (
    "documents",
    "source-units",
    "source-artifacts",
    "models",
    "model-settings",
)
_EXPORT_LIMIT = 256 * 1024**2
_EXPORT_FILES = 50_000


def _public_config(row: dict) -> dict:
    gene = GENE_REGISTRY.get(row.get("type"))
    if gene is None:
        return {}
    try:
        config = json.loads(row.get("config") or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(config, dict):
        return {}
    public = {}
    for field in gene.config_schema().fields:
        if field.field_type == ConfigFieldType.SECRET or field.key not in config:
            continue
        if re.search("password|secret|token|cookie|credential|api_key|headers", field.key, re.I):
            continue
        value = config[field.key]
        if isinstance(value, dict) or (isinstance(value, list) and not all(isinstance(v, str) for v in value)):
            continue
        if re.search(r"enc:v1:|://[^/\s]*@|://\S*\?", str(value)):
            continue
        public[field.key] = value
    return public


async def export_data(db: DiagnosticDatabase, config: AppConfig, output: Path) -> None:
    """Stream a fixed projection of the tables that survived, with bounded artifact reads."""
    if db.schema_state == "missing" or not Path(config.storage.db_path).is_file():
        raise UpgradeError("Database missing. Run apive backup list.")
    if output.exists() and (output.is_symlink() or not output.is_dir() or any(output.iterdir())):
        raise UpgradeError("Choose an empty export directory.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        directory = Path(staging) / "export"
        directory.mkdir(mode=0o700)
        await _write_export(db, config, directory)
        if output.exists():
            output.rmdir()
        directory.rename(output)


async def _write_export(db: DiagnosticDatabase, config: AppConfig, output: Path) -> None:
    root = Path(config.storage.docs_path).resolve()
    remaining = _EXPORT_LIMIT
    files = 0
    for table in db.diagnostic_tables:
        with (output / f"{table}.jsonl").open("xb") as handle:
            async for row in db.diagnostic_rows(table):
                if table == "sources":
                    row["config"] = _public_config(row)
                uri = row.pop("normalized_content_uri", None)
                body = None
                if uri:
                    path = (root / uri).resolve()
                    if path.is_relative_to(root) and path.is_file() and path.suffix.lower() == ".md":
                        with path.open("rb") as source:
                            body = source.read(min(remaining, 16 * 1024**2) + 1)
                        if len(body) > 16 * 1024**2:
                            raise UpgradeError("Document exceeds the 16 MiB export limit. Use apive backup create.")
                elif table == "source_passages" and row.get("body"):
                    body = row["body"].encode()
                if body is not None:
                    files += 1
                    remaining -= len(body)
                    if files > _EXPORT_FILES or remaining < 0:
                        raise UpgradeError("Export limit exceeded. Use apive backup create.")
                    row["markdown"] = f"{table}-{files}.md"
                    (output / row["markdown"]).write_bytes(body)
                line = (json.dumps(row, ensure_ascii=False) + "\n").encode()
                remaining -= len(line)
                if remaining < 0:
                    raise UpgradeError("Export limit exceeded. Use apive backup create.")
                handle.write(line)


def _archive(directory: Path, path: Path) -> None:
    with zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED) as archive:
        for entry in directory.iterdir():
            archive.write(entry, entry.name)


def install_safe_mode(app: FastAPI, config: AppConfig) -> None:
    @app.middleware("http")
    async def restrict_requests(request: Request, call_next):
        path = request.url.path.rstrip("/")
        state = app.state.db.schema_state
        read = request.method in {"GET", "HEAD", "OPTIONS"}
        if read and not (path == "/api" or path.startswith("/api/")):
            return await call_next(request)
        route = path.removeprefix("/api/v1/")
        if read and path.startswith("/api/v1/") and (route in _READ_ROUTES or route.partition("/")[0] in _READ_TREES):
            if state == "ok" or route == "update-status" or path.startswith(
                ("/api/v1/safe-mode/", "/api/v1/health", "/api/v1/workspaces")
            ):
                return await call_next(request)
        if request.method == "POST" and path == "/api/v1/memories/search" and state == "ok":
            return await call_next(request)
        return JSONResponse(
            status_code=503,
            content={
                "detail": {
                    "code": "safe_mode_active",
                    "message": "Safe mode is read-only. Run apive doctor before restarting without --safe-mode.",
                }
            },
        )

    @app.get("/api/v1/safe-mode/diagnostics")
    async def diagnostics():
        db = app.state.db
        return {
            "schema_state": db.schema_state,
            "core_schema_version": db.core_schema_version,
            "manifest_error": db.manifest_error,
            "data_root": str(config.base_dir),
        }

    @app.get("/api/v1/safe-mode/export")
    async def download():
        temp = tempfile.TemporaryDirectory()
        directory = Path(temp.name) / "data"
        archive = directory.parent / "apive-export.zip"
        try:
            await export_data(app.state.db, config, directory)
            await asyncio.to_thread(_archive, directory, archive)
            return FileResponse(
                archive,
                filename=archive.name,
                background=BackgroundTask(temp.cleanup),
                headers={"Cache-Control": "no-store"},
            )
        except UpgradeError as exc:
            temp.cleanup()
            raise HTTPException(409, detail=str(exc)) from exc
