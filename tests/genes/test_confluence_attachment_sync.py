"""A missing Confluence file never hides the page or proves an earlier file gone."""

from __future__ import annotations

import json

import httpx
import pytest

from apive.genes import confluence_gene
from apive.genes.confluence_gene import ConfluenceGene
from apive.sources.item_failures import FailedItemRetry
from apive.sources.projection import ProjectionCoverage
from apive.storage.database import Database
from tests.contracts.document_fakes import ProviderListing
from tests.contracts.document_fakes.confluence import _CONNECTION, _Provider
from tests.genes.test_confluence_gene import _attachment
from tests.pipeline.test_document_absence import Workspace
from tests.sources.test_sync_bookkeeping import StubDocumentStore, _valid_png_bytes
from tests.support.connector_http_fixture import FakeConnectorHttp


@pytest.mark.asyncio
async def test_missing_current_file_preserves_evidence_until_complete_and_sync_now_rediscovers_it(tmp_path):
    source_id = "src-wiki"
    config = {**_CONNECTION, "page_tree_root": "100", "include_children": False}
    db = Database(str(tmp_path / "wiki.db"), document_store=StubDocumentStore())
    await db.connect()
    workspace = Workspace(db)
    provider = _Provider(ProviderListing.COMPLETE)
    files = [_attachment("chart", "chart.png")]
    link = '<ac:image><ri:attachment ri:filename="chart.png" /></ac:image>'
    text = "First version"

    def handle(request):
        if "/download/" in request.url.path:
            return httpx.Response(200, content=_valid_png_bytes(), headers={"content-type": "image/png"})
        response = provider.handle(request)
        if request.url.path.endswith("/content/100"):
            page = response.json()
            page["body"]["storage"]["value"] = f"<p>{text}</p>{link}"
            page["children"]["attachment"].update(results=files, size=len(files))
            return httpx.Response(200, json=page)
        return response

    async def sync(**options):
        with FakeConnectorHttp(handle).serving(confluence_gene):
            state = await workspace.orchestrator().sync_gene(
                gene=ConfluenceGene(dict(config), source_id), source_name="Wiki", source_id=source_id, **options
            )
        assert state.last_sync_status == "success", (state.error_message, state.failed_docs)
        assert state.docs_failed == 0
        return await db.list_source_item_failures(source_id=source_id)

    try:
        await db.upsert_source(
            id=source_id,
            type="confluence",
            name="Wiki",
            config_json=json.dumps(config),
            access_policy="workspace",
            owner_user_id="dev",
        )
        assert await sync() == ()
        text = "Updated rules"
        files = []
        (warning,) = await sync(force_full_sync=True)
        assert warning.stage == "attachment" and "chart.png" in warning.message
        projection = workspace.consumer.projections["confluence-100"]
        assert projection.coverage is ProjectionCoverage.PARTIAL_PROJECTION
        assert len(projection.carried_observation_revision_ids) == 1
        assert any(text in revision.content for revision in projection.observation_revisions)
        assert not projection.deltas[0].removed_observation_ids
        assert await sync(failed_item_retry=FailedItemRetry.RETRYABLE) == (warning,)
        workspace.consumer.committed.clear()
        (again,) = await sync()
        assert again.attachment_warning
        assert workspace.consumer.committed == []
        # A restored file need not change the page version.
        files = [_attachment("chart", "chart.png")]
        assert await sync() == ()
        assert workspace.consumer.committed == []
        restored = await db.get_source_unit_input(projection.source_units[0].id)
        assert "missing_attachments" not in restored.item.extra
        link = ""
        assert await sync(force_full_sync=True) == ()
        assert len(workspace.consumer.projections["confluence-100"].deltas[0].removed_observation_ids) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_device_record_retains_partial_coverage_in_server_projection(tmp_path):
    from dataclasses import replace

    from apive.genes.recorded import AcquiredInput, recorded_gene_class
    from apive.local_agent.document_acquisition import AcquiredInputPackage, body_sha256
    from apive.models import ScopeListing, ScopeListingKind
    from tests.genes.test_confluence_gene import _fetch_current_page
    from tests.genes.test_recorded_gene import MemoryRecord, MemoryRecordStore

    raw = await _fetch_current_page(
        '<p>Travel policy</p><ac:link><ri:attachment ri:filename="map.html" /></ac:link>', ()
    )
    package = AcquiredInputPackage(item=raw.item, body_sha256=body_sha256(raw.body), content_type=raw.content_type)
    acquired = AcquiredInputPackage.decode(package.encode())
    discovered = replace(raw.item, extra={"page_id": "123"})
    record = MemoryRecord(
        discovered=[discovered],
        listing=ScopeListing(kind=ScopeListingKind.QUERY, doc_ids=frozenset({discovered.item_id})),
        acquired=[AcquiredInput(item=acquired.item, body=raw.body, content_type=acquired.content_type)],
    )
    source_id = "src-device"
    config = {**_CONNECTION, "spaces": ["PAY"]}
    db = Database(str(tmp_path / "device.db"), document_store=StubDocumentStore())
    await db.connect()
    try:
        workspace = Workspace(db)
        await db.upsert_source(
            id=source_id,
            type="confluence",
            name="Wiki",
            config_json=json.dumps(config),
            access_policy="workspace",
            owner_user_id="dev",
        )
        gene = recorded_gene_class(ConfluenceGene)(config, source_id, record_store=MemoryRecordStore(record))
        state = await workspace.orchestrator().sync_gene(gene=gene, source_name="Wiki", source_id=source_id)
        assert state.last_sync_status == "success" and state.docs_failed == 0
        projection = workspace.consumer.projections[discovered.item_id]
        assert projection.coverage is ProjectionCoverage.PARTIAL_PROJECTION
        assert "Travel policy" in projection.observation_revisions[0].content
        (warning,) = await db.list_source_item_failures(source_id=source_id)
        assert "map.html" in warning.message
    finally:
        await db.close()
