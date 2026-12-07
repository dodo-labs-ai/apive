"""The SQLite schema: tables, indexes, FTS tables and the reindex write-refusal triggers."""

from __future__ import annotations

import logging

from apive.storage.passages import SOURCE_PASSAGE_STATEMENTS
from apive.storage.vector_index_errors import (
    REINDEX_IN_PROGRESS,
)



logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Schema (v1)
# ---------------------------------------------------------------------------

# Memory relations between two Memories, bound to both contents, and
# the dismissals people record for them. A pair is stored lower Memory id first.
# Each side keeps the Evidence time the relation was decided on, as the
# classifier saw it: a UTC instant, or a UTC date under a contract that read
# dates. An updates pair is stored only when those times order it. A classifier
# relation names the discovery work that recorded it, and that work's next
# completed run replaces it.
_MEMORY_RELATION_DDL = """
CREATE TABLE IF NOT EXISTS cross_document_relations (
    memory_low_id       TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    memory_high_id      TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    label               TEXT NOT NULL CHECK (label IN ('equivalent', 'updates', 'contradicts')),
    low_content_hash    TEXT NOT NULL,
    high_content_hash   TEXT NOT NULL,
    low_evidence_time   TEXT,
    high_evidence_time  TEXT,
    classifier_version  TEXT,
    relation_run_id     TEXT,
    discovery_work_id   TEXT,
    decided_by          TEXT NOT NULL CHECK (decided_by IN ('classifier', 'review')),
    decided_at          TEXT NOT NULL,
    PRIMARY KEY (memory_low_id, memory_high_id),
    CHECK (memory_low_id < memory_high_id),
    CHECK (
        label <> 'updates'
        OR (low_evidence_time IS NOT NULL AND high_evidence_time IS NOT NULL
            AND low_evidence_time <> high_evidence_time)
    )
);
CREATE INDEX IF NOT EXISTS idx_cross_document_relations_high
    ON cross_document_relations(memory_high_id);
CREATE INDEX IF NOT EXISTS idx_cross_document_relations_work
    ON cross_document_relations(discovery_work_id);

CREATE TABLE IF NOT EXISTS cross_document_relation_dismissals (
    id                  TEXT PRIMARY KEY,
    memory_low_id       TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    memory_high_id      TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    label               TEXT NOT NULL CHECK (label IN ('equivalent', 'updates', 'contradicts')),
    low_content_hash    TEXT NOT NULL,
    high_content_hash   TEXT NOT NULL,
    dismissed_by        TEXT NOT NULL,
    dismissed_at        TEXT NOT NULL,
    note                TEXT,
    restored_by         TEXT,
    restored_at         TEXT,
    CHECK (memory_low_id < memory_high_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_cross_document_relation_dismissals_active
    ON cross_document_relation_dismissals(
        memory_low_id, memory_high_id, label, low_content_hash, high_content_hash
    ) WHERE restored_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_cross_document_relation_dismissals_high
    ON cross_document_relation_dismissals(memory_high_id);
"""


# The columns of a Memory row its vector and the vector's metadata are made from.
_MEMORY_VECTOR_COLUMNS = (
    "memory_type",
    "content",
    "content_hash",
    "visibility",
    "owner_user_id",
    "project_key",
    "repo_identifier",
    "status",
)
_VECTOR_REINDEX_RUNNING_SQL = (
    "SELECT 1 FROM vector_indexes "
    "WHERE state = 'building' AND lease_expires_epoch > CAST(strftime('%s', 'now') AS INTEGER)"
)
# While a vector index is building under a current lease, a write that would
# change which Memories or Source Passages are searchable, or what a vector is
# made from, is refused with the code a caller reports. The triggers are attached each time
# the database is opened, after its migrations: a migration that rebuilds the
# memories table drops whatever is attached to it.
_REINDEX_WRITE_REFUSAL_TRIGGERS = tuple(
    f"""CREATE TRIGGER IF NOT EXISTS memories_{name}_refused_during_reindex
BEFORE {event} ON memories
WHEN EXISTS ({_VECTOR_REINDEX_RUNNING_SQL})
BEGIN
    SELECT RAISE(ABORT, '{REINDEX_IN_PROGRESS}');
END"""
    for name, event in (
        ("insert", "INSERT"),
        ("delete", "DELETE"),
        ("update", f"UPDATE OF {', '.join(_MEMORY_VECTOR_COLUMNS)}"),
    )
) + tuple(
    f"""CREATE TRIGGER IF NOT EXISTS source_passages_{name}_refused_during_reindex
BEFORE {event} ON source_passages
WHEN EXISTS ({_VECTOR_REINDEX_RUNNING_SQL})
BEGIN
    SELECT RAISE(ABORT, '{REINDEX_IN_PROGRESS}');
END"""
    for name, event in (
        ("insert", "INSERT"),
        ("delete", "DELETE"),
        ("update", "UPDATE OF visibility, owner_user_id, project_key"),
    )
)

