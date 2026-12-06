"""Where a run of a Source starts (:mod:`apive.source_runs`), and how a new release retries failed Documents.

A run starts where the Source is collected: a server Source with a server
run, a device Source with a ``document_acquisition`` job on its execution
device, and a Source on its type's local-agent path, such as Teams, with that
type's collection job. The Source's collection family says whether a retry
reprocesses the failed Documents or syncs the Source.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from apive.config import AppConfig
from apive.genes import GENE_REGISTRY, gene_class
from apive.genes.family import CollectionFamilyKind, gene_family
from apive.local_agent.source_contract import DOCUMENT_ACQUISITION_OPERATION, REPROCESS_PAYLOAD_FIELD
from apive.models import SyncState
from apive.pipeline.collection_family import collection_family_class
from apive.release import current_release
from apive.runtime import DefaultRuntimeProvider, SourceSyncBoundaryError, SyncService
from apive.source_activity import SourceCollectionJobActive, SourceSyncRunActive
from apive.source_item_failures import SourceItemFailure
from apive.source_runs import (
    RELEASE_RECOVERY_TRIGGER,
    CollectionJobQueued,
    ServerRunQueued,
    SourceCollectionUnavailable,
    SourceRuns,
)
from apive.storage.adapters.context import LOCAL_DEV_USER_ID
from apive.storage.database import Database
from apive.storage.document_store import LocalDocumentStore
from tests.generation_model_fixture import assume_generation_model

NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)
# The local user, so that the routes let them manage and run the Sources.
OWNER = LOCAL_DEV_USER_ID
DEVICE_ID = "device-1"
CONFLUENCE = {"base_url": "https://wiki.example.com", "spaces": ["PAY"]}
TEAMS = {"conversation_ids": ["19:chat@thread.v2"], "initial_history_days": 30}


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "workspace.db"))
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def source_runs(db, tmp_path, monkeypatch) -> SourceRuns:
    assume_generation_model(monkeypatch)
    return SourceRuns(
        SyncService(db, AppConfig()),
        jobs=db,
        document_store=LocalDocumentStore(str(tmp_path / "documents")),
    )


async def _source(db: Database, source_id: str, source_type: str, config: dict, **execution) -> dict:
    await db.upsert_source(
        id=source_id,
        type=source_type,
        name=source_id,
        config_json=json.dumps(config),
        access_policy="workspace",
        owner_user_id=OWNER,
        **execution,
    )
    return await db.get_source(source_id)


async def _server_wiki(db: Database) -> dict:
    return await _source(db, "src-server", "confluence", CONFLUENCE)


async def _device_wiki(db: Database, *, device: str | None = DEVICE_ID) -> dict:
    return await _source(
        db,
        "src-device",
        "confluence",
        CONFLUENCE,
        execution_owner_user_id=OWNER,
        executor="device",
        execution_device_id=device,
    )


async def _teams(db: Database) -> dict:
    return await _source(db, "src-teams", "teams", TEAMS, execution_owner_user_id=OWNER)


async def _synced(db: Database, source_id: str) -> None:
    await db.upsert_sync_state(SyncState(source=source_id, last_sync_at=NOW, last_sync_status="partial"))


async def _failed_by_an_earlier_release(db: Database, source_id: str, *document_ids: str) -> None:
    for document_id in document_ids:
        await db.upsert_source_item_failure(
            SourceItemFailure(
                source_id=source_id,
                document_id=document_id,
                stage="fetch",
                error_class="builtins.ValueError",
                message="failed",
                retryable=False,
                release="0.0.1",
                failures_in_release=1,
                first_failed_at=NOW,
                last_failed_at=NOW,
            )
        )
    assert current_release() != "0.0.1"


async def _open_jobs(db: Database, source_id: str) -> list[dict]:
    """The Source's queued and leased jobs, oldest first."""

    async with db.db.execute(
        """SELECT job_id FROM local_agent_jobs WHERE source_id = ? AND status IN ('queued', 'leased')
           ORDER BY created_at, rowid""",
        (source_id,),
    ) as cursor:
        job_ids = [row["job_id"] async for row in cursor]
    return [await db.get_local_agent_job(job_id) for job_id in job_ids]


