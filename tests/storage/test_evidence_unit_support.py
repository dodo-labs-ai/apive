from __future__ import annotations
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
import pytest
import pytest_asyncio
from apive.source_structure.evidence_role import EvidenceRole
from apive.storage.memory_records.evidence import (
    EvidenceContentProvenance,
    EvidencePartKind,
    EvidenceReference,
    EvidenceUnit,
    evidence_part_set_digest,
    evidence_unit_id_v2,
    evidence_unit_revision_lineage_is_valid,
)
from apive.models import Memory, content_hash
from apive.sources.projection import AnchorKind, SourceAnchor
from apive.sources.access import source_is_discoverable
from apive.storage.database import Database
from tests.support.unit_support_fixture import (
    record_unit_context,
    record_unit_support,
)
@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "support-v2.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


async def _seed_complete_unit_support(db: Database) -> tuple[str, str, str, str]:
    now = datetime(2026, 8, 27, 8, 0, tzinfo=timezone.utc).isoformat()
    source_id = "source-1"
    memory_id = "memory-1"
    unit_id = "unit-1"
    unit_revision_id = "unitrev-1"
    evidence_unit_id = "evidence-unit-1"
    access_hash = "access-1"
    await db.upsert_source(
        id=source_id,
        type="github_repo",
        name="Repository",
        config_json="{}",
        access_policy="workspace",
        owner_user_id="owner-1",
    )
    await db.db.execute(
        """INSERT INTO documents (
               doc_id, source, source_url, title, space_or_project,
               last_modified, version, content_hash, last_synced
           ) VALUES ('doc-1', ?, 'https://example.test/repo', 'Repo', 'TEST',
                     ?, '1', 'doc-hash', ?)""",
        (source_id, now, now),
    )
    await db.insert_memory(
        Memory(
            id=memory_id,
            memory_type="convention",
            content="Release requires approval under the documented condition.",
            content_hash=content_hash(
                "Release requires approval under the documented condition."
            ),
        )
    )
    await db.db.execute(
        """INSERT INTO source_units (
               id, source_id, unit_type, provider_key, locator_json,
               current_revision_id, updated_at
           ) VALUES (?, ?, 'document', 'doc-1', '{}', ?, ?)""",
        (unit_id, source_id, unit_revision_id, now),
    )
    observation_specs = (
        ("obs-primary", "obsrev-primary", "Release requires approval."),
        ("obs-required", "obsrev-required", "Only after two reviewers agree."),
    )
    for observation_id, revision_id, text in observation_specs:
        await db.db.execute(
            """INSERT INTO source_observations (
                   id, source_id, source_unit_id, observation_type,
                   provider_key, locator_json, current_revision_id, updated_at
               ) VALUES (?, ?, ?, 'document_body', ?, '{}', ?, ?)""",
            (observation_id, source_id, unit_id, observation_id, revision_id, now),
        )
        await db.db.execute(
            """INSERT INTO source_observation_revisions (
                   id, observation_id, semantic_hash, content, metadata_json,
                   observed_at, profile_name, profile_version, coordinate_space,
                   created_at
               ) VALUES (?, ?, ?, ?, '{}', ?, 'markdown-structural', 1,
                         'unicode-scalar', ?)""",
            (
                revision_id,
                observation_id,
                hashlib.sha256(text.encode()).hexdigest(),
                text,
                now,
                now,
            ),
        )
    await db.db.execute(
        """INSERT INTO source_unit_revisions (
               id, source_unit_id, semantic_hash, access_hash,
               observation_revision_ids_json, observed_at, created_at
           ) VALUES (?, ?, 'unit-hash', ?, ?, ?, ?)""",
        (
            unit_revision_id,
            unit_id,
            access_hash,
            json.dumps([item[1] for item in observation_specs]),
            now,
            now,
        ),
    )
    await record_unit_support(
        db,
        memory_id=memory_id,
        unit=EvidenceUnit(
            id=evidence_unit_id,
            source_id=source_id,
            doc_id="doc-1",
            doc_revision_id=unit_revision_id,
            source_type="github_repo",
            source_anchor="obs-primary",
            source_lineage_id=unit_id,
            project_key=None,
            visibility="workspace",
            owner_user_id=None,
            repo_identifier=None,
            content="Release requires approval.",
            excerpt="Release requires approval.",
            evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT,
            access_context_hash=access_hash,
        ),
        references=(
            EvidenceReference(
                id="eref-primary",
                role=EvidenceRole.PRIMARY,
                anchor=SourceAnchor(
                    kind=AnchorKind.WHOLE_OBSERVATION,
                    observation_id="obs-primary",
                    observation_revision_id="obsrev-primary",
                ),
            ),
            EvidenceReference(
                id="eref-required",
                role=EvidenceRole.REQUIRED,
                anchor=SourceAnchor(
                    kind=AnchorKind.WHOLE_OBSERVATION,
                    observation_id="obs-required",
                    observation_revision_id="obsrev-required",
                ),
            ),
        ),
    )
    await db.db.execute(
        """INSERT INTO memory_sources (
               memory_id, doc_id, source_id, source_type, excerpt,
               support_kind, added_at
           ) VALUES (?, 'doc-1', ?, 'github_repo',
                     'Release requires approval.', 'extracted', ?)""",
        (memory_id, source_id, now),
    )
    await db.db.commit()
    return memory_id, evidence_unit_id, source_id, access_hash


