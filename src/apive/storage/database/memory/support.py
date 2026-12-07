"""Memory Unit Support, Evidence References and Memory origins."""

from __future__ import annotations

import json
import logging
import uuid
from collections import defaultdict
from typing import Collection, Mapping, Sequence

from apive.source_structure.evidence_role import EvidenceRole
from apive.source_structure.text_view import TextEvidenceView
from apive.sources.activity import (
    SourceActivityLease,
)
from apive.sources.projection import (
    AnchorKind,
    SourceAnchor,
)
from apive.storage.adapters.context import (
    allowed_search_statuses,
)
from apive.storage.adapters.protocols import (
    STORAGE_BIND_CHUNK_SIZE,
    ActiveMemorySupportState,
    ActiveMemoryUnitSupportRow,
    build_active_memory_unit_support_states,
)
from apive.storage.memory_records.evidence import (
    ActiveSupportEvidence,
    EvidencePartKind,
    EvidenceReference,
    MemoryUnitSupportAssertion,
    evidence_context_association_id,
    evidence_part_set_digest,
    evidence_reference_id_for,
    evidence_unit_revision_lineage_is_valid,
    memory_unit_support_assertion_id,
    validate_evidence_references,
)


from apive.storage.database.rows import (
    _now_iso,
    _today_iso,
)

logger = logging.getLogger(__name__)



