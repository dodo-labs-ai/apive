"""Installation checks with a concrete next action for each finding."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from apive.auth.browser_preflight import browser_preflight
from apive.config import AppConfig
from apive.genes.jira_gene import JIRA_AUTH_MODE_COOKIE, jira_auth_mode
from apive.local_agent.source_contract import source_runs_on_device
from apive.local_agent.service import DaemonServiceManager
from apive.paths import resolve_paths
from apive.runtime import DefaultRuntimeProvider
from apive.server.model_settings import ModelSettings
from apive.server.web_service import WebServiceManager
from apive.server.web_ui import WebAssetsUnavailableError, resolve_web_assets_dir
from apive.sources.secrets import describe_secret_key_storage
from apive.storage.database.diagnostics import DiagnosticDatabase
from apive.storage.recovery_points import RecoveryPoints, UpgradeError
from apive.storage.resources import LocalResourceGuard


async def check_installation(config: AppConfig) -> dict:
    checks = {}

    def record(name, details, status="ok", action=None):
        checks[name] = {"status": status, "details": details}
        if status != "ok":
            checks[name]["action"] = action

    record("paths", resolve_paths().describe())
    points = RecoveryPoints.for_config(config)
    probe = None
    try:
        probe = points.lock().probe()
        record("data_root_lock", asdict(probe), "error" if probe.locked_exclusively else "ok", "apive web stop")
    except (UpgradeError, OSError) as exc:
        record("data_root_lock", str(exc), "error", "apive paths  # inspect the lock path and permissions")
    try:
        points.refuse_interrupted_restore()
        record("interrupted_restore", False)
    except UpgradeError as exc:
        record("interrupted_restore", str(exc), "error", "apive backup list")
    db = None
    needs_browser = needs_reader = None
    checking = "sqlite_integrity"
    try:
        db = await DiagnosticDatabase.open(config)
        record(
            "compatibility_manifest",
            db.manifest_error or str(config.base_dir / "manifest.json"),
            "error" if db.manifest_error else "ok",
            "apive backup list",
        )
        if not Path(config.storage.db_path).is_file():
            record("sqlite_integrity", "missing", "error", "apive init")
        else:
            result = await db.quick_check()
            record(
                "sqlite_integrity",
                {"quick_check": result, "schema_state": db.schema_state, "core_schema_version": db.core_schema_version},
                "ok" if result == ["ok"] and db.schema_state == "ok" else "error",
                "apive init" if db.schema_state == "pending_migrations" else "apive backup list",
            )
        if checks["sqlite_integrity"]["status"] == "ok":
            active = [s for s in await db.list_sources() if s["status"] not in ("paused", "retired")]
            needs_reader = any(
                s["type"] == "jira"
                and source_runs_on_device(s)
                and jira_auth_mode(s["config"]) == JIRA_AUTH_MODE_COOKIE
                for s in active
            )
            needs_browser = needs_reader or any(s["type"] == "teams" for s in active)
        if db.schema_state == "ok":
            runtime = DefaultRuntimeProvider(resource_guard=LocalResourceGuard(config))
            checking = "vector_index"
            view = await ModelSettings(config, runtime).vector_index(db, read_only=True)
            record("vector_index", view.status, "warn" if view.reindex_required else "ok", "apive reindex --check")
            checking = "resources"
            resources = await runtime.resource_health(db, config)
            record(
                "resources",
                resources.payload,
                "warn" if resources.status == "warning" else resources.status,
                "apive paths  # free disk or memory before syncing",
            )
    except Exception as exc:
        record(
            checking, str(exc), "error", "apive web stop" if probe and probe.locked_exclusively else "apive backup list"
        )
    finally:
        if db is not None:
            await db.close()
    for name in ("compatibility_manifest", "vector_index", "resources"):
        if name not in checks:
            record(
                name,
                "Unavailable until the database can be inspected.",
                "warn",
                checks["sqlite_integrity"].get("action", "apive backup list"),
            )
    keys = describe_secret_key_storage(base_dir=config.base_dir)
    record("secret_key_storage", keys, "ok" if keys["healthy"] else "error", "apive paths  # restore the original key")
    try:
        record("web_assets", str(resolve_web_assets_dir()))
    except WebAssetsUnavailableError as exc:
        record("web_assets", str(exc), "warn", "cd admin && npm ci && npm run build")
    services = {}
    for name, manager in (("web", WebServiceManager), ("daemon", DaemonServiceManager)):
        try:
            services[name] = manager.current().status()
        except (OSError, RuntimeError, ValueError) as exc:
            services[name] = {"unavailable": str(exc)}
    unavailable = next((name for name, info in services.items() if "unavailable" in info), None)
    record("services", services, "warn" if unavailable else "ok", f"apive {unavailable} status")
    if needs_browser is None:
        record(
            "browser_auth",
            "Browser requirements unknown until SQLite can be inspected.",
            "warn",
            checks["sqlite_integrity"]["action"],
        )
    elif not needs_browser:
        record("browser_auth", "Optional; run apive browser enable if you add Teams or Jira browser sign-in.")
    else:
        browser = browser_preflight(require_cookie_reader=bool(needs_reader))
        action = "Run apive browser enable." if browser.code == "browser_extra_missing" else browser.message
        record("browser_auth", asdict(browser), "ok" if browser.ok else "warn", action)
    return checks
