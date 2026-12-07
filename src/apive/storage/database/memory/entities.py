"""Entities, aliases and the Memory entity links."""

from __future__ import annotations

import asyncio
import logging
from typing import Mapping, Sequence

from apive.models import (
    Entity,
    EntityAlias,
    canonicalize_entity_name,
)
from apive.storage.access_predicate import visible_entity_sql, visible_sql
from apive.storage.adapters.context import (
    MemoryScope,
    allowed_search_statuses,
)
from apive.storage.adapters.protocols import (
    EntityResolutionScope,
    EntityUpsert,
)


from apive.storage.database.rows import (
    _drain_task_despite_cancellation,
    _entity_from_row,
    _parse_dt,
)

logger = logging.getLogger(__name__)



class EntitiesMixin:
    """The ``Database`` methods of: entities, aliases and the Memory entity links."""


    async def link_memory_entity(self, memory_id: str, entity_id: int) -> None:
        """Link one entity to a memory and refresh the memory's FTS5 row."""
        async with self._write_transaction():
            await self._link_memory_entities_unlocked(memory_id, (entity_id,))
            await self._rebuild_memory_fts_unlocked(
                memory_id,
                search_visible_statuses=set(allowed_search_statuses()),
            )
            await self.db.commit()

    async def get_memory_entity_ids(self, memory_id: str) -> list[int]:
        results: list[int] = []
        async with self.db.execute(
            "SELECT entity_id FROM memory_entities WHERE memory_id = ?",
            (memory_id,),
        ) as cursor:
            async for row in cursor:
                results.append(row[0])
        return results

    async def get_memory_entity_names(self, memory_id: str) -> list[str]:
        """Return canonical entity names linked to a memory, in entity ID order."""
        results: list[str] = []
        async with self.db.execute(
            """SELECT e.canonical_name
               FROM memory_entities me
               JOIN entities e ON me.entity_id = e.id
               WHERE me.memory_id = ?
               ORDER BY e.id""",
            (memory_id,),
        ) as cursor:
            async for row in cursor:
                results.append(row[0])
        return results

    # ==================================================================
    # Entities
    # ==================================================================

    async def load_entity_resolution_context(
        self,
        canonical_names: Sequence[str],
        *,
        candidate_limit: int,
        scope: EntityResolutionScope,
    ):
        """Load exact, alias, and bounded lexical candidates in fixed queries."""

        from apive.storage.adapters.protocols import EntityResolutionContext

        names = tuple(dict.fromkeys(name for name in canonical_names if name))
        if not names:
            return EntityResolutionContext({}, {}, {})
        placeholders = ",".join("?" for _ in names)
        exact: dict[str, Entity] = {}
        async with self.db.execute(
            f"SELECT * FROM entities WHERE canonical_name IN ({placeholders})",
            names,
        ) as cursor:
            async for row in cursor:
                entity = _entity_from_row(dict(row))
                exact[entity.canonical_name] = entity

        eligible_aliases: dict[str, list[tuple[int, EntityAlias, Entity]]] = {}
        async with self.db.execute(
            f"""SELECT ea.*, e.canonical_name, e.display_name
                  FROM entity_aliases ea
                  JOIN entities e ON e.id = ea.canonical_id
                 WHERE ea.alias_normalized IN ({placeholders})
                   AND (ea.access_context_hash = ? OR (
                       ea.access_context_hash = ''
                       AND ea.source IN ('manual', 'admin_manual', 'deterministic')
                   ))
                 ORDER BY ea.alias_normalized,
                          CASE ea.source
                              WHEN 'manual' THEN 0
                              WHEN 'admin_manual' THEN 0
                              WHEN 'deterministic' THEN 1
                              ELSE 2
                          END,
                          ea.canonical_id""",
            (*names, scope.access_context_hash),
        ) as cursor:
            async for row in cursor:
                data = dict(row)
                source_priority = (
                    0 if data["source"] in {"manual", "admin_manual"} else 1 if data["source"] == "deterministic" else 2
                )
                eligible_aliases.setdefault(data["alias_normalized"], []).append(
                    (
                        source_priority,
                        EntityAlias(
                            alias=data["alias"],
                            alias_normalized=data["alias_normalized"],
                            canonical_id=int(data["canonical_id"]),
                            source=data["source"],
                            access_context_hash=data["access_context_hash"] or None,
                            created_at=_parse_dt(data["created_at"]),
                        ),
                        Entity(
                            id=int(data["canonical_id"]),
                            canonical_name=data["canonical_name"],
                            display_name=data["display_name"],
                        ),
                    )
                )

        aliases: dict[str, EntityAlias] = {}
        alias_conflict_candidates: dict[str, tuple[Entity, ...]] = {}
        for name, rows in eligible_aliases.items():
            highest_priority = min(row[0] for row in rows)
            highest = tuple(row for row in rows if row[0] == highest_priority)
            canonical_ids = {row[1].canonical_id for row in highest}
            if len(canonical_ids) == 1:
                aliases[name] = highest[0][1]
            else:
                alias_conflict_candidates[name] = tuple({row[2].id: row[2] for row in highest}.values())

        unresolved = tuple(name for name in names if name not in exact and name not in aliases)
        candidates: dict[str, tuple[Entity, ...]] = {
            name: alias_conflict_candidates.get(name, ())[:candidate_limit] for name in unresolved
        }
        terms = tuple(
            dict.fromkeys(
                token
                for name in unresolved
                for token in tuple(item for item in name.split() if len(item) >= 3 and item.replace(".", "").isalnum())[
                    :4
                ]
            )
        )
        if terms:
            max_rows = max(candidate_limit, len(unresolved) * candidate_limit * 2)
            pool: list[Entity] = []
            for start in range(0, len(terms), 400):
                term_batch = terms[start : start + 400]
                term_predicate = " OR ".join(
                    "LOWER(canonical_name) LIKE ? OR LOWER(display_name) LIKE ?" for _term in term_batch
                )
                term_params = tuple(value for term in term_batch for value in (f"%{term}%", f"%{term}%"))
                async with self.db.execute(
                    f"""SELECT * FROM entities
                        WHERE {term_predicate}
                        ORDER BY canonical_name
                        LIMIT ?""",
                    (*term_params, max_rows),
                ) as cursor:
                    async for row in cursor:
                        pool.append(_entity_from_row(dict(row)))
            pool = list({entity.id: entity for entity in pool}.values())
            for name in unresolved:
                name_tokens = set(name.split())
                ranked = sorted(
                    pool,
                    key=lambda entity: (
                        -len(name_tokens.intersection(entity.canonical_name.split())),
                        entity.canonical_name,
                    ),
                )
                lexical = tuple(entity for entity in ranked if name_tokens.intersection(entity.canonical_name.split()))
                candidates[name] = tuple({entity.id: entity for entity in (*candidates[name], *lexical)}.values())[
                    :candidate_limit
                ]
        return EntityResolutionContext(exact, aliases, candidates)

    async def upsert_entities(
        self,
        entities: Sequence[EntityUpsert],
    ) -> Mapping[str, int]:
        """Create missing canonical entities in one transaction."""

        values = tuple(dict.fromkeys(entities))
        if not values:
            return {}
        async with self._write_lock:
            try:
                await self.db.executemany(
                    """INSERT INTO entities (canonical_name, display_name)
                       VALUES (?, ?)
                       ON CONFLICT(canonical_name) DO UPDATE SET display_name=excluded.display_name""",
                    tuple((item.canonical_name, item.display_name) for item in values),
                )
                names = tuple(item.canonical_name for item in values)
                placeholders = ",".join("?" for _ in names)
                resolved: dict[str, int] = {}
                async with self.db.execute(
                    f"SELECT id, canonical_name FROM entities WHERE canonical_name IN ({placeholders})",
                    names,
                ) as cursor:
                    async for row in cursor:
                        resolved[str(row["canonical_name"])] = int(row["id"])
                await self._refresh_entity_alias_search_many_unlocked(tuple(resolved.values()))
                await self.db.commit()
                return resolved
            except BaseException:
                rollback_task = asyncio.create_task(self.db.rollback())
                await _drain_task_despite_cancellation(rollback_task)
                raise

    async def insert_aliases(self, aliases: Sequence[EntityAlias]) -> None:
        """Insert confirmed aliases and refresh their lexical projection once."""

        values = tuple(aliases)
        if not values:
            return
        async with self._write_lock:
            try:
                normalized_values = tuple(
                    (
                        item.alias,
                        item.alias_normalized,
                        item.canonical_id,
                        item.source,
                        item.access_context_hash or "",
                    )
                    for item in values
                )
                if any(
                    source == "resolver_confirmed" and not access_context_hash
                    for _alias, _normalized, _canonical_id, source, access_context_hash in normalized_values
                ):
                    raise ValueError("resolver-confirmed aliases require an access context")
                await self.db.executemany(
                    """INSERT INTO entity_aliases (
                           alias, alias_normalized, canonical_id, source, access_context_hash
                       ) VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(alias_normalized, canonical_id, access_context_hash)
                       DO UPDATE SET alias=excluded.alias, source=excluded.source""",
                    normalized_values,
                )
                await self._refresh_entity_alias_search_many_unlocked(
                    tuple(dict.fromkeys(item.canonical_id for item in values))
                )
                await self.db.commit()
            except BaseException:
                rollback_task = asyncio.create_task(self.db.rollback())
                await _drain_task_despite_cancellation(rollback_task)
                raise

    async def upsert_entity(
        self,
        canonical_name: str,
        display_name: str,
    ) -> int:
        """Insert or update an entity. Returns the entity id."""
        async with self._write_lock:
            try:
                await self.db.execute(
                    """INSERT INTO entities (canonical_name, display_name)
                       VALUES (?, ?)
                       ON CONFLICT(canonical_name) DO UPDATE SET
                       display_name=excluded.display_name""",
                    (canonical_name, display_name),
                )
                async with self.db.execute(
                    "SELECT id FROM entities WHERE canonical_name = ?",
                    (canonical_name,),
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row is not None
                    entity_id = int(row[0])
                await self._refresh_entity_alias_search_unlocked(entity_id)
                await self.db.commit()
                return entity_id
            except BaseException:
                rollback_task = asyncio.create_task(self.db.rollback())
                await _drain_task_despite_cancellation(rollback_task)
                raise

    async def _refresh_entity_alias_search_unlocked(self, entity_id: int) -> None:
        await self._refresh_entity_alias_search_many_unlocked((entity_id,))

    async def _refresh_entity_alias_search_many_unlocked(
        self,
        entity_ids: Sequence[int],
    ) -> None:
        ids = tuple(dict.fromkeys(int(entity_id) for entity_id in entity_ids))
        if not ids:
            return
        for start in range(0, len(ids), 400):
            batch = ids[start : start + 400]
            placeholders = ",".join("?" for _ in batch)
            await self.db.execute(
                f"DELETE FROM entity_alias_search_fts WHERE entity_id IN ({placeholders})",
                batch,
            )
            entity_rows = await self.db.execute_fetchall(
                f"SELECT id, canonical_name, display_name FROM entities WHERE id IN ({placeholders})",
                batch,
            )
            aliases = await self.db.execute_fetchall(
                f"""SELECT canonical_id, alias, alias_normalized
                       FROM entity_aliases
                      WHERE canonical_id IN ({placeholders})
                        AND access_context_hash = ''
                        AND source IN ('manual', 'admin_manual', 'deterministic')""",
                batch,
            )
            canonical_by_id = {int(row["id"]): str(row["canonical_name"]) for row in entity_rows}
            projection_rows = [
                (
                    int(row["id"]),
                    str(row["canonical_name"]),
                    str(row["canonical_name"]),
                    " ".join(part for part in (row["canonical_name"] or "", row["display_name"] or "") if part),
                )
                for row in entity_rows
            ]
            projection_rows.extend(
                (
                    int(row["canonical_id"]),
                    canonical_by_id[int(row["canonical_id"])],
                    str(row["alias_normalized"]),
                    " ".join(part for part in (row["alias"] or "", row["alias_normalized"] or "") if part),
                )
                for row in aliases
                if int(row["canonical_id"]) in canonical_by_id
            )
            if projection_rows:
                await self.db.executemany(
                    """INSERT INTO entity_alias_search_fts (
                           entity_id, canonical_name, alias_normalized, search_text
                       ) VALUES (?, ?, ?, ?)""",
                    projection_rows,
                )

    async def get_all_entities(self) -> list[Entity]:
        results: list[Entity] = []
        async with self.db.execute("SELECT * FROM entities ORDER BY canonical_name") as cursor:
            async for row in cursor:
                results.append(_entity_from_row(dict(row)))
        return results

    async def list_entities(
        self,
        *,
        scope: MemoryScope,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[Entity], int]:
        """List the Entities linked to at least one Memory visible under ``scope``."""
        entity_predicate_sql, params = visible_entity_sql(scope, "e")
        query = f"SELECT e.* FROM entities e WHERE {entity_predicate_sql}"
        if search:
            query += " AND (e.canonical_name LIKE ? OR e.display_name LIKE ?)"
            like = f"%{search}%"
            params.extend([like, like])

        count_q = query.replace("SELECT e.*", "SELECT COUNT(*)", 1)
        async with self.db.execute(count_q, params) as cursor:
            total_row = await cursor.fetchone()
            total = total_row[0] if total_row else 0

        query += " ORDER BY e.display_name LIMIT ? OFFSET ?"
        page_params = [*params, limit, offset]
        entities: list[Entity] = []
        async with self.db.execute(query, page_params) as cursor:
            async for row in cursor:
                entities.append(_entity_from_row(dict(row)))
        return entities, total

    async def get_entity(self, entity_id: int) -> Entity | None:
        async with self.db.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)) as cursor:
            row = await cursor.fetchone()
            return _entity_from_row(dict(row)) if row else None

    async def count_memories_for_entity(self, entity_id: int, *, scope: MemoryScope) -> int:
        """Count the Memories linked to ``entity_id`` that are visible under ``scope``."""
        predicate_sql, predicate_params = visible_sql(scope, "m")
        async with self.db.execute(
            f"""SELECT COUNT(*)
                  FROM memory_entities me
                  JOIN memories m ON m.id = me.memory_id
                 WHERE me.entity_id = ? AND {predicate_sql}""",
            (entity_id, *predicate_params),
        ) as cursor:
            count_row = await cursor.fetchone()
            return count_row[0] if count_row else 0

    async def merge_entities(self, *, source_id: int, target_id: int) -> dict:
        """Merge one entity into another and return source/target names."""
        if source_id == target_id:
            raise ValueError("Source and target entities must differ")

        async with self._write_lock:
            try:
                async with self.db.execute(
                    "SELECT * FROM entities WHERE id = ?",
                    (source_id,),
                ) as cursor:
                    source_row = await cursor.fetchone()
                if source_row is None:
                    raise LookupError("Source entity not found")
                source = _entity_from_row(dict(source_row))
                async with self.db.execute(
                    "SELECT * FROM entities WHERE id = ?",
                    (target_id,),
                ) as cursor:
                    target_row = await cursor.fetchone()
                if target_row is None:
                    raise LookupError("Target entity not found")
                target = _entity_from_row(dict(target_row))
                relinked_memory_ids = [
                    str(row["memory_id"])
                    for row in await self.db.execute_fetchall(
                        "SELECT memory_id FROM memory_entities WHERE entity_id = ? ORDER BY memory_id",
                        (source_id,),
                    )
                ]

                await self.db.execute(
                    """UPDATE OR IGNORE memory_entities
                       SET entity_id = ?
                       WHERE entity_id = ?""",
                    (target_id, source_id),
                )
                await self.db.execute(
                    "DELETE FROM memory_entities WHERE entity_id = ?",
                    (source_id,),
                )
                await self.db.execute(
                    """UPDATE OR IGNORE entity_aliases
                       SET canonical_id = ?
                       WHERE canonical_id = ?""",
                    (target_id, source_id),
                )
                await self.db.execute(
                    "DELETE FROM entity_aliases WHERE canonical_id = ?",
                    (source_id,),
                )
                await self.db.execute(
                    """INSERT OR IGNORE INTO entity_aliases
                       (alias, alias_normalized, canonical_id, source)
                       VALUES (?, ?, ?, 'admin_manual')""",
                    (
                        source.canonical_name,
                        canonicalize_entity_name(source.canonical_name),
                        target_id,
                    ),
                )
                await self.db.execute("DELETE FROM entities WHERE id = ?", (source_id,))
                await self.db.execute("DELETE FROM entity_alias_search_fts WHERE entity_id = ?", (source_id,))
                await self._refresh_entity_alias_search_unlocked(target_id)
                search_visible_statuses = set(allowed_search_statuses())
                for memory_id in relinked_memory_ids:
                    await self._rebuild_memory_fts_unlocked(
                        memory_id,
                        search_visible_statuses=search_visible_statuses,
                    )
                await self.db.commit()
            except BaseException:
                rollback_task = asyncio.create_task(self.db.rollback())
                await _drain_task_despite_cancellation(rollback_task)
                raise

        return {
            "source_id": source_id,
            "source_name": source.canonical_name,
            "target_id": target_id,
            "target_name": target.canonical_name,
        }

    async def remove_entity_alias(self, *, entity_id: int, alias_normalized: str) -> bool:
        async with self._write_lock:
            try:
                result = await self.db.execute(
                    """DELETE FROM entity_aliases
                        WHERE alias_normalized = ? AND canonical_id = ?
                          AND access_context_hash = ''""",
                    (alias_normalized, entity_id),
                )
                if result.rowcount > 0:
                    await self._refresh_entity_alias_search_unlocked(entity_id)
                await self.db.commit()
                return result.rowcount > 0
            except BaseException:
                rollback_task = asyncio.create_task(self.db.rollback())
                await _drain_task_despite_cancellation(rollback_task)
                raise

    async def insert_alias(
        self,
        alias: str,
        alias_normalized: str,
        canonical_id: int,
        source: str,
    ) -> None:
        async with self._write_lock:
            await self.db.execute(
                """INSERT OR IGNORE INTO entity_aliases (
                    alias, alias_normalized, canonical_id, source, access_context_hash
                ) VALUES (?, ?, ?, ?, '')""",
                (alias, alias_normalized, canonical_id, source),
            )
            await self._refresh_entity_alias_search_unlocked(canonical_id)
            await self.db.commit()

    async def get_aliases_for_entity(self, entity_id: int) -> list[EntityAlias]:
        results: list[EntityAlias] = []
        async with self.db.execute(
            """SELECT * FROM entity_aliases
                WHERE canonical_id = ? AND access_context_hash = ''
                  AND source IN ('manual', 'admin_manual', 'deterministic')""",
            (entity_id,),
        ) as cursor:
            async for row in cursor:
                d = dict(row)
                results.append(
                    EntityAlias(
                        alias=d["alias"],
                        alias_normalized=d["alias_normalized"],
                        canonical_id=d["canonical_id"],
                        source=d["source"],
                        access_context_hash=d["access_context_hash"] or None,
                        created_at=_parse_dt(d["created_at"]),
                    )
                )
        return results

    async def get_all_aliases(self) -> list[tuple[str, int]]:
        """Return all (alias_normalized, canonical_id) pairs for entity detection."""
        results: list[tuple[str, int]] = []
        async with self.db.execute(
            """SELECT alias_normalized, canonical_id FROM entity_aliases
                WHERE access_context_hash = ''
                  AND source IN ('manual', 'admin_manual', 'deterministic')"""
        ) as cursor:
            async for row in cursor:
                results.append((row["alias_normalized"], row["canonical_id"]))
        return results