_SUPPORT_STORAGE_MIGRATIONS = (97, 98, 99)
_MIGRATION_BEFORE_SUPPORT_STORAGE_REMOVAL = 96
_REFERENCE_SCOPED_SUPPORT_TABLES = (
    "memory_support_assertions",
    "support_cutover_reports",
    "support_cutover_lease",
)
_LIFECYCLE_CUTOVER_TABLES = ("lifecycle_cutover_findings", "lifecycle_backfill_jobs")
async def _support_scope_marker(db: Database) -> str:
    [row] = await db.db.execute_fetchall(
        "SELECT marker_value FROM system_contract_markers WHERE marker_key = 'support_scope_version'"
    )
    return str(row["marker_value"])


def _rewind_before_support_storage_removal(
    path: str,
    *,
    marker: str = "reference-set-v1",
    reference_support_row: bool = False,
) -> tuple[int, ...]:
    """Rewind a closed workspace to the state an earlier version left behind.

    Returns the migration versions the rewound workspace has not applied.
    """

    pending = (_MIGRATION_BEFORE_SUPPORT_STORAGE_REMOVAL, *_SUPPORT_STORAGE_MIGRATIONS)
    with sqlite3.connect(path) as connection:
        connection.execute(
            """UPDATE system_contract_markers SET marker_value = ?
                WHERE marker_key = 'support_scope_version'""",
            (marker,),
        )
        connection.execute(
            """CREATE TABLE memory_support_assertions (
                   id TEXT PRIMARY KEY, memory_id TEXT NOT NULL,
                   evidence_reference_id TEXT NOT NULL, source_id TEXT NOT NULL,
                   access_context_hash TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                   created_at TEXT NOT NULL, removed_at TEXT
               )"""
        )
        connection.execute("CREATE TABLE support_cutover_reports (id TEXT PRIMARY KEY)")
        connection.execute("CREATE TABLE support_cutover_lease (lease_key TEXT PRIMARY KEY)")
        for table in _LIFECYCLE_CUTOVER_TABLES:
            connection.execute(f"CREATE TABLE {table} (id TEXT PRIMARY KEY)")
        if reference_support_row:
            connection.execute(
                """INSERT INTO memory_support_assertions (
                       id, memory_id, evidence_reference_id, source_id,
                       access_context_hash, active, created_at
                   ) VALUES ('reference-support', 'memory-1', 'eref-primary',
                             'source-1', 'access-1', 1, '2026-08-27T08:00:00+00:00')"""
            )
        placeholders = ", ".join("?" for _ in pending)
        connection.execute(
            f"DELETE FROM schema_migrations WHERE version IN ({placeholders})",
            pending,
        )
    return pending


def _existing_tables(path: str, names: tuple[str, ...]) -> set[str]:
    placeholders = ", ".join("?" for _ in names)
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            f"SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ({placeholders})",
            names,
        ).fetchall()
    return {str(name) for (name,) in rows}


def _applied_migrations(path: str, versions: tuple[int, ...]) -> set[int]:
    placeholders = ", ".join("?" for _ in versions)
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            f"SELECT version FROM schema_migrations WHERE version IN ({placeholders})",
            versions,
        ).fetchall()
    return {int(version) for (version,) in rows}


def _stored_support_scope_marker(path: str) -> str:
    with sqlite3.connect(path) as connection:
        [(marker,)] = connection.execute(
            "SELECT marker_value FROM system_contract_markers WHERE marker_key = 'support_scope_version'"
        ).fetchall()
    return str(marker)


