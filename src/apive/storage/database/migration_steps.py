"""The data steps of schema migrations that SQL statements alone cannot express."""

from __future__ import annotations

import json
import logging
from datetime import datetime

from apive.models import (
    ContentItem,
)
from apive.sources.access import infer_legacy_source_access
from apive.sources.representation import (
    EvidenceProfileBackfillReport,
)
from apive.storage.memory_records.evidence import (
    evidence_context_association_id,
    relation_bundle_snapshot_audit,
)
from apive.storage.memory_records.source_derivation import (
    DERIVATION_INPUT_SUPERSEDED,
)
from apive.storage.vector_corpora import MEMORY_CORPUS, PASSAGE_CORPUS, collection_name_for


from apive.storage.database.migrations import (
    _REPLACED_PAGES_SOURCE_TYPE,
    _replaced_pages_site,
)
from apive.storage.database.rows import (
    _agent_session_source_id_for_owner,
    _legacy_agent_session_client,
    _now_iso,
)

logger = logging.getLogger(__name__)



class MigrationStepsMixin:
    """The ``Database`` methods of: the data steps of schema migrations that SQL statements alone cannot express."""

    async def _name_teams_units_as_conversation_units_unlocked(self) -> None:
        """Give each Teams Unit its conversation Unit Type, and each thread its root.

        Ids, provider keys and revisions stay, so no Unit is projected or
        extracted again.
        """

        from apive.source_adapters.teams import teams_unit_shape

        rows = await self.db.execute_fetchall(
            "SELECT id, provider_key, locator_json FROM source_units WHERE unit_type = 'teams_window'"
        )
        for row in rows:
            kind, thread_root_id = teams_unit_shape(str(row["provider_key"]))
            locator = json.loads(row["locator_json"] or "{}")
            if thread_root_id is not None:
                locator["thread_root_id"] = thread_root_id
            await self.db.execute(
                "UPDATE source_units SET unit_type = ?, locator_json = ? WHERE id = ?",
                (kind.value, json.dumps(locator, sort_keys=True), row["id"]),
            )

    async def _bound_teams_initial_history_unlocked(self) -> None:
        """Cut each stored Teams configuration's Initial History to the bound the Teams Gene accepts."""

        from apive.local_agent.source_contract import teams_config_within_history_bound

        rows = await self.db.execute_fetchall("SELECT id, config FROM sources WHERE type = 'teams'")
        for row in rows:
            try:
                config = json.loads(row["config"] or "{}")
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Teams source {row['id']} has invalid JSON config") from exc
            bounded = teams_config_within_history_bound(config) if isinstance(config, dict) else None
            if bounded is not None:
                await self.db.execute("UPDATE sources SET config = ? WHERE id = ?", (json.dumps(bounded), row["id"]))

    async def _name_jira_auth_modes_unlocked(self) -> None:
        """Write into each stored Jira configuration the authentication method it uses."""

        from apive.local_agent.source_contract import jira_config_with_auth_mode

        rows = await self.db.execute_fetchall("SELECT id, config FROM sources WHERE type = 'jira'")
        for row in rows:
            try:
                config = json.loads(row["config"] or "{}")
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Jira source {row['id']} has invalid JSON config") from exc
            named = jira_config_with_auth_mode(config) if isinstance(config, dict) else None
            if named is not None:
                await self.db.execute("UPDATE sources SET config = ? WHERE id = ?", (json.dumps(named), row["id"]))

    async def _retire_agent_session_sources_unlocked(self) -> None:
        """Retire every agent-session Source that is not retired, as Source deletion does.

        Each Source goes through the relational core of
        ``delete_source_cascade``, so its Memories without other Support are
        retired, history stays, and every retired Memory gets a
        ``source_deletion_vector_outbox`` row the lifecycle vector worker
        delivers once Apive runs. A Source with open work, such as an access
        change still queued, running or failed, stops the migration with an
        error naming the Source and how to resolve it; the migration then
        changes nothing.
        """

        rows = await self.db.execute_fetchall(
            "SELECT id FROM sources WHERE type = 'agent_session' AND status != 'retired' ORDER BY id"
        )
        for row in rows:
            source_id = str(row["id"])
            try:
                result = await self._retire_source_unlocked(source_id)
            except ValueError as exc:
                raise RuntimeError(
                    f"agent-session Source {source_id} cannot be retired: {exc}. Go back to the data as "
                    "it was before this upgrade, resolve that work with the previous Apive release, "
                    "delete the Source in the admin UI, then upgrade again"
                ) from exc
            logger.info(
                "Retired agent-session Source %s and %d of its Memories",
                source_id,
                len(result.retired_memory_ids),
            )

    async def _remove_replaced_pages_sources_unlocked(self) -> None:
        """Delete every Source of the type the documentation website replaced, as Source deletion does.

        Each Source goes through the relational core of
        ``delete_source_cascade``: its Memories without other Support are
        retired and removed from keyword search, history stays, and every
        retired Memory gets a ``source_deletion_vector_outbox`` row the
        lifecycle vector worker delivers once Apive runs. A sync run or
        local agent job the Source still had open is ended first, since no
        release can run it any more. A Source with an access change still
        queued, running or failed stops the migration with an error naming the
        Source and how to resolve it; the migration then changes nothing.
        The log names each removed Source and its site, so its owner can add
        the site again as a documentation website or a GitHub repository.
        """

        rows = await self.db.execute_fetchall(
            "SELECT id, name, config FROM sources WHERE type = ? AND status != 'retired' ORDER BY id",
            (_REPLACED_PAGES_SOURCE_TYPE,),
        )
        now = _now_iso()
        ended = "The documentation website type replaced this Source's type; the Source was removed."
        for row in rows:
            source_id = str(row["id"])
            await self.db.execute(
                """UPDATE source_sync_runs
                      SET status = 'failed', error_message = ?, completed_at = ?, updated_at = ?,
                          lease_owner = NULL, lease_expires_at = NULL
                    WHERE source_id = ? AND status IN ('pending', 'running')""",
                (ended, now, now, source_id),
            )
            await self.db.execute(
                """UPDATE local_agent_jobs
                      SET status = 'failed', last_error = ?, finished_at = ?, updated_at = ?,
                          lease_owner_user_id = NULL, leased_until = NULL
                    WHERE source_id = ? AND status IN ('queued', 'leased')""",
                (ended, now, now, source_id),
            )
            try:
                result = await self._retire_source_unlocked(source_id)
            except ValueError as exc:
                raise RuntimeError(
                    f"Source {source_id} ({row['name']}) cannot be removed: {exc}. Go back to the data as it was "
                    "before this upgrade, resolve that work with the previous Apive release, delete the Source "
                    "in the admin UI, then upgrade again"
                ) from exc
            logger.warning(
                "Removed the GitHub Pages Source %s (%s) for %s and %d of its Memories; add the site again as a "
                "documentation website, or as a GitHub repository when it needs a sign-in",
                source_id,
                row["name"],
                _replaced_pages_site(row["config"]),
                len(result.retired_memory_ids),
            )

    async def _migrate_agent_runtime_event_v3_unlocked(self) -> None:
        """Relax extraction-only lineage and preserve v2 events and assessments."""

        async with self.db.execute("PRAGMA table_info(agent_runtime_events)") as cursor:
            columns = {str(row[1]) async for row in cursor}
        if "operation_id" in columns:
            return
        await self.db.execute(
            """CREATE TABLE agent_runtime_events_v3 (
                event_id TEXT PRIMARY KEY, schema_version TEXT NOT NULL,
                operation_id TEXT, execution_id TEXT, contract_version TEXT,
                payload_hash TEXT, operation_input_hash TEXT, execution_owner_id TEXT,
                event_name TEXT NOT NULL, outcome TEXT NOT NULL, reason_code TEXT NOT NULL,
                occurred_at TEXT NOT NULL, deployment_revision TEXT,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                source_type TEXT NOT NULL, doc_id TEXT NOT NULL,
                source_unit_id TEXT NOT NULL, base_unit_revision_id TEXT,
                target_unit_revision_id TEXT NOT NULL, projection_run_id TEXT NOT NULL,
                derivation_id TEXT, batch_id TEXT, batch_attempt INTEGER,
                extraction_contract_version TEXT, operation TEXT, provider TEXT, model TEXT,
                prompt_hash TEXT, candidate_hash TEXT, observation_id TEXT,
                observation_revision_id TEXT, range_start INTEGER, range_end INTEGER,
                block_hash TEXT, quote_hash TEXT, quote_chars INTEGER,
                localization_mode TEXT, attempt_count INTEGER, duration_ms INTEGER,
                recovered INTEGER, incumbent_count INTEGER, relation_pair_count INTEGER,
                mutation_count INTEGER, review_count INTEGER, model_call_count INTEGER,
                retry_count INTEGER, fallback_count INTEGER, attempt_index INTEGER,
                structured_mode TEXT, schema_transport TEXT, requested_max_tokens INTEGER,
                terminal_category TEXT, error_code TEXT, finish_reason TEXT, stop_reason TEXT,
                provider_request_id TEXT, prompt_tokens INTEGER, completion_tokens INTEGER,
                total_tokens INTEGER, response_chars INTEGER, response_hash TEXT,
                validation_location TEXT, validation_rule TEXT, json_error_line INTEGER,
                json_error_column INTEGER, candidate_count INTEGER, rejected_count INTEGER,
                occurrence_count INTEGER NOT NULL DEFAULT 1, trace_id TEXT,
                span_id TEXT, trace_flags INTEGER
            )"""
        )
        await self.db.execute(
            """INSERT INTO agent_runtime_events_v3 (
                event_id, schema_version, event_name, outcome, reason_code, occurred_at,
                deployment_revision, source_id, source_type, doc_id, source_unit_id,
                target_unit_revision_id, projection_run_id, derivation_id, batch_id,
                batch_attempt, extraction_contract_version, operation, provider, model,
                prompt_hash, candidate_hash, observation_id, observation_revision_id,
                range_start, range_end, block_hash, quote_hash, quote_chars,
                localization_mode, attempt_count, retry_count, fallback_count,
                attempt_index, structured_mode, schema_transport, requested_max_tokens,
                terminal_category, error_code, finish_reason, stop_reason,
                provider_request_id, prompt_tokens, completion_tokens, total_tokens,
                response_chars, response_hash, validation_location, validation_rule,
                json_error_line, json_error_column, candidate_count, rejected_count,
                occurrence_count, trace_id, span_id, trace_flags
            ) SELECT
                event_id, schema_version, event_name, outcome, reason_code, occurred_at,
                deployment_revision, source_id, source_type, doc_id, source_unit_id,
                target_unit_revision_id, projection_run_id, derivation_id, batch_id,
                batch_attempt, extraction_contract_version, operation, provider, model,
                prompt_hash, candidate_hash, observation_id, observation_revision_id,
                range_start, range_end, block_hash, quote_hash, quote_chars,
                localization_mode, attempt_count, retry_count, fallback_count,
                attempt_index, structured_mode, schema_transport, requested_max_tokens,
                terminal_category, error_code, finish_reason, stop_reason,
                provider_request_id, prompt_tokens, completion_tokens, total_tokens,
                response_chars, response_hash, validation_location, validation_rule,
                json_error_line, json_error_column, candidate_count, rejected_count,
                occurrence_count, trace_id, span_id, trace_flags
            FROM agent_runtime_events"""
        )
        async with self.db.execute("PRAGMA table_info(agent_assessments)") as cursor:
            assessment_columns = {str(row[1]) async for row in cursor}
        supports_offline = "target_result_id" in assessment_columns
        await self.db.execute(
            """CREATE TABLE agent_assessments_v3 (
                assessment_id TEXT PRIMARY KEY, schema_version TEXT NOT NULL,
                target_event_id TEXT REFERENCES agent_runtime_events_v3(event_id) ON DELETE CASCADE,
                target_result_id TEXT REFERENCES agent_evaluation_results(result_id) ON DELETE CASCADE,
                criterion TEXT NOT NULL, status TEXT NOT NULL
                    CHECK (status IN ('completed', 'failed')),
                label TEXT CHECK (label IN ('pass', 'fail', 'needs_review')),
                reason_code TEXT NOT NULL, annotator_kind TEXT NOT NULL
                    CHECK (annotator_kind IN ('code', 'llm', 'human')),
                evaluator_name TEXT NOT NULL, evaluator_version TEXT NOT NULL,
                annotator_id TEXT,
                content_policy_id TEXT
                    REFERENCES agent_evaluation_content_policies(content_policy_id),
                created_at TEXT NOT NULL, occurrence_count INTEGER NOT NULL DEFAULT 1,
                CHECK ((target_event_id IS NOT NULL) != (target_result_id IS NOT NULL))
            )"""
        )
        supports_human_provenance = {
            "annotator_id",
            "content_policy_id",
        }.issubset(assessment_columns)
        await self.db.execute(
            """INSERT INTO agent_assessments_v3 (
                    assessment_id, schema_version, target_event_id, target_result_id,
                    criterion, status, label, reason_code, annotator_kind,
                    evaluator_name, evaluator_version, annotator_id, content_policy_id,
                    created_at, occurrence_count
                ) SELECT assessment_id, schema_version, target_event_id, """
            + ("target_result_id" if supports_offline else "NULL")
            + """, criterion, status, label, reason_code, annotator_kind,
                    evaluator_name, evaluator_version, """
            + ("annotator_id, content_policy_id" if supports_human_provenance else "NULL, NULL")
            + """, created_at, occurrence_count
                FROM agent_assessments"""
        )
        await self.db.execute("DROP TABLE agent_assessments")
        await self.db.execute("DROP TABLE agent_runtime_events")
        await self.db.execute(
            "ALTER TABLE agent_runtime_events_v3 RENAME TO agent_runtime_events"
        )
        await self.db.execute(
            "ALTER TABLE agent_assessments_v3 RENAME TO agent_assessments"
        )
        for sql in (
            "CREATE INDEX idx_agent_runtime_time ON agent_runtime_events(occurred_at, event_id)",
            "CREATE INDEX idx_agent_runtime_source_time ON agent_runtime_events(source_id, occurred_at, event_id)",
            "CREATE INDEX idx_agent_runtime_type_reason ON agent_runtime_events(event_name, reason_code, occurred_at)",
            "CREATE INDEX idx_agent_assessment_event ON agent_assessments(target_event_id, assessment_id)",
            "CREATE INDEX idx_agent_assessment_result ON agent_assessments(target_result_id, assessment_id)",
            "CREATE INDEX idx_agent_assessment_criterion ON agent_assessments(criterion, label, created_at)",
        ):
            await self.db.execute(sql)

    async def _classify_jira_changelog_revisions_unlocked(self) -> int:
        """Give every stored Jira changelog revision the semantic class its content has."""

        from apive.source_adapters.jira import changelog_semantic_class as jira_changelog_semantic_class

        rows = await self.db.execute_fetchall(
            """SELECT sor.id, sor.content, sor.metadata_json
                 FROM source_observation_revisions sor
                 JOIN source_observations so ON so.id = sor.observation_id
                 JOIN source_units su ON su.id = so.source_unit_id
                WHERE so.observation_type = 'changelog'
                  AND su.unit_type = 'jira_issue'
                  AND json_extract(sor.metadata_json, '$.semantic_class') IS NULL
                ORDER BY sor.id"""
        )
        for row in rows:
            history = json.loads(str(row["content"]))
            metadata = json.loads(str(row["metadata_json"] or "{}"))
            metadata["semantic_class"] = jira_changelog_semantic_class(history)
            await self.db.execute(
                "UPDATE source_observation_revisions SET metadata_json = ? WHERE id = ?",
                (json.dumps(metadata, sort_keys=True), row["id"]),
            )
        return len(rows)

    async def _supersede_stored_input_reprocess_derivations_unlocked(self) -> int:
        """End unapplied derivations that a reprocess staged; their input may predate the committed revision."""

        cursor = await self.db.execute(
            """UPDATE source_derivation_attempts
                  SET status = 'superseded', terminal_reason_code = ?, updated_at = ?
                WHERE status IN ('pending', 'retryable_failure', 'completed')
                  AND json_extract(context_payload_json, '$.support_without_baseline') = 1""",
            (DERIVATION_INPUT_SUPERSEDED, _now_iso()),
        )
        return cursor.rowcount

    async def _deactivate_context_without_declared_reply_unlocked(self) -> int:
        """Deactivate Context whose Observation the Evidence Unit's Primary does not answer.

        The association is the mutable current Context projection; its Evidence
        Reference and the supporting Evidence Unit stay as they are.
        """

        now = _now_iso()
        cursor = await self.db.execute(
            """UPDATE evidence_context_associations
                  SET active = 0, removed_at = ?, updated_at = ?
                WHERE active = 1
                  AND NOT EXISTS (
                      SELECT 1
                        FROM evidence_references context_reference
                        JOIN evidence_references primary_reference
                          ON primary_reference.evidence_unit_id = evidence_context_associations.evidence_unit_id
                         AND primary_reference.role = 'primary'
                        JOIN source_projection_relations reply
                          ON reply.relation_type = 'replies_to'
                         AND reply.from_id = primary_reference.observation_id
                         AND reply.to_id = context_reference.observation_id
                       WHERE context_reference.id = evidence_context_associations.evidence_reference_id
                  )""",
            (now, now),
        )
        return cursor.rowcount

    async def _remove_source_activity_epoch_unlocked(self) -> int:
        """Supersede derivations staged with a Source activity epoch and drop the epoch columns.

        The context identity of such a derivation includes the epoch, so it can
        no longer commit. An incremental sync derives its Unit again; a reprocess
        or full sync is requested again by an operator.
        """

        cursor = await self.db.execute(
            """UPDATE source_derivation_attempts
                  SET status = 'superseded', terminal_reason_code = ?, updated_at = ?
                WHERE status IN ('pending', 'retryable_failure', 'completed')
                  AND json_type(context_payload_json, '$.source_activity_epoch') IS NOT NULL""",
            (DERIVATION_INPUT_SUPERSEDED, _now_iso()),
        )
        await self._drop_columns_if_present_unlocked("sources", "activity_epoch")
        await self._drop_columns_if_present_unlocked("source_activity_leases", "epoch")
        await self._drop_columns_if_present_unlocked("source_sync_snapshot_manifests", "source_activity_epoch")
        return cursor.rowcount

    async def _move_stored_input_to_source_units_unlocked(self) -> int:
        """Give each current Unit the stored input its own Source wrote to the Document row.

        A Unit whose Document row another Source wrote last gets no input: a
        rediscovering Source reads the provider on reprocess, and every Source
        records input with its next committed revision.
        """

        async with self.db.execute("PRAGMA table_info(documents)") as cursor:
            document_columns = {str(row[1]) async for row in cursor}
        stored_input_columns = ("raw_content_uri", "raw_content_type", "normalized_content_uri", "pdf_content_uri")
        if not set(stored_input_columns) <= document_columns:
            return 0
        rows = await self.db.execute_fetchall(
            """SELECT unit.id AS source_unit_id, unit.source_id, unit.current_revision_id,
                      d.doc_id, d.source_url, d.title, d.space_or_project, d.author,
                      d.last_modified, d.labels, d.version, d.content_hash, d.item_extra_json,
                      d.raw_content_uri, d.raw_content_type, d.normalized_content_uri,
                      d.pdf_content_uri, d.updated_at
                 FROM source_units unit
                 JOIN source_unit_document_lineage_history lineage
                   ON lineage.source_unit_id = unit.id AND lineage.is_current = 1
                 JOIN documents d
                   ON d.doc_id = lineage.document_id AND d.source = unit.source_id
                WHERE unit.current_revision_id IS NOT NULL
                  AND (d.raw_content_uri IS NOT NULL OR d.normalized_content_uri IS NOT NULL
                       OR d.pdf_content_uri IS NOT NULL)
                ORDER BY unit.id"""
        )
        now = _now_iso()
        for row in rows:
            raw_content_type = str(row["raw_content_type"] or "application/octet-stream")
            item = ContentItem(
                item_id=str(row["doc_id"]),
                title=str(row["title"]),
                source_url=str(row["source_url"]),
                last_modified=datetime.fromisoformat(str(row["last_modified"])),
                content_type=raw_content_type,
                space_or_project=str(row["space_or_project"]),
                version=str(row["version"]),
                author=row["author"],
                labels=json.loads(row["labels"] or "[]"),
                extra=json.loads(row["item_extra_json"] or "{}"),
            )
            await self.db.execute(
                """INSERT OR IGNORE INTO source_unit_inputs (
                       source_unit_id, source_id, document_id, unit_revision_id, item_json,
                       raw_content_uri, raw_content_type, raw_content_sha256,
                       normalized_content_uri, normalized_content_hash, pdf_content_uri, recorded_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)""",
                (
                    row["source_unit_id"],
                    row["source_id"],
                    row["doc_id"],
                    row["current_revision_id"],
                    json.dumps(item.to_payload(), sort_keys=True),
                    row["raw_content_uri"],
                    raw_content_type,
                    row["normalized_content_uri"],
                    row["content_hash"],
                    row["pdf_content_uri"],
                    row["updated_at"] or now,
                ),
            )
        for column_name in stored_input_columns:
            await self.db.execute(f"ALTER TABLE documents DROP COLUMN {column_name}")
        return len(rows)

    async def _backfill_evidence_context_associations_unlocked(self) -> None:
        rows = await self.db.execute_fetchall(
            """SELECT evidence_unit_id, evidence_reference_id, created_at
               FROM evidence_context_migration_map
               ORDER BY evidence_unit_id, evidence_reference_id"""
        )
        for row in rows:
            association_id = evidence_context_association_id(
                str(row["evidence_unit_id"]),
                str(row["evidence_reference_id"]),
            )
            await self.db.execute(
                """INSERT INTO evidence_context_associations (
                       id, evidence_unit_id, evidence_reference_id, active,
                       created_at, updated_at, removed_at
                   ) VALUES (?, ?, ?, 1, ?, ?, NULL)""",
                (
                    association_id,
                    row["evidence_unit_id"],
                    row["evidence_reference_id"],
                    row["created_at"],
                    row["created_at"],
                ),
            )
        await self.db.execute("DROP TABLE evidence_context_migration_map")

    async def backfill_evidence_representation_profiles(self) -> EvidenceProfileBackfillReport:
        """Classify legacy revisions from their adapter-owned stored contract."""

        async with self._write_lock:
            report = await self._backfill_evidence_representation_profiles_unlocked()
            await self.db.commit()
            return report

    async def _backfill_evidence_representation_profiles_unlocked(
        self,
    ) -> EvidenceProfileBackfillReport:
        from apive.sources.representation import (
            legacy_representation_profile_for_observation_contract,
        )

        async with self.db.execute(
            """SELECT sor.id, s.type AS source_type, so.observation_type,
                      sor.profile_name, sor.profile_version, sor.coordinate_space
                 FROM source_observation_revisions sor
                 JOIN source_observations so ON so.id = sor.observation_id
                 JOIN sources s ON s.id = so.source_id
                WHERE sor.profile_name IS NULL
                   OR sor.profile_version IS NULL
                   OR sor.coordinate_space IS NULL
                ORDER BY sor.id"""
        ) as cursor:
            rows = [dict(row) async for row in cursor]

        backfilled = 0
        unresolved: list[str] = []
        for row in rows:
            if any(row[key] is not None for key in ("profile_name", "profile_version", "coordinate_space")):
                unresolved.append(str(row["id"]))
                continue
            profile = legacy_representation_profile_for_observation_contract(
                source_type=str(row["source_type"]),
                observation_type=str(row["observation_type"]),
            )
            if profile is None:
                unresolved.append(str(row["id"]))
                continue
            update_cursor = await self.db.execute(
                """UPDATE source_observation_revisions
                      SET profile_name = ?, profile_version = ?, coordinate_space = ?,
                          representation_schema_name = ?, representation_schema_version = ?
                    WHERE id = ?
                      AND profile_name IS NULL
                      AND profile_version IS NULL
                      AND coordinate_space IS NULL""",
                (
                    profile.name,
                    profile.version,
                    profile.coordinate_space.value,
                    profile.schema_name,
                    profile.schema_version,
                    row["id"],
                ),
            )
            if update_cursor.rowcount == 1:
                backfilled += 1
            else:
                unresolved.append(str(row["id"]))

        return EvidenceProfileBackfillReport(
            scanned_revision_count=len(rows),
            backfilled_revision_count=backfilled,
            unresolved_revision_ids=tuple(unresolved),
        )

    async def _split_vector_index_collections_unlocked(self) -> None:
        """Move each vector index's collection and counts into its Memory row, and name its passage collection."""
        async with self.db.execute("PRAGMA table_info(vector_indexes)") as cursor:
            columns = {str(row[1]) async for row in cursor}
        if "collection_name" not in columns:
            return
        await self.db.execute(
            """INSERT OR IGNORE INTO vector_index_collections
                   (index_id, corpus, collection_name, item_count, vector_count)
               SELECT id, ?, collection_name, memory_count, vector_count FROM vector_indexes""",
            (MEMORY_CORPUS,),
        )
        async with self.db.execute("SELECT id, fingerprint, adopted FROM vector_indexes") as cursor:
            indexes = [(str(row["id"]), str(row["fingerprint"]), bool(row["adopted"])) async for row in cursor]
        await self.db.executemany(
            """INSERT OR IGNORE INTO vector_index_collections (index_id, corpus, collection_name, vector_count)
               VALUES (?, ?, ?, 0)""",
            [
                (index_id, PASSAGE_CORPUS, collection_name_for(PASSAGE_CORPUS, fingerprint, adopted=adopted))
                for index_id, fingerprint, adopted in indexes
            ],
        )
        await self._drop_columns_if_present_unlocked("vector_indexes", "collection_name", "memory_count", "vector_count")

    async def _drop_columns_if_present_unlocked(self, table: str, *column_names: str) -> None:
        """Drop columns that a database created before their removal still has."""
        async with self.db.execute(f"PRAGMA table_info({table})") as cursor:
            table_columns = {str(row[1]) async for row in cursor}
        for column_name in column_names:
            if column_name in table_columns:
                await self.db.execute(f"ALTER TABLE {table} DROP COLUMN {column_name}")

    async def _migrate_source_access_policy_unlocked(self) -> None:
        """Materialize legacy Source access without guessing.

        Existing Memory visibility is the effective pre-migration policy. An
        empty configured Source preserves the old workspace writer behavior.
        Coding-session Sources are private here and are partitioned by owner in
        migration 45. Missing ownership or mixed historical access stops the
        migration so operators can repair the data explicitly.
        """

        async with self.db.execute("SELECT * FROM sources ORDER BY id") as cursor:
            sources = [dict(row) async for row in cursor]

        for source in sources:
            source_id = str(source["id"])
            explicit_owner = str(source.get("owner_user_id") or "").strip()
            explicit_policy = str(source.get("access_policy") or "").strip()
            explicit_state = str(source.get("access_state") or "").strip()
            if explicit_policy or explicit_owner or explicit_state:
                if (
                    explicit_policy not in {"private", "workspace"}
                    or not explicit_owner
                    or explicit_state not in {"active", "changing", "orphaned_private"}
                ):
                    raise RuntimeError(f"source access metadata is incomplete or invalid: {source_id}")
                continue

            if str(source.get("type") or "") == "agent_session" and not (
                str(source.get("created_by_user_id") or "").strip()
                or str(source.get("execution_owner_user_id") or "").strip()
            ):
                # Pre-access coding Sources were shared per client and may not
                # have Source-level provenance. Migration 45 derives their
                # owners from receipt and Memory provenance before partitioning
                # them into private per-owner Sources.
                continue

            async with self.db.execute(
                """SELECT DISTINCT m.visibility, m.owner_user_id
                     FROM memories m
                     JOIN memory_sources ms ON ms.memory_id = m.id
                    WHERE ms.source_id = ? AND m.status = 'active'""",
                (source_id,),
            ) as cursor:
                access_rows = [dict(row) async for row in cursor]
            try:
                policy_value, owner_user_id = infer_legacy_source_access(
                    source_id=source_id,
                    source_type=str(source.get("type") or ""),
                    provenance_owner_user_id=(
                        source.get("created_by_user_id") or source.get("execution_owner_user_id")
                    ),
                    memory_access=((str(row.get("visibility") or ""), row.get("owner_user_id")) for row in access_rows),
                )
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
            policy = policy_value.value

            await self.db.execute(
                """UPDATE sources
                      SET owner_user_id = ?, access_policy = ?, access_state = 'active'
                    WHERE id = ?""",
                (owner_user_id, policy, source_id),
            )

    async def _partition_legacy_agent_session_sources_unlocked(self) -> None:
        """Split pre-access coding Sources into one private Source per owner.

        This is an explicit one-time migration. Runtime reads never infer an owner
        or fall back to a legacy shared Source.
        """

        async with self.db.execute("SELECT * FROM sources WHERE type = 'agent_session' ORDER BY id") as cursor:
            legacy_sources = [dict(row) async for row in cursor]

        for source in legacy_sources:
            source_id = str(source["id"])
            source_owner = str(source.get("owner_user_id") or "").strip()
            config = json.loads(source.get("config") or "{}")
            client = str(config.get("client") or "").strip()
            if not client:
                async with self.db.execute(
                    "SELECT client FROM documents WHERE source = ? AND client IS NOT NULL LIMIT 1",
                    (source_id,),
                ) as cursor:
                    client_row = await cursor.fetchone()
                client = str(client_row["client"] if client_row else "").strip()
            if not client:
                client = _legacy_agent_session_client(source_id)
            if not client:
                raise RuntimeError(f"cannot partition legacy agent-session source without client: {source_id}")
            if source_owner and source_id == _agent_session_source_id_for_owner(client, source_owner):
                continue

            async with self.db.execute(
                """SELECT d.doc_id,
                          NULLIF(json_extract(r.metadata, '$.user_id'), '') AS receipt_owner_user_id
                   FROM documents d
                   LEFT JOIN agent_session_receipts r ON r.doc_id = d.doc_id
                   WHERE d.source = ?""",
                (source_id,),
            ) as cursor:
                document_rows = [dict(row) async for row in cursor]

            document_owners: dict[str, str] = {}
            for document in document_rows:
                doc_id = str(document["doc_id"])
                owner = str(document.get("receipt_owner_user_id") or "").strip()
                if not owner:
                    async with self.db.execute(
                        """SELECT DISTINCT m.owner_user_id
                           FROM memory_sources ms
                           JOIN memories m ON m.id = ms.memory_id
                           WHERE ms.doc_id = ? AND m.owner_user_id IS NOT NULL""",
                        (doc_id,),
                    ) as cursor:
                        memory_owners = {
                            str(row["owner_user_id"] or "").strip()
                            async for row in cursor
                            if str(row["owner_user_id"] or "").strip()
                        }
                    if len(memory_owners) > 1:
                        raise RuntimeError(f"agent-session document has multiple owners during migration: {doc_id}")
                    owner = next(iter(memory_owners), source_owner)
                if not owner:
                    raise RuntimeError(f"cannot partition legacy agent-session document without an owner: {doc_id}")
                document_owners[doc_id] = owner

            owners = {owner for owner in document_owners.values() if owner}
            async with self.db.execute(
                "SELECT DISTINCT owner_user_id FROM agent_concepts WHERE source_id = ?",
                (source_id,),
            ) as cursor:
                async for row in cursor:
                    owner = str(row["owner_user_id"]).strip()
                    if owner:
                        owners.add(owner)
            async with self.db.execute(
                "SELECT DISTINCT owner_user_id FROM evidence_units WHERE source_id = ? AND owner_user_id IS NOT NULL",
                (source_id,),
            ) as cursor:
                async for row in cursor:
                    owner = str(row["owner_user_id"]).strip()
                    if owner:
                        owners.add(owner)
            if source_owner:
                owners.add(source_owner)
            if not owners:
                raise RuntimeError(f"cannot partition legacy agent-session source without owner evidence: {source_id}")

            for owner in sorted(owners):
                target_source_id = _agent_session_source_id_for_owner(client, owner)
                target_config = dict(config)
                target_config["client"] = client
                await self.db.execute(
                    """INSERT INTO sources (
                           id, type, name, config, status, last_sync, doc_count,
                           project_binding, created_by_user_id, owner_user_id,
                           access_policy, access_state, execution_owner_user_id,
                           sync_schedule_enabled, sync_schedule_interval_minutes,
                           sync_schedule_next_at, sync_schedule_updated_at, created_at
                       ) VALUES (?, 'agent_session', ?, ?, ?, ?, ?, ?, ?, ?,
                                 'private', 'active', ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO NOTHING""",
                    (
                        target_source_id,
                        source["name"],
                        json.dumps(target_config, sort_keys=True),
                        source["status"],
                        source.get("last_sync"),
                        source.get("doc_count", 0),
                        source.get("project_binding"),
                        owner,
                        owner,
                        owner,
                        source.get("sync_schedule_enabled", 0),
                        source.get("sync_schedule_interval_minutes", 1440),
                        source.get("sync_schedule_next_at"),
                        source.get("sync_schedule_updated_at"),
                        source.get("created_at") or _now_iso(),
                    ),
                )
                owned_doc_ids = [doc_id for doc_id, doc_owner in document_owners.items() if doc_owner == owner]
                for doc_id in owned_doc_ids:
                    await self.db.execute(
                        "UPDATE documents SET source = ? WHERE doc_id = ?",
                        (target_source_id, doc_id),
                    )
                    await self.db.execute(
                        "UPDATE agent_session_receipts SET source_id = ? WHERE doc_id = ?",
                        (target_source_id, doc_id),
                    )
                    await self.db.execute(
                        "UPDATE memory_sources SET source_id = ? WHERE doc_id = ?",
                        (target_source_id, doc_id),
                    )
                await self.db.execute(
                    """UPDATE agent_concepts
                       SET source_id = ?, visibility = 'private'
                       WHERE source_id = ? AND owner_user_id = ?""",
                    (target_source_id, source_id, owner),
                )
                await self.db.execute(
                    """UPDATE evidence_units
                       SET source_id = ?, visibility = 'private', owner_user_id = ?,
                           access_context_hash = NULL
                       WHERE source_id = ? AND owner_user_id = ?""",
                    (target_source_id, owner, source_id, owner),
                )
                await self.db.execute(
                    """UPDATE local_agent_jobs SET source_id = ?
                       WHERE source_id = ? AND execution_owner_user_id = ?""",
                    (target_source_id, source_id, owner),
                )
                await self.db.execute(
                    """INSERT OR IGNORE INTO source_subscriptions
                       SELECT ?, user_id, enabled, created_at, updated_at
                       FROM source_subscriptions WHERE source_id = ? AND user_id = ?""",
                    (target_source_id, source_id, owner),
                )
                await self.db.execute(
                    """INSERT OR IGNORE INTO source_list_pins
                       SELECT ?, user_id, pinned_at
                       FROM source_list_pins WHERE source_id = ? AND user_id = ?""",
                    (target_source_id, source_id, owner),
                )
                await self.db.execute(
                    """UPDATE memories
                       SET visibility = 'private', owner_user_id = ?
                       WHERE id IN (
                           SELECT ms.memory_id FROM memory_sources ms
                           WHERE ms.source_id = ?
                       )
                         AND NOT EXISTS (
                           SELECT 1
                           FROM memory_sources other_ms
                           JOIN sources other_s ON other_s.id = other_ms.source_id
                           WHERE other_ms.memory_id = memories.id
                             AND (
                               other_s.access_policy = 'workspace'
                               OR other_s.owner_user_id <> ?
                             )
                         )""",
                    (owner, target_source_id, owner),
                )

            await self.db.execute(
                "DELETE FROM source_subscriptions WHERE source_id = ?",
                (source_id,),
            )
            await self.db.execute(
                "DELETE FROM source_list_pins WHERE source_id = ?",
                (source_id,),
            )
            async with self.db.execute(
                """SELECT
                       (SELECT COUNT(*) FROM documents WHERE source = ?) +
                       (SELECT COUNT(*) FROM memory_sources WHERE source_id = ?) +
                       (SELECT COUNT(*) FROM evidence_units WHERE source_id = ?) +
                       (SELECT COUNT(*) FROM agent_concepts WHERE source_id = ?) +
                       (SELECT COUNT(*) FROM local_agent_jobs WHERE source_id = ?) AS remaining""",
                (source_id, source_id, source_id, source_id, source_id),
            ) as cursor:
                remaining_row = await cursor.fetchone()
            if int(remaining_row["remaining"] if remaining_row else 0) != 0:
                raise RuntimeError(f"legacy agent-session source was not fully partitioned: {source_id}")
            await self.db.execute("DELETE FROM sources WHERE id = ?", (source_id,))

    async def _assert_memory_source_ids_resolved(self) -> None:
        """Fail startup when exact source-id provenance cannot be trusted."""

        async with self.db.execute(
            "SELECT COUNT(*) AS total FROM memory_sources WHERE source_id IS NULL OR source_id = ''"
        ) as cursor:
            row = await cursor.fetchone()
        unresolved = int(row["total"] if row else 0)
        if unresolved:
            raise RuntimeError(
                "memory_sources contains rows without source_id after migration: "
                f"{unresolved}. Repair source provenance before starting Apive."
            )

    async def _backfill_relation_run_snapshot_audit(self) -> None:
        """Backfill immutable retry snapshot hashes for pre-hardening relation runs."""

        async with self.db.execute("SELECT id, audit_json FROM relation_runs") as cursor:
            rows = [row async for row in cursor]
        for row in rows:
            run_id = row["id"]
            audit = json.loads(row["audit_json"] or "{}")
            candidates = await self._get_relation_candidates_unlocked(run_id)
            relations = await self._get_relation_run_relations_unlocked(run_id)
            snapshot_audit = relation_bundle_snapshot_audit(candidates=candidates, relations=relations)
            changed = False
            for key, value in snapshot_audit.items():
                existing = audit.get(key)
                if existing is not None and existing != value:
                    raise RuntimeError(
                        "relation_run_id collision for "
                        f"{run_id}: committed audit does not match stored relation snapshot ({key})"
                    )
                if existing is None:
                    audit[key] = value
                    changed = True
            if changed:
                await self.db.execute(
                    "UPDATE relation_runs SET audit_json = ? WHERE id = ?",
                    (json.dumps(audit, sort_keys=True), run_id),
                )

