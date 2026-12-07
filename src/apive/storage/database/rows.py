"""Row conversions and small helpers the SQLite database modules share."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from datetime import date, datetime, timezone
from typing import Any, Mapping

import aiosqlite

from apive.models import (
    ContentItem,
    DocumentRecord,
    Entity,
    ReplacementKind,
    SourceSyncInput,
    SourceSyncRun,
    SourceUnitInput,
    Visibility,
    slugify,
)
from apive.sources.activity import (
    SourceActivityLease,
)
from apive.storage.admin_source import (
    SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES,
)
from apive.storage.memory_records.source_derivation import (
    SOURCE_DERIVATION_COMPLETED,
    SOURCE_DERIVATION_PENDING,
    SOURCE_DERIVATION_RETRYABLE_FAILURE,
)
from apive.storage.vector_corpora import MEMORY_CORPUS, PASSAGE_CORPUS



logger = logging.getLogger(__name__)

# The refusal code of a switch whose corpus changed after the rebuild verified it.
_CORPUS_CHANGED = {MEMORY_CORPUS: "memories_changed", PASSAGE_CORPUS: "passages_changed"}

# How long a statement waits for a lock another connection holds.
_BUSY_TIMEOUT_MS = 5000


def _projection_retry_comparison_json(
    payload: Mapping[str, object],
    *,
    carried_profile_deferred_ids: frozenset[str] = frozenset(),
) -> str:
    """Normalize only the additive pre-profile payload shape for retry identity."""

    normalized = dict(payload)
    raw_revisions = payload.get("observation_revisions", [])
    if not isinstance(raw_revisions, list):
        raise ValueError("invalid projection retry payload")
    revisions: list[object] = []
    for raw in raw_revisions:
        if not isinstance(raw, Mapping):
            raise ValueError("invalid projection retry Observation Revision")
        revision = dict(raw)
        if revision.get("evidence_profile") is None or str(revision.get("id")) in carried_profile_deferred_ids:
            revision.pop("evidence_profile", None)
        revisions.append(revision)
    normalized["observation_revisions"] = revisions
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"))


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


async def _drain_task_despite_cancellation(task: asyncio.Future[Any]) -> Any:
    """Wait for transaction cleanup even if the caller is cancelled repeatedly."""

    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


def _agent_session_source_id_for_owner(client: str, owner_user_id: str) -> str:
    owner_fingerprint = hashlib.sha256(owner_user_id.encode("utf-8")).hexdigest()[:16]
    return f"src-agent-sessions-{slugify(client)[:32]}-{owner_fingerprint}"


def _legacy_agent_session_client(source_id: str) -> str:
    prefix = "src-agent-sessions-"
    if source_id == "src-agent-sessions":
        return ""
    if not source_id.startswith(prefix):
        return ""
    suffix = source_id[len(prefix) :]
    if suffix.startswith("claude-code"):
        return "claude-code"
    if suffix.startswith("codex"):
        return "codex"
    return suffix.rsplit("-", 1)[0]



def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _model_validation_columns(validation: Mapping[str, Any]) -> tuple[Any, Any, Any, Any]:
    return (
        validation["checked_at"],
        validation["digest"],
        json.dumps(validation.get("facts") or {}, sort_keys=True),
        validation.get("error_code"),
    )


def _model_binding_from_row(row: Any) -> dict[str, Any]:
    stored = dict(row)
    validation = None
    if stored["validated_at"] is not None:
        validation = {
            "checked_at": stored["validated_at"],
            "digest": stored["validation_digest"],
            "facts": json.loads(stored["validation_facts_json"] or "{}"),
            "error_code": stored["validation_error_code"],
        }
    return {
        "kind": stored["kind"],
        "slot": stored["slot"],
        "provider": stored["provider"],
        "endpoint": stored["endpoint"],
        "origin": stored["origin"],
        "auth_strategy": stored["auth_strategy"],
        "options": json.loads(stored["options_json"] or "{}"),
        "secret_ref": stored["secret_ref"],
        "model_id": stored["model_id"],
        "route": stored["route"],
        "parameters": json.loads(stored["parameters_json"] or "{}"),
        "token_limits": json.loads(stored["token_limits_json"] or "{}"),
        "native_schema": None if stored["native_schema"] is None else bool(stored["native_schema"]),
        "config_source": stored["config_source"],
        "state": stored["state"],
        "validation": validation,
        "updated_at": stored["updated_at"],
    }


def _vector_index_from_row(row: Any, collections: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """An index record; ``collections`` maps each corpus to its ``collection_name``, ``item_count`` and ``vector_count``."""
    stored = dict(row)
    return {
        "id": stored["id"],
        "fingerprint": stored["fingerprint"],
        "collections": collections,
        "state": stored["state"],
        "adopted": bool(stored["adopted"]),
        "dimension": stored["dimension"],
        "profile": json.loads(stored["profile_json"] or "{}"),
        "binding_slot": stored["binding_slot"],
        "binding_saved_at": stored["binding_saved_at"],
        "error_code": stored["error_code"],
        "lease_expires_epoch": stored["lease_expires_epoch"],
        "runner": json.loads(stored["runner_json"]) if stored["runner_json"] else None,
        "created_at": stored["created_at"],
        "started_at": stored["started_at"],
        "finished_at": stored["finished_at"],
        "activated_at": stored["activated_at"],
    }


def _document_item_extra_json(doc: DocumentRecord) -> str | None:
    return json.dumps(doc.item_extra, sort_keys=True) if doc.item_extra else None


def _today_iso() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _utc_iso(dt: datetime | None) -> str:
    value = dt or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime values must include timezone information")
    return value.astimezone(timezone.utc).isoformat()


def _parse_utc_iso(value: object) -> datetime | None:
    """A stored ISO-8601 time, or ``None`` when it is missing or malformed."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def _lifecycle_memory_version(row: Any | None) -> str:
    if row is None:
        return ""
    digest = hashlib.sha256(
        "\x1f".join(
            (
                str(row["status"] or ""),
                str(row["content_hash"] or ""),
                str(row["updated_at"] or ""),
            )
        ).encode("utf-8")
    ).hexdigest()[:16]
    return f"memory-version-{digest}"


