"""Source projections, Projection Scope transitions, Source Unit revisions, inputs and activity."""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Collection, Mapping, Sequence

import aiosqlite

from apive.models import (
    SourceUnitInput,
    source_artifact_cleanup_task_id,
)
from apive.source_types import address_key
from apive.sources.activity import (
    SourceActivityConflict,
    SourceActivityKind,
    SourceActivityLease,
)
from apive.sources.artifacts import (
    SOURCE_ARTIFACT_OBSERVATION_TYPE,
    SourceArtifactRevision,
    source_artifact_revision_from_metadata,
)
from apive.sources.projection import (
    ProjectionCoverage,
    ProjectionIdentityConflict,
    ProjectionScopeTransition,
    ProjectionScopeTransitionStale,
    ProjectionScopeTransitionStatus,
    RevisionDelta,
    SourceObservation,
    SourceObservationRevision,
    SourceProjection,
    SourceUnit,
    SourceUnitInventoryFilter,
    SourceUnitInventoryPage,
    SourceUnitRevision,
    source_projection_from_payload,
    source_projection_to_payload,
)
from apive.sources.representation import (
    declared_representation_profiles,
)
from apive.storage import passages as passage_rows
from apive.storage.adapters.protocols import (
    STORAGE_BIND_CHUNK_SIZE,
)
from apive.storage.passages import StalePassageRun
from apive.storage.revision_rows import evidence_profile_from_row, revision_from_row
from apive.storage.vector_index_errors import (
    REINDEX_IN_PROGRESS,
)


from apive.storage.database.rows import (
    _OPEN_SCOPE_TRANSITION_STATUSES,
    _now_iso,
    _projection_retry_comparison_json,
    _source_unit_input_from_row,
    _utc_iso,
)

logger = logging.getLogger(__name__)



