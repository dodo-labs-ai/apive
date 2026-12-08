-- The core tables of a database that Apive 0.4.0b3 created and brought to
-- core schema 138, the cut, without its Memory tables: the upgrade path the
-- core's baseline starts from. Generated from that release, not edited.
CREATE TABLE documents (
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
, client TEXT, item_extra_json TEXT);

CREATE TABLE changelog (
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

CREATE TABLE source_artifact_cleanup_tasks (
    task_id        TEXT PRIMARY KEY,
    source_id      TEXT NOT NULL,
    artifact_uri   TEXT NOT NULL,
    attempt_count  INTEGER NOT NULL DEFAULT 0,
    last_error     TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source_id, artifact_uri)
);

CREATE TABLE sources (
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

CREATE TABLE source_access_transitions (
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

CREATE TABLE source_projection_runs (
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

CREATE TABLE projection_scope_transition_members (
    transition_id    TEXT NOT NULL REFERENCES projection_scope_transitions(id) ON DELETE CASCADE,
    doc_id           TEXT NOT NULL,
    unit_revision_id TEXT NOT NULL,
    PRIMARY KEY (transition_id, doc_id)
);

CREATE TABLE source_units (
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

CREATE TABLE source_unit_document_lineage_history (
    source_id      TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    document_id    TEXT NOT NULL,
    source_unit_id TEXT NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
    is_current     INTEGER NOT NULL DEFAULT 1,
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    PRIMARY KEY (source_id, document_id, source_unit_id)
);

CREATE TABLE source_observations (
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

CREATE TABLE source_observation_revisions (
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

CREATE TABLE source_unit_revisions (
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

CREATE TABLE source_unit_inputs (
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

CREATE TABLE source_projection_relations (
    projection_run_id    TEXT NOT NULL REFERENCES source_projection_runs(id) ON DELETE CASCADE,
    relation_index       INTEGER NOT NULL,
    relation_type        TEXT NOT NULL,
    from_id              TEXT NOT NULL,
    to_id                TEXT NOT NULL,
    provider_relation_id TEXT,
    metadata_json        TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (projection_run_id, relation_index)
);

CREATE TABLE source_revision_deltas (
    projection_run_id TEXT NOT NULL REFERENCES source_projection_runs(id) ON DELETE CASCADE,
    delta_index       INTEGER NOT NULL,
    source_unit_id    TEXT NOT NULL,
    payload_json      TEXT NOT NULL,
    PRIMARY KEY (projection_run_id, delta_index)
);

CREATE TABLE source_item_failures (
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

CREATE TABLE system_contract_markers (
    marker_key TEXT PRIMARY KEY,
    marker_value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE source_subscriptions (
    source_id   TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (source_id, user_id)
);

CREATE TABLE source_list_pins (
    source_id   TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL,
    pinned_at   TEXT NOT NULL,
    PRIMARY KEY (source_id, user_id)
);

CREATE TABLE source_list_preferences (
    user_id     TEXT PRIMARY KEY,
    sort_mode   TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE auth_sessions (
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

CREATE TABLE sync_state (
    source              TEXT PRIMARY KEY,
    last_sync_at        TEXT,
    last_sync_status    TEXT,
    docs_processed      INTEGER,
    docs_updated        INTEGER,
    error_message       TEXT
);

CREATE TABLE sync_history (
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

CREATE TABLE source_sync_runs (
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

CREATE TABLE source_sync_inputs (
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

CREATE TABLE source_sync_snapshot_items (
    workspace_id        TEXT NOT NULL,
    source_id           TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    snapshot_id         TEXT NOT NULL,
    doc_id              TEXT NOT NULL,
    input_id            TEXT NOT NULL REFERENCES source_sync_inputs(input_id) ON DELETE CASCADE,
    created_at          TEXT NOT NULL,
    PRIMARY KEY (workspace_id, source_id, snapshot_id, doc_id)
);

CREATE TABLE source_acquisition_manifests (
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

CREATE TABLE conversation_collection_requests (
    workspace_id          TEXT NOT NULL,
    source_id             TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    collection_attempt_id TEXT NOT NULL,
    request_json          TEXT NOT NULL,
    issued_at             TEXT NOT NULL,
    PRIMARY KEY (workspace_id, source_id, collection_attempt_id)
);

CREATE TABLE conversation_collection_manifests (
    workspace_id          TEXT NOT NULL,
    source_id             TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    collection_attempt_id TEXT NOT NULL,
    manifest_json         TEXT NOT NULL,
    manifest_sha256       TEXT NOT NULL,
    received_at           TEXT NOT NULL,
    PRIMARY KEY (workspace_id, source_id, collection_attempt_id)
);

CREATE TABLE conversation_collection_bodies (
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

CREATE TABLE local_agent_jobs (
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

CREATE TABLE local_agent_devices (
    user_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    acquisition_contracts_json TEXT NOT NULL,
    sources_json TEXT NOT NULL DEFAULT '{}',
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (user_id, device_id)
);

CREATE TABLE model_bindings (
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

CREATE TABLE model_secrets (
    id          TEXT PRIMARY KEY,
    ciphertext  TEXT NOT NULL,
    origin      TEXT NOT NULL,
    last4       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE vector_indexes (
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

CREATE TABLE agent_runtime_events (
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

CREATE TABLE agent_evaluation_cases (
    case_id              TEXT PRIMARY KEY,
    source_id            TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    case_kind            TEXT NOT NULL,
    manifest_hash        TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    payload_json         TEXT NOT NULL
);

CREATE TABLE agent_evaluation_candidates (
    candidate_id         TEXT PRIMARY KEY,
    case_id              TEXT NOT NULL REFERENCES agent_evaluation_cases(case_id) ON DELETE CASCADE,
    output_hash          TEXT NOT NULL,
    provenance_hash      TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    payload_json         TEXT NOT NULL
);

CREATE TABLE agent_evaluation_content_policies (
    content_policy_id TEXT PRIMARY KEY,
    source_id         TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    profile           TEXT NOT NULL,
    policy_version    TEXT NOT NULL,
    approved_at       TEXT NOT NULL,
    payload_json      TEXT NOT NULL,
    UNIQUE (source_id, profile, policy_version)
);

CREATE TABLE accepted_ground_truth_revisions (
    ground_truth_revision_id TEXT PRIMARY KEY,
    case_id                   TEXT NOT NULL REFERENCES agent_evaluation_cases(case_id) ON DELETE CASCADE,
    rubric_hash               TEXT NOT NULL,
    accepted_at               TEXT NOT NULL,
    payload_json              TEXT NOT NULL
);

CREATE TABLE agent_evaluation_cohorts (
    cohort_id             TEXT PRIMARY KEY,
    manifest_hash         TEXT NOT NULL,
    created_at            TEXT NOT NULL,
    payload_json          TEXT NOT NULL
);

CREATE TABLE agent_evaluation_runs (
    run_id                TEXT PRIMARY KEY,
    cohort_id             TEXT NOT NULL REFERENCES agent_evaluation_cohorts(cohort_id),
    status                TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    candidate_manifest_hash TEXT NOT NULL,
    created_at            TEXT NOT NULL,
    completed_at          TEXT,
    payload_json          TEXT NOT NULL
);

CREATE TABLE agent_evaluation_run_executions (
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

CREATE TABLE agent_evaluation_results (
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

CREATE TABLE source_passages (
    id                      TEXT PRIMARY KEY,
    source_id               TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    source_unit_id          TEXT NOT NULL,
    observation_id          TEXT NOT NULL,
    observation_revision_id TEXT NOT NULL,
    ordinal                 INTEGER NOT NULL CHECK (ordinal >= 0),
    heading_path_json       TEXT NOT NULL,
    body                    TEXT NOT NULL,
    token_count             INTEGER NOT NULL,
    document_time           TEXT,
    visibility              TEXT NOT NULL,
    owner_user_id           TEXT,
    project_key             TEXT NOT NULL,
    created_at              TEXT NOT NULL,
    UNIQUE (observation_revision_id, ordinal),
    CHECK (visibility IN ('private','workspace')),
    CHECK ((visibility = 'private') = (owner_user_id IS NOT NULL))
);

CREATE TABLE source_passage_ranges (
    passage_id              TEXT NOT NULL REFERENCES source_passages(id) ON DELETE CASCADE,
    observation_revision_id TEXT NOT NULL,
    range_start             INTEGER NOT NULL,
    range_end               INTEGER NOT NULL,
    PRIMARY KEY (passage_id, range_start),
    CHECK (range_start <= range_end)
);

CREATE VIRTUAL TABLE source_passages_fts USING fts5(
    passage_id UNINDEXED, title, heading_path, body, tokenize='porter unicode61'
);

CREATE TABLE passage_vector_outbox (
    passage_id      TEXT PRIMARY KEY,
    status          TEXT NOT NULL CHECK (status IN ('pending','completed','failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    next_attempt_at TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE projects (    id            TEXT PRIMARY KEY,    key           TEXT NOT NULL UNIQUE,    name          TEXT NOT NULL,    is_shared     INTEGER NOT NULL DEFAULT 0,    created_at    TEXT NOT NULL DEFAULT (datetime('now')));

CREATE TABLE source_activity_leases (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('sync', 'external_collection', 'agent_patch', 'maintenance')),
                capability TEXT,
                lease_until TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE
            );

CREATE TABLE "external_annotation_tasks" (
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
            );

CREATE TABLE "agent_assessments" (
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
            );

CREATE TABLE "projection_scope_transitions" (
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
            , excluded_scopes_due INTEGER NOT NULL DEFAULT 0 CHECK (excluded_scopes_due IN (0, 1)), listed_count INTEGER CHECK (listed_count IS NULL OR listed_count >= 0));

CREATE TABLE "schema_migrations" (
                module      TEXT NOT NULL DEFAULT 'core',
                version     INTEGER NOT NULL,
                description TEXT NOT NULL,
                applied_at  TEXT NOT NULL,
                PRIMARY KEY (module, version)
            );

CREATE TABLE "vector_index_collections" (
                index_id        TEXT NOT NULL REFERENCES vector_indexes(id) ON DELETE CASCADE,
                corpus          TEXT NOT NULL,
                collection_name TEXT NOT NULL,
                item_count      INTEGER,
                vector_count    INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (index_id, corpus)
            );

CREATE INDEX idx_source_access_transitions_status
    ON source_access_transitions(status, updated_at);

CREATE INDEX idx_source_projection_runs_source
    ON source_projection_runs(source_id, created_at);

CREATE INDEX idx_source_unit_document_history_unit
    ON source_unit_document_lineage_history(source_unit_id, is_current, last_seen_at);

CREATE INDEX idx_source_observations_provider_key
    ON source_observations(source_id, observation_type, provider_key);

CREATE INDEX idx_source_unit_inputs_document
    ON source_unit_inputs(document_id, source_id);

CREATE INDEX idx_source_unit_inputs_raw_uri ON source_unit_inputs(raw_content_uri);

CREATE INDEX idx_source_unit_inputs_normalized_uri ON source_unit_inputs(normalized_content_uri);

CREATE INDEX idx_source_unit_inputs_pdf_uri ON source_unit_inputs(pdf_content_uri);

CREATE INDEX idx_source_list_pins_user
    ON source_list_pins(user_id, pinned_at);

CREATE INDEX idx_sources_sync_schedule_due
    ON sources(sync_schedule_enabled, sync_schedule_next_at);

CREATE UNIQUE INDEX idx_source_sync_runs_active
    ON source_sync_runs(workspace_id, source_id)
    WHERE status IN ('pending', 'running');

CREATE INDEX idx_source_sync_inputs_source
    ON source_sync_inputs(workspace_id, source_id, input_generation);

CREATE INDEX idx_source_sync_inputs_raw_uri
    ON source_sync_inputs(raw_uri);

CREATE UNIQUE INDEX idx_source_sync_inputs_raw_hash
    ON source_sync_inputs(workspace_id, source_id, raw_sha256);

CREATE INDEX idx_source_sync_snapshot_items_input
    ON source_sync_snapshot_items(input_id);

CREATE INDEX idx_conversation_collection_manifests_received
    ON conversation_collection_manifests(workspace_id, source_id, received_at);

CREATE INDEX idx_local_agent_jobs_owner_status
    ON local_agent_jobs(execution_owner_user_id, status, leased_until);

CREATE UNIQUE INDEX idx_vector_indexes_one_active
    ON vector_indexes(state) WHERE state = 'active';

CREATE UNIQUE INDEX idx_vector_indexes_one_building
    ON vector_indexes(state) WHERE state = 'building';

CREATE INDEX idx_documents_source ON documents(source);

CREATE INDEX idx_documents_space ON documents(space_or_project);

CREATE INDEX idx_changelog_doc ON changelog(doc_id);

CREATE INDEX idx_changelog_detected ON changelog(detected_at);

CREATE INDEX idx_sync_history_finished ON sync_history(finished_at);

CREATE INDEX idx_auth_sessions_status ON auth_sessions(status);

CREATE INDEX idx_source_subscriptions_user ON source_subscriptions(user_id);

CREATE INDEX idx_agent_runtime_time
    ON agent_runtime_events(occurred_at, event_id);

CREATE INDEX idx_agent_runtime_source_time
    ON agent_runtime_events(source_id, occurred_at, event_id);

CREATE INDEX idx_agent_runtime_type_reason
    ON agent_runtime_events(event_name, reason_code, occurred_at);

CREATE INDEX idx_agent_evaluation_case_source
    ON agent_evaluation_cases(source_id, created_at, case_id);

CREATE INDEX idx_agent_evaluation_candidate_case
    ON agent_evaluation_candidates(case_id, created_at, candidate_id);

CREATE INDEX idx_agent_evaluation_content_policy_source
    ON agent_evaluation_content_policies(source_id, profile, policy_version);

CREATE INDEX idx_ground_truth_case
    ON accepted_ground_truth_revisions(case_id, accepted_at, ground_truth_revision_id);

CREATE INDEX idx_agent_evaluation_run_cohort
    ON agent_evaluation_runs(cohort_id, created_at, run_id);

CREATE INDEX idx_agent_evaluation_execution_claim
    ON agent_evaluation_run_executions(state, lease_expires_at, created_at, run_id);

CREATE INDEX idx_agent_evaluation_result_run
    ON agent_evaluation_results(run_id, case_id, result_id);

CREATE INDEX idx_agent_evaluation_result_output_key
    ON agent_evaluation_results(candidate_output_key, status, created_at, result_id);

CREATE INDEX idx_source_passages_observation ON source_passages(observation_id);

CREATE INDEX idx_source_passages_source_time ON source_passages(source_id, document_time);

CREATE INDEX idx_source_passages_unit ON source_passages(source_unit_id);

CREATE INDEX idx_source_passage_ranges_position
    ON source_passage_ranges(observation_revision_id, range_start);

CREATE INDEX idx_passage_vector_outbox_status ON passage_vector_outbox(status, created_at);

CREATE INDEX idx_documents_source_client ON documents(source, client);

CREATE INDEX idx_sources_access ON sources(access_policy, owner_user_id, access_state);

CREATE INDEX idx_source_activity_leases_source ON source_activity_leases(source_id, lease_until);

CREATE UNIQUE INDEX idx_sync_history_run_id ON sync_history(run_id) WHERE run_id IS NOT NULL;

CREATE INDEX idx_external_annotation_task_lease
               ON external_annotation_tasks(
                   state, lease_expires_at, created_at, task_id
               );

CREATE INDEX idx_agent_assessment_event
               ON agent_assessments(target_event_id, assessment_id);

CREATE INDEX idx_agent_assessment_result
               ON agent_assessments(target_result_id, assessment_id);

CREATE INDEX idx_agent_assessment_candidate
               ON agent_assessments(target_candidate_id, assessment_id);

CREATE INDEX idx_agent_assessment_criterion
               ON agent_assessments(criterion, label, created_at);

CREATE INDEX idx_agent_assessment_input_fingerprint
               ON agent_assessments(input_fingerprint, status, created_at, assessment_id);

CREATE INDEX idx_projection_scope_transitions_source ON projection_scope_transitions(source_id, created_at);

CREATE TRIGGER source_passages_insert_refused_during_reindex
BEFORE INSERT ON source_passages
WHEN EXISTS (SELECT 1 FROM vector_indexes WHERE state = 'building' AND lease_expires_epoch > CAST(strftime('%s', 'now') AS INTEGER))
BEGIN
    SELECT RAISE(ABORT, 'reindex_in_progress');
END;

CREATE TRIGGER source_passages_delete_refused_during_reindex
BEFORE DELETE ON source_passages
WHEN EXISTS (SELECT 1 FROM vector_indexes WHERE state = 'building' AND lease_expires_epoch > CAST(strftime('%s', 'now') AS INTEGER))
BEGIN
    SELECT RAISE(ABORT, 'reindex_in_progress');
END;

CREATE TRIGGER source_passages_update_refused_during_reindex
BEFORE UPDATE OF visibility, owner_user_id, project_key ON source_passages
WHEN EXISTS (SELECT 1 FROM vector_indexes WHERE state = 'building' AND lease_expires_epoch > CAST(strftime('%s', 'now') AS INTEGER))
BEGIN
    SELECT RAISE(ABORT, 'reindex_in_progress');
END;