@pytest.mark.asyncio
async def test_new_workspace_starts_on_evidence_unit_support(db) -> None:
    assert await _support_scope_marker(db) == "evidence-unit-set-v2"
    assert _existing_tables(
        db.db_path,
        _REFERENCE_SCOPED_SUPPORT_TABLES + _LIFECYCLE_CUTOVER_TABLES,
    ) == set()


@pytest.mark.asyncio
async def test_workspace_without_reference_scoped_support_moves_to_evidence_unit_support(db) -> None:
    await _seed_complete_unit_support(db)
    await db.close()
    pending = _rewind_before_support_storage_removal(db.db_path)

    await db.connect()

    assert await _support_scope_marker(db) == "evidence-unit-set-v2"
    assert await db.get_active_memory_support_unit_ids("memory-1") == ("evidence-unit-1",)
    assert _applied_migrations(db.db_path, pending) == set(pending)
    assert _existing_tables(
        db.db_path,
        _REFERENCE_SCOPED_SUPPORT_TABLES + _LIFECYCLE_CUTOVER_TABLES,
    ) == set()


@pytest.mark.asyncio
async def test_workspace_with_reference_scoped_support_refuses_before_any_migration(db) -> None:
    await _seed_complete_unit_support(db)
    await db.close()
    pending = _rewind_before_support_storage_removal(db.db_path, reference_support_row=True)

    with pytest.raises(RuntimeError, match="reference-scoped Support"):
        await db.connect()
    await db.close()

    assert _stored_support_scope_marker(db.db_path) == "reference-set-v1"
    assert _applied_migrations(db.db_path, pending) == set()
    assert _existing_tables(
        db.db_path,
        _REFERENCE_SCOPED_SUPPORT_TABLES + _LIFECYCLE_CUTOVER_TABLES,
    ) == set(_REFERENCE_SCOPED_SUPPORT_TABLES + _LIFECYCLE_CUTOVER_TABLES)


@pytest.mark.asyncio
@pytest.mark.parametrize("migrated", (False, True), ids=("before-upgrade", "after-upgrade"))
async def test_unknown_support_scope_marker_refuses_to_start(db, migrated: bool) -> None:
    await db.close()
    if migrated:
        with sqlite3.connect(db.db_path) as connection:
            connection.execute(
                """UPDATE system_contract_markers SET marker_value = 'unknown-scope'
                    WHERE marker_key = 'support_scope_version'"""
            )
    else:
        _rewind_before_support_storage_removal(db.db_path, marker="unknown-scope")

    with pytest.raises(RuntimeError, match="requires 'evidence-unit-set-v2'"):
        await db.connect()
    await db.close()

    assert _stored_support_scope_marker(db.db_path) == "unknown-scope"


@pytest.mark.asyncio
async def test_read_only_connection_refuses_workspace_without_support_marker(tmp_path) -> None:
    path = tmp_path / "before-support-marker.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
    database = Database(str(path))

    with pytest.raises(RuntimeError, match="marker is None; .* requires 'evidence-unit-set-v2'"):
        await database.connect(run_migrations=False)
    await database.close()


def test_evidence_unit_revision_lineage_predicate_covers_identity_and_membership() -> None:
    valid = {
        "evidence_unit_source_lineage_id": "unit-1",
        "unit_revision_source_unit_id": "unit-1",
        "unit_revision_observation_revision_ids": ("rev-1", "rev-2"),
    }

    assert evidence_unit_revision_lineage_is_valid(
        **valid,
        reference_observation_revision_ids=("rev-1",),
    )
    assert not evidence_unit_revision_lineage_is_valid(
        **(valid | {"unit_revision_source_unit_id": "unit-2"}),
        reference_observation_revision_ids=("rev-1",),
    )
    assert not evidence_unit_revision_lineage_is_valid(
        **valid,
        reference_observation_revision_ids=("rev-3",),
    )


