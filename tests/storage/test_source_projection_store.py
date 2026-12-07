from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from apive.sources.projection import (
    AnchorKind,
    DeltaAxis,
    EvidenceCoordinateSpace,
    EvidenceRepresentationProfile,
    FragmentMapping,
    ProjectionCoverage,
    ProjectionScopeTransition,
    ProjectionScopeTransitionStatus,
    RevisionDelta,
    SourceAnchor,
    SourceObservation,
    SourceObservationRevision,
    SourceProjection,
    SourceRelation,
    SourceRelationType,
    SourceUnit,
    SourceUnitInventoryFilter,
    SourceUnitRevision,
    source_projection_to_payload,
)
from apive.models import DocumentRecord
from apive.sources.activity import SourceActivityConflict, SourceActivityKind
from apive.storage.database import Database
from apive.sources.representation import representation_profile_for_observation_contract


MARKDOWN_PROFILE = EvidenceRepresentationProfile(
    name="markdown-structural",
    version=1,
    coordinate_space=EvidenceCoordinateSpace.UNICODE_SCALAR,
)
PAGE_PROFILE = representation_profile_for_observation_contract(source_type="confluence", observation_type="page_body")
TEAMS_PROFILE = representation_profile_for_observation_contract(source_type="teams", observation_type="message")


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "source-projection.db"))
    await database.connect()
    await database.upsert_source(
        id="src-1",
        type="confluence",
        name="Engineering",
        config_json="{}",
        access_policy="workspace",
        owner_user_id="owner-1",
    )
    try:
        yield database
    finally:
        await database.close()


def _projection() -> SourceProjection:
    observation = SourceObservation(
        id="obs-page-1-body",
        source_id="src-1",
        source_unit_id="unit-page-1",
        observation_type="page_body",
        provider_key="page-1:body",
        locator={"page_id": "page-1"},
    )
    revision = SourceObservationRevision(
        id="obsrev-page-1-v2",
        observation_id=observation.id,
        semantic_hash="body-hash-v2",
        content=json.dumps({"title": "Page", "body": "<p>new body</p>", "representation": "confluence-page-storage:1"}),
        observed_at="2026-07-15T00:00:00Z",
        metadata={"version": 2},
        evidence_profile=PAGE_PROFILE,
    )
    unit = SourceUnit(
        id="unit-page-1",
        source_id="src-1",
        unit_type="confluence_page",
        provider_key="page-1",
        locator={
            "url": "https://example.test/pages/page-1",
            "document_id": "confluence-page-1",
        },
    )
    unit_revision = SourceUnitRevision(
        id="unitrev-page-1-v2",
        source_unit_id=unit.id,
        semantic_hash="unit-hash-v2",
        location_hash="parent-b",
        observation_revision_ids=(revision.id,),
        observed_at="2026-07-15T00:00:00Z",
    )
    changed_anchor = SourceAnchor(
        kind=AnchorKind.STABLE_FRAGMENT,
        observation_id=observation.id,
        observation_revision_id=revision.id,
        fragment_id="section-results",
    )
    return SourceProjection(
        run_id="projection-run-1",
        source_id="src-1",
        source_type="confluence",
        scope={"spaces": ["ENG"]},
        coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
        observations=(observation,),
        observation_revisions=(revision,),
        source_units=(unit,),
        source_unit_revisions=(unit_revision,),
        relations=(
            SourceRelation(
                relation_type=SourceRelationType.CONTAINED_BY,
                from_id=unit.id,
                to_id="unit-parent",
                provider_relation_id="page-1:parent",
                metadata={"position": 3},
            ),
        ),
        deltas=(
            RevisionDelta(
                source_unit_id=unit.id,
                previous_unit_revision_id="unitrev-page-1-v1",
                current_unit_revision_id=unit_revision.id,
                axes=frozenset({DeltaAxis.SEMANTIC, DeltaAxis.LOCATION}),
                coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
                changed_anchors=(changed_anchor,),
                fragment_mappings=(
                    FragmentMapping(
                        observation_id=observation.id,
                        previous_revision_id="obsrev-page-1-v1",
                        current_revision_id=revision.id,
                        previous_fragment_id="old-results",
                        current_fragment_id="section-results",
                    ),
                ),
            ),
        ),
        checkpoint={"cursor": "next-page"},
    )


