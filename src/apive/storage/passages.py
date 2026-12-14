"""SQLite writes of Source Passages, run inside the caller's transaction.

``record_source_projection`` brings each projected Unit's passages in step with
its current revisions (``sync_unit_passages``), and the background compile does
the same for revisions stored before their passages. A passage row, its
revision ranges and its full-text row are written and deleted together. A
revision's ``passage_compiler_version`` names the compiler version whose
passages of it are stored, zero passages included, and is NULL when none are;
it changes with them. A Unit's current title lives on ``source_units``, and
its passages' full-text rows index it.

Every write that changes what a passage's vector holds puts the passage in
``passage_vector_outbox``. The outbox keeps one row per passage: queueing it
again resets it to pending, and the drain reads relational truth to write the
vector of a stored passage or remove that of a deleted one. ``Database`` calls
these functions from the transactions that make a revision current, retire a
Source, change a Source's access and delete a project.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import aiosqlite

from apive.sources.artifacts import source_artifact_provider_key, source_artifact_revision_from_metadata
from apive.sources.project_binding import normalize_project_key, resolve_project_key
from apive.sources.projection import SourceObservationRevision, UnitTitle, render_unit_title
from apive.source_structure.source_passages import (
    PASSAGE_COMPILER_VERSION,
    CompiledPassage,
    compile_source_passages,
    passage_id,
)
from apive.storage.adapters.protocols import DocumentAttachment, StoredDocument
from apive.storage.passage_terms import PASSAGE_TOKENIZER
from apive.storage.revision_rows import revision_from_row

# The passage tables: passages, their revision ranges, their full-text rows and
# the vector outbox. The base schema and the migration that adds them run these.
SOURCE_PASSAGE_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS source_passages (
    id                      TEXT PRIMARY KEY,
    source_id               TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    source_unit_id          TEXT NOT NULL,
    observation_id          TEXT NOT NULL,
    observation_revision_id TEXT NOT NULL,
    ordinal                 INTEGER NOT NULL CHECK (ordinal >= 0),
    heading_path_json       TEXT NOT NULL,
    body                    TEXT NOT NULL,
    token_count             INTEGER NOT NULL,
    document_time           TEXT,
    visibility              TEXT NOT NULL,
    owner_user_id           TEXT,
    project_key             TEXT NOT NULL,
    created_at              TEXT NOT NULL,
    UNIQUE (observation_revision_id, ordinal),
    CHECK (visibility IN ('private','workspace')),
    CHECK ((visibility = 'private') = (owner_user_id IS NOT NULL))
)""",
    "CREATE INDEX IF NOT EXISTS idx_source_passages_observation ON source_passages(observation_id)",
    "CREATE INDEX IF NOT EXISTS idx_source_passages_source_time ON source_passages(source_id, document_time)",
    "CREATE INDEX IF NOT EXISTS idx_source_passages_unit ON source_passages(source_unit_id)",
    """CREATE TABLE IF NOT EXISTS source_passage_ranges (
    passage_id              TEXT NOT NULL REFERENCES source_passages(id) ON DELETE CASCADE,
    observation_revision_id TEXT NOT NULL,
    range_start             INTEGER NOT NULL,
    range_end               INTEGER NOT NULL,
    PRIMARY KEY (passage_id, range_start),
    CHECK (range_start <= range_end)
)""",
    """CREATE INDEX IF NOT EXISTS idx_source_passage_ranges_position
    ON source_passage_ranges(observation_revision_id, range_start)""",
    f"""CREATE VIRTUAL TABLE IF NOT EXISTS source_passages_fts USING fts5(
    passage_id UNINDEXED, title, heading_path, body, tokenize='{PASSAGE_TOKENIZER}'
)""",
    """CREATE TABLE IF NOT EXISTS passage_vector_outbox (
    passage_id      TEXT PRIMARY KEY,
    status          TEXT NOT NULL CHECK (status IN ('pending','completed','failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    next_attempt_at TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS idx_passage_vector_outbox_status ON passage_vector_outbox(status, created_at)",
)

HEADING_SEPARATOR = " > "
"""How the heading path reads in a passage's indexed text."""


