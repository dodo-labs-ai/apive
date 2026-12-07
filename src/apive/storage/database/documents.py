"""Documents, their side tables and the changelog."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Sequence

from apive.models import (
    ChangelogEntry,
    DocumentRecord,
    content_hash,
)
from apive.sources.activity import (
    SourceActivityLease,
)


from apive.storage.database.rows import (
    _document_item_extra_json,
    _now_iso,
    _parse_dt,
)

logger = logging.getLogger(__name__)



class DocumentsMixin:
    """The ``Database`` methods of: documents, their side tables and the changelog."""


    async def _assert_document_source_writable_unlocked(
        self,
        source_id: str,
        *,
        require_configured_source: bool,
    ) -> None:
        # A no-op write is intentional: it acquires SQLite's cross-process
        # writer fence before source status is read and holds it until the
        # caller commits the document mutation. A plain SELECT here would let
        # another process delete the Source between validation and INSERT.
        cursor = await self.db.execute(
            "UPDATE sources SET status = status WHERE id = ?",
            (source_id,),
        )
        source_exists = bool(cursor.rowcount)
        async with self.db.execute(
            "SELECT status FROM sources WHERE id = ?",
            (source_id,),
        ) as cursor:
            source_row = await cursor.fetchone()
        if not source_exists or source_row is None:
            if require_configured_source:
                await self.db.rollback()
                raise ValueError(f"Source does not exist: {source_id}")
            return
        if source_row["status"] != "active":
            await self.db.rollback()
            if source_row["status"] == "deleting":
                raise ValueError(f"Source is being deleted: {source_id}")
            raise ValueError(f"Source is not active: {source_id}")

    async def upsert_document(
        self,
        doc: DocumentRecord,
        *,
        require_configured_source: bool = False,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        async with self._write_lock:
            try:
                await self._assert_document_source_writable_unlocked(
                    doc.source,
                    require_configured_source=require_configured_source,
                )
                await self._assert_source_activity_fence_unlocked(
                    doc.source,
                    source_activity,
                )
                await self._upsert_document_unlocked(doc)
                await self._assert_source_activity_fence_unlocked(
                    doc.source,
                    source_activity,
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def _upsert_document_unlocked(
        self,
        doc: DocumentRecord,
    ) -> None:
        await self.db.execute(
            """INSERT INTO documents (
            doc_id, source, source_url, title, space_or_project,
            author, last_modified, labels, version, content_hash,
            token_count, last_synced, client, item_extra_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(doc_id) DO UPDATE SET
            source=excluded.source, source_url=excluded.source_url,
            title=excluded.title, space_or_project=excluded.space_or_project,
            author=excluded.author, last_modified=excluded.last_modified,
            labels=excluded.labels, version=excluded.version,
            content_hash=excluded.content_hash, token_count=excluded.token_count,
            last_synced=excluded.last_synced,
            client=COALESCE(excluded.client, documents.client),
            item_extra_json=excluded.item_extra_json,
            updated_at=excluded.updated_at""",
            (
                doc.doc_id,
                doc.source,
                doc.source_url,
                doc.title,
                doc.space_or_project,
                doc.author,
                doc.last_modified.isoformat(),
                json.dumps(doc.labels),
                doc.version,
                doc.content_hash,
                doc.token_count,
                doc.last_synced.isoformat(),
                doc.client,
                _document_item_extra_json(doc),
                _now_iso(),
            ),
        )
        await self._refresh_metadata_fts_for_doc_unlocked(doc.doc_id)

    async def get_document(self, doc_id: str) -> DocumentRecord | None:
        async with self.db.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            return self._row_to_document(row)

    async def restore_document_snapshot(
        self,
        doc: DocumentRecord,
        *,
        require_configured_source: bool = False,
    ) -> None:
        """Restore one document row from a captured snapshot."""
        async with self._write_lock:
            await self._assert_document_source_writable_unlocked(
                doc.source,
                require_configured_source=require_configured_source,
            )
            await self.db.execute(
                """INSERT INTO documents (
                    doc_id, source, source_url, title, space_or_project, author,
                    last_modified, labels, version, content_hash, token_count,
                    last_synced, client, item_extra_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    source=excluded.source, source_url=excluded.source_url,
                    title=excluded.title, space_or_project=excluded.space_or_project,
                    author=excluded.author, last_modified=excluded.last_modified,
                    labels=excluded.labels, version=excluded.version,
                    content_hash=excluded.content_hash, token_count=excluded.token_count,
                    last_synced=excluded.last_synced,
                    client=COALESCE(excluded.client, documents.client),
                    item_extra_json=excluded.item_extra_json,
                    created_at=COALESCE(excluded.created_at, documents.created_at),
                    updated_at=excluded.updated_at""",
                (
                    doc.doc_id,
                    doc.source,
                    doc.source_url,
                    doc.title,
                    doc.space_or_project,
                    doc.author,
                    doc.last_modified.isoformat(),
                    json.dumps(doc.labels),
                    doc.version,
                    doc.content_hash,
                    doc.token_count,
                    doc.last_synced.isoformat(),
                    doc.client,
                    _document_item_extra_json(doc),
                    doc.created_at.isoformat() if doc.created_at else None,
                    doc.updated_at.isoformat() if doc.updated_at else None,
                ),
            )
            await self.db.commit()

    async def get_document_side_table_snapshots(
        self,
        doc_ids: list[str],
        *,
        source_id: str | None = None,
    ) -> dict[str, list[dict]]:
        """Capture document-adjacent rows removed by document/source cascades."""
        unique_doc_ids = list(dict.fromkeys(doc_ids))
        snapshots = {
            "changelog": [],
            "sync_state": [],
            "sync_history": [],
        }

        async def fetch_rows(sql: str, params: tuple) -> list[dict]:
            rows: list[dict] = []
            async with self.db.execute(sql, params) as cursor:
                async for row in cursor:
                    rows.append(dict(row))
            return rows

        if unique_doc_ids:
            placeholders = ",".join("?" for _ in unique_doc_ids)
            snapshots["changelog"] = await fetch_rows(
                f"SELECT * FROM changelog WHERE doc_id IN ({placeholders})",
                tuple(unique_doc_ids),
            )

        if source_id:
            snapshots["sync_state"] = await fetch_rows(
                "SELECT * FROM sync_state WHERE source = ?",
                (source_id,),
            )
            snapshots["sync_history"] = await fetch_rows(
                "SELECT * FROM sync_history WHERE source = ?",
                (source_id,),
            )

        return snapshots

    async def restore_document_side_table_snapshots(self, snapshots: dict[str, list[dict]]) -> None:
        """Restore document-adjacent rows captured before a cascade delete."""
        async with self._write_lock:
            for table in (
                "changelog",
                "sync_state",
                "sync_history",
            ):
                for row in snapshots.get(table, []):
                    columns = list(row.keys())
                    placeholders = ",".join("?" for _ in columns)
                    assignments = ",".join(f"{column}=excluded.{column}" for column in columns)
                    await self.db.execute(
                        f"""INSERT INTO {table} ({",".join(columns)})
                            VALUES ({placeholders})
                            ON CONFLICT DO UPDATE SET {assignments}""",
                        tuple(row[column] for column in columns),
                    )
            await self.db.commit()

    async def list_documents(
        self,
        source: str | None = None,
        search: str | None = None,
        limit: int = 100,
    ) -> list[DocumentRecord]:
        query = "SELECT * FROM documents WHERE 1=1"
        params: list = []
        if source:
            query += " AND source = ?"
            params.append(source)
        if search:
            query += " AND (title LIKE ? OR doc_id LIKE ?)"
            like = f"%{search}%"
            params.extend([like, like])
        query += " ORDER BY last_modified DESC LIMIT ?"
        params.append(limit)

        results: list[DocumentRecord] = []
        async with self.db.execute(query, params) as cursor:
            async for row in cursor:
                results.append(self._row_to_document(row))
        return results

    async def count_documents(self, source: str | None = None) -> int:
        """Return the number of Documents, or of the Documents one Source holds."""
        if source:
            query = """SELECT COUNT(DISTINCT document_id)
                         FROM source_unit_document_lineage_history
                        WHERE source_id = ? AND is_current = 1"""
            params: tuple[str, ...] = (source,)
        else:
            query = "SELECT COUNT(*) FROM documents"
            params = ()

        async with self.db.execute(query, params) as cursor:
            row = await cursor.fetchone()
            return int(row[0]) if row else 0

    async def list_indexed_doc_ids(self, source_id: str) -> set[str]:
        """Return the Documents the Source holds: those with a current Source Unit."""
        async with self.db.execute(
            """SELECT DISTINCT document_id
                 FROM source_unit_document_lineage_history
                WHERE source_id = ? AND is_current = 1""",
            (source_id,),
        ) as cursor:
            return {str(row[0]) async for row in cursor}

    async def count_missing_pdf_uris(self, source_id: str) -> int:
        """Count the Source's non-empty Units whose current stored input has no PDF.

        The caller asks only for a Source whose type exports a PDF of each Unit.
        """
        async with self.db.execute(
            """SELECT COUNT(*)
                 FROM source_unit_inputs input
                 JOIN source_units unit
                   ON unit.id = input.source_unit_id
                  AND unit.current_revision_id = input.unit_revision_id
                WHERE input.source_id = ?
                  AND input.normalized_content_uri IS NOT NULL
                  AND input.normalized_content_uri <> ''
                  AND (input.normalized_content_hash IS NULL OR input.normalized_content_hash <> ?)
                  AND (input.pdf_content_uri IS NULL OR input.pdf_content_uri = '')""",
            (source_id, content_hash("")),
        ) as cursor:
            row = await cursor.fetchone()
            return int(row[0] if row else 0)

    async def list_documents_missing_pdf(self, source_types: Sequence[str]) -> set[str]:
        """The Documents whose current non-empty stored input has no PDF, among Sources of these types."""
        if not source_types:
            return set()
        placeholders = ", ".join("?" for _ in source_types)
        async with self.db.execute(
            f"""SELECT DISTINCT input.document_id
                  FROM source_unit_inputs input
                  JOIN source_units unit
                    ON unit.id = input.source_unit_id
                   AND unit.current_revision_id = input.unit_revision_id
                  JOIN sources s ON s.id = input.source_id
                 WHERE s.type IN ({placeholders})
                   AND input.normalized_content_uri IS NOT NULL
                   AND input.normalized_content_uri <> ''
                   AND (input.pdf_content_uri IS NULL OR input.pdf_content_uri = '')""",
            tuple(source_types),
        ) as cursor:
            return {str(row[0]) async for row in cursor}

    async def insert_changelog(self, entry: ChangelogEntry) -> None:
        """Record one Document change in the changelog."""
        async with self._write_transaction():
            await self.db.execute(
                """INSERT INTO changelog (
                    doc_id, change_type, previous_version, current_version,
                    content_diff, ai_change_summary, detected_at, title, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    entry.doc_id,
                    entry.change_type,
                    entry.previous_version,
                    entry.current_version,
                    entry.content_diff,
                    entry.ai_change_summary,
                    entry.detected_at.isoformat(),
                    entry.title,
                    entry.source,
                ),
            )
            await self.db.commit()

    async def delete_projected_document(
        self,
        doc_id: str,
        *,
        source_id: str,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        """Remove one Source's copy of a Document that it no longer holds.

        This method never changes Memory lifecycle and never deletes Source
        Projection or Evidence lineage. It requires that no Memory names the
        Document as this Source's provenance, which this transaction checks; a
        caller retiring Memories first applies the Lifecycle Plan that removes
        their document Support.

        The stored input of this Source's Units that no longer hold the
        Document is removed and its objects are queued for cleanup; objects
        are written per Source, so no other Source's input shares them. The
        shared Document row stays while another Source holds the Document or
        another Source's Memory names it, and is deleted with its side tables
        otherwise.
        """

        async with self._write_lock:
            try:
                await self._assert_source_activity_fence_unlocked(
                    source_id,
                    source_activity,
                )
                async with self.db.execute(
                    "SELECT 1 FROM memory_sources WHERE doc_id = ? AND source_id = ? LIMIT 1",
                    (doc_id, source_id),
                ) as cursor:
                    if await cursor.fetchone() is not None:
                        raise ValueError("active document support remains after lifecycle plan")
                released_inputs = await self.db.execute_fetchall(
                    """SELECT input.source_unit_id, input.raw_content_uri,
                              input.normalized_content_uri, input.pdf_content_uri
                         FROM source_unit_inputs input
                        WHERE input.source_id = ? AND input.document_id = ?
                          AND NOT EXISTS (
                              SELECT 1 FROM source_unit_document_lineage_history lineage
                               WHERE lineage.source_unit_id = input.source_unit_id
                                 AND lineage.document_id = input.document_id
                                 AND lineage.is_current = 1
                          )""",
                    (source_id, doc_id),
                )
                for row in released_inputs:
                    await self.db.execute(
                        "DELETE FROM source_unit_inputs WHERE source_unit_id = ?",
                        (row["source_unit_id"],),
                    )
                    await self._release_input_objects_unlocked(
                        source_id,
                        (row["raw_content_uri"], row["normalized_content_uri"], row["pdf_content_uri"]),
                        document_id=doc_id,
                    )
                async with self.db.execute(
                    "SELECT source FROM documents WHERE doc_id = ?",
                    (doc_id,),
                ) as cursor:
                    document_row = await cursor.fetchone()
                if document_row is not None:
                    async with self.db.execute(
                        "SELECT 1 FROM memory_sources WHERE doc_id = ? LIMIT 1",
                        (doc_id,),
                    ) as cursor:
                        named_by_memory = await cursor.fetchone() is not None
                    surviving_source = await self._document_surviving_source_unlocked(
                        doc_id,
                        excluding_source_id=source_id,
                    )
                    if surviving_source is not None:
                        await self.db.execute(
                            "UPDATE documents SET source = ? WHERE doc_id = ? AND source = ?",
                            (surviving_source, doc_id, source_id),
                        )
                    elif not named_by_memory:
                        await self.db.execute("DELETE FROM memory_search_metadata_fts WHERE doc_id = ?", (doc_id,))
                        await self.db.execute(
                            "DELETE FROM memory_search_metadata_alias_fts WHERE doc_id = ?",
                            (doc_id,),
                        )
                        await self.db.execute(
                            "DELETE FROM memory_search_metadata_trigram WHERE doc_id = ?",
                            (doc_id,),
                        )
                        await self.db.execute("DELETE FROM changelog WHERE doc_id = ?", (doc_id,))
                        await self.db.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
                await self._assert_source_activity_fence_unlocked(
                    source_id,
                    source_activity,
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise


    def _row_to_document(self, row) -> DocumentRecord:
        d = dict(row)
        return DocumentRecord(
            doc_id=d["doc_id"],
            source=d["source"],
            source_url=d["source_url"],
            title=d["title"],
            space_or_project=d["space_or_project"],
            author=d["author"],
            last_modified=datetime.fromisoformat(d["last_modified"]),
            labels=json.loads(d.get("labels") or "[]"),
            version=d["version"],
            content_hash=d["content_hash"],
            token_count=d["token_count"],
            last_synced=datetime.fromisoformat(d["last_synced"]),
            client=d.get("client"),
            created_at=_parse_dt(d.get("created_at")),
            updated_at=_parse_dt(d.get("updated_at")),
            item_extra=json.loads(d.get("item_extra_json") or "{}"),
        )

