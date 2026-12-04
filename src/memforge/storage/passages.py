"""SQLite writes of Source Passages, run inside the caller's transaction.

A passage row, its revision ranges and its full-text row are written and
deleted together. A revision's ``passage_compiler_version`` names the compiler
version whose passages of it are stored, zero passages included, and is NULL
when none are; it changes with them. Every write that changes what a passage's vector holds
puts the passage in ``passage_vector_outbox``. The outbox keeps one row per
passage: queueing it again resets it to pending, and the drain reads
relational truth to write the vector of a stored passage or remove that of a
deleted one. ``Database`` calls these functions from the transactions that make
a revision current, retire a Source, change a Source's access and delete a
project.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import aiosqlite

from memforge.source_projection import SourceObservationRevision
from memforge.source_structure.source_passages import PASSAGE_COMPILER_VERSION, CompiledPassage, passage_id

HEADING_SEPARATOR = " > "
"""How the heading path reads in a passage's indexed text."""


async def replace_revision_passages(
    conn: aiosqlite.Connection,
    *,
    source_id: str,
    source_unit_id: str,
    revision: SourceObservationRevision,
    passages: Sequence[CompiledPassage],
    title: str,
    project_key: str,
    visibility: str,
    owner_user_id: str | None,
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
                visibility,
                owner_user_id,
                project_key,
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
            (identifier, title, HEADING_SEPARATOR.join(passage.heading_path), passage.body),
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


async def set_unit_title(conn: aiosqlite.Connection, source_unit_id: str, title: str, now: str) -> None:
    """Index the passages of a Unit under its new title."""

    identifiers = await _ids_where(conn, "source_unit_id = ?", (source_unit_id,))
    await conn.execute(
        "UPDATE source_passages_fts SET title = ? WHERE passage_id IN (SELECT value FROM json_each(?))",
        (title, json.dumps(identifiers)),
    )
    await _enqueue(conn, identifiers, now)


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