def _teams_inventory_projection(
    unit_id: str,
    conversation_id: str,
    observed_from: str,
    observed_to: str,
) -> SourceProjection:
    observation = SourceObservation(
        id=f"obs-{unit_id}",
        source_id="src-teams-inventory",
        source_unit_id=unit_id,
        observation_type="message",
        provider_key=f"message-{unit_id}",
    )
    observation_revision = SourceObservationRevision(
        id=f"obsrev-{unit_id}",
        observation_id=observation.id,
        semantic_hash=f"hash-{unit_id}",
        content=unit_id,
        evidence_profile=TEAMS_PROFILE,
    )
    unit = SourceUnit(
        id=unit_id,
        source_id="src-teams-inventory",
        unit_type="teams_window",
        provider_key=f"window-{unit_id}",
        locator={
            "conversation_id": conversation_id,
            "window_id": f"window-{unit_id}",
            "observed_from": observed_from,
            "observed_to": observed_to,
        },
    )
    return SourceProjection(
        run_id=f"run-{unit_id}",
        source_id="src-teams-inventory",
        source_type="teams",
        scope={},
        coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
        observations=(observation,),
        observation_revisions=(observation_revision,),
        source_units=(unit,),
        source_unit_revisions=(
            SourceUnitRevision(
                id=f"unitrev-{unit_id}",
                source_unit_id=unit_id,
                semantic_hash=f"unit-hash-{unit_id}",
                observation_revision_ids=(observation_revision.id,),
            ),
        ),
        relations=(),
        deltas=(),
        checkpoint={},
    )


def _carried_projection(
    base: SourceProjection,
    revision: SourceObservationRevision,
    *,
    run_id: str,
    unit: SourceUnit | None = None,
) -> SourceProjection:
    carried_unit = unit or base.source_units[0]
    unit_revision = replace(
        base.source_unit_revisions[0],
        id=f"unitrev-{run_id}",
        source_unit_id=carried_unit.id,
        observation_revision_ids=(revision.id,),
    )
    return SourceProjection(
        run_id=run_id,
        source_id=base.source_id,
        source_type=base.source_type,
        scope={},
        coverage=ProjectionCoverage.PARTIAL_PROJECTION,
        observations=(),
        observation_revisions=(revision,),
        source_units=(carried_unit,),
        source_unit_revisions=(unit_revision,),
        relations=(),
        deltas=(),
        checkpoint={},
        carried_observation_revision_ids=(revision.id,),
    )




@pytest.mark.asyncio
async def test_source_projection_round_trips_as_one_atomic_record(db: Database) -> None:
    projection = _projection()

    await db.record_source_projection(projection)

    assert await db.get_source_projection(projection.run_id) == projection
    assert await db.get_current_source_unit_revision("unit-page-1") == projection.source_unit_revisions[0]
    assert await db.list_current_source_units("src-1") == projection.source_units


@pytest.mark.asyncio
async def test_source_projection_rejects_a_superseded_sync_attempt(db: Database) -> None:
    now = datetime.now(timezone.utc)
    enqueued = await db.enqueue_source_sync_run(source_id="src-1")
    first = await db.lease_next_source_sync_run(
        worker_id="worker-a",
        lease_seconds=60,
        now=now,
    )
    assert first is not None
    assert first.source_activity is not None

    recovered = await db.lease_next_source_sync_run(
        worker_id="worker-b",
        lease_seconds=60,
        now=now.replace(microsecond=0) + timedelta(seconds=61),
    )
    assert recovered is not None
    assert recovered.source_activity is not None
    assert recovered.run_id == enqueued.run_id

    projection = _projection()
    wrong_kind = replace(
        recovered.source_activity,
        kind=SourceActivityKind.MAINTENANCE,
    )
    with pytest.raises(SourceActivityConflict, match="fence is not current"):
        await db.record_source_projection(
            projection,
            source_activity=wrong_kind,
        )
    with pytest.raises(SourceActivityConflict, match="fence is not current"):
        await db.record_source_projection(
            projection,
            source_activity=first.source_activity,
        )

    await db.record_source_projection(
        projection,
        source_activity=recovered.source_activity,
    )
    assert await db.get_source_projection(projection.run_id) == projection




