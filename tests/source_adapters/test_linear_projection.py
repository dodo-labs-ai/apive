"""Read the stored Linear envelope through both direct and recorded acquisition."""

import json
from pathlib import Path

import pytest

from apive.evals.source_snapshots import SNAPSHOT_CONFIG_FIELD, SNAPSHOT_ROOT_VARIABLE
from apive.genes import create_gene
from apive.genes.linear_gene import LinearGene
from apive.models import RawContent
from apive.pipeline.source_projection_adapters import project_source_item
from apive.source_adapters.linear import COMMENT_SCHEMA, ISSUE_SCHEMA, project_native
from apive.source_structure.evidence_fragments import build_revision_fragment_index
from apive.sources.projection import ProjectionCoverage, SourceRelationType
from tests.contracts.document_fakes.linear import UPLOAD, _Provider, connected, stored, uuid

ROOT = Path(__file__).parents[1] / "fixtures/evaluation_snapshots"
SOURCE = "src-linear"


def _project(raw, normalized, prior=None):
    return project_source_item(
        source_id=SOURCE,
        source_type="linear",
        run_id="run-2" if prior else "run-1",
        item=raw.item,
        raw=raw,
        normalized=normalized,
        prior_unit_revision=prior.source_unit_revisions[0] if prior else None,
        prior_observation_revisions={r.observation_id: r for r in prior.observation_revisions} if prior else None,
    )


async def test_recorded_snapshots_replay_and_compile_both_revisions(monkeypatch):
    monkeypatch.setenv(SNAPSHOT_ROOT_VARIABLE, str(ROOT))
    source = json.loads((ROOT / "linear/source.json").read_text())
    prior = None
    units = []
    for revision in (1, 2):
        config = {
            **source["config"],
            SNAPSHOT_CONFIG_FIELD: {
                "set": "linear",
                "revision": revision,
                "replayed_at": "2026-10-30T12:00:00+00:00",
            },
        }
        gene = create_gene("linear", config, SOURCE)
        await gene.authenticate()
        try:
            (item,) = [i async for i in gene.discover()]
            raw = await gene.fetch(item)
            normalized = await gene.normalize(raw)
            assert f"{revision * 10 + 10} seconds" in normalized.markdown_body
            (artifact,) = raw.artifacts
            async with gene.open_source_artifact(artifact) as download:
                body = b"".join([chunk async for chunk in download.chunks])
            assert len(body) == artifact.declared_size_bytes and body.startswith(b"\x89PNG")
            projection = _project(raw, normalized, prior)
            if prior:
                assert projection.source_unit_revisions[0].id != prior.source_unit_revisions[0].id
            prior = projection
            (unit,) = projection.source_units
            units.append(unit.id)
            assert unit.unit_type == "linear_issue" and unit.provider_key == item.extra["issue_id"]
            assert projection.unit_title.kind == "Linear issue"
            assert projection.coverage is ProjectionCoverage.COMPLETE_SNAPSHOT
            assert len(projection.observations) == 2 + revision
            assert len(projection.relations) == 1 + revision
            for relation, left, right in zip(
                projection.relations, projection.observations[:-1], projection.observations[1:], strict=True
            ):
                assert relation.relation_type is SourceRelationType.PRECEDES
                assert (relation.from_id, relation.to_id) == (left.id, right.id)
            for observation in projection.observation_revisions:
                index = build_revision_fragment_index(observation)
                assert index.complete and index.fragments, index.errors
                record = json.loads(observation.content)
                profile = observation.evidence_profile
                assert record["representation"] == f"{profile.schema_name}:{profile.schema_version}"
                assert all(not isinstance(value, dict) for value in record.values())
        finally:
            await gene.close()
    assert units[0] == units[1]


async def test_records_and_partial_coverage():
    provider = _Provider()
    issue = provider.issues[uuid(1)]
    issue.update(
        parent={"id": uuid(42), "identifier": "ENG-42", "team": {"key": "ENG"}, "title": "Gateway"},
        estimate=0,
        cycle={"number": 4},
        projectMilestone={"name": "Launch"},
    )
    comment = issue["comments"]["nodes"][0]
    comment.update(
        parent={"id": uuid(25)}, body="> **Decision**\n>\n> Wait for review.", updatedAt="2026-07-01T00:00:00Z"
    )
    async with connected(provider) as conn:
        raw = await conn.gene.fetch(stored(1))
    native = json.loads(raw.body)
    native["truncated"] = True
    gene = LinearGene({}, SOURCE)
    replay = gene.raw_from_stored_input(raw.item, json.dumps(native).encode(), raw.content_type)
    normalized = await gene.normalize(replay)
    assert normalized.source_semantics["source_updated_at"] == "2026-07-01T00:00:00+00:00"
    projection = _project(replay, normalized)
    assert projection.coverage is ProjectionCoverage.PARTIAL_PROJECTION
    assert [o.provider_key for o in projection.observations] == [f"{uuid(1)}:core", uuid(101)]
    core, reply = [json.loads(r.content) for r in projection.observation_revisions]
    assert core["parent"] == "ENG-42 Gateway"
    assert core["state"] == "Open" and core["milestone"] == "Launch" and core["estimate"] == "0"
    assert core["links"] == ["[Review](https://github.example.com/acme/api/pull/7)"]
    assert f"linear-file:{UPLOAD}" in core["description"]
    assert reply["author_name"] == "Ada" and reply["reply_to"] == uuid(25)
    assert "**Decision**" in reply["body"]
    assert (
        COMMENT_SCHEMA.field_of("/body").reads_inner_blocks and ISSUE_SCHEMA.field_of("/description").reads_inner_blocks
    )
    assert not COMMENT_SCHEMA.field_of("/edited_at").governs_interpretation
    assert all(
        schema.field_of(p).contextual for schema in (ISSUE_SCHEMA, COMMENT_SCHEMA) for p, _ in schema.framing_fields
    )


@pytest.mark.parametrize(
    "change",
    [
        {"linear_raw": True},
        {"linear_raw": 2},
        {"truncated": None},
        {"comments_included": "yes"},
        {"comments": None},
        {"comments": [{}]},
        {"comments_included": False},
        {"issue": {}},
        {"issue.id": "other"},
        {"issue.attachments": None},
        {"issue.labels": {}},
        {"issue.trashed": True},
        {"issue.state": {"name": {"id": "wrong"}}},
        {"issue.priorityLabel": {}},
        {"issue.dueDate": {}},
    ],
)
async def test_invalid_envelopes_fail_normalization_replay_and_projection(change):
    async with connected(_Provider()) as conn:
        raw = await conn.gene.fetch(stored(1))
    native = json.loads(raw.body)
    for key, value in change.items():
        if key.startswith("issue."):
            native["issue"][key[6:]] = value
        else:
            native[key] = value
    gene = LinearGene({}, SOURCE)
    invalid = RawContent(item=raw.item, body=json.dumps(native).encode(), content_type=raw.content_type)
    with pytest.raises(ValueError):
        gene.raw_from_stored_input(raw.item, invalid.body, invalid.content_type)
    with pytest.raises(ValueError):
        await gene.normalize(invalid)
    with pytest.raises(ValueError):
        project_native(source_id=SOURCE, item=raw.item, native=native, normalized=None)