def _non_empty_string(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None




def _validate_replacement_kind(value: str) -> ReplacementKind:
    if value not in {"revision", "supersession"}:
        raise ValueError(f"Unsupported memory replacement kind: {value}")
    return value  # type: ignore[return-value]


# A derivation in these states can still be resumed and committed.
_UNAPPLIED_DERIVATION_STATUSES_SQL = ", ".join(
    f"'{status}'"
    for status in (SOURCE_DERIVATION_PENDING, SOURCE_DERIVATION_RETRYABLE_FAILURE, SOURCE_DERIVATION_COMPLETED)
)


def _source_unit_input_from_row(row) -> SourceUnitInput:
    return SourceUnitInput(
        source_unit_id=str(row["source_unit_id"]),
        unit_revision_id=str(row["unit_revision_id"]),
        source_id=str(row["source_id"]),
        document_id=str(row["document_id"]),
        item=ContentItem.from_payload(json.loads(str(row["item_json"]))),
        raw_content_uri=row["raw_content_uri"],
        raw_content_type=str(row["raw_content_type"]),
        raw_content_sha256=row["raw_content_sha256"],
        normalized_content_uri=row["normalized_content_uri"],
        normalized_content_hash=row["normalized_content_hash"],
        pdf_content_uri=row["pdf_content_uri"],
        recorded_at=_parse_dt(row["recorded_at"]),
    )


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s)


def _parse_date(s: str | None) -> date | None:
    if not s:
        return None
    return date.fromisoformat(str(s)[:10])


def _source_schedule_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "enabled": bool(row.get("sync_schedule_enabled")),
        "interval_minutes": int(
            row.get("sync_schedule_interval_minutes") or SOURCE_SYNC_SCHEDULE_DEFAULT_INTERVAL_MINUTES
        ),
        "next_run_at": row.get("sync_schedule_next_at"),
        "updated_at": row.get("sync_schedule_updated_at"),
    }