@pytest.mark.asyncio
async def test_new_projection_revision_requires_an_explicit_evidence_profile(db: Database) -> None:
    projection = _projection()
    unprofiled = replace(projection.observation_revisions[0], evidence_profile=None)

    with pytest.raises(ValueError, match="does not match its registered representation declaration"):
        await db.record_source_projection(
            replace(
                projection,
                run_id="projection-run-unprofiled",
                observation_revisions=(unprofiled,),
            )
        )


@pytest.mark.asyncio
async def test_new_projection_revision_rejects_an_unregistered_profile(db: Database) -> None:
    projection = _projection()
    unsupported = EvidenceRepresentationProfile(
        name="markdown-structural",
        version=99,
        coordinate_space=EvidenceCoordinateSpace.UNICODE_SCALAR,
    )

    with pytest.raises(ValueError, match="does not match its registered representation declaration"):
        await db.record_source_projection(
            replace(
                projection,
                run_id="projection-run-unsupported-profile",
                observation_revisions=(
                    replace(projection.observation_revisions[0], evidence_profile=unsupported),
                ),
            )
        )


@pytest.mark.asyncio
async def test_projection_source_type_must_match_persisted_configured_source(db: Database) -> None:
    projection = replace(
        _projection(),
        run_id="projection-run-forged-source-type",
        source_type="teams",
    )

    with pytest.raises(ValueError, match="does not match the persisted Configured Source"):
        await db.record_source_projection(projection)


@pytest.mark.asyncio
async def test_carried_revision_must_exist_and_is_never_inserted(db: Database) -> None:
    projection = _projection()
    await db.record_source_projection(projection)
    forged = replace(
        projection.observation_revisions[0],
        id="obsrev-forged-carried",
        evidence_profile=None,
    )

    with pytest.raises(ValueError, match="does not exist"):
        await db.record_source_projection(
            _carried_projection(
                projection,
                forged,
                run_id="projection-run-forged-carried",
            )
        )

    async with db.db.execute(
        "SELECT COUNT(*) FROM source_observation_revisions WHERE id = ?",
        (forged.id,),
    ) as cursor:
        assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_carried_revision_uses_persisted_profile_in_new_run_payload(db: Database) -> None:
    projection = _projection()
    await db.record_source_projection(projection)
    provided = replace(projection.observation_revisions[0], evidence_profile=None)
    carried = _carried_projection(
        projection,
        provided,
        run_id="projection-run-valid-carried",
    )

    await db.record_source_projection(carried)

    restored = await db.get_source_projection(carried.run_id)
    assert restored is not None
    assert restored.observation_revisions[0].evidence_profile == PAGE_PROFILE

    await db.record_source_projection(carried)


@pytest.mark.asyncio
async def test_carried_revision_rejects_payload_or_source_unit_mismatch(db: Database) -> None:
    projection = _projection()
    await db.record_source_projection(projection)

    mismatched = replace(
        projection.observation_revisions[0],
        content="forged carried content",
        evidence_profile=None,
    )
    with pytest.raises(ValueError, match="payload mismatch"):
        await db.record_source_projection(
            _carried_projection(
                projection,
                mismatched,
                run_id="projection-run-carried-content-mismatch",
            )
        )

    await db.upsert_source(
        id="src-other",
        type="confluence",
        name="Other source",
        config_json="{}",
        access_policy="workspace",
        owner_user_id="owner-1",
    )
    other_observation = SourceObservation(
        id="obs-other",
        source_id="src-other",
        source_unit_id="unit-other",
        observation_type="page_body",
        provider_key="other:body",
    )
    other_revision = SourceObservationRevision(
        id="obsrev-other",
        observation_id=other_observation.id,
        semantic_hash="other-hash",
        content=json.dumps({"title": "Other", "body": "<p>Other body</p>", "representation": "confluence-page-storage:1"}),
        evidence_profile=PAGE_PROFILE,
    )
    other_unit = SourceUnit("unit-other", "src-other", "confluence_page", "other")
    other_projection = SourceProjection(
        run_id="projection-run-other",
        source_id="src-other",
        source_type="confluence",
        scope={},
        coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
        observations=(other_observation,),
        observation_revisions=(other_revision,),
        source_units=(other_unit,),
        source_unit_revisions=(
            SourceUnitRevision(
                id="unitrev-other",
                source_unit_id=other_unit.id,
                semantic_hash="other-unit-hash",
                observation_revision_ids=(other_revision.id,),
            ),
        ),
        relations=(),
        deltas=(),
        checkpoint={},
    )
    await db.record_source_projection(other_projection)

    with pytest.raises(ValueError, match="belongs to another Source Unit"):
        await db.record_source_projection(
            _carried_projection(
                projection,
                replace(other_revision, evidence_profile=None),
                run_id="projection-run-cross-source-carried",
            )
        )