class MemorySupportMixin:
    """The ``Database`` methods of: memory Unit Support, Evidence References and Memory origins."""

    async def rebind_projected_document_support(
        self,
        old_doc_id: str,
        new_doc_id: str,
        *,
        source_id: str,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        """Move one Source's document provenance after its Source Unit moved.

        Source Projection and Evidence lineage remain pinned to immutable old
        revisions. Only this Source's compatibility ``memory_sources`` edges
        follow the current document locator; another Source that still holds
        the old Document keeps its edges.
        """
        if old_doc_id == new_doc_id:
            return
        async with self._write_lock:
            try:
                await self._assert_source_activity_fence_unlocked(
                    source_id,
                    source_activity,
                )
                async with self.db.execute(
                    "SELECT 1 FROM documents WHERE doc_id = ?",
                    (new_doc_id,),
                ) as cursor:
                    if await cursor.fetchone() is None:
                        raise ValueError("target document must exist before provenance rebind")
                await self.db.execute(
                    """DELETE FROM memory_sources AS old_support
                       WHERE old_support.doc_id = ? AND old_support.source_id = ?
                         AND EXISTS (
                             SELECT 1 FROM memory_sources AS new_support
                             WHERE new_support.memory_id = old_support.memory_id
                               AND new_support.source_id = old_support.source_id
                               AND new_support.doc_id = ?
                         )""",
                    (old_doc_id, source_id, new_doc_id),
                )
                await self.db.execute(
                    "UPDATE memory_sources SET doc_id = ? WHERE doc_id = ? AND source_id = ?",
                    (new_doc_id, old_doc_id, source_id),
                )
                await self._refresh_metadata_fts_for_doc_unlocked(new_doc_id)
                await self._assert_source_activity_fence_unlocked(
                    source_id,
                    source_activity,
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def release_removed_unit_memory_support(
        self,
        *,
        source_id: str,
        source_unit_id: str,
        doc_id: str,
        source_activity: SourceActivityLease | None = None,
    ) -> tuple[str, ...]:
        """Release the Memory support of a Source Unit its Source no longer holds, without a Memory module.

        A sync with no derivation consumer calls this for a removed Unit before
        it deletes the Unit's Document, as Source removal does for a whole
        Source (ADR 0062 §3): the Unit's active Support assertions end, this
        Source's provenance rows naming the Document go, and each Memory left
        without active Support is retired as ``source_deleted``. Returns the
        retired Memory ids, in order. With no Memory row naming the Unit or
        the Document it changes nothing.
        """

        async with self._write_lock:
            try:
                await self._assert_source_activity_fence_unlocked(source_id, source_activity)
                assertion_rows = await self.db.execute_fetchall(
                    """SELECT assertion.id, assertion.memory_id
                         FROM memory_unit_support_assertions assertion
                         JOIN evidence_units unit ON unit.id = assertion.evidence_unit_id
                        WHERE assertion.source_id = ? AND assertion.active = 1
                          AND unit.source_lineage_id = ?""",
                    (source_id, source_unit_id),
                )
                provenance_rows = await self.db.execute_fetchall(
                    "SELECT DISTINCT memory_id FROM memory_sources WHERE source_id = ? AND doc_id = ?",
                    (source_id, doc_id),
                )
                affected_memory_ids = tuple(
                    sorted(
                        {str(row["memory_id"]) for row in assertion_rows}
                        | {str(row["memory_id"]) for row in provenance_rows}
                    )
                )
                if not affected_memory_ids:
                    # The fence check may have opened a write transaction; close it.
                    await self.db.rollback()
                    return ()
                now = _now_iso()
                for row in assertion_rows:
                    await self.db.execute(
                        "UPDATE memory_unit_support_assertions SET active = 0, removed_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                await self.db.execute(
                    "DELETE FROM memory_sources WHERE source_id = ? AND doc_id = ?",
                    (source_id, doc_id),
                )
                retired_ids: list[str] = []
                for memory_id in affected_memory_ids:
                    await self._refresh_memory_metadata_fts_unlocked(memory_id, doc_id)
                    await self.db.execute(
                        """UPDATE memories
                              SET corroboration_count = (
                                  SELECT COUNT(*) FROM memory_sources WHERE memory_id = memories.id
                              ), updated_at = ?
                            WHERE id = ?""",
                        (now, memory_id),
                    )
                    async with self.db.execute(
                        "SELECT 1 FROM memory_unit_support_assertions WHERE memory_id = ? AND active = 1 LIMIT 1",
                        (memory_id,),
                    ) as cursor:
                        has_support = await cursor.fetchone() is not None
                    if not has_support:
                        retired = await self.db.execute(
                            """UPDATE memories
                                  SET status = 'retired', retirement_reason = 'source_deleted',
                                      retired_at = ?, valid_until = ?, updated_at = ?
                                WHERE id = ? AND status = 'active'""",
                            (now, _today_iso(), now, memory_id),
                        )
                        if retired.rowcount:
                            retired_ids.append(memory_id)
                            await self._stale_pending_reviews_unlocked((memory_id,), now=now)
                    await self._rebuild_memory_fts_unlocked(
                        memory_id,
                        search_visible_statuses=set(allowed_search_statuses()),
                    )
                for memory_id in retired_ids:
                    await self.db.execute(
                        """INSERT INTO source_deletion_vector_outbox (
                               id, source_id, memory_id, status, created_at, updated_at
                           ) VALUES (?, ?, ?, 'pending', ?, ?)""",
                        (f"source-delete-vector-{uuid.uuid4().hex}", source_id, memory_id, now, now),
                    )
                await self._assert_source_activity_fence_unlocked(source_id, source_activity)
                await self.db.commit()
                return tuple(retired_ids)
            except Exception:
                await self.db.rollback()
                raise

    async def _unit_references_unlocked(
        self,
        evidence_unit_id: str,
    ) -> tuple[EvidenceReference, ...]:
        rows = await self.db.execute_fetchall(
            """SELECT * FROM evidence_references
               WHERE evidence_unit_id = ? AND role IN ('primary', 'required')
               ORDER BY role, observation_revision_id, range_start, range_end, id""",
            (evidence_unit_id,),
        )
        return tuple(
            EvidenceReference(
                id=str(row["id"]),
                evidence_unit_id=evidence_unit_id,
                role=EvidenceRole(str(row["role"])),
                kind=EvidencePartKind(str(row["part_kind"])),
                anchor=SourceAnchor(
                    kind=AnchorKind(str(row["anchor_kind"])),
                    observation_id=str(row["observation_id"]),
                    observation_revision_id=str(row["observation_revision_id"]),
                    fragment_id=(
                        str(row["fragment_id"])
                        if row["fragment_id"] is not None
                        else None
                    ),
                    range_start=(
                        int(row["range_start"])
                        if row["range_start"] is not None
                        else None
                    ),
                    range_end=(
                        int(row["range_end"])
                        if row["range_end"] is not None
                        else None
                    ),
                ),
                text_view=TextEvidenceView.from_payload(json.loads(row["text_view_json"]) if row["text_view_json"] else None),
                display_text=row["display_text"],
                raw_content_sha256=str(row["raw_content_sha256"]),
                presentation_sha256=str(row["presentation_sha256"]),
                excerpt=(str(row["excerpt"]) if row["excerpt"] is not None else None),
                artifact_metadata=(
                    json.loads(row["artifact_metadata_json"] or "{}")
                ),
            )
            for row in rows
        )

    async def _insert_memory_unit_support_unlocked(
        self,
        assertion: MemoryUnitSupportAssertion,
    ) -> None:
        async with self.db.execute(
            """SELECT source_id, source_lineage_id, doc_revision_id,
                      access_context_hash, part_set_digest
                 FROM evidence_units WHERE id = ?""",
            (assertion.evidence_unit_id,),
        ) as cursor:
            unit = await cursor.fetchone()
        if unit is None:
            raise ValueError("v2 Support references an unknown Evidence Unit")
        if unit["source_id"] != assertion.source_id:
            raise ValueError("v2 Support Evidence belongs to another Source")
        if unit["access_context_hash"] != assertion.access_context_hash:
            raise ValueError("v2 Support access context does not match Evidence Unit")
        expected_id = memory_unit_support_assertion_id(
            memory_id=assertion.memory_id,
            evidence_unit_id=assertion.evidence_unit_id,
            source_id=assertion.source_id,
            access_context_hash=assertion.access_context_hash,
        )
        if assertion.id != expected_id:
            raise ValueError("v2 Support id is not deterministic")
        references = await self._unit_references_unlocked(assertion.evidence_unit_id)
        part_digest = evidence_part_set_digest(references)
        if unit["part_set_digest"] != part_digest:
            raise ValueError("v2 Support Evidence Unit part digest mismatch")
        revision_ids = {reference.anchor.observation_revision_id for reference in references}
        async with self.db.execute(
            """SELECT observation_revision_ids_json, source_unit_id
                 FROM source_unit_revisions WHERE id = ?""",
            (unit["doc_revision_id"],),
        ) as cursor:
            unit_revision = await cursor.fetchone()
        if not evidence_unit_revision_lineage_is_valid(
            evidence_unit_source_lineage_id=unit["source_lineage_id"],
            unit_revision_source_unit_id=(
                unit_revision["source_unit_id"] if unit_revision is not None else None
            ),
            unit_revision_observation_revision_ids=(
                tuple(
                    str(value)
                    for value in json.loads(
                        unit_revision["observation_revision_ids_json"]
                    )
                )
                if unit_revision is not None
                else ()
            ),
            reference_observation_revision_ids=tuple(sorted(revision_ids)),
        ):
            raise ValueError("v2 Support Unit revision lineage is invalid")
        await self.db.execute(
            """INSERT INTO memory_unit_support_assertions (
                   id, memory_id, evidence_unit_id, source_id,
                   access_context_hash, active, created_at, removed_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(memory_id, evidence_unit_id) DO UPDATE SET
                   source_id = excluded.source_id,
                   access_context_hash = excluded.access_context_hash,
                   active = excluded.active,
                   removed_at = excluded.removed_at""",
            (
                assertion.id,
                assertion.memory_id,
                assertion.evidence_unit_id,
                assertion.source_id,
                assertion.access_context_hash,
                int(assertion.active),
                assertion.created_at or _now_iso(),
                assertion.removed_at,
            ),
        )

    async def upsert_memory_unit_support_assertion(
        self,
        assertion: MemoryUnitSupportAssertion,
        *,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        async with self._write_lock:
            try:
                await self._assert_source_activity_fence_unlocked(
                    assertion.source_id,
                    source_activity,
                )
                await self._insert_memory_unit_support_unlocked(assertion)
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def record_evidence_references(
        self,
        evidence_unit_id: str,
        references: Sequence[EvidenceReference],
        *,
        source_activity: SourceActivityLease | None = None,
    ) -> tuple[EvidenceReference, ...]:
        revision_ids = {item.anchor.observation_revision_id for item in references}
        if revision_ids:
            placeholders = ", ".join("?" for _ in revision_ids)
            async with self.db.execute(
                f"SELECT id FROM source_observation_revisions WHERE id IN ({placeholders})",
                tuple(revision_ids),
            ) as cursor:
                available = {row["id"] async for row in cursor}
        else:
            available = set()
        validated = validate_evidence_references(tuple(references), available_revision_ids=available)
        persisted = tuple(
            EvidenceReference(
                id=item.id or evidence_reference_id_for(evidence_unit_id, item),
                evidence_unit_id=(
                    None if item.role is EvidenceRole.CONTEXT else evidence_unit_id
                ),
                role=item.role,
                anchor=item.anchor,
                kind=item.kind,
                raw_content_sha256=item.raw_content_sha256,
                presentation_sha256=item.presentation_sha256,
                excerpt=item.excerpt,
                artifact_metadata=dict(item.artifact_metadata),
                text_view=item.text_view,
                display_text=item.display_text,
            )
            for item in validated
        )
        async with self._write_lock:
            try:
                async with self.db.execute(
                    "SELECT source_id FROM evidence_units WHERE id = ?",
                    (evidence_unit_id,),
                ) as cursor:
                    evidence_unit = await cursor.fetchone()
                if evidence_unit is None:
                    raise ValueError("evidence reference requires a persisted Evidence Unit")
                source_id = str(evidence_unit["source_id"])
                await self._assert_source_activity_fence_unlocked(
                    source_id,
                    source_activity,
                )
                for item in persisted:
                    anchor = item.anchor
                    await self.db.execute(
                        """INSERT OR IGNORE INTO evidence_references (
                            id, evidence_unit_id, role, part_kind, anchor_kind,
                            observation_id, observation_revision_id, fragment_id,
                            range_start, range_end, raw_content_sha256,
                            presentation_sha256, excerpt, artifact_metadata_json,
                            created_at, text_view_json, display_text
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            item.id,
                            item.evidence_unit_id,
                            item.role.value,
                            item.kind.value if item.kind is not None else None,
                            anchor.kind.value,
                            anchor.observation_id,
                            anchor.observation_revision_id,
                            anchor.fragment_id,
                            anchor.range_start,
                            anchor.range_end,
                            item.raw_content_sha256,
                            item.presentation_sha256,
                            item.excerpt,
                            json.dumps(
                                dict(item.artifact_metadata),
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                            _now_iso(),
                            json.dumps(item.text_view.payload(), sort_keys=True, separators=(",", ":")) if item.text_view else None,
                            item.display_text,
                        ),
                    )
                    if item.role is EvidenceRole.CONTEXT:
                        now = _now_iso()
                        await self.db.execute(
                            """INSERT INTO evidence_context_associations (
                                   id, evidence_unit_id, evidence_reference_id,
                                   active, created_at, updated_at, removed_at
                               ) VALUES (?, ?, ?, 1, ?, ?, NULL)
                               ON CONFLICT(evidence_unit_id, evidence_reference_id)
                               DO UPDATE SET active = 1,
                                             updated_at = excluded.updated_at,
                                             removed_at = NULL""",
                            (
                                evidence_context_association_id(
                                    evidence_unit_id,
                                    str(item.id),
                                ),
                                evidence_unit_id,
                                item.id,
                                now,
                                now,
                            ),
                        )
                await self._assert_source_activity_fence_unlocked(
                    source_id,
                    source_activity,
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return persisted

    async def get_memory_support_set_hash(self, memory_id: str) -> str:
        return await self._memory_unit_support_set_hash_unlocked(memory_id)

    async def get_active_memory_support_unit_ids(self, memory_id: str) -> tuple[str, ...]:
        rows = await self.db.execute_fetchall(
            """SELECT evidence_unit_id
               FROM memory_unit_support_assertions
               WHERE memory_id = ? AND active = 1
               ORDER BY evidence_unit_id""",
            (memory_id,),
        )
        return tuple(str(row["evidence_unit_id"]) for row in rows)

    async def get_active_memory_support_states(
        self,
        memory_ids: Sequence[str],
    ) -> Mapping[str, ActiveMemorySupportState]:
        ids = tuple(dict.fromkeys(str(memory_id) for memory_id in memory_ids if memory_id))
        if not ids:
            return {}
        support_rows: list[ActiveMemoryUnitSupportRow] = []
        for offset in range(0, len(ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self.db.execute_fetchall(
                f"""SELECT msa.memory_id, msa.id AS support_id,
                           msa.evidence_unit_id, msa.source_id,
                           msa.access_context_hash, eu.part_set_digest,
                           EXISTS (
                               SELECT 1 FROM evidence_references primary_er
                               WHERE primary_er.evidence_unit_id = msa.evidence_unit_id
                                 AND primary_er.role = 'primary'
                           ) AND NOT EXISTS (
                               SELECT 1 FROM evidence_references er
                               JOIN source_observations so ON so.id = er.observation_id
                               WHERE er.evidence_unit_id = msa.evidence_unit_id
                                 AND er.role IN ('primary', 'required')
                                 AND er.observation_revision_id != so.current_revision_id
                           ) AS is_current
                    FROM memory_unit_support_assertions msa
                    JOIN evidence_units eu ON eu.id = msa.evidence_unit_id
                    WHERE msa.active = 1
                      AND msa.memory_id IN ({placeholders})""",
                chunk,
            )
            support_rows.extend(
                ActiveMemoryUnitSupportRow(
                    memory_id=str(row["memory_id"]),
                    support_id=str(row["support_id"]),
                    evidence_unit_id=str(row["evidence_unit_id"]),
                    source_id=str(row["source_id"]),
                    access_context_hash=str(row["access_context_hash"]),
                    part_set_digest=str(row["part_set_digest"]),
                    is_current=bool(row["is_current"]),
                )
                for row in rows
            )
        return build_active_memory_unit_support_states(ids, support_rows)

    async def get_active_memory_support_evidence_many(
        self,
        memory_ids: Sequence[str],
        *,
        source_id: str | None = None,
    ) -> Mapping[str, tuple[ActiveSupportEvidence, ...]]:
        """Return active Support Evidence for each requested Memory in bounded chunks."""

        ids = tuple(dict.fromkeys(str(memory_id) for memory_id in memory_ids if memory_id))
        grouped: dict[str, list[ActiveSupportEvidence]] = {
            memory_id: [] for memory_id in ids
        }
        chunk_size = max(
            1,
            STORAGE_BIND_CHUNK_SIZE - (1 if source_id is not None else 0),
        )
        for offset in range(0, len(ids), chunk_size):
            chunk = ids[offset : offset + chunk_size]
            placeholders = ", ".join("?" for _ in chunk)
            params: list[object] = list(chunk)
            source_clause = ""
            if source_id is not None:
                source_clause = " AND msa.source_id = ?"
                params.append(source_id)
            rows = await self.db.execute_fetchall(
                f"""SELECT msa.memory_id, msa.source_id, msa.evidence_unit_id,
                           msa.validation_plan_id, lp.target_unit_revision_id AS validation_unit_revision_id,
                           er.id AS reference_id, er.role, er.anchor_kind,
                           er.observation_id, er.observation_revision_id,
                           er.fragment_id, er.range_start, er.range_end,
                           er.raw_content_sha256, er.presentation_sha256,
                           er.excerpt, er.text_view_json, er.display_text
                    FROM memory_unit_support_assertions msa
                    JOIN evidence_units eu ON eu.id = msa.evidence_unit_id
                    LEFT JOIN lifecycle_plans lp ON lp.id = msa.validation_plan_id
                     AND lp.status = 'applied' AND lp.source_id = msa.source_id
                     AND lp.source_unit_id = eu.source_lineage_id
                    JOIN evidence_references er
                      ON er.evidence_unit_id = msa.evidence_unit_id
                     AND er.role IN ('primary', 'required')
                    WHERE msa.memory_id IN ({placeholders}) AND msa.active = 1"""
                + source_clause
                + " ORDER BY msa.memory_id, msa.source_id, msa.evidence_unit_id, er.role, er.id",
                tuple(params),
            )
            for row in rows:
                memory_id = str(row["memory_id"])
                grouped[memory_id].append(
                    ActiveSupportEvidence(
                        memory_id=memory_id,
                        validation_plan_id=row["validation_plan_id"],
                        validation_unit_revision_id=row["validation_unit_revision_id"],
                        source_id=str(row["source_id"]),
                        reference_id=str(row["reference_id"]),
                        evidence_unit_id=str(row["evidence_unit_id"]),
                        role=EvidenceRole(str(row["role"])),
                        anchor=SourceAnchor(
                            kind=AnchorKind(str(row["anchor_kind"])),
                            observation_id=str(row["observation_id"]),
                            observation_revision_id=str(row["observation_revision_id"]),
                            fragment_id=(
                                str(row["fragment_id"])
                                if row["fragment_id"] is not None
                                else None
                            ),
                            range_start=(
                                int(row["range_start"])
                                if row["range_start"] is not None
                                else None
                            ),
                            range_end=(
                                int(row["range_end"])
                                if row["range_end"] is not None
                                else None
                            ),
                        ),
                        excerpt=(
                            str(row["excerpt"])
                            if row["excerpt"] is not None
                            else None
                        ),
                        text_view=TextEvidenceView.from_payload(json.loads(row["text_view_json"]) if row["text_view_json"] else None),
                        display_text=row["display_text"],
                        raw_content_sha256=(
                            str(row["raw_content_sha256"])
                            if row["raw_content_sha256"] is not None
                            else None
                        ),
                        presentation_sha256=(
                            str(row["presentation_sha256"])
                            if row["presentation_sha256"] is not None
                            else None
                        ),
                    )
                )
        return {memory_id: tuple(grouped[memory_id]) for memory_id in ids}

    async def get_evidence_references(self, reference_ids: Collection[str]) -> Mapping[str, EvidenceReference]:
        """The stored Evidence references among these ids, keyed by id, each column as stored."""

        ids = sorted(set(reference_ids))
        references: dict[str, EvidenceReference] = {}
        for offset in range(0, len(ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            rows = await self.db.execute_fetchall(
                f"SELECT * FROM evidence_references WHERE id IN ({', '.join('?' for _ in chunk)})",
                tuple(chunk),
            )
            for row in rows:
                references[str(row["id"])] = EvidenceReference(
                    id=str(row["id"]),
                    evidence_unit_id=row["evidence_unit_id"],
                    role=EvidenceRole(str(row["role"])),
                    kind=EvidencePartKind(str(row["part_kind"])) if row["part_kind"] is not None else None,
                    anchor=SourceAnchor(
                        kind=AnchorKind(str(row["anchor_kind"])),
                        observation_id=str(row["observation_id"]),
                        observation_revision_id=str(row["observation_revision_id"]),
                        fragment_id=row["fragment_id"],
                        range_start=int(row["range_start"]) if row["range_start"] is not None else None,
                        range_end=int(row["range_end"]) if row["range_end"] is not None else None,
                    ),
                    raw_content_sha256=row["raw_content_sha256"],
                    presentation_sha256=row["presentation_sha256"],
                    excerpt=row["excerpt"],
                    artifact_metadata=json.loads(row["artifact_metadata_json"] or "{}"),
                    text_view=TextEvidenceView.from_payload(
                        json.loads(row["text_view_json"]) if row["text_view_json"] else None
                    ),
                    display_text=row["display_text"],
                )
        return references

    async def get_active_memory_support_observation_ids_many(
        self,
        memory_ids: Sequence[str],
        *,
        source_id: str,
    ) -> Mapping[str, tuple[str, ...]]:
        """Return Observations named by active support-granting references."""

        ids = tuple(dict.fromkeys(str(memory_id) for memory_id in memory_ids if memory_id))
        grouped: dict[str, set[str]] = {memory_id: set() for memory_id in ids}
        for offset in range(0, len(ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ids[offset : offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self.db.execute_fetchall(
                f"""SELECT DISTINCT msa.memory_id, er.observation_id
                    FROM memory_unit_support_assertions msa
                    JOIN evidence_references er
                      ON er.evidence_unit_id = msa.evidence_unit_id
                     AND er.role IN ('primary', 'required')
                    WHERE msa.memory_id IN ({placeholders})
                      AND msa.active = 1 AND msa.source_id = ?
                    ORDER BY msa.memory_id, er.observation_id""",
                (*chunk, source_id),
            )
            for row in rows:
                grouped[str(row["memory_id"])].add(str(row["observation_id"]))
        return {memory_id: tuple(sorted(grouped[memory_id])) for memory_id in ids}

    async def get_source_unit_support_unit_ids(
        self,
        source_unit_id: str,
    ) -> Mapping[str, tuple[str, ...]]:
        rows = await self.db.execute_fetchall(
            """SELECT msa.memory_id, msa.evidence_unit_id
               FROM memory_unit_support_assertions msa
               JOIN evidence_units eu ON eu.id = msa.evidence_unit_id
               WHERE eu.source_lineage_id = ? AND msa.active = 1
               ORDER BY msa.memory_id, msa.evidence_unit_id""",
            (source_unit_id,),
        )
        values: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            values[str(row["memory_id"])].append(str(row["evidence_unit_id"]))
        return {memory_id: tuple(unit_ids) for memory_id, unit_ids in values.items()}

    async def _memory_unit_support_set_hash_unlocked(
        self,
        memory_id: str,
    ) -> str:
        states = await self.get_active_memory_support_states((memory_id,))
        return states[memory_id].support_set_hash


    async def get_origin_source_pairs(
        self, memory_ids: list[str]
    ) -> dict[str, list[tuple[str, str | None, str | None]]]:
        """Return each memory's (source_type, support_kind, client) triples, ordered
        oldest-first by (added_at, doc_id), for a batch of memories in one query.
        The client value comes from documents.client for agent-submitted sources.
        Memories with no sources are absent from the result."""
        if not memory_ids:
            return {}
        placeholders = ",".join("?" for _ in memory_ids)
        grouped: dict[str, list[tuple[str, str | None, str | None]]] = {}
        async with self.db.execute(
            f"""SELECT ms.memory_id, ms.source_type, ms.support_kind, d.client
                FROM memory_sources ms
                LEFT JOIN documents d ON d.doc_id = ms.doc_id
                WHERE ms.memory_id IN ({placeholders})
                ORDER BY ms.added_at ASC, ms.doc_id ASC, ms.source_id ASC""",
            memory_ids,
        ) as cursor:
            async for row in cursor:
                d = dict(row)
                grouped.setdefault(d["memory_id"], []).append(
                    (d["source_type"], d.get("support_kind"), d.get("client"))
                )
        return grouped

    async def refresh_memory_support_state(
        self,
        memory_id: str,
        *,
        retire_reason: str = "source_deleted",
    ) -> bool:
        """Recompute source counts and retire memories with no valid source support."""
        async with self._write_transaction():
            retired = await self._refresh_memory_support_state_unlocked(
                memory_id,
                retire_reason=retire_reason,
            )
            await self.db.commit()
            return retired

    async def _refresh_memory_support_state_unlocked(
        self,
        memory_id: str,
        *,
        retire_reason: str,
    ) -> bool:
        async with self.db.execute(
            """SELECT
                   (SELECT COUNT(*)
                      FROM memory_sources ms
                      JOIN documents d ON ms.doc_id = d.doc_id
                     WHERE ms.memory_id = ?) AS total_count,
                   (SELECT COUNT(*)
                      FROM memory_unit_support_assertions msa
                     WHERE msa.memory_id = ? AND msa.active = 1) AS active_support_count,
                   (SELECT COUNT(*)
                      FROM memory_unit_support_assertions msa
                      LEFT JOIN evidence_units eu
                        ON eu.id = msa.evidence_unit_id
                     WHERE msa.memory_id = ? AND msa.active = 1
                       AND (
                           eu.id IS NULL OR eu.doc_id IS NULL OR NOT EXISTS (
                               SELECT 1 FROM memory_sources ms
                                WHERE ms.memory_id = msa.memory_id
                                  AND ms.source_id = msa.source_id
                                  AND ms.doc_id = eu.doc_id
                           )
                       )) AS missing_projection_count""",
            (memory_id, memory_id, memory_id),
        ) as cursor:
            row = await cursor.fetchone()

        total_count = int(row["total_count"] or 0) if row else 0
        active_support_count = int(row["active_support_count"] or 0) if row else 0
        missing_projection_count = int(row["missing_projection_count"] or 0) if row else 0
        if missing_projection_count:
            raise ValueError("active support lacks source provenance")
        now = _now_iso()
        retired = total_count == 0 and active_support_count == 0
        if retired:
            await self.db.execute(
                """UPDATE memories SET
                    status = 'retired', retirement_reason = ?,
                    retired_at = COALESCE(retired_at, ?),
                    corroboration_count = ?, updated_at = ?
                   WHERE id = ?""",
                (retire_reason, now, total_count, now, memory_id),
            )
            await self._stale_pending_reviews_unlocked(
                (memory_id,),
                now=now,
            )
        else:
            await self.db.execute(
                """UPDATE memories SET
                    corroboration_count = ?, updated_at = ?
                   WHERE id = ?""",
                (total_count, now, memory_id),
            )
        await self._rebuild_memory_fts_unlocked(
            memory_id,
            search_visible_statuses=set(allowed_search_statuses()),
        )
        return retired

