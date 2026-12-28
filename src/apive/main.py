"""CLI entry point for Apive."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11 compatibility
    import tomli as tomllib

import click
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from apive.client.api_target import Edition, ApiveTarget, build_target, canonical_origin
from apive.auth import browser_session
from apive.paths import resolve_paths
from apive.client.capability_discovery import discover_target
from apive.config import DEFAULT_SEARCH_LIMIT, AppConfig, load_config
from apive.local_agent.folder_picker import FolderPickerCancelled, FolderPickerUnavailable, pick_folder
from apive.local_agent.device_report import reported_device as _reported_device, status_timestamp as _status_timestamp
from apive.local_agent.daemon_lock import _acquire_local_agent_daemon_lock, _read_local_agent_lock
from apive.service.process import pid_is_running
from apive.release import installed_version
from apive.service.commands import uninstall, web
from apive.client.tool_client import API_UNAVAILABLE_ERROR, MEMORY_UNAVAILABLE_CODE, ToolClient
from apive.storage.vector_corpora import MEMORY_CORPUS, PASSAGE_CORPUS
from apive.client.workspace_bindings import (
    WORKSPACE_SELECTION_REQUIRED_CODE,
    WorkspaceBindingError,
    resolve_workspace_binding,
)

if TYPE_CHECKING:
    from apive.local_agent.setup_results import LocalSetupJobResult
    from apive.local_agent.document_acquisition import (
        AcquiredInputPackage,
        AcquisitionAnswers,
        AcquisitionManifest,
        AcquisitionRequests,
    )
    from apive.models import ContentItem
    from apive.sources.artifacts import RawSourceArtifact

console = Console()
log_console = Console(stderr=True)
logger = logging.getLogger(__name__)

# Watch defaults. The tick interval is deliberately shorter than a typical Jira
# idle-session timeout so the stored copy is renewed while it is still valid.
WATCH_DEFAULT_INTERVAL_SECONDS = 1800  # 30 minutes
WATCH_BACKOFF_BASE_SECONDS = 5
WATCH_BACKOFF_MAX_SECONDS = 300  # 5 minutes
LOCAL_AGENT_LEASE_NOT_CURRENT = "local_agent_lease_not_current"
INTERACTIVE_DISABLE_ENV = "APIVE_NO_INTERACTIVE"
INTERACTIVE_SCRIPT_ENV = "APIVE_INTERACTIVE_SCRIPT"
INTERACTIVE_BIN_ENV = "APIVE_CLI_BIN"
INTERACTIVE_CACHE_ENV = "APIVE_INTERACTIVE_CACHE"
INTERACTIVE_RESOURCE_DIR = "interactive_cli"
INTERACTIVE_INSTALL_LOCK = ".install.lock"
INTERACTIVE_INSTALL_LOCK_TIMEOUT_SECONDS = 120
INTERACTIVE_INSTALL_LOCK_STALE_SECONDS = 600
INTERACTIVE_DEPENDENCY_SENTINEL = Path("node_modules") / "@clack" / "prompts"
PYPI_DISTRIBUTION_NAME = "apive"


@dataclass(frozen=True)
class _ResolvedCliTarget:
    target: ApiveTarget
    api_token: str | None
    active_target: str
    token_env: str


def setup_logging(verbose: bool = False) -> None:
    """Log to stderr: formatted for a terminal, one plain line per record otherwise.

    A container or service manager collects stderr as text without a terminal
    width, where boxed tracebacks wrap into unreadable columns.

    Signed URLs appear in HTTPX request logs and HTTP Core redirect headers.
    Keep both transports at warning level even during verbose runs.
    """
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    level = logging.DEBUG if verbose else logging.INFO
    if log_console.is_terminal:
        logging.basicConfig(
            level=level,
            format="%(message)s",
            handlers=[RichHandler(console=log_console, rich_tracebacks=True)],
            force=True,
        )
        return
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )


def _has_server_runtime() -> bool:
    from importlib.util import find_spec

    return all(find_spec(module) is not None for module in (
        "fastapi", "uvicorn", "aiosqlite", "chromadb", "litellm", "apscheduler",
    ))


def _require_server_runtime() -> None:
    if not _has_server_runtime():
        raise click.ClickException(
            "This command requires the full `apive` server package (currently running slim `apive-collector`). "
            "Install `uv tool install --python 3.12 apive` to run a local Apive server."
        )


async def _get_db(config: AppConfig, *, diagnostic: bool = False):
    """Open the local database for a command that runs with ``config``.

    Opening applies the migrations of this release, after taking a recovery
    point of an existing database. A database this release cannot open, or
    an upgrade that fails, ends the command with the reason.
    """
    from apive.storage.database import Database
    from apive.storage.database.diagnostics import DiagnosticDatabase
    from apive.storage.document_store import LocalDocumentStore
    from apive.storage.recovery_points import RecoveryPoints, UpgradeError

    try:
        if diagnostic:
            db = await DiagnosticDatabase.open(config)
            if db.schema_state != "ok" or db.manifest_error:
                await db.close()
                raise click.ClickException(f"Cannot read this database ({db.manifest_error or db.schema_state}). Run apive doctor.")
            return db
        db = Database(
            config.storage.db_path,
            document_store=LocalDocumentStore(config.storage.docs_path),
            recovery_points=RecoveryPoints.for_config(config),
            exclusive_owner=True,
        )
        await db.connect()
    except UpgradeError as exc:
        raise click.ClickException(str(exc)) from exc
    try:
        await db.translate_llm_config(config.llm)
    except BaseException:
        await db.close()
        raise
    return db


def _cli_config_path() -> Path:
    return resolve_paths().cli_config_path


def _read_cli_config() -> dict[str, Any]:
    path = _cli_config_path()
    if not path.exists():
        return {"active": "", "targets": {}}
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    targets = data.get("targets")
    if not isinstance(targets, dict):
        targets = {}
    active = data.get("active") if isinstance(data.get("active"), str) else ""
    return {"active": active, "targets": targets}


def _write_cli_config(data: dict[str, Any]) -> None:
    path = _cli_config_path()
    targets = data.get("targets") if isinstance(data.get("targets"), dict) else {}
    lines = [f"active = {_toml_string(str(data.get('active') or ''))}", ""]
    for name, target in sorted(targets.items()):
        if not isinstance(target, dict):
            continue
        lines.append(f"[targets.{_toml_key(str(name))}]")
        lines.append(f"api_url = {_toml_string(str(target.get('api_url') or ''))}")
        if target.get("edition"):
            lines.append(f"edition = {_toml_string(str(target['edition']))}")
        if target.get("token_env"):
            lines.append(f"token_env = {_toml_string(str(target['token_env']))}")
        lines.append("")
    _write_cli_config_bytes(path, "\n".join(lines).encode("utf-8"))


def _write_cli_config_bytes(path: Path, payload: bytes) -> None:
    """Atomically replace the private CLI config, including exact rollback snapshots."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(payload)
        temporary.chmod(0o600)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _toml_string(value: str) -> str:
    return json.dumps(value)


def _toml_key(value: str) -> str:
    return json.dumps(value)


def _daemon_keyring_api_token(api_url: str) -> str | None:
    """Reuse the daemon credential for ordinary CLI calls to the exact same target."""
    from apive.local_agent.service import DaemonCredentialStore, DaemonServiceError, DaemonServicePaths

    store = DaemonCredentialStore(DaemonServicePaths.for_home(Path.home()).config)
    try:
        environment = store.environment()
    except DaemonServiceError:
        return None
    if environment.get("APIVE_API_URL", "").rstrip("/") != api_url.rstrip("/"):
        return None
    return environment.get("APIVE_API_TOKEN")


def _resolve_api_target(
    _config: AppConfig,
) -> _ResolvedCliTarget:
    target_env_names = ("APIVE_API_URL",)
    if any(os.getenv(name, "").strip() for name in target_env_names):
        target = _build_cli_target(
            api_url=os.getenv("APIVE_API_URL"),
            edition=os.getenv("APIVE_EDITION"),
        )
        return _ResolvedCliTarget(
            target=target,
            api_token=os.getenv("APIVE_API_TOKEN") or _daemon_keyring_api_token(target.origin),
            active_target="",
            token_env="APIVE_API_TOKEN",
        )

    cli_config = _read_cli_config()
    active = str(cli_config.get("active") or "")
    profiles = cli_config.get("targets") if isinstance(cli_config.get("targets"), dict) else {}
    profile = profiles.get(active)
    if isinstance(profile, dict):
        target = _build_cli_target(
            api_url=profile.get("api_url"),
            edition=profile.get("edition"),
        )
        token_env = str(profile.get("token_env") or "")
        return _ResolvedCliTarget(
            target=target,
            api_token=(os.getenv(token_env) if token_env else None) or _daemon_keyring_api_token(target.origin),
            active_target=active,
            token_env=token_env,
        )

    return _ResolvedCliTarget(
        target=build_target(origin=None),
        api_token=os.getenv("APIVE_API_TOKEN"),
        active_target="",
        token_env="",
    )


def _build_cli_target(
    *,
    api_url: object,
    edition: object | None = None,
) -> ApiveTarget:
    origin = str(api_url) if api_url is not None else None
    if origin is None:
        return build_target(origin=None)
    if edition is not None and str(edition).strip():
        return build_target(origin=origin, edition=str(edition).strip())
    try:
        return discover_target(origin)
    except ValueError as exc:
        raise click.ClickException(f"Could not discover Apive capabilities: {exc}") from exc


def _workspace_id_option(command):
    """Add the request-scoped workspace selector to a workspace data-plane command."""
    return click.option(
        "--workspace-id",
        default=None,
        help="Workspace for this request. Required when the account can select more than one workspace.",
    )(command)


def _tool_client(ctx, workspace_id: str | None) -> ToolClient:
    """Return a client for the active target, scoped to an explicit workspace when one is given."""
    resolved = _resolve_api_target(ctx.obj["config"])
    return ToolClient(target=resolved.target, api_token=resolved.api_token, workspace_id=workspace_id)


def _project_tool_client(ctx, workspace_id: str | None) -> ToolClient:
    """Return a client for a project command.

    An explicit ``--workspace-id`` wins. Otherwise the current directory's
    confirmed directory or repository binding selects the workspace. The hook
    fallback is never used for interactive commands.
    """
    resolved = _resolve_api_target(ctx.obj["config"])
    return ToolClient(
        target=resolved.target,
        api_token=resolved.api_token,
        workspace_id=workspace_id or _current_directory_workspace_id(resolved.target.origin),
    )


def _current_directory_workspace_id(origin: str) -> str | None:
    try:
        resolution = resolve_workspace_binding(origin=origin, working_directory=os.getcwd())
    except WorkspaceBindingError as exc:
        raise click.ClickException(
            f"The workspace binding for this directory cannot be used ({exc.code}). "
            "Fix it with the apive-setup skill or pass --workspace-id."
        ) from exc
    return resolution.workspace_id


def _local_agent_tool_client(ctx) -> ToolClient:
    resolved = _resolve_api_target(ctx.obj["config"])
    return ToolClient(target=resolved.target, api_token=resolved.api_token)


def _emit_tool_payload(ctx, payload: dict) -> None:
    if payload.get("code") == MEMORY_UNAVAILABLE_CODE:
        raise click.ClickException(str(payload["error"]))
    if payload.get("code") == WORKSPACE_SELECTION_REQUIRED_CODE:
        workspace_ids = [str(workspace_id) for workspace_id in payload.get("workspace_ids") or []]
        payload = {
            **payload,
            "hint": f"Pass --workspace-id with one of: {', '.join(workspace_ids)}.",
        }
    click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
    if payload.get("error"):
        ctx.exit(1)


def _local_agent_state_path() -> Path:
    return resolve_paths().local_agent_state_path


def _local_agent_lock_path() -> Path:
    return resolve_paths().local_agent_lock_path


def _local_agent_state_store():
    from apive.local_agent.state import LocalAgentStateStore

    return LocalAgentStateStore(_local_agent_state_path())


def _this_device_report(server: str, sources: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """This installation's device report to the server at API origin ``server``, as of now.

    It names each of ``sources``, the Sources the server's latest lease answer
    says this device executes, with whether this device is ready to run it,
    which can change at any time.
    """
    from apive.local_agent.device_credentials import device_credentials
    from apive.local_agent.device_identity import DeviceIdentityStore, device_identity_path
    from apive.local_agent.device_report import this_device_report
    from apive.local_agent.device_sources import readiness_of_sources

    identity = DeviceIdentityStore(device_identity_path()).ensure()
    readiness = readiness_of_sources(sources, device_credentials(server))
    return this_device_report(identity.device_id, identity.name, readiness).to_payload()


def _build_local_agent_runner(
    ctx,
    *,
    browser: str | None,
):
    from apive.local_agent.runner import LocalAgentRunner

    from apive.genes import gene_class
    from apive.local_agent.credential_check import SiteTokenChecks
    from apive.local_agent.device_credentials import device_credentials
    from apive.local_agent.device_identity import DeviceIdentityStore, device_identity_path
    from apive.local_agent.device_lease import DeviceLeaseAnswers
    from apive.local_agent.source_contract import LOCAL_AGENT_SYNC_OPERATIONS

    client = _local_agent_tool_client(ctx)
    server = client.target.origin
    device_id = DeviceIdentityStore(device_identity_path()).ensure().device_id
    credentials = device_credentials(server)

    def log(message: str) -> None:
        click.echo(message, err=True)

    lease_answers = DeviceLeaseAnswers(
        credentials,
        site_tokens=SiteTokenChecks(
            credentials,
            open_gene=lambda source_type, source_id, config: gene_class(source_type)(
                config=dict(config), source_id=source_id
            ),
            log=log,
        ),
        log=log,
    )

    def device() -> dict[str, Any]:
        return _this_device_report(server, lease_answers.sources)

    def lease(
        limit: int = 1, wait_seconds: int = 0, lease_seconds: int = 60, lane: str | None = None
    ) -> dict[str, Any]:
        request = lease_answers.request_number()
        answer = client.lease_local_agent_jobs(
            device=device(),
            limit=limit,
            wait_seconds=wait_seconds,
            lease_seconds=lease_seconds,
            lane=lane,
        )
        if not answer.get("error"):
            lease_answers.observe(answer, request=request)
        return answer

    def run_job(
        job: dict[str, Any], report_progress: Callable[[dict[str, Any]], None] | None = None
    ) -> dict[str, Any]:
        sync = job.get("operation") in LOCAL_AGENT_SYNC_OPERATIONS
        with client.sync_session() if sync else contextlib.nullcontext(client) as job_client:
            return _run_cloud_local_agent_job(job, job_client, browser=browser, report_progress=report_progress)

    return LocalAgentRunner(
        state_store=_local_agent_state_store(),
        background_work=lease_answers.check_site_tokens_until,
        cloud_job_handler=run_job,
        cloud_jobs_provider=lease,
        cloud_job_completer=lambda job_id, attempt_count, status, result, error=None: client.complete_local_agent_job(
            job_id,
            device_id=device_id,
            attempt_count=attempt_count,
            status=status,
            result=result,
            error=error,
        ),
        cloud_job_heartbeat=lambda job_id, attempt_count, lease_seconds, progress=None: (
            client.heartbeat_local_agent_job(
                job_id,
                attempt_count=attempt_count,
                device=device(),
                lease_seconds=lease_seconds,
                progress=progress,
            )
        ),
    )


# ---------------------------------------------------------------------------
# Root group
# ---------------------------------------------------------------------------


def _maybe_emit_update_hint(command: str | None) -> None:
    if (
        command in {"browser", "update", "upgrade", "mcp", "daemon", "web", "api", "uninstall", "eval"}
        or os.getenv("CI")
        or os.getenv("PYTEST_CURRENT_TEST")
        or "--json" in sys.argv
        or not (sys.stderr.isatty() and sys.stdout.isatty())
    ):
        return
    # A passive hint must never change the command's exit status.
    with contextlib.suppress(Exception):
        from apive.local_agent.upgrade import detect_install_environment
        from apive.update_check import (
            evaluate_update_availability, read_cache, recommended_update_command, spawn_refresh, update_check_disabled,
        )

        if update_check_disabled():
            return
        env = detect_install_environment()
        if env.kind not in ("uv_tool", "pipx"):
            return
        cache = read_cache(env.package)
        avail = evaluate_update_availability(env.package, installed_version(), cache)
        if action := recommended_update_command(env, avail):
            log_console.print(
                f"Update available: {env.package} {avail.current_version} -> {avail.latest_version}. "
                f"Run `{action}` to upgrade.", style="dim", soft_wrap=True,
            )
        if not cache or not cache.fresh():
            spawn_refresh(env.package)


@click.group(invoke_without_command=True)
@click.version_option(version=installed_version(), prog_name="apive")
@click.option("--verbose", "-v", is_flag=True, help="Enable debug logging")
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, path_type=Path),
    default=None,
    help="Path to config.toml",
)
@click.pass_context
def cli(ctx, verbose: bool, config_path: Path | None):
    """Apive -- source search for coding agents and development teams."""
    from apive.sources.secrets import secret_storage

    setup_logging(verbose)
    ctx.call_on_close(lambda: _maybe_emit_update_hint(ctx.invoked_subcommand))
    if ctx.invoked_subcommand in {"web", "api", "init", "sync", "maintenance", "backup", "restore", "reindex", "doctor"}:
        _require_server_runtime()
    ctx.ensure_object(dict)
    try:
        config = load_config(config_path=config_path, include_generation=False)
    except (ValueError, OSError, TypeError, AttributeError) as exc:
        if ctx.invoked_subcommand not in ("update", "browser"):
            raise
        ctx.obj["config_error"] = str(exc)
        return
    ctx.obj["config"] = config
    ctx.with_resource(secret_storage(config.base_dir, config.storage.db_path))

    if ctx.invoked_subcommand is None:
        ctx.exit(_dispatch_interactive())


cli.add_command(web)
cli.add_command(uninstall)


def _dispatch_interactive() -> int:
    """Run the Clack-based interactive menu when apive is called bare.

    Returns the exit code the launcher should use. The dispatcher is a single
    adapters: tests monkey-patch this function so they can verify routing without
    spawning Node, and the production implementation forwards to the bundled
    Node script via :func:`_run_interactive_script`.
    """
    if os.environ.get(INTERACTIVE_DISABLE_ENV):
        click.echo(cli.get_help(click.Context(cli)))
        return 0
    return _run_interactive_script()


