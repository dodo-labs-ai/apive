from __future__ import annotations
from tests.evidence_display_fixture import (
    evidence_displays,
)
import hashlib
import json
import pytest
import pytest_asyncio
from pydantic import ValidationError
from apive.llm.structured import (
    ProjectionFragmentMemoryCandidate,
    ProjectionFragmentMemoryExtractionResponse,
)
from apive.storage.database import Database
from apive.source_projection import (
    DeltaAxis,
    EvidenceCoordinateSpace,
    EvidenceRepresentationProfile,
    ProjectionCoverage,
    RevisionDelta,
    SourceObservation,
    SourceObservationRevision,
    SourceProjection,
    SourceUnit,
    SourceUnitRevision,
)
MARKDOWN_PROFILE = EvidenceRepresentationProfile(
    name="markdown-structural",
    version=1,
    coordinate_space=EvidenceCoordinateSpace.UNICODE_SCALAR,
)
BINARY_PROFILE = EvidenceRepresentationProfile(
    name="binary-artifact",
    version=1,
    coordinate_space=EvidenceCoordinateSpace.WHOLE_ARTIFACT,
)
def _canonical_projection(
    *,
    observation_type: str,
    content: str,
) -> SourceProjection:
    from apive.source_representation import legacy_representation_profile_for_observation_contract

    # These retained JSON fixtures exercise the original Markdown declaration.
    # New provider HTML records are verified through the Jira adapter boundary.
    profile = legacy_representation_profile_for_observation_contract(
        source_type="jira",
        observation_type=observation_type,
    )
    assert profile is not None
    revision = SourceObservationRevision(
        id=f"rev-{observation_type}",
        observation_id=f"obs-{observation_type}",
        semantic_hash=hashlib.sha256(content.encode()).hexdigest(),
        content=content,
        evidence_profile=profile,
    )
    unit = SourceUnit(
        id="unit-canonical",
        source_id="source-jira",
        unit_type="jira_issue",
        provider_key="PAYR-182601",
    )
    unit_revision = SourceUnitRevision(
        id="unit-revision-canonical",
        source_unit_id=unit.id,
        semantic_hash="unit-canonical-hash",
        observation_revision_ids=(revision.id,),
    )
    return SourceProjection(
        run_id="run-canonical",
        source_id="source-jira",
        source_type="jira",
        scope={},
        coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
        observations=(
            SourceObservation(
                id=revision.observation_id,
                source_id="source-jira",
                source_unit_id=unit.id,
                observation_type=observation_type,
                provider_key=f"provider-{observation_type}",
            ),
        ),
        observation_revisions=(revision,),
        source_units=(unit,),
        source_unit_revisions=(unit_revision,),
        relations=(),
        deltas=(
            RevisionDelta(
                source_unit_id=unit.id,
                previous_unit_revision_id=None,
                current_unit_revision_id=unit_revision.id,
                axes=frozenset({DeltaAxis.SEMANTIC}),
                coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
                added_observation_ids=(revision.observation_id,),
            ),
        ),
        checkpoint={},
    )


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "projection-fragments.db"))
    await database.connect()
    await database.upsert_source(
        id="source-1",
        type="github_repo",
        name="Repository",
        config_json="{}",
        access_policy="workspace",
        owner_user_id="owner-1",
    )
    try:
        yield database
    finally:
        await database.close()


def _projection(
    *,
    primary_content: str = "# Release rule\n\nUse approval before release.\n",
    context_profile=MARKDOWN_PROFILE,
    context_content: str = "# Dependency\n\nApproval means two reviewers.\n",
    context_metadata=None,
) -> SourceProjection:
    revisions = (
        SourceObservationRevision(
            id="rev-primary",
            observation_id="obs-primary",
            semantic_hash=hashlib.sha256(primary_content.encode()).hexdigest(),
            content=primary_content,
            evidence_profile=MARKDOWN_PROFILE,
        ),
        SourceObservationRevision(
            id="rev-context",
            observation_id="obs-context",
            semantic_hash=hashlib.sha256(context_content.encode()).hexdigest(),
            content=context_content,
            metadata=context_metadata or {},
            evidence_profile=context_profile,
        ),
    )
    unit = SourceUnit(
        id="unit-1",
        source_id="source-1",
        unit_type="document",
        provider_key="doc-1",
    )
    unit_revision = SourceUnitRevision(
        id="unit-revision-1",
        source_unit_id=unit.id,
        semantic_hash="unit-hash",
        observation_revision_ids=tuple(item.id for item in revisions),
    )
    return SourceProjection(
        run_id="run-1",
        source_id="source-1",
        source_type="github_repo",
        scope={},
        coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
        observations=(
            SourceObservation(
                id="obs-primary",
                source_id="source-1",
                source_unit_id=unit.id,
                observation_type="document_body",
                provider_key="body",
            ),
            SourceObservation(
                id="obs-context",
                source_id="source-1",
                source_unit_id=unit.id,
                observation_type="document_context",
                provider_key="context",
            ),
        ),
        observation_revisions=revisions,
        source_units=(unit,),
        source_unit_revisions=(unit_revision,),
        relations=(),
        deltas=(
            RevisionDelta(
                source_unit_id=unit.id,
                previous_unit_revision_id=None,
                current_unit_revision_id=unit_revision.id,
                axes=frozenset({DeltaAxis.SEMANTIC}),
                coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
                added_observation_ids=("obs-primary", "obs-context"),
            ),
        ),
        checkpoint={},
    )