def _source_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    source = dict(row)
    source["config"] = json.loads(source["config"])
    source["project_binding"] = json.loads(source["project_binding"]) if source.get("project_binding") else None
    source["sync_schedule"] = _source_schedule_from_row(source)
    return source


def _source_sync_run_from_row(
    row: Mapping[str, Any],
    *,
    coalesced: bool = False,
    source_activity: SourceActivityLease | None = None,
) -> SourceSyncRun:
    data = dict(row)
    return SourceSyncRun(
        run_id=str(data["run_id"]),
        workspace_id=str(data["workspace_id"]),
        source_id=str(data["source_id"]),
        trigger=str(data["trigger"]),
        status=str(data["status"]),
        force_full_sync=bool(data["force_full_sync"]),
        input_snapshot_id=data.get("input_snapshot_id"),
        rerun_input_snapshot_id=data.get("rerun_input_snapshot_id"),
        input_generation_watermark=data.get("input_generation_watermark"),
        rerun_input_generation_watermark=data.get("rerun_input_generation_watermark"),
        source_config_revision=data.get("source_config_revision"),
        rerun_source_config_revision=data.get("rerun_source_config_revision"),
        predecessor_activity_id=data.get("predecessor_activity_id"),
        rerun_predecessor_activity_id=data.get("rerun_predecessor_activity_id"),
        retry_failed_items=bool(data.get("retry_failed_items")),
        rerun_retry_failed_items=bool(data.get("rerun_retry_failed_items")),
        reprocess_document_ids=tuple(json.loads(data.get("reprocess_document_ids_json") or "[]")),
        coalesced=coalesced,
        lease_owner=data.get("lease_owner"),
        lease_expires_at=_parse_dt(data.get("lease_expires_at")),
        lease_attempt_count=int(data.get("lease_attempt_count") or 0),
        recovery_count=int(data.get("recovery_count") or 0),
        rerun_requested=bool(data.get("rerun_requested")),
        next_attempt_at=_parse_dt(data.get("next_attempt_at")),
        error_message=data.get("error_message"),
        progress=json.loads(data["progress_json"]) if data.get("progress_json") else None,
        progress_revision=int(data.get("progress_revision") or 0),
        progress_updated_at=_parse_dt(data.get("progress_updated_at")),
        created_at=_parse_dt(data.get("created_at")),
        updated_at=_parse_dt(data.get("updated_at")),
        started_at=_parse_dt(data.get("started_at")),
        completed_at=_parse_dt(data.get("completed_at")),
        stop_requested_at=_parse_dt(data.get("stop_requested_at")),
        source_activity=source_activity,
    )


def _source_sync_input_from_row(row: Mapping[str, Any]) -> SourceSyncInput:
    data = dict(row)
    try:
        metadata = json.loads(data.get("metadata_json") or "{}")
    except json.JSONDecodeError:
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    return SourceSyncInput(
        input_id=str(data["input_id"]),
        workspace_id=str(data["workspace_id"]),
        source_id=str(data["source_id"]),
        input_generation=int(data["input_generation"]),
        raw_uri=str(data["raw_uri"]),
        raw_sha256=str(data["raw_sha256"]),
        raw_content_type=str(data["raw_content_type"]),
        metadata=metadata,
        created_at=_parse_dt(data.get("created_at")),
    )


def _local_agent_job_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    for field in ("payload_json", "result_json"):
        try:
            parsed = json.loads(data.get(field) or "{}")
        except json.JSONDecodeError:
            parsed = {}
        data[field.removesuffix("_json")] = parsed if isinstance(parsed, dict) else {}
    return data


REFERENCE_SCOPED_SUPPORT_UNSUPPORTED_MESSAGE = (
    "This workspace records reference-scoped Support, which this Apive version "
    "cannot read. The database was left unchanged. Move it aside and start with a "
    "new database; syncing the Sources again rebuilds their Memories with Evidence "
    "Unit Support."
)