@pytest.mark.asyncio
async def test_historical_projection_retry_treats_missing_profile_as_null(db: Database) -> None:
    projection = _projection()
    legacy_projection = replace(
        projection,
        run_id="projection-run-pre-profile",
        observation_revisions=(
            replace(projection.observation_revisions[0], evidence_profile=None),
        ),
    )
    legacy_payload = source_projection_to_payload(legacy_projection)
    for revision in legacy_payload["observation_revisions"]:
        revision.pop("evidence_profile")
    legacy_payload_json = json.dumps(legacy_payload, sort_keys=True, separators=(",", ":"))
    legacy_payload_hash = hashlib.sha256(legacy_payload_json.encode()).hexdigest()
    await db.db.execute(
        """INSERT INTO source_projection_runs (
               id, source_id, source_type, coverage, scope_json, checkpoint_json,
               payload_json, payload_hash, created_at
           ) VALUES (?, ?, ?, ?, '{}', '{}', ?, ?, ?)""",
        (
            legacy_projection.run_id,
            legacy_projection.source_id,
            legacy_projection.source_type,
            legacy_projection.coverage.value,
            legacy_payload_json,
            legacy_payload_hash,
            "2026-08-27T00:00:00+00:00",
        ),
    )
    await db.db.commit()

    await db.record_source_projection(legacy_projection)








@pytest.mark.asyncio
async def test_source_unit_inventory_pages_are_filtered_and_cursor_stable(
    db: Database,
) -> None:
    await db.upsert_source(
        id="src-teams-inventory",
        type="teams",
        name="Teams Inventory",
        config_json="{}",
        access_policy="workspace",
        owner_user_id="owner-1",
    )
    for projection in (
        _teams_inventory_projection(
            "unit-a",
            "conversation-a",
            "2026-07-01T09:00:00+00:00",
            "2026-07-01T09:30:00+00:00",
        ),
        _teams_inventory_projection(
            "unit-b",
            "conversation-a",
            "2026-07-10T09:00:00+00:00",
            "2026-07-10T09:30:00+00:00",
        ),
        _teams_inventory_projection(
            "unit-c",
            "conversation-b",
            "2026-07-10T09:00:00+00:00",
            "2026-07-10T09:30:00+00:00",
        ),
    ):
        await db.record_source_projection(projection)

    filters = SourceUnitInventoryFilter(
        unit_type="teams_window",
        locator_equals={"conversation_id": "conversation-a"},
        observed_from_lte="2026-07-16T00:00:00+00:00",
        observed_to_gte="2026-07-01T00:00:00+00:00",
    )
    first = await db.list_current_source_units_page(
        "src-teams-inventory",
        filters=filters,
        limit=1,
    )
    second = await db.list_current_source_units_page(
        "src-teams-inventory",
        filters=filters,
        cursor=first.next_cursor,
        limit=1,
    )

    assert [unit.id for unit in first.units] == ["unit-a"]
    assert first.next_cursor == "unit-a"
    assert [unit.id for unit in second.units] == ["unit-b"]
    assert second.next_cursor is None


