"""Transport-level collection, completeness and stored-input checks."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from apive.genes import feishu_gene
from apive.genes.feishu_api import DOCS, WIKI, FeishuError
from apive.genes.feishu_gene import FeishuGene
from apive.genes.recorded import AcquiredInput, recorded_gene_class
from apive.genes.toolkit.http import ConnectorRateLimited
from apive.local_agent.acquisition_daemon import _list_excluded_scope
from apive.models import AbsenceAnswer, RawContent, ScopeListingKind, require_attested_content
from apive.pipeline.collection_family import DocumentFamily, _TransitionStaysOpen
from apive.source_types.feishu import DESCRIPTOR
from apive.sources.artifacts import MAX_SOURCE_ARTIFACT_STORAGE_BYTES
from apive.sources.projection import ProjectionScopeTransition
from tests.contracts.document_fakes import CHANGED_SINCE, ProviderListing, fakes_for
from tests.contracts.document_fakes.feishu import AUTH, CONFIG, FAKES, connected, node, reply, stored, token_response
from tests.support.connector_http_fixture import FakeConnectorHttp

DOC = DOCS + "/DocRoot"


@pytest.mark.parametrize("case", FAKES.listing_configs.values())
async def test_query_contract_and_origin_preference(case):
    assert fakes_for("feishu") is FAKES
    async with FAKES.connect(case.config) as conn:
        assert not conn.requests
        items = [item async for item in conn.gene.discover(CHANGED_SINCE)]
        assert {i.item_id for i in items} == {"feishu-DocCursor", "feishu-DocMoved"}
        assert len(items) == 2
        assert next(i for i in items if i.title == "Moved").source_url == "https://www.feishu.cn/wiki/Moved"
        calls = len(conn.requests)
        listing = await conn.gene.list_scope()
        assert len(conn.requests) == calls and listing.kind == ScopeListingKind.QUERY
        assert listing.doc_ids == {"feishu-DocCursor", "feishu-DocMoved", "feishu-DocRoot"}
    assert all(client.is_closed for client in conn.clients)
    async with FAKES.connect(case.config) as conn:
        assert await conn.gene.list_scope() == listing
    async with FAKES.connect(case.config) as conn:
        candidates = [await conn.gene.rediscover(i) for i in FAKES.rediscover_candidates(case.config)]
        assert {i.item_id for i in candidates if i} == listing.doc_ids
        assert next(i for i in candidates if i and i.title == "Cursor").extra["parent_obj_token"] == "DocRoot"


@pytest.mark.parametrize("broken", [ProviderListing.TRUNCATED, ProviderListing.FAILED])
async def test_incomplete_listing_never_attests_scope(broken):
    async with FAKES.connect(CONFIG, broken) as conn:
        with pytest.raises((RuntimeError, httpx.HTTPStatusError)):
            await conn.gene.list_scope()
        assert conn.gene._discovered_scope is None


async def test_preview_stops_at_limit_and_cannot_attest_scope():
    async with FAKES.connect({**CONFIG, "_apive_preview_limit": 1}) as conn:
        assert len([i async for i in conn.gene.discover()]) == 1
        assert len(conn.requests) == 2
        with pytest.raises(RuntimeError, match="preview"):
            await conn.gene.list_scope()


async def test_cursor_seconds_missing_timestamps_cycles_and_unsupported_nodes(caplog):
    def handle(request):
        if request.url.path == AUTH:
            return token_response()
        if "parent_node_token" in request.url.params:
            return reply(items=[node("A", children=True)], has_more=False)
        return reply(
            items=[
                node("A", children=True, edited=CHANGED_SINCE),
                node("B", obj_edit_time=None, node_create_time=None),
                *(node(kind, obj_type=kind) for kind in ("sheet", "bitable", "mindnote", "slides", "doc", "file")),
            ],
            has_more=False,
        )

    async with connected(handle) as (gene, _):
        with caplog.at_level("INFO"):
            assert [i.title async for i in gene.discover(CHANGED_SINCE.replace(microsecond=500))] == ["A", "B"]
        assert all(kind in caplog.text for kind in ("sheet", "bitable", "mindnote", "slides", "doc", "file"))


async def test_both_depth_limits_fail_closed():
    def handle(request):
        if request.url.path == AUTH:
            return token_response()
        query = request.url.params
        if request.url.path.endswith("get_node"):
            key = query["token"]
            return reply(node=node(key, str(int(key) + 1)))
        depth = int(query.get("parent_node_token", "0")) + 1
        return reply(items=[node(str(depth), children=True)], has_more=False)

    async with connected(handle, dict(CONFIG, wiki_spaces=[], wiki_nodes=["200"])) as (gene, _):
        with pytest.raises(RuntimeError, match="64"):
            await gene.rediscover(stored("1"))
    async with connected(handle) as (gene, _):
        with pytest.raises(RuntimeError, match="64"):
            await gene.list_scope()
        assert gene._discovered_scope is None


@pytest.mark.parametrize(
    "status,code,answer",
    [
        (200, 0, AbsenceAnswer.EXISTS),
        (400, 1770003, AbsenceAnswer.ABSENT),
        (404, 1770002, AbsenceAnswer.ABSENT),
        (403, 1770032, AbsenceAnswer.HIDDEN),
        (403, 99991672, None),
        (401, 99991661, None),
        (400, 99991663, None),
        (410, 1770003, None),
        (404, 1770003, None),
        (400, 99991400, None),
        (500, 1770003, None),
        (200, 404, None),
    ],
)
async def test_only_exact_docx_evidence_answers_absence(status, code, answer):
    def handle(request):
        if request.url.path == AUTH:
            return token_response()
        assert request.url.path == DOC
        return reply(code, status)

    async with connected(handle) as (gene, _):
        if answer is None:
            with pytest.raises((FeishuError, httpx.HTTPStatusError)):
                await gene.confirm_absent([stored()])
        else:
            assert await gene.confirm_absent([stored()]) == {"feishu-DocRoot": answer}


@pytest.mark.parametrize("code", [131005, 131006, 99991672, 99991661])
async def test_only_not_found_allows_object_fallback_across_roots(code):
    def handle(request):
        if request.url.path == AUTH:
            return token_response()
        assert request.url.path == WIKI + "/get_node"
        query = request.url.params
        if query["token"] == "Root":
            return reply(code, 400)
        if query["token"] == "DocRoot":
            assert query["obj_type"] == "docx"
            return reply(node=node("New", "Other", obj_token="DocRoot"))
        assert query["token"] == "Other"
        return reply(node=node("Other"))

    config = dict(CONFIG, wiki_spaces=["456"], wiki_nodes=["First", "Other"])
    async with connected(handle, config) as (gene, _):
        if code == 131005:
            item = await gene.rediscover(stored())
            assert item.extra["parent_obj_token"] == "DocOther" and item.source_url.endswith("/wiki/New")
        else:
            with pytest.raises(FeishuError):
                await gene.rediscover(stored())


@pytest.mark.parametrize("origin_in_scope", [False, True])
async def test_fresh_gene_finds_replacement_shortcut_or_preferred_origin(origin_in_scope):
    origin = node("Original", obj_token="DocRoot", space_id="123" if origin_in_scope else "456")
    replacement = node("Replacement", obj_token="DocRoot", node_type="shortcut")

    def handle(request):
        if request.url.path == AUTH:
            return token_response()
        if request.url.path == WIKI + "/get_node":
            token = request.url.params["token"]
            if token == "Root":
                return reply(131005, 400)
            assert token == "DocRoot" and request.url.params["obj_type"] == "docx"
            return reply(node=origin)
        assert request.url.path == WIKI + "/123/nodes"
        return reply(items=[replacement], has_more=False)

    async with connected(handle) as (gene, _):
        current = await gene.rediscover(stored())
        assert current.item_id == stored().item_id
        assert current.extra["node_token"] == ("Original" if origin_in_scope else "Replacement")


@pytest.mark.parametrize("root", [{"wiki_spaces": ["123"]}, {"wiki_nodes": ["Root"]}])
@pytest.mark.parametrize(
    "status,code,stage,rejected",
    [
        (400, 131005, "root", True),
        (404, 0, "root", True),
        (400, 131006, "root", False),
        (403, 131006, "root", False),
        (401, 10003, "root", False),
        (404, 99991672, "root", False),
        (404, 99991663, "root", False),
        (404, 0, "auth", False),
        (400, 131005, "child", False),
        (404, 0, "child", False),
    ],
)
async def test_excluded_wiki_scope_on_server_and_device(root, status, code, stage, rejected):
    def handle(request):
        if request.url.path == AUTH:
            return reply(code, status) if stage == "auth" else token_response()
        if stage == "child" and "parent_node_token" not in request.url.params:
            parent = node("Root", children=True)
            if request.url.path.endswith("/get_node"):
                return reply(node=parent)
            return reply(items=[parent], has_more=False)
        return reply(code, status)

    config = {**CONFIG, "wiki_spaces": [], **root}
    target = {"wiki_spaces": ["999"]}
    transition = ProjectionScopeTransition("change", "src", root, target)
    db = AsyncMock()
    db.get_projection_scope_transition.return_value = transition

    @asynccontextmanager
    async def excluded(scope):
        assert scope == root
        async with connected(handle, config) as (gene, _):
            yield gene

    family = DocumentFamily(FeishuGene({**CONFIG, **target}, "src"), db=db, doc_store=None, source_id="src")
    family.prepare(collection_attempt=None, excluded_scope_gene=excluded)
    if rejected:
        assert await family._list_excluded_scopes(transition) is None
    else:
        with pytest.raises(_TransitionStaysOpen):
            await family._list_excluded_scopes(transition)

    with FakeConnectorHttp(handle).serving(feishu_gene):
        result = await _list_excluded_scope(
            lambda settings: FeishuGene(settings, "src"), {"scope_key": "old", "config": config}
        )
    if rejected:
        assert result.rejection and "Wiki root" in result.rejection
    else:
        assert result is None


async def test_missing_later_space_page_does_not_reject_the_root():
    def handle(request):
        if request.url.path == AUTH:
            return token_response()
        if "page_token" in request.url.params:
            return reply(131005, 400)
        return reply(items=[node("Root")], has_more=True, page_token="next")

    async with connected(handle) as (gene, _):
        with pytest.raises(FeishuError):
            await gene.list_scope()
        assert gene._discovered_scope is None


async def test_fresh_membership_overrides_previous_walk():
    def handle(request):
        if request.url.path == AUTH:
            return token_response()
        if request.url.path.endswith("/nodes"):
            return reply(items=[node("Root")], has_more=False)
        return reply(node=node("Root", space_id="999"))

    async with connected(handle) as (gene, _):
        await gene.list_scope()
        assert await gene.rediscover(stored()) is None


def page(*blocks):
    return [{"block_id": "DocRoot", "block_type": 1, "children": [b["block_id"] for b in blocks]}, *blocks]


def paragraph(*elements):
    return {"block_id": "Text", "block_type": 2, "text": {"elements": list(elements)}}


def provider(blocks, *, revisions=None, extra=None):
    ids = iter(revisions) if revisions else None

    def handle(request):
        path = request.url.path
        if path == AUTH:
            return token_response()
        if path == DOC:
            return reply(document={"document_id": "DocRoot", "revision_id": next(ids) if ids else 1, "title": "Report"})
        if path == DOC + "/blocks":
            params = request.url.params
            assert params["document_revision_id"] == "-1" and params["page_size"] == "500"
            if params.get("page_token") == "next":
                return reply(items=blocks[1:], has_more=False)
            return reply(items=blocks[:1], has_more=len(blocks) > 1, page_token="next")
        assert extra is not None, path
        return extra(request)

    return handle


async def test_snapshot_discards_a_torn_read_and_fails_after_two():
    blocks = page(paragraph({"text_run": {"content": "Update"}}))
    async with connected(provider(blocks, revisions=[1, 2, 2, 2])) as (gene, _):
        raw = await gene.fetch(stored())
        assert json.loads(raw.body)["revision_id"] == 2
        assert raw.item.version == "2" and raw.item.title == "Report"
        assert not raw.authoritative_empty and raw.empty_evidence is None
        assert (await gene.normalize(raw)).markdown_body == "Update"
    async with connected(provider(blocks, revisions=[1, 2, 3, 4])) as (gene, _):
        with pytest.raises(RuntimeError, match="both reads") as exc:
            await gene.fetch(stored())
        assert exc.value.retryable


async def test_empty_replays_without_transporting_flags():
    async with connected(provider(page())) as (gene, _):
        raw = await gene.fetch(stored())
        assert raw.authoritative_empty and raw.empty_evidence == "feishu_docx_blocks_complete"
        require_attested_content(raw, await gene.normalize(raw))
    store = AsyncMock()
    store.open.return_value.acquired.return_value = AcquiredInput(raw.item, raw.body, raw.content_type)
    recorded = recorded_gene_class(FeishuGene)(CONFIG, "src", record_store=store)
    await recorded.authenticate()
    try:
        replay = await recorded.fetch(stored())
        require_attested_content(replay, await recorded.normalize(replay))
        assert replay.empty_evidence == raw.empty_evidence
    finally:
        await recorded.close()


@pytest.mark.parametrize("caption", ["", "Site map"])
async def test_empty_image_slot_survives_fetch_replay_and_projection_without_media(caption):
    image = {"token": "", "width": 640, "height": 240}
    if caption:
        image["caption"] = {"content": caption}
    blocks = page({"block_id": "Slot", "block_type": 27, "image": image})
    async with connected(provider(blocks)) as (gene, _):
        raw = await gene.fetch(stored())
        assert not raw.artifacts
        assert json.loads(raw.body)["blocks"] == blocks
        replay = gene.raw_from_stored_input(raw.item, raw.body, raw.content_type)
        for snapshot in (raw, replay):
            assert not snapshot.authoritative_empty
            normalized = await gene.normalize(snapshot)
            assert normalized.markdown_body == ("*[Image unavailable]* " + caption).rstrip()
            projection = DESCRIPTOR.project_native(
                source_id="src", item=snapshot.item, native=json.loads(snapshot.body), normalized=normalized
            )
            assert projection.observations[0].content == normalized.markdown_body


@pytest.mark.parametrize(
    "invalid",
    [
        {"feishu_raw": True},
        {"feishu_raw": 2},
        {"revision_id": 2},
        {"mention_names": {"ou": 1}},
        {"document": {"document_id": "Other", "revision_id": 1}},
        {"blocks": []},
        {"blocks": page(paragraph({"text_run": {}}))},
        {"blocks": page({"block_type": 2, "block_id": "Bad"})},
        {"blocks": [{"block_id": "DocRoot", "block_type": 1, "children": ["Missing"]}]},
        {"blocks": page(paragraph({"mention_user": None}))},
        {"blocks": page(paragraph({"inline_file": {}}))},
        {"blocks": page({"block_id": "File", "block_type": 23, "file": {"token": ""}})},
        *(
            {"blocks": page({"block_id": "Image", "block_type": 27, "image": image})}
            for image in (None, {}, {"token": None}, {"token": 0}, {"token": " "}, {"token": "../bad"})
        ),
        {"blocks": page(paragraph(), paragraph())},
        {"blocks": page() + [paragraph()]},
    ],
)
async def test_malformed_input_cannot_attest_or_project(invalid):
    native = {
        "document": {"document_id": "DocRoot", "revision_id": 1},
        "revision_id": 1,
        "feishu_raw": 1,
        "blocks": page(),
        "mention_names": {},
        **invalid,
    }
    gene, item = FeishuGene(CONFIG, "src"), stored()
    raw = RawContent(item, json.dumps(native).encode(), "application/json")
    with pytest.raises(ValueError):
        gene.raw_from_stored_input(item, raw.body, raw.content_type)
    with pytest.raises(ValueError):
        await gene.normalize(raw)
    with pytest.raises(ValueError):
        DESCRIPTOR.project_native(source_id="src", item=item, native=native, normalized=None)


@pytest.mark.parametrize("code", [0, 99991672, 99991400, 500])
async def test_mentions_batch_cache_and_refuse_transient_failures(code):
    batches = []

    def contacts(request):
        assert request.url.path == "/open-apis/contact/v3/users/batch"
        batch = request.url.params.get_list("user_ids")
        batches.append(batch)
        if code:
            return reply(code, 500 if code == 500 else 403)
        return reply(items=[{"open_id": uid, "name": "Name" + uid} for uid in batch])

    elements = [{"mention_user": {"user_id": f"ou_{i}"}} for i in range(51)]
    blocks = page(paragraph(*elements, elements[0]))
    async with connected(provider(blocks, extra=contacts)) as (gene, _):
        if code in (99991400, 500):
            with pytest.raises(ConnectorRateLimited if code == 99991400 else httpx.HTTPStatusError):
                await gene.fetch(stored())
            return
        raw = await gene.fetch(stored())
        assert raw.body == (await gene.fetch(stored())).body
        assert [len(b) for b in batches] == ([50] if code else [50, 1])
        expected = "@user:ou_0" if code else "@Nameou_0"
        assert expected in (await gene.normalize(raw)).markdown_body


async def test_artifacts_are_unique_bounded_and_stream_with_transport_mime():
    probes = []

    def media(request):
        token = request.url.path.split("/")[-2]
        assert request.url.path == f"/open-apis/drive/v1/medias/{token}/download"
        if "range" not in request.headers:
            assert token == "Img"
            return httpx.Response(200, content=b"abcdef", headers={"Content-Type": "image/png; charset=binary"})
        assert request.headers["range"] == "bytes=0-0"
        probes.append(token)
        headers = {
            "Content-Type": "image/svg+xml" if token == "Svg" else "image/png",
            "Content-Disposition": 'attachment; filename="map.png"',
        }
        if token != "Unknown":
            size = MAX_SOURCE_ARTIFACT_STORAGE_BYTES + 1 if token == "Huge" else 6
            headers["Content-Range"] = f"bytes 0-0/{size}"
        return httpx.Response(206, headers=headers, content=b"a")

    blocks = page(
        *(
            {"block_id": str(i), "block_type": 27, "image": {"token": token}}
            for i, token in enumerate(["Img", "", "Img", "Svg", "Huge", "Unknown"])
        ),
        {"block_id": "archive", "block_type": 23, "file": {"token": "Zip", "name": "bad.zip"}},
        {"block_id": "pdf", "block_type": 23, "file": {"token": "Pdf", "name": "report.pdf"}},
        {"block_id": "board", "block_type": 43, "board": {"token": "Board"}},
        paragraph(
            {"file": {"file_token": "Pdf", "source_block_id": "pdf"}},
            {"inline_file": {"token": "Inline", "name": "plan.pdf"}},
        ),
    )
    async with connected(provider(blocks, extra=media)) as (gene, _):
        raw = await gene.fetch(stored())
        assert probes == ["Img", "Svg", "Huge", "Unknown"]
        assert [a.provider_key for a in raw.artifacts] == ["media/Img", "media/Pdf", "media/Inline"]
        for artifact in raw.artifacts:
            assert artifact.parent_observation_type == "page_body" and artifact.parent_provider_key == "DocRoot:body"
            assert artifact.provider_key == artifact.provider_revision
        image = raw.artifacts[0]
        assert (image.filename, image.media_type, image.declared_size_bytes) == ("map.png", "image/png", 6)
        assert raw.artifacts[1].media_type == "application/pdf"
        async with gene.open_source_artifact(image) as download:
            assert download.media_type == "image/png; charset=binary"
            assert b"".join([chunk async for chunk in download.chunks]) == b"abcdef"