@dataclass(frozen=True, slots=True)
class StalePassageRun:
    """One call of the background compile: the revisions it compiled, and where the next call goes on.

    ``last_unit_id`` is the last Unit the call took when it took as many as it
    could; ``None`` means it reached the end, and the next call starts over.
    """

    compiled_revisions: int
    last_unit_id: str | None


@dataclass(frozen=True, slots=True)
class _UnitContext:
    """What every passage of a Unit carries from its Source and Unit."""

    title: str
    project_key: str
    visibility: str
    owner_user_id: str | None


async def count_passages(conn: aiosqlite.Connection) -> int:
    """Count the stored Source Passages."""

    async with conn.execute("SELECT COUNT(*) FROM source_passages") as cursor:
        row = await cursor.fetchone()
    return int(row[0])


def unit_title_text(title_json: object) -> str:
    """The rendered Unit title stored as ``title_json``; empty for a Unit with no title."""

    title = _unit_title_from_json(title_json)
    return render_unit_title(title) if title is not None else ""


def document_attachment(
    *,
    observation_id: str,
    provider_key: str,
    revision_id: str,
    source_id: str,
    source_unit_id: str,
    metadata_json: str | None,
) -> DocumentAttachment | None:
    """The attachment one current binary Artifact revision holds, or ``None`` when it cannot be opened."""

    artifact = source_artifact_revision_from_metadata(
        observation_id=observation_id,
        observation_revision_id=revision_id,
        source_id=source_id,
        source_unit_id=source_unit_id,
        metadata=json.loads(metadata_json or "{}"),
    )
    if artifact is None:
        return None
    return DocumentAttachment(
        revision_id=revision_id, name=artifact.filename, key=source_artifact_provider_key(provider_key)
    )


def stored_document(row: Mapping[str, Any], attachments: Sequence[DocumentAttachment] = ()) -> StoredDocument:
    """The document of one row of a Source Unit, its Source's type and its current stored input, if it has one."""

    item = json.loads(row["item_json"]) if row["item_json"] else {}
    title = " ".join(str(item.get("title") or "").split())
    if not title:
        unit_title = _unit_title_from_json(row["title_json"])
        title = " ".join(value for _name, value in unit_title.fields) if unit_title is not None else ""
    return StoredDocument(
        source_unit_id=str(row["source_unit_id"]),
        source_id=str(row["source_id"]),
        source_type=str(row["source_type"]),
        title=title,
        source_url=str(item.get("source_url") or ""),
        modified_at=str(item["last_modified"]) if item.get("last_modified") else None,
        attachments=tuple(sorted(attachments, key=lambda attachment: (attachment.name, attachment.revision_id))),
    )


def unit_title_json(title: UnitTitle) -> str:
    """How a Unit's title is stored: its kind and named values."""

    return json.dumps({"kind": title.kind, "fields": [list(field) for field in title.fields]}, sort_keys=True)


def passage_embedding_text(title: str, heading_path: Sequence[str], body: str) -> str:
    """The text a passage is embedded and indexed as: the Unit title, the heading path, then the body."""

    return "\n".join(part for part in (title, HEADING_SEPARATOR.join(heading_path), body) if part)


def passage_at(ranges: Sequence[tuple[int, int, int, str]], position: int) -> str | None:
    """Of ``(range_start, range_end, ordinal, passage_id)`` rows, the passage whose range contains ``position``.

    Else the one whose range starts next after it. Pieces of one unit share a
    range, so the lowest ordinal wins a tie.
    """

    containing = [(ordinal, identifier) for start, end, ordinal, identifier in ranges if start <= position < end]
    if containing:
        return min(containing)[1]
    following = [(start, ordinal, identifier) for start, _end, ordinal, identifier in ranges if start > position]
    return min(following)[2] if following else None


async def complete_vector_tasks(conn: aiosqlite.Connection, passage_ids: Sequence[str], *, read_at: str) -> None:
    """Record the vector work of ``passage_ids`` as done, unless a write queued it again since ``read_at``."""

    await conn.execute(
        """UPDATE passage_vector_outbox SET status = 'completed', error = NULL, next_attempt_at = NULL
            WHERE passage_id IN (SELECT value FROM json_each(?)) AND updated_at < ?""",
        (json.dumps(list(passage_ids)), read_at),
    )


