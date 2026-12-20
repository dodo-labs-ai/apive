"""SqlitePassageStore: the reads of Source Passages from SQLite.

Search reads passages through the shared ``PassageStore`` protocol: BM25 over
``source_passages_fts``, passages by id, and the passage a position of an
Observation revision falls in, each under the caller's scope. The passage
vector drain and the index rebuild read what a vector is made from, and the
due vector work, through the SQLite-only methods below.

Passages are written only inside the database's own transactions
(``apive.storage.passages``).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from apive.storage.filters import SourceFilter, SearchTimeRange
from apive.storage.access_predicate import readable_source_sql, visible_passage_sql
from apive.storage.adapters.context import AccessScope
from apive.sources.artifacts import SOURCE_ARTIFACT_OBSERVATION_TYPE
from apive.storage.adapters.protocols import (
    DocumentAttachment,
    DocumentPassage,
    StoredDocument,
    PassageRecord,
    PassageVectorItem,
    PassageVectorTask,
    RangeRef,
)
from apive.storage.passage_terms import query_words
from apive.storage.passages import (
    count_passages,
    document_attachment,
    stored_document,
    passage_at,
    passage_embedding_text,
    unit_title_text,
)

if TYPE_CHECKING:
    from apive.storage.database import Database

__all__ = [
    "DOCUMENT_EPOCH",
    "SqlitePassageStore",
    "passage_facet_chroma_where",
]

# The vector metadata field the source time facet filters on: the document
# time as UTC epoch seconds, since a vector index compares numbers, not times.
DOCUMENT_EPOCH = "document_epoch"


_PASSAGE_COLUMNS = """p.id, p.source_id, p.source_unit_id, p.observation_id, p.observation_revision_id,
                       p.ordinal, u.title_json, p.heading_path_json, p.body, p.document_time,
                       p.visibility, p.owner_user_id, p.project_key"""


class SqlitePassageStore:
    """The Source Passages of one SQLite database."""

    def __init__(self, db: "Database") -> None:
        self._db = db

    async def search_bm25(
        self,
        query: str,
        scope: AccessScope,
        *,
        source_filter: SourceFilter | None,
        time_range: SearchTimeRange | None,
        limit: int,
    ) -> list[tuple[str, float]]:
        words = query_words(query)
        facets = _facet_sql(source_filter, time_range)
        if not words or facets is None or limit < 1:
            return []
        facet_sql, facet_params = facets
        visible, visible_params = visible_passage_sql(scope, "p")
        async with self._db.db.execute(
            f"""SELECT f.passage_id, bm25(source_passages_fts) AS rank
                  FROM source_passages_fts f
                  JOIN source_passages p ON p.id = f.passage_id
                 WHERE source_passages_fts MATCH ?
                   AND {visible}{facet_sql}
                 ORDER BY round(rank, 9), passage_time_key(p.document_time) DESC, f.passage_id
                 LIMIT ?""",
            (" OR ".join(f'"{word}"' for word in words), *visible_params, *facet_params, limit),
        ) as cursor:
            return [(str(row[0]), -float(row[1])) async for row in cursor]

    async def get_many(
        self,
        passage_ids: Sequence[str],
        scope: AccessScope,
        *,
        source_filter: SourceFilter | None = None,
        time_range: SearchTimeRange | None = None,
    ) -> dict[str, PassageRecord]:
        facets = _facet_sql(source_filter, time_range)
        if not passage_ids or facets is None:
            return {}
        facet_sql, facet_params = facets
        visible, visible_params = visible_passage_sql(scope, "p")
        async with self._db.db.execute(
            f"""SELECT {_PASSAGE_COLUMNS}
                  FROM source_passages p
                  JOIN source_units u ON u.id = p.source_unit_id
                 WHERE p.id IN (SELECT value FROM json_each(?))
                   AND {visible}{facet_sql}""",
            (json.dumps(list(passage_ids)), *visible_params, *facet_params),
        ) as cursor:
            return {str(row["id"]): _record(row) async for row in cursor}

    async def passages_for_ranges(self, refs: Sequence[RangeRef], scope: AccessScope) -> dict[RangeRef, str]:
        revision_ids = sorted({ref.observation_revision_id for ref in refs})
        if not revision_ids:
            return {}
        visible, visible_params = visible_passage_sql(scope, "p")
        ranges: dict[str, list[tuple[int, int, int, str]]] = {}
        firsts: dict[str, tuple[int, str]] = {}
        async with self._db.db.execute(
            f"""SELECT p.id, p.observation_revision_id, p.ordinal, r.range_start, r.range_end
                  FROM source_passages p
                  LEFT JOIN source_passage_ranges r ON r.passage_id = p.id
                 WHERE p.observation_revision_id IN (SELECT value FROM json_each(?))
                   AND {visible}""",
            (json.dumps(revision_ids), *visible_params),
        ) as cursor:
            async for row in cursor:
                revision_id, ordinal, identifier = str(row[1]), int(row[2]), str(row[0])
                if revision_id not in firsts or ordinal < firsts[revision_id][0]:
                    firsts[revision_id] = (ordinal, identifier)
                if row[3] is not None:
                    ranges.setdefault(revision_id, []).append((int(row[3]), int(row[4]), ordinal, identifier))
        mapped: dict[RangeRef, str] = {}
        for ref in refs:
            first = firsts.get(ref.observation_revision_id)
            if first is None:
                continue
            found = None
            if ref.range_start is not None:
                found = passage_at(ranges.get(ref.observation_revision_id, []), ref.range_start)
            mapped[ref] = found or first[1]
        return mapped

    async def documents(self, source_unit_ids: Sequence[str], scope: AccessScope) -> dict[str, StoredDocument]:
        records = await self._documents(
            "LEFT JOIN", "u.id IN (SELECT value FROM json_each(?))", json.dumps(list(source_unit_ids)), scope,
        )
        return {record.source_unit_id: record for record in records}

    async def documents_by_address(self, address_keys: Sequence[str], scope: AccessScope) -> list[StoredDocument]:
        return await self._documents(
            "JOIN", "i.address_key IN (SELECT value FROM json_each(?))", json.dumps(list(address_keys)), scope,
        )

    async def _documents(self, join: str, condition: str, values: str, scope: AccessScope) -> list[StoredDocument]:
        """The documents ``condition`` selects, newest stored first.

        A Unit whose current revision holds neither a stored input nor a
        passage, such as one removed at its provider, is no document.
        """
        readable, readable_params = readable_source_sql(scope, "s")
        async with self._db.db.execute(
            f"""SELECT u.id AS source_unit_id, u.source_id, u.title_json, s.type AS source_type, i.item_json
                  FROM source_units u
                  JOIN sources s ON s.id = u.source_id
                  {join} source_unit_inputs i
                    ON i.source_unit_id = u.id AND i.unit_revision_id = u.current_revision_id
                 WHERE {condition}
                   AND (i.source_unit_id IS NOT NULL
                        OR EXISTS (SELECT 1 FROM source_passages p WHERE p.source_unit_id = u.id))
                   AND s.status <> 'retired' AND {readable}
                 ORDER BY i.recorded_at DESC, u.source_id, u.id""",
            (values, *readable_params),
        ) as cursor:
            rows = [row async for row in cursor]
        attachments = await self._attachments([str(row["source_unit_id"]) for row in rows])
        return [stored_document(row, attachments.get(str(row["source_unit_id"]), ())) for row in rows]

    async def _attachments(self, source_unit_ids: Sequence[str]) -> dict[str, list[DocumentAttachment]]:
        """The files currently stored with each document, by Source Unit id."""
        found: dict[str, list[DocumentAttachment]] = {}
        async with self._db.db.execute(
            """SELECT o.id AS observation_id, o.provider_key, o.source_id, o.source_unit_id,
                      r.id AS revision_id, r.metadata_json
                 FROM source_observations o
                 JOIN source_observation_revisions r ON r.id = o.current_revision_id
                WHERE o.observation_type = ?
                  AND o.source_unit_id IN (SELECT value FROM json_each(?))""",
            (SOURCE_ARTIFACT_OBSERVATION_TYPE, json.dumps(list(source_unit_ids))),
        ) as cursor:
            async for row in cursor:
                attachment = document_attachment(
                    observation_id=str(row["observation_id"]),
                    provider_key=str(row["provider_key"]),
                    revision_id=str(row["revision_id"]),
                    source_id=str(row["source_id"]),
                    source_unit_id=str(row["source_unit_id"]),
                    metadata_json=row["metadata_json"],
                )
                if attachment is not None:
                    found.setdefault(str(row["source_unit_id"]), []).append(attachment)
        return found

    async def document_passages(self, source_unit_id: str, scope: AccessScope) -> list[DocumentPassage]:
        visible, visible_params = visible_passage_sql(scope, "p")
        async with self._db.db.execute(
            f"""SELECT {_PASSAGE_COLUMNS}, o.observation_type, o.provider_key
                  FROM source_passages p
                  JOIN source_units u ON u.id = p.source_unit_id
                  JOIN source_observations o ON o.id = p.observation_id
                 WHERE p.source_unit_id = ? AND {visible}""",
            (source_unit_id, *visible_params),
        ) as cursor:
            return [
                DocumentPassage(
                    record=_record(row),
                    observation_type=str(row["observation_type"]),
                    provider_key=str(row["provider_key"]),
                )
                async for row in cursor
            ]

    async def count(self) -> int:
        """Count the stored passages."""
        return await count_passages(self._db.db)

    async def list_ids(self, *, after: str = "", limit: int) -> list[str]:
        """List the IDs of stored passages in ID order, a page at a time."""
        async with self._db.db.execute(
            "SELECT id FROM source_passages WHERE id > ? ORDER BY id LIMIT ?", (after, limit),
        ) as cursor:
            return [str(row["id"]) async for row in cursor]

    async def vector_items(self, passage_ids: Sequence[str]) -> list[PassageVectorItem]:
        """The vector input of each stored passage of ``passage_ids``; a deleted passage has none."""
        async with self._db.db.execute(
            """SELECT p.id, p.source_id, p.heading_path_json, p.body, p.document_time, p.visibility,
                      p.owner_user_id, p.project_key, u.title_json
                 FROM source_passages p
                 JOIN source_units u ON u.id = p.source_unit_id
                WHERE p.id IN (SELECT value FROM json_each(?))
                ORDER BY p.id""",
            (json.dumps(list(passage_ids)),),
        ) as cursor:
            return [_vector_item(row) async for row in cursor]

    async def ready_vector_tasks(self, *, limit: int, max_attempts: int) -> list[PassageVectorTask]:
        """The passages whose vector work is due, oldest first: pending, or failed with attempts left and its backoff over."""
        async with self._db.db.execute(
            """SELECT passage_id, attempts FROM passage_vector_outbox
                WHERE status = 'pending'
                   OR (status = 'failed' AND attempts < ? AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                ORDER BY created_at, passage_id
                LIMIT ?""",
            (max_attempts, self.read_time(), limit),
        ) as cursor:
            return [PassageVectorTask(passage_id=str(row[0]), attempts=int(row[1])) async for row in cursor]

    def read_time(self) -> str:
        """The time stamp the outbox's ``updated_at`` compares with, taken before passages are read."""
        return datetime.now(timezone.utc).isoformat()

    async def complete_vector_tasks(self, passage_ids: Sequence[str], *, read_at: str) -> None:
        """Record the vector work of ``passage_ids`` as done, unless a write queued it again since ``read_at``."""
        await self._db.complete_passage_vector_tasks(passage_ids, read_at=read_at)

    async def fail_vector_task(self, passage_id: str, *, error: str, next_attempt_at: str, read_at: str) -> None:
        """Record a failed attempt at one passage's vector work, unless a write queued it again since ``read_at``."""
        await self._db.fail_passage_vector_task(
            passage_id, error=error, next_attempt_at=next_attempt_at, read_at=read_at,
        )


def _facet_sql(
    source_filter: SourceFilter | None,
    time_range: SearchTimeRange | None,
) -> tuple[str, list[Any]] | None:
    """The SQL of the Source and time facets on alias ``p``, or ``None`` when a facet admits no passage."""
    sql = ""
    params: list[Any] = []
    if source_filter is not None:
        if source_filter.repo_identifiers:
            return None
        if source_filter.source_ids:
            sql += f" AND p.source_id IN ({','.join('?' for _ in source_filter.source_ids)})"
            params.extend(source_filter.source_ids)
    if time_range is not None and not time_range.is_empty():
        if time_range.date_type != "source_updated_at":
            return None
        if time_range.after is not None:
            sql += " AND julianday(p.document_time) >= julianday(?)"
            params.append(time_range.after.isoformat())
        if time_range.before is not None:
            sql += " AND julianday(p.document_time) < julianday(?)"
            params.append(time_range.before.isoformat())
    return sql, params


def passage_facet_chroma_where(
    source_filter: SourceFilter | None,
    time_range: SearchTimeRange | None,
) -> list[dict[str, Any]] | None:
    """The Source and time facets as Chroma where clauses, by the rules of ``_facet_sql``.

    ``None`` when a facet admits no passage. A passage without a document time
    meets no time bound, as in SQL.
    """
    clauses: list[dict[str, Any]] = []
    if source_filter is not None:
        if source_filter.repo_identifiers:
            return None
        if source_filter.source_ids:
            clauses.append({"source_id": {"$in": list(source_filter.source_ids)}})
    if time_range is not None and not time_range.is_empty():
        if time_range.date_type != "source_updated_at":
            return None
        if time_range.after is not None:
            clauses.append({DOCUMENT_EPOCH: {"$gte": _epoch(time_range.after)}})
        if time_range.before is not None:
            clauses.append({DOCUMENT_EPOCH: {"$lt": _epoch(time_range.before)}})
    return clauses


def _epoch(instant: datetime) -> float:
    """Epoch seconds of ``instant``; a time without a zone is UTC, as ``julianday`` reads it."""
    return (instant if instant.tzinfo is not None else instant.replace(tzinfo=timezone.utc)).timestamp()


def _record(row: Any) -> PassageRecord:
    return PassageRecord(
        id=str(row["id"]),
        source_id=str(row["source_id"]),
        source_unit_id=str(row["source_unit_id"]),
        observation_id=str(row["observation_id"]),
        observation_revision_id=str(row["observation_revision_id"]),
        ordinal=int(row["ordinal"]),
        title=unit_title_text(row["title_json"]),
        heading_path=tuple(json.loads(row["heading_path_json"])),
        body=str(row["body"]),
        document_time=None if row["document_time"] is None else str(row["document_time"]),
        visibility=str(row["visibility"]),
        owner_user_id=None if row["owner_user_id"] is None else str(row["owner_user_id"]),
        project_key=str(row["project_key"]),
    )


def _vector_item(row: Any) -> PassageVectorItem:
    metadata = {
        "source_id": str(row["source_id"]),
        "project_key": str(row["project_key"]),
        "visibility": str(row["visibility"]),
    }
    if row["owner_user_id"] is not None:
        metadata["owner_user_id"] = str(row["owner_user_id"])
    if row["document_time"] is not None:
        metadata["document_time"] = str(row["document_time"])
        metadata[DOCUMENT_EPOCH] = _epoch(datetime.fromisoformat(str(row["document_time"])))
    return PassageVectorItem(
        passage_id=str(row["id"]),
        text=passage_embedding_text(
            unit_title_text(row["title_json"]),
            json.loads(row["heading_path_json"]),
            str(row["body"]),
        ),
        metadata=metadata,
    )
