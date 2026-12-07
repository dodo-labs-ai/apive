"""The Unit Title: every adapter names its Unit, and every model reading of the Unit shows that name.

The Unit Title is reading context carried by the projection. It is no Observation,
no Evidence and no part of a Unit revision, so revisions are compared in the
current representation only.
"""
import json
from hashlib import sha256
from html import escape
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from apive.source_structure.evidence_role import EvidenceRole
from apive.storage.memory_records.evidence import ActiveSupportEvidence
from apive.models import ContentItem, NormalizedContent, RawContent
from apive.pipeline.source_projection_adapters import project_source_item
from apive.sources.projection import render_unit_title
from apive.sources.projection import (
    AnchorKind,
    ProjectionCoverage,
    SourceAnchor,
    SourceObservation,
    SourceObservationRevision,
    source_projection_from_payload,
    source_projection_to_payload,
)
from apive.sources.representation import (
    UNIT_TITLE_OBSERVATION_PROFILE,
    in_current_representation,
    shown_as_reading_context,
)
from apive.storage.database import projection as database_module
from apive.storage.database import Database
from tests.source_types.test_evidence_catalog_source_matrix import (
    TEXTUAL_BUILTIN_SOURCE_TYPES,
    _projection_inputs,
)
from tests.support.conversation_fixture import (
    teams_unit_payload,
)
COMMENT = "Decision: retain A7 for regular payroll."
NOW = datetime(2026, 9, 26, tzinfo=timezone.utc)
# How a Unit Title was stored when it was the Unit's first Observation.
LEGACY_TITLE_TYPE = "unit_identity"
LEGACY_TITLE_PROFILE = UNIT_TITLE_OBSERVATION_PROFILE
def jira(summary="Payroll run fails", *, issue_type=None, description="Payroll context.", comments_truncated=False,
         comments=(("501", COMMENT),), prior=None, run_id="run-1"):
    item = ContentItem(
        item_id="jira-PAYR-180000", title=summary, source_url="https://jira.example.test/browse/PAYR-180000",
        last_modified=NOW, version=run_id, extra={"issue_key": "PAYR-180000"},
    )
    fields = {
        "summary": summary, "description": description, "status": None, "priority": None,
        "assignee": None, "labels": [], "resolution": None, "updated": NOW.isoformat(),
        **({"issuetype": {"name": issue_type}} if issue_type else {}),
    }
    payload = {
        "id": "180000", "key": "PAYR-180000", "fields": fields,
        "renderedFields": {"description": f"<p>{escape(description)}</p>" if description else None},
        "_comments": [
            {"id": comment_id, "body": body, "renderedBody": f"<p>{escape(body)}</p>"} for comment_id, body in comments
        ],
        "_comments_included": True,
        "_comments_total": len(comments) + 1 if comments_truncated else len(comments),
        "changelog": {"startAt": 0, "histories": [], "total": 0},
        **(
            {"_comments_truncated": {"returned": len(comments), "total": len(comments) + 1}}
            if comments_truncated
            else {}
        ),
    }
    return project_source_item(
        source_id="src-jira", source_type="jira", run_id=run_id, item=item,
        raw=RawContent(item=item, body=json.dumps(payload).encode(), content_type="application/json"),
        normalized=NormalizedContent(item=item, markdown_body="normalized Jira"),
        prior_unit_revision=prior.source_unit_revisions[0] if prior else None,
        prior_observation_revisions=(
            {revision.observation_id: revision for revision in prior.observation_revisions} if prior else None
        ),
    )


def teams(messages, *, conversation_name="Payroll Dev", prior=None, run_id="run-1"):
    times = [message["time"] for message in messages]
    item = ContentItem(
        item_id="teams-window-1", title=f"Group: {conversation_name} -- {times[0]}-{times[-1]}",
        source_url="https://teams.example.test/conversations/conversation-1", last_modified=NOW, version=run_id,
        extra={"conversation_id": "conversation-1", "window_id": "window-1", "root_message_id": messages[0]["id"],
               "block_start": times[0], "block_end": times[-1]},
    )
    payload = teams_unit_payload(messages, conversation_id="conversation-1", conversation_name=conversation_name)
    return project_source_item(
        source_id="src-teams", source_type="teams", run_id=run_id, item=item,
        raw=RawContent(item=item, body=json.dumps(payload).encode(), content_type="application/json"),
        normalized=NormalizedContent(item=item, markdown_body="normalized Teams window"),
        prior_unit_revision=prior.source_unit_revisions[0] if prior else None,
        prior_observation_revisions=(
            {revision.observation_id: revision for revision in prior.observation_revisions} if prior else None
        ),
    )


