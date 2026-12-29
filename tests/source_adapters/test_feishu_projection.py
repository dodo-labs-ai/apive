"""Feishu Unit identity and replay through the recorded Gene and Markdown v2 reader."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from apive.evals.source_snapshots import SNAPSHOT_CONFIG_FIELD, SNAPSHOT_ROOT_VARIABLE
from apive.genes import create_gene
from apive.genes.feishu_api import DOCS, WIKI
from apive.genes.feishu_gene import FeishuGene
from apive.genes.recorded import AcquiredInput, recorded_gene_class
from apive.pipeline.canonical_markdown import canonicalize_markdown
from apive.pipeline.source_projection_adapters import _stable_id, project_source_item
from apive.retrieval.documents import named_attachments
from apive.source_adapters.contracts import MARKDOWN_STRUCTURAL_PROFILE
from apive.source_structure.evidence_fragments import build_revision_fragment_index
from apive.sources.projection import SourceRelationType
from apive.storage.adapters.protocols import DocumentAttachment
from tests.contracts.document_fakes.feishu import AUTH, connected, node, reply, token_response

ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "evaluation_snapshots"


@pytest.mark.parametrize("parent", [None, "ParentDoc"])
async def test_both_revisions_replay_and_project(monkeypatch, parent):
    monkeypatch.setenv(SNAPSHOT_ROOT_VARIABLE, str(ROOT))
    config = json.loads((ROOT / "feishu/source.json").read_text())["config"]
    revisions = []
    for number, days in [(1, 30), (2, 90)]:
        config[SNAPSHOT_CONFIG_FIELD] = {
            "set": "feishu",
            "revision": number,
            "replayed_at": "2026-10-30T12:00:00+00:00",
        }
        gene = create_gene("feishu", config, "src")
        await gene.authenticate()
        try:
            (item,) = [item async for item in gene.discover()]
            raw = await gene.fetch(item)
            normalized = await gene.normalize(raw)
        finally:
            await gene.close()
        item.extra["parent_obj_token"] = parent
        projection = project_source_item(
            source_id="src", source_type="feishu", run_id=f"run-{number}", item=item, raw=raw, normalized=normalized
        )
        (unit,) = projection.source_units
        (observation,) = projection.observations
        (revision,) = projection.observation_revisions
        assert unit.unit_type == "feishu_page" and unit.provider_key == "DocHarbor7a"
        assert projection.unit_title.kind == "Feishu page" and projection.unit_title.fields == (("Title", item.title),)
        assert observation.provider_key == "DocHarbor7a:body" and observation.observation_type == "page_body"
        assert revision.evidence_profile == MARKDOWN_STRUCTURAL_PROFILE
        assert revision.content == normalized.markdown_body
        assert f"{days} days" in revision.content and "@Ada Chen" in revision.content
        assert normalized.source_semantics["source_updated_at"] == item.last_modified.isoformat()
        index = build_revision_fragment_index(revision)
        assert index.complete and index.fragments
        (relation,) = projection.relations
        assert relation.relation_type is SourceRelationType.CONTAINED_BY
        assert relation.from_id == unit.id
        kind = "feishu_page" if parent else "feishu_wiki_space"
        assert relation.to_id == _stable_id("unit", "src", kind, parent or item.extra["space_id"])
        revisions.append(revision.id)
    assert revisions[0] != revisions[1]


@pytest.mark.parametrize("prefix", ["!", ""])
def test_named_attachment_survives_canonical_markdown(prefix):
    body = canonicalize_markdown(f"{prefix}[Map](feishu:media/AbC123)")
    attachment = DocumentAttachment(revision_id="rev", name="map.png", key="media/AbC123")
    other = DocumentAttachment(revision_id="other", name="map.png", key="media/AbC1234")
    assert named_attachments(body, [attachment, other]) == (attachment,)


async def test_server_and_recorded_device_project_identical_input():
    def handle(request):
        path = request.url.path
        if path == AUTH:
            return token_response()
        if path == WIKI + "/123/nodes":
            root = node("Root", url="https://team.larkoffice.com/wiki/Root?from=share")
            return reply(items=[root], has_more=False)
        if path == DOCS + "/DocRoot":
            return reply(document={"document_id": "DocRoot", "revision_id": 8, "title": "Audit"})
        if path == DOCS + "/DocRoot/blocks":
            return reply(
                items=[
                    {"block_id": "DocRoot", "block_type": 1, "children": ["Para"]},
                    {
                        "block_id": "Para",
                        "block_type": 2,
                        "text": {
                            "elements": [
                                {"mention_user": {"user_id": "ou_a"}},
                                {"text_run": {"content": " approved "}},
                                {"inline_file": {"file_token": "Pdf", "name": "audit.pdf"}},
                            ]
                        },
                    },
                ],
                has_more=False,
            )
        assert path == "/open-apis/contact/v3/users/batch"
        return reply(items=[{"open_id": "ou_a", "name": "Ada"}])

    async def project(gene, raw):
        return project_source_item(
            source_id="src",
            source_type="feishu",
            run_id="run",
            item=raw.item,
            raw=raw,
            normalized=await gene.normalize(raw),
        )

    async with connected(handle) as (server, _):
        (item,) = [i async for i in server.discover()]
        assert item.source_url == "https://team.larkoffice.com/wiki/Root"
        discovered = replace(item, extra=dict(item.extra))
        acquired = await server.fetch(item)
        original = await project(server, acquired)

    store = AsyncMock()
    store.open.return_value.acquired.return_value = AcquiredInput(
        item, acquired.body, acquired.content_type, acquired.artifacts
    )
    device = recorded_gene_class(FeishuGene)({}, "src", record_store=store)
    await device.authenticate()
    try:
        raw = await device.fetch(discovered)
        replay = await project(device, raw)
    finally:
        await device.close()

    assert original.source_unit_revisions == replay.source_unit_revisions
    assert original.observation_revisions == replay.observation_revisions
    (artifact,) = raw.artifacts
    text = replay.observation_revisions[0].content
    assert text == "@Ada approved [audit.pdf](feishu:media/Pdf)"
    attachment = DocumentAttachment(revision_id="rev", name=artifact.filename, key=artifact.provider_key)
    assert named_attachments(text, [attachment]) == (attachment,)
