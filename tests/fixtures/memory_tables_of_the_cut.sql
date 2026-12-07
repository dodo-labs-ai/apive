CREATE TABLE IF NOT EXISTS entities (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_name  TEXT NOT NULL UNIQUE,
    display_name    TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE VIRTUAL TABLE IF NOT EXISTS entity_alias_search_fts USING fts5(
    entity_id UNINDEXED,
    canonical_name UNINDEXED,
    alias_normalized UNINDEXED,
    search_text,
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS memories (
    id                  TEXT PRIMARY KEY,
    memory_type         TEXT NOT NULL,
    content             TEXT NOT NULL,
    content_hash        TEXT NOT NULL,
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

CREATE TABLE IF NOT EXISTS source_access_transition_memory_map (
    operation_id       TEXT NOT NULL REFERENCES source_access_transitions(operation_id) ON DELETE CASCADE,
    source_id          TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    original_memory_id TEXT NOT NULL,
    target_memory_id   TEXT NOT NULL,
    PRIMARY KEY (operation_id, original_memory_id),
    UNIQUE (operation_id, target_memory_id)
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

CREATE TABLE IF NOT EXISTS source_derivation_work (
    derivation_id TEXT NOT NULL REFERENCES source_derivation_attempts(id) ON DELETE CASCADE,
    work_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (derivation_id, work_id)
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

CREATE TABLE IF NOT EXISTS memory_review_related_challengers (
    review_id              TEXT NOT NULL REFERENCES memory_reviews(id),
    challenger_memory_id   TEXT NOT NULL REFERENCES memories(id),
    reason                 TEXT,
    created_at             TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (review_id, challenger_memory_id),
    UNIQUE (challenger_memory_id)
);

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

CREATE TABLE IF NOT EXISTS memory_sources (
                memory_id        TEXT NOT NULL REFERENCES memories(id),
                doc_id           TEXT NOT NULL REFERENCES documents(doc_id),
                source_id        TEXT NOT NULL,
                source_type      TEXT NOT NULL,
                excerpt          TEXT,
                support_kind     TEXT NOT NULL DEFAULT 'extracted',
                added_at         TEXT NOT NULL DEFAULT (datetime('now')),
                source_updated_at TEXT,
                PRIMARY KEY (memory_id, source_id, doc_id)
            );

CREATE TABLE IF NOT EXISTS memory_search_metadata_trigram (
                memory_id        TEXT NOT NULL,
                source_id        TEXT NOT NULL,
                doc_id           TEXT NOT NULL,
                source_type      TEXT NOT NULL,
                metadata_compact TEXT NOT NULL,
                PRIMARY KEY (memory_id, source_id, doc_id)
            );

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                memory_id UNINDEXED,
                content,
                entities_text,
                tokenize='porter unicode61'
            );

CREATE TABLE IF NOT EXISTS entity_aliases (
                alias               TEXT NOT NULL,
                alias_normalized    TEXT NOT NULL,
                canonical_id        INTEGER NOT NULL REFERENCES entities(id),
                source              TEXT NOT NULL,
                access_context_hash TEXT NOT NULL DEFAULT '',
                created_at          TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (alias_normalized, canonical_id, access_context_hash)
            );

CREATE TABLE IF NOT EXISTS evidence_references (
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
                created_at TEXT NOT NULL, text_view_json TEXT, display_text TEXT,
                CHECK (
                    (role IN ('primary', 'required') AND evidence_unit_id IS NOT NULL)
                    OR (role = 'context' AND evidence_unit_id IS NULL)
                )
            );

CREATE INDEX IF NOT EXISTS idx_source_derivation_attempts_source_status
    ON source_derivation_attempts(source_id, status, updated_at);

CREATE INDEX IF NOT EXISTS idx_source_derivation_batches_status
    ON source_derivation_batches(derivation_id, status, updated_at);

CREATE INDEX IF NOT EXISTS idx_memory_unit_support_assertions_active
    ON memory_unit_support_assertions(memory_id, active);

CREATE INDEX IF NOT EXISTS idx_lifecycle_vector_outbox_status
    ON lifecycle_vector_outbox(status, created_at);

CREATE INDEX IF NOT EXISTS idx_review_vector_outbox_status
    ON review_vector_outbox(status, created_at);

CREATE INDEX IF NOT EXISTS idx_relation_discovery_work_state
    ON relation_discovery_work(status, updated_at);

CREATE INDEX IF NOT EXISTS idx_source_deletion_vector_outbox_status
    ON source_deletion_vector_outbox(status, created_at);

CREATE INDEX IF NOT EXISTS idx_entities_name ON entities(canonical_name);

CREATE INDEX IF NOT EXISTS idx_memories_type ON memories(memory_type);

CREATE INDEX IF NOT EXISTS idx_memories_status ON memories(status);

CREATE INDEX IF NOT EXISTS idx_memories_project ON memories(project_key);

CREATE INDEX IF NOT EXISTS idx_memories_hash ON memories(content_hash);

CREATE INDEX IF NOT EXISTS idx_memory_entities_entity ON memory_entities(entity_id);

CREATE INDEX IF NOT EXISTS idx_entities_canonical_compact ON entities(REPLACE(canonical_name, ' ', ''));

CREATE INDEX IF NOT EXISTS idx_relation_runs_result_memory ON relation_runs(result_memory_id);

CREATE INDEX IF NOT EXISTS idx_memory_reviews_status ON memory_reviews(status);

CREATE INDEX IF NOT EXISTS idx_memory_reviews_incumbent ON memory_reviews(incumbent_memory_id);

CREATE INDEX IF NOT EXISTS idx_memory_reviews_challenger ON memory_reviews(challenger_memory_id);

CREATE INDEX IF NOT EXISTS idx_memory_review_related_review
    ON memory_review_related_challengers(review_id);

CREATE INDEX IF NOT EXISTS idx_memory_audit_operation ON memory_audit_events(operation_id);

CREATE INDEX IF NOT EXISTS idx_memory_audit_memory ON memory_audit_events(memory_id);

CREATE INDEX IF NOT EXISTS idx_memory_audit_doc ON memory_audit_events(doc_id);

CREATE INDEX IF NOT EXISTS idx_memory_audit_type ON memory_audit_events(event_type);

CREATE INDEX IF NOT EXISTS idx_cross_document_relations_high
    ON cross_document_relations(memory_high_id);

CREATE INDEX IF NOT EXISTS idx_cross_document_relations_work
    ON cross_document_relations(discovery_work_id);

CREATE UNIQUE INDEX IF NOT EXISTS idx_cross_document_relation_dismissals_active
    ON cross_document_relation_dismissals(
        memory_low_id, memory_high_id, label, low_content_hash, high_content_hash
    ) WHERE restored_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_cross_document_relation_dismissals_high
    ON cross_document_relation_dismissals(memory_high_id);

CREATE INDEX IF NOT EXISTS idx_memories_access ON memories(status, visibility);

CREATE INDEX IF NOT EXISTS idx_memories_owner ON memories(owner_user_id);

CREATE INDEX IF NOT EXISTS idx_memories_repo ON memories(repo_identifier);

CREATE INDEX IF NOT EXISTS idx_relation_discovery_work_status ON relation_discovery_work(status, next_attempt_at, lease_until, created_at);

CREATE INDEX IF NOT EXISTS idx_memory_sources_doc ON memory_sources(doc_id);

CREATE INDEX IF NOT EXISTS idx_memory_sources_doc_kind ON memory_sources(doc_id, support_kind);

CREATE INDEX IF NOT EXISTS idx_memory_sources_source ON memory_sources(source_id);

CREATE INDEX IF NOT EXISTS idx_entity_aliases_compact ON entity_aliases(REPLACE(alias_normalized, ' ', ''));
