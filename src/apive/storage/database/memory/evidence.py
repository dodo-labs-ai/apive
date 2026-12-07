"""Evidence Units, Evidence projections of Memories and relation runs."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Mapping, Sequence

from apive.source_structure.evidence_role import EvidenceRole
from apive.source_structure.text_view import TextEvidenceView
from apive.sources.artifacts import (
    SOURCE_ARTIFACT_OBSERVATION_TYPE,
)
from apive.sources.project_binding import normalize_project_key
from apive.sources.projection import (
    AnchorKind,
    SourceAnchor,
    SourceObservationRevision,
)
from apive.storage.memory_records.evidence import (
    AuthorityCase,
    CandidateBucket,
    EvidenceContentProvenance,
    EvidencePartKind,
    EvidenceRelationRecord,
    EvidenceUnit,
    MemoryEvidenceItemProjection,
    MemoryEvidenceUnitProjection,
    RelationCandidateRecord,
    RelationDirection,
    RelationOutcomeBundle,
    RelationType,
    evidence_items_part_set_digest,
    evidence_relation_retry_identity,
    relation_bundle_snapshot_audit,
    relation_candidate_retry_identity,
    validate_persisted_evidence_relation,
)
from apive.storage.memory_records.memory_relation import (
    newest_evidence_unit_id,
    source_evidence_time,
)
from apive.storage.revision_rows import evidence_profile_from_row


from apive.storage.database.memory.rows import (
    _assert_relation_run_retry_matches,
    _relation_result_memory_id,
    _with_relation_snapshot_audit,
)
from apive.storage.database.rows import (
    _now_iso,
)

logger = logging.getLogger(__name__)



class MemoryEvidenceMixin:
    """The ``Database`` methods of: evidence Units, Evidence projections of Memories and relation runs."""

    async def get_memory_evidence_units(
        self,
        memory_id: str,
        *, include_historical: bool = False,
        context_reference_id: str | None = None,
    ) -> tuple[MemoryEvidenceUnitProjection, ...]:
        """Return one hash-verified grouped Evidence projection for get_memory."""

        active_clause = "" if include_historical else " AND msa.active = 1"
        support_rows = await self.db.execute_fetchall(
            f"""SELECT msa.id AS support_id, msa.evidence_unit_id, msa.active AS support_active,
                      eu.source_id, eu.source_type, eu.source_lineage_id,
                      eu.doc_revision_id, eu.doc_id, eu.visibility, eu.owner_user_id, eu.part_set_digest
                 FROM memory_unit_support_assertions msa
                 JOIN evidence_units eu ON eu.id = msa.evidence_unit_id
                WHERE msa.memory_id = ?{active_clause}
                ORDER BY msa.evidence_unit_id, msa.id""",
            (memory_id,),
        )
        grouped_headers: dict[str, dict[str, object]] = {}
        for row in support_rows:
            unit_id = str(row["evidence_unit_id"])
            header = grouped_headers.setdefault(
                unit_id,
                {
                    "support_ids": [],
                    "support_active": False,
                    "visibility": str(row["visibility"]),
                    "owner_user_id": row["owner_user_id"],
                    "part_set_digest": row["part_set_digest"],
                    "source_id": str(row["source_id"]),
                    "source_type": str(row["source_type"]),
                    "source_unit_id": str(row["source_lineage_id"] or ""),
                    "source_unit_revision_id": (
                        str(row["doc_revision_id"])
                        if row["doc_revision_id"] is not None
                        else None
                    ),
                    "doc_id": (
                        str(row["doc_id"])
                        if row["doc_id"] is not None
                        else None
                    ),
                },
            )
            support_ids = header["support_ids"]
            assert isinstance(support_ids, list)
            support_ids.append(str(row["support_id"]))
            header["support_active"] = header["support_active"] or bool(row["support_active"])

        projected: list[MemoryEvidenceUnitProjection] = []
        text_indexes = {}
        for unit_id, header in sorted(grouped_headers.items()):
            supporting_rows = await self.db.execute_fetchall(
                """SELECT er.*, eu.excerpt AS unit_excerpt,
                          so.observation_type, so.current_revision_id,
                          so.source_id AS observation_source_id,
                          so.source_unit_id AS observation_source_unit_id,
                          sor.content, sor.metadata_json, sor.profile_name, sor.profile_version,
                          sor.coordinate_space, sor.representation_schema_name, sor.representation_schema_version
                     FROM evidence_references er
                     JOIN evidence_units eu ON eu.id = er.evidence_unit_id
                     JOIN source_observations so ON so.id = er.observation_id
                     JOIN source_observation_revisions sor
                       ON sor.id = er.observation_revision_id
                    WHERE er.evidence_unit_id = ?
                      AND er.role IN ('primary', 'required')
                    ORDER BY er.role, er.observation_revision_id,
                             er.range_start, er.range_end, er.id""",
                (unit_id,),
            )
            # A retained association proves one requested Context reference,
            # never a complete historical Context snapshot.
            context_clause = (" AND association.evidence_reference_id = ?"
                              if context_reference_id is not None else " AND association.active = 1")
            context_params = (unit_id, context_reference_id) if context_reference_id is not None else (unit_id,)
            context_rows = () if include_historical and context_reference_id is None else await self.db.execute_fetchall(
                f"""SELECT er.*, NULL AS unit_excerpt,
                          so.observation_type, so.current_revision_id,
                          so.source_id AS observation_source_id,
                          so.source_unit_id AS observation_source_unit_id,
                          sor.content, sor.metadata_json, sor.profile_name, sor.profile_version,
                          sor.coordinate_space, sor.representation_schema_name, sor.representation_schema_version
                     FROM evidence_context_associations association
                     JOIN evidence_references er
                       ON er.id = association.evidence_reference_id
                     JOIN source_observations so ON so.id = er.observation_id
                     JOIN source_observation_revisions sor
                       ON sor.id = er.observation_revision_id
                    WHERE association.evidence_unit_id = ?
                      {context_clause}
                      AND er.role = 'context'
                    ORDER BY er.observation_revision_id,
                             er.range_start, er.range_end, er.id""",
                context_params,
            )
            supporting_items: list[MemoryEvidenceItemProjection] = []
            invalid_support = False
            for row in supporting_rows:
                if (
                    row["observation_source_id"] != header["source_id"]
                    or row["observation_source_unit_id"]
                    != header["source_unit_id"]
                ):
                    invalid_support = True
                    break
                try:
                    supporting_items.append(
                        self._project_memory_evidence_item(row, text_indexes=text_indexes)
                    )
                except ValueError as error:
                    if row["text_view_json"]:
                        raise ValueError("Pinned text Evidence integrity verification failed") from error
                    invalid_support = True
                    break
            if invalid_support or not supporting_items or sum(
                item.role is EvidenceRole.PRIMARY for item in supporting_items
            ) != 1:
                continue
            try:
                if evidence_items_part_set_digest(tuple(supporting_items)) != header["part_set_digest"]:
                    if any(item.text_view for item in supporting_items):
                        raise ValueError("Pinned text Evidence part-set integrity failed")
                    continue
            except ValueError:
                if any(item.text_view for item in supporting_items):
                    raise
                continue
            context_items: list[MemoryEvidenceItemProjection] = []
            for row in context_rows:
                if (
                    row["observation_source_id"] != header["source_id"]
                    or row["observation_source_unit_id"]
                    != header["source_unit_id"]
                ):
                    continue
                try:
                    context_items.append(self._project_memory_evidence_item(row, text_indexes=text_indexes))
                except ValueError as error:
                    if row["text_view_json"]:
                        raise ValueError("Pinned text Evidence integrity verification failed") from error
                    continue
            items = tuple(
                sorted(
                    (*supporting_items, *context_items),
                    key=lambda item: (
                        {
                            EvidenceRole.PRIMARY: 0,
                            EvidenceRole.REQUIRED: 1,
                            EvidenceRole.CONTEXT: 2,
                        }[item.role],
                        item.anchor.observation_revision_id,
                        -1
                        if item.anchor.range_start is None
                        else item.anchor.range_start,
                        -1
                        if item.anchor.range_end is None
                        else item.anchor.range_end,
                        item.reference_id,
                    ),
                )
            )
            support_ids = header["support_ids"]
            assert isinstance(support_ids, list)
            projected.append(
                MemoryEvidenceUnitProjection(
                    evidence_unit_id=unit_id,
                    support_ids=tuple(sorted(set(support_ids))),
                    source_id=str(header["source_id"]),
                    source_type=str(header["source_type"]),
                    source_unit_id=str(header["source_unit_id"]),
                    source_unit_revision_id=header["source_unit_revision_id"],
                    doc_id=header["doc_id"],
                    current=bool(header["support_active"]) and all(
                        item.current
                        for item in items
                        if item.grants_support
                    ),
                    items=items,
                    visibility=str(header["visibility"]),
                    owner_user_id=header["owner_user_id"],
                )
            )
        return tuple(projected)

    @staticmethod
    def _project_memory_evidence_item(row, *, text_indexes=None) -> MemoryEvidenceItemProjection:
        role = EvidenceRole(str(row["role"]))
        anchor = SourceAnchor(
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
        )
        metadata = json.loads(row["metadata_json"] or "{}")
        artifact = (
            metadata.get("source_artifact")
            if isinstance(metadata, Mapping)
            else None
        )
        is_artifact = (
            row["part_kind"] == EvidencePartKind.ARTIFACT.value
            or row["profile_name"] == "binary-artifact"
            or row["observation_type"] == SOURCE_ARTIFACT_OBSERVATION_TYPE
        )
        current = row["current_revision_id"] == row["observation_revision_id"]
        if is_artifact:
            if not isinstance(artifact, Mapping):
                raise ValueError("Artifact Evidence lacks authoritative metadata")
            raw_digest = str(artifact.get("sha256") or "").lower()
            if len(raw_digest) != 64 or any(
                character not in "0123456789abcdef"
                for character in raw_digest
            ):
                raise ValueError("Artifact Evidence digest is invalid")
            if row["raw_content_sha256"] not in {None, raw_digest}:
                raise ValueError("Artifact Evidence digest mismatch")
            presentation_digest = str(
                row["presentation_sha256"]
                or hashlib.sha256(b"").hexdigest()
            )
            return MemoryEvidenceItemProjection(
                reference_id=str(row["id"]),
                role=role,
                kind=EvidencePartKind.ARTIFACT,
                anchor=anchor,
                excerpt=None,
                display_text=row["display_text"],
                raw_content_sha256=raw_digest,
                presentation_sha256=presentation_digest,
                current=current,
                artifact_metadata=dict(artifact),
            )
        content = str(row["content"])
        if anchor.kind is AnchorKind.WHOLE_OBSERVATION:
            raw = content
        elif anchor.kind is AnchorKind.REVISION_RANGE:
            assert anchor.range_start is not None and anchor.range_end is not None
            if anchor.range_end > len(content):
                raise ValueError("Evidence range exceeds immutable revision")
            raw = content[anchor.range_start : anchor.range_end]
        else:
            raise ValueError("stable Fragment Evidence cannot be reconstructed")
        raw_digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if row["raw_content_sha256"] not in {None, raw_digest}:
            raise ValueError("text Evidence raw digest mismatch")
        from apive.sources.representation import representation_contract_for_profile
        pinned_profile = evidence_profile_from_row(row)
        if row["excerpt"] is not None:
            excerpt = str(row["excerpt"])
        elif role is EvidenceRole.PRIMARY and row["unit_excerpt"] is not None:
            excerpt = str(row["unit_excerpt"])
        elif anchor.kind is AnchorKind.WHOLE_OBSERVATION:
            # A whole Observation stored without a presentation reads as its profile presents it.
            from apive.source_structure.evidence_fragments import observation_presentation

            excerpt = observation_presentation(SourceObservationRevision(
                id=anchor.observation_revision_id, observation_id=anchor.observation_id,
                semantic_hash="pinned-delivery", content=content,
                evidence_profile=pinned_profile)) or raw
        else:
            excerpt = raw
        presentation_digest = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
        if row["presentation_sha256"] not in {None, presentation_digest}:
            raise ValueError("text Evidence presentation digest mismatch")
        text_view = TextEvidenceView.from_payload(json.loads(row["text_view_json"]) if row["text_view_json"] else None)
        if text_view is not None:
            text_view.verify_origins(anchor, content)
        interpretation_available = text_view is None or (
            text_view.version == 1 and representation_contract_for_profile(pinned_profile) is not None)
        if text_view is not None and interpretation_available:
            from apive.source_structure.evidence_fragments import (
                build_revision_fragment_index,
                verify_text_evidence_view,
            )

            revision = SourceObservationRevision(
                id=anchor.observation_revision_id, observation_id=anchor.observation_id,
                semantic_hash="pinned-delivery", content=content,
                evidence_profile=pinned_profile)
            text_indexes = text_indexes if text_indexes is not None else {}
            if revision.id not in text_indexes:
                index = build_revision_fragment_index(revision)
                text_indexes[revision.id] = (index, {f.anchor: f for f in index.fragments})
            index, selections = text_indexes[revision.id]
            if anchor not in selections:
                raise ValueError("pinned text view selection is unavailable")
            verify_text_evidence_view(revision, index=index, selected_fragment=selections[anchor],
                anchor=anchor, raw_content_sha256=raw_digest,
                presentation_sha256=presentation_digest, excerpt=excerpt, text_view=text_view)
        return MemoryEvidenceItemProjection(
            reference_id=str(row["id"]),
            role=role,
            kind=EvidencePartKind.TEXT,
            anchor=anchor,
            text_view=text_view,
            interpretation_available=interpretation_available,
            display_text=row["display_text"],
            excerpt=excerpt,
            raw_content_sha256=raw_digest,
            presentation_sha256=presentation_digest,
            current=current,
        )

    async def get_evidence_unit(self, evidence_unit_id: str) -> EvidenceUnit | None:
        async with self.db.execute(
            "SELECT * FROM evidence_units WHERE id = ?",
            (evidence_unit_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return self._row_to_evidence_unit(row)

    @staticmethod
    def _row_to_evidence_unit(row) -> EvidenceUnit:
        return EvidenceUnit(
            id=row["id"],
            source_id=row["source_id"],
            doc_id=row["doc_id"],
            doc_revision_id=row["doc_revision_id"],
            source_type=row["source_type"],
            client=row["client"],
            repo_identifier=row["repo_identifier"],
            source_anchor=row["source_anchor"],
            source_lineage_id=row["source_lineage_id"],
            source_metadata=json.loads(row["source_metadata_json"] or "{}"),
            project_key=row["project_key"],
            visibility=row["visibility"],
            owner_user_id=row["owner_user_id"],
            observed_at=row["observed_at"],
            extractor_run_id=row["extractor_run_id"],
            access_context_hash=row["access_context_hash"],
            content=row["content"],
            excerpt=row["excerpt"],
            evidence_provenance=EvidenceContentProvenance(row["evidence_provenance"]),
            part_set_digest=row["part_set_digest"],
        )

    async def get_current_relation_evidence_unit(
        self,
        memory_id: str,
        *,
        source_id: str,
        source_unit_id: str,
    ) -> EvidenceUnit | None:
        """The Memory's current Evidence Unit in one Source Unit that relation discovery reads.

        A Memory can hold several active Supports in one Source Unit, so this
        is the Unit ``newest_evidence_unit_id`` chooses by its Primary
        Evidence's time.
        """
        rows = await self.db.execute_fetchall(
            """SELECT DISTINCT eu.id, primary_revision.observed_at
               FROM memory_unit_support_assertions msa
               JOIN evidence_units eu ON eu.id = msa.evidence_unit_id
               JOIN source_units su ON su.id = eu.source_lineage_id
               JOIN evidence_references primary_reference
                 ON primary_reference.evidence_unit_id = eu.id AND primary_reference.role = 'primary'
               JOIN source_observation_revisions primary_revision
                 ON primary_revision.id = primary_reference.observation_revision_id
              WHERE msa.memory_id = ? AND msa.source_id = ? AND msa.active = 1
                AND eu.source_id = ? AND eu.source_lineage_id = ?
                AND (
                    SELECT COUNT(*) FROM evidence_references primary_part
                    WHERE primary_part.evidence_unit_id = eu.id
                      AND primary_part.role = 'primary'
                ) = 1
                AND NOT EXISTS (
                    SELECT 1 FROM evidence_references er
                    JOIN source_observations so ON so.id = er.observation_id
                    WHERE er.evidence_unit_id = eu.id
                      AND er.role IN ('primary', 'required')
                      AND er.observation_revision_id != so.current_revision_id
                )""",
            (memory_id, source_id, source_id, source_unit_id),
        )
        chosen = newest_evidence_unit_id(
            {str(row["id"]): source_evidence_time(row["observed_at"]) for row in rows}
        )
        return await self.get_evidence_unit(chosen) if chosen is not None else None

    async def get_evidence_relations_by_memory(self, memory_id: str) -> list[EvidenceRelationRecord]:
        """Return current evidence-relation edges attached to one Memory."""
        rows: list[EvidenceRelationRecord] = []
        async with self.db.execute(
            "SELECT * FROM evidence_relations WHERE memory_id = ? ORDER BY evidence_unit_id",
            (memory_id,),
        ) as cursor:
            async for row in cursor:
                rows.append(
                    EvidenceRelationRecord(
                        evidence_unit_id=row["evidence_unit_id"],
                        memory_id=row["memory_id"],
                        relation_type=RelationType(row["relation_type"]),
                        direction=(
                            RelationDirection(row["relation_direction"])
                            if row["relation_direction"] is not None
                            else None
                        ),
                        authority_case=AuthorityCase(row["authority_case"]),
                        is_authoritative_support=bool(row["is_authoritative_support"]),
                        source_lineage_id=row["source_lineage_id"],
                        confidence=row["confidence"],
                        reason=row["reason"],
                        proposed_memory_content=row["proposed_memory_content"],
                        excerpt=row["excerpt"],
                        classifier_version=row["classifier_version"],
                        relation_run_id=row["relation_run_id"],
                        created_at=row["created_at"],
                    )
                )
        return rows

    async def _delete_evidence_graph_for_memory_unlocked(self, memory_id: str) -> None:
        """Remove evidence graph content that materialized one Memory."""
        async with self.db.execute(
            """SELECT DISTINCT evidence_unit_id
               FROM relation_runs
               WHERE result_memory_id = ?
                 AND lifecycle_action IN (
                     'attach_support', 'create_memory', 'create_revision',
                     'supersede_memory', 'retire_memory'
                 )""",
            (memory_id,),
        ) as cursor:
            unit_ids = [row[0] async for row in cursor]
        await self._delete_evidence_graph_for_unit_ids_unlocked(unit_ids)
        await self.db.execute("DELETE FROM evidence_relations WHERE memory_id = ?", (memory_id,))
        await self.db.execute("DELETE FROM relation_run_relations WHERE memory_id = ?", (memory_id,))
        await self.db.execute("DELETE FROM relation_candidates WHERE memory_id = ?", (memory_id,))

    async def _delete_evidence_graph_for_unit_ids_unlocked(self, unit_ids: Sequence[str]) -> None:
        """Delete units plus their relation-run and candidate audit graph."""
        unique_unit_ids = tuple(dict.fromkeys(unit_ids))
        if not unique_unit_ids:
            return
        placeholders = ", ".join("?" for _ in unique_unit_ids)
        context_rows = await self.db.execute_fetchall(
            f"""SELECT evidence_reference_id
                FROM evidence_context_associations
                WHERE evidence_unit_id IN ({placeholders})""",
            unique_unit_ids,
        )
        context_reference_ids = tuple(
            str(row["evidence_reference_id"]) for row in context_rows
        )
        await self.db.execute(
            f"DELETE FROM evidence_context_associations WHERE evidence_unit_id IN ({placeholders})",
            unique_unit_ids,
        )
        if context_reference_ids:
            context_placeholders = ", ".join("?" for _ in context_reference_ids)
            await self.db.execute(
                f"DELETE FROM evidence_references WHERE id IN ({context_placeholders})",
                context_reference_ids,
            )
        await self.db.execute(
            f"DELETE FROM relation_candidates WHERE evidence_unit_id IN ({placeholders})",
            unique_unit_ids,
        )
        await self.db.execute(
            f"DELETE FROM evidence_relations WHERE evidence_unit_id IN ({placeholders})",
            unique_unit_ids,
        )
        await self.db.execute(
            f"DELETE FROM relation_run_relations WHERE evidence_unit_id IN ({placeholders})",
            unique_unit_ids,
        )
        await self.db.execute(
            f"DELETE FROM relation_runs WHERE evidence_unit_id IN ({placeholders})",
            unique_unit_ids,
        )
        await self.db.execute(
            f"DELETE FROM evidence_units WHERE id IN ({placeholders})",
            unique_unit_ids,
        )

    async def restore_evidence_relation_snapshot(self, relation: EvidenceRelationRecord) -> None:
        """Restore one current evidence-relation edge during write rollback."""
        validate_persisted_evidence_relation(relation)
        async with self._write_lock:
            try:
                await self.db.execute(
                    """INSERT OR IGNORE INTO evidence_relations (
                        evidence_unit_id, memory_id, relation_type, relation_direction, authority_case,
                        is_authoritative_support, source_lineage_id, confidence,
                        reason, proposed_memory_content, excerpt, classifier_version,
                        relation_run_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        relation.evidence_unit_id,
                        relation.memory_id,
                        relation.relation_type.value,
                        relation.direction.value if relation.direction is not None else None,
                        relation.authority_case.value,
                        1 if relation.is_authoritative_support else 0,
                        relation.source_lineage_id,
                        relation.confidence,
                        relation.reason,
                        relation.proposed_memory_content,
                        relation.excerpt,
                        relation.classifier_version,
                        relation.relation_run_id,
                        relation.created_at or _now_iso(),
                    ),
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise

    async def _get_relation_candidates_unlocked(
        self,
        relation_run_id: str,
    ) -> list[RelationCandidateRecord]:
        rows: list[RelationCandidateRecord] = []
        async with self.db.execute(
            """SELECT * FROM relation_candidates
               WHERE relation_run_id = ?
               ORDER BY bucket_rank, candidate_rank, memory_id""",
            (relation_run_id,),
        ) as cursor:
            async for row in cursor:
                rows.append(
                    RelationCandidateRecord(
                        relation_run_id=row["relation_run_id"],
                        evidence_unit_id=row["evidence_unit_id"],
                        memory_id=row["memory_id"],
                        bucket=CandidateBucket(row["bucket"]),
                        bucket_rank=row["bucket_rank"],
                        candidate_rank=row["candidate_rank"],
                        score=row["score"],
                        is_mandatory=bool(row["is_mandatory"]),
                        bucket_complete=bool(row["bucket_complete"]),
                        was_checked=bool(row["was_checked"]),
                        reason=row["reason"],
                    )
                )
        return rows

    async def _get_relation_run_relations_unlocked(
        self,
        relation_run_id: str,
    ) -> list[EvidenceRelationRecord]:
        rows: list[EvidenceRelationRecord] = []
        async with self.db.execute(
            """SELECT * FROM relation_run_relations
               WHERE relation_run_id = ?
               ORDER BY memory_id, relation_type, relation_run_id""",
            (relation_run_id,),
        ) as cursor:
            async for row in cursor:
                rows.append(
                    EvidenceRelationRecord(
                        evidence_unit_id=row["evidence_unit_id"],
                        memory_id=row["memory_id"],
                        relation_type=RelationType(row["relation_type"]),
                        direction=(
                            RelationDirection(row["relation_direction"])
                            if row["relation_direction"] is not None
                            else None
                        ),
                        authority_case=AuthorityCase(row["authority_case"]),
                        is_authoritative_support=bool(row["is_authoritative_support"]),
                        source_lineage_id=row["source_lineage_id"],
                        confidence=row["confidence"],
                        reason=row["reason"],
                        proposed_memory_content=row["proposed_memory_content"],
                        excerpt=row["excerpt"],
                        classifier_version=row["classifier_version"],
                        relation_run_id=row["relation_run_id"],
                        created_at=row["created_at"],
                    )
                )
        return rows

    async def _record_relation_outcome_bundle_unlocked(self, bundle: RelationOutcomeBundle) -> None:
        """Record a Lifecycle relation run and replace its Evidence Unit's relation projection."""

        bundle = _with_relation_snapshot_audit(bundle)
        if await self._relation_run_recorded_unlocked(bundle):
            return
        await self._upsert_evidence_unit_unlocked(bundle.evidence_unit)
        await self._insert_relation_run_unlocked(bundle)
        unit = bundle.evidence_unit
        now = _now_iso()
        await self.db.execute("DELETE FROM evidence_relations WHERE evidence_unit_id = ?", (unit.id,))
        for relation in bundle.relations:
            validate_persisted_evidence_relation(relation)
            await self.db.execute(
                """INSERT INTO relation_run_relations (
                            relation_run_id, evidence_unit_id, memory_id, relation_type, relation_direction,
                            authority_case, is_authoritative_support, source_lineage_id,
                            confidence, reason, proposed_memory_content, excerpt,
                            classifier_version, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    relation.relation_run_id,
                    relation.evidence_unit_id,
                    relation.memory_id,
                    relation.relation_type.value,
                    relation.direction.value if relation.direction is not None else None,
                    relation.authority_case.value,
                    1 if relation.is_authoritative_support else 0,
                    relation.source_lineage_id,
                    relation.confidence,
                    relation.reason,
                    relation.proposed_memory_content,
                    relation.excerpt,
                    relation.classifier_version,
                    relation.created_at or now,
                ),
            )
            await self.db.execute(
                """INSERT INTO evidence_relations (
                            evidence_unit_id, memory_id, relation_type, relation_direction, authority_case,
                            is_authoritative_support, source_lineage_id, confidence,
                            reason, proposed_memory_content, excerpt, classifier_version,
                            relation_run_id, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    relation.evidence_unit_id,
                    relation.memory_id,
                    relation.relation_type.value,
                    relation.direction.value if relation.direction is not None else None,
                    relation.authority_case.value,
                    1 if relation.is_authoritative_support else 0,
                    relation.source_lineage_id,
                    relation.confidence,
                    relation.reason,
                    relation.proposed_memory_content,
                    relation.excerpt,
                    relation.classifier_version,
                    relation.relation_run_id,
                    relation.created_at or now,
                ),
            )

    async def _relation_run_recorded_unlocked(self, bundle: RelationOutcomeBundle) -> bool:
        """Whether this relation run is already recorded; a retry must match it exactly."""

        async with self.db.execute(
            "SELECT * FROM relation_runs WHERE id = ?",
            (bundle.relation_run.id,),
        ) as cursor:
            existing_run = await cursor.fetchone()
        if existing_run is None:
            return False
        _assert_relation_run_retry_matches(existing_run, bundle.relation_run)
        existing_audit = json.loads(existing_run["audit_json"] or "{}")
        await self._assert_relation_bundle_retry_matches_unlocked(bundle, existing_audit)
        return True

    async def _upsert_evidence_unit_unlocked(self, unit: EvidenceUnit) -> None:
        provenance = (
            unit.evidence_provenance.value
            if isinstance(unit.evidence_provenance, EvidenceContentProvenance)
            else str(unit.evidence_provenance)
        )
        now = _now_iso()
        await self.db.execute(
            """INSERT INTO evidence_units (
                    id, source_id, doc_id, doc_revision_id, source_type, client,
                    repo_identifier, source_anchor, source_lineage_id,
                    source_metadata_json, project_key, visibility, owner_user_id,
                    observed_at, extractor_run_id, access_context_hash,
                    content, excerpt, evidence_provenance, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    observed_at=excluded.observed_at,
                    access_context_hash=excluded.access_context_hash,
                    updated_at=excluded.updated_at""",
            (
                unit.id,
                unit.source_id,
                unit.doc_id,
                unit.doc_revision_id,
                unit.source_type,
                unit.client,
                unit.repo_identifier,
                unit.source_anchor,
                unit.source_lineage_id,
                json.dumps(dict(unit.source_metadata), sort_keys=True),
                normalize_project_key(unit.project_key),
                unit.visibility,
                unit.owner_user_id,
                unit.observed_at,
                unit.extractor_run_id,
                unit.access_context_hash,
                unit.content,
                unit.excerpt,
                provenance,
                now,
                now,
            ),
        )

    async def _insert_relation_run_unlocked(self, bundle: RelationOutcomeBundle) -> None:
        """Record one relation run and its candidates."""

        run = bundle.relation_run
        lifecycle_action = run.lifecycle_action.value if run.lifecycle_action is not None else None
        review_case = run.review_case.value if run.review_case is not None else None
        now = _now_iso()
        await self.db.execute(
            """INSERT INTO relation_runs (
                        id, evidence_unit_id, access_context_hash, candidate_count,
                        mandatory_candidate_count, checked_candidate_count,
                        incomplete_mandatory_buckets_json, classifier_version,
                        lifecycle_action, review_case, status, result_memory_id,
                        audit_json, started_at, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run.id,
                run.evidence_unit_id,
                run.access_context_hash,
                run.candidate_count,
                run.mandatory_candidate_count,
                run.checked_candidate_count,
                json.dumps(list(run.incomplete_mandatory_buckets), sort_keys=True),
                run.classifier_version,
                lifecycle_action,
                review_case,
                run.status,
                _relation_result_memory_id(run),
                json.dumps(dict(run.audit), sort_keys=True),
                run.started_at or now,
                run.completed_at,
            ),
        )
        await self.db.execute(
            "DELETE FROM relation_candidates WHERE relation_run_id = ?",
            (run.id,),
        )
        for candidate in bundle.candidates:
            await self.db.execute(
                """INSERT INTO relation_candidates (
                            relation_run_id, evidence_unit_id, memory_id, bucket,
                            bucket_rank, candidate_rank, score, is_mandatory,
                            bucket_complete, was_checked, reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    candidate.relation_run_id,
                    candidate.evidence_unit_id,
                    candidate.memory_id,
                    candidate.bucket.value,
                    candidate.bucket_rank,
                    candidate.candidate_rank,
                    candidate.score,
                    1 if candidate.is_mandatory else 0,
                    1 if candidate.bucket_complete else 0,
                    1 if candidate.was_checked else 0,
                    candidate.reason,
                ),
            )
        return True

    async def _assert_relation_bundle_retry_matches_unlocked(
        self,
        bundle: RelationOutcomeBundle,
        committed_audit: Mapping[str, object],
    ) -> None:
        stored_candidates = await self._get_relation_candidates_unlocked(bundle.relation_run.id)
        expected_candidates = list(bundle.candidates)
        committed_candidate_hash = committed_audit.get("candidate_snapshot_hash")
        if committed_candidate_hash is None:
            raise RuntimeError(
                "relation_run_id collision for "
                f"{bundle.relation_run.id}: committed audit is missing candidate_snapshot_hash"
            )
        candidate_hashes = relation_bundle_snapshot_audit(candidates=stored_candidates, relations=[])
        if committed_candidate_hash != candidate_hashes["candidate_snapshot_hash"]:
            raise RuntimeError(
                "relation_run_id collision for "
                f"{bundle.relation_run.id}: committed run snapshot was modified (relation_candidates)"
            )

        if [relation_candidate_retry_identity(candidate) for candidate in stored_candidates] != [
            relation_candidate_retry_identity(candidate) for candidate in expected_candidates
        ]:
            raise RuntimeError(
                "relation_run_id collision for "
                f"{bundle.relation_run.id}: existing run does not match retry payload (relation_candidates)"
            )

        stored_relations = await self._get_relation_run_relations_unlocked(bundle.relation_run.id)
        committed_relation_hash = committed_audit.get("relation_snapshot_hash")
        if committed_relation_hash is None:
            raise RuntimeError(
                "relation_run_id collision for "
                f"{bundle.relation_run.id}: committed audit is missing relation_snapshot_hash"
            )
        relation_hashes = relation_bundle_snapshot_audit(candidates=[], relations=stored_relations)
        if committed_relation_hash != relation_hashes["relation_snapshot_hash"]:
            raise RuntimeError(
                "relation_run_id collision for "
                f"{bundle.relation_run.id}: committed run snapshot was modified (evidence_relations)"
            )

        expected_relations = sorted(bundle.relations, key=evidence_relation_retry_identity)
        stored_relations = sorted(stored_relations, key=evidence_relation_retry_identity)
        if [evidence_relation_retry_identity(relation) for relation in stored_relations] != [
            evidence_relation_retry_identity(relation) for relation in expected_relations
        ]:
            raise RuntimeError(
                "relation_run_id collision for "
                f"{bundle.relation_run.id}: existing run does not match retry payload (evidence_relations)"
            )