def test_part_and_support_identity_exclude_presentation_only_changes() -> None:
    anchor = SourceAnchor(
        kind=AnchorKind.REVISION_RANGE,
        observation_id="obs-1",
        observation_revision_id="rev-1",
        range_start=0,
        range_end=4,
    )
    first = EvidenceReference(
        role=EvidenceRole.PRIMARY,
        anchor=anchor,
        kind=EvidencePartKind.TEXT,
        raw_content_sha256="a" * 64,
        presentation_sha256="b" * 64,
        excerpt="text",
    )
    second = EvidenceReference(
        role=EvidenceRole.PRIMARY,
        anchor=anchor,
        kind=EvidencePartKind.TEXT,
        raw_content_sha256="a" * 64,
        presentation_sha256="c" * 64,
        excerpt="rendered differently",
    )
    assert evidence_part_set_digest((first,)) == evidence_part_set_digest((second,))
    digest = evidence_part_set_digest((first,))
    assert evidence_unit_id_v2(
        source_unit_id="unit-1",
        claim_content="Claim",
        part_set_digest=digest,
        access_context_hash="access-1",
    ).startswith("eu-v2-")
    required_whole = EvidenceReference(
        role=EvidenceRole.REQUIRED,
        anchor=SourceAnchor(
            kind=AnchorKind.WHOLE_OBSERVATION,
            observation_id="obs-2",
            observation_revision_id="rev-2",
        ),
        kind=EvidencePartKind.TEXT,
        raw_content_sha256="d" * 64,
        presentation_sha256="e" * 64,
        excerpt="whole",
    )
    required_range = EvidenceReference(
        role=EvidenceRole.REQUIRED,
        anchor=SourceAnchor(
            kind=AnchorKind.REVISION_RANGE,
            observation_id="obs-2",
            observation_revision_id="rev-2",
            range_start=0,
            range_end=5,
        ),
        kind=EvidencePartKind.TEXT,
        raw_content_sha256="f" * 64,
        presentation_sha256="0" * 64,
        excerpt="range",
    )
    assert len(
        evidence_part_set_digest((first, required_whole, required_range))
    ) == 64


@pytest.mark.asyncio
async def test_source_removal_retires_last_support_without_deleting_history(db) -> None:
    memory_id, unit_id, source_id, _access_hash = await _seed_complete_unit_support(db)

    result = await db.delete_source_cascade(source_id)

    assert result.retired_memory_ids == (memory_id,)
    source = await db.get_source(source_id)
    assert source is not None
    assert source["status"] == "retired"
    assert source["sync_schedule"]["enabled"] is False
    assert source_is_discoverable(source, viewer_id="owner-1") is False
    memory = await db.get_memory(memory_id)
    assert memory is not None
    assert memory.status == "retired"
    assert memory.retirement_reason == "source_deleted"
    assert await db.get_memory_sources(memory_id) == []
    assert await db.get_evidence_unit(unit_id) is not None
    support_rows = await db.db.execute_fetchall(
        "SELECT active, removed_at FROM memory_unit_support_assertions WHERE memory_id = ?",
        (memory_id,),
    )
    assert [(row["active"], bool(row["removed_at"])) for row in support_rows] == [(0, True)]
    assert await db.db.execute_fetchall(
        "SELECT id FROM evidence_references WHERE evidence_unit_id = ?",
        (unit_id,),
    )
    assert await db.db.execute_fetchall(
        "SELECT id FROM source_units WHERE source_id = ?",
        (source_id,),
    )


@pytest.mark.asyncio
async def test_source_removal_preserves_memory_with_independent_support(db) -> None:
    memory_id, unit_id, source_id, _access_hash = await _seed_complete_unit_support(db)
    now = datetime(2026, 8, 27, 9, 0, tzinfo=timezone.utc).isoformat()
    await db.upsert_source(
        id="source-2",
        type="jira",
        name="Independent source",
        config_json="{}",
        access_policy="workspace",
        owner_user_id="owner-2",
    )
    await db.db.execute(
        """INSERT INTO evidence_units (
               id, source_id, doc_id, doc_revision_id, source_type,
               source_anchor, source_lineage_id, source_metadata_json,
               visibility, access_context_hash, content, excerpt,
               evidence_provenance, part_set_digest, created_at, updated_at
           ) VALUES ('evidence-unit-2', 'source-2', 'doc-1', NULL, 'jira',
                     'PAY-2-description', 'unit-2', '{}', 'workspace',
                     'access-2', 'Independent support', 'Independent support',
                     'source_excerpt', 'part-digest-2', ?, ?)""",
        (now, now),
    )
    await db.db.execute(
        """INSERT INTO memory_unit_support_assertions (
               id, memory_id, evidence_unit_id, source_id,
               access_context_hash, active, created_at
           ) VALUES ('support-v2-independent', ?, 'evidence-unit-2',
                     'source-2', 'access-2', 1, ?)""",
        (memory_id, now),
    )
    await db.db.execute(
        """INSERT INTO memory_sources (
               memory_id, doc_id, source_id, source_type, excerpt,
               support_kind, added_at
           ) VALUES (?, 'doc-1', 'source-2', 'jira', 'Independent support',
                     'corroborated', ?)""",
        (memory_id, now),
    )
    await db.db.commit()

    result = await db.delete_source_cascade(source_id)

    assert result.retired_memory_ids == ()
    memory = await db.get_memory(memory_id)
    assert memory is not None and memory.status == "active"
    assert await db.get_active_memory_support_unit_ids(memory_id) == (
        "evidence-unit-2",
    )
    assert [(item.source_id, item.doc_id) for item in await db.get_memory_sources(memory_id)] == [
        ("source-2", "doc-1"),
    ]
    document = await db.get_document("doc-1")
    assert document is not None and document.source == "source-2"
    assert await db.get_evidence_unit(unit_id) is not None


