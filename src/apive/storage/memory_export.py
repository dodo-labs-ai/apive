"""Export the Memories an installation holds since Memory left the open-source edition.

The open-source edition no longer derives, searches or serves Memories (OSS
ADR 0062), and the upgrade leaves their rows on disk untouched. This module
reads them back out, read-only:

- ``memories.jsonl``: one JSON object per Memory, oldest first, with its
  type, content, status, visibility, owner, project, origin and clients,
  provenance, timestamps, Sources, Evidence references (primary, required and
  context), replacement, Relations and dismissed Relations, and Review
  decisions. Each object carries ``schema``, the export format's version.
  Memories have no summary of their own, so the export has none.
- ``hand-made/<id>.md``: each active Memory a person or an agent wrote, with
  ``create_memory`` (origin ``hand_made``) or as a correction (origin
  ``correction``), as Markdown with a front matter block. A replaced note is
  left out, and the correction that replaced it is written instead. Adding
  the folder as a Local Repository Source makes those notes searchable as
  passages.

The database is opened read-only and never migrated, so the export refuses a
database at any other schema version than this release's. Opening a closed
database in WAL mode leaves its empty ``-wal`` and ``-shm`` files beside it;
the database itself does not change. Running it again writes the same files.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apive.storage.database import latest_schema_version
from apive.storage.recovery_points import core_schema_version

__all__ = [
    "EXPORT_SCHEMA",
    "HAND_MADE_DIR",
    "MEMORIES_FILE",
    "MemoryExportError",
    "MemoryExportResult",
    "count_dormant_memories",
    "export_memories",
]

EXPORT_SCHEMA = "apive.memory-export/1"
MEMORIES_FILE = "memories.jsonl"
HAND_MADE_DIR = "hand-made"
# The source types a Memory a person or an agent wrote is filed under, and its origin in the export.
WRITTEN_ORIGINS = {"user_memory": "hand_made", "user_correction": "correction"}
EXPORT_COMMAND = "apive memory export --out DIR"


class MemoryExportError(RuntimeError):
    """The database cannot be exported as it stands."""


@dataclass(frozen=True)
class MemoryExportResult:
    memories: int
    hand_made: int
    out_dir: Path


def export_memories(db_path: str | Path, out_dir: str | Path) -> MemoryExportResult:
    """Write every Memory of the database at ``db_path`` into ``out_dir``."""

    path = Path(db_path)
    if not path.exists():
        raise MemoryExportError(f"There is no database at {path}.")
    out = Path(out_dir)
    try:
        with _read_only(path) as connection:
            if not _has_table(connection, "schema_migrations") or not _has_table(connection, "memories"):
                raise MemoryExportError(f"{path} is not an Apive database.")
            version = core_schema_version(connection)
            readable = latest_schema_version()
            if version is None or version < readable:
                raise MemoryExportError(
                    f"The database is at schema version {version} and this release reads version {readable}. "
                    "Start Apive once so that it upgrades the database, then export."
                )
            if version > readable:
                raise MemoryExportError(
                    f"The database is at schema version {version}, which a newer release wrote; this release "
                    f"reads version {readable}. Export with the release that last opened it."
                )
            records = _Reader(connection).memories()
    except sqlite3.Error as exc:
        raise MemoryExportError(f"{path} could not be read as an Apive database: {exc}") from exc
    out.mkdir(parents=True, exist_ok=True)
    _write(out / MEMORIES_FILE, "".join(json.dumps(record, sort_keys=True) + "\n" for record in records))
    hand_made = [record for record in records if record["origin"] != "source" and record["status"] == "active"]
    if hand_made:
        (out / HAND_MADE_DIR).mkdir(exist_ok=True)
    for record in hand_made:
        _write(out / HAND_MADE_DIR / f"{record['id']}.md", _markdown(record))
    return MemoryExportResult(memories=len(records), hand_made=len(hand_made), out_dir=out)


async def count_dormant_memories(database: Any) -> int:
    """How many Memories an open ``Database`` holds; none when it has no Memory table.

    The core keeps no Memory schema, so this reads the table of the version
    the Memory tables were last migrated by with plain SQL, as the export does.
    """

    connection = database.db
    async with connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memories'") as cursor:
        if await cursor.fetchone() is None:
            return 0
    async with connection.execute("SELECT COUNT(*) FROM memories") as cursor:
        row = await cursor.fetchone()
    return int(row[0]) if row else 0


class _read_only:
    """A read-only connection to the SQLite file: the export never writes the database."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> sqlite3.Connection:
        self.connection = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
        self.connection.row_factory = sqlite3.Row
        return self.connection

    def __exit__(self, *exc: object) -> None:
        self.connection.close()


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    return row is not None