@pytest.mark.asyncio
async def test_document_write_rejects_deleted_or_missing_source(db: Database) -> None:
    document = DocumentRecord(
        doc_id="confluence-page-1",
        source="src-1",
        source_url="https://example.test/page-1",
        title="Page 1",
        space_or_project="ENG",
        author=None,
        last_modified=datetime(2026, 7, 15, tzinfo=timezone.utc),
        labels=[],
        version="1",
        content_hash="hash-1",
        token_count=0,
        last_synced=datetime(2026, 7, 15, tzinfo=timezone.utc),
    )
    await db.upsert_document(document, require_configured_source=True)
    await db.db.execute("DELETE FROM sources WHERE id = ?", ("src-1",))
    await db.db.commit()

    with pytest.raises(ValueError, match="Source does not exist"):
        await db.upsert_document(document, require_configured_source=True)
    with pytest.raises(ValueError, match="Source does not exist"):
        await db.restore_document_snapshot(
            document,
            require_configured_source=True,
        )


@pytest.mark.asyncio
async def test_synthetic_document_write_does_not_require_configured_source(db: Database) -> None:
    now = datetime(2026, 7, 15, tzinfo=timezone.utc)
    document = DocumentRecord(
        doc_id="user-memory-1",
        source="user_memory",
        source_url="apive://user-memory/user-memory-1",
        title="User memory",
        space_or_project="UNSORTED",
        author="owner-1",
        last_modified=now,
        labels=["user_memory"],
        version="1",
        content_hash="user-memory-hash-1",
        token_count=3,
        last_synced=now,
    )

    await db.upsert_document(document)

    stored = await db.get_document(document.doc_id)
    assert stored is not None
    assert (stored.doc_id, stored.source, stored.content_hash) == (
        document.doc_id,
        document.source,
        document.content_hash,
    )


@pytest.mark.asyncio
async def test_configured_document_write_serializes_with_cross_process_source_delete(
    tmp_path,
    monkeypatch,
) -> None:
    db_path = str(tmp_path / "source-write-race.db")
    writer = Database(db_path)
    deleter = Database(db_path)
    await writer.connect()
    await deleter.connect()
    await writer.upsert_source(
        id="src-race",
        type="confluence",
        name="Race source",
        config_json="{}",
        access_policy="workspace",
        owner_user_id="owner-1",
    )
    now = datetime(2026, 7, 15, tzinfo=timezone.utc)
    document = DocumentRecord(
        doc_id="doc-race",
        source="src-race",
        source_url="https://example.test/doc-race",
        title="Race document",
        space_or_project="ENG",
        author=None,
        last_modified=now,
        labels=[],
        version="1",
        content_hash="race-hash-1",
        token_count=3,
        last_synced=now,
    )
    source_fenced = asyncio.Event()
    release_writer = asyncio.Event()
    original_assert = writer._assert_document_source_writable_unlocked

    async def assert_then_pause(
        source_id: str,
        *,
        require_configured_source: bool,
    ) -> None:
        await original_assert(
            source_id,
            require_configured_source=require_configured_source,
        )
        source_fenced.set()
        await release_writer.wait()

    monkeypatch.setattr(
        writer,
        "_assert_document_source_writable_unlocked",
        assert_then_pause,
    )
    try:
        write_task = asyncio.create_task(
            writer.upsert_document(
                document,
                require_configured_source=True,
            )
        )
        await asyncio.wait_for(source_fenced.wait(), timeout=1)
        delete_task = asyncio.create_task(deleter.delete_source_cascade("src-race"))

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(delete_task), timeout=0.05)

        release_writer.set()
        await write_task
        await delete_task

        retired_source = await deleter.get_source("src-race")
        assert retired_source is not None and retired_source["status"] == "retired"
        written_document = await deleter.get_document("doc-race")
        assert written_document is not None and written_document.content_hash == "race-hash-1"
    finally:
        release_writer.set()
        await writer.close()
        await deleter.close()