@pytest.mark.asyncio
async def test_context_does_not_change_unit_support_identity_or_hash(db) -> None:
    memory_id, unit_id, source_id, _access_hash = await _seed_complete_unit_support(db)
    before = (await db.get_active_memory_support_states((memory_id,)))[memory_id]
    now = datetime(2026, 8, 27, 10, 0, tzinfo=timezone.utc).isoformat()
    for suffix in ("two",):
        observation_id = f"obs-context-{suffix}"
        revision_id = f"obsrev-context-{suffix}"
        text = f"Helpful context {suffix}."
        await db.db.execute(
            """INSERT INTO source_observations (
                   id, source_id, source_unit_id, observation_type,
                   provider_key, locator_json, current_revision_id, updated_at
               ) VALUES (?, ?, 'unit-1', 'document_context', ?, '{}', ?, ?)""",
            (observation_id, source_id, observation_id, revision_id, now),
        )
        await db.db.execute(
            """INSERT INTO source_observation_revisions (
                   id, observation_id, semantic_hash, content, metadata_json,
                   observed_at, profile_name, profile_version, coordinate_space,
                   created_at
               ) VALUES (?, ?, ?, ?, '{}', ?, 'plain-text', 1,
                         'unicode-scalar', ?)""",
            (
                revision_id,
                observation_id,
                hashlib.sha256(text.encode()).hexdigest(),
                text,
                now,
                now,
            ),
        )
        await db.db.commit()
        await record_unit_context(
            db,
            evidence_unit_id=unit_id,
            references=(
                EvidenceReference(
                    role=EvidenceRole.CONTEXT,
                    anchor=SourceAnchor(
                        kind=AnchorKind.WHOLE_OBSERVATION,
                        observation_id=observation_id,
                        observation_revision_id=revision_id,
                    ),
                ),
            ),
        )
    after = (await db.get_active_memory_support_states((memory_id,)))[memory_id]
    assert after.unit_ids == before.unit_ids == (unit_id,)
    assert after.support_set_hash == before.support_set_hash
    [group] = await db.get_memory_evidence_units(memory_id)
    assert [item.role for item in group.items] == [
        EvidenceRole.PRIMARY,
        EvidenceRole.REQUIRED,
        EvidenceRole.CONTEXT,
    ]
    assert group.items[-1].grants_support is False
    assert group.items[-1].anchor.observation_id == "obs-context-two"
    await db.db.execute(
        """UPDATE evidence_references
              SET raw_content_sha256 = ?
            WHERE id = ?""",
        ("0" * 64, group.items[-1].reference_id),
    )
    await db.db.commit()
    [without_bad_context] = await db.get_memory_evidence_units(memory_id)
    assert [item.role for item in without_bad_context.items] == [
        EvidenceRole.PRIMARY,
        EvidenceRole.REQUIRED,
    ]


@pytest.mark.asyncio
async def test_invalid_supporting_part_omits_complete_evidence_unit(db) -> None:
    memory_id, _unit_id, _source_id, _access_hash = (
        await _seed_complete_unit_support(db)
    )
    await db.db.execute(
        """UPDATE evidence_references
              SET raw_content_sha256 = ?
            WHERE id = 'eref-required'""",
        ("0" * 64,),
    )
    await db.db.commit()
    assert await db.get_memory_evidence_units(memory_id) == ()