class _Reader:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def rows(self, sql: str, *params: object) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute(sql, params)]

    def memories(self) -> list[dict[str, Any]]:
        memories = self.rows("SELECT * FROM memories ORDER BY created_at, id")
        sources = self._by_memory(
            """SELECT ms.memory_id, ms.source_id, ms.source_type, ms.doc_id, ms.support_kind, ms.excerpt,
                      ms.added_at, ms.source_updated_at, d.title AS doc_title, d.client AS doc_client
                 FROM memory_sources ms
                 LEFT JOIN documents d ON d.doc_id = ms.doc_id
                ORDER BY ms.memory_id, ms.added_at, ms.source_id, ms.doc_id"""
        )
        evidence = self._evidence()
        relations = self._relations()
        reviews = self._reviews()
        return [
            self._record(memory, sources[memory["id"]], evidence[memory["id"]], relations[memory["id"]], reviews[memory["id"]])
            for memory in memories
        ]

    def _by_memory(self, sql: str, *params: object) -> defaultdict[str, list[dict[str, Any]]]:
        grouped: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self.rows(sql, *params):
            grouped[row.pop("memory_id")].append(row)
        return grouped

    def _evidence(self) -> defaultdict[str, list[dict[str, Any]]]:
        units = self._by_memory(
            """SELECT a.memory_id, a.active, u.id AS evidence_unit_id, u.source_id, u.source_type, u.doc_id,
                      u.doc_revision_id, u.client, u.observed_at, u.excerpt
                 FROM memory_unit_support_assertions a
                 JOIN evidence_units u ON u.id = a.evidence_unit_id
                ORDER BY a.memory_id, u.observed_at, u.id"""
        )
        references: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        # A context reference belongs to no one unit; a unit takes it through an active association.
        for row in self.rows(
            """SELECT COALESCE(r.evidence_unit_id, c.evidence_unit_id) AS unit_id, r.id AS reference_id, r.role,
                      r.observation_id, r.observation_revision_id, r.fragment_id, r.range_start, r.range_end,
                      COALESCE(r.display_text, r.excerpt) AS quoted_text
                 FROM evidence_references r
                 LEFT JOIN evidence_context_associations c
                   ON c.evidence_reference_id = r.id AND r.evidence_unit_id IS NULL AND c.active = 1
                WHERE r.evidence_unit_id IS NOT NULL OR c.evidence_unit_id IS NOT NULL
                ORDER BY unit_id, r.role, r.observation_revision_id, r.range_start, r.id"""
        ):
            references[row.pop("unit_id")].append(row)
        for memory_units in units.values():
            for unit in memory_units:
                unit["active"] = bool(unit["active"])
                unit["references"] = references[unit["evidence_unit_id"]]
        return units

    def _relations(self) -> defaultdict[str, list[dict[str, Any]]]:
        relations: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self.rows(
            """SELECT memory_low_id, memory_high_id, label, low_evidence_time, high_evidence_time, decided_by, decided_at
                 FROM cross_document_relations ORDER BY memory_low_id, memory_high_id"""
        ):
            sides = (
                (row["memory_low_id"], row["low_evidence_time"], row["memory_high_id"], row["high_evidence_time"]),
                (row["memory_high_id"], row["high_evidence_time"], row["memory_low_id"], row["low_evidence_time"]),
            )
            for memory_id, evidence_time, other, other_evidence_time in sides:
                # An ``updates`` Relation runs from the Memory with the later evidence to the earlier one.
                relations[memory_id].append(
                    {
                        "kind": "relation",
                        "memory_id": other,
                        "label": row["label"],
                        "evidence_time": evidence_time,
                        "other_evidence_time": other_evidence_time,
                        "decided_by": row["decided_by"],
                        "decided_at": row["decided_at"],
                    }
                )
        for row in self.rows(
            """SELECT memory_low_id, memory_high_id, label, dismissed_by, dismissed_at, note, restored_by, restored_at
                 FROM cross_document_relation_dismissals ORDER BY memory_low_id, memory_high_id, dismissed_at, id"""
        ):
            for memory_id, other in ((row["memory_low_id"], row["memory_high_id"]), (row["memory_high_id"], row["memory_low_id"])):
                relations[memory_id].append(
                    {
                        "kind": "dismissal",
                        "memory_id": other,
                        "label": row["label"],
                        "dismissed_by": row["dismissed_by"],
                        "dismissed_at": row["dismissed_at"],
                        "note": row["note"],
                        "restored_by": row["restored_by"],
                        "restored_at": row["restored_at"],
                    }
                )
        return relations

    def _reviews(self) -> defaultdict[str, list[dict[str, Any]]]:
        reviews: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self.rows("SELECT * FROM memory_reviews ORDER BY created_at, id"):
            decision = {
                "review_id": row["id"],
                "kind": row["kind"],
                "status": row["status"],
                "replacement_kind": row["replacement_kind"],
                "reason": row["reason"],
                "note": row["review_note"],
                "reviewer": row["reviewer"],
                "created_at": row["created_at"],
                "resolved_at": row["resolved_at"],
            }
            reviews[row["incumbent_memory_id"]].append(
                {**decision, "role": "incumbent", "other_memory_id": row["challenger_memory_id"]}
            )
            reviews[row["challenger_memory_id"]].append(
                {**decision, "role": "challenger", "other_memory_id": row["incumbent_memory_id"]}
            )
        for row in self.rows("SELECT * FROM lifecycle_reviews ORDER BY created_at, id"):
            reviews[row["incumbent_memory_id"]].append(
                {
                    "review_id": row["id"],
                    "kind": "lifecycle",
                    "status": row["status"],
                    "reason": row["reason"],
                    "note": row["review_note"],
                    "reviewer": row["reviewer"],
                    "created_at": row["created_at"],
                    "resolved_at": row["resolved_at"],
                    "role": "incumbent",
                }
            )
        return reviews

    @staticmethod
    def _record(
        memory: dict[str, Any],
        sources: list[dict[str, Any]],
        evidence: list[dict[str, Any]],
        relations: list[dict[str, Any]],
        reviews: list[dict[str, Any]],
    ) -> dict[str, Any]:
        written = [source for source in sources if source["source_type"] in WRITTEN_ORIGINS]
        clients = sorted(
            {source["doc_client"] for source in sources if source["doc_client"]}
            | {unit["client"] for unit in evidence if unit["client"]}
        )
        return {
            "schema": EXPORT_SCHEMA,
            "id": memory["id"],
            "type": memory["memory_type"],
            "content": memory["content"],
            "content_hash": memory["content_hash"],
            "status": memory["status"],
            "visibility": memory["visibility"],
            "owner_user_id": memory["owner_user_id"],
            "project_key": memory["project_key"],
            "repo_identifier": memory["repo_identifier"],
            "origin": WRITTEN_ORIGINS[written[0]["source_type"]] if written else "source",
            "clients": clients,
            "provenance": "\n\n".join(source["excerpt"] for source in written if source["excerpt"]) or None,
            "created_at": memory["created_at"],
            "updated_at": memory["updated_at"],
            "valid_from": memory["valid_from"],
            "valid_until": memory["valid_until"],
            "retired_at": memory["retired_at"],
            "retirement_reason": memory["retirement_reason"],
            "replacement": {
                "superseded_by": memory["superseded_by"],
                "superseded_at": memory["superseded_at"],
                "kind": memory["replacement_kind"],
                "reason": memory["replacement_reason"],
            }
            if memory["superseded_by"]
            else None,
            "sources": [
                {key: source[key] for key in ("source_id", "source_type", "doc_id", "doc_title", "support_kind", "excerpt", "added_at", "source_updated_at")}
                for source in sources
            ],
            "evidence": evidence,
            "relations": relations,
            "reviews": reviews,
        }


def _markdown(record: dict[str, Any]) -> str:
    front = {
        "apive_memory_id": record["id"],
        "origin": record["origin"],
        "type": record["type"],
        "status": record["status"],
        "visibility": record["visibility"],
        "owner": record["owner_user_id"],
        "project": record["project_key"],
        "clients": record["clients"],
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
    }
    # JSON values are valid YAML, so each line of the front matter reads the same in either.
    lines = ["---", *(f"{key}: {json.dumps(value)}" for key, value in front.items()), "---", "", record["content"].strip(), ""]
    if record["provenance"]:
        lines += ["## Provenance", "", record["provenance"].strip(), ""]
    return "\n".join(lines)


def _write(path: Path, text: str) -> None:
    """Write ``path`` whole, so that a reader never sees half an export file."""

    partial = path.with_name(f".{path.name}.partial")
    partial.write_text(text, encoding="utf-8")
    partial.replace(path)