@pytest.mark.asyncio
async def test_identical_projection_retry_is_idempotent(db: Database) -> None:
    projection = _projection()
    other = Database(db.db_path)
    await other.connect()

    try:
        await db.record_source_projection(projection)
        await db.record_source_projection(projection)
        await asyncio.wait_for(
            other.upsert_source(
                id="src-after-projection-retry",
                type="confluence",
                name="Writer lock probe",
                config_json="{}",
                access_policy="workspace",
                owner_user_id="owner-1",
            ),
            timeout=1,
        )
    finally:
        await other.close()

    assert await db.get_source_projection(projection.run_id) == projection


@pytest.mark.asyncio
async def test_projection_run_id_cannot_be_reused_for_different_payload(db: Database) -> None:
    projection = _projection()
    await db.record_source_projection(projection)

    with pytest.raises(ValueError, match="projection retry payload mismatch"):
        await db.record_source_projection(replace(projection, checkpoint={"cursor": "different"}))


@pytest.mark.asyncio
async def test_same_semantic_revision_can_be_reobserved_at_a_later_time(db: Database) -> None:
    initial = _projection()
    await db.record_source_projection(initial)
    later = replace(
        initial,
        run_id="projection-run-later",
        observation_revisions=(
            replace(initial.observation_revisions[0], observed_at="2026-07-16T00:00:00Z"),
        ),
        source_unit_revisions=(
            replace(initial.source_unit_revisions[0], observed_at="2026-07-16T00:00:00Z"),
        ),
        checkpoint={"cursor": "later"},
    )

    await db.record_source_projection(later)

    assert await db.get_source_projection(later.run_id) == later
    # The immutable semantic revision keeps its first-observed metadata while
    # the run payload records the later observation independently.
    assert await db.get_current_source_unit_revision("unit-page-1") == initial.source_unit_revisions[0]


@pytest.mark.asyncio
async def test_stable_unit_preserves_document_lineage_across_move(db: Database) -> None:
    initial = _projection()
    await db.record_source_projection(initial)
    moved_revision = replace(
        initial.source_unit_revisions[0],
        id="unitrev-page-1-moved",
        location_hash="parent-c",
    )
    moved = replace(
        initial,
        run_id="projection-run-moved",
        source_units=(
            replace(
                initial.source_units[0],
                locator={
                    "url": "https://example.test/new/page-1",
                    "document_id": "confluence-page-1-moved",
                },
            ),
        ),
        source_unit_revisions=(moved_revision,),
        deltas=(
            replace(
                initial.deltas[0],
                current_unit_revision_id=moved_revision.id,
                axes=frozenset({DeltaAxis.LOCATION}),
            ),
        ),
    )

    await db.record_source_projection(moved)

    assert await db.list_source_unit_document_ids("unit-page-1") == (
        "confluence-page-1-moved",
        "confluence-page-1",
    )
    current = await db.find_source_unit_by_document_id(
        "src-1",
        "confluence-page-1-moved",
    )
    historical = await db.find_source_unit_by_document_id(
        "src-1",
        "confluence-page-1",
    )
    historical_current = await db.find_source_unit_by_document_id(
        "src-1",
        "confluence-page-1",
        current_only=True,
    )
    assert current == moved.source_units[0]
    assert historical == moved.source_units[0]
    assert historical_current is None