# -- The family's rule --


def test_every_registered_family_says_whether_its_failed_documents_are_read_alone() -> None:
    for source_type in GENE_REGISTRY:
        family = collection_family_class(source_type)
        expected = gene_family(gene_class(source_type)) is CollectionFamilyKind.DOCUMENT
        assert family.reads_failed_documents_alone is expected, source_type


# -- Where a sync starts --


async def test_a_server_source_syncs_with_a_server_run(db, source_runs) -> None:
    source = await _server_wiki(db)

    receipt = await source_runs.sync(source, requested_by=OWNER)

    assert isinstance(receipt, ServerRunQueued)
    assert receipt.run.trigger == "manual"


async def test_a_device_source_syncs_with_an_acquisition_job_on_its_execution_device(db, source_runs) -> None:
    source = await _device_wiki(db)

    receipt = await source_runs.sync(source, requested_by=OWNER, force_full_sync=True)

    assert isinstance(receipt, CollectionJobQueued) and receipt.created
    job = await db.get_local_agent_job(receipt.job_id)
    assert (job["operation"], job["device_id"]) == (DOCUMENT_ACQUISITION_OPERATION, DEVICE_ID)
    # A person's sync retries every failed Document of the Source.
    assert job["payload"]["force_full_sync"] is True and job["payload"]["retry_failed_items"] is True


async def test_a_teams_source_syncs_with_its_collection_job(db, source_runs) -> None:
    source = await _teams(db)

    receipt = await source_runs.sync(source, requested_by=None, trigger=RELEASE_RECOVERY_TRIGGER)

    assert isinstance(receipt, CollectionJobQueued)
    job = await db.get_local_agent_job(receipt.job_id)
    assert (job["operation"], job["device_id"], job["created_by_user_id"]) == ("teams_sync", None, OWNER)
    # The server's own sync retries the failed Documents its rule retries, not every one.
    assert "retry_failed_items" not in job["payload"]


async def test_a_device_source_without_an_execution_device_starts_nothing(db, source_runs) -> None:
    source = await _device_wiki(db, device=None)

    with pytest.raises(SourceCollectionUnavailable) as refused:
        await source_runs.sync(source, requested_by=OWNER)

    assert refused.value.code == "execution_device_required"
    assert await _open_jobs(db, source["id"]) == []


# -- The server admits no run of a Source collected on a device --


async def test_the_server_admits_no_run_of_a_device_source_that_its_device_did_not_collect(db, monkeypatch) -> None:
    assume_generation_model(monkeypatch)
    source = await _device_wiki(db)
    await _synced(db, source["id"])
    service = SyncService(db, AppConfig())

    with pytest.raises(SourceSyncBoundaryError):
        await service.enqueue_source(source["id"], trigger="manual")
    with pytest.raises(SourceSyncBoundaryError):
        await service.enqueue_reprocess(source["id"], ("doc-1",))
    assert await db.get_latest_source_sync_run(source_id=source["id"]) is None


async def test_the_server_admits_no_run_of_a_teams_source_its_device_did_not_collect(db, monkeypatch) -> None:
    assume_generation_model(monkeypatch)
    source = await _teams(db)

    with pytest.raises(SourceSyncBoundaryError):
        await SyncService(db, AppConfig()).enqueue_source(source["id"], trigger="manual")


# -- Where a reprocess starts --


async def test_a_device_source_reprocesses_with_an_acquisition_job_of_just_those_documents(db, source_runs) -> None:
    source = await _device_wiki(db)
    await _synced(db, source["id"])

    receipt = await source_runs.reprocess(source, ("doc-2", "doc-1"), requested_by=OWNER)

    assert isinstance(receipt, CollectionJobQueued) and receipt.created
    job = await db.get_local_agent_job(receipt.job_id)
    assert (job["operation"], job["device_id"]) == (DOCUMENT_ACQUISITION_OPERATION, DEVICE_ID)
    assert job["payload"][REPROCESS_PAYLOAD_FIELD] == ["doc-1", "doc-2"]