_VALID_VISIBILITIES = frozenset({Visibility.WORKSPACE.value, Visibility.PRIVATE.value})


def _validate_visibility(visibility: str, owner_user_id: str | None) -> None:
    """Enforce the owner/visibility invariant before any memory write."""
    if visibility not in _VALID_VISIBILITIES:
        raise ValueError(f"visibility must be one of {sorted(_VALID_VISIBILITIES)}, got {visibility!r}")
    if (visibility == Visibility.PRIVATE.value) != (owner_user_id is not None):
        raise ValueError(
            "owner_user_id must be set iff visibility is private "
            f"(visibility={visibility!r}, owner_user_id={owner_user_id!r})"
        )


def _entity_from_row(d: dict) -> Entity:
    """Deserialize the durable Entity identity fields."""
    return Entity(
        id=d["id"],
        canonical_name=d["canonical_name"],
        display_name=d["display_name"],
        created_at=_parse_dt(d.get("created_at")),
    )


def _admin_fts_query(value: str) -> str:
    terms = value.strip().split()
    if not terms:
        return '""'
    quoted_terms = []
    for term in terms:
        escaped = term.replace('"', '""')
        quoted_terms.append(f'"{escaped}"')
    return " ".join(quoted_terms)


def _admin_like_pattern(value: str) -> str:
    escaped = value.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _enabled_source_visibility_condition(
    disabled_source_ids: list[str],
) -> tuple[str | None, list[str]]:
    if not disabled_source_ids:
        return None, []
    placeholders = ", ".join("?" for _ in disabled_source_ids)
    return (
        f"""(
            NOT EXISTS (
                SELECT 1
                FROM memory_sources ms_any
                WHERE ms_any.memory_id = m.id
            )
            OR EXISTS (
                SELECT 1
                FROM memory_sources ms_enabled
                WHERE ms_enabled.memory_id = m.id
                  AND (ms_enabled.source_id IS NULL OR ms_enabled.source_id NOT IN ({placeholders}))
            )
        )""",
        list(disabled_source_ids),
    )



class _ActiveSourceSyncRunChanged(RuntimeError):
    pass


async def _open_aiosqlite_connection(
    database: str,
    *,
    uri: bool = False,
) -> aiosqlite.Connection:
    attempt = aiosqlite.connect(database, uri=uri)
    try:
        return await attempt
    except BaseException:
        # aiosqlite 0.22.1 queues its worker stop sentinel after a failed
        # initial connection, but raises before that thread has exited. Keep
        # the owning loop alive until the worker can no longer post callbacks
        # to it.
        worker = getattr(attempt, "_thread", None)
        if worker is not None and worker.is_alive():
            await asyncio.to_thread(worker.join)
        await asyncio.sleep(0)
        raise


# The triggers of a sync a person requested, which retries every failed
# Document of its Source.
_REQUESTED_SYNC_TRIGGERS = frozenset({"manual", "force"})

# The statuses of a Projection Scope transition that has neither completed nor
# been superseded; a Source has at most one transition in them.
_OPEN_SCOPE_TRANSITION_STATUSES = frozenset({"pending", "running", "failed"})

# Primary result codes of a database another connection holds; the low byte of
# an extended code is its primary code.
_TRANSIENT_SQLITE_RESULT_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
# The messages of those results, for an error that carries no result code.
_TRANSIENT_SQLITE_MESSAGES = ("database is locked", "database table is locked", "database is busy")


def _truncate_write_ahead_log(path: str, *, wait_s: float) -> bool:
    """Checkpoint the database at ``path`` and truncate its write-ahead log.

    Returns False when a connection that is reading or writing kept the log in
    use for longer than ``wait_s``.
    """
    try:
        connection = sqlite3.connect(path, timeout=wait_s)
    except sqlite3.OperationalError:
        return False
    try:
        row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.OperationalError:
        return False
    finally:
        connection.close()
    return row is not None and int(row[0]) == 0