FIRST_MESSAGE = {"id": "msg-1", "content": COMMENT, "time": "2026-09-29T02:39:00+00:00"}
LATER_MESSAGE = {"id": "msg-2", "content": "Agreed.", "time": "2026-09-29T03:10:00+00:00"}
def with_stored_title(projection):
    """The projection as stored when its Unit Title was the Unit's first Observation."""
    unit = projection.source_units[0]
    observation = SourceObservation(
        id="obs-stored-title", source_id=projection.source_id, source_unit_id=unit.id,
        observation_type=LEGACY_TITLE_TYPE, provider_key="$unit_identity", locator={},
    )
    revision = SourceObservationRevision(
        id="obsrev-stored-title", observation_id=observation.id, semantic_hash="stored-title",
        content=render_unit_title(projection.unit_title), metadata={"provider_key": "$unit_identity"},
        evidence_profile=LEGACY_TITLE_PROFILE,
    )
    unit_revision = replace(
        projection.source_unit_revisions[0], id="unitrev-stored-title", semantic_hash="stored-title",
        membership_hash="stored-title",
        observation_revision_ids=tuple(sorted((*projection.source_unit_revisions[0].observation_revision_ids, revision.id))),
    )
    return replace(
        projection,
        run_id=f"{projection.run_id}-stored-title",
        observations=(observation, *projection.observations),
        observation_revisions=(revision, *projection.observation_revisions),
        source_unit_revisions=(unit_revision,),
        deltas=(replace(projection.deltas[0], current_unit_revision_id=unit_revision.id),),
    )


def title_part(stored):
    """Required Evidence a Support selected on the stored Unit Title."""
    revision = next(item for item in stored.observation_revisions if not in_current_representation(item))
    return ActiveSupportEvidence(
        memory_id="memory", source_id=stored.source_id, reference_id="e-title", evidence_unit_id="eu1",
        role=EvidenceRole.REQUIRED,
        anchor=SourceAnchor(
            kind=AnchorKind.REVISION_RANGE, observation_id=revision.observation_id,
            observation_revision_id=revision.id, range_start=0, range_end=len(revision.content),
        ),
        excerpt=revision.content, raw_content_sha256=sha256(revision.content.encode()).hexdigest(),
        presentation_sha256=sha256(revision.content.encode()).hexdigest(),
    )


async def database_with_stored_title(tmp_path, monkeypatch, stored) -> Database:
    """A store whose current revision of the Unit is ``stored``, recorded under the contracts of its time."""
    db = Database(str(tmp_path / "title.db"))
    await db.connect()
    await db.upsert_source(
        id=stored.source_id, type=stored.source_type, name=stored.source_type, config_json="{}",
        access_policy="workspace", owner_user_id="owner-1",
    )
    declared = database_module.declared_representation_profiles
    with monkeypatch.context() as stored_contracts:
        stored_contracts.setattr(
            database_module, "declared_representation_profiles",
            lambda *, source_type, observation_type: (
                frozenset({LEGACY_TITLE_PROFILE}) if observation_type == LEGACY_TITLE_TYPE
                else declared(source_type=source_type, observation_type=observation_type)
            ),
        )
        await db.record_source_projection(stored)
    return db


def test_jira_unit_title_names_the_issue_from_payload_values_only():
    assert render_unit_title(jira(issue_type="Defect").unit_title) == (
        "Jira issue\nKey: PAYR-180000\nType: Defect\nSummary: Payroll run fails"
    )
    # A package without an issue type names what it has; nothing is guessed.
    assert render_unit_title(jira().unit_title) == "Jira issue\nKey: PAYR-180000\nSummary: Payroll run fails"


@pytest.mark.parametrize("source_type", [*TEXTUAL_BUILTIN_SOURCE_TYPES, "extension_document"])
def test_every_adapter_names_its_unit_outside_its_observations(source_type):
    item, raw, normalized, _ = _projection_inputs(source_type, "Use traceId.", version="1")
    projection = project_source_item(
        source_id=f"src-{source_type}", source_type=source_type, run_id="run-title",
        item=item, raw=raw, normalized=normalized,
    )
    kind, *fields = render_unit_title(projection.unit_title).split("\n")

    assert kind and all(": " in field and field.split(": ", 1)[1] for field in fields)
    assert "None" not in render_unit_title(projection.unit_title)
    assert all(revision.content != render_unit_title(projection.unit_title) for revision in projection.observation_revisions)
    assert not any(observation.provider_key.startswith("$") for observation in projection.observations)


def test_the_stored_projection_carries_the_unit_title_and_one_stored_without_it_names_no_unit():
    projection = jira(issue_type="Defect")
    payload = source_projection_to_payload(projection)

    assert source_projection_from_payload(payload).unit_title == projection.unit_title
    payload.pop("unit_title")
    assert source_projection_from_payload(payload).unit_title is None
    assert "unit_title" not in source_projection_to_payload(replace(projection, unit_title=None))


def test_renaming_a_unit_creates_no_revision():
    first = jira(issue_type="Defect")
    renamed = jira(issue_type="Story", prior=first, run_id="run-2")

    assert renamed.source_unit_revisions[0].id == first.source_unit_revisions[0].id
    assert renamed.deltas[0].axes == frozenset() and not renamed.deltas[0].requires_extraction
    assert render_unit_title(renamed.unit_title).split("\n")[2] == "Type: Story"