async def test_a_teams_source_reprocesses_its_stored_input_on_the_server(db, source_runs) -> None:
    source = await _teams(db)
    await _synced(db, source["id"])

    receipt = await source_runs.reprocess(source, ("doc-1",), requested_by=OWNER)

    assert isinstance(receipt, ServerRunQueued)
    assert receipt.run.reprocess_document_ids == ("doc-1",)


async def test_a_device_reprocess_waits_for_the_sources_open_job(db, source_runs) -> None:
    source = await _device_wiki(db)
    await _synced(db, source["id"])
    sync = await source_runs.sync(source, requested_by=None, trigger="scheduled")

    with pytest.raises(SourceCollectionJobActive) as refused:
        await source_runs.reprocess(source, ("doc-1",), requested_by=OWNER)

    assert refused.value.job_id == sync.job_id
    # The queued sync keeps its meaning.
    job = await db.get_local_agent_job(sync.job_id)
    assert REPROCESS_PAYLOAD_FIELD not in job["payload"]


async def test_a_device_reprocess_waits_for_the_sources_server_run(db, source_runs) -> None:
    source = await _device_wiki(db)
    await _synced(db, source["id"])
    await db.enqueue_source_sync_run(source_id=source["id"], trigger="local_agent", input_snapshot_id="laj-1:1")

    with pytest.raises(SourceSyncRunActive):
        await source_runs.reprocess(source, ("doc-1",), requested_by=OWNER)


async def test_a_sync_requested_while_a_device_reprocess_is_open_runs_after_it(db, source_runs) -> None:
    source = await _device_wiki(db)
    await _synced(db, source["id"])
    reprocess = await source_runs.reprocess(source, ("doc-1",), requested_by=OWNER)

    sync = await source_runs.sync(source, requested_by=None, trigger="scheduled")

    assert sync.created and sync.job_id != reprocess.job_id
    assert [REPROCESS_PAYLOAD_FIELD in job["payload"] for job in await _open_jobs(db, source["id"])] == [True, False]


# -- A new release retries the failed Documents of an earlier one --


async def test_a_new_release_reprocesses_a_server_sources_failed_documents_on_the_server(db, source_runs) -> None:
    source = await _server_wiki(db)
    await _synced(db, source["id"])
    await _failed_by_an_earlier_release(db, source["id"], "doc-1", "doc-2")

    assert await source_runs.retry_failures_of_earlier_releases() == 1

    run = await db.get_latest_source_sync_run(source_id=source["id"])
    assert (run.trigger, run.reprocess_document_ids) == ("reprocess", ("doc-1", "doc-2"))


async def test_a_new_release_reprocesses_a_device_sources_failed_documents_on_its_device(db, source_runs) -> None:
    source = await _device_wiki(db)
    await _synced(db, source["id"])
    await _failed_by_an_earlier_release(db, source["id"], "doc-1")

    assert await source_runs.retry_failures_of_earlier_releases() == 1

    assert await db.get_latest_source_sync_run(source_id=source["id"]) is None
    [job] = await _open_jobs(db, source["id"])
    assert (job["operation"], job["device_id"], job["created_by_user_id"]) == (
        DOCUMENT_ACQUISITION_OPERATION,
        DEVICE_ID,
        OWNER,
    )
    assert job["payload"][REPROCESS_PAYLOAD_FIELD] == ["doc-1"]


async def test_a_new_release_collects_a_teams_source_again_to_retry_its_failed_documents(db, source_runs) -> None:
    source = await _teams(db)
    await _synced(db, source["id"])
    await _failed_by_an_earlier_release(db, source["id"], "conversation-unit-1")

    assert await source_runs.retry_failures_of_earlier_releases() == 1

    # A failed conversation Unit is reached only by a new collection, so no server reprocess is queued.
    assert await db.get_latest_source_sync_run(source_id=source["id"]) is None
    [job] = await _open_jobs(db, source["id"])
    assert (job["operation"], REPROCESS_PAYLOAD_FIELD in job["payload"]) == ("teams_sync", False)
    assert len(await db.list_source_item_failures(source_id=source["id"])) == 1