class ProjectionMixin:
    """The ``Database`` methods of: source projections, Projection Scope transitions, Source Unit revisions, inputs and activity."""

    def _validate_new_projection_revision_declarations(
        self,
        projection: SourceProjection,
    ) -> None:
        carried_revision_ids = set(projection.carried_observation_revision_ids)
        observations = {item.id: item for item in projection.observations}
        for revision in projection.observation_revisions:
            if revision.id in carried_revision_ids:
                continue
            observation = observations[revision.observation_id]
            declared = declared_representation_profiles(
                source_type=projection.source_type,
                observation_type=observation.observation_type,
            )
            if not declared:
                raise ValueError(
                    "Source Observation contract has no registered representation declaration: "
                    f"{projection.source_type}/{observation.observation_type}"
                )
            if revision.evidence_profile not in declared:
                raise ValueError(
                    "new Observation Revision does not match its registered representation declaration: "
                    f"{revision.id}"
                )

    async def _resolve_carried_projection_revisions_unlocked(
        self,
        projection: SourceProjection,
    ) -> SourceProjection:
        carried_revision_ids = set(projection.carried_observation_revision_ids)
        if not carried_revision_ids:
            return projection
        expected_unit_by_revision: dict[str, str] = {}
        for unit_revision in projection.source_unit_revisions:
            for revision_id in carried_revision_ids.intersection(unit_revision.observation_revision_ids):
                expected_unit_by_revision[revision_id] = unit_revision.source_unit_id

        placeholders = ", ".join("?" for _ in carried_revision_ids)
        async with self.db.execute(
            f"""SELECT sor.*, so.source_id AS observation_source_id,
                       so.source_unit_id AS observation_source_unit_id,
                       so.current_revision_id AS observation_current_revision_id
                  FROM source_observation_revisions sor
                  JOIN source_observations so ON so.id = sor.observation_id
                 WHERE sor.id IN ({placeholders})""",
            tuple(sorted(carried_revision_ids)),
        ) as cursor:
            persisted_rows = {str(row["id"]): dict(row) async for row in cursor}
        if set(persisted_rows) != carried_revision_ids:
            missing = sorted(carried_revision_ids.difference(persisted_rows))
            raise ValueError(f"carried Observation Revision does not exist: {', '.join(missing)}")

        effective_by_id: dict[str, SourceObservationRevision] = {}
        provided_by_id = {item.id: item for item in projection.observation_revisions}
        for revision_id in sorted(carried_revision_ids):
            row = persisted_rows[revision_id]
            expected_unit_id = expected_unit_by_revision[revision_id]
            if (
                row["observation_source_id"] != projection.source_id
                or row["observation_source_unit_id"] != expected_unit_id
            ):
                raise ValueError(f"carried Observation Revision belongs to another Source Unit: {revision_id}")
            if row["observation_current_revision_id"] != revision_id:
                raise ValueError(f"carried Observation Revision is not current: {revision_id}")
            persisted = revision_from_row(row)
            provided = provided_by_id[revision_id]
            if (
                provided.observation_id != persisted.observation_id
                or provided.semantic_hash != persisted.semantic_hash
                or provided.content != persisted.content
                or dict(provided.metadata) != dict(persisted.metadata)
                or provided.observed_at != persisted.observed_at
            ):
                raise ValueError(f"carried Observation Revision payload mismatch: {revision_id}")
            if provided.evidence_profile is not None and provided.evidence_profile != persisted.evidence_profile:
                raise ValueError(f"carried Observation Revision profile mismatch: {revision_id}")
            effective_by_id[revision_id] = persisted

        return replace(
            projection,
            observation_revisions=tuple(
                effective_by_id.get(item.id, item) for item in projection.observation_revisions
            ),
        )

    async def _acquire_source_writer_fence_unlocked(self, source_id: str) -> None:
        """Serialize SQLite source writers before reading mutable projection state."""

        await self.db.execute(
            "UPDATE sources SET status = status WHERE id = ?",
            (source_id,),
        )

    async def record_source_projection(
        self,
        projection: SourceProjection,
        *,
        unit_input: SourceUnitInput | None = None,
        source_activity: SourceActivityLease | None = None,
        scope_transition_id: str | None = None,
        _manage_transaction: bool = True,
    ) -> None:
        """Persist one complete provider-neutral projection atomically.

        Observation and unit revisions are immutable. Stable observations and
        units may update their locator/current-revision pointers without changing
        provider identity. An Observation Revision recorded without a source time
        takes the one the projection now gives; a recorded source time is never
        replaced. Reusing a run id for a different payload is rejected.

        ``unit_input`` is the stored input the projected Unit revision was
        projected from. It is recorded in the same transaction as the revision,
        also when the run was recorded before, unless a later revision of the
        Unit is already current.

        ``scope_transition_id`` names the open Projection Scope transition the
        commit belongs to. The committed Document is then recorded as one of
        its members, ``(doc_id, unit_revision_id)`` from ``unit_input``, in
        the same transaction, also when the run was recorded before; the
        commit is refused when that transition is no longer open. A tombstone
        records no member.
        """

        incoming_payload = source_projection_to_payload(projection)
        incoming_payload_json = json.dumps(incoming_payload, sort_keys=True, separators=(",", ":"))
        incoming_payload_hash = hashlib.sha256(incoming_payload_json.encode("utf-8")).hexdigest()
        now = _now_iso()
        transaction_lock = self._write_lock if _manage_transaction else nullcontext()
        async with transaction_lock:
            try:
                # Acquire SQLite's cross-process writer fence before reading
                # any mutable projection snapshot.
                await self._acquire_source_writer_fence_unlocked(
                    projection.source_id
                )
                await self._assert_source_activity_fence_unlocked(
                    projection.source_id,
                    source_activity,
                )
                async with self.db.execute(
                    "SELECT type FROM sources WHERE id = ?",
                    (projection.source_id,),
                ) as cursor:
                    persisted_source = await cursor.fetchone()
                if persisted_source is None:
                    raise ValueError("projection Source does not exist")
                if str(persisted_source["type"]) != projection.source_type:
                    raise ValueError("projection Source type does not match the persisted Configured Source")
                async with self.db.execute(
                    "SELECT payload_hash, payload_json FROM source_projection_runs WHERE id = ?",
                    (projection.run_id,),
                ) as cursor:
                    existing_run = await cursor.fetchone()
                if existing_run is not None:
                    existing_payload = json.loads(str(existing_run["payload_json"]))
                    carried_profile_deferred_ids = frozenset(
                        revision.id
                        for revision in projection.observation_revisions
                        if revision.id in projection.carried_observation_revision_ids
                        and revision.evidence_profile is None
                    )
                    if existing_run["payload_hash"] != incoming_payload_hash and (
                        _projection_retry_comparison_json(
                            existing_payload,
                            carried_profile_deferred_ids=carried_profile_deferred_ids,
                        )
                        != _projection_retry_comparison_json(
                            incoming_payload,
                            carried_profile_deferred_ids=carried_profile_deferred_ids,
                        )
                    ):
                        raise ValueError("projection retry payload mismatch")
                    if unit_input is not None:
                        await self._record_source_unit_input_unlocked(projection, unit_input, now)
                    if scope_transition_id is not None:
                        await self._record_projection_scope_transition_member_unlocked(
                            projection, unit_input, scope_transition_id
                        )
                    await self._assert_source_activity_fence_unlocked(
                        projection.source_id,
                        source_activity,
                    )
                    if _manage_transaction:
                        await self.db.commit()
                    return

                projection = await self._resolve_carried_projection_revisions_unlocked(projection)
                self._validate_new_projection_revision_declarations(projection)
                carried_revision_ids = set(projection.carried_observation_revision_ids)
                payload = source_projection_to_payload(projection)
                payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
                payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()

                await self.db.execute(
                    """INSERT INTO source_projection_runs (
                        id, source_id, source_type, coverage, scope_json,
                        checkpoint_json, payload_json, payload_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        projection.run_id,
                        projection.source_id,
                        projection.source_type,
                        projection.coverage.value,
                        json.dumps(dict(projection.scope), sort_keys=True),
                        json.dumps(dict(projection.checkpoint), sort_keys=True),
                        payload_json,
                        payload_hash,
                        now,
                    ),
                )

                for unit in projection.source_units:
                    await self.db.execute(
                        """INSERT OR IGNORE INTO source_units (
                            id, source_id, unit_type, provider_key, locator_json,
                            current_revision_id, updated_at
                        ) VALUES (?, ?, ?, ?, ?, NULL, ?)""",
                        (
                            unit.id,
                            unit.source_id,
                            unit.unit_type,
                            unit.provider_key,
                            json.dumps(dict(unit.locator), sort_keys=True),
                            now,
                        ),
                    )
                    await self._assert_projection_identity_unlocked(
                        table="source_units",
                        row_id=unit.id,
                        expected={
                            "source_id": unit.source_id,
                            "unit_type": unit.unit_type,
                            "provider_key": unit.provider_key,
                        },
                    )
                    document_id = str(unit.locator.get("document_id") or "").strip()
                    if document_id:
                        if projection.coverage is ProjectionCoverage.TOMBSTONED_DELTA:
                            await self.db.execute(
                                """UPDATE source_unit_document_lineage_history
                                   SET is_current = 0, last_seen_at = ?
                                   WHERE source_id = ? AND source_unit_id = ?""",
                                (now, unit.source_id, unit.id),
                            )
                            await self.db.execute(
                                "UPDATE source_units SET locator_json = ?, updated_at = ? WHERE id = ?",
                                (json.dumps(dict(unit.locator), sort_keys=True), now, unit.id),
                            )
                            continue
                        async with self.db.execute(
                            """SELECT first_seen_at
                               FROM source_unit_document_lineage_history
                               WHERE source_id = ? AND document_id = ?
                                 AND source_unit_id = ?""",
                            (unit.source_id, document_id, unit.id),
                        ) as cursor:
                            existing_document_lineage = await cursor.fetchone()
                        await self.db.execute(
                            """UPDATE source_unit_document_lineage_history
                               SET is_current = 0
                               WHERE source_id = ? AND (
                                   source_unit_id = ? OR document_id = ?
                               ) AND NOT (source_unit_id = ? AND document_id = ?)""",
                            (
                                unit.source_id,
                                unit.id,
                                document_id,
                                unit.id,
                                document_id,
                            ),
                        )
                        await self.db.execute(
                            """INSERT INTO source_unit_document_lineage_history (
                                   source_id, document_id, source_unit_id, is_current,
                                   first_seen_at, last_seen_at
                               ) VALUES (?, ?, ?, 1, ?, ?)
                               ON CONFLICT(source_id, document_id, source_unit_id) DO UPDATE SET
                                   is_current = 1,
                                   last_seen_at = excluded.last_seen_at""",
                            (
                                unit.source_id,
                                document_id,
                                unit.id,
                                str(existing_document_lineage["first_seen_at"])
                                if existing_document_lineage is not None
                                else now,
                                now,
                            ),
                        )
                    await self.db.execute(
                        "UPDATE source_units SET locator_json = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(dict(unit.locator), sort_keys=True), now, unit.id),
                    )

                for observation in projection.observations:
                    await self.db.execute(
                        """INSERT OR IGNORE INTO source_observations (
                            id, source_id, source_unit_id, observation_type,
                            provider_key, locator_json, current_revision_id, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)""",
                        (
                            observation.id,
                            observation.source_id,
                            observation.source_unit_id,
                            observation.observation_type,
                            observation.provider_key,
                            json.dumps(dict(observation.locator), sort_keys=True),
                            now,
                        ),
                    )
                    await self._assert_projection_identity_unlocked(
                        table="source_observations",
                        row_id=observation.id,
                        expected={
                            "source_id": observation.source_id,
                            "source_unit_id": observation.source_unit_id,
                            "observation_type": observation.observation_type,
                            "provider_key": observation.provider_key,
                        },
                    )
                    await self.db.execute(
                        "UPDATE source_observations SET locator_json = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(dict(observation.locator), sort_keys=True), now, observation.id),
                    )

                for revision in projection.observation_revisions:
                    if revision.id in carried_revision_ids:
                        continue
                    metadata_json = json.dumps(dict(revision.metadata), sort_keys=True)
                    profile = revision.evidence_profile
                    await self.db.execute(
                        """INSERT OR IGNORE INTO source_observation_revisions (
                            id, observation_id, semantic_hash, content, metadata_json,
                            observed_at, profile_name, profile_version, coordinate_space,
                            representation_schema_name, representation_schema_version,
                            created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            revision.id,
                            revision.observation_id,
                            revision.semantic_hash,
                            revision.content,
                            metadata_json,
                            revision.observed_at,
                            profile.name if profile is not None else None,
                            profile.version if profile is not None else None,
                            profile.coordinate_space.value if profile is not None else None,
                            profile.schema_name if profile is not None else None,
                            profile.schema_version if profile is not None else None,
                            now,
                        ),
                    )
                    # Content-addressed: a stored row with this identity is
                    # kept as it is, whatever metadata this projection carries.
                    await self._assert_projection_identity_unlocked(
                        table="source_observation_revisions",
                        row_id=revision.id,
                        expected={
                            "observation_id": revision.observation_id,
                            "semantic_hash": revision.semantic_hash,
                            "profile_name": profile.name if profile is not None else None,
                            "profile_version": profile.version if profile is not None else None,
                            "coordinate_space": profile.coordinate_space.value if profile is not None else None,
                            "representation_schema_name": profile.schema_name if profile is not None else None,
                            "representation_schema_version": profile.schema_version if profile is not None else None,
                        },
                    )
                    if revision.observed_at is not None:
                        await self.db.execute(
                            """UPDATE source_observation_revisions SET observed_at = ?
                                WHERE id = ? AND observed_at IS NULL""",
                            (revision.observed_at, revision.id),
                        )
                    await self.db.execute(
                        "UPDATE source_observations SET current_revision_id = ?, updated_at = ? WHERE id = ?",
                        (revision.id, now, revision.observation_id),
                    )

                for revision in projection.source_unit_revisions:
                    revision_ids_json = json.dumps(list(revision.observation_revision_ids))
                    await self.db.execute(
                        """INSERT OR IGNORE INTO source_unit_revisions (
                            id, source_unit_id, semantic_hash, location_hash,
                            membership_hash, access_hash,
                            observation_revision_ids_json, observed_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            revision.id,
                            revision.source_unit_id,
                            revision.semantic_hash,
                            revision.location_hash,
                            revision.membership_hash,
                            revision.access_hash,
                            revision_ids_json,
                            revision.observed_at,
                            now,
                        ),
                    )
                    await self._assert_projection_identity_unlocked(
                        table="source_unit_revisions",
                        row_id=revision.id,
                        expected={
                            "source_unit_id": revision.source_unit_id,
                            "semantic_hash": revision.semantic_hash,
                            "location_hash": revision.location_hash,
                            "membership_hash": revision.membership_hash,
                            "access_hash": revision.access_hash,
                            "observation_revision_ids_json": revision_ids_json,
                        },
                    )
                    await self.db.execute(
                        "UPDATE source_units SET current_revision_id = ?, updated_at = ? WHERE id = ?",
                        (revision.id, now, revision.source_unit_id),
                    )
                    # The current Observations of a Unit are exactly the members of its
                    # current revision: an Observation the revision does not hold, whether
                    # its absence is proven or it left the current representation, has none.
                    await self.db.execute(
                        """UPDATE source_observations
                            SET current_revision_id = NULL, updated_at = ?
                            WHERE source_unit_id = ? AND current_revision_id IS NOT NULL
                              AND current_revision_id NOT IN (SELECT value FROM json_each(?))""",
                        (now, revision.source_unit_id, revision_ids_json),
                    )
                if unit_input is not None:
                    await self._record_source_unit_input_unlocked(projection, unit_input, now)
                projected_unit_ids = tuple(revision.source_unit_id for revision in projection.source_unit_revisions)
                if projection.unit_title is not None:
                    for source_unit_id in projected_unit_ids:
                        await passage_rows.record_unit_title(self.db, source_unit_id, projection.unit_title, now)
                await passage_rows.sync_unit_passages(self.db, projected_unit_ids, now)

                for index, relation in enumerate(projection.relations):
                    await self.db.execute(
                        """INSERT INTO source_projection_relations (
                            projection_run_id, relation_index, relation_type,
                            from_id, to_id, provider_relation_id, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (
                            projection.run_id,
                            index,
                            relation.relation_type.value,
                            relation.from_id,
                            relation.to_id,
                            relation.provider_relation_id,
                            json.dumps(dict(relation.metadata), sort_keys=True),
                        ),
                    )
                delta_payloads = payload["deltas"]
                assert isinstance(delta_payloads, list)
                for index, delta in enumerate(projection.deltas):
                    await self.db.execute(
                        """INSERT INTO source_revision_deltas (
                            projection_run_id, delta_index, source_unit_id, payload_json
                        ) VALUES (?, ?, ?, ?)""",
                        (
                            projection.run_id,
                            index,
                            delta.source_unit_id,
                            json.dumps(delta_payloads[index], sort_keys=True, separators=(",", ":")),
                        ),
                    )
                if scope_transition_id is not None:
                    await self._record_projection_scope_transition_member_unlocked(
                        projection, unit_input, scope_transition_id
                    )
                await self._assert_source_activity_fence_unlocked(
                    projection.source_id,
                    source_activity,
                )
                if _manage_transaction:
                    await self.db.commit()
            except Exception:
                if _manage_transaction:
                    await self.db.rollback()
                raise

    async def compile_stale_passages(self, *, after_unit_id: str | None = None, limit: int = 200) -> StalePassageRun:
        """Compile the passages of current revisions that lack them at this compiler version.

        This brings passages to a database that holds revisions from before
        Source Passages or from an older compiler. One call takes up to
        ``limit`` such Units in id order after ``after_unit_id``, each in a
        transaction of its own. A Unit whose compile fails is rolled back,
        logged and passed over, so it never holds up the others. A caller that
        passes the returned ``last_unit_id`` to its next call, and starts again
        from ``None`` once a call returns ``None``, comes back to every such Unit.
        """

        unit_ids = await passage_rows.stale_unit_ids(self.db, after_unit_id=after_unit_id, limit=limit)
        compiled = 0
        for source_unit_id in unit_ids:
            async with self._write_lock:
                try:
                    await self.db.execute("BEGIN IMMEDIATE")
                    compiled += await passage_rows.sync_unit_passages(self.db, (source_unit_id,), _now_iso())
                    await self.db.commit()
                except Exception:
                    await self.db.rollback()
                    logger.exception("Could not compile the Source Passages of Source Unit %s", source_unit_id)
        return StalePassageRun(
            compiled_revisions=compiled,
            last_unit_id=unit_ids[-1] if len(unit_ids) == limit else None,
        )

    async def _assert_projection_identity_unlocked(
        self,
        *,
        table: str,
        row_id: str,
        expected: Mapping[str, object],
    ) -> None:
        allowed_tables = {
            "source_units",
            "source_observations",
            "source_observation_revisions",
            "source_unit_revisions",
        }
        if table not in allowed_tables:
            raise ValueError("unsupported projection identity table")
        async with self.db.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)) as cursor:
            row = await cursor.fetchone()
        if row is None or any(row[key] != value for key, value in expected.items()):
            raise ProjectionIdentityConflict(table, row_id)

    async def get_source_projection(self, run_id: str) -> SourceProjection | None:
        async with self.db.execute(
            "SELECT payload_json FROM source_projection_runs WHERE id = ?",
            (run_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return source_projection_from_payload(json.loads(row["payload_json"]))

    async def create_projection_scope_transition(
        self,
        transition: ProjectionScopeTransition,
    ) -> ProjectionScopeTransition:
        if transition.status is not ProjectionScopeTransitionStatus.PENDING:
            raise ValueError("new projection scope transition must be pending")
        async with self._write_lock:
            try:
                row = await self._insert_projection_scope_transition_unlocked(transition)
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        return self._row_to_projection_scope_transition(row)

    async def _insert_projection_scope_transition_unlocked(
        self,
        transition: ProjectionScopeTransition,
    ) -> aiosqlite.Row:
        """Insert a pending transition, or accept a retry that carries the same identity."""
        now = _now_iso()
        previous_json = json.dumps(dict(transition.previous_scope), sort_keys=True, separators=(",", ":"))
        target_json = json.dumps(dict(transition.target_scope), sort_keys=True, separators=(",", ":"))
        await self.db.execute(
            """INSERT OR IGNORE INTO projection_scope_transitions (
                id, source_id, previous_scope_json, target_scope_json, status,
                predecessor_transition_id, run_id, error, created_at, updated_at, completed_at
            ) VALUES (?, ?, ?, ?, 'pending', ?, NULL, NULL, ?, ?, NULL)""",
            (
                transition.id,
                transition.source_id,
                previous_json,
                target_json,
                transition.predecessor_transition_id,
                transition.created_at or now,
                now,
            ),
        )
        async with self.db.execute(
            "SELECT * FROM projection_scope_transitions WHERE id = ?",
            (transition.id,),
        ) as cursor:
            row = await cursor.fetchone()
        if (
            row is None
            or row["source_id"] != transition.source_id
            or row["previous_scope_json"] != previous_json
            or row["target_scope_json"] != target_json
            or row["predecessor_transition_id"] != transition.predecessor_transition_id
        ):
            raise ValueError("projection scope transition retry identity mismatch")
        return row

    async def get_open_projection_scope_transition(
        self,
        source_id: str,
    ) -> ProjectionScopeTransition | None:
        async with self.db.execute(
            """SELECT * FROM projection_scope_transitions
               WHERE source_id = ? AND status IN ('pending', 'running', 'failed')
               ORDER BY created_at, id LIMIT 1""",
            (source_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_projection_scope_transition(row) if row is not None else None

    async def list_projection_scope_transitions(
        self,
        source_id: str,
        *,
        limit: int = 20,
    ) -> list[ProjectionScopeTransition]:
        rows = await self.db.execute_fetchall(
            """SELECT * FROM projection_scope_transitions
               WHERE source_id = ? ORDER BY created_at DESC, id DESC LIMIT ?""",
            (source_id, limit),
        )
        return [self._row_to_projection_scope_transition(row) for row in rows]

    async def start_projection_scope_transition(
        self,
        transition_id: str,
        *,
        run_id: str,
    ) -> ProjectionScopeTransition:
        now = _now_iso()
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE projection_scope_transitions
                   SET status = 'running', run_id = ?, error = NULL,
                       updated_at = ?, completed_at = NULL
                   WHERE id = ? AND status IN ('pending', 'failed', 'running')
                     AND (status != 'running' OR run_id = ?)""",
                (run_id, now, transition_id, run_id),
            )
            if cursor.rowcount != 1:
                await self.db.rollback()
                raise ValueError("projection scope transition is not startable")
            await self.db.commit()
        stored = await self.get_projection_scope_transition(transition_id)
        assert stored is not None
        return stored

    async def complete_projection_scope_transition(
        self,
        transition_id: str,
        *,
        run_id: str,
    ) -> ProjectionScopeTransition:
        """Apply the transition the run holds and delete its member rows in one transaction."""
        now = _now_iso()
        async with self._write_lock:
            try:
                cursor = await self.db.execute(
                    """UPDATE projection_scope_transitions
                       SET status = 'applied', error = NULL, excluded_scopes_due = 0,
                           updated_at = ?, completed_at = ?
                       WHERE id = ? AND status = 'running' AND run_id = ?""",
                    (now, now, transition_id, run_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("projection scope transition completion stale guard failed")
                await self.db.execute(
                    "DELETE FROM projection_scope_transition_members WHERE transition_id = ?",
                    (transition_id,),
                )
                await self.db.commit()
            except Exception:
                await self.db.rollback()
                raise
        stored = await self.get_projection_scope_transition(transition_id)
        assert stored is not None
        return stored

    async def fail_projection_scope_transition(
        self,
        transition_id: str,
        *,
        run_id: str,
        error: str,
        excluded_scopes_due: bool = False,
        listed_count: int | None = None,
    ) -> ProjectionScopeTransition:
        """Mark the transition the run holds failed; it stays open and keeps its member rows.

        ``excluded_scopes_due`` records whether the run reached the step that
        lists the excluded scopes, so the next device job carries them.
        ``listed_count`` is how many items the run's complete listing of the
        target scope holds; a run without one keeps the count stored before.
        """
        now = _now_iso()
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE projection_scope_transitions
                   SET status = 'failed', error = ?, excluded_scopes_due = ?,
                       listed_count = COALESCE(?, listed_count), updated_at = ?
                   WHERE id = ? AND status = 'running' AND run_id = ?""",
                (error, int(excluded_scopes_due), listed_count, now, transition_id, run_id),
            )
            if cursor.rowcount != 1:
                await self.db.rollback()
                raise ValueError("projection scope transition failure stale guard failed")
            await self.db.commit()
        stored = await self.get_projection_scope_transition(transition_id)
        assert stored is not None
        return stored

    async def get_projection_scope_transition(
        self,
        transition_id: str,
    ) -> ProjectionScopeTransition | None:
        """The transition with this id, whatever its status."""
        async with self.db.execute(
            "SELECT * FROM projection_scope_transitions WHERE id = ?",
            (transition_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_projection_scope_transition(row) if row is not None else None

    async def _supersede_projection_scope_transition_unlocked(self, transition_id: str) -> None:
        """Close the open transition as superseded and delete its member rows."""
        now = _now_iso()
        cursor = await self.db.execute(
            """UPDATE projection_scope_transitions
               SET status = 'superseded', excluded_scopes_due = 0, updated_at = ?, completed_at = ?
               WHERE id = ? AND status IN ('pending', 'running', 'failed')""",
            (now, now, transition_id),
        )
        if cursor.rowcount != 1:
            raise ProjectionScopeTransitionStale()
        await self.db.execute(
            "DELETE FROM projection_scope_transition_members WHERE transition_id = ?",
            (transition_id,),
        )

    async def list_projection_scope_transition_member_doc_ids(
        self,
        transition_id: str,
    ) -> tuple[str, ...]:
        """The Documents committed under the transition, in doc id order."""
        rows = await self.db.execute_fetchall(
            """SELECT doc_id FROM projection_scope_transition_members
               WHERE transition_id = ? ORDER BY doc_id""",
            (transition_id,),
        )
        return tuple(str(row["doc_id"]) for row in rows)

    async def count_projection_scope_transition_members(self, transition_id: str) -> int:
        """How many Documents have committed under the transition; zero once it is closed."""
        async with self.db.execute(
            "SELECT COUNT(*) FROM projection_scope_transition_members WHERE transition_id = ?",
            (transition_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row is not None else 0

    async def list_projection_scope_transition_failed_member_doc_ids(
        self,
        transition_id: str,
    ) -> tuple[str, ...]:
        """The Documents committed under the transition that its Source's failure ledger still holds, in doc id order."""
        rows = await self.db.execute_fetchall(
            """SELECT m.doc_id
                 FROM projection_scope_transition_members m
                 JOIN projection_scope_transitions t ON t.id = m.transition_id
                 JOIN source_item_failures f ON f.source_id = t.source_id AND f.document_id = m.doc_id
                WHERE m.transition_id = ?
                ORDER BY m.doc_id""",
            (transition_id,),
        )
        return tuple(str(row["doc_id"]) for row in rows)

    async def _record_projection_scope_transition_member_unlocked(
        self,
        projection: SourceProjection,
        unit_input: SourceUnitInput | None,
        scope_transition_id: str,
    ) -> None:
        """Record the projection's Document as a member of the open transition.

        The transition must belong to the projection's Source and be open
        (``pending``, ``running`` or ``failed``); otherwise the commit is
        refused, a tombstone's included. A tombstone commits no listed
        Document and records no member. A replayed run whose Unit has a later
        current revision records none either, so a member's revision never
        goes back. A member committed again keeps one row, holding the latest
        Unit revision.
        """
        async with self.db.execute(
            """SELECT status FROM projection_scope_transitions
               WHERE id = ? AND source_id = ?""",
            (scope_transition_id, projection.source_id),
        ) as cursor:
            transition = await cursor.fetchone()
        if transition is None or transition["status"] not in _OPEN_SCOPE_TRANSITION_STATUSES:
            raise ValueError("projection scope transition is not open")
        if projection.coverage is ProjectionCoverage.TOMBSTONED_DELTA:
            return
        if unit_input is None:
            raise ValueError("a scope transition member requires the committed Unit's stored input")
        async with self.db.execute(
            "SELECT current_revision_id FROM source_units WHERE id = ?",
            (unit_input.source_unit_id,),
        ) as cursor:
            unit = await cursor.fetchone()
        if unit is None or unit["current_revision_id"] != unit_input.unit_revision_id:
            return
        await self.db.execute(
            """INSERT INTO projection_scope_transition_members (
                transition_id, doc_id, unit_revision_id
            ) VALUES (?, ?, ?)
            ON CONFLICT(transition_id, doc_id) DO UPDATE SET
                unit_revision_id = excluded.unit_revision_id""",
            (scope_transition_id, unit_input.document_id, unit_input.unit_revision_id),
        )

    async def get_current_source_unit_revision(
        self,
        source_unit_id: str,
    ) -> SourceUnitRevision | None:
        async with self.db.execute(
            """SELECT sur.*
               FROM source_units su
               JOIN source_unit_revisions sur ON sur.id = su.current_revision_id
               WHERE su.id = ?""",
            (source_unit_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return SourceUnitRevision(
            id=row["id"],
            source_unit_id=row["source_unit_id"],
            semantic_hash=row["semantic_hash"],
            observation_revision_ids=tuple(json.loads(row["observation_revision_ids_json"])),
            location_hash=row["location_hash"],
            membership_hash=row["membership_hash"],
            access_hash=row["access_hash"],
            observed_at=row["observed_at"],
        )

    async def get_current_source_observation_revisions(
        self,
        source_unit_id: str,
    ) -> Mapping[str, SourceObservationRevision]:
        revisions: dict[str, SourceObservationRevision] = {}
        async with self.db.execute(
            """SELECT so.id AS source_observation_id, sor.*
               FROM source_observations so
               JOIN source_observation_revisions sor ON sor.id = so.current_revision_id
               WHERE so.source_unit_id = ?
               ORDER BY so.id""",
            (source_unit_id,),
        ) as cursor:
            async for row in cursor:
                revisions[row["source_observation_id"]] = SourceObservationRevision(
                    id=row["id"],
                    observation_id=row["observation_id"],
                    semantic_hash=row["semantic_hash"],
                    content=row["content"],
                    observed_at=row["observed_at"],
                    metadata=json.loads(row["metadata_json"] or "{}"),
                    evidence_profile=evidence_profile_from_row(row),
                )
        return revisions

    async def get_source_observation_revisions(
        self,
        revision_ids: Collection[str],
    ) -> Mapping[str, SourceObservationRevision]:
        """Read the stored Observation Revisions among these ids, keyed by id."""

        ids = sorted(set(revision_ids))
        revisions: dict[str, SourceObservationRevision] = {}
        for offset in range(0, len(ids), STORAGE_BIND_CHUNK_SIZE):
            chunk = ids[offset:offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            for row in await self.db.execute_fetchall(
                f"SELECT * FROM source_observation_revisions WHERE id IN ({placeholders})",
                tuple(chunk),
            ):
                revisions[str(row["id"])] = revision_from_row(row)
        return revisions

    async def get_current_source_unit_projection(
        self,
        source_unit_id: str,
    ) -> SourceProjection | None:
        """Rehydrate one exact stored-current Unit without contacting its provider."""
        return await self.get_source_unit_revision_projection(source_unit_id, None)

    async def get_source_unit_revision_projection(
        self, source_unit_id: str, revision_id: str | None,
    ) -> SourceProjection | None:
        """Read an immutable Unit manifest and its exact stored members."""

        async with self.db.execute(
            """SELECT su.*, s.type AS source_type
                 FROM source_units su
                 JOIN sources s ON s.id = su.source_id
                WHERE su.id = ?""",
            (source_unit_id,),
        ) as cursor:
            unit_row = await cursor.fetchone()
        if unit_row is None:
            return None
        read_current = revision_id is None
        revision_id = revision_id or unit_row["current_revision_id"]
        async with self.db.execute(
            "SELECT * FROM source_unit_revisions WHERE id = ? AND source_unit_id = ?",
            (revision_id, source_unit_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        unit_revision = SourceUnitRevision(
            id=row["id"], source_unit_id=row["source_unit_id"], semantic_hash=row["semantic_hash"],
            observation_revision_ids=tuple(json.loads(row["observation_revision_ids_json"])),
            location_hash=row["location_hash"], membership_hash=row["membership_hash"],
            access_hash=row["access_hash"], observed_at=row["observed_at"],
        )
        if read_current:
            current_rows = await self.db.execute_fetchall(
                "SELECT current_revision_id FROM source_observations "
                "WHERE source_unit_id = ? AND current_revision_id IS NOT NULL", (source_unit_id,),
            )
            if {row["current_revision_id"] for row in current_rows} != set(unit_revision.observation_revision_ids):
                raise ValueError("stored current Source Unit manifest is incomplete")
        observation_rows = []
        for offset in range(0, len(unit_revision.observation_revision_ids), STORAGE_BIND_CHUNK_SIZE - 1):
            member_ids = unit_revision.observation_revision_ids[offset:offset + STORAGE_BIND_CHUNK_SIZE - 1]
            placeholders = ", ".join("?" for _ in member_ids)
            observation_rows.extend(await self.db.execute_fetchall(
                f"""SELECT so.*, sor.id AS revision_id, sor.semantic_hash AS revision_semantic_hash,
                          sor.content, sor.metadata_json, sor.observed_at,
                          sor.profile_name, sor.profile_version, sor.coordinate_space,
                          sor.representation_schema_name,
                          sor.representation_schema_version
                     FROM source_observations so
                     JOIN source_observation_revisions sor ON sor.observation_id = so.id
                    WHERE so.source_unit_id = ? AND sor.id IN ({placeholders})
                    ORDER BY so.id""",
                (source_unit_id, *member_ids),
            ))
        observations = tuple(
            SourceObservation(
                id=str(row["id"]),
                source_id=str(row["source_id"]),
                source_unit_id=str(row["source_unit_id"]),
                observation_type=str(row["observation_type"]),
                provider_key=str(row["provider_key"]),
                locator=json.loads(row["locator_json"] or "{}"),
            )
            for row in observation_rows
        )
        revisions = tuple(
            SourceObservationRevision(
                id=str(row["revision_id"]),
                observation_id=str(row["id"]),
                semantic_hash=str(row["revision_semantic_hash"]),
                content=str(row["content"]),
                observed_at=row["observed_at"],
                metadata=json.loads(row["metadata_json"] or "{}"),
                evidence_profile=evidence_profile_from_row(row),
            )
            for row in observation_rows
        )
        if set(unit_revision.observation_revision_ids) != {item.id for item in revisions}:
            raise ValueError("stored current Source Unit manifest is incomplete")
        unit = SourceUnit(
            id=str(unit_row["id"]),
            source_id=str(unit_row["source_id"]),
            unit_type=str(unit_row["unit_type"]),
            provider_key=str(unit_row["provider_key"]),
            locator=json.loads(unit_row["locator_json"] or "{}"),
        )
        return SourceProjection(
            run_id=f"stored-current-{unit_revision.id}",
            source_id=unit.source_id,
            source_type=str(unit_row["source_type"]),
            scope={"stored_current_revalidation": True},
            coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
            observations=observations,
            observation_revisions=revisions,
            source_units=(unit,),
            source_unit_revisions=(unit_revision,),
            relations=(),
            deltas=(
                RevisionDelta(
                    source_unit_id=unit.id,
                    previous_unit_revision_id=unit_revision.id,
                    current_unit_revision_id=unit_revision.id,
                    axes=frozenset(),
                    coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
                ),
            ),
            checkpoint={"stored_current_revalidation": True},
        )

    async def get_source_artifact_revision(
        self,
        observation_revision_id: str,
    ) -> SourceArtifactRevision | None:
        """Resolve one exact current binary Artifact revision."""

        async with self.db.execute(
            """SELECT so.id AS observation_id, so.source_id, so.source_unit_id,
                      sor.id AS observation_revision_id, sor.metadata_json
               FROM source_observations so
               JOIN source_observation_revisions sor ON sor.id = so.current_revision_id
               WHERE sor.id = ? AND so.observation_type = 'binary_artifact'""",
            (observation_revision_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return source_artifact_revision_from_metadata(
            observation_id=str(row["observation_id"]),
            observation_revision_id=str(row["observation_revision_id"]),
            source_id=str(row["source_id"]),
            source_unit_id=str(row["source_unit_id"]),
            metadata=json.loads(row["metadata_json"] or "{}"),
        )

    async def _record_source_unit_input_unlocked(
        self,
        projection: SourceProjection,
        unit_input: SourceUnitInput,
        now: str,
    ) -> None:
        """Bind the stored input to the Unit revision this projection records."""

        revisions = {revision.source_unit_id: revision.id for revision in projection.source_unit_revisions}
        if (
            unit_input.source_id != projection.source_id
            or revisions.get(unit_input.source_unit_id) != unit_input.unit_revision_id
        ):
            raise ValueError("stored input does not belong to a Unit revision this projection records")
        async with self.db.execute(
            "SELECT current_revision_id FROM source_units WHERE id = ?",
            (unit_input.source_unit_id,),
        ) as cursor:
            unit = await cursor.fetchone()
        if unit is None or unit["current_revision_id"] != unit_input.unit_revision_id:
            # A later revision of the Unit committed first; its input stays.
            return
        async with self.db.execute(
            """SELECT document_id, raw_content_uri, normalized_content_uri, pdf_content_uri
                 FROM source_unit_inputs WHERE source_unit_id = ?""",
            (unit_input.source_unit_id,),
        ) as cursor:
            replaced = await cursor.fetchone()
        await self.db.execute(
            """INSERT INTO source_unit_inputs (
                   source_unit_id, source_id, document_id, unit_revision_id, item_json,
                   raw_content_uri, raw_content_type, raw_content_sha256,
                   normalized_content_uri, normalized_content_hash, pdf_content_uri, address_key, recorded_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(source_unit_id) DO UPDATE SET
                   document_id = excluded.document_id,
                   unit_revision_id = excluded.unit_revision_id,
                   item_json = excluded.item_json,
                   raw_content_uri = excluded.raw_content_uri,
                   raw_content_type = excluded.raw_content_type,
                   raw_content_sha256 = excluded.raw_content_sha256,
                   normalized_content_uri = excluded.normalized_content_uri,
                   normalized_content_hash = excluded.normalized_content_hash,
                   pdf_content_uri = excluded.pdf_content_uri,
                   address_key = excluded.address_key,
                   recorded_at = excluded.recorded_at""",
            (
                unit_input.source_unit_id,
                unit_input.source_id,
                unit_input.document_id,
                unit_input.unit_revision_id,
                json.dumps(unit_input.item.to_payload(), sort_keys=True),
                unit_input.raw_content_uri,
                unit_input.raw_content_type,
                unit_input.raw_content_sha256,
                unit_input.normalized_content_uri,
                unit_input.normalized_content_hash,
                unit_input.pdf_content_uri,
                address_key(projection.source_type, unit_input.item.source_url),
                now,
            ),
        )
        if replaced is not None:
            # Objects are written in place per Source and Document; one the new
            # input no longer names (a renamed or moved Document) is released.
            kept = {unit_input.raw_content_uri, unit_input.normalized_content_uri, unit_input.pdf_content_uri}
            await self._release_input_objects_unlocked(
                unit_input.source_id,
                tuple(
                    uri
                    for uri in (
                        replaced["raw_content_uri"],
                        replaced["normalized_content_uri"],
                        replaced["pdf_content_uri"],
                    )
                    if uri not in kept
                ),
                document_id=replaced["document_id"],
            )

    async def _release_input_objects_unlocked(
        self,
        source_id: str,
        uris: Sequence[str | None],
        *,
        document_id: str,
    ) -> None:
        """Queue only owned Document files for cleanup.

        Whether an object is still referenced is decided when cleanup runs
        (``source_artifact_uri_is_referenced``): the same key can be written
        and named again before then.
        """

        for artifact_uri in dict.fromkeys(str(uri) for uri in uris if uri):
            if self._document_store is None or not self._document_store.belongs_to_document(
                artifact_uri, source_id=source_id, doc_id=document_id
            ):
                continue
            await self.db.execute(
                "INSERT OR IGNORE INTO source_artifact_cleanup_tasks "
                "(task_id, source_id, artifact_uri) VALUES (?, ?, ?)",
                (
                    source_artifact_cleanup_task_id(source_id, artifact_uri),
                    source_id,
                    artifact_uri,
                ),
            )

    async def get_source_unit_input(self, source_unit_id: str) -> SourceUnitInput | None:
        """The stored input of the Unit's current revision, or ``None`` when that revision has none."""

        async with self.db.execute(
            """SELECT input.*
                 FROM source_unit_inputs input
                 JOIN source_units unit
                   ON unit.id = input.source_unit_id
                  AND unit.current_revision_id = input.unit_revision_id
                WHERE input.source_unit_id = ?""",
            (source_unit_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return _source_unit_input_from_row(row) if row is not None else None

    async def list_document_source_unit_inputs(self, document_id: str) -> list[SourceUnitInput]:
        """The current stored input of every Source Unit that holds this Document, newest first."""

        rows = await self.db.execute_fetchall(
            """SELECT input.*
                 FROM source_unit_document_lineage_history lineage
                 JOIN source_units unit ON unit.id = lineage.source_unit_id
                 JOIN source_unit_inputs input
                   ON input.source_unit_id = unit.id
                  AND input.unit_revision_id = unit.current_revision_id
                WHERE lineage.document_id = ? AND lineage.is_current = 1
                ORDER BY input.recorded_at DESC, input.source_id, input.source_unit_id""",
            (document_id,),
        )
        return [_source_unit_input_from_row(row) for row in rows]

    async def find_source_unit_by_document_id(
        self,
        source_id: str,
        document_id: str,
        *,
        current_only: bool = False,
    ) -> SourceUnit | None:
        current_clause = " AND lineage.is_current = 1" if current_only else ""
        async with self.db.execute(
            f"""SELECT su.*
               FROM source_unit_document_lineage_history lineage
               JOIN source_units su ON su.id = lineage.source_unit_id
               WHERE lineage.source_id = ? AND lineage.document_id = ?{current_clause}
               ORDER BY lineage.is_current DESC, lineage.last_seen_at DESC, su.id
               LIMIT 1""",
            (source_id, document_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return SourceUnit(
            id=row["id"],
            source_id=row["source_id"],
            unit_type=row["unit_type"],
            provider_key=row["provider_key"],
            locator=json.loads(row["locator_json"] or "{}"),
        )

    async def list_source_unit_document_ids(
        self,
        source_unit_id: str,
    ) -> tuple[str, ...]:
        rows = await self.db.execute_fetchall(
            """SELECT document_id
               FROM source_unit_document_lineage_history
               WHERE source_unit_id = ?
               ORDER BY is_current DESC, last_seen_at DESC, document_id""",
            (source_unit_id,),
        )
        return tuple(str(row["document_id"]) for row in rows)

    async def list_current_source_unit_observation_ids(
        self,
        source_id: str,
    ) -> dict[str, tuple[str, ...]]:
        rows = await self.db.execute_fetchall(
            """SELECT su.id AS source_unit_id, so.id AS observation_id
               FROM source_units su
               LEFT JOIN source_observations so
                 ON so.source_unit_id = su.id AND so.current_revision_id IS NOT NULL
               WHERE su.source_id = ? AND su.current_revision_id IS NOT NULL
               ORDER BY su.id, so.id""",
            (source_id,),
        )
        result: dict[str, list[str]] = {}
        for row in rows:
            unit_id = str(row["source_unit_id"])
            result.setdefault(unit_id, [])
            if row["observation_id"] is not None:
                result[unit_id].append(str(row["observation_id"]))
        return {unit_id: tuple(ids) for unit_id, ids in result.items()}

    async def list_current_document_artifacts(self, source_id: str) -> tuple[tuple[str, dict[str, Any]], ...]:
        """The current binary Artifacts of the Source's current Documents, as (document id, metadata).

        Each row is one current Artifact Observation of the current Source Unit
        that holds the Document, with the metadata of its current revision.
        """
        rows = await self.db.execute_fetchall(
            """SELECT lineage.document_id AS document_id, revision.metadata_json AS metadata_json
               FROM source_unit_document_lineage_history lineage
               JOIN source_units su
                 ON su.id = lineage.source_unit_id AND su.current_revision_id IS NOT NULL
               JOIN source_observations so
                 ON so.source_unit_id = su.id AND so.observation_type = ?
               JOIN source_observation_revisions revision
                 ON revision.id = so.current_revision_id
               WHERE lineage.source_id = ? AND lineage.is_current = 1
               ORDER BY lineage.document_id, so.id""",
            (SOURCE_ARTIFACT_OBSERVATION_TYPE, source_id),
        )
        return tuple(
            (str(row["document_id"]), dict(json.loads(row["metadata_json"] or "{}")))
            for row in rows
        )

    async def list_current_source_units(
        self,
        source_id: str,
    ) -> tuple[SourceUnit, ...]:
        rows = await self.db.execute_fetchall(
            """SELECT su.*
               FROM source_units su
               WHERE su.source_id = ?
                 AND su.current_revision_id IS NOT NULL
                 AND EXISTS (
                     SELECT 1 FROM source_observations so
                     WHERE so.source_unit_id = su.id
                       AND so.current_revision_id IS NOT NULL
                 )
               ORDER BY su.id""",
            (source_id,),
        )
        return tuple(
            SourceUnit(
                id=row["id"],
                source_id=row["source_id"],
                unit_type=row["unit_type"],
                provider_key=row["provider_key"],
                locator=json.loads(row["locator_json"] or "{}"),
            )
            for row in rows
        )

    async def list_current_source_units_page(
        self,
        source_id: str,
        *,
        filters: SourceUnitInventoryFilter,
        cursor: str | None = None,
        limit: int = 200,
    ) -> SourceUnitInventoryPage:
        if limit < 1 or limit > 500:
            raise ValueError("source unit inventory limit must be between 1 and 500")
        conditions = [
            "su.source_id = ?",
            "su.current_revision_id IS NOT NULL",
            "EXISTS (SELECT 1 FROM source_observations so "
            "WHERE so.source_unit_id = su.id "
            "AND so.current_revision_id IS NOT NULL)",
        ]
        params: list[object] = [source_id]
        if filters.unit_type:
            conditions.append("su.unit_type = ?")
            params.append(filters.unit_type)
        for key, value in sorted(filters.locator_equals.items()):
            if not key.replace("_", "").isalnum():
                raise ValueError("source unit locator filter key is invalid")
            conditions.append("json_extract(su.locator_json, ?) = ?")
            params.extend((f"$.{key}", value))
        temporal_filters = (
            ("observed_from", "<=", filters.observed_from_lte),
            ("observed_to", ">=", filters.observed_to_gte),
            ("observed_to", "<", filters.observed_to_lt),
        )
        for key, operator, value in temporal_filters:
            if value is None:
                continue
            conditions.append(f"json_extract(su.locator_json, '$.{key}') {operator} ?")
            params.append(value)
        if cursor:
            conditions.append("su.id > ?")
            params.append(cursor)
        params.append(limit + 1)
        rows = await self.db.execute_fetchall(
            "SELECT su.* FROM source_units su WHERE " + " AND ".join(conditions) + " ORDER BY su.id LIMIT ?",
            tuple(params),
        )
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        units = tuple(
            SourceUnit(
                id=row["id"],
                source_id=row["source_id"],
                unit_type=row["unit_type"],
                provider_key=row["provider_key"],
                locator=json.loads(row["locator_json"] or "{}"),
            )
            for row in page_rows
        )
        return SourceUnitInventoryPage(
            units=units,
            next_cursor=units[-1].id if has_more and units else None,
        )

    async def list_current_observation_holders(
        self,
        source_id: str,
        *,
        observation_type: str,
        provider_keys: Collection[str],
        locator_equals: Mapping[str, str],
    ) -> tuple[tuple[str, SourceUnit], ...]:
        """The current Source Units holding a current Observation of this type under one of these provider keys.

        Each answer pairs the Observation's provider key with the Unit that
        holds it. ``locator_equals`` narrows the Observations by their
        locator, such as a message's conversation.
        """

        keys = sorted(set(provider_keys))
        locator_conditions = []
        locator_params: list[object] = []
        for key, value in sorted(locator_equals.items()):
            if not key.replace("_", "").isalnum():
                raise ValueError("source observation locator filter key is invalid")
            locator_conditions.append(" AND json_extract(so.locator_json, ?) = ?")
            locator_params.extend((f"$.{key}", value))
        holders: dict[tuple[str, str], SourceUnit] = {}
        for offset in range(0, len(keys), STORAGE_BIND_CHUNK_SIZE):
            chunk = keys[offset:offset + STORAGE_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            for row in await self.db.execute_fetchall(
                f"""SELECT so.provider_key AS observation_key, su.*
                   FROM source_observations so
                   JOIN source_units su ON su.id = so.source_unit_id
                   WHERE so.source_id = ? AND so.observation_type = ?
                     AND so.provider_key IN ({placeholders})
                     AND so.current_revision_id IS NOT NULL
                     AND su.current_revision_id IS NOT NULL{"".join(locator_conditions)}""",
                (source_id, observation_type, *chunk, *locator_params),
            ):
                holders[(str(row["observation_key"]), str(row["id"]))] = SourceUnit(
                    id=row["id"],
                    source_id=row["source_id"],
                    unit_type=row["unit_type"],
                    provider_key=row["provider_key"],
                    locator=json.loads(row["locator_json"] or "{}"),
                )
        return tuple((key, unit) for (key, _unit_id), unit in sorted(holders.items()))

    async def _assert_source_activity_fence_unlocked(
        self,
        source_id: str,
        source_activity: SourceActivityLease | None,
        *,
        now: datetime | None = None,
    ) -> None:
        if source_activity is None:
            return
        if source_activity.source_id != source_id:
            raise SourceActivityConflict("source activity fence source mismatch")
        source_lock = await self.db.execute(
            "UPDATE sources SET status = status WHERE id = ?",
            (source_id,),
        )
        if source_lock.rowcount != 1:
            raise SourceActivityConflict(f"Source not found: {source_id}")
        async with self.db.execute(
            """SELECT source_id, kind, capability, lease_until
               FROM source_activity_leases WHERE id = ?""",
            (source_activity.id,),
        ) as cursor:
            lease = await cursor.fetchone()
        if (
            lease is None
            or str(lease["source_id"]) != source_id
            or str(lease["kind"]) != source_activity.kind.value
            or lease["capability"] != source_activity.capability
            or str(lease["lease_until"]) <= _utc_iso(now)
        ):
            raise SourceActivityConflict(f"source activity fence is not current: {source_activity.id}")

    async def _acquire_source_activity_unlocked(
        self,
        *,
        activity_id: str,
        source_id: str,
        kind: SourceActivityKind,
        capability: str | None,
        lease_seconds: int,
        now: datetime | None = None,
    ) -> SourceActivityLease:
        if await self._vector_reindex_running_unlocked():
            raise SourceActivityConflict(
                f"{REINDEX_IN_PROGRESS}: no Source activity starts while the Memory vector index is rebuilt"
            )
        now = now or datetime.now(timezone.utc)
        now_iso = _utc_iso(now)
        lease_until = now + timedelta(seconds=max(1, lease_seconds))
        # Expiry removes admission authority. Purge stale rows while holding
        # the Source write boundary so a deterministic job/activity id can be
        # reacquired after a crash without colliding with its old primary key.
        await self.db.execute(
            "DELETE FROM source_activity_leases WHERE source_id = ? AND lease_until <= ?",
            (source_id, now_iso),
        )
        async with self.db.execute(
            """SELECT id, kind, capability, lease_until
               FROM source_activity_leases
               WHERE source_id = ? AND lease_until > ?
               ORDER BY created_at LIMIT 1""",
            (source_id, now_iso),
        ) as cursor:
            active = await cursor.fetchone()
        if active is not None and str(active["id"]) != activity_id:
            raise SourceActivityConflict(f"source activity already active: {active['id']} ({active['kind']})")
        if active is not None:
            if str(active["kind"]) != kind.value or active["capability"] != capability:
                raise SourceActivityConflict("source activity retry identity mismatch")
            await self.db.execute(
                "UPDATE source_activity_leases SET lease_until = ?, updated_at = ? WHERE id = ?",
                (_utc_iso(lease_until), now_iso, activity_id),
            )
        else:
            await self.db.execute(
                """INSERT INTO source_activity_leases (
                       id, source_id, kind, capability, lease_until,
                       created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    activity_id,
                    source_id,
                    kind.value,
                    capability,
                    _utc_iso(lease_until),
                    now_iso,
                    now_iso,
                ),
            )
        return SourceActivityLease(
            id=activity_id,
            source_id=source_id,
            kind=kind,
            capability=capability,
            lease_until=lease_until,
        )

    async def acquire_source_activity(
        self,
        *,
        activity_id: str,
        source_id: str,
        kind: SourceActivityKind,
        capability: str | None = None,
        lease_seconds: int = 900,
    ) -> SourceActivityLease:
        async with self._write_lock:
            try:
                source_lock = await self.db.execute(
                    "UPDATE sources SET status = status WHERE id = ?",
                    (source_id,),
                )
                if source_lock.rowcount != 1:
                    raise SourceActivityConflict(f"Source not found: {source_id}")
                lease = await self._acquire_source_activity_unlocked(
                    activity_id=activity_id,
                    source_id=source_id,
                    kind=kind,
                    capability=capability,
                    lease_seconds=lease_seconds,
                )
                await self.db.commit()
                return lease
            except Exception:
                await self.db.rollback()
                raise

    async def renew_source_activity(
        self,
        *,
        activity_id: str,
        capability: str | None = None,
        lease_seconds: int = 900,
    ) -> SourceActivityLease:
        now = datetime.now(timezone.utc)
        lease_until = now + timedelta(seconds=max(1, lease_seconds))
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE source_activity_leases
                   SET lease_until = ?, updated_at = ?
                   WHERE id = ? AND capability IS ? AND lease_until > ?""",
                (
                    _utc_iso(lease_until),
                    _utc_iso(now),
                    activity_id,
                    capability,
                    _utc_iso(now),
                ),
            )
            if cursor.rowcount != 1:
                await self.db.rollback()
                raise SourceActivityConflict(f"source activity lease is not current: {activity_id}")
            async with self.db.execute(
                "SELECT source_id, kind FROM source_activity_leases WHERE id = ?",
                (activity_id,),
            ) as read_cursor:
                row = await read_cursor.fetchone()
            await self.db.commit()
        assert row is not None
        return SourceActivityLease(
            id=activity_id,
            source_id=str(row["source_id"]),
            kind=SourceActivityKind(str(row["kind"])),
            capability=capability,
            lease_until=lease_until,
        )

    async def release_source_activity(
        self,
        *,
        activity_id: str,
        capability: str | None = None,
    ) -> bool:
        async with self._write_lock:
            cursor = await self.db.execute(
                "DELETE FROM source_activity_leases WHERE id = ? AND capability IS ?",
                (activity_id, capability),
            )
            await self.db.commit()
        return bool(cursor.rowcount)

    def _row_to_projection_scope_transition(self, row) -> ProjectionScopeTransition:
        d = dict(row)
        return ProjectionScopeTransition(
            id=d["id"],
            source_id=d["source_id"],
            previous_scope=json.loads(d["previous_scope_json"]),
            target_scope=json.loads(d["target_scope_json"]),
            status=ProjectionScopeTransitionStatus(d["status"]),
            predecessor_transition_id=d.get("predecessor_transition_id"),
            run_id=d.get("run_id"),
            error=d.get("error"),
            excluded_scopes_due=bool(d.get("excluded_scopes_due")),
            listed_count=d.get("listed_count"),
            created_at=d.get("created_at"),
            updated_at=d.get("updated_at"),
            completed_at=d.get("completed_at"),
        )