def test_an_unchanged_unit_stored_without_a_title_produces_no_work():
    first = jira()
    again = jira(prior=first, run_id="run-2")
    delta = again.deltas[0]

    assert again.source_unit_revisions[0] == first.source_unit_revisions[0]
    assert (delta.axes, delta.changed_anchors, delta.added_observation_ids, delta.removed_observation_ids) == (
        frozenset(), (), (), (),
    )
    assert not delta.requires_extraction


def test_the_stored_unit_title_is_outside_the_current_representation():
    stored = with_stored_title(jira())

    assert [in_current_representation(revision) for revision in stored.observation_revisions] == [
        False, *(True for _ in jira().observation_revisions),
    ]
    # Of the revisions outside it, the title is one every reading still shows.
    assert [shown_as_reading_context(revision) for revision in stored.observation_revisions] == [
        True, *(False for _ in jira().observation_revisions),
    ]


def test_a_unit_whose_prior_revision_held_only_its_title_is_compared_with_that_revision():
    stored = with_stored_title(jira())
    [title_revision] = [revision for revision in stored.observation_revisions if not in_current_representation(revision)]
    title_only = replace(stored.source_unit_revisions[0], observation_revision_ids=(title_revision.id,))
    current = jira(
        prior=SimpleNamespace(source_unit_revisions=(title_only,), observation_revisions=(title_revision,)),
        run_id="run-2",
    )
    delta = current.deltas[0]
    content_ids = tuple(sorted(observation.id for observation in current.observations))

    assert delta.previous_unit_revision_id == title_only.id
    # All content is new to that revision; the title is retired, not removed.
    assert delta.added_observation_ids == content_ids
    assert tuple(anchor.observation_id for anchor in delta.changed_anchors) == content_ids
    assert delta.removed_observation_ids == ()


@pytest.mark.asyncio
async def test_a_partial_unit_that_stored_its_title_is_recorded_and_read_without_it(tmp_path, monkeypatch):
    stored = with_stored_title(jira())
    partial = jira(comments_truncated=True, prior=stored, run_id="run-2")

    assert partial.coverage is ProjectionCoverage.PARTIAL_PROJECTION
    assert "obsrev-stored-title" not in {revision.id for revision in partial.observation_revisions}
    assert partial.carried_observation_revision_ids == ()
    # Partial coverage proves nothing absent; the title is retired, not removed.
    assert partial.deltas[0].removed_observation_ids == ()

    db = await database_with_stored_title(tmp_path, monkeypatch, stored)
    try:
        await db.record_source_projection(partial)

        unit_id = partial.source_units[0].id
        current = await db.get_current_source_unit_projection(unit_id)
        assert current.source_unit_revisions[0].id == partial.source_unit_revisions[0].id
        assert set(await db.get_current_source_observation_revisions(unit_id)) == {
            observation.id for observation in partial.observations
        }
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_an_observation_a_partial_projection_carries_keeps_its_current_revision(tmp_path, monkeypatch):
    stored = with_stored_title(jira(comments=(("501", COMMENT), ("502", "Second comment."))))
    partial = jira(comments=(("502", "Second comment."),), comments_truncated=True, prior=stored, run_id="run-2")
    [carried] = [revision for revision in stored.observation_revisions if revision.id in partial.carried_observation_revision_ids]

    db = await database_with_stored_title(tmp_path, monkeypatch, stored)
    try:
        await db.record_source_projection(partial)

        unit_id = partial.source_units[0].id
        current = await db.get_current_source_unit_projection(unit_id)
        assert set(current.source_unit_revisions[0].observation_revision_ids) == {
            revision.id for revision in partial.observation_revisions
        }
        pointers = await db.get_current_source_observation_revisions(unit_id)
        assert pointers[carried.observation_id].id == carried.id
        assert "obs-stored-title" not in pointers
    finally:
        await db.close()


def test_a_teams_window_keeps_its_title_as_it_grows_and_renamed_source_framing_changes_revision():
    first = teams([FIRST_MESSAGE])
    grown = teams([FIRST_MESSAGE, LATER_MESSAGE], prior=first, run_id="run-2")
    renamed = teams([FIRST_MESSAGE], conversation_name="Payroll Core", prior=first, run_id="run-3")

    assert render_unit_title(first.unit_title) == (
        "Teams conversation\nConversation type: group_chat\nConversation: Payroll Dev\nFrom: 2026-09-29T02:39:00+00:00"
    )
    assert grown.unit_title == first.unit_title
    assert renamed.source_unit_revisions[0].id != first.source_unit_revisions[0].id
    assert renamed.deltas[0].requires_extraction
    first_record = json.loads(first.observation_revisions[0].content)
    renamed_record = json.loads(renamed.observation_revisions[0].content)
    assert first_record["content"] == renamed_record["content"] == COMMENT
    assert first_record["conversation_name"] == "Payroll Dev"
    assert renamed_record["conversation_name"] == "Payroll Core"
    assert "Conversation: Payroll Core" in render_unit_title(renamed.unit_title)