async def test_a_new_release_leaves_a_device_sources_failures_to_its_open_job(db, source_runs) -> None:
    source = await _device_wiki(db)
    await _synced(db, source["id"])
    await source_runs.sync(source, requested_by=None, trigger="scheduled")
    await _failed_by_an_earlier_release(db, source["id"], "doc-1")

    # The open sync retries every failed Document of an earlier release.
    assert await source_runs.retry_failures_of_earlier_releases() == 0
    assert len(await _open_jobs(db, source["id"])) == 1


async def test_a_new_release_keeps_the_failures_of_a_device_source_no_device_runs(db, source_runs) -> None:
    source = await _device_wiki(db, device=None)
    await _synced(db, source["id"])
    await _failed_by_an_earlier_release(db, source["id"], "doc-1")

    assert await source_runs.retry_failures_of_earlier_releases() == 0
    assert await _open_jobs(db, source["id"]) == []
    assert len(await db.list_source_item_failures(source_id=source["id"])) == 1


# -- The routes a person starts runs from --


def _admin_client(db: Database, tmp_path) -> TestClient:
    from apive.server.admin_api import create_admin_app

    config = AppConfig(base_dir=tmp_path / "mem")
    config.server.jwt_secret = "test-secret"
    config.sync.scheduler_enabled = False
    config.sync.worker_enabled = False
    return TestClient(
        create_admin_app(db=db, config=config, document_store=LocalDocumentStore(str(tmp_path / "documents")))
    )


async def test_the_reprocess_route_sends_a_device_sources_reprocess_to_its_device(db, tmp_path, monkeypatch) -> None:
    assume_generation_model(monkeypatch)
    source = await _device_wiki(db)
    await _synced(db, source["id"])

    with _admin_client(db, tmp_path) as client:
        queued = client.post(f"/api/v1/sources/{source['id']}/reprocess", json={"document_ids": ["doc-1"]})
        again = client.post(f"/api/v1/sources/{source['id']}/reprocess", json={"document_ids": ["doc-2"]})

    assert queued.status_code == 202
    body = queued.json()
    assert (body["status"], body["document_ids"], "run_id" in body) == ("queued", ["doc-1"], False)
    job = await db.get_local_agent_job(body["job_id"])
    assert job["payload"][REPROCESS_PAYLOAD_FIELD] == ["doc-1"]
    # A second reprocess waits for the first, as on the server.
    assert again.status_code == 409
    assert await db.get_latest_source_sync_run(source_id=source["id"]) is None


async def test_the_sync_routes_start_a_teams_source_with_one_collection_job(db, tmp_path, monkeypatch) -> None:
    assume_generation_model(monkeypatch)
    source = await _teams(db)

    with _admin_client(db, tmp_path) as client:
        synced = client.post(f"/api/v1/sources/{source['id']}/sync")
        forced = client.post(f"/api/v1/sources/{source['id']}/force-resync")

    assert (synced.status_code, forced.status_code) == (202, 202)
    assert forced.json()["job_id"] == synced.json()["job_id"] and forced.json()["coalesced"] is True
    job = await db.get_local_agent_job(synced.json()["job_id"])
    assert (job["operation"], job["payload"]["force_full_sync"], job["payload"]["retry_failed_items"]) == (
        "teams_sync",
        True,
        True,
    )


async def test_the_sync_route_says_a_device_source_needs_its_device(db, tmp_path, monkeypatch) -> None:
    assume_generation_model(monkeypatch)
    source = await _device_wiki(db, device=None)

    with _admin_client(db, tmp_path) as client:
        refused = client.post(f"/api/v1/sources/{source['id']}/sync")

    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "execution_device_required"