async def fail_vector_task(
    conn: aiosqlite.Connection, passage_id: str, *, error: str, next_attempt_at: str, read_at: str,
) -> None:
    """Record a failed attempt at one passage's vector work, unless a write queued it again since ``read_at``."""

    await conn.execute(
        """UPDATE passage_vector_outbox
              SET status = 'failed', attempts = attempts + 1, error = ?, next_attempt_at = ?
            WHERE passage_id = ? AND updated_at < ?""",
        (error, next_attempt_at, passage_id, read_at),
    )


async def sync_unit_passages(conn: aiosqlite.Connection, source_unit_ids: Sequence[str], now: str) -> int:
    """Make the stored passages of each Unit's Observations those of their current revisions.

    Passages of a revision that is no longer current are deleted. A current
    revision whose passages are not stored at this compiler version is
    compiled and stored. Returns the number of revisions compiled.
    """

    if not source_unit_ids:
        return 0
    async with conn.execute(
        """SELECT o.id AS observation_id, o.source_id, o.source_unit_id,
                  r.id, r.semantic_hash, r.content, r.metadata_json, r.observed_at,
                  r.profile_name, r.profile_version, r.coordinate_space,
                  r.representation_schema_name, r.representation_schema_version,
                  r.passage_compiler_version
             FROM source_observations o
             LEFT JOIN source_observation_revisions r ON r.id = o.current_revision_id
            WHERE o.source_unit_id IN (SELECT value FROM json_each(?))
            ORDER BY o.id""",
        (json.dumps(sorted(set(source_unit_ids))),),
    ) as cursor:
        observations = await cursor.fetchall()
    await delete_observation_passages_except(
        conn,
        [str(row["observation_id"]) for row in observations],
        [str(row["id"]) for row in observations if row["id"] is not None],
        now,
    )
    contexts: dict[str, _UnitContext] = {}
    compiled = 0
    for row in observations:
        if row["id"] is None or row["passage_compiler_version"] == PASSAGE_COMPILER_VERSION:
            continue
        source_unit_id = str(row["source_unit_id"])
        if source_unit_id not in contexts:
            contexts[source_unit_id] = await _unit_context(conn, source_unit_id)
        revision = revision_from_row(row)
        await replace_revision_passages(
            conn,
            source_id=str(row["source_id"]),
            source_unit_id=source_unit_id,
            revision=revision,
            passages=compile_source_passages(revision),
            context=contexts[source_unit_id],
            now=now,
        )
        compiled += 1
    return compiled


async def stale_unit_ids(conn: aiosqlite.Connection, *, after_unit_id: str | None, limit: int) -> list[str]:
    """Up to ``limit`` Units after ``after_unit_id``, in id order, with a current revision not compiled at this version.

    A retired Source's Units are left out: retirement removed their passages.
    """

    async with conn.execute(
        """SELECT DISTINCT o.source_unit_id
             FROM source_observations o
             JOIN source_observation_revisions r ON r.id = o.current_revision_id
             JOIN sources s ON s.id = o.source_id
            WHERE s.status <> 'retired'
              AND (r.passage_compiler_version IS NULL OR r.passage_compiler_version <> ?)
              AND o.source_unit_id > ?
            ORDER BY o.source_unit_id
            LIMIT ?""",
        (PASSAGE_COMPILER_VERSION, after_unit_id or "", limit),
    ) as cursor:
        return [str(row[0]) async for row in cursor]


async def record_unit_title(conn: aiosqlite.Connection, source_unit_id: str, title: UnitTitle, now: str) -> None:
    """Record a Unit's current title, and index its passages under it when it changed."""

    title_json = unit_title_json(title)
    updated = await conn.execute(
        "UPDATE source_units SET title_json = ? WHERE id = ? AND title_json IS NOT ?",
        (title_json, source_unit_id, title_json),
    )
    if updated.rowcount:
        identifiers = await _ids_where(conn, "source_unit_id = ?", (source_unit_id,))
        await conn.execute(
            "UPDATE source_passages_fts SET title = ? WHERE passage_id IN (SELECT value FROM json_each(?))",
            (render_unit_title(title), json.dumps(identifiers)),
        )
        await _enqueue(conn, identifiers, now)