@pytest.mark.asyncio
async def test_tombstone_preserves_unit_history_and_clears_removed_observation_current_pointer(
    db: Database,
) -> None:
    initial = _projection()
    await db.record_source_projection(initial)
    unit = initial.source_units[0]
    prior_revision = initial.source_unit_revisions[0]
    tombstone_revision = SourceUnitRevision(
        id="unitrev-page-1-tombstone",
        source_unit_id=unit.id,
        semantic_hash="tombstone-hash",
        location_hash=prior_revision.location_hash,
        membership_hash="empty-membership-hash",
        observation_revision_ids=(),
        observed_at="2026-07-15T01:00:00Z",
    )
    tombstone_unit = replace(
        unit,
        locator={**unit.locator, "tombstone_reason": "removed"},
    )
    tombstone = SourceProjection(
        run_id="projection-run-tombstone",
        source_id=initial.source_id,
        source_type=initial.source_type,
        scope=initial.scope,
        coverage=ProjectionCoverage.TOMBSTONED_DELTA,
        observations=(),
        observation_revisions=(),
        source_units=(tombstone_unit,),
        source_unit_revisions=(tombstone_revision,),
        relations=(),
        deltas=(
            RevisionDelta(
                source_unit_id=unit.id,
                previous_unit_revision_id=prior_revision.id,
                current_unit_revision_id=tombstone_revision.id,
                axes=frozenset({DeltaAxis.SEMANTIC, DeltaAxis.MEMBERSHIP}),
                coverage=ProjectionCoverage.TOMBSTONED_DELTA,
                removed_observation_ids=tuple(
                    observation.id for observation in initial.observations
                ),
            ),
        ),
        checkpoint={"tombstoned": True},
    )

    await db.record_source_projection(tombstone)

    assert await db.get_current_source_unit_revision(unit.id) == tombstone_revision
    assert await db.get_current_source_observation_revisions(unit.id) == {}
    assert await db.get_source_projection(initial.run_id) == initial
    assert await db.find_source_unit_by_document_id(
        initial.source_id,
        str(unit.locator["document_id"]),
        current_only=True,
    ) is None
    historical_tombstone = await db.find_source_unit_by_document_id(
        initial.source_id,
        str(unit.locator["document_id"]),
    )
    assert historical_tombstone == tombstone_unit

    reincarnated = replace(
        initial,
        run_id="projection-run-after-recreate",
        source_units=(
            replace(unit, id="unit-page-1-recreated", provider_key="page-1#recreated"),
        ),
        observations=(),
        observation_revisions=(),
        source_unit_revisions=(
            SourceUnitRevision(
                id="unitrev-page-1-recreated",
                source_unit_id="unit-page-1-recreated",
                semantic_hash="recreated-hash",
                observation_revision_ids=(),
            ),
        ),
        deltas=(),
        checkpoint={"recreated": True},
    )
    await db.record_source_projection(reincarnated)

    current_recreated = await db.find_source_unit_by_document_id(
        initial.source_id,
        str(unit.locator["document_id"]),
        current_only=True,
    )
    assert current_recreated is not None
    assert current_recreated.id == "unit-page-1-recreated"
    assert current_recreated.id != unit.id


@pytest.mark.asyncio
async def test_a_failed_scope_transition_stays_open_until_a_later_run_applies_it(db: Database) -> None:
    transition = ProjectionScopeTransition(
        id="scope-transition-1",
        source_id="src-1",
        previous_scope={"spaces": ["OLD"]},
        target_scope={"spaces": ["NEW"]},
        created_at="2026-07-15T00:00:00+00:00",
    )

    created = await db.create_projection_scope_transition(transition)
    running = await db.start_projection_scope_transition(created.id, run_id="run-1")
    failed = await db.fail_projection_scope_transition(
        running.id,
        run_id="run-1",
        error="provider polling is partial",
    )

    assert failed.status is ProjectionScopeTransitionStatus.FAILED
    assert failed.error == "provider polling is partial"
    assert (await db.get_open_projection_scope_transition("src-1")) == failed

    await db.start_projection_scope_transition(failed.id, run_id="run-2")
    applied = await db.complete_projection_scope_transition(failed.id, run_id="run-2")

    assert applied.status is ProjectionScopeTransitionStatus.APPLIED
    assert applied.error is None
    assert applied.completed_at is not None
    assert await db.get_open_projection_scope_transition("src-1") is None
    assert await db.list_projection_scope_transitions("src-1") == [applied]


@pytest.mark.asyncio
async def test_scope_transition_retry_identity_is_immutable(db: Database) -> None:
    transition = ProjectionScopeTransition(
        id="scope-transition-retry",
        source_id="src-1",
        previous_scope={"spaces": ["OLD"]},
        target_scope={"spaces": ["NEW"]},
    )
    await db.create_projection_scope_transition(transition)
    await db.create_projection_scope_transition(transition)

    with pytest.raises(ValueError, match="retry identity mismatch"):
        await db.create_projection_scope_transition(
            replace(transition, target_scope={"spaces": ["OTHER"]})
        )