async def test_the_image_re_read_sends_a_device_sources_documents_to_its_device(db, tmp_path, monkeypatch) -> None:
    import apive.server.admin_api as admin_api

    assume_generation_model(monkeypatch)
    ready = await _device_wiki(db)
    await _synced(db, ready["id"])
    unset = await _source(
        db, "src-device-unset", "confluence", CONFLUENCE, execution_owner_user_id=OWNER, executor="device"
    )
    await _synced(db, unset["id"])

    async def documents_with_an_image(*_args, **_kwargs):
        return {ready["id"]: ("doc-1",), unset["id"]: ("doc-2",)}

    monkeypatch.setattr(admin_api, "image_documents_by_source", documents_with_an_image)
    with _admin_client(db, tmp_path) as client:
        queued = client.post("/api/v1/sources/image-documents/reprocess")

    assert queued.status_code == 202
    assert (queued.json()["document_count"], queued.json()["unqueued"]) == (
        1,
        [{"source_id": unset["id"], "reason": "source_device_missing"}],
    )
    [job] = await _open_jobs(db, ready["id"])
    assert job["payload"][REPROCESS_PAYLOAD_FIELD] == ["doc-1"]


async def test_the_job_route_starts_a_sync_job_as_the_sync_route_does(db, tmp_path, monkeypatch) -> None:
    assume_generation_model(monkeypatch)
    teams = await _teams(db)
    unset = await _device_wiki(db, device=None)
    request = {"source_id": teams["id"], "source_type": "teams", "operation": "teams_sync"}

    with _admin_client(db, tmp_path) as client:
        first = client.post("/api/v1/local-agent/jobs", json={**request, "payload": {"force_full_sync": True}})
        again = client.post("/api/v1/local-agent/jobs", json=request)
        refused = client.post(
            "/api/v1/local-agent/jobs",
            json={"source_id": unset["id"], "source_type": "confluence", "operation": DOCUMENT_ACQUISITION_OPERATION},
        )

    assert (first.status_code, first.json()["coalesced"], again.json()["coalesced"]) == (201, False, True)
    assert again.json()["job_id"] == first.json()["job_id"] and first.json()["created_at"]
    job = await db.get_local_agent_job(first.json()["job_id"])
    # A person's job retries every failed Document, whichever route starts it.
    assert (job["payload"]["force_full_sync"], job["payload"]["retry_failed_items"]) == (True, True)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "execution_device_required")


class _DerivingProvider(DefaultRuntimeProvider):
    """A runtime provider whose derivation needs a generation model, as the Memory module's does."""

    def sync_needs_generation_model(self) -> bool:
        return True


async def test_a_reprocess_its_device_acquired_is_admitted_without_a_generation_model(db) -> None:
    # Refusing it would only send the device to acquire again; the worker ends the run instead.
    from apive.local_agent.source_contract import local_agent_source_config_revision

    source = await _device_wiki(db)
    await _synced(db, source["id"])
    service = SyncService(db, AppConfig(), runtime_provider=_DerivingProvider())
    assert not await service.sync_model_available()

    run = await service.enqueue_reprocess(
        source["id"],
        ("doc-1",),
        input_snapshot_id="laj-acquired:1",
        source_config_revision=local_agent_source_config_revision(source),
    )

    assert (run.status, run.reprocess_document_ids) == ("pending", ("doc-1",))


async def test_a_new_release_leaves_a_source_in_a_scope_transition_to_its_next_sync(db, source_runs) -> None:
    from apive.source_projection import ProjectionScopeTransition
    from apive.source_projection_config import canonical_projection_scope

    source = await _device_wiki(db)
    await _synced(db, source["id"])
    await _failed_by_an_earlier_release(db, source["id"], "doc-1")
    await db.create_projection_scope_transition(
        ProjectionScopeTransition(
            id="transition-1",
            source_id=source["id"],
            previous_scope=canonical_projection_scope("confluence", {**CONFLUENCE, "spaces": ["OLD"]}),
            target_scope=canonical_projection_scope("confluence", CONFLUENCE),
        )
    )

    # A reprocess would wait for the transition, and a transition run retries no failed Document.
    assert await source_runs.retry_failures_of_earlier_releases() == 0
    assert await _open_jobs(db, source["id"]) == []
    assert len(await db.list_source_item_failures(source_id=source["id"])) == 1