def _show_destinations(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    for label, value in payload.items():
        if isinstance(value, (dict, list)):
            value = json.dumps(value, indent=2)
        click.echo(f"{label.replace('_', ' ').capitalize()}: {value}")


@cli.command("destinations")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def destinations_command(ctx, as_json: bool) -> None:
    """Inspect the local server, collection daemon, CLI and agent targets."""
    from apive.client.destinations import destinations

    _show_destinations(destinations(ctx.obj["config"], _read_cli_config()), as_json)


@cli.group("mcp")
def mcp_group() -> None:
    """Inspect agent configuration."""


@mcp_group.command("status")
@click.option("--json", "as_json", is_flag=True)
def mcp_status_command(as_json: bool) -> None:
    """Show which server this agent session uses and what it supports."""
    from apive.client.destinations import mcp_status

    _show_destinations(mcp_status(), as_json)


@cli.command("paths")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def paths_command(ctx, as_json: bool) -> None:
    """Show this installation's path choices without creating files."""
    config = ctx.obj["config"]
    report = resolve_paths().describe()
    if config.config_path:
        report["config_path"] = {"path": str(config.config_path), "exists": config.config_path.exists()}
    for key in ("db_path", "chroma_path", "docs_path"):
        path = Path(getattr(config.storage, key))
        report[key] = {"path": str(path), "exists": path.exists()}
    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    click.echo(f"Source: {report.pop('source')}")
    for role, location in report.items():
        status = "exists" if location["exists"] else "missing"
        click.echo(f"{role}: {location['path']} ({status})")


@cli.group("eval")
@click.pass_context
def eval_group(ctx: click.Context) -> None:
    """Run deterministic Apive evaluations."""
    if ctx.invoked_subcommand in {"online-report", "purge-runtime-events"}:
        _require_server_runtime()


@eval_group.command("online-report")
@click.option("--from", "occurred_from", required=True, help="Inclusive RFC 3339 timestamp.")
@click.option("--to", "occurred_to", required=True, help="Exclusive RFC 3339 timestamp.")
@click.option("--event-id")
@click.option("--source-id")
@click.option("--source-type")
@click.option("--user-id", "requesting_user_id")
@click.option("--include-private", is_flag=True)
@click.option("--event-name")
@click.option("--outcome", type=click.Choice(["expected", "degraded", "rejected", "failed"]))
@click.option("--reason-code")
@click.option("--model")
@click.option("--provider")
@click.option("--deployment-revision")
@click.option("--trace-id")
@click.option("--contract-version", "extraction_contract_version")
@click.option("--limit", type=click.IntRange(1, 1000), default=1000, show_default=True)
@click.pass_context
def eval_online_report(
    ctx: click.Context,
    occurred_from: str,
    occurred_to: str,
    event_id: str | None,
    source_id: str | None,
    source_type: str | None,
    requesting_user_id: str | None,
    include_private: bool,
    event_name: str | None,
    outcome: str | None,
    reason_code: str | None,
    model: str | None,
    provider: str | None,
    deployment_revision: str | None,
    trace_id: str | None,
    extraction_contract_version: str | None,
    limit: int,
) -> None:
    """Report a bounded local online agent-evaluation cohort."""

    config: AppConfig = ctx.obj["config"]
    try:
        time_from = datetime.fromisoformat(occurred_from.replace("Z", "+00:00"))
        time_to = datetime.fromisoformat(occurred_to.replace("Z", "+00:00"))
    except ValueError as exc:
        raise click.ClickException("--from and --to must be RFC 3339 timestamps") from exc
    payload = asyncio.run(
        _run_online_evaluation_report(
            config=config,
            occurred_from=time_from,
            occurred_to=time_to,
            event_id=event_id,
            source_id=source_id,
            source_type=source_type,
            requesting_user_id=requesting_user_id,
            include_private=include_private,
            event_name=event_name,
            outcome=outcome,
            reason_code=reason_code,
            model=model,
            provider=provider,
            deployment_revision=deployment_revision,
            trace_id=trace_id,
            extraction_contract_version=extraction_contract_version,
            limit=limit,
        )
    )
    click.echo(json.dumps(payload, indent=2, sort_keys=True))


async def _run_online_evaluation_report(
    *,
    config: AppConfig,
    occurred_from: datetime,
    occurred_to: datetime,
    event_id: str | None,
    source_id: str | None,
    source_type: str | None,
    requesting_user_id: str | None,
    include_private: bool,
    event_name: str | None,
    outcome: str | None,
    reason_code: str | None,
    model: str | None,
    provider: str | None,
    deployment_revision: str | None,
    trace_id: str | None,
    extraction_contract_version: str | None,
    limit: int,
) -> dict[str, object]:
    from apive.evals.agent_evaluation import (
        AgentRuntimeEventQuery,
        event_public_payload,
        summarize_agent_runtime_events,
    )

    db = await _get_db(config, diagnostic=True)
    try:
        events = await db.list_agent_runtime_events(
            AgentRuntimeEventQuery(
                occurred_from=occurred_from,
                occurred_to=occurred_to,
                event_id=event_id,
                source_id=source_id,
                source_type=source_type,
                requesting_user_id=requesting_user_id,
                include_private=include_private,
                event_name=event_name,
                outcome=outcome,
                reason_code=reason_code,
                model=model,
                provider=provider,
                deployment_revision=deployment_revision,
                trace_id=trace_id,
                extraction_contract_version=extraction_contract_version,
                limit=limit,
            )
        )
    finally:
        await db.close()
    return {
        "window": {
            "from": occurred_from.isoformat(),
            "to": occurred_to.isoformat(),
            "kind": "half_open",
        },
        "cohort": summarize_agent_runtime_events(events).to_payload(),
        "events": [event_public_payload(event) for event in events],
    }


@eval_group.command("offline-report")
@click.option("--run-id", required=True)
@_workspace_id_option
@click.pass_context
def eval_offline_report(
    ctx: click.Context,
    run_id: str,
    workspace_id: str | None,
) -> None:
    """Read one authorized immutable offline evaluation report via the service."""

    _emit_tool_payload(ctx, _tool_client(ctx, workspace_id).get_agent_evaluation_run(run_id))


@eval_group.command("offline-submit")
@click.option(
    "--spec",
    "spec_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@_workspace_id_option
@click.pass_context
def eval_offline_submit(ctx: click.Context, spec_path: Path, workspace_id: str | None) -> None:
    """Submit one pinned offline evaluation JSON spec via the service."""

    try:
        payload = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise click.ClickException(f"Cannot read evaluation spec: {exc}") from exc
    if not isinstance(payload, dict):
        raise click.ClickException("Evaluation spec must be a JSON object")
    _emit_tool_payload(ctx, _tool_client(ctx, workspace_id).admit_agent_evaluation_run(payload))


def _read_json_object(path: Path, what: str) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise click.ClickException(f"Cannot read {what}: {exc}") from exc
    if not isinstance(payload, dict):
        raise click.ClickException(f"{what[0].upper()}{what[1:]} must be a JSON object")
    return payload


@eval_group.command("offline-run")
@click.option(
    "--spec",
    "spec_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click.option("--timeout", "timeout_s", default=1800, show_default=True, help="Seconds to wait for the run.")
@click.option("--poll", "poll_s", default=10, show_default=True, help="Seconds between report reads.")
@_workspace_id_option
@click.pass_context
def eval_offline_run(
    ctx: click.Context,
    spec_path: Path,
    timeout_s: int,
    poll_s: int,
    workspace_id: str | None,
) -> None:
    """Submit one offline evaluation spec, wait for its run and print a Markdown summary.

    Exits 0 when the run's verdict is pass, 1 when it is fail or unknown, and 2
    when the run does not finish within --timeout.
    """

    from apive.evals.offline_run import render_report_markdown, report_verdict, wait_for_report

    client = _tool_client(ctx, workspace_id)
    admitted = client.admit_agent_evaluation_run(_read_json_object(spec_path, "evaluation spec"))
    if admitted.get("error") or admitted.get("code"):
        _emit_tool_payload(ctx, admitted)
        ctx.exit(1)
    run_id = str(admitted["run"]["run_id"])
    click.echo(f"Run {run_id} admitted; waiting for the worker.", err=True)
    report = wait_for_report(lambda: client.get_agent_evaluation_run(run_id), timeout_s=timeout_s, poll_s=poll_s)
    if report is None:
        click.echo(f"Run {run_id} did not finish within {timeout_s} s.", err=True)
        ctx.exit(2)
    if report.get("error"):
        _emit_tool_payload(ctx, dict(report))
        ctx.exit(1)
    click.echo(render_report_markdown(report))
    ctx.exit(0 if report_verdict(report) == "pass" else 1)


@eval_group.command("seed-derivation-cases")
@click.option(
    "--spec",
    "spec_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@_workspace_id_option
@click.pass_context
def eval_seed_derivation_cases(ctx: click.Context, spec_path: Path, workspace_id: str | None) -> None:
    """Pin synced Documents as derivation cases with their rubrics and freeze their cohort.

    The spec names ``selection_policy_version``, an optional ``role`` and the
    ``cases``, each a ``doc_id`` with its ``rubric`` (``expectations``:
    sentences the extracted Memories should meet) and, to pin a derivation
    other than the Document's first, its ``derivation_id``. Requires a
    maintenance operator.
    """

    _emit_tool_payload(
        ctx,
        _tool_client(ctx, workspace_id).seed_derivation_evaluation_cases(
            _read_json_object(spec_path, "derivation case spec")
        ),
    )


@eval_group.command("seed-support-cases")
@click.option(
    "--spec",
    "spec_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@_workspace_id_option
@click.pass_context
def eval_seed_support_cases(ctx: click.Context, spec_path: Path, workspace_id: str | None) -> None:
    """Pin applied updates of synced Documents as Support cases and freeze their cohort.

    The spec names ``selection_policy_version``, an optional ``role`` and the
    ``cases``, each a ``doc_id`` with its ``rubric`` (``expectations``:
    sentences about the Support verdicts) and, to pin an update other
    than the latest one the model judged Support in, its ``derivation_id``.
    Requires a maintenance operator.
    """

    _emit_tool_payload(
        ctx,
        _tool_client(ctx, workspace_id).seed_support_evaluation_cases(
            _read_json_object(spec_path, "Support case spec")
        ),
    )


@eval_group.command("seed-reconciliation-cases")
@click.option(
    "--spec",
    "spec_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@_workspace_id_option
@click.pass_context
def eval_seed_reconciliation_cases(ctx: click.Context, spec_path: Path, workspace_id: str | None) -> None:
    """Import hand-written reconciliation situations as cases and freeze their cohort.

    The spec names ``selection_policy_version``, an optional ``role`` and the
    ``cases``, each a synced Document (``doc_id``, or ``source_id`` and
    ``title``) with its ``input`` (``candidates``, ``incumbents`` and their
    ``support``) and ``rubric`` (``expectations``: sentences about the
    incumbents' outcomes). Requires a maintenance operator.
    """

    _emit_tool_payload(
        ctx,
        _tool_client(ctx, workspace_id).seed_reconciliation_evaluation_cases(
            _read_json_object(spec_path, "Reconciliation case spec")
        ),
    )


@eval_group.command("langfuse-policy-approve")
@click.option("--source-id", required=True)
@click.option("--policy-version", required=True)
@click.option("--queue-id", required=True)
@_workspace_id_option
@click.pass_context
def eval_langfuse_policy_approve(
    ctx: click.Context,
    source_id: str,
    policy_version: str,
    queue_id: str,
    workspace_id: str | None,
) -> None:
    """Approve one Source for one preconfigured Langfuse reviewer queue."""

    _emit_tool_payload(
        ctx,
        _tool_client(ctx, workspace_id).approve_langfuse_annotation_policy(
            {
                "source_id": source_id,
                "policy_version": policy_version,
                "queue_id": queue_id,
            }
        ),
    )


@eval_group.command("langfuse-annotation-export")
@click.option("--result-id", required=True)
@click.option("--content-policy-id", required=True)
@click.option("--criterion", required=True)
@click.option("--rubric-version", required=True)
@click.option("--reviewer-id", "provider_reviewer_id", required=True)
@click.option("--queue-id", required=True)
@click.option("--score-config-id", required=True)
@_workspace_id_option
@click.pass_context
def eval_langfuse_annotation_export(
    ctx: click.Context,
    result_id: str,
    content_policy_id: str,
    criterion: str,
    rubric_version: str,
    provider_reviewer_id: str,
    queue_id: str,
    score_config_id: str,
    workspace_id: str | None,
) -> None:
    """Create or resume one blinded Langfuse reviewer task."""

    _emit_tool_payload(
        ctx,
        _tool_client(ctx, workspace_id).export_langfuse_annotation(
            {
                "result_id": result_id,
                "content_policy_id": content_policy_id,
                "criterion": criterion,
                "rubric_version": rubric_version,
                "provider_reviewer_id": provider_reviewer_id,
                "queue_id": queue_id,
                "score_config_id": score_config_id,
            }
        ),
    )


@eval_group.command("langfuse-annotation-status")
@click.option("--task-id", required=True)
@_workspace_id_option
@click.pass_context
def eval_langfuse_annotation_status(ctx: click.Context, task_id: str, workspace_id: str | None) -> None:
    """Read one content-free Langfuse annotation task status."""

    _emit_tool_payload(ctx, _tool_client(ctx, workspace_id).get_langfuse_annotation_task(task_id))


@eval_group.command("langfuse-annotation-import")
@click.option("--task-id", required=True)
@_workspace_id_option
@click.pass_context
def eval_langfuse_annotation_import(ctx: click.Context, task_id: str, workspace_id: str | None) -> None:
    """Import one completed Langfuse annotation Score."""

    _emit_tool_payload(ctx, _tool_client(ctx, workspace_id).import_langfuse_annotation(task_id))


@eval_group.command("purge-runtime-events")
@click.option("--before", "occurred_before", help="Exclusive RFC 3339 cutoff; defaults to configured retention.")
@click.option("--limit", type=click.IntRange(1, 10_000), help="Bounded delete count.")
@click.pass_context
def eval_purge_runtime_events(
    ctx: click.Context,
    occurred_before: str | None,
    limit: int | None,
) -> None:
    """Apply one bounded AgentRuntimeEvent retention batch."""

    config: AppConfig = ctx.obj["config"]
    if occurred_before:
        try:
            cutoff = datetime.fromisoformat(occurred_before.replace("Z", "+00:00"))
        except ValueError as exc:
            raise click.ClickException("--before must be an RFC 3339 timestamp") from exc
    else:
        cutoff = datetime.now(timezone.utc) - timedelta(
            days=config.agent_evaluation.runtime_event_retention_days
        )
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise click.ClickException("--before must include an explicit timezone")
    deleted = asyncio.run(
        _purge_runtime_events(
            config=config,
            occurred_before=cutoff,
            limit=limit or config.agent_evaluation.runtime_event_purge_batch_size,
        )
    )
    click.echo(json.dumps({"deleted": deleted, "before": cutoff.isoformat()}, sort_keys=True))


async def _purge_runtime_events(
    *,
    config: AppConfig,
    occurred_before: datetime,
    limit: int,
) -> int:
    db = await _get_db(config)
    try:
        return await db.purge_agent_runtime_events(
            occurred_before=occurred_before,
            limit=limit,
        )
    finally:
        await db.close()


def _interactive_resource_dir() -> Path:
    return Path(__file__).resolve().parent / INTERACTIVE_RESOURCE_DIR


def _interactive_script_path(resource_dir: Path | None = None) -> Path | None:
    override = os.environ.get(INTERACTIVE_SCRIPT_ENV, "").strip()
    if override:
        candidate = Path(override).expanduser()
        return candidate if candidate.exists() else None
    resource_dir = resource_dir or _interactive_resource_dir()
    candidate = resource_dir / "index.mjs"
    return candidate if candidate.exists() else None


def _run_interactive_script() -> int:
    resource_dir = _interactive_resource_dir()
    script = _interactive_script_path(resource_dir)
    if script is None:
        log_console.print(
            "[yellow]Interactive UI not available: packaged interactive assets are missing.[/]\n"
            "Run scriptable subcommands directly. See [bold]apive --help[/]."
        )
        return 2

    node_bin = shutil.which("node")
    if node_bin is None:
        log_console.print(
            "[yellow]Interactive UI requires Node.js (>=18) on PATH.[/]\nInstall Node, then re-run [bold]apive[/]."
        )
        return 2

    if not os.environ.get(INTERACTIVE_SCRIPT_ENV, "").strip():
        try:
            workspace = _prepare_interactive_workspace(resource_dir)
        except RuntimeError as exc:
            log_console.print(
                f"[yellow]{exc}[/]\n"
                "Run scriptable subcommands directly, or retry after npm can install the interactive UI."
            )
            return 2
        script = workspace / "index.mjs"

    env = os.environ.copy()
    env.setdefault(INTERACTIVE_BIN_ENV, sys.argv[0] or "apive")
    env[INTERACTIVE_DISABLE_ENV] = "1"

    completed = subprocess.run([node_bin, str(script)], env=env)
    return completed.returncode


def _prepare_interactive_workspace(resource_dir: Path | None = None) -> Path:
    resource_dir = resource_dir or _interactive_resource_dir()
    _validate_interactive_resources(resource_dir)
    workspace = _interactive_cache_root() / _interactive_cache_key(resource_dir)
    if (workspace / INTERACTIVE_DEPENDENCY_SENTINEL).exists():
        return workspace

    with _interactive_install_lock(workspace):
        _copy_interactive_resources(resource_dir, workspace)
        if not (workspace / INTERACTIVE_DEPENDENCY_SENTINEL).exists():
            _install_interactive_dependencies(workspace)
    return workspace


def _validate_interactive_resources(resource_dir: Path) -> None:
    missing = [
        name for name in ("index.mjs", "package.json", "package-lock.json") if not (resource_dir / name).exists()
    ]
    if missing:
        raise RuntimeError(
            "Interactive UI package is incomplete: missing " + ", ".join(missing) + f" under {resource_dir}."
        )


def _interactive_cache_root() -> Path:
    configured = os.environ.get(INTERACTIVE_CACHE_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    return resolve_paths().cache_dir / "interactive-cli"


def _interactive_cache_key(resource_dir: Path) -> str:
    try:
        package_version = metadata.version(PYPI_DISTRIBUTION_NAME)
    except metadata.PackageNotFoundError:
        from apive.release import installed_version

        package_version = installed_version()
    digest = hashlib.sha256()
    for name in ("package-lock.json", "package.json", "index.mjs"):
        digest.update(name.encode("utf-8"))
        digest.update((resource_dir / name).read_bytes())
    return f"{package_version}-{digest.hexdigest()[:12]}"


def _copy_interactive_resources(resource_dir: Path, workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    for name in ("index.mjs", "package.json", "package-lock.json"):
        source = resource_dir / name
        target = workspace / name
        if not target.exists() or target.read_bytes() != source.read_bytes():
            shutil.copy2(source, target)


class _interactive_install_lock:
    def __init__(self, workspace: Path) -> None:
        self.path = workspace / INTERACTIVE_INSTALL_LOCK
        self.fd: int | None = None

    def __enter__(self) -> "_interactive_install_lock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + INTERACTIVE_INSTALL_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode("utf-8"))
                return self
            except FileExistsError:
                if self._is_stale():
                    self.path.unlink(missing_ok=True)
                    continue
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"Timed out waiting for interactive UI install lock at {self.path}.")
                time.sleep(0.1)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.fd is not None:
            os.close(self.fd)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    def _is_stale(self) -> bool:
        try:
            age = time.time() - self.path.stat().st_mtime
        except FileNotFoundError:
            return False
        return age > INTERACTIVE_INSTALL_LOCK_STALE_SECONDS


def _install_interactive_dependencies(workspace: Path) -> None:
    npm_bin = shutil.which("npm")
    if npm_bin is None:
        raise RuntimeError("Interactive UI requires npm on PATH to prepare its first-run dependencies.")
    try:
        subprocess.run(
            [npm_bin, "ci", "--omit=dev", "--no-audit", "--no-fund"],
            cwd=workspace,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Interactive UI dependency installation failed in {workspace}. "
            f"Retry manually with: cd {workspace} && npm ci --omit=dev --no-audit --no-fund"
        ) from exc


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


@cli.command()
@click.pass_context
def init(ctx):
    """Create directories and initialise the database."""
    config: AppConfig = ctx.obj["config"]
    base = config.base_dir

    async def initialise_database():
        db = await _get_db(config)
        try:
            for directory in (Path(config.storage.chroma_path), Path(config.storage.docs_path), resolve_paths().logs_dir):
                directory.mkdir(parents=True, exist_ok=True)
        finally:
            await db.close()

    asyncio.run(initialise_database())
    console.print(f"[bold green]Initialised Apive at {base}[/]")
    console.print("Start apive web and add a source. Keyword search needs no model configuration.")


# ---------------------------------------------------------------------------
# target group
# ---------------------------------------------------------------------------


@cli.group("target")
def target():
    """Manage Apive API targets."""
    pass


@target.command("list")
@click.pass_context
def target_list(ctx):
    """List configured API targets."""
    _emit_tool_payload(ctx, _read_cli_config())


@target.command("add")
@click.argument("name")
@click.option("--api-url", required=True, help="Apive API URL for this target.")
@click.option(
    "--token-env", default="APIVE_API_TOKEN", show_default=True, help="Environment variable for the token."
)
@click.pass_context
def target_add(ctx, name: str, api_url: str, token_env: str):
    """Add or update an API target and make it active."""
    payload = _set_cli_target(
        name=name,
        target=_build_cli_target(api_url=api_url),
        token_env=token_env,
    )
    _emit_tool_payload(ctx, payload)


def _set_cli_target(*, name: str, target: ApiveTarget, token_env: str) -> dict[str, Any]:
    """Persist one active CLI target for explicit and guided setup flows."""
    name = name.strip()
    if not name:
        raise click.ClickException("Target name is required.")
    data = _read_cli_config()
    targets = data.setdefault("targets", {})
    targets[name] = {
        "api_url": target.origin,
        "edition": target.edition.value,
        "token_env": token_env.strip(),
    }
    data["active"] = name
    _write_cli_config(data)
    return {
        "ok": True,
        "active": name,
        "edition": target.edition.value,
        "api_url": target.origin,
    }


@target.command("use")
@click.argument("name")
@click.pass_context
def target_use(ctx, name: str):
    """Set the active API target."""
    data = _read_cli_config()
    targets = data.get("targets") if isinstance(data.get("targets"), dict) else {}
    if name not in targets:
        raise click.ClickException(f"Unknown target: {name}")
    data["active"] = name
    _write_cli_config(data)
    _emit_tool_payload(ctx, {"ok": True, "active": name})


@target.command("check")
@click.pass_context
def target_check(ctx):
    """Check the active API target health."""
    payload = _tool_client(ctx, None).health()
    _emit_tool_payload(ctx, payload)


# ---------------------------------------------------------------------------
# daemon service and guided setup
# ---------------------------------------------------------------------------


def _daemon_service_manager():
    from apive.local_agent.service import DaemonServiceManager

    return DaemonServiceManager.current()


def _current_cli_executable() -> str:
    invoked = Path(sys.argv[0]).expanduser()
    if invoked.is_absolute() and invoked.exists() and os.access(invoked, os.X_OK):
        return str(invoked)
    discovered = shutil.which(sys.argv[0]) or shutil.which("apive")
    if discovered:
        return discovered
    raise click.ClickException("Could not locate the installed `apive` executable.")


def _daemon_service_action(action: str) -> dict[str, Any]:
    from apive.local_agent.service import DaemonServiceError

    manager = _daemon_service_manager()
    try:
        return getattr(manager, action)()
    except DaemonServiceError as exc:
        raise click.ClickException(str(exc)) from exc


def _require_safe_daemon_service_install(manager) -> None:
    from apive.local_agent.service import DaemonServiceError

    try:
        native_status = manager.status()
    except DaemonServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    runtime_status = _local_agent_daemon_status(_local_agent_state_store().load())
    if runtime_status["status"] == "running" and not native_status.get("loaded"):
        raise click.ClickException(
            "A foreground or unmanaged Apive daemon is already running. Stop it before installing the user service."
        )


@cli.group("daemon")
def daemon_service():
    """Install and manage the Apive local daemon user service."""


@daemon_service.command("install")
@click.pass_context
def daemon_service_install(ctx):
    """Install and start the daemon as a login user service."""
    from apive.local_agent.service import DaemonServiceError

    resolved = _resolve_api_target(ctx.obj["config"])
    manager = _daemon_service_manager()
    _require_safe_daemon_service_install(manager)
    api_token = resolved.api_token
    if resolved.target.authentication_required and not api_token:
        token_name = resolved.token_env or "APIVE_API_TOKEN"
        raise click.ClickException(f"Set {token_name} before installing the daemon service.")
    try:
        payload = manager.install(
            executable=_current_cli_executable(),
            api_url=resolved.target.origin,
            api_token=api_token,
            edition=resolved.target.edition.value,
        )
    except DaemonServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_tool_payload(ctx, payload)


@daemon_service.command("status")
@click.option("--verbose", is_flag=True, help="Include the raw local daemon state file.")
@click.pass_context
def daemon_service_status(ctx, verbose: bool):
    """Show native, local runtime, and server-observed connection status."""
    _emit_tool_payload(ctx, _daemon_health_payload(ctx, verbose=verbose))


def _daemon_health_payload(ctx, *, verbose: bool) -> dict[str, Any]:
    from apive.local_agent.service import DaemonServiceError

    manager = _daemon_service_manager()
    try:
        service = manager.status()
    except DaemonServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    runtime = _local_agent_status_payload(ctx, verbose=verbose)
    try:
        daemon_client = _daemon_client(manager)
        connection = daemon_client.get_local_agent_status()
    except (DaemonServiceError, click.ClickException) as exc:
        connection = {
            "status": "unconfigured",
            "error": str(exc),
        }
    from apive.auth.browser_preflight import browser_capability
    from apive.local_agent.credential_check import signs_in_with_browser_session
    from apive.local_agent.device_identity import DeviceIdentityStore, device_identity_path
    from apive.local_agent.device_report import DeviceBrowserCapability
    from apive.service.browser import chrome_guidance

    try:
        identity = DeviceIdentityStore(device_identity_path()).load()
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    device_id = identity.device_id if identity else None
    device = (_reported_device(connection, device_id) if device_id else None) or {}
    if not connection.get("error"):
        connection = {
            **connection,
            "status": device.get("status", "offline"),
            "last_seen_at": device.get("last_seen_at"),
        }
    healthy = service.get("running") is True and runtime.get("status") == "running" and device.get("status") == "online"
    local = browser_capability()
    reported = DeviceBrowserCapability.from_payload(device["browser"]) if device.get("browser") is not None else None
    browser: dict[str, Any] = dict(local.to_payload())
    if reported and reported != local:
        browser["daemon"] = reported.to_payload()
    jira_sources = sum(
        1
        for source in connection.get("sources") or ()
        if device_id
        and source.get("execution_device_id") == device_id
        and source.get("type") == "jira"
        and signs_in_with_browser_session("jira", source.get("config") or {})
    )
    teams_sources = connection.get("teams_sources", 0)
    warning = None
    if reported and (
        (teams_sources and not reported.can_renew_teams)
        or (jira_sources and (not reported.can_capture_jira_browser or not reported.packages_installed))
    ):
        warning = (
            "Run apive browser enable."
            if not reported.playwright or (jira_sources and not reported.cookie_reader)
            else chrome_guidance()
        )
    payload: dict[str, Any] = {
        "status": "healthy" if healthy else "unhealthy",
        "service": service,
        "runtime": runtime,
        "connection": connection,
        "browser": browser,
        "browser_warning": warning,
        "jira_browser_sources": jira_sources,
        "teams_sources": connection.get("teams_sources"),
    }
    if not connection.get("error"):
        payload["sources"] = _device_source_states(connection, daemon_client.target.origin, device_id)
    return payload


def _daemon_client(manager) -> ToolClient:
    """A client for the server the installed daemon serves, as the daemon's user."""
    environment = manager.environment()
    target = _build_cli_target(
        api_url=environment["APIVE_API_URL"],
        edition=environment.get("APIVE_EDITION"),
    )
    return ToolClient(target=target, api_token=environment.get("APIVE_API_TOKEN"))


def _device_source_states(status: Mapping[str, Any], server: str, device_id: str | None) -> list[dict[str, Any]]:
    """Each Source this device executes on the server and what it needs."""
    from apive.local_agent.device_credentials import device_credentials
    from apive.local_agent.device_sources import device_source_states

    try:
        if not device_id:
            return []
        return device_source_states(status, device_credentials(server), device_id=device_id)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


@daemon_service.command("check")
@click.pass_context
def daemon_service_check(ctx):
    """Exit nonzero unless the native service is running and connected to Apive."""
    payload = _daemon_health_payload(ctx, verbose=False)
    if payload["status"] != "healthy":
        payload["error"] = "Apive daemon health check failed."
    _emit_tool_payload(ctx, payload)


@daemon_service.command("start")
@click.pass_context
def daemon_service_start(ctx):
    """Start the installed daemon user service."""
    _emit_tool_payload(ctx, _daemon_service_action("start"))


@daemon_service.command("stop")
@click.pass_context
def daemon_service_stop(ctx):
    """Stop the installed daemon user service until the next start or login."""
    _emit_tool_payload(ctx, _daemon_service_action("stop"))


@daemon_service.command("restart")
@click.pass_context
def daemon_service_restart(ctx):
    """Restart the installed daemon user service."""
    _emit_tool_payload(ctx, _daemon_service_action("restart"))


@daemon_service.command("uninstall")
@click.option("--yes", is_flag=True, help="Remove the service without prompting.")
@click.pass_context
def daemon_service_uninstall(ctx, yes: bool):
    """Stop the daemon and remove its user-service configuration and credential."""
    if not yes and not click.confirm("Uninstall the Apive daemon service?", default=False):
        _emit_tool_payload(ctx, {"ok": True, "cancelled": True})
        return
    _emit_tool_payload(ctx, _daemon_service_action("uninstall"))


@daemon_service.command("logs")
@click.option("--lines", default=100, show_default=True, type=click.IntRange(min=1))
@click.option("--follow", "follow_logs", is_flag=True, help="Keep streaming new daemon log entries.")
def daemon_service_logs(lines: int, follow_logs: bool):
    """Show native daemon-service logs."""
    from apive.local_agent.service import DaemonServiceError

    try:
        exit_code = _daemon_service_manager().logs(lines=lines, follow=follow_logs)
    except DaemonServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    raise click.exceptions.Exit(exit_code)


@daemon_service.command("_run", hidden=True)
@click.pass_context
def daemon_service_run(ctx):
    """Run from the native user-service adapter with its stored credential."""
    from apive.local_agent.service import DaemonServiceError

    try:
        environment = _daemon_service_manager().environment()
    except DaemonServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    os.environ.update(environment)
    if "APIVE_API_TOKEN" not in environment:
        os.environ.pop("APIVE_API_TOKEN", None)
    _run_local_agent_daemon(ctx, browser=None, poll_interval_seconds=10, cloud_job_wait_seconds=25)


def _wait_for_local_agent_online(
    client: ToolClient,
    *,
    device_id: str,
    after_last_seen_at: str | None,
    expected_version: str | None = None,
    timeout_seconds: float = 35.0,
) -> dict[str, Any]:
    """Wait for a fresh report from this device, matching the requested version on upgrade."""
    deadline = time.monotonic() + timeout_seconds
    baseline = _status_timestamp(after_last_seen_at)
    latest: dict[str, Any] = {"status": "offline"}
    while True:
        latest = client.get_local_agent_status()
        if latest.get("error"):
            return latest
        device = _reported_device(latest, device_id) or {
            "device_id": device_id,
            "status": "offline",
            "last_seen_at": None,
        }
        observed = _status_timestamp(device.get("last_seen_at"))
        fresh = observed is not None and (baseline is None or observed > baseline)
        # The previous daemon can still send heartbeats while the package installs.
        matches = expected_version is None or device.get("version") == expected_version
        if device.get("status") == "online" and fresh and matches:
            return {**device, "fresh": True}
        if time.monotonic() >= deadline:
            return {**device, "fresh": False}
        time.sleep(0.5)


def _guard_shared_package_version_change(
    *, method, target_version: str, current_version: str, config: AppConfig,
    allow_local_downgrade: bool, context: str,
) -> None:
    """Changing the full executable also changes the local server's code."""
    from packaging.version import InvalidVersion, Version

    try:
        target = Version(target_version)
    except InvalidVersion as exc:
        raise click.ClickException(f"Invalid Apive version for {context}.") from exc
    if method.package != "apive":
        return

    from apive.storage.recovery_points import RecoveryPoints

    try:
        probe = RecoveryPoints.for_config(config).lock().probe()
    except (OSError, RuntimeError) as exc:
        raise click.ClickException(f"Cannot verify the local storage lock for {context}. Run `apive doctor`.") from exc
    if probe.locked_exclusively or probe.locked_shared:
        raise click.ClickException(
            f"Cannot perform {context}. A local Apive server or command is currently running on {config.base_dir}. "
            "Stop it with `apive web stop` or close the active command before changing the installed Apive version."
        )
    if allow_local_downgrade or current_version == "0.0.0":
        return
    try:
        downgrade = target < Version(current_version)
    except InvalidVersion:
        return
    if not downgrade:
        return

    from apive.storage.recovery_points import local_schema_version
    from apive.server.web_service import WebServiceManager

    path = Path(config.storage.db_path)
    schema = local_schema_version(path)
    installed = sys.platform in {"linux", "darwin"} and WebServiceManager.current().installed()
    if installed or (path.exists() and schema != 0):
        raise click.ClickException(
            f"Refusing to downgrade Apive {current_version} to {target_version} with a local installation "
            f"at {path} (schema {schema if schema is not None else 'unknown'}). "
            "Wait for the remote server to upgrade, install apive-collector in a separate environment, "
            "or rerun with --allow-local-downgrade."
        )


def _installation_logging(ctx: click.Context, *, as_json: bool) -> None:
    if as_json:
        root = logging.getLogger()
        previous_root = root.level
        root.setLevel(logging.ERROR)
        ctx.call_on_close(lambda: root.setLevel(previous_root))


def _confirm_replacement(prompt: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return click.confirm(prompt, err=True)
    except click.Abort:
        return False


@cli.group("browser")
def browser_group():
    """Inspect or enable browser sign-in on this computer."""


@browser_group.command("status")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def browser_status_command(ctx, as_json: bool):
    """Show local browser requirements without changing the installation."""
    _browser_command(ctx, as_json, enable=False)


@browser_group.command("enable")
@click.option("--yes", is_flag=True, help="Confirm reinstalling this release with browser support.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def browser_enable_command(ctx, yes: bool, as_json: bool):
    """Enable browser sign-in in this uv tool or pipx installation."""
    _browser_command(ctx, as_json, enable=True, yes=yes)


def _browser_command(ctx, as_json: bool, *, enable: bool, yes: bool = False):
    _installation_logging(ctx, as_json=as_json)
    from apive.service.browser import browser_status, enable_browser

    code = 0
    if "config_error" in ctx.obj:
        code = 2
        data = dict(
            ok=False,
            code="invalid_config",
            error=ctx.obj["config_error"],
            next_step="Check config.toml and the APIVE environment settings.",
        )
    elif enable:
        result = enable_browser(
            ctx.obj["config"],
            lambda prompt: yes or (not as_json and _confirm_replacement(prompt)),
            progress=None if as_json else lambda msg: click.echo(msg, err=True),
            stream_installer=not as_json,
        )
        data, code = result.as_dict(), result.exit_code
    else:
        data = browser_status()
    if as_json:
        click.echo(json.dumps(data))
    elif code:
        click.echo(data["error"], err=True)
        for index, command in enumerate(data.get("recovery_commands") or [data["next_step"]]):
            if index == 1 and data["code"] in {"installer_failed", "binary_verification_failed"}:
                click.echo("Or use this alternative", err=True)
            click.echo(command, err=True)
    else:
        if enable:
            click.echo(
                "Browser support is already enabled."
                if data["status"] == "already_enabled"
                else "Browser support enabled."
            )
        extras = ", ".join(data["extras"]) or "none"
        click.echo(f"{data['package']} ({data['install_kind']})   Extras: {extras}")
        click.echo(f"Browser packages installed: {data['packages_installed']}")
        click.echo(f"Playwright: {data['playwright']}   Cookie reader: {data['cookie_reader']}")
        click.echo(f"Chrome: {data['chrome_path'] or data['chrome']}")
        click.echo(f"Ready for Teams: {data['ready_for_teams']}   Jira: {data['ready_for_jira_browser']}")
        for warning in data.get("warnings", []):
            click.echo(warning)
        if data["next_step"]:
            click.echo(data["next_step"])
    ctx.exit(code)


@cli.command("update")
@click.option("--check", is_flag=True, help="Check for a newer release without changing the installation.")
@click.option("--pre", is_flag=True, help="Include pre-release versions.")
@click.option("--version", help="Install a specific release version. Refuses downgrades.")
@click.option("--yes", is_flag=True, help="Skip confirmation. Required for non-interactive installation.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON to stdout.")
@click.pass_context
def update_command(ctx, check: bool, pre: bool, version: str | None, yes: bool, as_json: bool):
    """Update Apive (or apive-collector) safely to the latest release."""
    _installation_logging(ctx, as_json=as_json)
    from packaging.version import Version
    from apive.service.update import UpdateResult, run_update

    if "config_error" in ctx.obj:
        result = UpdateResult(2, dict(ok=False, code="invalid_config", error=ctx.obj["config_error"],
                                      next_step="Check config.toml and the APIVE environment settings."))
    else:
        result = run_update(
            ctx.obj["config"], check=check, pre=pre, version=version, yes=yes,
            confirm=None if as_json else _confirm_replacement,
            progress=None if as_json else lambda msg: click.echo(msg, err=True),
            stream_installer=not as_json,
        )
    data = result.as_dict()
    if as_json:
        click.echo(json.dumps(data))
    else:
        if not data["ok"]:
            click.echo(data["error"], err=True)
            commands = data["recovery_commands"]
            if not commands:
                click.echo(data["next_step"], err=True)
            for index, command in enumerate(commands):
                if data["code"] == "binary_verification_failed" and index == 1:
                    click.echo("Or reinstall the previous release", err=True)
                elif index == 2 and data["code"] in ("web_restart_failed", "daemon_restart_failed"):
                    click.echo("Only for a full rollback, run these steps in order", err=True)
                click.echo(command, err=True)
        elif data["status"] == "up_to_date":
            click.echo(f"{data['package']} {data['current_version']} is up to date.")
            latest = data["latest_prerelease"]
            if latest and Version(latest).is_prerelease and Version(latest) > Version(data["current_version"]):
                click.echo("Run `apive update --pre` to include pre-releases.")
        else:
            label = "Updated" if data["status"] == "updated" else "Update available"
            click.echo(f"{label}: {data['package']} {data['current_version']} -> {data['target_version']}")
            if check:
                option = f" --version {data['target_version']}" if version else (" --pre" if pre else "")
                click.echo(f"Run `apive update{option}` to install with {data['install_method']}.")
                click.echo(data["release_notes_url"])
            elif data["package"] == "apive" and "web" not in result.restarted:
                click.echo("Start Apive with 'apive web'.")
        if result.backup_id:
            click.echo(f"Recovery point: {result.backup_id}", err=not data["ok"])
        for warning in result.warnings:
            click.echo(warning, err=True)
    ctx.exit(result.exit_code)


def _interactive_stderr() -> bool:
    try:
        return sys.stderr is not None and sys.stderr.isatty()
    except (OSError, ValueError):
        return False


@cli.command("upgrade")
@click.option("--allow-local-downgrade", is_flag=True, help="Allow an older release with an existing local database.")
@click.pass_context
def upgrade_command(ctx, allow_local_downgrade: bool):
    """Match this device's Apive version to the server its local sync daemon connects to.

    A device syncs its document Sources only while its acquisition contracts
    equal the server's, so this also brings back a device that is ahead of
    the server. Apive is installed the way it was installed before.
    """
    _installation_logging(ctx, as_json=not ctx.find_root().params["verbose"])
    from apive.local_agent.device_identity import DeviceIdentityStore, device_identity_path
    from apive.local_agent.service import DaemonServiceError
    from apive.local_agent.upgrade import InstallerError, detect_install_environment, run_installer
    from apive.release import installed_version

    manager = _daemon_service_manager()
    try:
        environment = manager.environment()
        client = _daemon_client(manager)
    except DaemonServiceError as exc:
        raise click.ClickException(f"{exc} Run `apive setup` first.") from exc
    status = client.get_local_agent_status()
    if status.get("error"):
        _emit_tool_payload(ctx, status)
        return
    version = str((status.get("server") or {}).get("version") or "")
    if not version:
        raise click.ClickException("The server did not name its Apive version.")
    previous_version = installed_version()
    if version == previous_version:
        _emit_tool_payload(ctx, {"ok": True, "version": version, "upgraded": False})
        return
    executable = _current_cli_executable()
    method = detect_install_environment(Path(executable), python_prefix=Path(sys.prefix)).method
    if method is None:
        raise click.ClickException(
            f"Cannot repeat this installation. Install Apive {version} the way you installed it, "
            "then run `apive daemon restart`."
        )
    _guard_shared_package_version_change(
        method=method, target_version=version, current_version=previous_version,
        config=ctx.obj["config"], allow_local_downgrade=allow_local_downgrade, context="upgrade",
    )
    device = DeviceIdentityStore(device_identity_path()).ensure()
    stream_output = _interactive_stderr()
    try:
        run_installer(method, version, stream_output=stream_output)
    except InstallerError as exc:
        raise click.ClickException(str(exc)) from exc
    try:
        replacement = manager.replace(
            executable=executable,
            api_url=environment["APIVE_API_URL"],
            api_token=environment.get("APIVE_API_TOKEN"),
            edition=environment.get("APIVE_EDITION"),
        )
    except DaemonServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    daemon_status = _wait_for_local_agent_online(
        client,
        device_id=device.device_id,
        after_last_seen_at=(_reported_device(status, device.device_id) or {}).get("last_seen_at"),
        expected_version=version,
    )
    if daemon_status.get("fresh") is not True or daemon_status.get("version") != version:
        _guard_shared_package_version_change(
            method=method, target_version=previous_version, current_version=version,
            config=ctx.obj["config"], allow_local_downgrade=True, context="rollback",
        )
        try:
            run_installer(method, previous_version, stream_output=stream_output)
        except InstallerError as exc:
            reinstall_outcome = f"{exc} Apive {version} stays installed"
        else:
            reinstall_outcome = f"Apive {previous_version} was installed again"
        try:
            replacement.rollback()
        except DaemonServiceError as rollback_error:
            raise click.ClickException(
                f"The daemon did not report Apive {version} after the restart; {reinstall_outcome}, "
                f"and its service could not be restored: {rollback_error}"
            ) from rollback_error
        raise click.ClickException(
            f"The daemon did not report Apive {version} after the restart; {reinstall_outcome}, "
            "and its service was restored. Run `apive daemon logs`."
        )
    try:
        replacement.commit()
    except DaemonServiceError as exc:
        raise click.ClickException(f"Could not commit the daemon restart: {exc}") from exc
    _emit_tool_payload(ctx, {"ok": True, "version": version, "upgraded": True, "install_method": method.name})


def _confirm_setup_target(
    *,
    origin: str,
    daemon_origin: str | None,
    active_name: str,
    saved_name: str,
    targets: dict[str, Any],
    config: AppConfig,
) -> None:
    """Ask once about every destination setup would change or override."""
    from apive.client.destinations import running_web_origin

    changes = []
    local_origin = running_web_origin(config)
    if local_origin and local_origin != origin:
        changes.append(f"Local Apive web is running at {local_origin}.")

    def compare(label: str, address: object) -> None:
        try:
            current = canonical_origin(address if isinstance(address, str) else None)
        except ValueError as exc:
            raise click.ClickException(f"Invalid server address for {label}. Check the target before setup.") from exc
        if current != origin:
            changes.append(f"{label}: {current}")

    if daemon_origin:
        compare("Local sync", daemon_origin)
    if env_origin := os.getenv("APIVE_API_URL", "").strip():
        compare("APIVE_API_URL (still applies in this shell)", env_origin)
    for name in dict.fromkeys((active_name, saved_name)):
        if name in targets:
            profile = targets[name]
            label = "Active CLI target" if name == active_name else "Saved CLI target"
            compare(label, profile.get("api_url") if isinstance(profile, dict) else None)

    if changes:
        click.echo("\n".join(changes), err=True)
        click.echo("Changing local sync leaves local web data and agent MCP settings untouched.", err=True)
        click.confirm(f"Set the CLI and local sync to {origin}?", default=False, abort=True, err=True)


@cli.command("setup")
@click.option("--api-url", default=None, help="Apive API URL. Uses the active target or prompts when absent.")
@click.option("--target-name", default=None, help="Name used when saving a newly configured target.")
@click.option(
    "--token-env", default="APIVE_API_TOKEN", show_default=True, help="Environment variable holding the token."
)
@click.option("--device-name", default=None, help="Name of this computer in Apive. Defaults to its host name.")
@click.pass_context
def setup_command(ctx, api_url: str | None, target_name: str | None, token_env: str, device_name: str | None):
    """Configure a target, name this device and install the local daemon user service.

    Setup asks before switching the CLI or local sync to another server.
    A new installation reports the requested name immediately. Existing
    devices are renamed only when setup commits.
    """
    from apive.client.api_target import Edition
    from apive.local_agent.device_identity import DeviceIdentityStore, checked_device_name, device_identity_path
    from apive.local_agent.service import DaemonServiceError

    cli_config_path = _cli_config_path()
    cli_config_snapshot = cli_config_path.read_bytes() if cli_config_path.exists() else None
    cli_config = _read_cli_config()
    active_name = str(cli_config.get("active") or "")
    targets = cli_config.get("targets") if isinstance(cli_config.get("targets"), dict) else {}
    has_configured_target = bool(os.getenv("APIVE_API_URL", "").strip()) or active_name in targets
    candidate_url = api_url
    if candidate_url is None and not has_configured_target:
        candidate_url = click.prompt(
            "Apive API URL",
            default="http://127.0.0.1:8765",
            show_default=True,
        )
    if candidate_url:
        target_value = _build_cli_target(api_url=candidate_url)
        candidate_name = (target_name or ("cloud" if target_value.edition is Edition.CLOUD else "local")).strip()
        if not candidate_name:
            raise click.ClickException("Target name is required.")
        resolved = _ResolvedCliTarget(
            target=target_value,
            api_token=(os.getenv(token_env) if token_env else None) or _daemon_keyring_api_token(target_value.origin),
            active_target=candidate_name,
            token_env=token_env.strip(),
        )
    else:
        resolved = _resolve_api_target(ctx.obj["config"])
    manager = _daemon_service_manager()
    _require_safe_daemon_service_install(manager)
    saved_name = resolved.active_target or ("cloud" if resolved.target.edition is Edition.CLOUD else "local")
    try:
        configured = manager.configured_target()
    except DaemonServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    _confirm_setup_target(
        origin=resolved.target.origin,
        daemon_origin=configured.api_url if configured else None,
        active_name=active_name,
        saved_name=saved_name,
        targets=targets,
        config=ctx.obj["config"],
    )
    api_token = resolved.api_token if resolved.target.authentication_required else None
    if resolved.target.authentication_required and not api_token:
        api_token = click.prompt("Apive API token", hide_input=True, confirmation_prompt=True)

    client = ToolClient(target=resolved.target, api_token=api_token)
    health = client.health()
    if health.get("error"):
        _emit_tool_payload(ctx, health)
        return
    identities = DeviceIdentityStore(device_identity_path())
    try:
        new_device_name = checked_device_name(device_name)
        device = identities.load() or identities.ensure(new_device_name)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    try:
        replacement = manager.replace(
            executable=_current_cli_executable(),
            api_url=resolved.target.origin,
            api_token=api_token,
            edition=resolved.target.edition.value,
        )
    except DaemonServiceError as exc:
        raise click.ClickException(str(exc)) from exc

    baseline_status = client.get_local_agent_status()
    if baseline_status.get("error"):
        try:
            replacement.rollback()
        except DaemonServiceError as rollback_error:
            raise click.ClickException(
                f"Daemon status baseline failed and the previous service could not be restored: {rollback_error}"
            ) from rollback_error
        _emit_tool_payload(ctx, baseline_status)
        return

    daemon_status = _wait_for_local_agent_online(
        client,
        device_id=device.device_id,
        after_last_seen_at=(_reported_device(baseline_status, device.device_id) or {}).get("last_seen_at"),
    )
    if daemon_status.get("status") != "online" or daemon_status.get("fresh") is not True:
        try:
            replacement.rollback()
        except DaemonServiceError as rollback_error:
            raise click.ClickException(
                "Daemon heartbeat verification failed and the previous service could not be restored: "
                f"{rollback_error}"
            ) from rollback_error
        payload = dict(daemon_status)
        payload["error"] = "Daemon service did not produce a fresh server heartbeat."
        payload["recommendation"] = "Run `apive daemon logs` and retry setup."
        _emit_tool_payload(ctx, payload)
        return
    try:
        _set_cli_target(
            name=saved_name,
            target=resolved.target,
            token_env=resolved.token_env or token_env,
        )
    except Exception as config_error:
        try:
            replacement.rollback()
        except DaemonServiceError as rollback_error:
            raise click.ClickException(
                f"Could not save the CLI target ({config_error}); service rollback also failed: {rollback_error}"
            ) from config_error
        raise click.ClickException(f"Could not save the CLI target: {config_error}") from config_error
    try:
        replacement.commit()
    except DaemonServiceError as commit_error:
        recovery_errors: list[str] = []
        try:
            if cli_config_snapshot is not None:
                _write_cli_config_bytes(cli_config_path, cli_config_snapshot)
            else:
                cli_config_path.unlink(missing_ok=True)
        except Exception as config_restore_error:
            recovery_errors.append(f"CLI target restore failed: {config_restore_error}")
        try:
            replacement.rollback()
        except DaemonServiceError as service_restore_error:
            recovery_errors.append(f"service rollback failed: {service_restore_error}")
        detail = f"Could not commit daemon setup: {commit_error}"
        if recovery_errors:
            detail += "; " + "; ".join(recovery_errors)
        raise click.ClickException(detail) from commit_error
    identities.ensure(new_device_name)
    payload: dict[str, Any] = {
        "ok": True,
        "target": {
            "edition": resolved.target.edition.value,
            "api_url": resolved.target.origin,
        },
        "service": manager.status(),
    }
    payload["daemon"] = daemon_status
    _emit_tool_payload(ctx, payload)


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--source", "-s", default=None, help="Sync only this source name")
@click.pass_context
def sync(ctx, source: str | None):
    """Run the sync pipeline for all sources (or a specific one)."""
    browser_session.ensure_builtin_providers()

    async def _run():
        config: AppConfig = ctx.obj["config"]
        from apive.genes.family import CollectionFamilyKind
        from apive.runtime import DefaultRuntimeProvider, build_sync_runtime, run_source_sync
        from apive.storage.resources import LocalResourceGuard, ResourceGuardBlocked
        from apive.source_types import source_type_descriptor

        db = await _get_db(config)
        try:
            runtime = await build_sync_runtime(db, config)
        except Exception as e:
            console.print(f"[red]Sync startup failed: {e}[/]")
            await db.close()
            return

        # Load sources from DB
        db_sources = await db.list_sources()
        if not db_sources:
            console.print("[yellow]No sources configured. Add sources first.[/]")
            await db.close()
            return

        for src in db_sources:
            if source and src["name"] != source:
                continue
            if src.get("status") != "active":
                continue

            source_type = src["type"]
            descriptor = source_type_descriptor(source_type)
            if descriptor is not None and descriptor.family is CollectionFamilyKind.CONVERSATION:
                # Its local agent collects each attempt; the server processes what was uploaded.
                console.print(
                    f"\n[yellow]Skipping {src['name']}[/] (type={source_type}): "
                    "a conversation Source is collected by its local agent; sync it from the Admin UI."
                )
                continue

            console.print(f"\n[bold]Syncing: {src['name']}[/] (type={source_type})")

            try:
                state = await run_source_sync(
                    runtime_provider=DefaultRuntimeProvider(resource_guard=LocalResourceGuard(config)),
                    db=db,
                    config=config,
                    source=src,
                    runtime=runtime,
                    progress_callback=lambda p: (
                        console.print(f"  [dim]{p.get('status', '')}[/]") if p.get("status") else None
                    ),
                )
                status_color = (
                    "green"
                    if state.last_sync_status == "success"
                    else "yellow"
                    if state.last_sync_status == "partial"
                    else "red"
                )
                summary = (
                    f"  [{status_color}]Done:[/] {state.docs_processed} discovered, "
                    f"{state.docs_updated} updated, {state.docs_failed} failed"
                )
                if state.skipped_reading_group_count:
                    summary += (
                        f", {state.skipped_reading_group_count} document part(s) "
                        "unread by the generation model"
                    )
                console.print(summary)
            except ResourceGuardBlocked as exc:
                await db.close()
                raise click.ClickException(str(exc)) from exc
            except Exception as e:
                console.print(f"  [red]Sync failed: {e}[/]")

        await db.close()
        console.print("\n[bold green]Sync complete![/]")

    asyncio.run(_run())


@cli.command("search")
@click.argument("query", required=False, default="")
@click.option("--limit", default=DEFAULT_SEARCH_LIMIT, show_default=True, type=int, help="Maximum number of results.")
@click.option(
    "--type",
    "memory_types",
    multiple=True,
    type=click.Choice(["fact", "decision", "convention", "procedure"]),
    help="Filter by memory type. Repeat for multiple types.",
)
@click.option(
    "--source-id",
    "source_ids",
    multiple=True,
    help="Exact source ID from `apive sources searchable`. Repeat for multiple sources.",
)
@click.option("--entity", "entities", multiple=True, help="Entity hint. Repeat for multiple entities.")
@click.option("--start-date", default=None, help="Optional YYYY-MM-DD lower bound for date filtering.")
@click.option("--end-date", default=None, help="Optional YYYY-MM-DD upper bound for date filtering.")
@click.option(
    "--date-type",
    default="source_updated_at",
    show_default=True,
    type=click.Choice(["source_updated_at", "memory_updated_at"]),
    help="Date field to filter when --start-date or --end-date is provided.",
)
@click.option("--include-superseded", is_flag=True, help="Include superseded memories.")
@click.option("--memories-only", is_flag=True, help="Return memories alone, without source passages (Apive Cloud).")
@_workspace_id_option
@click.pass_context
def search(
    ctx,
    query: str,
    limit: int,
    memory_types: tuple[str, ...],
    source_ids: tuple[str, ...],
    entities: tuple[str, ...],
    start_date: str | None,
    end_date: str | None,
    date_type: str,
    include_superseded: bool,
    memories_only: bool,
    workspace_id: str | None,
):
    """Search Apive using the same service path as the MCP search tool."""
    time_range = (
        {k: v for k, v in {"date_type": date_type, "start_date": start_date, "end_date": end_date}.items() if v}
        if start_date or end_date
        else {}
    )
    kwargs: dict = {
        "query": query,
        "limit": limit,
        "include_private": True,
        "include_superseded": include_superseded,
    }
    if memories_only:
        kwargs["memories_only"] = True
    if memory_types:
        kwargs["memory_types"] = list(memory_types)
    if source_ids:
        kwargs["source_filter"] = {"source_ids": list(source_ids)}
    if entities:
        kwargs["entities"] = list(entities)
    if time_range:
        kwargs["time_range"] = time_range
    payload = _project_tool_client(ctx, workspace_id).search(**kwargs)
    _emit_tool_payload(ctx, payload)


@cli.command("get-memory")
@click.argument("memory_id")
@_workspace_id_option
@click.pass_context
def get_memory(ctx, memory_id: str, workspace_id: str | None):
    """Fetch full memory detail and provenance by memory ID (Apive Cloud)."""
    payload = _project_tool_client(ctx, workspace_id).get_memory(memory_id)
    _emit_tool_payload(ctx, payload)


@cli.command("read-document")
@click.argument("document")
@click.option("--offset", default=None, type=int, help="First passage to read, counted from 0.")
@click.option("--limit", default=None, type=int, help="How many passages to read.")
@_workspace_id_option
@click.pass_context
def read_document(ctx, document: str, offset: int | None, limit: int | None, workspace_id: str | None):
    """Read a stored document by the id a result gave, or by the page's own web address."""
    target = "url" if document.startswith(("http://", "https://")) else "id"
    payload = _project_tool_client(ctx, workspace_id).read_document(**{target: document}, offset=offset, limit=limit)
    _emit_tool_payload(ctx, payload)


@cli.command("get-attachment")
@click.argument("attachment")
@_workspace_id_option
@click.pass_context
def get_attachment(ctx, attachment: str, workspace_id: str | None):
    """Save an image or file stored with a document, by an id a result listed under attachments."""
    _emit_tool_payload(ctx, _project_tool_client(ctx, workspace_id).get_attachment(id=attachment))


@cli.group("memory")
def memory():
    """Search source passages; Memory reads need Apive Cloud."""
    pass


@memory.command("search")
@click.argument("query", required=False, default="")
@click.option("--limit", default=DEFAULT_SEARCH_LIMIT, show_default=True, type=int, help="Maximum number of results.")
@click.option(
    "--type",
    "memory_types",
    multiple=True,
    type=click.Choice(["fact", "decision", "convention", "procedure"]),
    help="Filter by memory type. Repeat for multiple types.",
)
@click.option(
    "--source-id",
    "source_ids",
    multiple=True,
    help="Exact source ID from `apive sources searchable`. Repeat for multiple sources.",
)
@click.option("--entity", "entities", multiple=True, help="Entity hint. Repeat for multiple entities.")
@click.option("--start-date", default=None, help="Optional YYYY-MM-DD lower bound for date filtering.")
@click.option("--end-date", default=None, help="Optional YYYY-MM-DD upper bound for date filtering.")
@click.option(
    "--date-type",
    default="source_updated_at",
    show_default=True,
    type=click.Choice(["source_updated_at", "memory_updated_at"]),
    help="Date field to filter when --start-date or --end-date is provided.",
)
@click.option("--include-superseded", is_flag=True, help="Include superseded memories.")
@click.option("--memories-only", is_flag=True, help="Return memories alone, without source passages (Apive Cloud).")
@_workspace_id_option
@click.pass_context
def memory_search(
    ctx,
    query: str,
    limit: int,
    memory_types: tuple[str, ...],
    source_ids: tuple[str, ...],
    entities: tuple[str, ...],
    start_date: str | None,
    end_date: str | None,
    date_type: str,
    include_superseded: bool,
    memories_only: bool,
    workspace_id: str | None,
):
    """Search Apive source passages, and on Apive Cloud also memories."""
    time_range = (
        {k: v for k, v in {"date_type": date_type, "start_date": start_date, "end_date": end_date}.items() if v}
        if start_date or end_date
        else {}
    )
    kwargs: dict = {
        "query": query,
        "limit": limit,
        "include_private": True,
        "include_superseded": include_superseded,
    }
    if memories_only:
        kwargs["memories_only"] = True
    if memory_types:
        kwargs["memory_types"] = list(memory_types)
    if source_ids:
        kwargs["source_filter"] = {"source_ids": list(source_ids)}
    if entities:
        kwargs["entities"] = list(entities)
    if time_range:
        kwargs["time_range"] = time_range
    payload = _project_tool_client(ctx, workspace_id).search(**kwargs)
    _emit_tool_payload(ctx, payload)


@memory.command("get")
@click.argument("memory_id")
@_workspace_id_option
@click.pass_context
def memory_get(ctx, memory_id: str, workspace_id: str | None):
    """Fetch memory detail and provenance (Apive Cloud)."""
    payload = _project_tool_client(ctx, workspace_id).get_memory(memory_id)
    _emit_tool_payload(ctx, payload)


def create_container_app():
    """Uvicorn factory for the image, whose network binding belongs to Docker."""
    from apive.server.admin_api import create_admin_app

    setup_logging()
    return create_admin_app(config=load_config(include_generation=False))


@cli.command()
@click.option("--port", default=None, type=int, help="Port to listen on (default: from config)")
@click.option(
    "--host",
    type=click.Choice(["127.0.0.1", "::1", "localhost"]),
    default="127.0.0.1",
    show_default=True,
    help="Loopback address for the local Admin API.",
)
@click.pass_context
def api(ctx, port: int | None, host: str):
    """Start the Admin REST API server."""
    import uvicorn

    config: AppConfig = ctx.obj["config"]
    listen_port = port or config.server.admin_api_port

    from apive.server.admin_api import create_admin_app

    # Keep the bind independent of name resolution on the host.
    if host == "localhost":
        host = "127.0.0.1"
    address = f"[{host}]" if host == "::1" else host
    app = create_admin_app(config=config, owner_url=f"http://{address}:{listen_port}")
    click.echo(f"Starting Admin API on http://{address}:{listen_port}")
    uvicorn.run(app, host=host, port=listen_port, log_level="info")


# ---------------------------------------------------------------------------
# sources group
# ---------------------------------------------------------------------------


@cli.group()
def sources():
    """Manage configured data sources."""
    pass


@sources.command("list")
@_workspace_id_option
@click.pass_context
def sources_list(ctx, workspace_id: str | None):
    """List all configured sources for the active API target."""
    client = _tool_client(ctx, workspace_id)
    payload = client.list_sources()
    if ctx.obj.get("json") or payload.get("error"):
        _emit_tool_payload(ctx, payload)
        return

    src_list = payload.get("data") or []
    if not src_list:
        console.print("[dim]No sources configured.[/]")
        return

    console.print(_sources_table("Configured Sources", "ID", src_list, client))


def _sources_table(title: str, id_header: str, src_list: list[dict], client: ToolClient) -> Table:
    """A table of Sources; it counts Memories only for a server that has them."""
    with_memories = client.target.edition is not Edition.OSS
    table = Table(title=title)
    table.add_column(id_header, style="dim", max_width=18)
    table.add_column("Name")
    table.add_column("Type")
    table.add_column("Status")
    table.add_column("Docs", justify="right")
    if with_memories:
        table.add_column("Memories", justify="right")
    table.add_column("Last Sync")

    for src in src_list:
        table.add_row(
            src.get("source_id") or src.get("id", ""),
            src.get("name", ""),
            src.get("type", ""),
            src.get("status", ""),
            str(src.get("doc_count", 0)),
            *([str(src.get("memory_count", 0))] if with_memories else []),
            src.get("last_synced_at") or "never",
        )
    return table


@sources.command("searchable")
@_workspace_id_option
@click.pass_context
def sources_searchable(ctx, workspace_id: str | None):
    """List source IDs available for search filtering."""
    client = _tool_client(ctx, workspace_id)
    payload = client.list_searchable_sources()
    if ctx.obj.get("json") or payload.get("error"):
        _emit_tool_payload(ctx, payload)
        return

    src_list = payload.get("data") or []
    if not src_list:
        console.print("[dim]No searchable sources configured.[/]")
        return

    console.print(_sources_table("Searchable Sources", "Source ID", src_list, client))


@sources.command("schedule")
@click.argument("source_id")
@click.option("--every-minutes", type=int, default=1440, show_default=True, help="Automatic sync interval.")
@click.option("--disable", is_flag=True, help="Disable automatic sync for this source.")
@_workspace_id_option
@click.pass_context
def sources_schedule(ctx, source_id: str, every_minutes: int, disable: bool, workspace_id: str | None):
    """Configure automatic sync for one source over the active API target."""
    from apive.storage.admin_source import (
        SOURCE_SYNC_SCHEDULE_MAX_INTERVAL_MINUTES,
        SOURCE_SYNC_SCHEDULE_MIN_INTERVAL_MINUTES,
    )

    if every_minutes < SOURCE_SYNC_SCHEDULE_MIN_INTERVAL_MINUTES:
        raise click.ClickException(f"--every-minutes must be at least {SOURCE_SYNC_SCHEDULE_MIN_INTERVAL_MINUTES}.")
    if every_minutes > SOURCE_SYNC_SCHEDULE_MAX_INTERVAL_MINUTES:
        raise click.ClickException(f"--every-minutes must be at most {SOURCE_SYNC_SCHEDULE_MAX_INTERVAL_MINUTES}.")
    client = _tool_client(ctx, workspace_id)
    payload = client.update_source_schedule(
        source_id=source_id,
        enabled=not disable,
        interval_minutes=every_minutes,
    )
    _emit_tool_payload(ctx, payload)


@sources.command("schedule-show")
@click.argument("source_id")
@_workspace_id_option
@click.pass_context
def sources_schedule_show(ctx, source_id: str, workspace_id: str | None):
    """Show automatic sync schedule for one source over the active API target."""
    payload = _tool_client(ctx, workspace_id).get_source_schedule(source_id)
    _emit_tool_payload(ctx, payload)


@sources.command("stop")
@click.argument("source_id")
@_workspace_id_option
@click.pass_context
def sources_stop(ctx, source_id: str, workspace_id: str | None):
    """Stop the sync in progress of one source over the active API target.

    The source stays active and later scheduled syncs run. A running server
    sync stops at its worker's next heartbeat, within about 30 seconds; what it
    has committed stays. To also keep the source from syncing, pause it.
    """
    payload = _tool_client(ctx, workspace_id).stop_source_sync(source_id=source_id)
    _emit_tool_payload(ctx, payload)


@sources.command("reprocess")
@click.argument("source_id")
@click.option(
    "--document",
    "document_ids",
    multiple=True,
    help="Document to reprocess at its current revision (repeatable).",
)
@click.option("--all", "all_documents", is_flag=True, help="Reprocess every current Document of the source.")
@click.option("--dry-run", is_flag=True, help="Report what would be read and the model calls, without writing.")
@_workspace_id_option
@click.pass_context
def sources_reprocess(
    ctx,
    source_id: str,
    document_ids: tuple[str, ...],
    all_documents: bool,
    dry_run: bool,
    workspace_id: str | None,
):
    """Reprocess Documents of one source with the current adapter and compiler.

    Name the Documents with --document, or take every current one with --all.
    Reads each Document's current state from the provider when the source can
    ask for one Document by id, and its stored input otherwise: every
    ReadingGroup is extracted and every Support is read over the whole Unit.
    A source that runs on a computer reads its Documents there, so the
    response names that computer's job instead of a run.
    """
    if bool(document_ids) == all_documents:
        raise click.UsageError("Name the Documents with --document, or pass --all.")
    payload = _tool_client(ctx, workspace_id).reprocess_source_documents(
        source_id=source_id,
        document_ids=list(document_ids),
        all_documents=all_documents,
        dry_run=dry_run,
    )
    _emit_tool_payload(ctx, payload)


# ---------------------------------------------------------------------------
# adapter group
# ---------------------------------------------------------------------------


@cli.group("adapter")
def adapter():
    """Run local adapter operations for sources that need local capabilities."""
    pass


@adapter.command("list")
@click.pass_context
def adapter_list(ctx):
    """List local adapter capabilities."""
    _emit_tool_payload(
        ctx,
        {
            "data": [
                {"type": "jira", "auth": "browser_session"},
                {"type": "kb", "kind": "markdown"},
                {"type": "teams", "auth": "browser_session", "kind": "conversation"},
            ]
        },
    )


@adapter.command("status")
@click.pass_context
def adapter_status(ctx):
    """Show local adapter status."""
    _emit_tool_payload(
        ctx,
        {
            "status": "available",
            "capabilities": [
                "jira.browser_session",
                "teams.auth",
                "teams.browse",
                "teams.sync",
            ],
        },
    )


@adapter.group("daemon")
def adapter_daemon():
    """Run the Apive local agent daemon."""
    pass


@adapter_daemon.command("status")
@click.option("--verbose", is_flag=True, help="Include the raw local daemon state file.")
@click.pass_context
def adapter_daemon_status(ctx, verbose: bool):
    """Show local agent daemon state."""
    _emit_tool_payload(ctx, _local_agent_status_payload(ctx, verbose=verbose))


def _local_agent_status_payload(ctx, *, verbose: bool) -> dict[str, Any]:
    """Build the process-level daemon status shared by legacy and service CLI surfaces."""
    state = _local_agent_state_store().load()
    state_tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    daemon_status = _local_agent_daemon_status(state)
    target_summary = _local_agent_status_target(
        state,
        _local_agent_target_summary(ctx),
        daemon_running=daemon_status["status"] == "running",
    )
    payload = {
        "status": daemon_status["status"],
        "state_path": str(_local_agent_state_path()),
        "lock_path": str(_local_agent_lock_path()),
        "target": target_summary,
        "daemon": daemon_status["daemon"],
        "summary": _summarize_local_agent_state_tasks(state_tasks),
        "recent_tasks": _recent_local_agent_tasks(state_tasks, limit=5),
    }
    recommendations = _local_agent_status_recommendations(target_summary)
    if recommendations:
        payload["recommendations"] = recommendations
    if verbose:
        payload["state"] = state
    return payload


def _local_agent_daemon_status(state: dict[str, Any]) -> dict[str, Any]:
    lock_payload = _read_local_agent_lock(_local_agent_lock_path())
    lock_pid = lock_payload.get("pid") if isinstance(lock_payload, dict) else None
    lock_held = pid_is_running(lock_pid)
    daemon = state.get("daemon") if isinstance(state.get("daemon"), dict) else {}
    daemon_pid = daemon.get("pid") if isinstance(daemon, dict) else None
    heartbeat_alive = pid_is_running(daemon_pid)
    running = lock_held or heartbeat_alive
    status_payload: dict[str, Any] = {
        "lock_held": lock_held,
        "lock_pid": lock_pid if lock_held else None,
        "pid": daemon_pid,
        "started_at": daemon.get("started_at") if isinstance(daemon, dict) else None,
        "updated_at": daemon.get("updated_at") if isinstance(daemon, dict) else None,
        "command": daemon.get("command") if isinstance(daemon, dict) else None,
    }
    return {"status": "running" if running else "stopped", "daemon": status_payload}


def _daemon_recorded_target(state: dict[str, Any]) -> dict[str, Any] | None:
    daemon = state.get("daemon") if isinstance(state.get("daemon"), dict) else {}
    target = daemon.get("target") if isinstance(daemon, dict) else None
    if not isinstance(target, dict):
        return None
    return _local_agent_clean_target_summary(target)


def _local_agent_clean_target_summary(target: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in target.items() if key != "workspace_id_configured"}


def _local_agent_target_summary(ctx) -> dict[str, Any]:
    config: AppConfig = ctx.obj["config"]
    resolved = _resolve_api_target(config)
    return {
        "edition": resolved.target.edition.value,
        "api_url": resolved.target.origin,
        "active_target": resolved.active_target,
        "token_env": resolved.token_env,
        "api_token_configured": bool(resolved.api_token),
    }


def _local_agent_status_recommendations(target: dict[str, Any]) -> list[str]:
    recommendations: list[str] = []
    token_env = str(target.get("token_env") or "APIVE_API_TOKEN")
    if target.get("edition") == "cloud" and not target.get("api_token_configured"):
        recommendations.append(f"Set {token_env} before starting the daemon.")
    return recommendations


def _local_agent_status_target(
    state: dict[str, Any],
    current_target: dict[str, Any],
    *,
    daemon_running: bool,
) -> dict[str, Any]:
    recorded = _daemon_recorded_target(state)
    if recorded is None or not daemon_running:
        return current_target
    return {**recorded, "source": "running_daemon"}


def _summarize_local_agent_state_tasks(tasks: dict[str, Any]) -> dict[str, Any]:
    statuses: dict[str, int] = {}
    last_cloud_job_lease: dict[str, Any] | None = None
    for task_id, task in tasks.items():
        if not isinstance(task, dict):
            continue
        status = str(task.get("last_status") or "unknown")
        statuses[status] = statuses.get(status, 0) + 1
        if task_id == "cloud-jobs:lease":
            last_cloud_job_lease = _compact_local_agent_task(task_id, task)
    return {
        "total_recorded_tasks": sum(statuses.values()),
        "statuses": statuses,
        "last_cloud_job_lease": last_cloud_job_lease,
    }


def _recent_local_agent_tasks(tasks: dict[str, Any], *, limit: int) -> list[dict[str, Any]]:
    compact_tasks = [
        _compact_local_agent_task(task_id, task) for task_id, task in tasks.items() if isinstance(task, dict)
    ]
    compact_tasks.sort(
        key=lambda task: (
            _local_agent_task_timestamp(task.get("updated_at")),
            _local_agent_task_timestamp(task.get("last_finished_at")),
            str(task.get("task_id") or ""),
        ),
        reverse=True,
    )
    return compact_tasks[:limit]


def _local_agent_task_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        return datetime.min.replace(tzinfo=timezone.utc)
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _compact_local_agent_task(task_id: str, task: dict[str, Any]) -> dict[str, Any]:
    error = task.get("last_error")
    compact = {
        "task_id": task_id,
        "status": task.get("last_status"),
        "last_finished_at": task.get("last_finished_at"),
        "updated_at": task.get("updated_at"),
        "run_count": task.get("run_count"),
        "error": str(error) if error else None,
    }
    last_result = task.get("last_result")
    payload = last_result.get("payload") if isinstance(last_result, dict) else None
    if isinstance(payload, dict) and payload:
        compact["payload"] = payload
    return compact


@adapter_daemon.command("once")
@click.option("--browser", default=None, help="Browser to read Jira cookies from, for example chrome or edge.")
@click.pass_context
def adapter_daemon_once(
    ctx,
    browser: str | None,
):
    """Lease and execute one batch of server-owned jobs, then exit."""
    runner = _build_local_agent_runner(
        ctx,
        browser=browser,
    )
    report = runner.run_once()
    if int(report.get("counts", {}).get("failed") or 0) > 0:
        report = dict(report)
        report["error"] = "one or more local agent tasks failed"
    _emit_tool_payload(ctx, report)


@adapter_daemon.command("run")
@click.option("--browser", default=None, help="Browser to read Jira cookies from, for example chrome or edge.")
@click.option(
    "--interval-seconds",
    "poll_interval_seconds",
    default=10,
    show_default=True,
    type=int,
    help="Seconds between server-job lease polls.",
)
@click.option(
    "--cloud-job-wait-seconds",
    default=25,
    show_default=True,
    type=int,
    help="Long-poll wait for Cloud-triggered local-agent jobs.",
)
@click.pass_context
def adapter_daemon_run(
    ctx,
    browser: str | None,
    poll_interval_seconds: int,
    cloud_job_wait_seconds: int,
):
    """Run the local agent daemon until interrupted."""
    _run_local_agent_daemon(
        ctx,
        browser=browser,
        poll_interval_seconds=poll_interval_seconds,
        cloud_job_wait_seconds=cloud_job_wait_seconds,
    )


def _run_local_agent_daemon(
    ctx,
    *,
    browser: str | None,
    poll_interval_seconds: int,
    cloud_job_wait_seconds: int,
) -> None:
    """Own the single daemon process loop for foreground and native-service entrypoints."""
    daemon_lock = _acquire_local_agent_daemon_lock(_local_agent_lock_path())
    if daemon_lock is None:
        _emit_tool_payload(
            ctx,
            {
                "status": "already_running",
                "error": "local agent daemon is already running",
                "lock_path": str(_local_agent_lock_path()),
            },
        )
        return
    started_at = datetime.now(timezone.utc).isoformat()
    try:
        _local_agent_state_store().record_daemon_heartbeat(
            pid=os.getpid(),
            started_at=started_at,
            command=sys.argv,
            target=_local_agent_target_summary(ctx),
        )
        runner = _build_local_agent_runner(
            ctx,
            browser=browser,
        )
        click.echo(
            json.dumps(
                {
                    "status": "running",
                    "state_path": str(_local_agent_state_path()),
                    "poll_interval_seconds": max(int(poll_interval_seconds), 1),
                    "cloud_job_wait_seconds": max(int(cloud_job_wait_seconds), 0),
                },
                ensure_ascii=False,
            )
        )
        runner.run_forever(
            poll_interval_seconds=poll_interval_seconds,
            cloud_job_wait_seconds=cloud_job_wait_seconds,
            log=lambda message: click.echo(message, err=True),
        )
    except KeyboardInterrupt:
        click.echo(json.dumps({"status": "stopped"}, ensure_ascii=False))
    finally:
        daemon_lock.close()


def _run_cloud_local_agent_job(
    job: dict[str, Any],
    client: ToolClient,
    *,
    browser: str | None = None,
    report_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    from apive.local_agent.document_acquisition import DOCUMENT_ACQUISITION_OPERATION
    from apive.local_agent.documentation_site_check import (
        DOCUMENTATION_SITE_CHECK_OPERATION,
        run_documentation_site_check,
    )

    operation = str(job.get("operation") or "").strip()
    handlers = {
        DOCUMENTATION_SITE_CHECK_OPERATION: lambda: run_documentation_site_check(job),
        "local_markdown_pick_root": lambda: _run_cloud_pick_root_job(job),
        "credential_check": lambda: _run_cloud_credential_check_job(job, client, browser=browser),
        "credential_key": lambda: _run_cloud_credential_key_job(job),
        "credential_store": lambda: _run_cloud_credential_store_job(job, client),
        "teams_auth_check": lambda: _run_cloud_teams_auth_check_job(job),
        "teams_auth": lambda: _run_cloud_teams_auth_job(job),
        "teams_browse": lambda: _run_cloud_teams_browse_job(job),
        "teams_sync": lambda: _run_cloud_teams_sync_job(
            job,
            client,
            report_progress=report_progress,
        ),
        DOCUMENT_ACQUISITION_OPERATION: lambda: _run_cloud_document_acquisition_job(
            job, client, report_progress=report_progress
        ),
    }
    handler = handlers.get(operation)
    if handler is None:
        return {
            "operation": operation,
            "error": f"unsupported cloud local-agent job operation: {operation or '<empty>'}",
        }
    return handler()


# The statuses with which the Apive server, or the gateway in front of it,
# says it was briefly unable to answer. The server sends none of the
# model-provider statuses (425, 529) that a model call also retries.
_SERVER_UNAVAILABLE_STATUSES = frozenset(
    {
        HTTPStatus.REQUEST_TIMEOUT,
        HTTPStatus.TOO_MANY_REQUESTS,
        HTTPStatus.BAD_GATEWAY,
        HTTPStatus.SERVICE_UNAVAILABLE,
        HTTPStatus.GATEWAY_TIMEOUT,
    }
)
# The pauses, in seconds, before each further send of an acquisition call
# the server answers while briefly unavailable.
_SERVER_CALL_PAUSES = (2, 4, 8)


def _server_briefly_unavailable(response: Mapping[str, Any]) -> bool:
    """Whether the server failed a call only because it, or its gateway, was briefly unavailable.

    That is a call answered 408, 429, 502, 503 or 504, or one never answered
    with JSON: the server could not be reached, the connection broke or timed
    out, or the body was cut short.
    """

    if not response.get("error"):
        return False
    status = response.get("status_code")
    if isinstance(status, int):
        return status in _SERVER_UNAVAILABLE_STATUSES
    return response.get("error") == API_UNAVAILABLE_ERROR


class AcquisitionCallFailed(RuntimeError):
    """An acquisition call the Apive server did not complete, with the status it last answered.

    The call is ``retryable`` when the server was still briefly unavailable
    at its last send: the job's next attempt runs the acquisition again. Any
    other answer fails the same way again.
    """

    def __init__(self, what: str, response: Mapping[str, Any]) -> None:
        super().__init__(f"{what} failed: {response.get('detail') or response.get('error')}")
        status = response.get("status_code")
        self.status_code: int | None = status if isinstance(status, int) else None
        self.retryable = _server_briefly_unavailable(response)


class _ClientAcquisitionTransport:
    """Hands one job attempt's acquisition to the server through the API client.

    Every call it makes is safe to send again: held bodies and stored extras
    are reads, a manifest sent again is answered with the requests first
    recorded for it, an input or artifact uploaded again is kept once, and
    the same answers are accepted again. So a call the server answers while
    briefly unavailable is sent again after each of ``_SERVER_CALL_PAUSES``.
    A call it still does not complete fails the attempt with
    :class:`AcquisitionCallFailed`, and the job store runs a retryable
    failure again as a new attempt, after its backoff.
    """

    def __init__(
        self,
        client: ToolClient,
        *,
        source_id: str,
        job_id: str,
        attempt_count: int,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self._client = client
        self._source_id = source_id
        self._job_id = job_id
        self._attempt_count = attempt_count
        self._sleep = sleep
        self._manifest_sha256 = ""

    async def _send(self, call: Callable[..., dict[str, Any]], **arguments: Any) -> dict[str, Any]:
        """The server's answer to one call of the attempt, sent again while the server is briefly unavailable."""

        def send() -> dict[str, Any]:
            return call(
                source_id=self._source_id,
                local_agent_job_id=self._job_id,
                local_agent_attempt_count=self._attempt_count,
                **arguments,
            )

        response = await asyncio.to_thread(send)
        for pause in _SERVER_CALL_PAUSES:
            if not _server_briefly_unavailable(response):
                break
            await self._sleep(pause)
            response = await asyncio.to_thread(send)
        return response

    def _checked(self, response: dict[str, Any], what: str) -> dict[str, Any]:
        _raise_if_local_agent_lease_not_current(response)
        if response.get("error"):
            raise AcquisitionCallFailed(what, response)
        return response

    async def submit_manifest(self, manifest: AcquisitionManifest) -> AcquisitionRequests:
        from apive.local_agent.document_acquisition import AcquisitionRequests

        response = self._checked(
            await self._send(self._client.submit_acquisition_manifest, manifest=manifest.to_payload()),
            "submitting the acquisition manifest",
        )
        self._manifest_sha256 = str(response["manifest_sha256"])
        return AcquisitionRequests.from_payload(response.get("requests") or {})

    async def stored_extras(self, item_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        response = self._checked(
            await self._send(self._client.read_acquisition_stored_extras, item_ids=list(item_ids)),
            "reading the stored extras",
        )
        return {str(item_id): dict(extra) for item_id, extra in (response.get("stored_extras") or {}).items()}

    async def upload_artifact(self, item: ContentItem, artifact: RawSourceArtifact, body: bytes) -> str:
        response = self._checked(
            await self._send(
                self._client.push_source_artifact,
                source_unit_key=item.item_id,
                provider_key=artifact.provider_key,
                provider_revision=artifact.provider_revision,
                parent_observation_type=artifact.parent_observation_type,
                parent_provider_key=artifact.parent_provider_key,
                filename=artifact.filename,
                media_type=artifact.media_type,
                content=body,
            ),
            f"uploading artifact {artifact.provider_key}",
        )
        return str(response["input_sha256"])

    async def held_bodies(self, body_sha256s: Sequence[str]) -> set[str]:
        response = self._checked(
            await self._send(self._client.read_held_acquired_bodies, body_sha256s=list(body_sha256s)),
            "asking which bodies the server holds",
        )
        return {str(digest) for digest in response.get("held") or ()}

    async def upload_input(self, package: AcquiredInputPackage, body: bytes | None) -> None:
        from apive.local_agent.document_acquisition import ACQUIRED_BODY_REQUIRED, AcquiredBodyRequired

        response = await self._send(self._client.upload_acquired_input, package=package.to_payload(), body=body)
        if response.get("status_code") == HTTPStatus.CONFLICT and response.get("detail") == ACQUIRED_BODY_REQUIRED:
            raise AcquiredBodyRequired(package.body_sha256)
        self._checked(response, f"uploading the acquired input of {package.item.item_id}")

    async def submit_answers(self, answers: AcquisitionAnswers) -> None:
        self._checked(
            await self._send(
                self._client.submit_acquisition_answers,
                manifest_sha256=self._manifest_sha256,
                answers=answers.to_payload(),
            ),
            "submitting the acquisition answers",
        )


def _run_cloud_document_acquisition_job(
    job: dict[str, Any],
    client: ToolClient,
    *,
    report_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Acquire one document Source's run with its type's own Gene, then ask the server to process it.

    The Gene runs with the credentials this device holds for the Source, and
    a browser session is checked against the provider before anything is
    read. A missing credential or a refused session fails the job without a
    retry, because only the owner can renew it. A run the provider refuses
    has its token checked once more (:func:`confirm_refusal`): a token the
    provider refuses, or a site that asks for one the Source runs without,
    fails the job the same way and leaves the Source waiting for a token. A
    manifest above the bound every device manifest has fails the job with
    the count, and does not retry either: the same scope is as large next
    time. A call to the Apive server is sent again while the server is
    briefly unavailable; one it stays unavailable for fails the attempt as
    retryable.
    """

    from apive.local_agent.source_contract import source_processing_receipt
    from apive.genes import gene_class
    from apive.local_agent.acquisition_daemon import acquire_document_source
    from apive.local_agent.credential_check import ProviderRefused, confirm_refusal, refused_by_provider
    from apive.local_agent.device_credentials import device_credentials
    from apive.local_agent.document_acquisition import CONFIG_PAYLOAD_FIELD
    from apive.local_agent.runner import CloudJobLeaseLost
    from apive.sources.sync_progress import source_progress_unit

    operation = str(job.get("operation") or "").strip()
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    source_id, client, error = _local_agent_job_source_client(job, payload, operation=operation, client=client)
    if error:
        return error
    source_type = str(payload.get("source_type") or job.get("source_type") or "")
    unit = source_progress_unit(source_type)
    job_id = str(job["job_id"])
    attempt_count = int(job["attempt_count"])
    gene_cls = gene_class(source_type)
    credentials = device_credentials(client.target.origin)

    def open_gene(config: Mapping[str, Any]) -> Any:
        return gene_cls(config=credentials.gene_config(source_id, source_type, config), source_id=source_id)

    def report(phase: str, completed: int, total: int | None) -> None:
        _report_local_agent_progress(
            report_progress,
            _sync_progress_snapshot(phase=phase, completed=completed, total=total, unit=unit),
        )

    transport = _ClientAcquisitionTransport(client, source_id=source_id, job_id=job_id, attempt_count=attempt_count)

    async def acquire() -> Any:
        await credentials.check_browser_session(
            source_type,
            credentials.gene_config(source_id, source_type, payload.get(CONFIG_PAYLOAD_FIELD) or {}),
        )
        return await acquire_document_source(
            payload,
            open_gene=open_gene,
            transport=transport,
            report=report,
        )

    _report_local_agent_progress(report_progress, _sync_progress_snapshot(phase="connecting"))
    try:
        summary = asyncio.run(acquire())
    except CloudJobLeaseLost:
        raise
    except Exception as exc:
        refusal = None
        if refused_by_provider(exc):
            refusal = asyncio.run(
                confirm_refusal(
                    credentials,
                    lambda source_id, config: gene_cls(config=dict(config), source_id=source_id),
                    source_id,
                    source_type,
                    payload.get(CONFIG_PAYLOAD_FIELD) or {},
                )
            )
        if refusal is not None:
            return {
                "operation": operation,
                "source_id": source_id,
                "error": refusal,
                "error_type": ProviderRefused.__name__,
                "retryable": False,
            }
        from apive.retry import failure_retryable

        return {
            "operation": operation,
            "source_id": source_id,
            "error": str(exc),
            "error_type": type(exc).__name__,
            "retryable": failure_retryable(exc),
        }
    # Processing is asked for once: the request joins the attempt's run only
    # while that run is active, so a request sent again after it ended would
    # start another. A failed request is retried as a new attempt.
    sync_result = client.start_source_processing(
        source_id=source_id,
        local_agent_job_id=job_id,
        local_agent_attempt_count=attempt_count,
    )
    _raise_if_local_agent_lease_not_current(sync_result)
    result: dict[str, Any] = {
        "operation": operation,
        "source_id": source_id,
        "counts": {"discovered": summary.discovered, "uploaded": summary.uploaded, "failed": summary.failed},
        "sync_started": not bool(sync_result.get("error")),
        **source_processing_receipt(sync_result),
    }
    if sync_result.get("error"):
        result.update({"error": "source sync failed to start", "sync_error": sync_result, "retryable": True})
    return result


def _setup_result(result: LocalSetupJobResult) -> dict[str, Any]:
    """Complete a setup job with every field its model declares, null where the handler set none."""
    return result.model_dump()


def _run_cloud_credential_check_job(
    job: dict[str, Any],
    client: ToolClient,
    *,
    browser: str | None,
) -> dict[str, Any]:
    from apive.local_agent.setup_results import CredentialCheckResult
    from apive.genes import gene_class
    from apive.local_agent.credential_check import CREDENTIAL_CHECK_OPERATION, run_credential_check
    from apive.local_agent.device_credentials import device_credentials

    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    source_type = str(payload.get("source_type") or "")
    _source_id, scoped_client, error = _local_agent_job_source_client(
        job, payload, operation=CREDENTIAL_CHECK_OPERATION, client=client
    )
    if error:
        return _setup_result(CredentialCheckResult(**error, retryable=False))
    result = asyncio.run(
        run_credential_check(
            payload,
            credentials=device_credentials(client.target.origin),
            open_gene=lambda source_id, config: gene_class(source_type)(config=dict(config), source_id=source_id),
            upload_session=lambda provider, captured: scoped_client.upload_browser_session(
                provider=provider,
                base_url=captured.origin,
                cookie_header=captured.cookie_header,
                browser=captured.browser,
            ),
            browser=browser,
        )
    )
    return _setup_result(result)


def _run_cloud_credential_key_job(job: dict[str, Any]) -> dict[str, Any]:
    from apive.local_agent.sealed_entry import DAEMON_ENTRY_KEYS, run_credential_key

    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    result = run_credential_key(
        payload,
        key_job_id=str(job.get("job_id") or ""),
        workspace_id=str(job.get("workspace_id") or ""),
        keys=DAEMON_ENTRY_KEYS,
        now=datetime.now(timezone.utc),
    )
    return _setup_result(result)


def _run_cloud_credential_store_job(job: dict[str, Any], client: ToolClient) -> dict[str, Any]:
    from apive.genes import gene_class
    from apive.local_agent.device_credentials import device_credentials
    from apive.local_agent.sealed_entry import DAEMON_ENTRY_KEYS, run_credential_store

    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    source_type = str(payload.get("source_type") or "")
    result = asyncio.run(
        run_credential_store(
            payload,
            workspace_id=str(job.get("workspace_id") or ""),
            keys=DAEMON_ENTRY_KEYS,
            credentials=device_credentials(client.target.origin),
            open_gene=lambda source_id, config: gene_class(source_type)(config=dict(config), source_id=source_id),
            now=datetime.now(timezone.utc),
        )
    )
    return _setup_result(result)


def _local_agent_lease_not_current(response: object) -> bool:
    """Whether the server answered that the attempt is no longer this device's.

    A submission under an acquisition contract the server no longer has
    queues the job again, so it ends the attempt as a lost lease does.
    """
    from apive.local_agent.source_contract import ACQUISITION_CONTRACT_CHANGED

    return (
        isinstance(response, dict)
        and response.get("status_code") == HTTPStatus.CONFLICT
        and response.get("detail") in {LOCAL_AGENT_LEASE_NOT_CURRENT, ACQUISITION_CONTRACT_CHANGED}
    )


def _raise_if_local_agent_lease_not_current(response: object) -> None:
    if not _local_agent_lease_not_current(response):
        return
    from apive.local_agent.runner import CloudJobLeaseLost

    raise CloudJobLeaseLost(str(response["detail"]))  # type: ignore[index]


def _run_cloud_pick_root_job(job: dict[str, Any]) -> dict[str, Any]:
    from apive.local_agent.setup_results import LocalMarkdownPickRootResult

    operation = str(job.get("operation") or "").strip()
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    try:
        root = pick_folder(
            title=str(payload.get("title") or "Choose folder to sync"),
            initial_directory=str(payload.get("initial_directory") or "").strip() or None,
        )
    except FolderPickerCancelled:
        return _setup_result(LocalMarkdownPickRootResult(operation=operation, cancelled=True))
    except FolderPickerUnavailable as exc:
        return _setup_result(LocalMarkdownPickRootResult(operation=operation, error=str(exc)))
    return _setup_result(LocalMarkdownPickRootResult(operation=operation, root=root))


def _run_cloud_teams_auth_job(job: dict[str, Any]) -> dict[str, Any]:
    from apive.local_agent.setup_results import TeamsAuthResult
    from apive.auth import teams_auth
    from apive.genes.teams_provider import teams_region

    operation = str(job.get("operation") or "").strip()
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    region = teams_region(payload)
    try:
        token_data = teams_auth.TeamsAuthenticator().authenticate(
            region=region,
            wait_seconds=_cloud_job_limit(payload.get("wait_seconds"), default=90),
            poll_interval_seconds=2.0,
            rejected_token_hashes=_teams_rejected_token_hashes_from_payload(payload),
        )
    except RuntimeError as exc:
        return _setup_result(
            TeamsAuthResult(
                operation=operation,
                authenticated=False,
                region=region,
                error=str(exc),
                error_type=exc.code if isinstance(exc, browser_session.BrowserPrerequisiteMissingError) else None,
            )
        )
    except Exception as exc:
        return _setup_result(
            TeamsAuthResult(
                operation=operation,
                authenticated=False,
                region=region,
                error=str(exc),
                error_type=type(exc).__name__,
            )
        )

    tokens = token_data.get("tokens") if isinstance(token_data, dict) else {}
    return _setup_result(
        TeamsAuthResult(
            operation=operation,
            authenticated=True,
            region=region,
            token_count=len(tokens) if isinstance(tokens, dict) else 0,
        )
    )


def _run_cloud_teams_auth_check_job(job: dict[str, Any]) -> dict[str, Any]:
    from apive.local_agent.setup_results import TeamsAuthCheckResult
    from apive.local_agent.teams_browse import teams_auth_status
    from apive.genes.teams_provider import teams_region

    operation = str(job.get("operation") or "").strip()
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    return _setup_result(TeamsAuthCheckResult(operation=operation, region=teams_region(payload), **teams_auth_status()))


def _run_cloud_teams_browse_job(job: dict[str, Any]) -> dict[str, Any]:
    from apive.local_agent.setup_results import TeamsBrowseResult
    from apive.local_agent.teams_browse import browse_teams_conversations
    from apive.genes.teams_provider import teams_region

    operation = str(job.get("operation") or "").strip()
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    region = teams_region(payload)
    try:
        data = asyncio.run(browse_teams_conversations(region=region))
    except Exception as exc:
        if _teams_auth_exception(exc):
            reauth = _run_cloud_teams_auth_job(
                {
                    **job,
                    "operation": "teams_auth",
                    "payload": {
                        **payload,
                        "wait_seconds": _cloud_job_limit(payload.get("wait_seconds"), default=90),
                        "rejected_token_hashes": sorted(_current_teams_chat_token_hashes()),
                    },
                }
            )
            if not reauth.get("error"):
                try:
                    data = asyncio.run(browse_teams_conversations(region=region))
                except Exception as retry_exc:
                    return _setup_result(
                        TeamsBrowseResult(
                            operation=operation,
                            region=region,
                            error=str(retry_exc),
                            error_type=type(retry_exc).__name__,
                        )
                    )
            else:
                return _setup_result(
                    TeamsBrowseResult(
                        operation=operation,
                        region=region,
                        **{key: reauth[key] for key in ("error", "error_type") if key in reauth},
                    )
                )
        else:
            return _setup_result(
                TeamsBrowseResult(operation=operation, region=region, error=str(exc), error_type=type(exc).__name__)
            )
    return _setup_result(TeamsBrowseResult(operation=operation, region=region, **data))


def _teams_auth_exception(exc: Exception) -> bool:
    from apive.genes.teams_client import AuthenticationError

    if isinstance(exc, AuthenticationError):
        return True
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "401",
            "authentication failed",
            "session expired",
            "no teams session found",
            "missing chat api token",
            "no active teams session",
        )
    )


def _current_teams_chat_token_hashes() -> set[str]:
    from apive.auth.teams_auth import CHAT_API_AUDIENCE, TeamsAuthenticator

    try:
        tokens = TeamsAuthenticator.load_tokens()
    except Exception:
        return set()
    if not isinstance(tokens, dict):
        return set()
    token = TeamsAuthenticator.get_token_for_audience(tokens, CHAT_API_AUDIENCE)
    if not token:
        return set()
    return {hashlib.sha256(token.encode("utf-8")).hexdigest()}


def _teams_rejected_token_hashes_from_payload(payload: dict[str, Any]) -> set[str]:
    value = payload.get("rejected_token_hashes")
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {str(item) for item in value if str(item).strip()}


def _run_cloud_teams_sync_job(
    job: dict[str, Any],
    client: ToolClient,
    *,
    report_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Collect one job attempt of a Teams Source on this device and hand it over to the server.

    An expired Teams session is renewed once through the browser before the
    attempt fails. The shared device executor uploads the attempt and starts
    its processing, or for a dry run asks for its plan.
    """

    from apive.local_agent.source_contract import source_processing_receipt
    from apive.local_agent.conversation_executor import ConversationUploadError, RecordSchemaMismatch

    operation = str(job.get("operation") or "").strip()
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    source_id, client, error = _local_agent_job_source_client(job, payload, operation=operation, client=client)
    if error:
        return error
    _report_local_agent_progress(report_progress, _sync_progress_snapshot(phase="connecting"))
    try:
        try:
            result = asyncio.run(_collect_conversation_on_device(job, payload, source_id, client, report_progress))
        except ConversationUploadError:
            # The server refused an upload; a new Teams session would not change its answer.
            raise
        except Exception as exc:
            if not _teams_auth_exception(exc):
                raise
            reauth = _run_cloud_teams_auth_job(
                {
                    **job,
                    "operation": "teams_auth",
                    "payload": {
                        **payload,
                        "wait_seconds": _cloud_job_limit(payload.get("wait_seconds"), default=90),
                        "rejected_token_hashes": sorted(_current_teams_chat_token_hashes()),
                    },
                }
            )
            if reauth.get("error"):
                return {
                    "operation": operation,
                    "source_id": source_id,
                    "error": reauth["error"],
                    "error_type": reauth.get("error_type") or "teams_auth_required",
                    "retryable": True,
                }
            result = asyncio.run(_collect_conversation_on_device(job, payload, source_id, client, report_progress))
    except ConversationUploadError as exc:
        _raise_if_local_agent_lease_not_current(exc.response)
        return {"operation": operation, "source_id": source_id, "error": str(exc), "retryable": True}
    except RecordSchemaMismatch as exc:
        # No attempt succeeds until the daemon or the server is upgraded; the next scheduled sync asks again.
        return {"operation": operation, "source_id": source_id, "error": str(exc), "retryable": False}
    except Exception as exc:
        return {
            "operation": operation,
            "source_id": source_id,
            "error": str(exc),
            "error_type": type(exc).__name__,
            "retryable": True,
        }
    outcome: dict[str, Any] = {"operation": operation, "source_id": source_id, "counts": result.counts}
    if result.plan is not None:
        return {**outcome, "dry_run": True, "plan": result.plan}
    return {**outcome, "sync_started": True, **source_processing_receipt(result.processing)}


async def _collect_conversation_on_device(
    job: dict[str, Any],
    payload: dict[str, Any],
    source_id: str,
    client: ToolClient,
    report_progress: Callable[[dict[str, Any]], None] | None,
):
    """Collect one attempt of a conversation Source through the provider its descriptor names."""

    from apive.local_agent.conversation_executor import run_device_collection
    from apive.source_types import source_type_descriptor

    descriptor = source_type_descriptor(str(job.get("source_type") or ""))
    if descriptor is None or descriptor.conversation_provider is None:
        raise ValueError(f"source type {job.get('source_type')!r} has no conversation provider")

    def report(phase: str, completed: int, total: int) -> None:
        unit = "conversation" if phase == "fetching" else "message"
        _report_local_agent_progress(
            report_progress,
            _sync_progress_snapshot(phase=phase, completed=completed, total=total, unit=unit),
        )

    async with descriptor.conversation_provider.open(payload) as provider:
        return await run_device_collection(
            provider,
            client,
            source_id=source_id,
            local_agent_job_id=str(job["job_id"]),
            local_agent_attempt_count=int(job["attempt_count"]),
            config_revision=str(payload.get("source_config_revision") or ""),
            dry_run=bool(payload.get("dry_run")),
            force_full_sync=bool(payload.get("force_full_sync", False)),
            report=report,
        )


def _local_agent_job_source_client(
    job: dict[str, Any],
    payload: dict[str, Any],
    *,
    operation: str,
    client: ToolClient,
) -> tuple[str, ToolClient, dict[str, Any] | None]:
    source_id = str(job.get("source_id") or payload.get("source_id") or "").strip()
    if not source_id:
        return "", client, {"operation": operation, "error": "source_id is required"}
    if client.target.edition is Edition.OSS:
        return source_id, client, None
    workspace_id = str(job.get("workspace_id") or payload.get("workspace_id") or "").strip()
    if not workspace_id:
        return source_id, client, {
            "operation": operation,
            "source_id": source_id,
            "error": "workspace_id is required",
        }
    return source_id, client.for_workspace(workspace_id), None


def _report_local_agent_progress(
    reporter: Callable[[dict[str, Any]], None] | None,
    progress: dict[str, Any],
) -> None:
    if reporter is not None:
        reporter(progress)


def _sync_progress_snapshot(
    *,
    phase: str,
    completed: int | None = None,
    total: int | None = None,
    unit: str | None = None,
    source_time_start: str | None = None,
    source_time_end: str | None = None,
    changed: int | None = None,
    failed: int | None = None,
    memories_created: int | None = None,
) -> dict[str, Any]:
    from apive.sources.sync_progress import normalize_sync_progress_snapshot

    snapshot: dict[str, Any] = {"schema_version": 1, "phase": phase}
    if completed is not None and unit is not None:
        snapshot["progress"] = {"completed": completed, "unit": unit}
        if total is not None:
            snapshot["progress"]["total"] = total
    source_time_range = {key: value for key, value in (("start", source_time_start), ("end", source_time_end)) if value}
    if source_time_range:
        snapshot["source_time_range"] = source_time_range
    counts = {
        key: value
        for key, value in (
            ("changed", changed),
            ("failed", failed),
            ("memories_created", memories_created),
        )
        if value is not None
    }
    if counts:
        snapshot["counts"] = counts
    return normalize_sync_progress_snapshot(snapshot)


def _cloud_job_limit(value: Any, *, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(parsed, 0)


class _BrowserSessionCommands(click.Group):
    """Load browser providers only when Click resolves an adapter auth command."""

    def list_commands(self, ctx):
        browser_session.ensure_builtin_providers()
        return [descriptor.provider for descriptor in browser_session.registered_providers()]

    def get_command(self, ctx, cmd_name):
        browser_session.ensure_builtin_providers()
        try:
            descriptor = browser_session.get_provider(cmd_name)
        except ValueError:
            return None
        return _make_browser_session_group(descriptor)


@adapter.group("auth", cls=_BrowserSessionCommands)
def adapter_auth():
    """Refresh local authentication used by adapter-backed sources."""
    pass


def _is_jira_principal_change(upload_result: dict) -> bool:
    from apive.auth.jira_auth import JIRA_PRINCIPAL_CHANGED_CODE

    return upload_result.get("code") == JIRA_PRINCIPAL_CHANGED_CODE


def _principal_change_payload(upload_result: dict) -> dict:
    """Translate a Jira principal-change conflict into the signal the CLI emits."""
    detail = upload_result.get("detail")
    principal = detail if isinstance(detail, dict) else {}
    return {
        "error": "principal_changed",
        "origin": principal.get("origin"),
        "old_principal_id": principal.get("old_principal_id"),
        "new_principal_id": principal.get("new_principal_id"),
    }


def _cookie_hash(cookie_header: str) -> str:
    return hashlib.sha256(cookie_header.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _JiraSessionFanOut:
    """Workspaces that receive one captured Jira session.

    ``clients`` maps each receiving workspace to its scoped client. ``failures``
    are per-workspace results for workspaces whose Jira Sources could not be
    read. ``error`` is set when no workspace can receive the session.
    """

    clients: dict[str, Any]
    failures: tuple[dict, ...] = ()
    error: dict | None = None


def _jira_session_fan_out(client: Any, *, origin: str, workspace_id: str | None) -> _JiraSessionFanOut:
    """Select the workspaces that receive a captured Jira session for one origin.

    An explicit workspace receives it directly. Otherwise an account with one
    selectable workspace uploads there, including before its first Jira Source
    exists, and an account with several uploads to every workspace that has a
    Jira Source for this origin.
    """
    if workspace_id:
        return _JiraSessionFanOut(clients={workspace_id: client})
    listing = client.list_workspaces()
    if listing.get("error"):
        return _JiraSessionFanOut(clients={}, error=listing)
    selectable = [
        str(workspace["workspace_id"])
        for workspace in listing.get("workspaces") or []
        if workspace.get("selectable") and workspace.get("workspace_id")
    ]
    if not selectable:
        return _JiraSessionFanOut(
            clients={},
            error={"error": "no_selectable_workspace", "detail": "No workspace can receive the Jira session."},
        )
    if len(selectable) == 1:
        return _JiraSessionFanOut(clients={selectable[0]: client.for_workspace(selectable[0])})

    clients: dict[str, Any] = {}
    failures: list[dict] = []
    for selectable_id in selectable:
        scoped = client.for_workspace(selectable_id)
        origins = scoped.list_jira_origins()
        if origins.get("error"):
            failures.append(_jira_workspace_failure(selectable_id, origins))
            continue
        if any(
            entry.get("origin") == origin and entry.get("configured")
            for entry in origins.get("origins") or []
        ):
            clients[selectable_id] = scoped
    if not clients and not failures:
        return _JiraSessionFanOut(
            clients={},
            error={
                "error": "jira_source_not_found",
                "detail": f"No workspace has a Jira Source for {origin}. Pass --workspace-id to choose one.",
                "workspace_ids": selectable,
            },
        )
    return _JiraSessionFanOut(clients=clients, failures=tuple(failures))


def _jira_workspace_failure(workspace_id: str, response: dict) -> dict:
    return {
        "workspace_id": workspace_id,
        "status": "failed",
        "status_code": response.get("status_code"),
        "code": response.get("code"),
        "detail": response.get("detail") or response.get("error"),
    }


def _jira_upload_result(workspace_id: str, uploaded: dict) -> dict:
    """Describe one workspace's Jira session upload."""
    if _is_jira_principal_change(uploaded):
        principal = _principal_change_payload(uploaded)
        return {
            "workspace_id": workspace_id,
            "status": "principal_changed",
            "old_principal_id": principal["old_principal_id"],
            "new_principal_id": principal["new_principal_id"],
        }
    if uploaded.get("error"):
        return _jira_workspace_failure(workspace_id, uploaded)
    return {"workspace_id": workspace_id, "status": "uploaded", "session": uploaded}


def _jira_refresh_payload(origin: str, results: list[dict]) -> dict:
    payload: dict[str, Any] = {"origin": origin, "results": results}
    if any(result["status"] != "uploaded" for result in results):
        payload["error"] = "jira_session_upload_incomplete"
    return payload


async def run_watch_tick(*, base_url, browser, clients, last_hash, capture, log):
    """One watch iteration over every receiving workspace. Returns (action, new_last_hash).

    A local capture failure preserves the last accepted cookie and every remote session.
    ``clients`` maps each receiving workspace ID to its scoped client. The new
    cookie is recorded only when every workspace accepted it, so the next tick
    retries a partial upload. Pure over its injected collaborators (capture,
    clients, log) so it is unit-testable.
    """
    from apive.auth.jira_auth import JiraAuthSessionMissingError

    try:
        result = await capture(base_url, browser=browser)
    except browser_session.BrowserPrerequisiteMissingError as exc:
        log(f"Jira capture for {base_url} ({exc.code}): {exc.message}")
        return "prerequisite_missing", last_hash
    except browser_session.BrowserCaptureOperationalError as exc:
        log(f"Jira capture for {base_url} ({exc.code}): {exc.message}")
        return "operational_error", last_hash
    except JiraAuthSessionMissingError as exc:
        for client in clients.values():
            client.mark_jira_session_expired(base_url=base_url, error=str(exc))
        log(f"Jira session for {base_url} is not active; sign back into Jira in your browser. ({exc})")
        return "expired", None

    new_hash = _cookie_hash(result.cookie_header)
    if new_hash == last_hash:
        return "unchanged", last_hash

    statuses = set()
    for workspace_id, client in clients.items():
        outcome = _jira_upload_result(
            workspace_id,
            client.upload_jira_session(
                base_url=base_url,
                cookie_header=result.cookie_header,
                browser=result.browser,
            ),
        )
        statuses.add(outcome["status"])
        if outcome["status"] == "principal_changed":
            log(
                f"[{workspace_id}] A different Jira user is signed in for {base_url}; "
                "re-run refresh with --confirm-principal-change."
            )
        elif outcome["status"] == "failed":
            log(f"[{workspace_id}] Upload to Apive failed: {outcome['code'] or outcome['detail']}")
        else:
            log(f"[{workspace_id}] Refreshed Jira session for {base_url} (cookie {new_hash[:8]}).")
    if "failed" in statuses:
        return "transport_error", last_hash
    if "principal_changed" in statuses:
        return "principal_conflict", last_hash
    return "uploaded", new_hash


def _make_browser_session_group(descriptor):
    """Build an ``adapter auth <provider>`` group (status/list/forget/refresh).

    These commands manage the browser session stored on the remote Apive
    server over the active target. ``status``, ``list``, and ``forget`` ask the
    server about its stored session, and ``refresh`` captures the cookie from
    the local browser and uploads it, so the server owns the durable session.
    """
    provider = descriptor.provider
    if provider != "jira":
        raise NotImplementedError(
            f"Browser-session CLI is implemented for Jira only; {provider} needs its own ToolClient methods."
        )

    @click.group(name=provider, help=f"Manage the {descriptor.label} browser session on the server.")
    def group():
        """Manage the server's stored browser session for this provider.

        ``status``, ``list``, and ``forget`` talk to the remote Apive server
        for one workspace. ``refresh`` and ``watch`` capture the cookie from the
        local browser once and upload it to every workspace with a Jira Source
        for the origin, or to the workspace given by ``--workspace-id``.
        """

    def fan_out_or_emit(ctx, client, *, base_url: str, workspace_id: str | None) -> _JiraSessionFanOut | None:
        from apive.auth.jira_auth import canonical_jira_origin

        try:
            origin = canonical_jira_origin(base_url)
        except ValueError as exc:
            _emit_tool_payload(ctx, {"error": "invalid_base_url", "detail": str(exc)})
            return None
        fan_out = _jira_session_fan_out(client, origin=origin, workspace_id=workspace_id)
        if fan_out.error is not None:
            _emit_tool_payload(ctx, fan_out.error)
            return None
        if not fan_out.clients:
            _emit_tool_payload(ctx, _jira_refresh_payload(origin, list(fan_out.failures)))
            return None
        return fan_out

    @group.command("status")
    @click.option("--base-url", required=True, help=f"{descriptor.label} base URL.")
    @_workspace_id_option
    @click.pass_context
    def status_cmd(ctx, base_url, workspace_id):
        """Show the server's stored session status for an origin."""
        _emit_tool_payload(ctx, _tool_client(ctx, workspace_id).get_jira_session(base_url))

    @group.command("list")
    @_workspace_id_option
    @click.pass_context
    def list_cmd(ctx, workspace_id):
        """List known origins from the server."""
        _emit_tool_payload(ctx, _tool_client(ctx, workspace_id).list_jira_origins())

    @group.command("forget")
    @click.option("--base-url", required=True, help="Origin whose stored session to delete.")
    @_workspace_id_option
    @click.pass_context
    def forget_cmd(ctx, base_url, workspace_id):
        """Forget the local and server-side stored session for an origin."""
        from apive.auth.jira_auth import canonical_jira_origin
        from apive.auth.jira_browser_session import JiraBrowserSession

        origin = canonical_jira_origin(base_url)
        JiraBrowserSession().forget(origin=origin)
        _emit_tool_payload(ctx, _tool_client(ctx, workspace_id).forget_jira_session(origin))

    @group.command("refresh")
    @click.option("--base-url", required=True, help=f"{descriptor.label} base URL.")
    @click.option("--browser", default=None, help="Browser to read cookies from, for example chrome or edge.")
    @click.option("--confirm-principal-change", is_flag=True, help="Allow this session to replace a different user.")
    @_workspace_id_option
    @click.pass_context
    def refresh_cmd(ctx, base_url, browser, confirm_principal_change, workspace_id):
        """Capture the local browser session and upload it to each receiving workspace."""
        from apive.auth import jira_capture
        from apive.auth.jira_auth import JiraAuthSessionError, JiraAuthSessionMissingError

        fan_out = fan_out_or_emit(ctx, _tool_client(ctx, workspace_id), base_url=base_url, workspace_id=workspace_id)
        if fan_out is None:
            return
        try:
            result = asyncio.run(
                jira_capture.capture_and_prevalidate(
                    base_url,
                    browser=browser,
                    interactive=True,
                )
            )
        except browser_session.BrowserCaptureError as exc:
            _emit_tool_payload(ctx, {"error": exc.code, "detail": exc.message, "next_step": exc.message})
            return
        except JiraAuthSessionMissingError as exc:
            _emit_tool_payload(ctx, {"error": "no_session", "detail": str(exc)})
            return
        except (JiraAuthSessionError, ValueError) as exc:
            _emit_tool_payload(ctx, {"error": "auth_failed", "detail": str(exc)})
            return
        results = [
            _jira_upload_result(
                receiving_id,
                client.upload_jira_session(
                    base_url=result.origin,
                    cookie_header=result.cookie_header,
                    browser=result.browser,
                    confirm_principal_change=confirm_principal_change,
                ),
            )
            for receiving_id, client in fan_out.clients.items()
        ]
        _emit_tool_payload(ctx, _jira_refresh_payload(result.origin, [*results, *fan_out.failures]))

    @group.command("watch")
    @click.option("--base-url", required=True, help=f"{descriptor.label} base URL.")
    @click.option("--browser", default=None, help="Browser to read cookies from, for example chrome or edge.")
    @click.option(
        "--interval-seconds",
        type=int,
        default=WATCH_DEFAULT_INTERVAL_SECONDS,
        show_default=True,
        help="Seconds between re-capture attempts. Keep it under your Jira idle timeout.",
    )
    @_workspace_id_option
    @click.pass_context
    def watch_cmd(ctx, base_url, browser, interval_seconds, workspace_id):
        """Keep each receiving workspace's Jira session fresh by re-capturing on an interval."""
        from apive.auth import jira_capture

        fan_out = fan_out_or_emit(ctx, _tool_client(ctx, workspace_id), base_url=base_url, workspace_id=workspace_id)
        if fan_out is None:
            return
        for failure in fan_out.failures:
            click.echo(
                f"[{failure['workspace_id']}] Could not read Jira Sources; this workspace is not refreshed: "
                f"{failure['code'] or failure['detail']}"
            )

        async def _capture(url, *, browser=None):
            return await jira_capture.capture_and_prevalidate(url, browser=browser)

        async def _loop():
            last_hash = None
            previous_failure = None
            backoff = WATCH_BACKOFF_BASE_SECONDS
            while True:
                messages = []
                try:
                    action, last_hash = await run_watch_tick(
                        base_url=base_url,
                        browser=browser,
                        clients=fan_out.clients,
                        last_hash=last_hash,
                        capture=_capture,
                        log=messages.append,
                    )
                except Exception as exc:  # a daemon must survive any single-tick failure
                    click.echo(f"Jira watch tick failed: {exc}")
                    action = "transport_error"
                failure = (
                    (action, messages) if action in ("prerequisite_missing", "operational_error", "expired") else None
                )
                if failure is None or failure != previous_failure:
                    for message in messages:
                        click.echo(message)
                previous_failure = failure
                if action == "transport_error":
                    await asyncio.sleep(min(backoff, WATCH_BACKOFF_MAX_SECONDS))
                    backoff = min(backoff * 2, WATCH_BACKOFF_MAX_SECONDS)
                    continue
                backoff = WATCH_BACKOFF_BASE_SECONDS
                await asyncio.sleep(interval_seconds)

        try:
            asyncio.run(_loop())
        except KeyboardInterrupt:
            click.echo("Stopped Jira session watch.")

    return group


# ---------------------------------------------------------------------------
# auth group
# ---------------------------------------------------------------------------


@cli.group()
def auth():
    """Manage browser-session authentication helpers."""
    pass


@auth.command("teams")
@click.option("--region", default="emea", type=click.Choice(["emea", "amer", "apac"]), help="Teams API region")
def auth_teams(region: str):
    """Authenticate with Microsoft Teams through Keychain and Teams Web."""

    from apive.auth.teams_auth import TeamsAuthenticator

    authenticator = TeamsAuthenticator()
    console.print("[bold]Loading Teams session...[/]\n")

    try:
        token_data = authenticator.authenticate(region=region, wait_seconds=300)
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc

    tokens = token_data.get("tokens", {})
    console.print(f"[green]Captured {len(tokens)} tokens:[/]")

    from datetime import datetime, timezone

    table = Table()
    table.add_column("Audience")
    table.add_column("Scopes")
    table.add_column("Expires")

    for audience, info in tokens.items():
        expires_at = info.get("expiresAt", 0)
        if expires_at:
            exp_str = datetime.fromtimestamp(expires_at, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        else:
            exp_str = "unknown"
        scopes = info.get("scopes", "")[:60]
        table.add_row(audience, scopes, exp_str)
    console.print(table)

    # Verify with a test API call
    console.print("\n[dim]Verifying token with Teams API...[/]")
    chat_token = authenticator.get_token_for_audience(tokens, "https://ic3.teams.office.com")
    if chat_token:
        import httpx

        from apive.system_proxy import system_proxy_sync_transport

        try:
            with httpx.Client(transport=system_proxy_sync_transport()) as client:
                resp = client.get(
                    f"https://teams.cloud.microsoft/api/chatsvc/{region}/v1/users/ME/conversations",
                    headers={"Authorization": f"Bearer {chat_token}"},
                    params={"view": "msnp24Equivalent", "pageSize": 3},
                )
            if resp.status_code == 200:
                data = resp.json()
                convs = data.get("conversations", [])
                console.print(f"[green]API verified: {len(convs)} conversations returned[/]")
                for c in convs[:3]:
                    topic = c.get("threadProperties", {}).get("topic", "(untitled)")
                    console.print(f"  [dim]{topic[:60]}[/]")
            else:
                console.print(f"[yellow]API returned {resp.status_code}[/]")
        except Exception as e:
            console.print(f"[yellow]API verification failed: {e}[/]")
    else:
        console.print("[yellow]No Chat API token found — skipping verification[/]")

    if authenticator.keychain_session_available:
        console.print("\n[bold green]Done! Teams session saved to the OS keychain.[/]")
    else:
        console.print(
            "\n[bold yellow]Teams is connected for this command, but the access token could not be saved "
            "to the OS keychain.[/]"
        )


@auth.command("status")
def auth_status():
    """Show authentication status for all configured sources."""
    from apive.auth.teams_auth import TeamsAuthenticator

    tokens = TeamsAuthenticator.load_tokens()
    if not tokens:
        console.print("[yellow]No Teams tokens found.[/]")
        console.print("Run: [bold]apive auth teams[/] to authenticate.")
        return

    expiry = TeamsAuthenticator.check_token_expiry(tokens)

    from rich.table import Table as RichTable

    table = RichTable(title="Teams Authentication")
    table.add_column("Audience")
    table.add_column("Status")
    table.add_column("Expires")

    from datetime import datetime, timezone

    for audience, valid in expiry.items():
        info = tokens.get(audience, {})
        expires_at = info.get("expiresAt", 0) if isinstance(info, dict) else 0
        if expires_at:
            exp_str = datetime.fromtimestamp(expires_at, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        else:
            exp_str = "unknown"
        status = "[green]valid[/]" if valid else "[red]expired[/]"
        table.add_row(audience, status, exp_str)

    console.print(table)


# ---------------------------------------------------------------------------
# maintenance group
# ---------------------------------------------------------------------------


@cli.group()
def maintenance():
    """Inspect and repair local storage/index consistency."""
    pass


class _Termination:
    """Whether the process was asked to terminate while a command ran."""

    requested = False


@contextlib.contextmanager
def _cancelling_on_sigterm() -> Iterator[_Termination]:
    """Cancel the running task when the process is asked to terminate, as Ctrl-C does.

    What the task is doing then ends the way cancelled work ends, with its
    clean-up, instead of being cut off with the process. Signals reach a
    command only in the main thread of a POSIX process; anywhere else the
    block runs without this.
    """
    termination = _Termination()
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None

    def cancel() -> None:
        termination.requested = True
        task.cancel()

    try:
        loop.add_signal_handler(signal.SIGTERM, cancel)
    except (NotImplementedError, RuntimeError, ValueError):
        yield termination
        return
    try:
        yield termination
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


_VECTOR_INDEX_STATUS_TEXT = {
    "ready": "[green]ready[/]: built with the embedding model in use",
    "reindex_required": "[red]reindex required[/]: vector search is off until the index is rebuilt",
    "reindexing": "[yellow]a rebuild is running[/]",
    "awaiting_validation": "[yellow]waiting[/]: the embedding model has not passed a check yet",
    "not_configured": "[dim]no embedding model is configured[/]",
}
# What each corpus of the vector index holds, as the reindex command names it.
_CORPUS_ITEMS = {MEMORY_CORPUS: "memories", PASSAGE_CORPUS: "passages"}


@maintenance.command("reindex")
@click.option("--check", "mode", flag_value="check", default=True, help="Report the index and what a rebuild would do.")
@click.option("--apply", "mode", flag_value="apply", help="Rebuild the index and switch to it.")
@click.option(
    "--drop-earlier-vectors",
    is_flag=True,
    help="With --apply, rebuild although the index holds vectors of an earlier release that the rebuild leaves out.",
)
@click.option("--keep-previous-index", is_flag=True, help="Retain the previous vector collections after the switch.")
@click.pass_context
def maintenance_reindex(ctx, mode: str, drop_earlier_vectors: bool, keep_previous_index: bool):
    """Rebuild the vector index for the embedding model.

    A rebuild embeds every Source Passage into a new index, verifies it and
    switches to it; the previous index is deleted afterwards. It is for an
    embedding candidate that passed its check and waits for the index, or for
    the embedding model in use when the index was built with another one.
    While it runs no Source syncs and no passage is changed; search keeps
    answering from the previous index.

    --check, the default, changes nothing and asks no model. --apply checks
    an embedding model in use that has not passed a check yet before it
    rebuilds for it. --apply exits with status 1 when the rebuild is refused,
    fails or is interrupted; the index in use is then the one it was.

    An index that still holds vectors this server keeps no collection for,
    such as the Memory vectors of an index 0.3 built, loses them in a rebuild,
    and the release that wrote them can no longer open the index. --apply
    refuses that rebuild unless --drop-earlier-vectors is given.
    """

    async def _run() -> int:
        from apive.llm.providers import ModelConfigError
        from apive.server.model_settings import ModelSettings
        from apive.runtime import DefaultRuntimeProvider
        from apive.storage.adapters.sqlite import SqlitePassageStore

        config: AppConfig = ctx.obj["config"]
        settings = ModelSettings(config, DefaultRuntimeProvider())
        db = await _get_db(config, diagnostic=mode == "check")
        try:
            view = await settings.vector_index(db, read_only=mode == "check")
            passages = await SqlitePassageStore(db).count()
            in_use = view.in_use
            table = Table(title="Vector index", show_header=False)
            table.add_column("Setting", style="bold")
            table.add_column("Value")
            table.add_row("Status", _VECTOR_INDEX_STATUS_TEXT[view.status])
            if in_use is None:
                table.add_row("Index in use", "[dim]none[/]")
            else:
                model = (in_use["profile"] or {}).get("model_id", "unknown")
                table.add_row(
                    "Index in use",
                    ", ".join(collection["collection_name"] for collection in in_use["collections"].values())
                    + " "
                    f"({model}, {in_use['dimension']} dimensions"
                    + (", adopted" if in_use["adopted"] else "")
                    + ")",
                )
            table.add_row("Source passages", str(passages))
            table.add_row(
                "A rebuild would be for",
                {
                    "candidate": "the embedding candidate that waits for the index",
                    "active": "the embedding model in use",
                    None: "[dim]nothing: no rebuild can start[/]",
                }[view.reindex_target],
            )
            console.print(table)
            drops = view.rebuild_drops if view.reindex_target is not None else ()
            if drops:
                console.print(
                    "[yellow]The index in use still holds "
                    + " and ".join(f"{_CORPUS_ITEMS.get(corpus, corpus)} vectors" for corpus in drops)
                    + " written by an earlier release. A rebuild leaves them out, and that release can no "
                    "longer open the index afterwards"
                    + (": Apive 0.3.0b1 cannot open an index 0.4 rebuilt" if MEMORY_CORPUS in drops else "")
                    + ". To keep the way back, stop Apive and copy its data directory first.[/]"
                )
            if view.status == "ready" and view.reindex_target == "active":
                console.print(
                    "The index in use was adopted: its vectors were in place before it was recorded, "
                    "and the model they came from is assumed. A rebuild is possible, not required."
                )
            if mode == "check":
                if view.reindex_target is not None:
                    console.print("Run `apive maintenance reindex --apply` to rebuild the index.")
                if view.status == "awaiting_validation" and view.reindex_target == "active":
                    console.print(
                        "--apply checks the embedding model first: stored vectors of its length "
                        "can be adopted as they are, and are rebuilt on request."
                    )
                return 0

            if drops and not drop_earlier_vectors:
                console.print(
                    "[red]The rebuild did not start: it would drop vectors of an earlier release. "
                    "Run it again with --drop-earlier-vectors once you have the copy you need.[/]"
                )
                return 1

            def progress(corpus: str, indexed: int, total: int) -> None:
                console.print(f"  [dim]{indexed}/{total} {_CORPUS_ITEMS[corpus]} embedded[/]")

            with _cancelling_on_sigterm() as termination:
                try:
                    finished = await settings.run_reindex(db, progress=progress, delete_replaced=not keep_previous_index)
                except ModelConfigError as exc:
                    console.print(f"[red]The rebuild did not start ({exc.code}): {exc.message}[/]")
                    return 1
                except asyncio.CancelledError:
                    if not termination.requested:
                        raise
                    console.print(
                        "[red]The rebuild was interrupted. "
                        "The index in use is unchanged; run the command again.[/]"
                    )
                    return 1
            if finished["state"] != "active":
                console.print(
                    f"[red]The rebuild failed ({finished['error_code']}). "
                    "The index in use is unchanged; run the command again.[/]"
                )
                return 1
            collections = finished["collections"]
            console.print(
                "[green]The index was rebuilt: "
                + " and ".join(
                    f"{collections[corpus]['vector_count']} {_CORPUS_ITEMS[corpus]} "
                    f"in {collections[corpus]['collection_name']}"
                    for corpus in collections
                )
                + ".[/]"
            )
            return 0
        finally:
            await db.close()

    if mode == "apply":
        from apive.client.local_reindex import delegate_reindex

        if delegate_reindex(ctx.obj["config"], drop_earlier_vectors=drop_earlier_vectors,
                            keep_previous_index=keep_previous_index):
            return
    raise SystemExit(asyncio.run(_run()))


cli.add_command(maintenance_reindex)


@maintenance.command("migrate-device-packages")
@click.option("--check", "mode", flag_value="check", default=True, help="List the Sources and what applying would do.")
@click.option("--apply", "mode", flag_value="apply", help="Take a recovery point, then move each Source.")
@click.option("--source", "source_ids", multiple=True, help="Only this Source (repeatable).")
@click.option("--json", "as_json", is_flag=True, help="Print the result as JSON.")
@click.pass_context
def maintenance_migrate_device_packages(ctx, mode: str, source_ids: tuple[str, ...], as_json: bool):
    """Move Jira, GitHub repository and local Markdown Sources off their device package path onto device acquisition.

    A Jira Source set to local agent sync, a GitHub repository Source set to
    local push, or a local Markdown Source whose files the daemon uploaded to
    a server inbox, holds what the device submitted as packages. Each such
    Source moves once: every package its Units hold is rewritten to the input
    the type's Gene reads, replayed without forced extraction, so only Units
    whose content the rewrite changes are extracted, and the Source then runs
    on its owner's device. Jira issues move to their jira-<KEY> Documents with
    their Memories' Support.

    --check, the default, changes nothing. It names the Units whose content
    the rewrite changes, and refuses a Source with a package the Gene's form
    cannot be rebuilt from, with two Units that map to one Document, or with a
    GitHub file whose Document the configured repository names differently.
    --apply first takes a recovery point (`apive backup list`), so stop
    the Apive server before it. A Source whose replay fails keeps its
    package path and moves the next time --apply runs. Until a Source moves,
    it does not sync.
    """

    async def _run() -> int:
        from apive.pipeline.package_migration import (
            apply_package_migration,
            package_path_sources,
            plan_package_migration,
        )
        from apive.runtime import DefaultRuntimeProvider
        from apive.server.admin_api import SELF_HOSTED_WORKSPACE_ID
        from apive.storage.document_store import LocalDocumentStore
        from apive.storage.recovery_points import PRE_MIGRATION, UpgradeError

        config: AppConfig = ctx.obj["config"]
        db = await _get_db(config, diagnostic=mode == "check")
        try:
            sources = [
                source for source in await package_path_sources(db) if not source_ids or source["id"] in source_ids
            ]
            if mode == "check":
                doc_store = LocalDocumentStore(config.storage.docs_path)
                plans = [await plan_package_migration(db, doc_store, source) for source in sources]
                _print_package_migration([plan.to_payload() for plan in plans], as_json=as_json)
                if plans and not as_json:
                    console.print("Run `apive maintenance migrate-device-packages --apply` to move them.")
                return 1 if any(plan.refused for plan in plans) else 0
            if not sources:
                _print_package_migration([], as_json=as_json)
                return 0
            try:
                point = await db.take_recovery_point(PRE_MIGRATION)
            except UpgradeError as exc:
                raise click.ClickException(str(exc)) from exc
            if not as_json:
                console.print(f"Took recovery point {point.id}; `apive backup restore {point.id}` undoes this run.")
            runtime = await DefaultRuntimeProvider().build_sync_runtime(db, config)
            results = [
                await apply_package_migration(
                    db, config, str(source["id"]), jobs=db, runtime=runtime, workspace_id=SELF_HOSTED_WORKSPACE_ID
                )
                for source in sources
            ]
            _print_package_migration([result.to_payload() for result in results], as_json=as_json)
            return 0 if all(result.status == "migrated" for result in results) else 1
        finally:
            await db.close()

    raise SystemExit(asyncio.run(_run()))


def _print_package_migration(rows: list[dict[str, Any]], *, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps({"sources": rows}, indent=2))
        return
    if not rows:
        console.print("No Source is on a device package path.")
        return
    table = Table(title="Sources on a device package path")
    table.add_column("Source", style="bold")
    table.add_column("Type")
    table.add_column("Packages", justify="right")
    table.add_column("Changed", justify="right")
    table.add_column("Moved", justify="right")
    table.add_column("Result")
    for row in rows:
        if row["refused"]:
            causes = [
                f"{len(row['unrebuildable'])} item(s) not rebuildable" if row["unrebuildable"] else "",
                f"{len(row['collisions'])} collision(s)" if row["collisions"] else "",
                f"{len(row['id_changes_refused'])} file(s) the configured repository names differently"
                if row["id_changes_refused"]
                else "",
            ]
            result = "[red]refused[/]: " + ", ".join(cause for cause in causes if cause)
        else:
            result = {
                None: "[green]ready[/]",
                "migrated": "[green]moved to the device[/]",
                "replay_failed": f"[red]replay {row.get('sync_status')}[/]: {row.get('error') or ''}",
            }.get(row.get("status"), str(row.get("status")))
        table.add_row(
            f"{row['source_name']} ({row['source_id']})",
            row["source_type"],
            str(row["units"]),
            str(len(row["changed_document_ids"])),
            str(len(row["moved_document_ids"])),
            result,
        )
    console.print(table)


# ---------------------------------------------------------------------------
# backup group
# ---------------------------------------------------------------------------


@cli.group("backup")
def backup():
    """List and restore the recovery points of the local data.

    Apive takes a recovery point of the database and the vector index
    before a new release upgrades them, and keeps the newest one of each of
    the three most recent schema versions. Restoring one puts the data back
    as it was before that upgrade.
    """
    pass


def _byte_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    value = size / 1024
    for unit in ("KB", "MB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


@backup.command("list")
@click.pass_context
def backup_list(ctx):
    """List the recovery points, newest first."""
    from apive.storage.database import latest_schema_version
    from apive.storage.recovery_points import RecoveryPoints

    points = RecoveryPoints.for_config(ctx.obj["config"])
    found = points.list()
    if not found:
        console.print(f"No recovery points in {points.directory}.")
        return
    readable = latest_schema_version()
    table = Table(title=f"Recovery points in {points.directory}")
    table.add_column("ID", style="bold")
    table.add_column("Taken")
    table.add_column("Schema", justify="right")
    table.add_column("Taken by")
    table.add_column("Vectors")
    table.add_column("Size", justify="right")
    for point in found:
        schema = str(point.schema_version)
        if point.schema_version > readable:
            schema += " [dim](newer release)[/]"
        table.add_row(
            point.id,
            point.created_at.astimezone().strftime("%Y-%m-%d %H:%M"),
            schema,
            point.taken_by_release,
            "yes" if point.includes_vectors else "no",
            _byte_size(point.size_bytes()),
        )
    console.print(table)
    console.print(f"This release reads schema {readable} and older. Restore one with `apive backup restore ID`.")


@backup.command("create")
@click.pass_context
def backup_create(ctx):
    """Take a complete recovery point while the server is stopped."""
    from apive.storage.recovery_points import MANUAL, RecoveryPoints, UpgradeError

    points = RecoveryPoints.for_config(ctx.obj["config"])
    lock = points.lock(role="backup")
    try:
        lock.acquire(exclusive=True)
        point = points.create(MANUAL)
    except UpgradeError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        lock.release()
    click.echo(point.id)


@backup.command("export")
@click.option("--output", type=click.Path(path_type=Path, file_okay=False), required=True)
@click.pass_context
def backup_export(ctx, output: Path):
    """Export source settings, document metadata and Markdown without provider credentials."""
    from apive.server.diagnostics import export_data
    from apive.storage.database.diagnostics import DiagnosticDatabase
    from apive.storage.recovery_points import UpgradeError

    async def run():
        config = ctx.obj["config"]
        try:
            db = await DiagnosticDatabase.open(config)
            try:
                await export_data(db, config, output)
            finally:
                await db.close()
        except (UpgradeError, OSError) as exc:
            raise click.ClickException(str(exc)) from exc

    asyncio.run(run())
    click.echo(f"Exported to {output}")


@cli.command("doctor")
@click.option("--strict", is_flag=True, help="Fail on warnings as well as errors.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def doctor(ctx, strict: bool, as_json: bool):
    """Inspect the local installation without preparing or upgrading its data."""
    from apive.server.doctor import check_installation

    checks = asyncio.run(check_installation(ctx.obj["config"]))
    if as_json:
        click.echo(json.dumps(checks, indent=2))
    else:
        for name, check in checks.items():
            click.echo(f"{name}: {check['status']}  {check['details']}")
            if "action" in check:
                click.echo(f"  {check['action']}")
    if any(c["status"] == "error" or (strict and c["status"] == "warn") for c in checks.values()):
        ctx.exit(1)


@backup.command("restore")
@click.argument("point_id", metavar="ID")
@click.option("--yes", is_flag=True, help="Restore without asking for confirmation.")
@click.option("--check", is_flag=True, help="Verify the point and disk budget without replacing data.")
@click.pass_context
def backup_restore(ctx, point_id: str, yes: bool, check: bool):
    """Put the database and vector index of recovery point ID back in place.

    The data being replaced is first kept as a new recovery point, so a
    restore can itself be undone. Stop the Apive server first: the restore
    is refused while any Apive process has the data open. Complete points restore documents too. The next start of a release newer than the restored
    data upgrades it again.
    """
    from apive.storage.database import latest_schema_version
    from apive.storage.recovery_points import RecoveryPoints, UpgradeError

    points = RecoveryPoints.for_config(ctx.obj["config"])
    try:
        if check:
            points.check_restore(point_id, readable_schema_version=latest_schema_version())
            click.echo(f"Verified recovery point {point_id}.")
            return
        point = points.get(point_id)
        if not yes:
            click.confirm(
                f"Replace the database, vector index and bundled documents in {ctx.obj['config'].base_dir} with recovery point "
                f"{point.id} (schema {point.schema_version}, taken {point.created_at.astimezone():%Y-%m-%d %H:%M})?",
                abort=True,
            )
        result = points.restore(point.id, readable_schema_version=latest_schema_version())
    except UpgradeError as exc:
        raise click.ClickException(str(exc)) from exc
    console.print(f"[green]Restored recovery point {result.restored.id}.[/]")
    if result.replaced is not None:
        console.print(f"The data it replaced is kept as recovery point {result.replaced.id}.")
    if result.restored.schema_version < latest_schema_version():
        console.print(
            f"The restored data has schema {result.restored.schema_version}; this release upgrades it to "
            f"schema {latest_schema_version()} when it next starts. Start the release you want to run."
        )


# ---------------------------------------------------------------------------
# config group
# ---------------------------------------------------------------------------


cli.add_command(backup_restore)


@cli.group("config")
def config_group():
    """View and manage configuration."""
    pass


async def _active_model_rows(config: AppConfig) -> dict[str, str]:
    """Describe the optional local embedding model without exposing its key.

    The database holds the models saved in Settings. Before it exists, the
    models are the ones the APIVE_* variables describe.
    """
    from apive.llm.bindings import environment_binding, key_source, resolve_active_binding, translate_stored_settings
    from apive.llm.providers import provider_descriptor

    stored_credential = False
    if Path(config.storage.db_path).exists():
        db = await _get_db(config, diagnostic=True)
        try:
            legacy = await db.inspect_legacy_embedding()
            translated = None
            if legacy is not None:
                model, base_url, stored_credential = legacy
                translated = translate_stored_settings(
                    "embedding", model=model, base_url=base_url, api_key=None, defaults=config.llm
                )
            if translated:
                binding = translated[0]
            else:
                stored_credential = False
                binding = await resolve_active_binding(db, config, "embedding")
        finally:
            await db.close()
    else:
        source = "environment" if config.server.llm_config_writable else "deployment"
        binding = environment_binding(config, "embedding", config_source=source)

    if binding is None:
        return {"Embedding model": "Not configured (optional)"}
    credential = {
        "api_key": "API key from the environment"
        if not stored_credential and key_source(binding) == "environment"
        else "API key saved in Settings",
        "environment": "provider credentials from the environment",
        "none": "no credential",
    }[binding.auth_strategy]
    return {
        "Embedding model": f"{binding.model_id} ({provider_descriptor(binding.provider).label})",
        "Embedding endpoint": binding.endpoint or "[dim]set by the route[/]",
        "Embedding credential": credential,
        "Embedding status": f"{binding.state.replace('_', ' ')}, from {binding.config_source}",
    }


@config_group.command("show")
@click.pass_context
def config_show(ctx):
    """Display current configuration."""
    config: AppConfig = ctx.obj["config"]

    if not _has_server_runtime():
        click.echo(f"Base directory: {config.base_dir}")
        click.echo(f"CLI config: {_cli_config_path()}")
        click.echo(f"Active target: {_read_cli_config()['active'] or 'local default'}")
        click.echo("Embedding model: not applicable (slim apive-collector installation)")
        return

    console.print("\n[bold]Apive Configuration[/]\n")

    info = {
        "Base directory": str(config.base_dir),
        "Database": config.storage.db_path,
        "ChromaDB": config.storage.chroma_path,
        "Documents": config.storage.docs_path,
        **asyncio.run(_active_model_rows(config)),
        "Dedup threshold": str(config.memory.dedup_cosine_threshold),
        "Default top_k": str(config.retrieval.default_top_k),
        "RRF k": str(config.retrieval.rrf_k),
        "Recency half-life": f"{config.retrieval.recency_half_life_days} days",
    }

    table = Table(show_header=False)
    table.add_column("Setting", style="bold")
    table.add_column("Value")
    for key, val in info.items():
        table.add_row(key, val)
    console.print(table)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    cli()