async def record_unit_titles_from_projection_runs(conn: aiosqlite.Connection) -> int:
    """Record each Unit's latest Unit Title from the projection runs that named it; returns the Units titled."""

    latest: dict[str, str] = {}
    async with conn.execute(
        """SELECT json_extract(payload_json, '$.unit_title') AS title_json,
                  json_extract(payload_json, '$.source_units') AS units_json
             FROM source_projection_runs
            WHERE json_extract(payload_json, '$.unit_title') IS NOT NULL
            ORDER BY created_at, id"""
    ) as cursor:
        async for row in cursor:
            title = _unit_title_from_json(row["title_json"])
            if title is None:
                continue
            for unit in json.loads(row["units_json"] or "[]"):
                latest[str(unit["id"])] = unit_title_json(title)
    for source_unit_id, title_json in latest.items():
        await conn.execute("UPDATE source_units SET title_json = ? WHERE id = ?", (title_json, source_unit_id))
    return len(latest)


async def replace_revision_passages(
    conn: aiosqlite.Connection,
    *,
    source_id: str,
    source_unit_id: str,
    revision: SourceObservationRevision,
    passages: Sequence[CompiledPassage],
    context: _UnitContext,
    now: str,
) -> None:
    """Store ``passages`` as the passages of ``revision``, replacing any it held."""

    await _delete_where(conn, "observation_revision_id = ?", (revision.id,), now)
    for passage in passages:
        identifier = passage_id(revision.id, passage.ordinal)
        await conn.execute(
            """INSERT INTO source_passages (
                id, source_id, source_unit_id, observation_id, observation_revision_id, ordinal,
                heading_path_json, body, token_count, document_time, visibility, owner_user_id,
                project_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                identifier,
                source_id,
                source_unit_id,
                revision.observation_id,
                revision.id,
                passage.ordinal,
                json.dumps(list(passage.heading_path)),
                passage.body,
                passage.token_count,
                revision.observed_at,
                context.visibility,
                context.owner_user_id,
                context.project_key,
                now,
            ),
        )
        await conn.executemany(
            """INSERT INTO source_passage_ranges (passage_id, observation_revision_id, range_start, range_end)
               VALUES (?, ?, ?, ?)""",
            [(identifier, revision.id, start, end) for start, end in passage.ranges],
        )
        await conn.execute(
            "INSERT INTO source_passages_fts (passage_id, title, heading_path, body) VALUES (?, ?, ?, ?)",
            (identifier, context.title, HEADING_SEPARATOR.join(passage.heading_path), passage.body),
        )
        await _enqueue(conn, (identifier,), now)
    await conn.execute(
        "UPDATE source_observation_revisions SET passage_compiler_version = ? WHERE id = ?",
        (PASSAGE_COMPILER_VERSION, revision.id),
    )


async def delete_observation_passages_except(
    conn: aiosqlite.Connection,
    observation_ids: Sequence[str],
    current_revision_ids: Sequence[str],
    now: str,
) -> None:
    """Delete the passages of these Observations that belong to none of ``current_revision_ids``."""

    await _delete_where(
        conn,
        """observation_id IN (SELECT value FROM json_each(?))
           AND observation_revision_id NOT IN (SELECT value FROM json_each(?))""",
        (json.dumps(list(observation_ids)), json.dumps(list(current_revision_ids))),
        now,
    )
    await conn.execute(
        """UPDATE source_observation_revisions SET passage_compiler_version = NULL
            WHERE passage_compiler_version IS NOT NULL
              AND observation_id IN (SELECT value FROM json_each(?))
              AND id NOT IN (SELECT value FROM json_each(?))""",
        (json.dumps(list(observation_ids)), json.dumps(list(current_revision_ids))),
    )


async def delete_source_passages(conn: aiosqlite.Connection, source_id: str, now: str) -> None:
    """Delete every passage of a Source."""

    await _delete_where(conn, "source_id = ?", (source_id,), now)
    await conn.execute(
        """UPDATE source_observation_revisions SET passage_compiler_version = NULL
            WHERE passage_compiler_version IS NOT NULL
              AND observation_id IN (SELECT id FROM source_observations WHERE source_id = ?)""",
        (source_id,),
    )


async def set_source_access(
    conn: aiosqlite.Connection, source_id: str, visibility: str, owner_user_id: str | None, now: str,
) -> None:
    """Give every passage of a Source the Source's access."""

    identifiers = await _ids_where(conn, "source_id = ?", (source_id,))
    await conn.execute(
        "UPDATE source_passages SET visibility = ?, owner_user_id = ? WHERE source_id = ?",
        (visibility, owner_user_id, source_id),
    )
    await _enqueue(conn, identifiers, now)


async def move_project(conn: aiosqlite.Connection, from_key: str, to_key: str, now: str) -> None:
    """File every passage of project ``from_key`` under ``to_key``."""

    identifiers = await _ids_where(conn, "project_key = ?", (from_key,))
    await conn.execute("UPDATE source_passages SET project_key = ? WHERE project_key = ?", (to_key, from_key))
    await _enqueue(conn, identifiers, now)


async def _delete_where(conn: aiosqlite.Connection, where: str, params: tuple[object, ...], now: str) -> None:
    identifiers = await _ids_where(conn, where, params)
    if not identifiers:
        return
    batch = json.dumps(identifiers)
    await conn.execute("DELETE FROM source_passages_fts WHERE passage_id IN (SELECT value FROM json_each(?))", (batch,))
    await conn.execute("DELETE FROM source_passage_ranges WHERE passage_id IN (SELECT value FROM json_each(?))", (batch,))
    await conn.execute("DELETE FROM source_passages WHERE id IN (SELECT value FROM json_each(?))", (batch,))
    await _enqueue(conn, identifiers, now)


async def _ids_where(conn: aiosqlite.Connection, where: str, params: tuple[object, ...]) -> list[str]:
    async with conn.execute(f"SELECT id FROM source_passages WHERE {where}", params) as cursor:
        return [str(row[0]) async for row in cursor]


async def _enqueue(conn: aiosqlite.Connection, identifiers: Sequence[str], now: str) -> None:
    await conn.executemany(
        """INSERT INTO passage_vector_outbox (passage_id, status, attempts, error, next_attempt_at, created_at, updated_at)
           VALUES (?, 'pending', 0, NULL, NULL, ?, ?)
           ON CONFLICT(passage_id) DO UPDATE SET
               status = 'pending', attempts = 0, error = NULL, next_attempt_at = NULL, updated_at = excluded.updated_at""",
        [(identifier, now, now) for identifier in identifiers],
    )


async def _unit_context(conn: aiosqlite.Connection, source_unit_id: str) -> _UnitContext:
    """The title, project and access every passage of a Unit carries.

    The project key is resolved as for the Unit's Memories: from the Source's
    project binding and the item of the Unit's stored input.
    """

    async with conn.execute(
        """SELECT s.access_policy, s.owner_user_id, s.project_binding, u.title_json, i.item_json
             FROM source_units u
             JOIN sources s ON s.id = u.source_id
             LEFT JOIN source_unit_inputs i ON i.source_unit_id = u.id
            WHERE u.id = ?""",
        (source_unit_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise ValueError(f"Source Unit {source_unit_id} does not exist")
    private = str(row["access_policy"]) == "private"
    item = json.loads(row["item_json"]) if row["item_json"] else {}
    title = _unit_title_from_json(row["title_json"])
    return _UnitContext(
        title=render_unit_title(title) if title is not None else "",
        project_key=normalize_project_key(
            resolve_project_key(
                json.loads(row["project_binding"]) if row["project_binding"] else None,
                item_field_value=str(item.get("space_or_project") or ""),
                repo=None,
                workspace=None,
            )
        ),
        visibility="private" if private else "workspace",
        owner_user_id=str(row["owner_user_id"]) if private else None,
    )


def _unit_title_from_json(value: object) -> UnitTitle | None:
    if not value:
        return None
    stored = json.loads(str(value))
    return UnitTitle(kind=str(stored["kind"]), fields=tuple((str(name), str(text)) for name, text in stored["fields"]))
