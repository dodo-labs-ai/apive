"""Projects and project deletion."""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from typing import Any, Sequence

from apive.models import (
    RESERVED_PROJECT_KEYS,
    UNSORTED_PROJECT_KEY,
    Project,
)
from apive.sources.project_binding import released_project_bindings
from apive.storage import passages as passage_rows


from apive.storage.database.rows import (
    _now_iso,
    _parse_dt,
)

logger = logging.getLogger(__name__)



class ProjectsMixin:
    """The ``Database`` methods of: projects and project deletion."""

    async def create_project(self, *, key: str, name: str) -> Project:
        """Insert a project row, raising ValueError if `key` already exists."""
        proj_id = f"proj-{uuid.uuid4().hex[:12]}"
        try:
            async with self._write_lock:
                await self.db.execute(
                    "INSERT INTO projects (id, key, name) VALUES (?, ?, ?)",
                    (proj_id, key, name),
                )
                await self.db.commit()
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"project key {key!r} already exists") from exc
        created = await self.get_project(proj_id)
        if created is None:
            raise RuntimeError(f"project {proj_id!r} disappeared after insert")
        return created

    async def get_project(self, project_id: str) -> Project | None:
        async with self.db.execute(
            "SELECT id, key, name, created_at FROM projects WHERE id = ?",
            (project_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return Project(
            id=row["id"],
            key=row["key"],
            name=row["name"],
            created_at=_parse_dt(row["created_at"]),
        )

    async def list_projects(self) -> list[Project]:
        out: list[Project] = []
        async with self.db.execute("SELECT id, key, name, created_at FROM projects ORDER BY key") as cur:
            async for row in cur:
                out.append(
                    Project(
                        id=row["id"],
                        key=row["key"],
                        name=row["name"],
                        created_at=_parse_dt(row["created_at"]),
                    )
                )
        return out

    async def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
    ) -> Project | None:
        """Rename a project; `None` for an unknown id.

        Reserved keys (SHARED, UNSORTED) raise `ValueError` whenever a
        name is supplied, so the built-in buckets keep their name.
        """
        target = await self.get_project(project_id)
        if target is None:
            return None
        fields: list[str] = []
        params: list[Any] = []
        if name is not None:
            fields.append("name = ?")
            params.append(name)
        if not fields:
            return target
        if target.key in RESERVED_PROJECT_KEYS:
            raise ValueError(f"project {target.key!r} is reserved and cannot be changed")
        params.append(project_id)
        async with self._write_lock:
            await self.db.execute(
                f"UPDATE projects SET {', '.join(fields)} WHERE id = ?",
                params,
            )
            await self.db.commit()
        return await self.get_project(project_id)

    async def _deletable_project(self, project_id: str) -> Project:
        target = await self.get_project(project_id)
        if target is None:
            raise LookupError(f"project {project_id!r} not found")
        if target.key in RESERVED_PROJECT_KEYS:
            raise ValueError(f"project {target.key!r} is reserved and cannot be deleted")
        return target

    async def list_project_item_ids(self, project_id: str) -> list[str]:
        """The participants' items filed under the project, which deleting it moves to UNSORTED.

        Pairs with `commit_project_deletion`: the caller reads the ids
        first, has the modules move their projections such as vectors,
        then commits the rebucket with the same ids. Reserved keys (SHARED,
        UNSORTED) raise `ValueError`; an unknown id raises `LookupError`.
        """
        target = await self._deletable_project(project_id)
        item_ids: list[str] = []
        for participant in self._participants:
            item_ids.extend(await participant.project_items(target.key))
        return item_ids

    async def list_sources_released_by_project_deletion(self, project_id: str) -> list[str]:
        """Return the ids of the Sources that deleting the project releases,
        exactly the ids `commit_project_deletion` would return now.

        Reserved keys (SHARED, UNSORTED) raise `ValueError`; an unknown id
        raises `LookupError`.
        """
        target = await self._deletable_project(project_id)
        return [source_id for source_id, _ in await self._released_project_bindings(target.key)]

    async def _released_project_bindings(self, project_key: str) -> list[tuple[str, dict[str, Any] | None]]:
        async with self.db.execute(
            "SELECT id, project_binding FROM sources "
            "WHERE project_binding IS NOT NULL AND status <> 'retired' ORDER BY id"
        ) as cursor:
            stored_bindings = [(str(row["id"]), row["project_binding"]) for row in await cursor.fetchall()]
        return released_project_bindings(stored_bindings, project_key)

    async def commit_project_deletion(self, project_id: str, affected_ids: Sequence[str]) -> list[str]:
        """Have the storage participants move the named items, such as
        Memories, to UNSORTED, release the binding of every Source that
        names the project, and drop the project row, in one transaction. Returns the ids of the released Sources; the rule
        is `released_project_bindings`, so a retired Source or a binding
        that is not a JSON object keeps its row as is.

        `affected_ids` is the snapshot the caller already moved on the
        vector side. Rebucketing by id rather than by `project_key`
        means a memory inserted under this project after the snapshot
        was taken stays untouched here, so the relational and vector
        channels never disagree about which rows this delete moved.

        Reserved keys (SHARED, UNSORTED) raise `ValueError`. Calling
        with an empty `affected_ids` list still drops the project row
        so a project that owned no memories deletes cleanly.
        """
        target = await self.get_project(project_id)
        if target is None:
            return []
        if target.key in RESERVED_PROJECT_KEYS:
            raise ValueError(f"project {target.key!r} is reserved and cannot be deleted")
        async with self._write_lock:
            try:
                released = await self._released_project_bindings(target.key)
                for source_id, binding in released:
                    await self.db.execute(
                        "UPDATE sources SET project_binding = ? WHERE id = ?",
                        (json.dumps(binding) if binding else None, source_id),
                    )
                for participant in self._participants:
                    await participant.project_deleting(
                        target.key, moved_to=UNSORTED_PROJECT_KEY, item_ids=tuple(affected_ids)
                    )
                await passage_rows.move_project(self.db, target.key, UNSORTED_PROJECT_KEY, _now_iso())
                await self.db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return [source_id for source_id, _ in released]

    async def _document_surviving_source_unlocked(
        self,
        doc_id: str,
        *,
        excluding_source_id: str,
    ) -> str | None:
        """Return a deterministic surviving Configured Source for a shared document.

        A candidate is an active Source other than ``excluding_source_id``
        whose current Unit holds the Document, or under which a storage
        participant's rows name it.
        """

        async with self.db.execute(
            """SELECT DISTINCT source_id FROM source_unit_document_lineage_history
                WHERE document_id = ? AND source_id <> ? AND is_current = 1""",
            (doc_id, excluding_source_id),
        ) as cursor:
            candidates = {str(row["source_id"]) async for row in cursor}
        for participant in self._participants:
            hold = await participant.document_hold(doc_id, source_id=excluding_source_id)
            candidates |= hold.source_ids
        candidates.discard(excluding_source_id)
        if not candidates:
            return None
        ordered = sorted(candidates)
        placeholders = ",".join("?" for _ in ordered)
        async with self.db.execute(
            f"""SELECT MIN(id) AS source_id FROM sources
                 WHERE id IN ({placeholders}) AND status = 'active'""",
            ordered,
        ) as cursor:
            row = await cursor.fetchone()
        return str(row["source_id"]) if row is not None and row["source_id"] else None

