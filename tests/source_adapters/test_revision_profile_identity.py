"""An Observation Revision is its content read under one Evidence Representation Profile.

The shared projector names a revision by its Observation, its content and its
profile. A representation upgrade therefore revises every Observation it
covers once; the reading relation then authorizes nothing that reads the same
and rebinds its Support exactly, with no model call.
"""
from __future__ import annotations
from dataclasses import replace
import pytest
from apive.sources import representation as source_representation
from apive.pipeline.source_projection_adapters import _stable_id
from apive.source_adapters import jira as jira_adapter
from apive.source_adapters.contracts import (
    canonical_record_profile,
)
from apive.sources.artifacts import StoredSourceArtifact
from apive.sources.projection import ProjectionIdentityConflict
from tests.source_structure.test_displayed_framing import (
    _comment,
    _issue,
)
_COMMENT = _comment(["Retain A7 for the payroll run.", "Cutoff is Friday."], "2026-07-02T09:00:00.000+0000")
def _comment_stored_under_v5(monkeypatch, *, record_names_its_schema):
    """The comment as a build declaring ``jira-comment`` 5 stored it.

    A record names the schema it was written under, so that build wrote a
    different record; ``record_names_its_schema=False`` keeps the record
    unchanged, as an upgrade of a representation that does not name itself.
    """
    earlier = jira_adapter.CANONICAL_RECORD_SCHEMAS[("jira-comment", 5)]
    with monkeypatch.context() as stored:
        stored.setitem(
            source_representation._REPRESENTATION_CONTRACTS, ("jira", "comment"),
            canonical_record_profile(earlier.name, earlier.version),
        )
        if record_names_its_schema:
            stored.setattr(jira_adapter, "COMMENT_SCHEMA", earlier)
        return _issue(_COMMENT)


def _named_without_profiles(projection):
    """The projection as a build that named each revision by its Observation and content alone stored it."""
    renamed = {
        revision.id: _stable_id("obsrev", revision.observation_id, revision.semantic_hash)
        for revision in projection.observation_revisions
    }
    return replace(
        projection,
        observation_revisions=tuple(replace(revision, id=renamed[revision.id]) for revision in projection.observation_revisions),
        source_unit_revisions=tuple(
            replace(unit, observation_revision_ids=tuple(sorted(renamed[i] for i in unit.observation_revision_ids)))
            for unit in projection.source_unit_revisions
        ),
        deltas=tuple(
            replace(delta, changed_anchors=tuple(
                replace(anchor, observation_revision_id=renamed[anchor.observation_revision_id])
                for anchor in delta.changed_anchors
            ))
            for delta in projection.deltas
        ),
    )


def _revision(projection, schema_name):
    [revision] = [r for r in projection.observation_revisions if r.evidence_profile.schema_name == schema_name]
    return revision


@pytest.mark.parametrize("corrupt", [
    lambda revision: replace(revision, semantic_hash="0" * 64, content="tampered"),
    lambda revision: replace(revision, evidence_profile=replace(revision.evidence_profile, schema_version=5)),
], ids=["content", "profile"])
def test_a_stored_revision_whose_identity_is_not_its_id_is_never_reused(corrupt) -> None:
    base = _issue(_COMMENT)
    stored = _revision(base, "jira-comment")
    corrupted = replace(base, observation_revisions=tuple(
        corrupt(revision) if revision.id == stored.id else revision for revision in base.observation_revisions
    ))

    with pytest.raises(ProjectionIdentityConflict) as conflict:
        _issue(_COMMENT, prior=corrupted)

    assert conflict.value.row_id == stored.id


_DIAGRAM = StoredSourceArtifact(
    id="artifact-1", provider_key="docs/diagram.png", parent_observation_type="file_content",
    parent_provider_key="content", provider_revision="blob-1", filename="diagram.png",
    media_type="image/png", size_bytes=17, sha256="a" * 64, uri="/store/artifact-1/diagram.png",
    inference_eligible=True,
)