def test_v9_candidate_rejects_legacy_authority() -> None:
    with pytest.raises(ValidationError):
        ProjectionFragmentMemoryCandidate.model_validate(
            {
                "content": "Approval is required.",
                "memory_type": "fact",
                "primary_ref": "f000001",
                "required_refs": [],
                "evidence_quote": "Approval is required.",
             "evidence_displays": evidence_displays("f000001", [])}
        )


def test_v9_response_accepts_redundant_selectors_for_admission_normalization() -> None:
    payload = {
        "memories": [
            {
                "content": "Approval is required.",
                "memory_type": "fact",
                "primary_ref": "p000001",
                "required_refs": [
                    "r000003",
                    "p000001",
                    "p000002",
                    "r000003",
                    "p000002",
                ],
             "evidence_displays": evidence_displays("p000001", [
                    "r000003",
                    "p000001",
                    "p000002",
                    "r000003",
                    "p000002",
                ])}
        ]
    }

    response = ProjectionFragmentMemoryExtractionResponse.model_validate(payload)

    assert response.memories[0].primary_ref == "p000001"
    assert response.memories[0].required_refs == payload["memories"][0]["required_refs"]
    reconstructed = ProjectionFragmentMemoryExtractionResponse.model_validate_json(
        response.model_dump_json()
    )
    assert reconstructed == response


def test_v9_well_formed_response_remains_byte_stable() -> None:
    payload = {
        "memories": [
            {
                "content": "Approval is required.",
                "memory_type": "fact",
                "entity_refs": [],
                "valid_from": None,
                "valid_until": None,
                "primary_ref": "p000001",
                "required_refs": ["r000002"],
             "evidence_displays": evidence_displays("p000001", ["r000002"])}
        ]
    }

    response = ProjectionFragmentMemoryExtractionResponse.model_validate(payload)

    assert response.model_dump() == payload


@pytest.mark.parametrize("json_text", [False, True])
def test_v9_response_accepts_redundant_stringified_and_json_text_fallback_shapes(
    json_text: bool,
) -> None:
    payload = {"memories": json.dumps([{
        "content": "Approval is required.", "memory_type": "fact", "primary_ref": "p000001",
        "required_refs": ["r000002", "r000002"],
        "evidence_displays": evidence_displays("p000001", ["r000002", "r000002"]),
    }])}

    response = (
        ProjectionFragmentMemoryExtractionResponse.model_validate_json(
            json.dumps(payload)
        )
        if json_text
        else ProjectionFragmentMemoryExtractionResponse.model_validate(payload)
    )

    assert response.memories[0].required_refs == ["r000002", "r000002"]


def test_v9_response_defers_string_selector_membership_to_catalog_admission() -> None:
    response = ProjectionFragmentMemoryExtractionResponse.model_validate(
        {
            "memories": [
                {
                    "content": "Approval is required.",
                    "memory_type": "fact",
                    "primary_ref": "not-a-fragment",
                    "required_refs": ["also-not-a-fragment"],
                 "evidence_displays": evidence_displays("not-a-fragment", ["also-not-a-fragment"])}
            ]
        }
    )

    assert response.memories[0].primary_ref == "not-a-fragment"


def test_v9_schema_defers_primary_role_to_catalog_admission() -> None:
    deferred = ProjectionFragmentMemoryExtractionResponse.model_validate(
        {
            "memories": [
                {
                    "content": "Historical context cannot authorize a new claim.",
                    "memory_type": "fact",
                    "primary_ref": "r000004",
                    "required_refs": [],
                 "evidence_displays": evidence_displays("r000004", [])}
            ]
        }
    )
    assert deferred.memories[0].primary_ref == "r000004"

    accepted = ProjectionFragmentMemoryExtractionResponse.model_validate(
        {
            "memories": [
                {
                    "content": "Current work authorizes the claim.",
                    "memory_type": "fact",
                    "primary_ref": "p000001",
                    "required_refs": ["p000002", "r000004"],
                 "evidence_displays": evidence_displays("p000001", ["p000002", "r000004"])}
            ]
        }
    )
    assert accepted.memories[0].primary_ref == "p000001"
    assert accepted.memories[0].required_refs == ["p000002", "r000004"]