SCHEMA = """
-- ---------------------------------------------------------------
-- Documents
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS documents (
    doc_id              TEXT PRIMARY KEY,
    source              TEXT NOT NULL,
    source_url          TEXT NOT NULL,
    title               TEXT NOT NULL,
    space_or_project    TEXT NOT NULL,
    author              TEXT,
    last_modified       TEXT NOT NULL,
    labels              TEXT,                -- JSON array
    version             TEXT NOT NULL,
    content_hash        TEXT NOT NULL,
    token_count         INTEGER,
    last_synced         TEXT NOT NULL,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS changelog (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id              TEXT REFERENCES documents(doc_id),
    change_type         TEXT NOT NULL,
    previous_version    TEXT,
    current_version     TEXT,
    content_diff        TEXT,
    ai_change_summary   TEXT,
    detected_at         TEXT NOT NULL,
    title               TEXT,
    source              TEXT
);

-- ---------------------------------------------------------------
-- Entities
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS entities (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_name  TEXT NOT NULL UNIQUE,
    entity_type     TEXT DEFAULT 'unknown',    -- DEPRECATED: kept for migration compat
    tags            TEXT NOT NULL DEFAULT '[]', -- JSON array of soft tags
    display_name    TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS entity_aliases (
    alias            TEXT NOT NULL,
    alias_normalized TEXT NOT NULL,
    canonical_id     INTEGER NOT NULL REFERENCES entities(id),
    source           TEXT NOT NULL,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (alias_normalized, canonical_id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS entity_alias_search_fts USING fts5(
    entity_id UNINDEXED,
    canonical_name UNINDEXED,
    alias_normalized UNINDEXED,
    search_text,
    tokenize='porter unicode61'
);

-- ---------------------------------------------------------------
-- Memories
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS memories (
    id                  TEXT PRIMARY KEY,
    memory_type         TEXT NOT NULL,
    content             TEXT NOT NULL,
    content_hash        TEXT NOT NULL,
    tags                TEXT NOT NULL DEFAULT '[]',
    visibility          TEXT NOT NULL DEFAULT 'workspace',
    owner_user_id       TEXT,
    project_key         TEXT,
    repo_identifier     TEXT,
    corroboration_count INTEGER NOT NULL DEFAULT 1,
    valid_from          TEXT,
    valid_until         TEXT,
    superseded_by       TEXT REFERENCES memories(id),
    status              TEXT NOT NULL DEFAULT 'active',
    retirement_reason   TEXT,
    retired_at          TEXT,
    superseded_at       TEXT,
    replacement_reason  TEXT,
    replacement_kind    TEXT,
    created_at          TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at          TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (visibility IN ('private','workspace')),
    CHECK ((visibility = 'private') = (owner_user_id IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS memory_sources (
    memory_id   TEXT NOT NULL REFERENCES memories(id),
    doc_id      TEXT NOT NULL REFERENCES documents(doc_id),
    source_id   TEXT NOT NULL,
    source_type TEXT NOT NULL,
    excerpt     TEXT,
    support_kind TEXT NOT NULL DEFAULT 'extracted',
    added_at    TEXT NOT NULL DEFAULT (datetime('now')),
    source_updated_at TEXT,
    PRIMARY KEY (memory_id, source_id, doc_id)
);

CREATE TABLE IF NOT EXISTS source_artifact_cleanup_tasks (
    task_id        TEXT PRIMARY KEY,
    source_id      TEXT NOT NULL,
    artifact_uri   TEXT NOT NULL,
    attempt_count  INTEGER NOT NULL DEFAULT 0,
    last_error     TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source_id, artifact_uri)
);

CREATE TABLE IF NOT EXISTS evidence_units (
    id                   TEXT PRIMARY KEY,
    source_id            TEXT NOT NULL,
    doc_id               TEXT,
    doc_revision_id      TEXT,
    source_type          TEXT NOT NULL,
    client               TEXT,
    repo_identifier      TEXT,
    source_anchor        TEXT,
    source_lineage_id    TEXT,
    source_metadata_json TEXT NOT NULL DEFAULT '{}',
    project_key          TEXT,
    visibility           TEXT NOT NULL DEFAULT 'workspace',
    owner_user_id        TEXT,
    observed_at          TEXT,
    extractor_run_id     TEXT,
    access_context_hash  TEXT,
    content              TEXT NOT NULL,
    excerpt              TEXT,
    evidence_provenance  TEXT NOT NULL,
    part_set_digest      TEXT,
    created_at           TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at           TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (visibility IN ('private','workspace')),
    CHECK ((visibility = 'private') = (owner_user_id IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS evidence_relations (
    evidence_unit_id        TEXT NOT NULL REFERENCES evidence_units(id),
    memory_id               TEXT NOT NULL REFERENCES memories(id),
    relation_type           TEXT NOT NULL,
    relation_direction      TEXT,
    authority_case          TEXT NOT NULL,
    is_authoritative_support INTEGER NOT NULL DEFAULT 0,
    source_lineage_id       TEXT,
    confidence              REAL,
    reason                  TEXT,
    proposed_memory_content TEXT,
    excerpt                 TEXT,
    classifier_version      TEXT NOT NULL,
    relation_run_id         TEXT NOT NULL,
    created_at              TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (evidence_unit_id, memory_id),
    CHECK (relation_type IN ('supports','equivalent','refines','contradicts')),
    CHECK (relation_direction IS NULL OR relation_direction IN ('symmetric','challenger_to_candidate','candidate_to_challenger'))
);

CREATE TABLE IF NOT EXISTS relation_runs (
    id                                TEXT PRIMARY KEY,
    evidence_unit_id                  TEXT NOT NULL REFERENCES evidence_units(id),
    access_context_hash               TEXT,
    candidate_count                   INTEGER NOT NULL DEFAULT 0,
    mandatory_candidate_count         INTEGER NOT NULL DEFAULT 0,
    checked_candidate_count           INTEGER NOT NULL DEFAULT 0,
    incomplete_mandatory_buckets_json TEXT NOT NULL DEFAULT '[]',
    classifier_version                TEXT,
    lifecycle_action                  TEXT,
    review_case                       TEXT,
    status                            TEXT NOT NULL,
    result_memory_id                  TEXT,
    audit_json                        TEXT NOT NULL DEFAULT '{}',
    started_at                        TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at                      TEXT
);

CREATE TABLE IF NOT EXISTS relation_run_relations (
    relation_run_id         TEXT NOT NULL REFERENCES relation_runs(id),
    evidence_unit_id        TEXT NOT NULL REFERENCES evidence_units(id),
    memory_id               TEXT NOT NULL REFERENCES memories(id),
    relation_type           TEXT NOT NULL,
    relation_direction      TEXT,
    authority_case          TEXT NOT NULL,
    is_authoritative_support INTEGER NOT NULL DEFAULT 0,
    source_lineage_id       TEXT,
    confidence              REAL,
    reason                  TEXT,
    proposed_memory_content TEXT,
    excerpt                 TEXT,
    classifier_version      TEXT NOT NULL,
    created_at              TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (relation_run_id, evidence_unit_id, memory_id),
    CHECK (relation_type IN ('supports','equivalent','refines','contradicts')),
    CHECK (relation_direction IS NULL OR relation_direction IN ('symmetric','challenger_to_candidate','candidate_to_challenger'))
);

CREATE TABLE IF NOT EXISTS relation_candidates (
    relation_run_id TEXT NOT NULL REFERENCES relation_runs(id),
    evidence_unit_id TEXT NOT NULL REFERENCES evidence_units(id),
    memory_id       TEXT NOT NULL REFERENCES memories(id),
    bucket          TEXT NOT NULL,
    bucket_rank     INTEGER NOT NULL,
    candidate_rank  INTEGER NOT NULL,
    score           REAL,
    is_mandatory    INTEGER NOT NULL DEFAULT 0,
    bucket_complete INTEGER NOT NULL DEFAULT 0,
    was_checked     INTEGER NOT NULL DEFAULT 0,
    reason          TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (relation_run_id, bucket, memory_id)
);

CREATE TABLE IF NOT EXISTS memory_entities (
    memory_id   TEXT NOT NULL REFERENCES memories(id),
    entity_id   INTEGER NOT NULL REFERENCES entities(id),
    PRIMARY KEY (memory_id, entity_id)
);

-- BM25 full-text search
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    memory_id UNINDEXED,
    content,
    entities_text,
    tags_text,
    tokenize='porter unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_search_metadata_fts USING fts5(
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
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_search_metadata_alias_fts USING fts5(
    memory_id UNINDEXED,
    source_id UNINDEXED,
    doc_id UNINDEXED,
    source_type UNINDEXED,
    metadata_alias_tokens,
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS memory_search_metadata_trigram (
    memory_id        TEXT NOT NULL,
    source_id        TEXT NOT NULL,
    doc_id           TEXT NOT NULL,
    source_type      TEXT NOT NULL,
    metadata_compact TEXT NOT NULL,
    PRIMARY KEY (memory_id, source_id, doc_id)
);

-- ---------------------------------------------------------------
-- Sources & Sync
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sources (
    id              TEXT PRIMARY KEY,
    type            TEXT NOT NULL,
    name            TEXT NOT NULL,
    config          TEXT NOT NULL,           -- JSON
    status          TEXT NOT NULL DEFAULT 'active',
    last_sync       TEXT,
    doc_count       INTEGER DEFAULT 0,
    project_binding TEXT,                    -- JSON: {"mode": "fixed", ...} or {"mode": "by_field", ...}
    created_by_user_id TEXT,
    owner_user_id   TEXT NOT NULL,
    access_policy   TEXT NOT NULL CHECK (access_policy IN ('private', 'workspace')),
    access_state    TEXT NOT NULL DEFAULT 'active'
                    CHECK (access_state IN ('active', 'changing', 'orphaned_private')),
    execution_owner_user_id TEXT,
    executor        TEXT NOT NULL DEFAULT 'server' CHECK (executor IN ('server', 'device')),
    -- The device of the execution owner that runs a device Source's jobs; NULL while it has none.
    execution_device_id TEXT,
    sync_schedule_enabled INTEGER NOT NULL DEFAULT 0,
    sync_schedule_interval_minutes INTEGER NOT NULL DEFAULT 1440,
    sync_schedule_next_at TEXT,
    sync_schedule_updated_at TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS source_access_transitions (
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
);
CREATE INDEX IF NOT EXISTS idx_source_access_transitions_status
    ON source_access_transitions(status, updated_at);

CREATE TABLE IF NOT EXISTS source_access_transition_memory_map (
    operation_id       TEXT NOT NULL REFERENCES source_access_transitions(operation_id) ON DELETE CASCADE,
    source_id          TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    original_memory_id TEXT NOT NULL,
    target_memory_id   TEXT NOT NULL,
    PRIMARY KEY (operation_id, original_memory_id),
    UNIQUE (operation_id, target_memory_id)
);

CREATE TABLE IF NOT EXISTS source_projection_runs (
    id              TEXT PRIMARY KEY,
    source_id       TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    source_type     TEXT NOT NULL,
    coverage        TEXT NOT NULL,
    scope_json      TEXT NOT NULL,
    checkpoint_json TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    payload_hash    TEXT NOT NULL,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_source_projection_runs_source
    ON source_projection_runs(source_id, created_at);

CREATE TABLE IF NOT EXISTS projection_scope_transitions (
    id                        TEXT PRIMARY KEY,
    source_id                 TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    previous_scope_json       TEXT NOT NULL,
    target_scope_json         TEXT NOT NULL,
    status                    TEXT NOT NULL CHECK (
        status IN ('pending', 'running', 'applied', 'failed', 'superseded')
    ),
    predecessor_transition_id TEXT,
    run_id                    TEXT,
    error                     TEXT,
    -- Whether the latest run reached the step that lists the excluded scopes,
    -- so the next device job carries them.
    excluded_scopes_due       INTEGER NOT NULL DEFAULT 0 CHECK (excluded_scopes_due IN (0, 1)),
    -- How many items the latest complete listing of the target scope holds;
    -- NULL until a run lists it in full.
    listed_count              INTEGER CHECK (listed_count IS NULL OR listed_count >= 0),
    created_at                TEXT NOT NULL,
    updated_at                TEXT NOT NULL,
    completed_at              TEXT
);
CREATE INDEX IF NOT EXISTS idx_projection_scope_transitions_source
    ON projection_scope_transitions(source_id, created_at);

-- One row per listed Document committed under an open transition; the rows
-- are deleted when the transition is applied or superseded.
CREATE TABLE IF NOT EXISTS projection_scope_transition_members (
    transition_id    TEXT NOT NULL REFERENCES projection_scope_transitions(id) ON DELETE CASCADE,
    doc_id           TEXT NOT NULL,
    unit_revision_id TEXT NOT NULL,
    PRIMARY KEY (transition_id, doc_id)
);

CREATE TABLE IF NOT EXISTS source_units (
    id                  TEXT PRIMARY KEY,
    source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    unit_type           TEXT NOT NULL,
    provider_key        TEXT NOT NULL,
    locator_json        TEXT NOT NULL DEFAULT '{}',
    current_revision_id TEXT,
    -- The current Unit Title (kind and named values) as JSON; NULL before a projection names one.
    title_json          TEXT,
    updated_at          TEXT NOT NULL,
    UNIQUE (source_id, provider_key)
);

CREATE TABLE IF NOT EXISTS source_unit_document_lineage_history (
    source_id      TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    document_id    TEXT NOT NULL,
    source_unit_id TEXT NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
    is_current     INTEGER NOT NULL DEFAULT 1,
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    PRIMARY KEY (source_id, document_id, source_unit_id)
);
CREATE INDEX IF NOT EXISTS idx_source_unit_document_history_unit
    ON source_unit_document_lineage_history(source_unit_id, is_current, last_seen_at);

CREATE TABLE IF NOT EXISTS source_observations (
    id                  TEXT PRIMARY KEY,
    source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    source_unit_id      TEXT NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
    observation_type    TEXT NOT NULL,
    provider_key        TEXT NOT NULL,
    locator_json        TEXT NOT NULL DEFAULT '{}',
    current_revision_id TEXT,
    updated_at          TEXT NOT NULL,
    UNIQUE (source_unit_id, provider_key)
);

CREATE INDEX IF NOT EXISTS idx_source_observations_provider_key
    ON source_observations(source_id, observation_type, provider_key);

CREATE TABLE IF NOT EXISTS source_observation_revisions (
    id                            TEXT PRIMARY KEY,
    observation_id                TEXT NOT NULL REFERENCES source_observations(id) ON DELETE CASCADE,
    semantic_hash                 TEXT NOT NULL,
    content                       TEXT NOT NULL,
    metadata_json                 TEXT NOT NULL DEFAULT '{}',
    observed_at                   TEXT,
    profile_name                  TEXT,
    profile_version               INTEGER CHECK (profile_version IS NULL OR profile_version > 0),
    coordinate_space              TEXT,
    representation_schema_name    TEXT,
    representation_schema_version INTEGER CHECK (
        representation_schema_version IS NULL OR representation_schema_version > 0
    ),
    -- The passage compiler version whose passages of this revision are stored; NULL when none are.
    passage_compiler_version      INTEGER,
    created_at                    TEXT NOT NULL,
    CHECK (
        (profile_name IS NULL AND profile_version IS NULL AND coordinate_space IS NULL)
        OR
        (profile_name IS NOT NULL AND profile_version IS NOT NULL AND coordinate_space IS NOT NULL)
    ),
    CHECK (
        (representation_schema_name IS NULL) = (representation_schema_version IS NULL)
    )
);

CREATE TABLE IF NOT EXISTS source_unit_revisions (
    id                            TEXT PRIMARY KEY,
    source_unit_id                TEXT NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
    semantic_hash                 TEXT NOT NULL,
    location_hash                 TEXT,
    membership_hash               TEXT,
    access_hash                   TEXT,
    observation_revision_ids_json TEXT NOT NULL,
    observed_at                   TEXT,
    created_at                    TEXT NOT NULL
);

-- The stored input of each Source Unit's latest recorded revision: the item
-- its Gene discovered and the raw, normalized and PDF objects that Source
-- stored for the Document (see SourceUnitInput).
CREATE TABLE IF NOT EXISTS source_unit_inputs (
    source_unit_id          TEXT PRIMARY KEY REFERENCES source_units(id) ON DELETE CASCADE,
    source_id               TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    document_id             TEXT NOT NULL,
    unit_revision_id        TEXT NOT NULL,
    item_json               TEXT NOT NULL,
    raw_content_uri         TEXT,
    raw_content_type        TEXT NOT NULL,
    raw_content_sha256      TEXT,
    normalized_content_uri  TEXT,
    normalized_content_hash TEXT,
    pdf_content_uri         TEXT,
    recorded_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_source_unit_inputs_document
    ON source_unit_inputs(document_id, source_id);
-- Artifact cleanup looks objects up by URI before deleting them.
CREATE INDEX IF NOT EXISTS idx_source_unit_inputs_raw_uri ON source_unit_inputs(raw_content_uri);
CREATE INDEX IF NOT EXISTS idx_source_unit_inputs_normalized_uri ON source_unit_inputs(normalized_content_uri);
CREATE INDEX IF NOT EXISTS idx_source_unit_inputs_pdf_uri ON source_unit_inputs(pdf_content_uri);

CREATE TABLE IF NOT EXISTS source_projection_relations (
    projection_run_id    TEXT NOT NULL REFERENCES source_projection_runs(id) ON DELETE CASCADE,
    relation_index       INTEGER NOT NULL,
    relation_type        TEXT NOT NULL,
    from_id              TEXT NOT NULL,
    to_id                TEXT NOT NULL,
    provider_relation_id TEXT,
    metadata_json        TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (projection_run_id, relation_index)
);

CREATE TABLE IF NOT EXISTS source_revision_deltas (
    projection_run_id TEXT NOT NULL REFERENCES source_projection_runs(id) ON DELETE CASCADE,
    delta_index       INTEGER NOT NULL,
    source_unit_id    TEXT NOT NULL,
    payload_json      TEXT NOT NULL,
    PRIMARY KEY (projection_run_id, delta_index)
);

CREATE TABLE IF NOT EXISTS source_derivation_attempts (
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
    terminal_reason_code        TEXT,
    authority_plan_identity_json TEXT,
    release                     TEXT,
    created_at                  TEXT NOT NULL,
    updated_at                  TEXT NOT NULL,
    completed_at                TEXT,
    applied_at                  TEXT
);
CREATE INDEX IF NOT EXISTS idx_source_derivation_attempts_source_status
    ON source_derivation_attempts(source_id, status, updated_at);

CREATE TABLE IF NOT EXISTS source_item_failures (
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
);

CREATE TABLE IF NOT EXISTS source_derivation_batches (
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
);
CREATE INDEX IF NOT EXISTS idx_source_derivation_batches_status
    ON source_derivation_batches(derivation_id, status, updated_at);

CREATE TABLE IF NOT EXISTS source_derivation_work (
    derivation_id TEXT NOT NULL REFERENCES source_derivation_attempts(id) ON DELETE CASCADE,
    work_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (derivation_id, work_id)
);

CREATE TABLE IF NOT EXISTS evidence_references (
    id                          TEXT PRIMARY KEY,
    evidence_unit_id            TEXT REFERENCES evidence_units(id) ON DELETE CASCADE,
    role                        TEXT NOT NULL CHECK (role IN ('primary', 'required', 'context')),
    part_kind                   TEXT CHECK (part_kind IS NULL OR part_kind IN ('text', 'artifact')),
    anchor_kind                 TEXT NOT NULL,
    observation_id              TEXT NOT NULL REFERENCES source_observations(id) ON DELETE CASCADE,
    observation_revision_id     TEXT NOT NULL REFERENCES source_observation_revisions(id),
    fragment_id                 TEXT,
    range_start                 INTEGER,
    range_end                   INTEGER,
    raw_content_sha256          TEXT,
    presentation_sha256         TEXT,
    excerpt                     TEXT,
    artifact_metadata_json      TEXT NOT NULL DEFAULT '{}',
    text_view_json              TEXT,
    display_text                TEXT,
    created_at                  TEXT NOT NULL,
    CHECK (
        (role IN ('primary', 'required') AND evidence_unit_id IS NOT NULL)
        OR (role = 'context' AND evidence_unit_id IS NULL)
    )
);

CREATE TABLE IF NOT EXISTS memory_unit_support_assertions (
    id                  TEXT PRIMARY KEY,
    memory_id           TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    evidence_unit_id    TEXT NOT NULL REFERENCES evidence_units(id) ON DELETE CASCADE,
    source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    access_context_hash TEXT NOT NULL,
    active              INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL,
    removed_at          TEXT,
    validation_plan_id  TEXT REFERENCES lifecycle_plans(id),
    UNIQUE (memory_id, evidence_unit_id)
);
CREATE INDEX IF NOT EXISTS idx_memory_unit_support_assertions_active
    ON memory_unit_support_assertions(memory_id, active);

CREATE TABLE IF NOT EXISTS evidence_context_associations (
    id                    TEXT PRIMARY KEY,
    evidence_unit_id      TEXT NOT NULL REFERENCES evidence_units(id) ON DELETE CASCADE,
    evidence_reference_id TEXT NOT NULL REFERENCES evidence_references(id) ON DELETE CASCADE,
    active                INTEGER NOT NULL DEFAULT 1,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    removed_at            TEXT,
    UNIQUE (evidence_unit_id, evidence_reference_id)
);

CREATE TABLE IF NOT EXISTS system_contract_markers (
    marker_key TEXT PRIMARY KEY,
    marker_value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lifecycle_plans (
    id                TEXT PRIMARY KEY,
    reconciliation_scope_id TEXT NOT NULL,
    source_id         TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    source_unit_id    TEXT NOT NULL,
    target_unit_revision_id TEXT,
    status            TEXT NOT NULL CHECK (status IN ('staged', 'applied', 'rejected', 'stale')),
    payload_json      TEXT NOT NULL,
    payload_hash      TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    applied_at        TEXT,
    error             TEXT
);

CREATE TABLE IF NOT EXISTS lifecycle_reviews (
    id                  TEXT PRIMARY KEY,
    lifecycle_plan_id   TEXT NOT NULL REFERENCES lifecycle_plans(id) ON DELETE CASCADE,
    incumbent_memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    status              TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'stale')),
    staged_evidence_json TEXT NOT NULL DEFAULT '{}',
    reason              TEXT,
    review_note         TEXT,
    reviewer            TEXT,
    created_at          TEXT NOT NULL,
    resolved_at         TEXT
);

CREATE TABLE IF NOT EXISTS lifecycle_vector_outbox (
    id                TEXT PRIMARY KEY,
    lifecycle_plan_id TEXT NOT NULL REFERENCES lifecycle_plans(id) ON DELETE CASCADE,
    memory_id         TEXT NOT NULL,
    operation         TEXT NOT NULL CHECK (operation IN ('upsert', 'delete')),
    status            TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'failed')),
    attempts          INTEGER NOT NULL DEFAULT 0,
    error             TEXT,
    next_attempt_at   TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE (lifecycle_plan_id, memory_id, operation)
);
CREATE INDEX IF NOT EXISTS idx_lifecycle_vector_outbox_status
    ON lifecycle_vector_outbox(status, created_at);

CREATE TABLE IF NOT EXISTS review_vector_outbox (
    id              TEXT PRIMARY KEY,
    review_id       TEXT NOT NULL REFERENCES memory_reviews(id) ON DELETE CASCADE,
    memory_id       TEXT NOT NULL,
    operation       TEXT NOT NULL CHECK (operation IN ('upsert', 'delete')),
    status          TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    next_attempt_at TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (review_id, memory_id, operation)
);
CREATE INDEX IF NOT EXISTS idx_review_vector_outbox_status
    ON review_vector_outbox(status, created_at);

CREATE TABLE IF NOT EXISTS relation_discovery_work (
    id                       TEXT PRIMARY KEY,
    lifecycle_plan_id        TEXT NOT NULL REFERENCES lifecycle_plans(id) ON DELETE CASCADE,
    memory_id                TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    expected_content_hash    TEXT NOT NULL,
    source_id                TEXT NOT NULL,
    source_unit_id           TEXT NOT NULL,
    source_unit_revision_id  TEXT,
    doc_id                   TEXT NOT NULL,
    actor_user_id            TEXT,
    entity_ids_json          TEXT NOT NULL DEFAULT '[]',
    status                   TEXT NOT NULL CHECK (status IN ('pending','running','completed','failed','obsolete')),
    attempts                 INTEGER NOT NULL DEFAULT 0,
    lease_owner              TEXT,
    lease_token              TEXT,
    lease_until              TEXT,
    next_attempt_at          TEXT,
    error                    TEXT,
    error_code               TEXT,
    run_generation           INTEGER NOT NULL DEFAULT 0,
    classifier_version       TEXT,
    release                  TEXT,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    completed_at             TEXT,
    UNIQUE (lifecycle_plan_id, memory_id, expected_content_hash)
);
CREATE INDEX IF NOT EXISTS idx_relation_discovery_work_status
    ON relation_discovery_work(status, lease_until, created_at);
CREATE INDEX IF NOT EXISTS idx_relation_discovery_work_state
    ON relation_discovery_work(status, updated_at);

CREATE TABLE IF NOT EXISTS source_deletion_vector_outbox (
    id          TEXT PRIMARY KEY,
    source_id   TEXT NOT NULL,
    memory_id   TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'failed')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    next_attempt_at TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_source_deletion_vector_outbox_status
    ON source_deletion_vector_outbox(status, created_at);

CREATE TABLE IF NOT EXISTS source_subscriptions (
    source_id   TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (source_id, user_id)
);

CREATE TABLE IF NOT EXISTS source_list_pins (
    source_id   TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL,
    pinned_at   TEXT NOT NULL,
    PRIMARY KEY (source_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_source_list_pins_user
    ON source_list_pins(user_id, pinned_at);

CREATE TABLE IF NOT EXISTS source_list_preferences (
    user_id     TEXT PRIMARY KEY,
    sort_mode   TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sources_sync_schedule_due
    ON sources(sync_schedule_enabled, sync_schedule_next_at);

CREATE TABLE IF NOT EXISTS auth_sessions (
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
);

CREATE TABLE IF NOT EXISTS sync_state (
    source              TEXT PRIMARY KEY,
    last_sync_at        TEXT,
    last_sync_status    TEXT,
    docs_processed      INTEGER,
    docs_updated        INTEGER,
    error_message       TEXT
);

CREATE TABLE IF NOT EXISTS sync_history (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source              TEXT NOT NULL,
    status              TEXT NOT NULL,
    docs_processed      INTEGER NOT NULL DEFAULT 0,
    docs_updated        INTEGER NOT NULL DEFAULT 0,
    docs_failed         INTEGER NOT NULL DEFAULT 0,
    memories_extracted  INTEGER NOT NULL DEFAULT 0,
    error_message       TEXT,
    failed_docs         TEXT,                -- JSON array
    absence_check_skipped_reason TEXT,
    skipped_reading_group_count INTEGER NOT NULL DEFAULT 0,
    unlisted_present_count INTEGER,
    started_at          TEXT NOT NULL,
    finished_at         TEXT NOT NULL,
    run_id              TEXT
);

CREATE TABLE IF NOT EXISTS source_sync_runs (
    run_id                  TEXT PRIMARY KEY,
    workspace_id            TEXT NOT NULL,
    source_id               TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    trigger                 TEXT NOT NULL,
    status                  TEXT NOT NULL,
    force_full_sync         INTEGER NOT NULL DEFAULT 0,
    input_snapshot_id       TEXT,
    rerun_input_snapshot_id TEXT,
    input_generation_watermark INTEGER,
    rerun_input_generation_watermark INTEGER,
    source_config_revision TEXT,
    rerun_source_config_revision TEXT,
    predecessor_activity_id TEXT,
    rerun_predecessor_activity_id TEXT,
    retry_failed_items      INTEGER NOT NULL DEFAULT 0,
    rerun_retry_failed_items INTEGER NOT NULL DEFAULT 0,
    reprocess_document_ids_json TEXT,
    lease_owner             TEXT,
    lease_expires_at        TEXT,
    lease_attempt_count     INTEGER NOT NULL DEFAULT 0,
    recovery_count          INTEGER NOT NULL DEFAULT 0,
    rerun_requested         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at         TEXT,
    error_message           TEXT,
    progress_json           TEXT,
    progress_revision       INTEGER NOT NULL DEFAULT 0,
    progress_updated_at     TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    started_at              TEXT,
    completed_at            TEXT,
    stop_requested_at       TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_source_sync_runs_active
    ON source_sync_runs(workspace_id, source_id)
    WHERE status IN ('pending', 'running');

CREATE TABLE IF NOT EXISTS source_sync_inputs (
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
);

CREATE INDEX IF NOT EXISTS idx_source_sync_inputs_source
    ON source_sync_inputs(workspace_id, source_id, input_generation);
CREATE INDEX IF NOT EXISTS idx_source_sync_inputs_raw_uri
    ON source_sync_inputs(raw_uri);

CREATE UNIQUE INDEX IF NOT EXISTS idx_source_sync_inputs_raw_hash
    ON source_sync_inputs(workspace_id, source_id, raw_sha256);

CREATE TABLE IF NOT EXISTS source_sync_snapshot_items (
    workspace_id        TEXT NOT NULL,
    source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    snapshot_id         TEXT NOT NULL,
    doc_id              TEXT NOT NULL,
    input_id            TEXT NOT NULL REFERENCES source_sync_inputs(input_id) ON DELETE CASCADE,
    created_at          TEXT NOT NULL,
    PRIMARY KEY (workspace_id, source_id, snapshot_id, doc_id)
);

CREATE INDEX IF NOT EXISTS idx_source_sync_snapshot_items_input
    ON source_sync_snapshot_items(input_id);

-- One device run's acquisition of a document Source (ADR 0058): the manifest
-- the device submitted (its listing, the items it discovered in order and the
-- listings of excluded scopes), what the manifest response asked of the
-- device, the device's answers (NULL until it answers), and when the job
-- attempt was leased, which is the run's start for the sync cursor. Each
-- acquired input is a source_sync_inputs row the attempt's
-- source_sync_snapshot_items row names.
CREATE TABLE IF NOT EXISTS source_acquisition_manifests (
    workspace_id        TEXT NOT NULL,
    source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    snapshot_id         TEXT NOT NULL,
    manifest_sha256     TEXT NOT NULL,
    manifest_json       TEXT NOT NULL,
    requests_json       TEXT NOT NULL,
    answers_json        TEXT,
    acquisition_started_at TEXT NOT NULL,
    local_agent_job_id  TEXT NOT NULL,
    local_agent_attempt_count INTEGER NOT NULL,
    source_config_revision TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    answered_at         TEXT,
    PRIMARY KEY (workspace_id, source_id, snapshot_id)
);

-- The collection request the server issued to each conversation collection
-- attempt, the immutable Collection Manifest that answered it, and the message
-- bodies that attempt collected which the Source did not hold.
CREATE TABLE IF NOT EXISTS conversation_collection_requests (
    workspace_id          TEXT NOT NULL,
    source_id             TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    collection_attempt_id TEXT NOT NULL,
    request_json          TEXT NOT NULL,
    issued_at             TEXT NOT NULL,
    PRIMARY KEY (workspace_id, source_id, collection_attempt_id)
);

CREATE TABLE IF NOT EXISTS conversation_collection_manifests (
    workspace_id          TEXT NOT NULL,
    source_id             TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    collection_attempt_id TEXT NOT NULL,
    manifest_json         TEXT NOT NULL,
    manifest_sha256       TEXT NOT NULL,
    received_at           TEXT NOT NULL,
    PRIMARY KEY (workspace_id, source_id, collection_attempt_id)
);

CREATE INDEX IF NOT EXISTS idx_conversation_collection_manifests_received
    ON conversation_collection_manifests(workspace_id, source_id, received_at);

CREATE TABLE IF NOT EXISTS conversation_collection_bodies (
    workspace_id          TEXT NOT NULL,
    source_id             TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    collection_attempt_id TEXT NOT NULL,
    conversation_id       TEXT NOT NULL,
    message_id            TEXT NOT NULL,
    revision              TEXT NOT NULL,
    record_json           TEXT NOT NULL,
    artifacts_json        TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (workspace_id, source_id, collection_attempt_id, conversation_id, message_id)
);

-- A job's uncounted_attempt_count counts the attempts that ended without
-- counting toward its retry budget: those whose submission came under an
-- acquisition contract the server no longer has. acquisition_contract is the
-- contract a document_acquisition attempt was leased under. device_id names
-- the device a device-bound setup job runs on; lease_device_id is the device
-- that holds the current attempt.
CREATE TABLE IF NOT EXISTS local_agent_jobs (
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
    leased_at TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    uncounted_attempt_count INTEGER NOT NULL DEFAULT 0,
    acquisition_contract INTEGER,
    device_id TEXT,
    lease_device_id TEXT,
    result_json TEXT,
    last_error TEXT,
    next_attempt_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_local_agent_jobs_owner_status
    ON local_agent_jobs(execution_owner_user_id, status, leased_until);
-- Each daemon installation of a user is one device; the row keeps its latest
-- device report (ADR 0058): its name and Apive version, the acquisition
-- contract of each document type, the readiness of each Source it executes,
-- and when the report arrived.
CREATE TABLE IF NOT EXISTS local_agent_devices (
    user_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    acquisition_contracts_json TEXT NOT NULL,
    sources_json TEXT NOT NULL DEFAULT '{}',
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (user_id, device_id)
);

-- ---------------------------------------------------------------
-- Model bindings: the active and the candidate configuration of the
-- generation model and of the embedding model. A binding refers to its API
-- key; the key itself is stored encrypted in model_secrets.
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS model_bindings (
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
    token_limits_json TEXT NOT NULL DEFAULT '{}',
    native_schema  INTEGER CHECK (native_schema IN (0, 1)),
    PRIMARY KEY (kind, slot)
);
CREATE TABLE IF NOT EXISTS model_secrets (
    id          TEXT PRIMARY KEY,
    ciphertext  TEXT NOT NULL,
    origin      TEXT NOT NULL,
    last4       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- ---------------------------------------------------------------
-- Vector indexes: each physical Memory vector index, recorded once with the
-- fingerprint of the Embedding Profile it was built with. One index is in
-- use; one may be building.
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS vector_indexes (
    id                   TEXT PRIMARY KEY,
    fingerprint          TEXT NOT NULL,
    state                TEXT NOT NULL CHECK (state IN ('building', 'active', 'failed', 'retired')),
    adopted              INTEGER NOT NULL DEFAULT 0,
    dimension            INTEGER NOT NULL,
    profile_json         TEXT NOT NULL DEFAULT '{}',
    binding_slot         TEXT CHECK (binding_slot IN ('active', 'candidate')),
    binding_saved_at     TEXT,
    error_code           TEXT,
    lease_expires_epoch  INTEGER,
    runner_json          TEXT,
    created_at           TEXT NOT NULL,
    started_at           TEXT,
    finished_at          TEXT,
    activated_at         TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_vector_indexes_one_active
    ON vector_indexes(state) WHERE state = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS idx_vector_indexes_one_building
    ON vector_indexes(state) WHERE state = 'building';
-- The collection of each corpus an index holds (OSS ADR 0061), with how many
-- items it was to hold and how many vectors it holds. A module names its own
-- corpus, so the core keeps the name as text (OSS ADR 0062).
CREATE TABLE IF NOT EXISTS vector_index_collections (
    index_id        TEXT NOT NULL REFERENCES vector_indexes(id) ON DELETE CASCADE,
    corpus          TEXT NOT NULL,
    collection_name TEXT NOT NULL,
    item_count      INTEGER,
    vector_count    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (index_id, corpus)
);

-- ---------------------------------------------------------------
-- Projects: per-row metadata for the relevance bucket on each memory.
-- SHARED is the team-wide bucket (never down-weighted, always satisfies
-- the access predicate). UNSORTED is the unmapped backlog (open and
-- visible, but down-weighted like any cross-project hit until an admin
-- binds the field value).
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS projects (
    id            TEXT PRIMARY KEY,
    key           TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    is_shared     INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ---------------------------------------------------------------
-- Schema migrations tracking
-- ---------------------------------------------------------------
-- One migration ledger per module (OSS ADR 0062): the core records its
-- migrations under 'core', and a module, such as Memory, under its own name.
CREATE TABLE IF NOT EXISTS schema_migrations (
    module      TEXT NOT NULL DEFAULT 'core',
    version     INTEGER NOT NULL,
    description TEXT NOT NULL,
    applied_at  TEXT NOT NULL,
    PRIMARY KEY (module, version)
);

-- ---------------------------------------------------------------
-- Indexes
-- ---------------------------------------------------------------
CREATE INDEX IF NOT EXISTS idx_documents_source ON documents(source);
CREATE INDEX IF NOT EXISTS idx_documents_space ON documents(space_or_project);
CREATE INDEX IF NOT EXISTS idx_changelog_doc ON changelog(doc_id);
CREATE INDEX IF NOT EXISTS idx_changelog_detected ON changelog(detected_at);
CREATE INDEX IF NOT EXISTS idx_sync_history_finished ON sync_history(finished_at);
CREATE INDEX IF NOT EXISTS idx_entities_name ON entities(canonical_name);
CREATE INDEX IF NOT EXISTS idx_memories_type ON memories(memory_type);
CREATE INDEX IF NOT EXISTS idx_memories_status ON memories(status);
CREATE INDEX IF NOT EXISTS idx_memories_project ON memories(project_key);
-- Indexes for columns added after the initial schema, including visibility,
-- are created by their migrations. SCHEMA runs before
-- migrations, so upgrading databases may not have those columns here yet.
CREATE INDEX IF NOT EXISTS idx_memories_hash ON memories(content_hash);
CREATE INDEX IF NOT EXISTS idx_memory_sources_doc ON memory_sources(doc_id);
CREATE INDEX IF NOT EXISTS idx_memory_entities_entity ON memory_entities(entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_normalized ON entity_aliases(alias_normalized);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_compact ON entity_aliases(REPLACE(alias_normalized, ' ', ''));
CREATE INDEX IF NOT EXISTS idx_entities_canonical_compact ON entities(REPLACE(canonical_name, ' ', ''));
CREATE INDEX IF NOT EXISTS idx_auth_sessions_status ON auth_sessions(status);
CREATE INDEX IF NOT EXISTS idx_source_subscriptions_user ON source_subscriptions(user_id);
CREATE INDEX IF NOT EXISTS idx_relation_runs_result_memory ON relation_runs(result_memory_id);
-- ---------------------------------------------------------------
-- Memory reviews - human-gated lifecycle decisions
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS memory_reviews (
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
    expected_support_set_hash       TEXT,
    replacement_kind                TEXT NOT NULL DEFAULT 'supersession',
    created_at                      TEXT NOT NULL,
    resolved_at                     TEXT
);

CREATE INDEX IF NOT EXISTS idx_memory_reviews_status ON memory_reviews(status);
CREATE INDEX IF NOT EXISTS idx_memory_reviews_incumbent ON memory_reviews(incumbent_memory_id);
CREATE INDEX IF NOT EXISTS idx_memory_reviews_challenger ON memory_reviews(challenger_memory_id);

CREATE TABLE IF NOT EXISTS memory_review_related_challengers (
    review_id              TEXT NOT NULL REFERENCES memory_reviews(id),
    challenger_memory_id   TEXT NOT NULL REFERENCES memories(id),
    reason                 TEXT,
    created_at             TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (review_id, challenger_memory_id),
    UNIQUE (challenger_memory_id)
);

CREATE INDEX IF NOT EXISTS idx_memory_review_related_review
    ON memory_review_related_challengers(review_id);

-- ---------------------------------------------------------------
-- Memory audit ledger - append-only evaluation events
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS memory_audit_events (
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
);

CREATE INDEX IF NOT EXISTS idx_memory_audit_operation ON memory_audit_events(operation_id);
CREATE INDEX IF NOT EXISTS idx_memory_audit_memory ON memory_audit_events(memory_id);
CREATE INDEX IF NOT EXISTS idx_memory_audit_doc ON memory_audit_events(doc_id);
CREATE INDEX IF NOT EXISTS idx_memory_audit_type ON memory_audit_events(event_type);

-- ---------------------------------------------------------------
-- Agent runtime events - append-only, content-free quality signals
-- ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS agent_runtime_events (
    event_id                    TEXT PRIMARY KEY,
    schema_version              TEXT NOT NULL,
    operation_id                TEXT,
    execution_id                TEXT,
    contract_version            TEXT,
    payload_hash                TEXT,
    operation_input_hash        TEXT,
    execution_owner_id          TEXT,
    event_name                  TEXT NOT NULL,
    outcome                     TEXT NOT NULL,
    reason_code                 TEXT NOT NULL,
    occurred_at                 TEXT NOT NULL,
    deployment_revision         TEXT,
    source_id                   TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    source_type                 TEXT NOT NULL,
    doc_id                      TEXT NOT NULL,
    source_unit_id              TEXT NOT NULL,
    base_unit_revision_id       TEXT,
    target_unit_revision_id     TEXT NOT NULL,
    projection_run_id           TEXT NOT NULL,
    derivation_id               TEXT,
    batch_id                    TEXT,
    batch_attempt               INTEGER,
    extraction_contract_version TEXT,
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
    duration_ms                 INTEGER,
    recovered                   INTEGER,
    incumbent_count             INTEGER,
    relation_pair_count         INTEGER,
    mutation_count              INTEGER,
    review_count                INTEGER,
    model_call_count            INTEGER,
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
);
CREATE INDEX IF NOT EXISTS idx_agent_runtime_time
    ON agent_runtime_events(occurred_at, event_id);
CREATE INDEX IF NOT EXISTS idx_agent_runtime_source_time
    ON agent_runtime_events(source_id, occurred_at, event_id);
CREATE INDEX IF NOT EXISTS idx_agent_runtime_type_reason
    ON agent_runtime_events(event_name, reason_code, occurred_at);

CREATE TABLE IF NOT EXISTS agent_evaluation_cases (
    case_id              TEXT PRIMARY KEY,
    source_id            TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    case_kind            TEXT NOT NULL,
    manifest_hash        TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    payload_json         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_evaluation_case_source
    ON agent_evaluation_cases(source_id, created_at, case_id);

CREATE TABLE IF NOT EXISTS agent_evaluation_candidates (
    candidate_id         TEXT PRIMARY KEY,
    case_id              TEXT NOT NULL REFERENCES agent_evaluation_cases(case_id) ON DELETE CASCADE,
    output_hash          TEXT NOT NULL,
    provenance_hash      TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    payload_json         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_evaluation_candidate_case
    ON agent_evaluation_candidates(case_id, created_at, candidate_id);

CREATE TABLE IF NOT EXISTS agent_evaluation_content_policies (
    content_policy_id TEXT PRIMARY KEY,
    source_id         TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    profile           TEXT NOT NULL,
    policy_version    TEXT NOT NULL,
    approved_at       TEXT NOT NULL,
    payload_json      TEXT NOT NULL,
    UNIQUE (source_id, profile, policy_version)
);
CREATE INDEX IF NOT EXISTS idx_agent_evaluation_content_policy_source
    ON agent_evaluation_content_policies(source_id, profile, policy_version);

CREATE TABLE IF NOT EXISTS accepted_ground_truth_revisions (
    ground_truth_revision_id TEXT PRIMARY KEY,
    case_id                   TEXT NOT NULL REFERENCES agent_evaluation_cases(case_id) ON DELETE CASCADE,
    rubric_hash               TEXT NOT NULL,
    accepted_at               TEXT NOT NULL,
    payload_json              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ground_truth_case
    ON accepted_ground_truth_revisions(case_id, accepted_at, ground_truth_revision_id);

CREATE TABLE IF NOT EXISTS agent_evaluation_cohorts (
    cohort_id             TEXT PRIMARY KEY,
    manifest_hash         TEXT NOT NULL,
    created_at            TEXT NOT NULL,
    payload_json          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_evaluation_runs (
    run_id                TEXT PRIMARY KEY,
    cohort_id             TEXT NOT NULL REFERENCES agent_evaluation_cohorts(cohort_id),
    status                TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    candidate_manifest_hash TEXT NOT NULL,
    created_at            TEXT NOT NULL,
    completed_at          TEXT,
    payload_json          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_evaluation_run_cohort
    ON agent_evaluation_runs(cohort_id, created_at, run_id);

CREATE TABLE IF NOT EXISTS agent_evaluation_run_executions (
    run_id           TEXT PRIMARY KEY REFERENCES agent_evaluation_runs(run_id) ON DELETE CASCADE,
    state            TEXT NOT NULL CHECK (state IN ('queued', 'leased', 'completed', 'failed')),
    worker_id        TEXT,
    lease_token      TEXT,
    lease_expires_at TEXT,
    attempt_count    INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    payload_json     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_evaluation_execution_claim
    ON agent_evaluation_run_executions(state, lease_expires_at, created_at, run_id);

CREATE TABLE IF NOT EXISTS external_annotation_tasks (
    task_id                    TEXT PRIMARY KEY,
    result_id                  TEXT REFERENCES agent_evaluation_results(result_id) ON DELETE CASCADE,
    candidate_id               TEXT REFERENCES agent_evaluation_candidates(candidate_id) ON DELETE CASCADE,
    content_policy_id          TEXT NOT NULL REFERENCES agent_evaluation_content_policies(content_policy_id),
    provider                   TEXT NOT NULL,
    provider_project_ref       TEXT NOT NULL,
    queue_id                   TEXT NOT NULL,
    observation_id             TEXT,
    queue_item_id              TEXT,
    provider_score_id          TEXT,
    state                      TEXT NOT NULL CHECK (state IN (
        'prepared', 'subject_prepared', 'subject_ready', 'queued', 'imported', 'conflict'
    )),
    lease_token                TEXT,
    lease_expires_at           TEXT,
    created_at                 TEXT NOT NULL,
    updated_at                 TEXT NOT NULL,
    payload_json               TEXT NOT NULL,
    CHECK ((result_id IS NOT NULL) != (candidate_id IS NOT NULL)),
    UNIQUE (provider, provider_project_ref, queue_id, observation_id),
    UNIQUE (provider, provider_project_ref, provider_score_id)
);
CREATE INDEX IF NOT EXISTS idx_external_annotation_task_lease
    ON external_annotation_tasks(state, lease_expires_at, created_at, task_id);

CREATE TABLE IF NOT EXISTS agent_evaluation_results (
    result_id             TEXT PRIMARY KEY,
    run_id                TEXT NOT NULL REFERENCES agent_evaluation_runs(run_id) ON DELETE CASCADE,
    case_id               TEXT NOT NULL REFERENCES agent_evaluation_cases(case_id) ON DELETE CASCADE,
    ground_truth_revision_id TEXT NOT NULL REFERENCES accepted_ground_truth_revisions(ground_truth_revision_id) ON DELETE CASCADE,
    candidate_output_key  TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN ('completed', 'error', 'artifact_unavailable')),
    created_at            TEXT NOT NULL,
    payload_json          TEXT NOT NULL,
    UNIQUE (run_id, case_id, candidate_output_key)
);
CREATE INDEX IF NOT EXISTS idx_agent_evaluation_result_run
    ON agent_evaluation_results(run_id, case_id, result_id);
CREATE INDEX IF NOT EXISTS idx_agent_evaluation_result_output_key
    ON agent_evaluation_results(candidate_output_key, status, created_at, result_id);

CREATE TABLE IF NOT EXISTS agent_assessments (
    assessment_id      TEXT PRIMARY KEY,
    schema_version     TEXT NOT NULL,
    target_event_id    TEXT REFERENCES agent_runtime_events(event_id) ON DELETE CASCADE,
    target_result_id   TEXT REFERENCES agent_evaluation_results(result_id) ON DELETE CASCADE,
    target_candidate_id TEXT REFERENCES agent_evaluation_candidates(candidate_id) ON DELETE CASCADE,
    criterion          TEXT NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
    label              TEXT CHECK (label IN ('pass', 'fail', 'needs_review')),
    reason_code        TEXT NOT NULL,
    annotator_kind     TEXT NOT NULL CHECK (annotator_kind IN ('code', 'llm', 'human')),
    evaluator_name     TEXT NOT NULL,
    evaluator_version  TEXT NOT NULL,
    annotator_id       TEXT,
    content_policy_id  TEXT REFERENCES agent_evaluation_content_policies(content_policy_id),
    input_fingerprint  TEXT,
    confidence         TEXT CHECK (confidence IS NULL OR confidence IN ('low', 'medium', 'high')),
    reused_from_assessment_id TEXT,
    created_at         TEXT NOT NULL,
    occurrence_count   INTEGER NOT NULL DEFAULT 1,
    CHECK (
        (target_event_id IS NOT NULL) +
        (target_result_id IS NOT NULL) +
        (target_candidate_id IS NOT NULL) = 1
    )
);
CREATE INDEX IF NOT EXISTS idx_agent_assessment_event
    ON agent_assessments(target_event_id, assessment_id);
CREATE INDEX IF NOT EXISTS idx_agent_assessment_result
    ON agent_assessments(target_result_id, assessment_id);
CREATE INDEX IF NOT EXISTS idx_agent_assessment_candidate
    ON agent_assessments(target_candidate_id, assessment_id);
CREATE INDEX IF NOT EXISTS idx_agent_assessment_criterion
    ON agent_assessments(criterion, label, created_at);
CREATE INDEX IF NOT EXISTS idx_agent_assessment_input_fingerprint
    ON agent_assessments(input_fingerprint, status, created_at, assessment_id);
""" + _MEMORY_RELATION_DDL + "".join(f"\n{statement};\n" for statement in SOURCE_PASSAGE_STATEMENTS)

