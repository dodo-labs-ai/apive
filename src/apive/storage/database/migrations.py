"""The schema migrations of the SQLite database and the errors of an upgrade."""

from __future__ import annotations

import json
import logging
from typing import Collection, Sequence

from apive.models import (
    SHARED_PROJECT_KEY,
    UNSORTED_PROJECT_KEY,
)
from apive.storage.passages import SOURCE_PASSAGE_STATEMENTS
from apive.storage.recovery_points import (
    UpgradeError,
)



logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Migrations - empty for v1; start from v2 onwards.
# Each entry: (version, description, [sql_statements])
#
# A migration applies in one transaction together with the row that records
# it: it either commits whole or leaves the database as it was, and a start
# after a failure or an interruption applies it again from the beginning.
# ---------------------------------------------------------------------------

MIGRATIONS: Sequence[tuple[int, str, list[str]]] = [
    (
        1,
        "Add tags column to entities, deprecate entity_type",
        [
            "ALTER TABLE entities ADD COLUMN tags TEXT NOT NULL DEFAULT '[]'",
            "UPDATE entities SET tags = json_array(entity_type) WHERE tags = '[]'",
            "DROP INDEX IF EXISTS idx_entities_type",
        ],
    ),
    (
        2,
        "Add memory_contradictions table",
        [
            """CREATE TABLE IF NOT EXISTS memory_contradictions (
            memory_id_a TEXT NOT NULL REFERENCES memories(id),
            memory_id_b TEXT NOT NULL REFERENCES memories(id),
            classification TEXT NOT NULL,
            resolution TEXT DEFAULT 'pending',
            detected_at TEXT NOT NULL DEFAULT (datetime('now')),
            resolved_at TEXT,
            reason TEXT,
            PRIMARY KEY (memory_id_a, memory_id_b)
        )""",
        ],
    ),
    (
        3,
        "Add lean memory lifecycle metadata",
        [
            "ALTER TABLE memories ADD COLUMN retirement_reason TEXT",
            "ALTER TABLE memories ADD COLUMN retired_at TEXT",
            "ALTER TABLE memories ADD COLUMN superseded_at TEXT",
            "ALTER TABLE memories ADD COLUMN replacement_reason TEXT",
            "UPDATE memories SET status = 'retired' WHERE status = 'decayed'",
        ],
    ),
    (
        4,
        "Add agent session receipt lineage",
        [
            """CREATE TABLE IF NOT EXISTS agent_session_receipts (
            doc_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            client TEXT NOT NULL,
            session_id TEXT NOT NULL,
            trigger TEXT NOT NULL,
            workspace TEXT NOT NULL,
            repo TEXT,
            branch TEXT,
            commit_sha TEXT,
            history_window_kind TEXT NOT NULL,
            history_window_start TEXT,
            history_window_end TEXT,
            submitted_at TEXT NOT NULL,
            document_hash TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            document_uri TEXT NOT NULL,
            metadata TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL
        )""",
            "CREATE INDEX IF NOT EXISTS idx_agent_session_receipts_session ON agent_session_receipts(session_id)",
            "CREATE INDEX IF NOT EXISTS idx_agent_session_receipts_source ON agent_session_receipts(source_id)",
        ],
    ),
    (
        5,
        "Add memory_reviews table for human-gated lifecycle decisions",
        [
            """CREATE TABLE IF NOT EXISTS memory_reviews (
            id                              TEXT PRIMARY KEY,
            kind                            TEXT NOT NULL,
            status                          TEXT NOT NULL,
            incumbent_memory_id             TEXT NOT NULL REFERENCES memories(id),
            challenger_memory_id            TEXT NOT NULL REFERENCES memories(id),
            reason                          TEXT,
            review_note                     TEXT,
            reviewer                        TEXT,
            expected_incumbent_updated_at   TEXT,
            expected_challenger_updated_at  TEXT,
            replacement_kind                TEXT NOT NULL DEFAULT 'supersession',
            created_at                      TEXT NOT NULL,
            resolved_at                     TEXT
        )""",
            "CREATE INDEX IF NOT EXISTS idx_memory_reviews_status ON memory_reviews(status)",
            "CREATE INDEX IF NOT EXISTS idx_memory_reviews_incumbent ON memory_reviews(incumbent_memory_id)",
            "CREATE INDEX IF NOT EXISTS idx_memory_reviews_challenger ON memory_reviews(challenger_memory_id)",
        ],
    ),
    (
        6,
        "Add provenance support ownership kind",
        [
            "ALTER TABLE memory_sources ADD COLUMN support_kind TEXT NOT NULL DEFAULT 'extracted'",
            "CREATE INDEX IF NOT EXISTS idx_memory_sources_doc_kind ON memory_sources(doc_id, support_kind)",
        ],
    ),
    (
        7,
        "Add memory audit event ledger",
        [
            """CREATE TABLE IF NOT EXISTS memory_audit_events (
            event_id          TEXT PRIMARY KEY,
            operation_id      TEXT NOT NULL,
            parent_event_id   TEXT,
            occurred_at       TEXT NOT NULL,
            actor_type        TEXT,
            actor_id          TEXT,
            run_id            TEXT,
            trace_id          TEXT,
            source_id         TEXT,
            doc_id            TEXT,
            memory_id         TEXT,
            candidate_id      TEXT,
            review_id         TEXT,
            support_kind      TEXT,
            event_type        TEXT NOT NULL,
            decision          TEXT,
            reason            TEXT,
            payload_class     TEXT,
            before_snapshot   TEXT,
            after_snapshot    TEXT,
            evidence_refs     TEXT NOT NULL DEFAULT '[]',
            model             TEXT,
            prompt_hash       TEXT,
            config_hash       TEXT,
            thresholds        TEXT,
            status            TEXT NOT NULL,
            payload           TEXT NOT NULL DEFAULT '{}',
            error             TEXT
        )""",
            "CREATE INDEX IF NOT EXISTS idx_memory_audit_operation ON memory_audit_events(operation_id)",
            "CREATE INDEX IF NOT EXISTS idx_memory_audit_memory ON memory_audit_events(memory_id)",
            "CREATE INDEX IF NOT EXISTS idx_memory_audit_doc ON memory_audit_events(doc_id)",
            "CREATE INDEX IF NOT EXISTS idx_memory_audit_type ON memory_audit_events(event_type)",
        ],
    ),
    (
        8,
        "Add shared auth sessions",
        [
            """CREATE TABLE IF NOT EXISTS auth_sessions (
            provider            TEXT NOT NULL,
            origin              TEXT NOT NULL,
            secret_encrypted    TEXT NOT NULL,
            principal_id        TEXT,
            principal_name      TEXT,
            principal_email     TEXT,
            browser             TEXT,
            status              TEXT NOT NULL,
            captured_at         TEXT NOT NULL,
            validated_at        TEXT,
            last_error          TEXT,
            updated_at          TEXT NOT NULL,
            PRIMARY KEY (provider, origin)
        )""",
            "CREATE INDEX IF NOT EXISTS idx_auth_sessions_status ON auth_sessions(status)",
        ],
    ),
    (
        9,
        "Add agent hook lifecycle receipts",
        [
            """CREATE TABLE IF NOT EXISTS agent_hook_receipts (
            receipt_id TEXT PRIMARY KEY,
            client TEXT NOT NULL,
            session_id TEXT NOT NULL,
            hook TEXT NOT NULL,
            workspace TEXT NOT NULL,
            repo TEXT,
            branch TEXT,
            commit_sha TEXT,
            submitted_at TEXT NOT NULL,
            metadata TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL
        )""",
            "CREATE INDEX IF NOT EXISTS idx_agent_hook_receipts_session ON agent_hook_receipts(session_id)",
            "CREATE INDEX IF NOT EXISTS idx_agent_hook_receipts_hook ON agent_hook_receipts(hook)",
        ],
    ),
    (
        10,
        "Add related challengers for grouped review cases",
        [
            """CREATE TABLE IF NOT EXISTS memory_review_related_challengers (
            review_id              TEXT NOT NULL REFERENCES memory_reviews(id),
            challenger_memory_id   TEXT NOT NULL REFERENCES memories(id),
            reason                 TEXT,
            created_at             TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (review_id, challenger_memory_id),
            UNIQUE (challenger_memory_id)
        )""",
            """CREATE INDEX IF NOT EXISTS idx_memory_review_related_review
           ON memory_review_related_challengers(review_id)""",
        ],
    ),
    (
        11,
        "Add client column and index to documents table",
        [
            "ALTER TABLE documents ADD COLUMN client TEXT",
            "CREATE INDEX IF NOT EXISTS idx_documents_source_client ON documents(source, client)",
        ],
    ),
    (
        12,
        "Split singleton agent-session source into per-client sources",
        [
            # For each known client that has documents under the singleton source,
            # upsert its per-client source row and re-point those documents to it.
            # Documents whose client value is not a recognised slug are left under
            # the singleton so no data is lost. The singleton row itself is removed
            # only when it has zero documents remaining.
            #
            # Step 1: populate documents.client from agent_session_receipts for rows
            # that are still under the singleton and do not yet have a client value.
            """UPDATE documents
           SET client = (
               SELECT asr.client
               FROM agent_session_receipts asr
               WHERE asr.doc_id = documents.doc_id
               LIMIT 1
           )
           WHERE documents.source = 'src-agent-sessions'
             AND documents.client IS NULL""",
            # Step 2: upsert the codex per-client source (idempotent).
            """INSERT INTO sources (id, type, name, config)
           SELECT
               'src-agent-sessions-codex',
               'agent_session',
               'Codex Session Summaries',
               (SELECT config FROM sources WHERE id = 'src-agent-sessions')
           WHERE EXISTS (
               SELECT 1 FROM sources WHERE id = 'src-agent-sessions'
           )
           ON CONFLICT(id) DO NOTHING""",
            # Step 3: upsert the claude-code per-client source (idempotent).
            """INSERT INTO sources (id, type, name, config)
           SELECT
               'src-agent-sessions-claude-code',
               'agent_session',
               'Claude Code Session Summaries',
               (SELECT config FROM sources WHERE id = 'src-agent-sessions')
           WHERE EXISTS (
               SELECT 1 FROM sources WHERE id = 'src-agent-sessions'
           )
           ON CONFLICT(id) DO NOTHING""",
            # Step 4: re-point codex documents to the codex source.
            """UPDATE documents
           SET source = 'src-agent-sessions-codex'
           WHERE source = 'src-agent-sessions'
             AND client = 'codex'""",
            # Step 5: re-point claude-code documents to the claude-code source.
            """UPDATE documents
           SET source = 'src-agent-sessions-claude-code'
           WHERE source = 'src-agent-sessions'
             AND client = 'claude-code'""",
            # Step 6: remove the singleton source only when it has no remaining
            # documents (clients other than the two known ones stay attached to it).
            """DELETE FROM sources
           WHERE id = 'src-agent-sessions'
             AND NOT EXISTS (
                 SELECT 1 FROM documents WHERE source = 'src-agent-sessions'
             )""",
        ],
    ),
    (
        13,
        "Rename agent-session sources to drop 'Summaries' and re-split any singleton remnants",
        [
            # The display name was tightened from 'X Session Summaries' to 'X Session'.
            # This migration also re-runs the singleton split because a server running
            # the pre-split code path could recreate src-agent-sessions and write
            # new documents to it before being restarted; the SQL below is identical
            # to migration 12 and idempotent on a fully-split database.
            """UPDATE sources SET name = 'Codex Session'
           WHERE id = 'src-agent-sessions-codex'""",
            """UPDATE sources SET name = 'Claude Code Session'
           WHERE id = 'src-agent-sessions-claude-code'""",
            """UPDATE documents
           SET client = (
               SELECT asr.client
               FROM agent_session_receipts asr
               WHERE asr.doc_id = documents.doc_id
               LIMIT 1
           )
           WHERE documents.source = 'src-agent-sessions'
             AND documents.client IS NULL""",
            """INSERT INTO sources (id, type, name, config)
           SELECT
               'src-agent-sessions-codex',
               'agent_session',
               'Codex Session',
               (SELECT config FROM sources WHERE id = 'src-agent-sessions')
           WHERE EXISTS (
               SELECT 1 FROM sources WHERE id = 'src-agent-sessions'
           )
           ON CONFLICT(id) DO NOTHING""",
            """INSERT INTO sources (id, type, name, config)
           SELECT
               'src-agent-sessions-claude-code',
               'agent_session',
               'Claude Code Session',
               (SELECT config FROM sources WHERE id = 'src-agent-sessions')
           WHERE EXISTS (
               SELECT 1 FROM sources WHERE id = 'src-agent-sessions'
           )
           ON CONFLICT(id) DO NOTHING""",
            """UPDATE documents
           SET source = 'src-agent-sessions-codex'
           WHERE source = 'src-agent-sessions'
             AND client = 'codex'""",
            """UPDATE documents
           SET source = 'src-agent-sessions-claude-code'
           WHERE source = 'src-agent-sessions'
             AND client = 'claude-code'""",
            """DELETE FROM sources
           WHERE id = 'src-agent-sessions'
             AND NOT EXISTS (
                 SELECT 1 FROM documents WHERE source = 'src-agent-sessions'
             )""",
        ],
    ),
    (
        14,
        "Add visibility and owner columns to memories",
        [
            "ALTER TABLE memories ADD COLUMN visibility TEXT NOT NULL DEFAULT 'workspace'",
            "ALTER TABLE memories ADD COLUMN owner_user_id TEXT",
            "CREATE INDEX IF NOT EXISTS idx_memories_access ON memories(status, visibility)",
            "CREATE INDEX IF NOT EXISTS idx_memories_owner ON memories(owner_user_id)",
            "DROP INDEX IF EXISTS idx_memories_scope",
        ],
    ),
    (
        15,
        "Backfill visibility and project_key from legacy scope",
        [
            "UPDATE memories SET visibility = 'workspace' WHERE visibility IS NULL OR visibility = ''",
            "UPDATE memories SET owner_user_id = NULL WHERE visibility = 'workspace'",
            "UPDATE memories SET project_key = substr(scope, 9) WHERE project_key IS NULL AND scope LIKE 'project:%'",
            "UPDATE memories SET project_key = 'SHARED' WHERE project_key IS NULL AND scope = 'team'",
            "UPDATE memories SET project_key = 'UNSORTED' WHERE project_key IS NULL",
        ],
    ),
    (
        16,
        "Backfill NULL project_key to UNSORTED and add the projects stub table",
        [
            # The CREATE TABLE matches SCHEMA above; running it in a migration covers
            # any database that already passed connect() before SCHEMA carried it.
            "CREATE TABLE IF NOT EXISTS projects (project_key TEXT PRIMARY KEY)",
            f"UPDATE memories SET project_key = '{UNSORTED_PROJECT_KEY}' WHERE project_key IS NULL",
        ],
    ),
    (
        17,
        "Replace stub projects table with full schema and seed reserved rows",
        [
            # Rebuild the stub table under the full schema in one step. The
            # two reserved rows are seeded immediately so the resolver's
            # `UNSORTED` default and the SHARED bucket are valid foreign-key
            # targets the moment the migration completes.
            "DROP TABLE IF EXISTS projects",
            (
                "CREATE TABLE projects ("
                "    id            TEXT PRIMARY KEY,"
                "    key           TEXT NOT NULL UNIQUE,"
                "    name          TEXT NOT NULL,"
                "    is_shared     INTEGER NOT NULL DEFAULT 0,"
                "    created_at    TEXT NOT NULL DEFAULT (datetime('now'))"
                ")"
            ),
            # Seed the two reserved rows. INSERT OR IGNORE keeps the migration
            # idempotent against any future re-application.
            (
                "INSERT OR IGNORE INTO projects (id, key, name, is_shared) "
                f"VALUES ('proj-shared',   '{SHARED_PROJECT_KEY}',   'Shared',   1)"
            ),
            (
                "INSERT OR IGNORE INTO projects (id, key, name, is_shared) "
                f"VALUES ('proj-unsorted', '{UNSORTED_PROJECT_KEY}', 'Unsorted', 0)"
            ),
            # The sources table gains project_binding. Legacy rows read NULL.
            "ALTER TABLE sources ADD COLUMN project_binding TEXT",
        ],
    ),
    (
        18,
        "Track source creator for shared source management",
        [
            "ALTER TABLE sources ADD COLUMN created_by_user_id TEXT",
        ],
    ),
    (
        19,
        "Track per-user source subscriptions",
        [
            """CREATE TABLE IF NOT EXISTS source_subscriptions (
            source_id   TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
            user_id     TEXT NOT NULL,
            enabled     INTEGER NOT NULL DEFAULT 1,
            created_at  TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (source_id, user_id)
        )""",
            "CREATE INDEX IF NOT EXISTS idx_source_subscriptions_user ON source_subscriptions(user_id)",
        ],
    ),
    (
        20,
        "Add per-source sync schedules",
        [
            "ALTER TABLE sources ADD COLUMN sync_schedule_enabled INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE sources ADD COLUMN sync_schedule_interval_minutes INTEGER NOT NULL DEFAULT 1440",
            "ALTER TABLE sources ADD COLUMN sync_schedule_next_at TEXT",
            "ALTER TABLE sources ADD COLUMN sync_schedule_updated_at TEXT",
            "CREATE INDEX IF NOT EXISTS idx_sources_sync_schedule_due ON sources(sync_schedule_enabled, sync_schedule_next_at)",
        ],
    ),
    (
        21,
        "Add memory curation lineage metadata",
        [
            "ALTER TABLE memories ADD COLUMN repo_identifier TEXT",
            "ALTER TABLE memories ADD COLUMN memory_level TEXT NOT NULL DEFAULT 'atomic'",
            "ALTER TABLE memories ADD COLUMN curation_cluster_id TEXT",
            """CREATE TABLE IF NOT EXISTS memory_derivations (
            parent_memory_id TEXT NOT NULL REFERENCES memories(id),
            child_memory_id  TEXT NOT NULL REFERENCES memories(id),
            relation         TEXT NOT NULL DEFAULT 'summarizes',
            created_at       TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (parent_memory_id, child_memory_id, relation)
        )""",
            """CREATE TABLE IF NOT EXISTS memory_curation_runs (
            id                   TEXT PRIMARY KEY,
            policy_id            TEXT NOT NULL,
            source_type          TEXT NOT NULL,
            client               TEXT,
            repo_identifier      TEXT,
            project_key          TEXT,
            candidate_count      INTEGER NOT NULL,
            created_memory_count INTEGER NOT NULL,
            skipped_reason       TEXT,
            error                TEXT,
            started_at           TEXT NOT NULL,
            completed_at         TEXT
        )""",
            "CREATE INDEX IF NOT EXISTS idx_memories_repo ON memories(repo_identifier)",
            "CREATE INDEX IF NOT EXISTS idx_memories_curation_cluster ON memories(curation_cluster_id)",
            "CREATE INDEX IF NOT EXISTS idx_memory_derivations_child ON memory_derivations(child_memory_id)",
            "CREATE INDEX IF NOT EXISTS idx_memory_curation_runs_scope ON memory_curation_runs(source_type, client, repo_identifier, project_key)",
        ],
    ),
    (
        22,
        "Add private agent knowledge bundle concept claims",
        [
            """CREATE TABLE IF NOT EXISTS agent_concepts (
            id                  TEXT PRIMARY KEY,
            source_id           TEXT NOT NULL,
            owner_user_id       TEXT NOT NULL,
            visibility          TEXT NOT NULL DEFAULT 'private',
            workspace           TEXT NOT NULL,
            repo_identifier     TEXT,
            concept_type        TEXT NOT NULL,
            concept_path        TEXT NOT NULL,
            title               TEXT NOT NULL,
            markdown_body       TEXT NOT NULL,
            frontmatter_json    TEXT NOT NULL DEFAULT '{}',
            created_at          TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at          TEXT NOT NULL DEFAULT (datetime('now')),
            last_observed_at    TEXT NOT NULL,
            CHECK (visibility = 'private')
        )""",
            """CREATE TABLE IF NOT EXISTS agent_claims (
            id                  TEXT PRIMARY KEY,
            concept_id          TEXT NOT NULL REFERENCES agent_concepts(id),
            display_anchor      TEXT NOT NULL,
            claim_text          TEXT NOT NULL,
            memory_type         TEXT NOT NULL,
            tags                TEXT NOT NULL DEFAULT '[]',
            confidence          REAL NOT NULL DEFAULT 0.7,
            memory_id           TEXT NOT NULL REFERENCES memories(id),
            created_at          TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at          TEXT NOT NULL DEFAULT (datetime('now')),
            last_observed_at    TEXT NOT NULL
        )""",
            """CREATE TABLE IF NOT EXISTS agent_claim_citations (
            claim_id        TEXT NOT NULL REFERENCES agent_claims(id),
            citation_url    TEXT NOT NULL,
            observed_at     TEXT NOT NULL,
            created_at      TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (claim_id, citation_url)
        )""",
            "CREATE INDEX IF NOT EXISTS idx_agent_concepts_owner_repo ON agent_concepts(owner_user_id, repo_identifier)",
            "CREATE INDEX IF NOT EXISTS idx_agent_claims_concept ON agent_claims(concept_id)",
            "CREATE INDEX IF NOT EXISTS idx_agent_claims_memory ON agent_claims(memory_id)",
        ],
    ),
    (
        23,
        "Add structured memory replacement kind",
        [
            "ALTER TABLE memories ADD COLUMN replacement_kind TEXT",
        ],
    ),
    (
        24,
        "Persist source identity on memory provenance rows",
        [
            "ALTER TABLE memory_sources ADD COLUMN source_id TEXT",
            """UPDATE memory_sources
           SET source_id = (
               SELECT documents.source
               FROM documents
               WHERE documents.doc_id = memory_sources.doc_id
               LIMIT 1
           )
           WHERE source_id IS NULL""",
            "CREATE INDEX IF NOT EXISTS idx_memory_sources_source ON memory_sources(source_id)",
        ],
    ),
    (
        25,
        "Project materialized memory id on relation runs",
        [
            "ALTER TABLE relation_runs ADD COLUMN result_memory_id TEXT",
            """UPDATE relation_runs
           SET result_memory_id = json_extract(audit_json, '$.result_memory_id')
           WHERE result_memory_id IS NULL
             AND audit_json IS NOT NULL""",
            "CREATE INDEX IF NOT EXISTS idx_relation_runs_result_memory ON relation_runs(result_memory_id)",
        ],
    ),
    (
        26,
        "Backfill relation-run candidate and relation snapshot audit hashes",
        [],
    ),
    (
        27,
        "Track explicit source observation time on memory provenance",
        [
            "ALTER TABLE memory_sources ADD COLUMN source_updated_at TEXT",
        ],
    ),
    (
        28,
        "Backfill canonical source id on memory provenance rows",
        [
            """UPDATE memory_sources
           SET source_id = (
               SELECT documents.source
               FROM documents
               WHERE documents.doc_id = memory_sources.doc_id
               LIMIT 1
           )
           WHERE (source_id IS NULL OR source_id = '')
             AND EXISTS (
               SELECT 1
               FROM documents
               WHERE documents.doc_id = memory_sources.doc_id
             )""",
        ],
    ),
    (
        29,
        "Persist replacement kind on memory reviews",
        [
            "ALTER TABLE memory_reviews ADD COLUMN replacement_kind TEXT NOT NULL DEFAULT 'supersession'",
        ],
    ),
    (
        30,
        "Add metadata keyword search projection",
        [
            """CREATE VIRTUAL TABLE IF NOT EXISTS memory_search_metadata_fts USING fts5(
                memory_id UNINDEXED,
                source_id UNINDEXED,
                doc_id UNINDEXED,
                source_type UNINDEXED,
                metadata_title_tokens,
                metadata_external_id_tokens,
                metadata_path_tokens,
                metadata_source_name_tokens,
                metadata_label_context_tokens,
                tokenize='porter unicode61'
            )""",
        ],
    ),
    (
        31,
        "Add metadata alias and substring search projections",
        [
            """CREATE VIRTUAL TABLE IF NOT EXISTS memory_search_metadata_alias_fts USING fts5(
                memory_id UNINDEXED,
                source_id UNINDEXED,
                doc_id UNINDEXED,
                source_type UNINDEXED,
                metadata_alias_tokens,
                tokenize='porter unicode61'
            )""",
            """CREATE TABLE IF NOT EXISTS memory_search_metadata_trigram (
                memory_id        TEXT NOT NULL,
                source_id        TEXT,
                doc_id           TEXT NOT NULL,
                source_type      TEXT NOT NULL,
                metadata_compact TEXT NOT NULL,
                PRIMARY KEY (memory_id, doc_id)
            )""",
        ],
    ),
    (
        32,
        "Add compact entity alias lookup indexes",
        [
            "CREATE INDEX IF NOT EXISTS idx_entity_aliases_compact ON entity_aliases(REPLACE(alias_normalized, ' ', ''))",
            "CREATE INDEX IF NOT EXISTS idx_entities_canonical_compact ON entities(REPLACE(canonical_name, ' ', ''))",
        ],
    ),
    (
        33,
        "Add entity alias lexical search projection",
        [
            """CREATE VIRTUAL TABLE IF NOT EXISTS entity_alias_search_fts USING fts5(
                entity_id UNINDEXED,
                canonical_name UNINDEXED,
                alias_normalized UNINDEXED,
                search_text,
                tokenize='porter unicode61'
            )""",
            "DELETE FROM entity_alias_search_fts",
            """INSERT INTO entity_alias_search_fts (
                   entity_id,
                   canonical_name,
                   alias_normalized,
                   search_text
               )
               SELECT
                   e.id,
                   e.canonical_name,
                   e.canonical_name,
                   COALESCE(e.canonical_name, '') || ' ' || COALESCE(e.display_name, '')
               FROM entities e
               UNION ALL
               SELECT
                   ea.canonical_id,
                   e.canonical_name,
                   ea.alias_normalized,
                   COALESCE(ea.alias, '') || ' ' || COALESCE(ea.alias_normalized, '')
               FROM entity_aliases ea
               JOIN entities e ON e.id = ea.canonical_id""",
        ],
    ),
    (
        34,
        "Rebuild entity alias lexical search projection without tag tokens",
        [
            "DELETE FROM entity_alias_search_fts",
            """INSERT INTO entity_alias_search_fts (
                   entity_id,
                   canonical_name,
                   alias_normalized,
                   search_text
               )
               SELECT
                   e.id,
                   e.canonical_name,
                   e.canonical_name,
                   COALESCE(e.canonical_name, '') || ' ' || COALESCE(e.display_name, '')
               FROM entities e
               UNION ALL
               SELECT
                   ea.canonical_id,
                   e.canonical_name,
                   ea.alias_normalized,
                   COALESCE(ea.alias, '') || ' ' || COALESCE(ea.alias_normalized, '')
               FROM entity_aliases ea
               JOIN entities e ON e.id = ea.canonical_id""",
        ],
    ),
    (
        35,
        "Track local source execution owner",
        [
            "ALTER TABLE sources ADD COLUMN execution_owner_user_id TEXT",
            """UPDATE sources
               SET execution_owner_user_id = created_by_user_id
               WHERE execution_owner_user_id IS NULL
                 AND created_by_user_id IS NOT NULL""",
        ],
    ),
    (
        36,
        "Add durable source sync runs",
        [
            """CREATE TABLE IF NOT EXISTS source_sync_runs (
                run_id                  TEXT PRIMARY KEY,
                workspace_id            TEXT NOT NULL,
                source_id               TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                trigger                 TEXT NOT NULL,
                status                  TEXT NOT NULL,
                force_full_sync         INTEGER NOT NULL DEFAULT 0,
                input_snapshot_id       TEXT,
                rerun_input_snapshot_id TEXT,
                lease_owner             TEXT,
                lease_expires_at        TEXT,
                lease_attempt_count     INTEGER NOT NULL DEFAULT 0,
                recovery_count          INTEGER NOT NULL DEFAULT 0,
                rerun_requested         INTEGER NOT NULL DEFAULT 0,
                next_attempt_at         TEXT,
                error_message           TEXT,
                created_at              TEXT NOT NULL,
                updated_at              TEXT NOT NULL,
                started_at              TEXT,
                completed_at            TEXT
            )""",
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_source_sync_runs_active
               ON source_sync_runs(workspace_id, source_id)
               WHERE status IN ('pending', 'running')""",
            """CREATE TABLE IF NOT EXISTS source_sync_inputs (
                input_id            TEXT PRIMARY KEY,
                workspace_id        TEXT NOT NULL,
                source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                input_generation    INTEGER NOT NULL,
                raw_uri             TEXT NOT NULL,
                raw_sha256          TEXT NOT NULL,
                raw_content_type    TEXT NOT NULL,
                metadata_json       TEXT NOT NULL DEFAULT '{}',
                created_at          TEXT NOT NULL,
                UNIQUE(workspace_id, source_id, input_generation)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_source_sync_inputs_source
               ON source_sync_inputs(workspace_id, source_id, input_generation)""",
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_source_sync_inputs_raw_hash
               ON source_sync_inputs(workspace_id, source_id, raw_sha256)""",
            """CREATE TABLE IF NOT EXISTS source_sync_snapshot_items (
                workspace_id        TEXT NOT NULL,
                source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                snapshot_id         TEXT NOT NULL,
                doc_id              TEXT NOT NULL,
                input_id            TEXT NOT NULL REFERENCES source_sync_inputs(input_id) ON DELETE CASCADE,
                created_at          TEXT NOT NULL,
                PRIMARY KEY (workspace_id, source_id, snapshot_id, doc_id)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_source_sync_snapshot_items_input
               ON source_sync_snapshot_items(input_id)""",
        ],
    ),
    (
        37,
        "Add local agent job broker",
        [
            """CREATE TABLE IF NOT EXISTS local_agent_jobs (
                job_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                source_id TEXT NOT NULL DEFAULT '',
                source_type TEXT NOT NULL,
                operation TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_by_user_id TEXT NOT NULL,
                execution_owner_user_id TEXT NOT NULL,
                lease_owner_user_id TEXT,
                leased_until TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                result_json TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT
            )""",
            """CREATE INDEX IF NOT EXISTS idx_local_agent_jobs_owner_status
               ON local_agent_jobs(execution_owner_user_id, status, leased_until)""",
            """CREATE TABLE IF NOT EXISTS local_agent_heartbeats (
                user_id TEXT PRIMARY KEY,
                last_seen_at TEXT NOT NULL
            )""",
        ],
    ),
    # Migration 36 is expanded in fresh installs, while 38 upgrades databases
    # that already recorded the earlier 36. Duplicate columns are intentionally
    # handled by the migration runner's additive-schema compatibility path.
    (
        38,
        "Track local source input snapshots",
        [
            "ALTER TABLE source_sync_runs ADD COLUMN input_snapshot_id TEXT",
            "ALTER TABLE source_sync_runs ADD COLUMN rerun_input_snapshot_id TEXT",
            """CREATE TABLE IF NOT EXISTS source_sync_snapshot_items (
                workspace_id        TEXT NOT NULL,
                source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                snapshot_id         TEXT NOT NULL,
                doc_id              TEXT NOT NULL,
                input_id            TEXT NOT NULL REFERENCES source_sync_inputs(input_id) ON DELETE CASCADE,
                created_at          TEXT NOT NULL,
                PRIMARY KEY (workspace_id, source_id, snapshot_id, doc_id)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_source_sync_snapshot_items_input
               ON source_sync_snapshot_items(input_id)""",
        ],
    ),
    (
        39,
        "Persist source sync progress",
        [
            "ALTER TABLE source_sync_runs ADD COLUMN progress_json TEXT",
            "ALTER TABLE source_sync_runs ADD COLUMN progress_revision INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE source_sync_runs ADD COLUMN progress_updated_at TEXT",
        ],
    ),
    (
        40,
        "Persist personal Source List pins",
        [
            """CREATE TABLE IF NOT EXISTS source_list_pins (
                source_id   TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                user_id     TEXT NOT NULL,
                pinned_at   TEXT NOT NULL,
                PRIMARY KEY (source_id, user_id)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_source_list_pins_user ON source_list_pins(user_id, pinned_at)",
            """CREATE TABLE IF NOT EXISTS source_list_preferences (
                user_id     TEXT PRIMARY KEY,
                sort_mode   TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )""",
        ],
    ),
    (
        41,
        "Remove obsolete GitHub repository clone paths",
        [
            """UPDATE sources
               SET config = json_remove(config, '$.repo_path')
               WHERE type = 'github_repo'
                 AND json_type(config, '$.repo_path') IS NOT NULL""",
        ],
    ),
    (
        42,
        "Materialize Source access policy and ownership",
        [
            "ALTER TABLE sources ADD COLUMN owner_user_id TEXT",
            "ALTER TABLE sources ADD COLUMN access_policy TEXT",
            "ALTER TABLE sources ADD COLUMN access_state TEXT",
            "CREATE INDEX IF NOT EXISTS idx_sources_access ON sources(access_policy, owner_user_id, access_state)",
        ],
    ),
    (
        43,
        "Add durable Source access transitions",
        [
            """CREATE TABLE IF NOT EXISTS source_access_transitions (
                operation_id          TEXT PRIMARY KEY,
                source_id             TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                idempotency_key       TEXT NOT NULL,
                actor_user_id         TEXT NOT NULL,
                previous_policy       TEXT NOT NULL CHECK (previous_policy IN ('private', 'workspace')),
                target_policy         TEXT NOT NULL CHECK (target_policy IN ('private', 'workspace')),
                previous_source_status TEXT NOT NULL,
                status                TEXT NOT NULL
                                      CHECK (status IN ('queued', 'running', 'failed', 'completed', 'reverted')),
                total_memories        INTEGER NOT NULL DEFAULT 0,
                processed_memories    INTEGER NOT NULL DEFAULT 0,
                error_code            TEXT,
                error_message         TEXT,
                created_at            TEXT NOT NULL,
                updated_at            TEXT NOT NULL,
                completed_at          TEXT,
                UNIQUE (source_id, idempotency_key)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_source_access_transitions_status "
            "ON source_access_transitions(status, updated_at)",
        ],
    ),
    (
        44,
        "Allow managed-capture concepts to follow Source access",
        [
            """CREATE TABLE agent_concepts_access_new (
                id                  TEXT PRIMARY KEY,
                source_id           TEXT NOT NULL,
                owner_user_id       TEXT NOT NULL,
                visibility          TEXT NOT NULL DEFAULT 'private',
                workspace           TEXT NOT NULL,
                repo_identifier     TEXT,
                concept_type        TEXT NOT NULL,
                concept_path        TEXT NOT NULL,
                title               TEXT NOT NULL,
                markdown_body       TEXT NOT NULL,
                frontmatter_json    TEXT NOT NULL DEFAULT '{}',
                created_at          TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at          TEXT NOT NULL DEFAULT (datetime('now')),
                last_observed_at    TEXT NOT NULL,
                CHECK (visibility IN ('private', 'workspace'))
            )""",
            """INSERT INTO agent_concepts_access_new
               SELECT * FROM agent_concepts""",
            "DROP TABLE agent_concepts",
            "ALTER TABLE agent_concepts_access_new RENAME TO agent_concepts",
            "CREATE INDEX IF NOT EXISTS idx_agent_concepts_owner_repo "
            "ON agent_concepts(owner_user_id, repo_identifier)",
        ],
    ),
    (
        45,
        "Partition legacy coding-session sources by owner",
        ["SELECT 1"],
    ),
    (
        46,
        "Persist reversible Source access memory splits",
        [
            """CREATE TABLE IF NOT EXISTS source_access_transition_memory_map (
                operation_id       TEXT NOT NULL REFERENCES source_access_transitions(operation_id) ON DELETE CASCADE,
                source_id          TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                original_memory_id TEXT NOT NULL,
                target_memory_id   TEXT NOT NULL,
                PRIMARY KEY (operation_id, original_memory_id),
                UNIQUE (operation_id, target_memory_id)
            )""",
        ],
    ),
    (
        47,
        "Add durable Source Projection lineage",
        [
            """CREATE TABLE IF NOT EXISTS source_projection_runs (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                source_type TEXT NOT NULL,
                coverage TEXT NOT NULL,
                scope_json TEXT NOT NULL,
                checkpoint_json TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS idx_source_projection_runs_source ON source_projection_runs(source_id, created_at)",
            """CREATE TABLE IF NOT EXISTS source_units (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                unit_type TEXT NOT NULL,
                provider_key TEXT NOT NULL,
                locator_json TEXT NOT NULL DEFAULT '{}',
                current_revision_id TEXT,
                updated_at TEXT NOT NULL,
                UNIQUE (source_id, provider_key)
            )""",
            """CREATE TABLE IF NOT EXISTS source_observations (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                source_unit_id TEXT NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
                observation_type TEXT NOT NULL,
                provider_key TEXT NOT NULL,
                locator_json TEXT NOT NULL DEFAULT '{}',
                current_revision_id TEXT,
                updated_at TEXT NOT NULL,
                UNIQUE (source_unit_id, provider_key)
            )""",
            """CREATE TABLE IF NOT EXISTS source_observation_revisions (
                id TEXT PRIMARY KEY,
                observation_id TEXT NOT NULL REFERENCES source_observations(id) ON DELETE CASCADE,
                semantic_hash TEXT NOT NULL,
                content TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                observed_at TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS source_unit_revisions (
                id TEXT PRIMARY KEY,
                source_unit_id TEXT NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
                semantic_hash TEXT NOT NULL,
                location_hash TEXT,
                membership_hash TEXT,
                access_hash TEXT,
                observation_revision_ids_json TEXT NOT NULL,
                observed_at TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS source_projection_relations (
                projection_run_id TEXT NOT NULL REFERENCES source_projection_runs(id) ON DELETE CASCADE,
                relation_index INTEGER NOT NULL,
                relation_type TEXT NOT NULL,
                from_id TEXT NOT NULL,
                to_id TEXT NOT NULL,
                provider_relation_id TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (projection_run_id, relation_index)
            )""",
            """CREATE TABLE IF NOT EXISTS source_revision_deltas (
                projection_run_id TEXT NOT NULL REFERENCES source_projection_runs(id) ON DELETE CASCADE,
                delta_index INTEGER NOT NULL,
                source_unit_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY (projection_run_id, delta_index)
            )""",
        ],
    ),
    (
        48,
        "Add lifecycle gates and evidence references",
        [
            """CREATE TABLE IF NOT EXISTS source_lifecycle_gates (
                source_id TEXT PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
                state TEXT NOT NULL CHECK (state IN ('gated', 'enabled')),
                reason TEXT,
                audited_at TEXT,
                enabled_at TEXT,
                updated_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS evidence_references (
                id TEXT PRIMARY KEY,
                evidence_unit_id TEXT NOT NULL REFERENCES evidence_units(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('primary', 'required', 'context')),
                anchor_kind TEXT NOT NULL,
                observation_id TEXT NOT NULL REFERENCES source_observations(id) ON DELETE CASCADE,
                observation_revision_id TEXT NOT NULL REFERENCES source_observation_revisions(id),
                fragment_id TEXT,
                range_start INTEGER,
                range_end INTEGER,
                created_at TEXT NOT NULL
            )""",
        ],
    ),
    (
        49,
        "Add atomic lifecycle plans and reviews",
        [
            """CREATE TABLE IF NOT EXISTS lifecycle_plans (
                id TEXT PRIMARY KEY,
                reconciliation_scope_id TEXT NOT NULL,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                source_unit_id TEXT NOT NULL,
                target_unit_revision_id TEXT,
                status TEXT NOT NULL CHECK (status IN ('staged', 'applied', 'rejected', 'stale')),
                payload_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                applied_at TEXT,
                error TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS lifecycle_reviews (
                id TEXT PRIMARY KEY,
                lifecycle_plan_id TEXT NOT NULL REFERENCES lifecycle_plans(id) ON DELETE CASCADE,
                incumbent_memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'stale')),
                staged_evidence_json TEXT NOT NULL DEFAULT '{}',
                reason TEXT,
                created_at TEXT NOT NULL,
                resolved_at TEXT
            )""",
        ],
    ),
    (
        50,
        "Add durable lifecycle vector outbox",
        [
            """CREATE TABLE IF NOT EXISTS lifecycle_vector_outbox (
                id TEXT PRIMARY KEY,
                lifecycle_plan_id TEXT NOT NULL REFERENCES lifecycle_plans(id) ON DELETE CASCADE,
                memory_id TEXT NOT NULL,
                operation TEXT NOT NULL CHECK (operation IN ('upsert', 'delete')),
                status TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'failed')),
                attempts INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (lifecycle_plan_id, memory_id, operation)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_lifecycle_vector_outbox_status "
            "ON lifecycle_vector_outbox(status, created_at)",
        ],
    ),
    (
        52,
        "Add durable Projection Scope transitions",
        [
            """CREATE TABLE IF NOT EXISTS projection_scope_transitions (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                previous_scope_json TEXT NOT NULL,
                target_scope_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'applied', 'failed')),
                run_id TEXT,
                coverage TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_projection_scope_transitions_source "
            "ON projection_scope_transitions(source_id, created_at)",
        ],
    ),
    (
        53,
        "Remove consolidated memory persistence",
        [
            "DROP INDEX IF EXISTS idx_memories_curation_cluster",
            "DROP INDEX IF EXISTS idx_memory_derivations_child",
            "DROP INDEX IF EXISTS idx_memory_curation_runs_scope",
            "DROP TABLE IF EXISTS memory_derivations",
            "DROP TABLE IF EXISTS memory_curation_runs",
        ],
    ),
    (
        54,
        "Track Source Unit document lineage across moves",
        [
            """CREATE TABLE IF NOT EXISTS source_unit_document_lineage (
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                document_id TEXT NOT NULL,
                source_unit_id TEXT NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
                is_current INTEGER NOT NULL DEFAULT 1,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (source_id, document_id)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_source_unit_document_lineage_unit "
            "ON source_unit_document_lineage(source_unit_id, is_current, last_seen_at)",
            """INSERT OR IGNORE INTO source_unit_document_lineage (
                   source_id, document_id, source_unit_id, is_current,
                   first_seen_at, last_seen_at
               )
               SELECT source_id,
                      json_extract(locator_json, '$.document_id'),
                      id,
                      1,
                      updated_at,
                      updated_at
               FROM source_units
               WHERE json_extract(locator_json, '$.document_id') IS NOT NULL
                 AND json_extract(locator_json, '$.document_id') != ''""",
        ],
    ),
    (
        55,
        "Allow document locators to have multiple Source Unit incarnations",
        [
            """CREATE TABLE IF NOT EXISTS source_unit_document_lineage_history (
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                document_id TEXT NOT NULL,
                source_unit_id TEXT NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
                is_current INTEGER NOT NULL DEFAULT 1,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (source_id, document_id, source_unit_id)
            )""",
            """INSERT OR IGNORE INTO source_unit_document_lineage_history (
                   source_id, document_id, source_unit_id, is_current,
                   first_seen_at, last_seen_at
               )
               SELECT source_id, document_id, source_unit_id, is_current,
                      first_seen_at, last_seen_at
               FROM source_unit_document_lineage""",
            "DROP INDEX IF EXISTS idx_source_unit_document_lineage_unit",
            "DROP TABLE IF EXISTS source_unit_document_lineage",
            "CREATE INDEX IF NOT EXISTS idx_source_unit_document_history_unit "
            "ON source_unit_document_lineage_history(source_unit_id, is_current, last_seen_at)",
        ],
    ),
    (
        56,
        "Add durable source-deletion vector cleanup outbox",
        [
            """CREATE TABLE IF NOT EXISTS source_deletion_vector_outbox (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                memory_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'failed')),
                attempts INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS idx_source_deletion_vector_outbox_status "
            "ON source_deletion_vector_outbox(status, created_at)",
        ],
    ),
    (
        57,
        "Track source sync consumed input boundary",
        [
            "ALTER TABLE source_sync_runs ADD COLUMN input_generation_watermark INTEGER",
            "ALTER TABLE source_sync_runs ADD COLUMN rerun_input_generation_watermark INTEGER",
            "ALTER TABLE source_sync_runs ADD COLUMN source_config_revision TEXT",
            "ALTER TABLE source_sync_runs ADD COLUMN rerun_source_config_revision TEXT",
        ],
    ),
    (
        58,
        "Add durable source activity admission",
        [
            "ALTER TABLE sources ADD COLUMN activity_epoch INTEGER NOT NULL DEFAULT 0",
            """CREATE TABLE IF NOT EXISTS source_activity_leases (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('sync', 'external_collection', 'agent_patch', 'maintenance')),
                epoch INTEGER NOT NULL,
                capability TEXT,
                lease_until TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE
            )""",
            "CREATE INDEX IF NOT EXISTS idx_source_activity_leases_source "
            "ON source_activity_leases(source_id, lease_until)",
        ],
    ),
    (
        59,
        "Track source sync predecessor activity",
        [
            "ALTER TABLE source_sync_runs ADD COLUMN predecessor_activity_id TEXT",
            "ALTER TABLE source_sync_runs ADD COLUMN rerun_predecessor_activity_id TEXT",
        ],
    ),
    (
        60,
        "Add immutable exact revision replay ledgers",
        [
            """CREATE TABLE IF NOT EXISTS lifecycle_replay_ledgers (
                lifecycle_plan_id TEXT PRIMARY KEY REFERENCES lifecycle_plans(id) ON DELETE CASCADE,
                claim_count INTEGER NOT NULL CHECK (claim_count >= 0),
                created_at TEXT NOT NULL,
                invalidated_at TEXT,
                invalidation_reason TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS lifecycle_replay_claims (
                lifecycle_plan_id TEXT NOT NULL REFERENCES lifecycle_replay_ledgers(lifecycle_plan_id) ON DELETE CASCADE,
                memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                content_hash TEXT NOT NULL,
                evidence_reference_ids_json TEXT NOT NULL,
                access_context_hash TEXT NOT NULL,
                PRIMARY KEY (lifecycle_plan_id, memory_id)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_lifecycle_plans_exact_replay
                ON lifecycle_plans(
                    source_id, source_unit_id, target_unit_revision_id, status
                )""",
            """CREATE INDEX IF NOT EXISTS idx_lifecycle_replay_claims_memory
                ON lifecycle_replay_claims(memory_id)""",
        ],
    ),
    (
        61,
        "Remove exact revision replay ledgers",
        [
            "DROP INDEX IF EXISTS idx_lifecycle_replay_claims_memory",
            "DROP INDEX IF EXISTS idx_lifecycle_plans_exact_replay",
            "DROP TABLE IF EXISTS lifecycle_replay_claims",
            "DROP TABLE IF EXISTS lifecycle_replay_ledgers",
        ],
    ),
    (
        62,
        "Reset legacy directional contradiction summaries",
        [],
    ),
    (
        63,
        "Record explicit semantic relation direction",
        [
            "ALTER TABLE evidence_relations ADD COLUMN relation_direction TEXT",
            "ALTER TABLE relation_run_relations ADD COLUMN relation_direction TEXT",
        ],
    ),
    (
        64,
        "Add durable progressive relation discovery work",
        [
            """CREATE TABLE IF NOT EXISTS relation_discovery_work (
                id TEXT PRIMARY KEY,
                lifecycle_plan_id TEXT NOT NULL REFERENCES lifecycle_plans(id) ON DELETE CASCADE,
                memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                expected_content_hash TEXT NOT NULL,
                source_id TEXT NOT NULL,
                source_unit_id TEXT NOT NULL,
                source_unit_revision_id TEXT,
                doc_id TEXT NOT NULL,
                actor_user_id TEXT,
                entity_ids_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL CHECK (status IN ('pending','running','completed','failed','obsolete')),
                attempts INTEGER NOT NULL DEFAULT 0,
                lease_owner TEXT,
                lease_token TEXT,
                lease_until TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                UNIQUE (lifecycle_plan_id, memory_id, expected_content_hash)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_relation_discovery_work_status "
            "ON relation_discovery_work(status, lease_until, created_at)",
        ],
    ),
    (
        65,
        "Back off failed progressive relation discovery work",
        [
            "ALTER TABLE relation_discovery_work ADD COLUMN next_attempt_at TEXT",
            "DROP INDEX IF EXISTS idx_relation_discovery_work_status",
            "CREATE INDEX IF NOT EXISTS idx_relation_discovery_work_status "
            "ON relation_discovery_work(status, next_attempt_at, lease_until, created_at)",
        ],
    ),
    (
        66,
        "Preserve Configured Source identity on memory provenance projections",
        [
            """CREATE TABLE memory_sources_source_identity_new (
                memory_id        TEXT NOT NULL REFERENCES memories(id),
                doc_id           TEXT NOT NULL REFERENCES documents(doc_id),
                source_id        TEXT NOT NULL,
                source_type      TEXT NOT NULL,
                excerpt          TEXT,
                support_kind     TEXT NOT NULL DEFAULT 'extracted',
                added_at         TEXT NOT NULL DEFAULT (datetime('now')),
                source_updated_at TEXT,
                PRIMARY KEY (memory_id, source_id, doc_id)
            )""",
            """INSERT INTO memory_sources_source_identity_new (
                   memory_id, doc_id, source_id, source_type, excerpt,
                   support_kind, added_at, source_updated_at
               )
               SELECT memory_id, doc_id, source_id, source_type, excerpt,
                      support_kind, added_at, source_updated_at
                 FROM memory_sources""",
            "DROP TABLE memory_sources",
            "ALTER TABLE memory_sources_source_identity_new RENAME TO memory_sources",
            "CREATE INDEX IF NOT EXISTS idx_memory_sources_doc ON memory_sources(doc_id)",
            "CREATE INDEX IF NOT EXISTS idx_memory_sources_doc_kind ON memory_sources(doc_id, support_kind)",
            "CREATE INDEX IF NOT EXISTS idx_memory_sources_source ON memory_sources(source_id)",
            "DROP TABLE memory_search_metadata_trigram",
            """CREATE TABLE memory_search_metadata_trigram (
                memory_id        TEXT NOT NULL,
                source_id        TEXT NOT NULL,
                doc_id           TEXT NOT NULL,
                source_type      TEXT NOT NULL,
                metadata_compact TEXT NOT NULL,
                PRIMARY KEY (memory_id, source_id, doc_id)
            )""",
        ],
    ),
    (
        67,
        "Persist fenced local collection manifests",
        [
            """CREATE TABLE IF NOT EXISTS source_sync_snapshot_manifests (
                workspace_id        TEXT NOT NULL,
                source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                snapshot_id         TEXT NOT NULL,
                coverage            TEXT NOT NULL CHECK (coverage IN ('complete_snapshot', 'bounded_delta')),
                item_count          INTEGER NOT NULL CHECK (item_count >= 0),
                manifest_sha256     TEXT NOT NULL,
                local_agent_job_id  TEXT NOT NULL,
                local_agent_attempt_count INTEGER NOT NULL,
                source_activity_epoch INTEGER NOT NULL,
                source_config_revision TEXT NOT NULL,
                created_at          TEXT NOT NULL,
                PRIMARY KEY (workspace_id, source_id, snapshot_id)
            )""",
            """CREATE TABLE IF NOT EXISTS source_sync_snapshot_manifest_items (
                workspace_id        TEXT NOT NULL,
                source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                snapshot_id         TEXT NOT NULL,
                doc_id              TEXT NOT NULL,
                revision            TEXT NOT NULL,
                change_kind         TEXT NOT NULL CHECK (change_kind IN ('upsert', 'tombstone')),
                PRIMARY KEY (workspace_id, source_id, snapshot_id, doc_id)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_source_sync_manifest_item_attestation
               ON source_sync_snapshot_manifest_items(
                   workspace_id, source_id, doc_id, revision, change_kind, snapshot_id
               )""",
        ],
    ),
    (
        68,
        "Remove unused Entity kind and tag columns",
        [
            "ALTER TABLE entities DROP COLUMN entity_type",
            "ALTER TABLE entities DROP COLUMN tags",
            "ALTER TABLE memories DROP COLUMN tags",
            "ALTER TABLE agent_claims DROP COLUMN tags",
            "DROP TABLE memories_fts",
            """CREATE VIRTUAL TABLE memories_fts USING fts5(
                memory_id UNINDEXED,
                content,
                entities_text,
                tokenize='porter unicode61'
            )""",
            """INSERT INTO memories_fts (memory_id, content, entities_text)
               SELECT M.ID, M.CONTENT,
                      COALESCE((
                          SELECT GROUP_CONCAT(E.CANONICAL_NAME, ' ')
                            FROM MEMORY_ENTITIES ME
                            JOIN ENTITIES E ON E.ID = ME.ENTITY_ID
                           WHERE ME.MEMORY_ID = M.ID
                      ), '')
                 FROM MEMORIES M
                WHERE M.STATUS IN ('active', 'pending_review')""",
        ],
    ),
    (
        69,
        "Persist reusable identity pair decisions for relation discovery",
        [
            "ALTER TABLE relation_discovery_work ADD COLUMN preclassified_decisions_json TEXT NOT NULL DEFAULT '[]'",
        ],
    ),
    (
        70,
        "Fence learned entity aliases by lifecycle access context",
        [
            "ALTER TABLE entity_aliases RENAME TO entity_aliases_unscoped",
            """CREATE TABLE entity_aliases (
                alias               TEXT NOT NULL,
                alias_normalized    TEXT NOT NULL,
                canonical_id        INTEGER NOT NULL REFERENCES entities(id),
                source              TEXT NOT NULL,
                access_context_hash TEXT NOT NULL DEFAULT '',
                created_at          TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (alias_normalized, canonical_id, access_context_hash)
            )""",
            """INSERT INTO entity_aliases (
                   alias, alias_normalized, canonical_id, source,
                   access_context_hash, created_at
               )
               SELECT alias, alias_normalized, canonical_id, source, '', created_at
                 FROM entity_aliases_unscoped
                WHERE source IN ('manual', 'admin_manual', 'deterministic')""",
            "DROP TABLE entity_aliases_unscoped",
            "CREATE INDEX idx_entity_aliases_compact ON entity_aliases(REPLACE(alias_normalized, ' ', ''))",
            "DELETE FROM entity_alias_search_fts",
            """INSERT INTO entity_alias_search_fts (
                   entity_id, canonical_name, alias_normalized, search_text
               )
               SELECT e.id, e.canonical_name, e.canonical_name,
                      COALESCE(e.canonical_name, '') || ' ' || COALESCE(e.display_name, '')
                 FROM entities e
               UNION ALL
               SELECT ea.canonical_id, e.canonical_name, ea.alias_normalized,
                      COALESCE(ea.alias, '') || ' ' || COALESCE(ea.alias_normalized, '')
                 FROM entity_aliases ea
                 JOIN entities e ON e.id = ea.canonical_id
                WHERE ea.access_context_hash = ''
                  AND ea.source IN ('manual', 'admin_manual', 'deterministic')""",
        ],
    ),
    (
        71,
        "Stage recoverable Source Unit derivation batches",
        [
            """CREATE TABLE IF NOT EXISTS source_derivation_attempts (
                id                          TEXT PRIMARY KEY,
                source_id                   TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                source_unit_id              TEXT NOT NULL,
                base_unit_revision_id       TEXT,
                target_unit_revision_id     TEXT NOT NULL,
                projection_payload_json     TEXT NOT NULL,
                projection_payload_hash     TEXT NOT NULL,
                projection_identity_hash    TEXT NOT NULL,
                context_payload_json        TEXT NOT NULL,
                context_payload_hash        TEXT NOT NULL,
                context_identity_hash       TEXT NOT NULL,
                extraction_contract_version TEXT NOT NULL,
                status                      TEXT NOT NULL CHECK (
                    status IN ('pending', 'retryable_failure', 'completed', 'applied', 'superseded')
                ),
                created_at                  TEXT NOT NULL,
                updated_at                  TEXT NOT NULL,
                completed_at                TEXT,
                applied_at                  TEXT
            )""",
            """CREATE INDEX IF NOT EXISTS idx_source_derivation_attempts_source_status
               ON source_derivation_attempts(source_id, status, updated_at)""",
            """CREATE TABLE IF NOT EXISTS source_derivation_batches (
                derivation_id                TEXT NOT NULL
                    REFERENCES source_derivation_attempts(id) ON DELETE CASCADE,
                batch_id                     TEXT NOT NULL,
                input_payload_hash           TEXT NOT NULL,
                primary_observation_ids_json TEXT NOT NULL,
                status                       TEXT NOT NULL CHECK (
                    status IN ('pending', 'completed', 'retryable_failure')
                ),
                output_payload_json          TEXT,
                output_payload_hash          TEXT,
                error_type                   TEXT,
                error_code                   TEXT,
                error_fields_json            TEXT NOT NULL DEFAULT '[]',
                attempt_count                INTEGER NOT NULL DEFAULT 0,
                created_at                   TEXT NOT NULL,
                updated_at                   TEXT NOT NULL,
                completed_at                 TEXT,
                PRIMARY KEY (derivation_id, batch_id)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_source_derivation_batches_status
               ON source_derivation_batches(derivation_id, status, updated_at)""",
        ],
    ),
    (
        72,
        "Back off durable vector outbox retries",
        [
            "ALTER TABLE lifecycle_vector_outbox ADD COLUMN next_attempt_at TEXT",
            "ALTER TABLE source_deletion_vector_outbox ADD COLUMN next_attempt_at TEXT",
        ],
    ),
    (
        73,
        "Record lifecycle Review decisions",
        [
            "ALTER TABLE lifecycle_reviews ADD COLUMN review_note TEXT",
            "ALTER TABLE lifecycle_reviews ADD COLUMN reviewer TEXT",
        ],
    ),
    (
        74,
        "Correlate one source sync history result per durable run",
        [
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_history_run_id "
            "ON sync_history(run_id) WHERE run_id IS NOT NULL",
        ],
    ),
    (
        75,
        "Add durable Review vector outbox",
        [
            """CREATE TABLE IF NOT EXISTS review_vector_outbox (
                id TEXT PRIMARY KEY,
                review_id TEXT NOT NULL REFERENCES memory_reviews(id) ON DELETE CASCADE,
                memory_id TEXT NOT NULL,
                operation TEXT NOT NULL CHECK (operation IN ('upsert', 'delete')),
                status TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'failed')),
                attempts INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                next_attempt_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (review_id, memory_id, operation)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_review_vector_outbox_status
               ON review_vector_outbox(status, created_at)""",
        ],
    ),
    (
        76,
        "Add correlated agent runtime event ledger",
        [
            """CREATE TABLE IF NOT EXISTS agent_runtime_events (
                event_id                    TEXT PRIMARY KEY,
                schema_version              TEXT NOT NULL,
                event_name                  TEXT NOT NULL,
                outcome                     TEXT NOT NULL,
                reason_code                 TEXT NOT NULL,
                occurred_at                 TEXT NOT NULL,
                deployment_revision         TEXT,
                source_id                   TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                source_type                 TEXT NOT NULL,
                doc_id                      TEXT NOT NULL,
                source_unit_id              TEXT NOT NULL,
                target_unit_revision_id     TEXT NOT NULL,
                projection_run_id           TEXT NOT NULL,
                derivation_id               TEXT NOT NULL,
                batch_id                    TEXT NOT NULL,
                batch_attempt               INTEGER NOT NULL,
                extraction_contract_version TEXT NOT NULL,
                operation                   TEXT,
                provider                    TEXT,
                model                       TEXT,
                prompt_hash                 TEXT,
                candidate_hash              TEXT,
                observation_id              TEXT,
                observation_revision_id     TEXT,
                range_start                 INTEGER,
                range_end                   INTEGER,
                block_hash                  TEXT,
                quote_hash                  TEXT,
                quote_chars                 INTEGER,
                localization_mode           TEXT,
                attempt_count               INTEGER,
                retry_count                 INTEGER,
                fallback_count              INTEGER,
                attempt_index               INTEGER,
                structured_mode             TEXT,
                schema_transport            TEXT,
                requested_max_tokens        INTEGER,
                terminal_category           TEXT,
                error_code                  TEXT,
                finish_reason               TEXT,
                stop_reason                 TEXT,
                provider_request_id         TEXT,
                prompt_tokens               INTEGER,
                completion_tokens           INTEGER,
                total_tokens                INTEGER,
                response_chars              INTEGER,
                response_hash               TEXT,
                validation_location         TEXT,
                validation_rule             TEXT,
                json_error_line             INTEGER,
                json_error_column           INTEGER,
                candidate_count             INTEGER,
                rejected_count              INTEGER,
                occurrence_count            INTEGER NOT NULL DEFAULT 1,
                trace_id                    TEXT,
                span_id                     TEXT,
                trace_flags                 INTEGER
            )""",
            """CREATE INDEX IF NOT EXISTS idx_agent_runtime_time
               ON agent_runtime_events(occurred_at, event_id)""",
            """CREATE INDEX IF NOT EXISTS idx_agent_runtime_source_time
               ON agent_runtime_events(source_id, occurred_at, event_id)""",
            """CREATE INDEX IF NOT EXISTS idx_agent_runtime_type_reason
               ON agent_runtime_events(event_name, reason_code, occurred_at)""",
        ],
    ),
    (
        77,
        "Record content-free structured LLM attempt diagnostics",
        [
            "ALTER TABLE agent_runtime_events ADD COLUMN attempt_index INTEGER",
            "ALTER TABLE agent_runtime_events ADD COLUMN schema_transport TEXT",
            "ALTER TABLE agent_runtime_events ADD COLUMN requested_max_tokens INTEGER",
            "ALTER TABLE agent_runtime_events ADD COLUMN finish_reason TEXT",
            "ALTER TABLE agent_runtime_events ADD COLUMN stop_reason TEXT",
            "ALTER TABLE agent_runtime_events ADD COLUMN provider_request_id TEXT",
            "ALTER TABLE agent_runtime_events ADD COLUMN prompt_tokens INTEGER",
            "ALTER TABLE agent_runtime_events ADD COLUMN completion_tokens INTEGER",
            "ALTER TABLE agent_runtime_events ADD COLUMN total_tokens INTEGER",
            "ALTER TABLE agent_runtime_events ADD COLUMN response_chars INTEGER",
            "ALTER TABLE agent_runtime_events ADD COLUMN response_hash TEXT",
            "ALTER TABLE agent_runtime_events ADD COLUMN validation_location TEXT",
            "ALTER TABLE agent_runtime_events ADD COLUMN validation_rule TEXT",
            "ALTER TABLE agent_runtime_events ADD COLUMN json_error_line INTEGER",
            "ALTER TABLE agent_runtime_events ADD COLUMN json_error_column INTEGER",
        ],
    ),
    (
        78,
        "Add versioned agent assessments",
        [
            """CREATE TABLE IF NOT EXISTS agent_assessments (
                assessment_id      TEXT PRIMARY KEY,
                schema_version     TEXT NOT NULL,
                target_event_id    TEXT NOT NULL REFERENCES agent_runtime_events(event_id) ON DELETE CASCADE,
                criterion          TEXT NOT NULL,
                status             TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
                label              TEXT CHECK (label IN ('pass', 'fail', 'needs_review')),
                reason_code        TEXT NOT NULL,
                annotator_kind     TEXT NOT NULL CHECK (annotator_kind IN ('code', 'llm', 'human')),
                evaluator_name     TEXT NOT NULL,
                evaluator_version  TEXT NOT NULL,
                created_at         TEXT NOT NULL,
                occurrence_count   INTEGER NOT NULL DEFAULT 1
            )""",
            """CREATE INDEX IF NOT EXISTS idx_agent_assessment_event
               ON agent_assessments(target_event_id, assessment_id)""",
            """CREATE INDEX IF NOT EXISTS idx_agent_assessment_criterion
               ON agent_assessments(criterion, label, created_at)""",
        ],
    ),
    (
        79,
        "Separate agent operation, execution, and terminal event identity",
        [],
    ),
    (
        80,
        "Add immutable offline agent evaluation records",
        [
            """CREATE TABLE IF NOT EXISTS agent_evaluation_cases (
                case_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                case_kind TEXT NOT NULL,
                manifest_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_agent_evaluation_case_source
               ON agent_evaluation_cases(source_id, created_at, case_id)""",
            """CREATE TABLE IF NOT EXISTS accepted_ground_truth_revisions (
                ground_truth_revision_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL REFERENCES agent_evaluation_cases(case_id) ON DELETE CASCADE,
                rubric_hash TEXT NOT NULL,
                accepted_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_ground_truth_case
               ON accepted_ground_truth_revisions(case_id, accepted_at, ground_truth_revision_id)""",
            """CREATE TABLE IF NOT EXISTS agent_evaluation_cohorts (
                cohort_id TEXT PRIMARY KEY,
                manifest_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS agent_evaluation_runs (
                run_id TEXT PRIMARY KEY,
                cohort_id TEXT NOT NULL REFERENCES agent_evaluation_cohorts(cohort_id),
                status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
                candidate_manifest_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                payload_json TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_agent_evaluation_run_cohort
               ON agent_evaluation_runs(cohort_id, created_at, run_id)""",
            """CREATE TABLE IF NOT EXISTS agent_evaluation_results (
                result_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES agent_evaluation_runs(run_id) ON DELETE CASCADE,
                case_id TEXT NOT NULL REFERENCES agent_evaluation_cases(case_id) ON DELETE CASCADE,
                ground_truth_revision_id TEXT NOT NULL
                    REFERENCES accepted_ground_truth_revisions(ground_truth_revision_id) ON DELETE CASCADE,
                candidate_output_key TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('completed', 'error', 'artifact_unavailable')),
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                UNIQUE (run_id, case_id, candidate_output_key)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_agent_evaluation_result_run
               ON agent_evaluation_results(run_id, case_id, result_id)""",
            """CREATE INDEX IF NOT EXISTS idx_agent_evaluation_result_output_key
               ON agent_evaluation_results(candidate_output_key, status, created_at, result_id)""",
            """CREATE TABLE agent_assessments_v4 (
                assessment_id TEXT PRIMARY KEY,
                schema_version TEXT NOT NULL,
                target_event_id TEXT REFERENCES agent_runtime_events(event_id) ON DELETE CASCADE,
                target_result_id TEXT REFERENCES agent_evaluation_results(result_id) ON DELETE CASCADE,
                criterion TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
                label TEXT CHECK (label IN ('pass', 'fail', 'needs_review')),
                reason_code TEXT NOT NULL,
                annotator_kind TEXT NOT NULL CHECK (annotator_kind IN ('code', 'llm', 'human')),
                evaluator_name TEXT NOT NULL,
                evaluator_version TEXT NOT NULL,
                created_at TEXT NOT NULL,
                occurrence_count INTEGER NOT NULL DEFAULT 1,
                CHECK ((target_event_id IS NOT NULL) != (target_result_id IS NOT NULL))
            )""",
            """INSERT INTO agent_assessments_v4 (
                    assessment_id, schema_version, target_event_id, target_result_id,
                    criterion, status, label, reason_code, annotator_kind,
                    evaluator_name, evaluator_version, created_at, occurrence_count
                ) SELECT assessment_id, schema_version, target_event_id, NULL,
                    criterion, status, label, reason_code, annotator_kind,
                    evaluator_name, evaluator_version, created_at, occurrence_count
                FROM agent_assessments""",
            "DROP TABLE agent_assessments",
            "ALTER TABLE agent_assessments_v4 RENAME TO agent_assessments",
            """CREATE INDEX idx_agent_assessment_event
               ON agent_assessments(target_event_id, assessment_id)""",
            """CREATE INDEX idx_agent_assessment_result
               ON agent_assessments(target_result_id, assessment_id)""",
            """CREATE INDEX idx_agent_assessment_criterion
               ON agent_assessments(criterion, label, created_at)""",
        ],
    ),
    (
        81,
        "Add human calibration and evaluator content policy provenance",
        [
            """CREATE TABLE IF NOT EXISTS agent_evaluation_content_policies (
                content_policy_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                profile TEXT NOT NULL,
                policy_version TEXT NOT NULL,
                approved_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                UNIQUE (source_id, profile, policy_version)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_agent_evaluation_content_policy_source
               ON agent_evaluation_content_policies(source_id, profile, policy_version)""",
            "ALTER TABLE agent_assessments ADD COLUMN annotator_id TEXT",
            """ALTER TABLE agent_assessments ADD COLUMN content_policy_id TEXT
               REFERENCES agent_evaluation_content_policies(content_policy_id)""",
        ],
    ),
    (
        82,
        "Add exact semantic assessment reuse metadata",
        [
            "ALTER TABLE agent_assessments ADD COLUMN input_fingerprint TEXT",
            "ALTER TABLE agent_assessments ADD COLUMN confidence TEXT",
            "ALTER TABLE agent_assessments ADD COLUMN reused_from_assessment_id TEXT",
            """CREATE INDEX IF NOT EXISTS idx_agent_assessment_input_fingerprint
               ON agent_assessments(input_fingerprint, status, created_at, assessment_id)""",
        ],
    ),
    (
        83,
        "Add durable offline evaluation run execution leases",
        [
            """CREATE TABLE IF NOT EXISTS agent_evaluation_run_executions (
                run_id TEXT PRIMARY KEY
                    REFERENCES agent_evaluation_runs(run_id) ON DELETE CASCADE,
                state TEXT NOT NULL
                    CHECK (state IN ('queued', 'leased', 'completed', 'failed')),
                worker_id TEXT,
                lease_token TEXT,
                lease_expires_at TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_agent_evaluation_execution_claim
               ON agent_evaluation_run_executions(
                   state, lease_expires_at, created_at, run_id
               )""",
        ],
    ),
    (
        84,
        "Add durable external human-annotation bridge",
        [
            """CREATE TABLE IF NOT EXISTS external_annotation_tasks (
                task_id TEXT PRIMARY KEY,
                result_id TEXT NOT NULL
                    REFERENCES agent_evaluation_results(result_id) ON DELETE CASCADE,
                content_policy_id TEXT NOT NULL
                    REFERENCES agent_evaluation_content_policies(content_policy_id),
                provider TEXT NOT NULL,
                provider_project_ref TEXT NOT NULL,
                queue_id TEXT NOT NULL,
                observation_id TEXT,
                queue_item_id TEXT,
                provider_score_id TEXT,
                state TEXT NOT NULL CHECK (state IN (
                    'prepared', 'subject_prepared', 'subject_ready',
                    'queued', 'imported', 'conflict'
                )),
                lease_token TEXT,
                lease_expires_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                UNIQUE (provider, provider_project_ref, queue_id, observation_id),
                UNIQUE (provider, provider_project_ref, provider_score_id)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_external_annotation_task_lease
               ON external_annotation_tasks(
                   state, lease_expires_at, created_at, task_id
               )""",
        ],
    ),
    (
        85,
        "Allow human calibration before Ground Truth acceptance",
        [
            """CREATE TABLE IF NOT EXISTS agent_evaluation_candidates (
                candidate_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL
                    REFERENCES agent_evaluation_cases(case_id) ON DELETE CASCADE,
                output_hash TEXT NOT NULL,
                provenance_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_agent_evaluation_candidate_case
               ON agent_evaluation_candidates(case_id, created_at, candidate_id)""",
            """CREATE TABLE external_annotation_tasks_v2 (
                task_id TEXT PRIMARY KEY,
                result_id TEXT
                    REFERENCES agent_evaluation_results(result_id) ON DELETE CASCADE,
                candidate_id TEXT
                    REFERENCES agent_evaluation_candidates(candidate_id) ON DELETE CASCADE,
                content_policy_id TEXT NOT NULL
                    REFERENCES agent_evaluation_content_policies(content_policy_id),
                provider TEXT NOT NULL,
                provider_project_ref TEXT NOT NULL,
                queue_id TEXT NOT NULL,
                observation_id TEXT,
                queue_item_id TEXT,
                provider_score_id TEXT,
                state TEXT NOT NULL CHECK (state IN (
                    'prepared', 'subject_prepared', 'subject_ready',
                    'queued', 'imported', 'conflict'
                )),
                lease_token TEXT,
                lease_expires_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                CHECK ((result_id IS NOT NULL) != (candidate_id IS NOT NULL)),
                UNIQUE (provider, provider_project_ref, queue_id, observation_id),
                UNIQUE (provider, provider_project_ref, provider_score_id)
            )""",
            """INSERT INTO external_annotation_tasks_v2 (
                    task_id, result_id, candidate_id, content_policy_id, provider,
                    provider_project_ref, queue_id, observation_id, queue_item_id,
                    provider_score_id, state, lease_token, lease_expires_at,
                    created_at, updated_at, payload_json
                ) SELECT task_id, result_id, NULL, content_policy_id, provider,
                    provider_project_ref, queue_id, observation_id, queue_item_id,
                    provider_score_id, state, lease_token, lease_expires_at,
                    created_at, updated_at, payload_json
                FROM external_annotation_tasks""",
            "DROP TABLE external_annotation_tasks",
            "ALTER TABLE external_annotation_tasks_v2 RENAME TO external_annotation_tasks",
            """CREATE INDEX idx_external_annotation_task_lease
               ON external_annotation_tasks(
                   state, lease_expires_at, created_at, task_id
               )""",
            """CREATE TABLE agent_assessments_v5 (
                assessment_id TEXT PRIMARY KEY,
                schema_version TEXT NOT NULL,
                target_event_id TEXT
                    REFERENCES agent_runtime_events(event_id) ON DELETE CASCADE,
                target_result_id TEXT
                    REFERENCES agent_evaluation_results(result_id) ON DELETE CASCADE,
                target_candidate_id TEXT
                    REFERENCES agent_evaluation_candidates(candidate_id) ON DELETE CASCADE,
                criterion TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
                label TEXT CHECK (label IN ('pass', 'fail', 'needs_review')),
                reason_code TEXT NOT NULL,
                annotator_kind TEXT NOT NULL
                    CHECK (annotator_kind IN ('code', 'llm', 'human')),
                evaluator_name TEXT NOT NULL,
                evaluator_version TEXT NOT NULL,
                annotator_id TEXT,
                content_policy_id TEXT
                    REFERENCES agent_evaluation_content_policies(content_policy_id),
                input_fingerprint TEXT,
                confidence TEXT
                    CHECK (confidence IS NULL OR confidence IN ('low', 'medium', 'high')),
                reused_from_assessment_id TEXT,
                created_at TEXT NOT NULL,
                occurrence_count INTEGER NOT NULL DEFAULT 1,
                CHECK (
                    (target_event_id IS NOT NULL) +
                    (target_result_id IS NOT NULL) +
                    (target_candidate_id IS NOT NULL) = 1
                )
            )""",
            """INSERT INTO agent_assessments_v5 (
                    assessment_id, schema_version, target_event_id, target_result_id,
                    target_candidate_id, criterion, status, label, reason_code,
                    annotator_kind, evaluator_name, evaluator_version, annotator_id,
                    content_policy_id, input_fingerprint, confidence,
                    reused_from_assessment_id, created_at, occurrence_count
                ) SELECT assessment_id, schema_version, target_event_id, target_result_id,
                    NULL, criterion, status, label, reason_code, annotator_kind,
                    evaluator_name, evaluator_version, annotator_id,
                    content_policy_id, input_fingerprint, confidence,
                    reused_from_assessment_id, created_at, occurrence_count
                FROM agent_assessments""",
            "DROP TABLE agent_assessments",
            "ALTER TABLE agent_assessments_v5 RENAME TO agent_assessments",
            """CREATE INDEX idx_agent_assessment_event
               ON agent_assessments(target_event_id, assessment_id)""",
            """CREATE INDEX idx_agent_assessment_result
               ON agent_assessments(target_result_id, assessment_id)""",
            """CREATE INDEX idx_agent_assessment_candidate
               ON agent_assessments(target_candidate_id, assessment_id)""",
            """CREATE INDEX idx_agent_assessment_criterion
               ON agent_assessments(criterion, label, created_at)""",
            """CREATE INDEX idx_agent_assessment_input_fingerprint
               ON agent_assessments(input_fingerprint, status, created_at, assessment_id)""",
        ],
    ),
    (
        86,
        "Pin source-backed correction Reviews to the active Support Set",
        [
            "ALTER TABLE memory_reviews ADD COLUMN expected_support_set_hash TEXT",
        ],
    ),
    (
        87,
        "Separate projection-scope attestations from Source Unit content",
        [
            "ALTER TABLE source_sync_snapshot_manifests ADD COLUMN scope_attestations_json TEXT NOT NULL DEFAULT '[]'",
        ],
    ),
    (
        88,
        "Declare Evidence representation profiles on Observation Revisions",
        [
            "ALTER TABLE source_observation_revisions ADD COLUMN profile_name TEXT",
            "ALTER TABLE source_observation_revisions ADD COLUMN profile_version INTEGER",
            "ALTER TABLE source_observation_revisions ADD COLUMN coordinate_space TEXT",
            "ALTER TABLE source_observation_revisions ADD COLUMN representation_schema_name TEXT",
            "ALTER TABLE source_observation_revisions ADD COLUMN representation_schema_version INTEGER",
        ],
    ),
    (
        89,
        "Record typed Source derivation terminal reasons",
        [
            "ALTER TABLE source_derivation_attempts ADD COLUMN terminal_reason_code TEXT",
        ],
    ),
    (
        90,
        "Add Evidence Unit scoped Support and Context projection",
        [
            "ALTER TABLE evidence_units ADD COLUMN part_set_digest TEXT",
            """CREATE TABLE evidence_context_migration_map (
                evidence_unit_id TEXT NOT NULL,
                evidence_reference_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (evidence_unit_id, evidence_reference_id)
            )""",
            """INSERT INTO evidence_context_migration_map (
                    evidence_unit_id, evidence_reference_id, created_at
                ) SELECT evidence_unit_id, id, created_at
                    FROM evidence_references WHERE role = 'context'""",
            """CREATE TABLE evidence_references_v2 (
                id TEXT PRIMARY KEY,
                evidence_unit_id TEXT REFERENCES evidence_units(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('primary', 'required', 'context')),
                part_kind TEXT CHECK (part_kind IS NULL OR part_kind IN ('text', 'artifact')),
                anchor_kind TEXT NOT NULL,
                observation_id TEXT NOT NULL REFERENCES source_observations(id) ON DELETE CASCADE,
                observation_revision_id TEXT NOT NULL REFERENCES source_observation_revisions(id),
                fragment_id TEXT,
                range_start INTEGER,
                range_end INTEGER,
                raw_content_sha256 TEXT,
                presentation_sha256 TEXT,
                excerpt TEXT,
                artifact_metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                CHECK (
                    (role IN ('primary', 'required') AND evidence_unit_id IS NOT NULL)
                    OR (role = 'context' AND evidence_unit_id IS NULL)
                )
            )""",
            """INSERT INTO evidence_references_v2 (
                    id, evidence_unit_id, role, anchor_kind, observation_id,
                    observation_revision_id, fragment_id, range_start, range_end,
                    created_at
                ) SELECT id,
                    CASE WHEN role = 'context' THEN NULL ELSE evidence_unit_id END,
                    role, anchor_kind, observation_id, observation_revision_id,
                    fragment_id, range_start, range_end, created_at
                    FROM evidence_references""",
            "DROP TABLE evidence_references",
            "ALTER TABLE evidence_references_v2 RENAME TO evidence_references",
            """CREATE TABLE IF NOT EXISTS memory_unit_support_assertions (
                id TEXT PRIMARY KEY,
                memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                evidence_unit_id TEXT NOT NULL REFERENCES evidence_units(id) ON DELETE CASCADE,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                access_context_hash TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                removed_at TEXT,
                UNIQUE (memory_id, evidence_unit_id)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_memory_unit_support_assertions_active
               ON memory_unit_support_assertions(memory_id, active)""",
            """CREATE TABLE IF NOT EXISTS evidence_context_associations (
                id TEXT PRIMARY KEY,
                evidence_unit_id TEXT NOT NULL REFERENCES evidence_units(id) ON DELETE CASCADE,
                evidence_reference_id TEXT NOT NULL REFERENCES evidence_references(id) ON DELETE CASCADE,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                removed_at TEXT,
                UNIQUE (evidence_unit_id, evidence_reference_id)
            )""",
            """CREATE TABLE IF NOT EXISTS system_contract_markers (
                marker_key TEXT PRIMARY KEY,
                marker_value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""",
            """INSERT OR IGNORE INTO system_contract_markers (
                    marker_key, marker_value, updated_at
                ) VALUES ('support_scope_version', 'reference-set-v1', datetime('now'))""",
        ],
    ),
    (
        91,
        "Persist local-agent retry due time",
        ["ALTER TABLE local_agent_jobs ADD COLUMN next_attempt_at TEXT"],
    ),
    (
        92,
        "Persist Source derivation authority-plan identity",
        [
            "ALTER TABLE source_derivation_attempts ADD COLUMN authority_plan_identity_json TEXT",
        ],
    ),
    (
        93,
        "Associate successful Support validation with its Lifecycle Plan",
        ["ALTER TABLE memory_unit_support_assertions ADD COLUMN validation_plan_id TEXT REFERENCES lifecycle_plans(id)"],
    ),
    (94, "Persist typed Source derivation inference stages", ["""CREATE TABLE IF NOT EXISTS source_derivation_work (
    derivation_id TEXT NOT NULL REFERENCES source_derivation_attempts(id) ON DELETE CASCADE,
    work_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (derivation_id, work_id)
);
"""]),
    (
        95,
        "Record cross-document discovery as relations with re-runnable work",
        [
            "ALTER TABLE relation_discovery_work ADD COLUMN error_code TEXT",
            "ALTER TABLE relation_discovery_work ADD COLUMN run_generation INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE relation_discovery_work ADD COLUMN classifier_version TEXT",
            "ALTER TABLE relation_discovery_work DROP COLUMN preclassified_decisions_json",
            """UPDATE relation_discovery_work
                  SET classifier_version = (
                      SELECT rr.classifier_version FROM relation_runs rr
                       WHERE json_extract(rr.audit_json, '$.work_id') = relation_discovery_work.id
                       ORDER BY rr.completed_at DESC, rr.id DESC
                       LIMIT 1
                  )
                WHERE status = 'completed' AND classifier_version IS NULL""",
            """UPDATE relation_discovery_work
                  SET error_code = substr(error, 1, instr(error, ':') - 1)
                WHERE status = 'failed' AND error_code IS NULL AND instr(error, ':') > 1""",
        ],
    ),
    (
        96,
        "Remove contradiction counts superseded by cross-document relations",
        ["DROP TABLE IF EXISTS memory_contradictions"],
    ),
    (
        97,
        "Move workspaces without reference-scoped Support onto Evidence Unit Support",
        [
            """UPDATE system_contract_markers
                  SET marker_value = 'evidence-unit-set-v2', updated_at = datetime('now')
                WHERE marker_key = 'support_scope_version'
                  AND marker_value = 'reference-set-v1'""",
        ],
    ),
    (
        98,
        "Remove reference-scoped Support storage",
        [
            "DROP TABLE IF EXISTS support_cutover_lease",
            "DROP TABLE IF EXISTS support_cutover_reports",
            "DROP TABLE IF EXISTS memory_support_assertions",
        ],
    ),
    (
        99,
        "Remove lifecycle cutover storage",
        [
            "DROP TABLE IF EXISTS lifecycle_cutover_findings",
            "DROP TABLE IF EXISTS lifecycle_backfill_jobs",
        ],
    ),
    (
        100,
        "Reprocess Source Units at their current revision from their stored input",
        [
            "ALTER TABLE source_sync_runs ADD COLUMN reprocess_document_ids_json TEXT",
            "ALTER TABLE documents ADD COLUMN item_extra_json TEXT",
        ],
    ),
    (
        101,
        "Record the page version time on current Confluence page body revisions",
        [
            # A Confluence document's time is its page version time, which is the
            # source time of the current page body revision.
            """UPDATE source_observation_revisions
                  SET observed_at = (
                      SELECT d.last_modified
                        FROM source_observations so
                        JOIN source_units su ON su.id = so.source_unit_id
                        JOIN documents d
                          ON d.doc_id = json_extract(su.locator_json, '$.document_id')
                         AND d.source = su.source_id
                       WHERE so.id = source_observation_revisions.observation_id
                  )
                WHERE observed_at IS NULL
                  AND id IN (
                      SELECT so.current_revision_id
                        FROM source_observations so
                        JOIN source_units su ON su.id = so.source_unit_id
                       WHERE so.observation_type = 'page_body'
                         AND su.unit_type = 'confluence_page'
                  )""",
        ],
    ),
    (
        102,
        "Classify every stored Jira changelog revision",
        # Observation Revisions are content-addressed, so a stored row is reused
        # whenever its content is projected again; the classification is
        # computed from that content (see _classify_jira_changelog_revisions_unlocked).
        [],
    ),
    (
        103,
        "Supersede unapplied reprocess derivations staged from stored input",
        # Only a reprocess stages a derivation without a Support baseline.
        # Before stored input was kept current, a reprocess could stage one from
        # raw content older than the committed revision; applying it would
        # regress the Unit (see _supersede_stored_input_reprocess_derivations_unlocked).
        [],
    ),
    (
        104,
        "Record stored input on the Source Unit revision it was projected into",
        # The Document row held one Source's stored input although several
        # Sources can include the same Document. Each current Unit whose Source
        # wrote that row keeps it as the input of its current revision; the
        # other Units get input at their next committed revision (see
        # _move_stored_input_to_source_units_unlocked).
        [],
    ),
    (
        105,
        "Remove the Source activity epoch",
        # Source activity leases, local-agent job leases, and derivation
        # identities fence Source writes. An unapplied derivation
        # whose context carries the epoch no longer matches its identity and is
        # superseded; the columns are dropped where a database created before
        # this version still has them (see _remove_source_activity_epoch_unlocked).
        [],
    ),
    (
        106,
        "Record cross-document relations by label only",
        # The relation classifier returns only a label. The column is
        # dropped where a database created before this version still has it.
        [],
    ),
    (
        107,
        "Remove Memory and agent claim confidence",
        # No lifecycle, ranking, filtering or hook decision reads a confidence.
        # The columns are dropped where a database created before this version
        # still has them.
        [],
    ),
    (
        108,
        "Remove the workspace-wide sync schedule",
        # Sources sync on their own schedules only.
        ["DROP TABLE IF EXISTS schedule_config"],
    ),
    (109, "Persist source-bound text interpretation on Evidence references", [
        "ALTER TABLE evidence_references ADD COLUMN text_view_json TEXT",
    ]),
    (110, "Persist focused Evidence presentation separately from source excerpts", [
        "ALTER TABLE evidence_references ADD COLUMN display_text TEXT",
    ]),
    (
        111,
        "Keep Context only for the Observation a Primary answers",
        # Context is the Observation a claim's Primary answers by a declared
        # reply. An association to an Observation that only preceded the Primary
        # is deactivated (see _deactivate_context_without_declared_reply_unlocked).
        [],
    ),
    (
        112,
        "Record why a sync run skipped its absence check",
        # A run whose scope listing did not complete removes nothing and says
        # why in its sync history.
        ["ALTER TABLE sync_history ADD COLUMN absence_check_skipped_reason TEXT"],
    ),
    (
        113,
        "Configure the generation and embedding models as bindings",
        # Each kind of model has an active and a candidate binding, and API
        # keys are stored encrypted. Settings held by the single-row
        # llm_config table become active bindings once the process hands over
        # the configuration that completes them (see translate_llm_config).
        [
            """CREATE TABLE IF NOT EXISTS model_bindings (
                kind             TEXT NOT NULL CHECK (kind IN ('generation', 'embedding')),
                slot             TEXT NOT NULL CHECK (slot IN ('active', 'candidate')),
                provider         TEXT NOT NULL,
                endpoint         TEXT,
                origin           TEXT NOT NULL,
                auth_strategy    TEXT NOT NULL CHECK (auth_strategy IN ('api_key', 'none', 'environment')),
                options_json     TEXT NOT NULL DEFAULT '{}',
                secret_ref       TEXT,
                model_id         TEXT NOT NULL,
                route            TEXT NOT NULL,
                parameters_json  TEXT NOT NULL DEFAULT '{}',
                config_source    TEXT NOT NULL,
                state            TEXT NOT NULL CHECK (state IN ('not_validated', 'ready', 'needs_revalidation')),
                validated_at             TEXT,
                validation_digest        TEXT,
                validation_facts_json    TEXT,
                validation_error_code    TEXT,
                updated_at       TEXT NOT NULL,
                PRIMARY KEY (kind, slot)
            )""",
            """CREATE TABLE IF NOT EXISTS model_secrets (
                id          TEXT PRIMARY KEY,
                ciphertext  TEXT NOT NULL,
                origin      TEXT NOT NULL,
                last4       TEXT NOT NULL,
                created_at  TEXT NOT NULL
            )""",
        ],
    ),
    (
        114,
        "Record each Memory vector index with the fingerprint it was built with",
        # One index is in use and one may be building. A generation binding
        # may state its model's token limits.
        [
            "ALTER TABLE model_bindings ADD COLUMN token_limits_json TEXT NOT NULL DEFAULT '{}'",
            """CREATE TABLE IF NOT EXISTS vector_indexes (
                id                   TEXT PRIMARY KEY,
                fingerprint          TEXT NOT NULL,
                collection_name      TEXT NOT NULL,
                state                TEXT NOT NULL CHECK (state IN ('building', 'active', 'failed', 'retired')),
                adopted              INTEGER NOT NULL DEFAULT 0,
                dimension            INTEGER NOT NULL,
                profile_json         TEXT NOT NULL DEFAULT '{}',
                binding_slot         TEXT CHECK (binding_slot IN ('active', 'candidate')),
                binding_saved_at     TEXT,
                memory_count         INTEGER,
                vector_count         INTEGER NOT NULL DEFAULT 0,
                error_code           TEXT,
                lease_expires_epoch  INTEGER,
                runner_json          TEXT,
                created_at           TEXT NOT NULL,
                started_at           TEXT,
                finished_at          TEXT,
                activated_at         TEXT
            )""",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_vector_indexes_one_active "
            "ON vector_indexes(state) WHERE state = 'active'",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_vector_indexes_one_building "
            "ON vector_indexes(state) WHERE state = 'building'",
        ],
    ),
    (
        115,
        "Rebuild each Memory's FTS5 row from its linked entities",
        [],
    ),
    (
        116,
        "Record failed Source items in a ledger and the release of each Source derivation",
        # A failed Document is retried from the ledger, once by each later
        # release. A derivation staged by another release, including every
        # derivation staged before this migration, is not resumed.
        [
            """CREATE TABLE IF NOT EXISTS source_item_failures (
                source_id           TEXT NOT NULL,
                document_id         TEXT NOT NULL,
                source_unit_id      TEXT,
                title               TEXT,
                stage               TEXT NOT NULL,
                error_code          TEXT,
                error_class         TEXT NOT NULL,
                message             TEXT NOT NULL,
                retryable           INTEGER NOT NULL CHECK (retryable IN (0, 1)),
                release             TEXT NOT NULL,
                failures_in_release INTEGER NOT NULL CHECK (failures_in_release > 0),
                item_json           TEXT,
                first_failed_at     TEXT NOT NULL,
                last_failed_at      TEXT NOT NULL,
                PRIMARY KEY (source_id, document_id)
            )""",
            "ALTER TABLE source_derivation_attempts ADD COLUMN release TEXT",
        ],
    ),
    (
        117,
        "Record the release of each relation discovery work failure",
        # Failed or exhausted work is re-run once by each later release. Work
        # that failed before this migration records no release, so the next
        # start re-runs it.
        ["ALTER TABLE relation_discovery_work ADD COLUMN release TEXT"],
    ),
    (
        118,
        "Record whether a Source sync run retries every failed Document",
        [
            "ALTER TABLE source_sync_runs ADD COLUMN retry_failed_items INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE source_sync_runs ADD COLUMN rerun_retry_failed_items INTEGER NOT NULL DEFAULT 0",
        ],
    ),
    (
        119,
        "Record whether a generation model answers in a response schema, as its provider's listing declares",
        # A binding stored before this migration declares nothing, and LiteLLM's
        # model map keeps deciding for it.
        [
            "ALTER TABLE model_bindings ADD COLUMN native_schema INTEGER "
            "CHECK (native_schema IN (0, 1))",
        ],
    ),
    (
        120,
        "Record how many document parts a sync run left unread by the generation model",
        # A run can succeed although some parts of its Documents produced no
        # usable model answer or did not fit the model; its sync history
        # counts them.
        ["ALTER TABLE sync_history ADD COLUMN skipped_reading_group_count INTEGER NOT NULL DEFAULT 0"],
    ),
    (
        121,
        "Remove Memory extraction context",
        # A Memory's source text is its Evidence excerpt. The column is dropped
        # where a database created before this version still has it.
        [],
    ),
    (
        122,
        "Collect conversation Sources through the shared conversation layer",
        # The layer finds a message's Unit by its Observation's provider key,
        # keeps the request and Collection Manifest of each collection attempt, and names
        # thread and window Units by conversation Unit Types. Teams Units keep
        # their ids and keys; the data step renames their Unit Type by key
        # prefix and records each thread's root in its locator.
        [
            "CREATE INDEX IF NOT EXISTS idx_source_observations_provider_key "
            "ON source_observations(source_id, observation_type, provider_key)",
            """CREATE TABLE IF NOT EXISTS conversation_collection_requests (
                workspace_id          TEXT NOT NULL,
                source_id             TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                collection_attempt_id TEXT NOT NULL,
                request_json          TEXT NOT NULL,
                issued_at             TEXT NOT NULL,
                PRIMARY KEY (workspace_id, source_id, collection_attempt_id)
            )""",
            """CREATE TABLE IF NOT EXISTS conversation_collection_manifests (
                workspace_id          TEXT NOT NULL,
                source_id             TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                collection_attempt_id TEXT NOT NULL,
                manifest_json         TEXT NOT NULL,
                manifest_sha256       TEXT NOT NULL,
                received_at           TEXT NOT NULL,
                PRIMARY KEY (workspace_id, source_id, collection_attempt_id)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_conversation_collection_manifests_received "
            "ON conversation_collection_manifests(workspace_id, source_id, received_at)",
            """CREATE TABLE IF NOT EXISTS conversation_collection_bodies (
                workspace_id          TEXT NOT NULL,
                source_id             TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                collection_attempt_id TEXT NOT NULL,
                conversation_id       TEXT NOT NULL,
                message_id            TEXT NOT NULL,
                revision              TEXT NOT NULL,
                record_json           TEXT NOT NULL,
                artifacts_json        TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY (workspace_id, source_id, collection_attempt_id, conversation_id, message_id)
            )""",
        ],
    ),
    (
        123,
        "Drop projection-scope attestations from document snapshot manifests",
        # A conversation Source proves its removals with its Collection
        # Manifest; no other Source attests a projection scope.
        [],
    ),
    (
        124,
        "Bound each Teams Source's Initial History",
        # Every Teams sync polls the whole Initial History.
        [],
    ),
    (
        125,
        "Record a request to stop a running sync",
        # The worker running the sync sees the request at its next heartbeat.
        ["ALTER TABLE source_sync_runs ADD COLUMN stop_requested_at TEXT"],
    ),
    (
        126,
        "Complete Projection Scope transitions by their committed members",
        # A transition records each listed Document committed under it and
        # completes once its listing is covered, so it keeps no coverage. A
        # later scope change supersedes an open transition and names it as
        # its predecessor.
        [
            """CREATE TABLE projection_scope_transitions_v2 (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                previous_scope_json TEXT NOT NULL,
                target_scope_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('pending', 'running', 'applied', 'failed', 'superseded')
                ),
                predecessor_transition_id TEXT,
                run_id TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            )""",
            """INSERT INTO projection_scope_transitions_v2 (
                    id, source_id, previous_scope_json, target_scope_json, status,
                    predecessor_transition_id, run_id, error, created_at, updated_at,
                    completed_at
                ) SELECT id, source_id, previous_scope_json, target_scope_json, status,
                    NULL, run_id, error, created_at, updated_at, completed_at
                FROM projection_scope_transitions""",
            "DROP TABLE projection_scope_transitions",
            "ALTER TABLE projection_scope_transitions_v2 RENAME TO projection_scope_transitions",
            "CREATE INDEX IF NOT EXISTS idx_projection_scope_transitions_source "
            "ON projection_scope_transitions(source_id, created_at)",
            """CREATE TABLE IF NOT EXISTS projection_scope_transition_members (
                transition_id TEXT NOT NULL
                    REFERENCES projection_scope_transitions(id) ON DELETE CASCADE,
                doc_id TEXT NOT NULL,
                unit_revision_id TEXT NOT NULL,
                PRIMARY KEY (transition_id, doc_id)
            )""",
        ],
    ),
    (
        127,
        "Store device confirmations, device excluded-scope listings and the confirmation count",
        # A device snapshot is issued the unlisted items it must confirm,
        # stores the answers, and keeps what it listed in each excluded scope
        # of a transition. A sync history row counts the unlisted items
        # confirmed still present.
        [
            """CREATE TABLE IF NOT EXISTS source_sync_snapshot_confirmations (
                workspace_id TEXT NOT NULL,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                snapshot_id TEXT NOT NULL,
                doc_id TEXT NOT NULL,
                provider_key TEXT NOT NULL,
                answer TEXT CHECK (answer IN ('absent', 'exists', 'hidden', 'failed')),
                cause TEXT,
                answered_at TEXT,
                PRIMARY KEY (workspace_id, source_id, snapshot_id, doc_id)
            )""",
            """CREATE TABLE IF NOT EXISTS source_sync_snapshot_excluded_listings (
                workspace_id TEXT NOT NULL,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                snapshot_id TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                doc_id TEXT,
                rejection TEXT,
                CHECK (doc_id IS NULL OR rejection IS NULL)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_source_sync_snapshot_excluded_listings_snapshot "
            "ON source_sync_snapshot_excluded_listings(workspace_id, source_id, snapshot_id, scope_key)",
            "ALTER TABLE sync_history ADD COLUMN unlisted_present_count INTEGER",
        ],
    ),
    (
        128,
        "Record on a scope transition that its next device job carries the excluded scopes",
        # A device lists the excluded scopes only when its job carries them; a
        # run that reached the step that lists them marks the transition so
        # the next job does, even when deferred commits keep listed Documents
        # from being members.
        [
            "ALTER TABLE projection_scope_transitions ADD COLUMN excluded_scopes_due INTEGER NOT NULL DEFAULT 0 "
            "CHECK (excluded_scopes_due IN (0, 1))",
        ],
    ),
    (
        129,
        "Record how many items a scope transition's latest listing of its target holds",
        # Source health shows an open transition's progress: the listed items
        # committed under it out of the items its target scope lists.
        [
            "ALTER TABLE projection_scope_transitions ADD COLUMN listed_count INTEGER "
            "CHECK (listed_count IS NULL OR listed_count >= 0)",
        ],
    ),
    (
        130,
        "Remove the per-Source lifecycle gate",
        # Every Source applies its lifecycle Plans under the planner's
        # current-Support check and the Plan stale guards.
        ["DROP TABLE IF EXISTS source_lifecycle_gates"],
    ),
    (
        131,
        "Remove agent-session capture storage",
        # Coding agents write memory only through the confirmed create_memory
        # tool. The data step first retires every remaining agent-session
        # Source as Source deletion does; the Agent Knowledge and receipt
        # tables then go, their indexes with them. Claims go before the
        # concepts they name, and citations before their claims.
        [
            "DROP TABLE IF EXISTS agent_claim_citations",
            "DROP TABLE IF EXISTS agent_claims",
            "DROP TABLE IF EXISTS agent_concepts",
            "DROP TABLE IF EXISTS agent_session_receipts",
            "DROP TABLE IF EXISTS agent_hook_receipts",
        ],
    ),
    (
        132,
        "Remove the password user table",
        # Callers reach the Admin API as the principal the deployment
        # resolves; the service keeps no accounts or password hashes.
        ["DROP TABLE IF EXISTS users"],
    ),
    (
        133,
        "Name each Jira Source's authentication method",
        # A Jira configuration names its authentication method; a new Source
        # defaults to a personal access token.
        [],
    ),
    (
        134,
        "Acquire document Sources on their execution device",
        # A document Source's acquisition runs on the server or on one device
        # of its execution owner (ADR 0058). Each daemon installation keeps
        # one row with its latest device report; a local-agent job names the
        # device that runs it and records the attempt's lease, its device and
        # the acquisition contract it was leased under, and counts the
        # attempts that ended outside its retry budget. A device run submits
        # its acquisition manifest, and the server answers what the run needs
        # beyond discovery. Package snapshots and their confirmations have no
        # writer left.
        [
            """CREATE TABLE IF NOT EXISTS source_acquisition_manifests (
                workspace_id TEXT NOT NULL,
                source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                snapshot_id TEXT NOT NULL,
                manifest_sha256 TEXT NOT NULL,
                manifest_json TEXT NOT NULL,
                requests_json TEXT NOT NULL,
                answers_json TEXT,
                acquisition_started_at TEXT NOT NULL,
                local_agent_job_id TEXT NOT NULL,
                local_agent_attempt_count INTEGER NOT NULL,
                source_config_revision TEXT NOT NULL,
                created_at TEXT NOT NULL,
                answered_at TEXT,
                PRIMARY KEY (workspace_id, source_id, snapshot_id)
            )""",
            "DROP TABLE IF EXISTS local_agent_heartbeats",
            """CREATE TABLE IF NOT EXISTS local_agent_devices (
                user_id TEXT NOT NULL,
                device_id TEXT NOT NULL,
                name TEXT NOT NULL,
                version TEXT NOT NULL,
                acquisition_contracts_json TEXT NOT NULL,
                sources_json TEXT NOT NULL DEFAULT '{}',
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (user_id, device_id)
            )""",
            "ALTER TABLE local_agent_jobs ADD COLUMN device_id TEXT",
            "ALTER TABLE local_agent_jobs ADD COLUMN lease_device_id TEXT",
            "ALTER TABLE local_agent_jobs ADD COLUMN leased_at TEXT",
            "ALTER TABLE local_agent_jobs ADD COLUMN acquisition_contract INTEGER",
            "ALTER TABLE local_agent_jobs ADD COLUMN uncounted_attempt_count INTEGER NOT NULL DEFAULT 0",
            """ALTER TABLE sources ADD COLUMN executor TEXT NOT NULL DEFAULT 'server'
               CHECK (executor IN ('server', 'device'))""",
            "ALTER TABLE sources ADD COLUMN execution_device_id TEXT",
            "DROP TABLE IF EXISTS source_sync_snapshot_confirmations",
            "DROP TABLE IF EXISTS source_sync_snapshot_excluded_listings",
            "DROP INDEX IF EXISTS idx_source_sync_manifest_item_attestation",
            "DROP TABLE IF EXISTS source_sync_snapshot_manifest_items",
            "DROP TABLE IF EXISTS source_sync_snapshot_manifests",
        ],
    ),
    (
        135,
        "Remove the Sources of the type the documentation website replaced",
        # The documentation website type replaces the type that read GitHub
        # Pages sites (ADR 0060), whose configurations, Document ids and token
        # mode it does not read. The data step deletes each such Source as
        # Source deletion does; its owner adds the site again.
        [],
    ),
    (
        136,
        "Add Source Passages and record each Unit's current title",
        # The data step records each Unit's latest Unit Title from its
        # projection runs. Passages of the current revisions are compiled
        # afterwards, in the background, by compile_stale_passages.
        [
            "ALTER TABLE source_units ADD COLUMN title_json TEXT",
            "ALTER TABLE source_observation_revisions ADD COLUMN passage_compiler_version INTEGER",
            *SOURCE_PASSAGE_STATEMENTS,
        ],
    ),
    (
        137,
        "Record the collection of each corpus a vector index holds",
        # The data step moves each index's collection and counts into its
        # Memory row and names its Source Passage collection, which the
        # passage outbox fills; then it drops the moved columns.
        [
            """CREATE TABLE IF NOT EXISTS vector_index_collections (
                index_id        TEXT NOT NULL REFERENCES vector_indexes(id) ON DELETE CASCADE,
                corpus          TEXT NOT NULL CHECK (corpus IN ('memory', 'passage')),
                collection_name TEXT NOT NULL,
                item_count      INTEGER,
                vector_count    INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (index_id, corpus)
            )""",
        ],
    ),
    (
        138,
        "Record the module of each migration, and keep a vector corpus name as text",
        [
            """CREATE TABLE schema_migrations_by_module (
                module      TEXT NOT NULL DEFAULT 'core',
                version     INTEGER NOT NULL,
                description TEXT NOT NULL,
                applied_at  TEXT NOT NULL,
                PRIMARY KEY (module, version)
            )""",
            """INSERT INTO schema_migrations_by_module (module, version, description, applied_at)
               SELECT 'core', version, description, applied_at FROM schema_migrations""",
            "DROP TABLE schema_migrations",
            "ALTER TABLE schema_migrations_by_module RENAME TO schema_migrations",
            """CREATE TABLE vector_index_collections_by_name (
                index_id        TEXT NOT NULL REFERENCES vector_indexes(id) ON DELETE CASCADE,
                corpus          TEXT NOT NULL,
                collection_name TEXT NOT NULL,
                item_count      INTEGER,
                vector_count    INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (index_id, corpus)
            )""",
            """INSERT INTO vector_index_collections_by_name
                   (index_id, corpus, collection_name, item_count, vector_count)
               SELECT index_id, corpus, collection_name, item_count, vector_count
                 FROM vector_index_collections""",
            "DROP TABLE vector_index_collections",
            "ALTER TABLE vector_index_collections_by_name RENAME TO vector_index_collections",
        ],
    ),
]

# Migrations that rebuild a table other tables refer to run with foreign key
# enforcement off. SQLite ignores that setting inside a transaction, so the
# migration runner turns enforcement off before the migration's transaction
# begins and on again once it has ended.
_MIGRATIONS_WITHOUT_FOREIGN_KEYS = frozenset({44, 90})

# The migration that adds Source Passages; a migration replayed from an older
# schema runs before their tables exist.
_SOURCE_PASSAGES_MIGRATION = 136


# The type the documentation website replaced; migration 135 removes its Sources.
_REPLACED_PAGES_SOURCE_TYPE = "github_pages"


def _replaced_pages_site(config_json: object) -> str:
    """The site a removed GitHub Pages Source read, from whichever URL its stored configuration holds."""

    try:
        config = json.loads(str(config_json or "{}"))
    except ValueError:
        return "an unknown site"
    if not isinstance(config, dict):
        return "an unknown site"
    pages = config.get("pages")
    first_page = pages[0] if isinstance(pages, list) and pages else None
    for value in (config.get("base_url"), config.get("root_url"), config.get("page_url"), first_page):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "an unknown site"


def latest_schema_version() -> int:
    """Return the newest schema version this release migrates a database to."""
    return max(version for version, _description, _statements in MIGRATIONS)


def _pending_migration_versions(applied: Collection[int]) -> list[int]:
    return [version for version, _description, _statements in MIGRATIONS if version not in applied]


class MigrationFailed(UpgradeError):
    """A pending migration failed and was rolled back."""


class SchemaNewerThanRelease(UpgradeError):
    """The database records a migration this release does not know."""

