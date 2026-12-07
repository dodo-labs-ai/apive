from __future__ import annotations
from tests.support import store_access
from tests.support.lifecycle_review_fixture import (
    StoredLifecycleReview,
    store_lifecycle_review,
)
import hashlib
from html import escape
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from tests.support.llm_fixture import (
    FixtureBudgetClient,
    NoopMemoryExtractor,
    admission_payload,
)
from tests.support.unit_support_fixture import (
    primary_reference,
    record_unit_support,
)
from tests.support.revision_client_fixture import (
    FixtureRelationDecision,
    FixtureRelationResponse,
    SupportJudgment,
    SupportJudgments,
)
import pytest
import pytest_asyncio
from markdown_it import MarkdownIt
from tests.support.memory_schema_fixture import CandidateAdmissionDecision, CandidateAdmissionResponse
from apive.source_structure.evidence_role import EvidenceRole
from apive.storage.memory_records.evidence import (
    EvidenceContentProvenance,
    EvidencePartKind,
    EvidenceReference,
    EvidenceUnit,
    evidence_part_set_digest,
)
from apive.storage.memory_records.lifecycle_plan import (
    LifecycleMutation,
    LifecycleMutationType,
    ProjectedLifecycleDeferredError,
    LifecycleReview,
    LifecycleReviewStatus,
)
from apive.storage.memory_records.memory_relation import MemoryRelationLabel
from apive.models import ContentItem, DocumentRecord, Memory, NormalizedContent, RawContent, content_hash
from apive.storage.memory_records.extraction import (
    MemoryExtractionResult,
)
from apive.pipeline.source_projection_adapters import (
    project_source_item,
)
from apive.sources.projection import (
    AnchorKind,
    SourceAnchor,
    SourceProjection,
)
from apive.sources.artifacts import StoredSourceArtifact
from apive.storage.memory_records.source_derivation import (
    safe_derivation_error,
)
from apive.storage.database import Database
@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "projected-lifecycle.db"))
    await database.connect()
    await database.upsert_source(
        id="src-1",
        type="confluence",
        name="Engineering",
        config_json="{}",
        access_policy="workspace",
        owner_user_id="owner-1",
    )
    now = datetime(2026, 7, 15, tzinfo=timezone.utc).isoformat()
    await database.db.execute(
        """INSERT INTO documents (
               doc_id, source, source_url, title, space_or_project,
               last_modified, version, content_hash, last_synced
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        ("confluence-123", "src-1", "https://example.test/123", "Page", "ENG", now, "2", "h", now),
    )
    try:
        yield database
    finally:
        await database.close()


async def _set_fixture_source_type(db: Database, source_type: str) -> None:
    await db.upsert_source(
        id="src-1",
        type=source_type,
        name="Engineering",
        config_json="{}",
        access_policy="workspace",
        owner_user_id="owner-1",
    )


def _body_observation(projection):
    """The first provider Observation."""
    return projection.observations[0]


def _body_revision(projection):
    observation_id = _body_observation(projection).id
    return next(revision for revision in projection.observation_revisions if revision.observation_id == observation_id)


def _revisions_by_observation(projection):
    return {revision.observation_id: revision for revision in projection.observation_revisions}


def _projection(
    *,
    run_id: str,
    body: str,
    item_id: str = "confluence-123",
    page_id: str = "123",
    source_id: str = "src-1",
    prior=None,
    prior_observations=None,
):
    item = ContentItem(
        item_id=item_id,
        title="Page",
        source_url="https://example.test/123",
        last_modified=datetime(2026, 7, 15, tzinfo=timezone.utc),
        version="2",
        extra={"page_id": page_id, "space_key": "ENG"},
    )
    raw = RawContent(item=item, body=MarkdownIt("commonmark").render(body).encode(), content_type="text/html")
    # As the Confluence Gene reports it: the page version time is the body's source time.
    normalized = NormalizedContent(
        item=item,
        markdown_body=body,
        source_semantics={"source_updated_at": item.last_modified.isoformat()},
    )
    return project_source_item(
        source_id=source_id,
        source_type="confluence",
        run_id=run_id,
        item=item,
        raw=raw,
        normalized=normalized,
        prior_unit_revision=prior,
        prior_observation_revisions=prior_observations,
    )


def _teams_projection(*, run_id: str, message_content: str) -> SourceProjection:
    item = ContentItem(
        item_id="teams-window-1",
        title="Group: PCC Agent Dev -- Jul 30, 10:00-10:00",
        source_url="https://teams.example.test/message/1",
        last_modified=datetime(2026, 7, 30, 10, tzinfo=timezone.utc),
        version="1",
        extra={
            "conversation_id": "19:conversation@thread.v2",
            "window_id": "teams-window-1",
        },
    )
    raw_payload = {
        "conversation_id": "19:conversation@thread.v2",
        "window_id": "teams-window-1",
        "messages": [
            {
                "id": "message-1",
                "content": message_content,
                "time": "2026-07-30T10:00:00+00:00",
            }
        ],
    }
    rendered_document = (
        f"# {item.title}\n\n"
        "**Group Chat**: PCC Agent Dev\n"
        "**Messages**: 1\n\n---\n\n"
        "**Alex** (2026-07-30T10:00):\n"
        f"{message_content}\n"
    )
    return project_source_item(
        source_id="src-teams",
        source_type="teams",
        run_id=run_id,
        item=item,
        raw=RawContent(
            item=item,
            body=json.dumps(raw_payload).encode(),
            content_type="application/json",
        ),
        normalized=NormalizedContent(item=item, markdown_body=rendered_document),
    )


def _projection_with_artifact(
    *,
    run_id: str,
    payload: bytes,
    provider_revision: str,
    inference_eligible: bool,
    body: str = "# Page",
    prior=None,
    prior_observations=None,
) -> SourceProjection:
    item = ContentItem(
        item_id="confluence-123",
        title="Page",
        source_url="https://example.test/123",
        last_modified=datetime(2026, 7, 15, tzinfo=timezone.utc),
        version=provider_revision,
        extra={"page_id": "123", "space_key": "ENG"},
    )
    return project_source_item(
        source_id="src-1",
        source_type="confluence",
        run_id=run_id,
        item=item,
        raw=RawContent(
            item=item,
            # This provider returns storage XHTML, not the normalized fixture text.
            body=MarkdownIt("commonmark").render(body).encode(),
            content_type="text/html",
        ),
        normalized=NormalizedContent(item=item, markdown_body=body),
        artifacts=(
            StoredSourceArtifact(
                id="artifact-diagram",
                provider_key="attachment-1",
                parent_observation_type="page_body",
                parent_provider_key="123:body",
                provider_revision=provider_revision,
                filename="diagram.png",
                media_type="image/png",
                size_bytes=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
                uri=f"artifact://diagram-{provider_revision}.png",
                inference_eligible=inference_eligible,
                inference_ineligible_reason=(None if inference_eligible else "invalid_image_structure"),
            ),
        ),
        prior_unit_revision=prior,
        prior_observation_revisions=prior_observations,
    )


def _fixture_jira_rendered_text(text: str) -> str | None:
    if not text:
        return None
    return "<p>" + escape(text, quote=False).replace("\n", "<br/>") + "</p>"


def _jira_projection(
    *,
    run_id: str,
    description: str,
    comment_body: str = "Decision: retain A7",
    comment_id: str = "502",
    comments_truncated: bool = False,
    source_id: str = "src-1",
    item_id: str = "confluence-123",
    issue_key: str = "PAY-12",
    issue_id: str = "10012",
    prior=None,
    prior_observations=None,
):
    item = ContentItem(
        item_id=item_id,
        title=issue_key,
        source_url=f"https://jira.example.test/browse/{issue_key}",
        last_modified=datetime(2026, 7, 15, tzinfo=timezone.utc),
        version="2",
        extra={"issue_key": issue_key, "issue_id": issue_id},
    )
    payload = {
        "id": issue_id,
        "key": issue_key,
        "fields": {
            "summary": "Payroll",
            "description": description,
            "status": None,
            "priority": None,
            "assignee": None,
            "labels": [],
            "resolution": None,
            "updated": "2026-07-15T10:00:00Z",
        },
        "renderedFields": {"description": _fixture_jira_rendered_text(description)},
        "_comments": [{"id": comment_id, "body": comment_body,
                       "renderedBody": _fixture_jira_rendered_text(comment_body)}],
        "_comments_included": True,
        "_comments_total": 2 if comments_truncated else 1,
        "changelog": {"startAt": 0, "histories": [], "total": 0},
    }
    if comments_truncated:
        payload["_comments_truncated"] = {"returned": 1, "total": 2}
    return project_source_item(
        source_id=source_id,
        source_type="jira",
        run_id=run_id,
        item=item,
        raw=RawContent(
            item=item,
            body=json.dumps(payload).encode(),
            content_type="application/json",
        ),
        normalized=NormalizedContent(item=item, markdown_body="PAY-12"),
        prior_unit_revision=prior,
        prior_observation_revisions=prior_observations,
    )


def _audit_response(
    *decisions: SupportJudgment,
) -> SupportJudgments:
    return SupportJudgments(decisions=list(decisions))


def _uniform_relation_response(
    prompt: str,
    *,
    classification: str,
    reason: str,
) -> FixtureRelationResponse:
    groups_json = prompt.split("<memory_pair_groups>\n", 1)[1].split(
        "\n</memory_pair_groups>",
        1,
    )[0]
    groups = json.loads(groups_json)
    pair_indices = [
        item["pair_index"]
        for group in groups
        for item in group["candidates"]
    ]
    return FixtureRelationResponse(
        decisions=[
            FixtureRelationDecision(
                pair_index=pair_index,
                classification=classification,
                direction="symmetric",
                same_subject_and_scope=classification == "contradicts",
                incompatible_assertions=("current assertions are incompatible" if classification == "contradicts" else ""),
                reason=reason,
            )
            for pair_index in pair_indices
        ]
    )


class _CapturingRuntimeSink:
    def __init__(self) -> None:
        self.published = []

    def publish(self, events) -> None:
        self.published.append(events)


class _AdmissionClient(FixtureBudgetClient):
    """Answers every admission request with the scenario's decisions for its Candidates."""

    def __init__(self, *decisions: CandidateAdmissionDecision) -> None:
        by_id = {decision.candidate_id: decision for decision in decisions}
        super().__init__(respond=lambda prompt: CandidateAdmissionResponse(decisions=[
            by_id[candidate["id"]] for candidate in admission_payload(prompt)["candidates"] if candidate["id"] in by_id
        ]))

    async def admit_candidates(self, prompt: str, *, model=None, images=()):
        return await self.call(prompt, model=model)

    def input_policy_identity_for(self, model=None):
        return f"fixture-admission:{self.input_tokens}:{self.output_tokens}:{model}"


async def _seed_incumbent_support(
    db: Database,
    *,
    projection,
    memory_id: str = "mem-old",
    memory_content: str = "A7 is removed.",
    observation_index: int = 0,
    source_type: str = "confluence",
    access_context_hash: str = "workspace-eng",
) -> Memory:
    incumbent = Memory(
        id=memory_id,
        memory_type="decision",
        content=memory_content,
        content_hash=content_hash(memory_content),
    )
    await db.insert_memory(incumbent)
    await db.add_memory_source(
        incumbent.id,
        "confluence-123",
        source_type,
        memory_content,
        source_updated_at=None,
    )
    observation = projection.observations[observation_index]
    revisions_by_observation = {item.observation_id: item for item in projection.observation_revisions}
    revision = revisions_by_observation[observation.id]
    unit = EvidenceUnit(
        id=f"eu-{memory_id}",
        source_id="src-1",
        doc_id="confluence-123",
        doc_revision_id=projection.source_unit_revisions[0].id,
        source_type=source_type,
        source_anchor=observation.id,
        source_lineage_id=projection.source_units[0].id,
        project_key="ENG",
        visibility="workspace",
        owner_user_id=None,
        repo_identifier=None,
        content=revision.content,
        excerpt=memory_content,
        evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT,
        access_context_hash=access_context_hash,
    )
    await record_unit_support(
        db,
        memory_id=incumbent.id,
        unit=unit,
        references=(
            primary_reference(
                SourceAnchor(
                    kind=AnchorKind.WHOLE_OBSERVATION,
                    observation_id=observation.id,
                    observation_revision_id=revision.id,
                )
            ),
        ),
    )
    return incumbent


async def _seed_exact_incumbent_support(
    db: Database,
    *,
    projection: SourceProjection,
    memory_id: str,
    memory_content: str,
    access_context_hash: str = "workspace-eng",
) -> Memory:
    incumbent = Memory(
        id=memory_id,
        memory_type="decision",
        content=memory_content,
        content_hash=content_hash(memory_content),
    )
    await db.insert_memory(incumbent)
    await db.add_memory_source(
        incumbent.id,
        "confluence-123",
        "confluence",
        memory_content,
        source_updated_at=None,
    )
    observation = _body_observation(projection)
    revision = _body_revision(projection)
    start = revision.content.index(memory_content)
    unit = EvidenceUnit(
        id=f"eu-{memory_id}",
        source_id="src-1",
        doc_id="confluence-123",
        doc_revision_id=projection.source_unit_revisions[0].id,
        source_type="confluence",
        source_anchor=observation.id,
        source_lineage_id=projection.source_units[0].id,
        project_key="ENG",
        visibility="workspace",
        owner_user_id=None,
        repo_identifier=None,
        content=memory_content,
        excerpt=memory_content,
        evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT,
        access_context_hash=access_context_hash,
    )
    await record_unit_support(
        db,
        memory_id=incumbent.id,
        unit=unit,
        references=(
            primary_reference(
                SourceAnchor(
                    kind=AnchorKind.REVISION_RANGE,
                    observation_id=observation.id,
                    observation_revision_id=revision.id,
                    range_start=start,
                    range_end=start + len(memory_content),
                )
            ),
        ),
    )
    return incumbent


async def _add_independent_support_alternative(
    db: Database,
    *,
    incumbent: Memory,
    projection: SourceProjection,
    doc_id: str,
    access_context_hash: str,
) -> str:
    await db.record_source_projection(projection)
    now = datetime(2026, 7, 15, tzinfo=timezone.utc)
    await db.upsert_document(
        DocumentRecord(
            doc_id=doc_id,
            source="src-1",
            source_url=f"https://example.test/{doc_id}",
            title="Independent Page",
            space_or_project="ENG",
            author=None,
            last_modified=now,
            labels=[],
            version="1",
            content_hash=f"{doc_id}-hash",
            token_count=10,
            last_synced=now,
        )
    )
    await db.add_memory_source(
        incumbent.id,
        doc_id,
        "confluence",
        incumbent.content,
        source_updated_at=now,
    )
    observation = _body_observation(projection)
    revision = _body_revision(projection)
    unit_id = f"eu-{incumbent.id}-{doc_id}"
    await record_unit_support(
        db,
        memory_id=incumbent.id,
        unit=EvidenceUnit(
            id=unit_id,
            source_id="src-1",
            doc_id=doc_id,
            doc_revision_id=projection.source_unit_revisions[0].id,
            source_type="confluence",
            source_anchor=observation.id,
            source_lineage_id=projection.source_units[0].id,
            project_key="ENG",
            visibility="workspace",
            owner_user_id=None,
            repo_identifier=None,
            content=revision.content,
            excerpt=incumbent.content,
            evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT,
            access_context_hash=access_context_hash,
        ),
        references=(
            primary_reference(
                SourceAnchor(
                    kind=AnchorKind.WHOLE_OBSERVATION,
                    observation_id=observation.id,
                    observation_revision_id=revision.id,
                )
            ),
        ),
    )
    return unit_id


@dataclass(frozen=True, slots=True)
class _V2StaleCrossUnitScenario:
    access_context_hash: str
    first: SourceProjection
    incumbent: Memory
    alternative: SourceProjection
    alternative_unit_id: str
    alternative_current: SourceProjection


async def _add_same_unit_support_alternative(
    db: Database,
    *,
    incumbent: Memory,
    projection: SourceProjection,
    access_context_hash: str,
) -> str:
    observation = _body_observation(projection)
    revision = _body_revision(projection)
    excerpt = "A7 is removed."
    start = revision.content.index(excerpt)
    unit_id = f"eu-{incumbent.id}-same-unit-alternative"
    await record_unit_support(
        db,
        memory_id=incumbent.id,
        unit=EvidenceUnit(
            id=unit_id,
            source_id="src-1",
            doc_id="confluence-123",
            doc_revision_id=projection.source_unit_revisions[0].id,
            source_type="confluence",
            source_anchor=observation.id,
            source_lineage_id=projection.source_units[0].id,
            project_key="ENG",
            visibility="workspace",
            owner_user_id=None,
            repo_identifier=None,
            content=excerpt,
            excerpt=excerpt,
            evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT,
            access_context_hash=access_context_hash,
        ),
        references=(
            primary_reference(
                SourceAnchor(
                    kind=AnchorKind.REVISION_RANGE,
                    observation_id=observation.id,
                    observation_revision_id=revision.id,
                    range_start=start,
                    range_end=start + len(excerpt),
                )
            ),
        ),
    )
    return unit_id


class _OversizedGroupExtractor(NoopMemoryExtractor):
    """An extraction route on which any request that reads the oversized group does not fit."""

    OVERSIZED = "This rule is far larger than the route allows."
    structured_llm_client = SimpleNamespace(
        **{
            **vars(NoopMemoryExtractor.structured_llm_client),
            "request_fits": lambda prompt, **kwargs: _OversizedGroupExtractor.OVERSIZED not in prompt,
        }
    )


def test_source_derivation_diagnostics_reject_content_and_bound_field_count() -> None:
    error_type, error_code, fields = safe_derivation_error(
        MemoryExtractionResult(
            error_type="structured_llm_error",
            metadata={
                "safe_error_code": "secret response content",
                "safe_validation_fields": [
                    {
                        "location": f"memories.{index}.memory_type",
                        "type": "literal_error",
                    }
                    for index in range(40)
                ],
            },
        )
    )

    assert error_type == "structured_llm_error"
    assert error_code is None
    assert len(fields) == 32
    assert fields[0] == (
        "memories.0.memory_type",
        "literal_error",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("destructive", [False, True])
async def test_stale_cross_unit_support_allows_a_support_preserving_plan_but_defers_a_destructive_one(
    db: Database, destructive: bool,
) -> None:
    first = _projection(run_id="projection-review-unit-1", body="A7 is removed.")
    await db.record_source_projection(first)
    incumbent = await _seed_incumbent_support(db, projection=first)
    old_support = await db.get_active_memory_support_unit_ids(incumbent.id)
    changed = _projection(
        run_id="projection-review-unit-2",
        body="A7 is retained.",
        prior=first.source_unit_revisions[0],
        prior_observations={revision.observation_id: revision for revision in first.observation_revisions},
    )
    await db.record_source_projection(changed)
    other = _projection(
        run_id="projection-review-other-unit",
        body="An unrelated page changes.",
        item_id="confluence-456",
        page_id="456",
    )
    await db.record_source_projection(other)
    plan = SimpleNamespace(
        mutations=(),
        coverage_proof=SimpleNamespace(mandatory_incumbent_ids=(incumbent.id,), incumbent_decisions=()),
        scope=SimpleNamespace(
            source_id="src-1",
            source_unit_id=other.source_units[0].id,
        ),
    )

    if destructive:
        plan.mutations += (
            LifecycleMutation(
                mutation_type=LifecycleMutationType.REMOVE_SUPPORT,
                memory_id=incumbent.id,
                source_id="src-1",
                evidence_unit_ids=tuple(old_support),
            ),
        )
        with pytest.raises(ProjectedLifecycleDeferredError) as raised:
            await db._validate_projected_support_invariant_unlocked(plan)
        assert raised.value.blocking_source_unit_ids == (first.source_units[0].id,)
    else:
        await db._validate_projected_support_invariant_unlocked(plan)


@pytest.mark.asyncio
async def test_review_does_not_exempt_mismatched_observation_revision_lineage(
    db: Database,
) -> None:
    first = _projection(run_id="projection-review-lineage-1", body="A7 is removed.")
    await db.record_source_projection(first)
    incumbent = await _seed_incumbent_support(db, projection=first)
    support = await db.get_active_memory_support_unit_ids(incumbent.id)
    other = _projection(
        run_id="projection-review-lineage-other",
        body="An unrelated page changes.",
        item_id="confluence-456",
        page_id="456",
    )
    await db.record_source_projection(other)
    await db.db.execute(
        """UPDATE evidence_references SET observation_revision_id = ?
            WHERE evidence_unit_id = ? AND role = 'primary'""",
        (_body_revision(other).id, support[0]),
    )
    await db.db.commit()
    await store_lifecycle_review(
        db,
        StoredLifecycleReview(
            plan_payload={
                "scope": {
                    "id": "scope-review-lineage",
                    "source_id": "src-1",
                    "source_unit_id": first.source_units[0].id,
                    "target_unit_revision_id": first.source_unit_revisions[0].id,
                },
            },
            review=LifecycleReview(
                id="review-lineage",
                lifecycle_plan_id="plan-review-lineage",
                incumbent_memory_id=incumbent.id,
                status=LifecycleReviewStatus.PENDING,
                staged_evidence={
                    "proposed_mutations": [
                        {
                            "mutation_type": "remove_support",
                            "memory_id": incumbent.id,
                            "source_id": "src-1",
                            "evidence_unit_ids": list(support),
                        }
                    ]
                },
                reason="the source disputes this claim",
            ),
        ),
    )
    plan = SimpleNamespace(
        mutations=(),
        coverage_proof=SimpleNamespace(mandatory_incumbent_ids=(incumbent.id,), incumbent_decisions=()),
        scope=SimpleNamespace(
            source_id="src-1",
            source_unit_id=first.source_units[0].id,
        ),
    )

    with pytest.raises(ValueError, match="stale or incomplete Unit support"):
        await db._validate_projected_support_invariant_unlocked(plan)


@pytest.mark.parametrize(
    ("broken_hop", "table", "id_column"),
    (
        ("evidence_reference", "evidence_references", "reference_id"),
        ("evidence_unit", "evidence_units", "evidence_unit_id"),
        ("observation", "source_observations", "observation_id"),
        (
            "observation_revision",
            "source_observation_revisions",
            "observation_revision_id",
        ),
        ("source_unit", "source_units", "source_unit_id"),
    ),
)
@pytest.mark.asyncio
async def test_projected_support_invariant_cannot_hide_a_missing_lineage_hop(
    db: Database,
    broken_hop: str,
    table: str,
    id_column: str,
) -> None:
    projection = _projection(
        run_id=f"projection-missing-{broken_hop}",
        body="A7 is removed.",
    )
    await db.record_source_projection(projection)
    incumbent = await _seed_incumbent_support(db, projection=projection)
    [unit_id] = await db.get_active_memory_support_unit_ids(incumbent.id)
    async with db.db.execute(
        """SELECT er.id, er.evidence_unit_id, er.observation_id,
                  er.observation_revision_id, so.source_unit_id
             FROM evidence_references er
             JOIN source_observations so ON so.id = er.observation_id
            WHERE er.evidence_unit_id = ? AND er.role = 'primary'""",
        (unit_id,),
    ) as cursor:
        lineage = await cursor.fetchone()
    assert lineage is not None
    ids = {
        "reference_id": lineage["id"],
        "evidence_unit_id": lineage["evidence_unit_id"],
        "observation_id": lineage["observation_id"],
        "observation_revision_id": lineage["observation_revision_id"],
        "source_unit_id": lineage["source_unit_id"],
    }
    await db.db.commit()
    await db.db.execute("PRAGMA foreign_keys = OFF")
    await db.db.execute(f"DELETE FROM {table} WHERE id = ?", (ids[id_column],))
    await db.db.commit()
    plan = SimpleNamespace(
        mutations=(),
        coverage_proof=SimpleNamespace(mandatory_incumbent_ids=(incumbent.id,), incumbent_decisions=()),
        scope=SimpleNamespace(
            source_id="src-1",
            source_unit_id=projection.source_units[0].id,
        ),
    )

    with pytest.raises(ValueError, match="stale or incomplete Unit support"):
        await db._validate_projected_support_invariant_unlocked(plan)


@pytest.mark.asyncio
async def test_projected_support_invariant_accepts_other_valid_same_source_unit(
    db: Database,
) -> None:
    first = _projection(run_id="projection-multi-unit-1", body="A7 is removed.")
    await db.record_source_projection(first)
    incumbent = await _seed_incumbent_support(db, projection=first)
    other_item = ContentItem(
        item_id="confluence-456",
        title="Independent Page",
        source_url="https://example.test/456",
        last_modified=datetime(2026, 7, 15, tzinfo=timezone.utc),
        version="1",
        extra={"page_id": "456", "space_key": "ENG"},
    )
    other_body = "Independent note: A7 is removed."
    other = project_source_item(
        source_id="src-1",
        source_type="confluence",
        run_id="projection-multi-unit-2",
        item=other_item,
        raw=RawContent(
            item=other_item,
            body=MarkdownIt("commonmark").render(other_body).encode(),
            content_type="text/html",
        ),
        normalized=NormalizedContent(
            item=other_item,
            markdown_body=other_body,
        ),
    )
    await db.record_source_projection(other)
    now = datetime(2026, 7, 15, tzinfo=timezone.utc)
    await db.upsert_document(
        DocumentRecord(
            doc_id="confluence-456",
            source="src-1",
            source_url="https://example.test/456",
            title="Independent Page",
            space_or_project="ENG",
            author=None,
            last_modified=now,
            labels=[],
            version="1",
            content_hash="independent-page-hash",
            token_count=10,
            last_synced=now,
        )
    )
    await db.add_memory_source(
        incumbent.id,
        "confluence-456",
        "confluence",
        "A7 is removed.",
        source_updated_at=now,
    )
    other_observation = _body_observation(other)
    other_revision = _body_revision(other)
    other_unit = EvidenceUnit(
        id="eu-multi-unit-other",
        source_id="src-1",
        doc_id="confluence-456",
        doc_revision_id=other.source_unit_revisions[0].id,
        source_type="confluence",
        source_anchor=other_observation.id,
        source_lineage_id=other.source_units[0].id,
        project_key="ENG",
        visibility="workspace",
        owner_user_id=None,
        repo_identifier=None,
        content=other_revision.content,
        excerpt="A7 is removed.",
        evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT,
        access_context_hash="workspace-eng",
    )
    await record_unit_support(
        db,
        memory_id=incumbent.id,
        unit=other_unit,
        references=(
            primary_reference(
                SourceAnchor(
                    kind=AnchorKind.WHOLE_OBSERVATION,
                    observation_id=other_observation.id,
                    observation_revision_id=other_revision.id,
                )
            ),
        ),
    )
    plan = SimpleNamespace(
        mutations=(),
        coverage_proof=SimpleNamespace(mandatory_incumbent_ids=(incumbent.id,), incumbent_decisions=()),
        scope=SimpleNamespace(
            source_id="src-1",
            source_unit_id=first.source_units[0].id,
        ),
    )
    support_rows = await db.db.execute_fetchall(
        """SELECT eu.source_id AS evidence_source_id,
                  so.source_id AS observation_source_id,
                  su.source_id AS unit_source_id,
                  eu.source_lineage_id, so.source_unit_id,
                  er.observation_revision_id, so.current_revision_id
             FROM memory_unit_support_assertions msa
             JOIN evidence_units eu ON eu.id = msa.evidence_unit_id
             JOIN evidence_references er
               ON er.evidence_unit_id = eu.id AND er.role IN ('primary', 'required')
             JOIN source_observations so ON so.id = er.observation_id
             JOIN source_units su ON su.id = so.source_unit_id
            WHERE msa.memory_id = ? AND msa.source_id = ? AND msa.active = 1
            ORDER BY so.source_unit_id""",
        (incumbent.id, "src-1"),
    )
    assert {
        (
            row["evidence_source_id"],
            row["observation_source_id"],
            row["unit_source_id"],
            row["source_lineage_id"],
            row["source_unit_id"],
            row["observation_revision_id"],
            row["current_revision_id"],
        )
        for row in support_rows
    } == {
        (
            "src-1",
            "src-1",
            "src-1",
            first.source_units[0].id,
            first.source_units[0].id,
            _body_revision(first).id,
            _body_revision(first).id,
        ),
        (
            "src-1",
            "src-1",
            "src-1",
            other.source_units[0].id,
            other.source_units[0].id,
            _body_revision(other).id,
            _body_revision(other).id,
        ),
    }

    await db._validate_projected_support_invariant_unlocked(plan)


async def _seed_jira_required_incumbent(
    db: Database,
    first: SourceProjection,
    *,
    primary_excerpt: str | None = "Decision: retain A7",
    primary_provenance: EvidenceContentProvenance | None = None,
    source_type: str = "jira",
    access_context_hash: str = "workspace-eng",
    required_excerpts: tuple[str, ...] = (),
) -> Memory:
    incumbent = Memory(
        id="mem-jira-required",
        memory_type="decision",
        content="A7 is retained for regular payroll.",
        content_hash=content_hash("A7 is retained for regular payroll."),
        project_key="ENG",
    )
    await db.insert_memory(incumbent)
    await db.add_memory_source(
        incumbent.id,
        "confluence-123",
        source_type,
        "Decision: retain A7",
        source_updated_at=None,
    )
    primary = first.observations[1]
    required = first.observations[0]
    revisions = {item.observation_id: item for item in first.observation_revisions}
    unit = EvidenceUnit(
        id="eu-jira-required",
        source_id="src-1",
        doc_id="confluence-123",
        doc_revision_id=first.source_unit_revisions[0].id,
        source_type=source_type,
        source_anchor=primary.id,
        source_lineage_id=first.source_units[0].id,
        project_key="ENG",
        visibility="workspace",
        owner_user_id=None,
        repo_identifier=None,
        content=revisions[primary.id].content,
        excerpt=primary_excerpt,
        evidence_provenance=(
            primary_provenance
            or (
                EvidenceContentProvenance.SOURCE_EXCERPT
                if primary_excerpt
                else EvidenceContentProvenance.NO_EXCERPT
            )
        ),
        access_context_hash=access_context_hash,
    )
    required_references = (
        tuple(
            EvidenceReference(
                role=EvidenceRole.REQUIRED,
                anchor=SourceAnchor(
                    kind=AnchorKind.REVISION_RANGE,
                    observation_id=required.id,
                    observation_revision_id=revisions[required.id].id,
                    range_start=revisions[required.id].content.index(excerpt),
                    range_end=(
                        revisions[required.id].content.index(excerpt)
                        + len(excerpt)
                    ),
                ),
            )
            for excerpt in required_excerpts
        )
        if required_excerpts
        else (
            EvidenceReference(
                role=EvidenceRole.REQUIRED,
                anchor=SourceAnchor(
                    kind=AnchorKind.WHOLE_OBSERVATION,
                    observation_id=required.id,
                    observation_revision_id=revisions[required.id].id,
                ),
            ),
        )
    )
    await record_unit_support(
        db,
        memory_id=incumbent.id,
        unit=unit,
        references=(
            primary_reference(
                SourceAnchor(
                    kind=AnchorKind.WHOLE_OBSERVATION,
                    observation_id=primary.id,
                    observation_revision_id=revisions[primary.id].id,
                )
            ),
            *required_references,
        ),
    )
    return incumbent


async def _apply_later_plan_on_current_revision(db: Database, projection, *, decided_memory_id: str) -> None:
    """Record a Review-shaped Plan that decides one incumbent on the Unit's current revision.

    A Review approval or refresh Plan copies the creating Plan's scope, so it
    lands later on the same Unit revision with a decision for its one incumbent.
    """
    revision_id = projection.source_unit_revisions[0].id
    [row] = await db.db.execute_fetchall(
        "SELECT payload_json, applied_at FROM lifecycle_plans"
        " WHERE target_unit_revision_id = ? AND status = 'applied'",
        (revision_id,),
    )
    payload = json.loads(row["payload_json"])
    plan_id = f"lifecycle-review-approval-{decided_memory_id}"
    payload["id"] = plan_id
    payload["scope"]["id"] = f"{payload['scope']['id']}:review:{decided_memory_id}"
    payload["coverage_proof"] = {
        "mandatory_incumbent_ids": [decided_memory_id],
        "incumbent_decisions": [
            {"memory_id": decided_memory_id, "disposition": "keep", "reason": "approved lifecycle review"}
        ],
        "batch_ids": [f"{payload['scope']['id']}:batch:0"],
        "completed_batch_ids": [f"{payload['scope']['id']}:batch:0"],
    }
    payload["mutations"] = []
    payload_json = json.dumps(payload, sort_keys=True)
    applied_at = (datetime.fromisoformat(row["applied_at"]) + timedelta(seconds=1)).isoformat()
    await db.db.execute(
        """INSERT INTO lifecycle_plans (
            id, reconciliation_scope_id, source_id, source_unit_id,
            target_unit_revision_id, status, payload_json, payload_hash,
            created_at, applied_at
        ) VALUES (?, ?, ?, ?, ?, 'applied', ?, ?, ?, ?)""",
        (
            plan_id,
            payload["scope"]["id"],
            payload["scope"]["source_id"],
            payload["scope"]["source_unit_id"],
            revision_id,
            payload_json,
            hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
            applied_at,
            applied_at,
        ),
    )
    await db.db.commit()


@pytest.mark.asyncio
async def test_lifecycle_vector_retry_respects_durable_backoff_and_completion_is_idempotent(
    db: Database,
) -> None:
    await db.db.execute(
        """INSERT INTO source_deletion_vector_outbox (
               id, source_id, memory_id, status, created_at, updated_at
           ) VALUES ('vector-backoff', 'src-1', 'mem-old', 'pending',
                     '2026-07-30T09:00:00+00:00', '2026-07-30T09:00:00+00:00')"""
    )
    await db.db.commit()
    [task] = await db.list_lifecycle_vector_tasks(source_id="src-1")

    retry_at = "2026-07-30T10:01:00+00:00"
    await db.fail_lifecycle_vector_task(
        task.id,
        "temporary vector failure",
        next_attempt_at=retry_at,
    )

    assert (
        await db.list_ready_lifecycle_vector_tasks(
            source_id="src-1",
            max_attempts=5,
            now="2026-07-30T10:00:59+00:00",
        )
        == []
    )
    [ready] = await db.list_ready_lifecycle_vector_tasks(
        source_id="src-1",
        max_attempts=5,
        now=retry_at,
    )
    assert ready.id == task.id

    await db.complete_lifecycle_vector_task(task.id)
    await db.complete_lifecycle_vector_task(task.id)
    assert await db.list_lifecycle_vector_tasks(source_id="src-1") == []


async def _attach_current_evidence_unit(
    db: Database,
    memory: Memory,
    *,
    original_unit_id: str,
    evidence_unit_id: str,
    observed_at: str,
) -> None:
    """Give ``memory`` another current Evidence Unit in its Source Unit, on its own Observation.

    This is what an ``equivalent`` Sparse Relation does when it attaches a
    Candidate's Evidence Unit to an existing Memory.
    """

    [support] = await db.db.execute_fetchall(
        "SELECT * FROM memory_unit_support_assertions WHERE memory_id = ? AND evidence_unit_id = ?",
        (memory.id, original_unit_id),
    )
    [primary] = await db.db.execute_fetchall(
        "SELECT * FROM evidence_references WHERE evidence_unit_id = ? AND role = 'primary'", (original_unit_id,)
    )
    observation_id = f"obs-{evidence_unit_id}"
    revision_id = f"rev-{evidence_unit_id}"
    await db.db.execute(
        """INSERT INTO source_observations (
               id, source_id, source_unit_id, observation_type, provider_key, locator_json,
               current_revision_id, updated_at
           ) SELECT ?, source_id, source_unit_id, observation_type, ?, locator_json, ?, updated_at
               FROM source_observations WHERE id = ?""",
        (observation_id, observation_id, revision_id, primary["observation_id"]),
    )
    await db.db.execute(
        """INSERT INTO source_observation_revisions (
               id, observation_id, semantic_hash, content, metadata_json, observed_at, profile_name,
               profile_version, coordinate_space, representation_schema_name,
               representation_schema_version, created_at
           ) SELECT ?, ?, semantic_hash, content, metadata_json, ?, profile_name, profile_version,
                    coordinate_space, representation_schema_name, representation_schema_version, created_at
               FROM source_observation_revisions WHERE id = ?""",
        (revision_id, observation_id, observed_at, primary["observation_revision_id"]),
    )
    unit_columns = [row["name"] for row in await db.db.execute_fetchall("PRAGMA table_info(evidence_units)")]
    copied = ", ".join("?" if column == "id" else column for column in unit_columns)
    await db.db.execute(
        f"INSERT INTO evidence_units ({', '.join(unit_columns)}) SELECT {copied} FROM evidence_units WHERE id = ?",
        (evidence_unit_id, original_unit_id),
    )
    await db.db.execute(
        """INSERT INTO evidence_references (
               id, evidence_unit_id, role, part_kind, anchor_kind, observation_id, observation_revision_id,
               fragment_id, range_start, range_end, raw_content_sha256, presentation_sha256, excerpt,
               artifact_metadata_json, created_at
           ) SELECT ?, ?, role, part_kind, anchor_kind, ?, ?, fragment_id, range_start, range_end,
                    raw_content_sha256, presentation_sha256, excerpt, artifact_metadata_json, created_at
               FROM evidence_references WHERE id = ?""",
        (f"ref-{evidence_unit_id}", evidence_unit_id, observation_id, revision_id, primary["id"]),
    )
    await db.db.execute(
        """INSERT INTO memory_unit_support_assertions (
               id, memory_id, evidence_unit_id, source_id, access_context_hash, active, created_at
           ) VALUES (?, ?, ?, ?, ?, 1, ?)""",
        (
            f"support-{evidence_unit_id}",
            memory.id,
            evidence_unit_id,
            support["source_id"],
            support["access_context_hash"],
            support["created_at"],
        ),
    )
    part_digest = evidence_part_set_digest((EvidenceReference(
        role=EvidenceRole.PRIMARY, kind=EvidencePartKind(primary["part_kind"]),
        anchor=SourceAnchor(kind=AnchorKind(primary["anchor_kind"]), observation_id=observation_id,
                            observation_revision_id=revision_id, fragment_id=primary["fragment_id"],
                            range_start=primary["range_start"], range_end=primary["range_end"]),
        raw_content_sha256=primary["raw_content_sha256"],
    ),))
    await db.db.execute("UPDATE evidence_units SET part_set_digest = ? WHERE id = ?", (part_digest, evidence_unit_id))
    await db.db.commit()


async def _primary_observed_at(db: Database, evidence_unit_id: str) -> str:
    [row] = await db.db.execute_fetchall(
        """SELECT sor.observed_at FROM evidence_references er
             JOIN source_observation_revisions sor ON sor.id = er.observation_revision_id
            WHERE er.evidence_unit_id = ? AND er.role = 'primary'""",
        (evidence_unit_id,),
    )
    return row["observed_at"]


async def _rerun_relation_work(db: Database) -> None:
    await db.db.execute(
        """UPDATE relation_discovery_work
              SET status = 'pending', attempts = 0, run_generation = run_generation + 1,
                  completed_at = NULL"""
    )
    await db.db.commit()


async def _stored_relations(db: Database) -> list[dict]:
    return [
        dict(row)
        for row in await db.db.execute_fetchall(
            "SELECT memory_low_id, memory_high_id, label, decided_by, low_content_hash, high_content_hash "
            "FROM cross_document_relations"
        )
    ]


async def _insert_review_relation(
    db: Database,
    challenger: Memory,
    candidate: Memory,
    label: MemoryRelationLabel = MemoryRelationLabel.CONTRADICTS,
) -> None:
    by_id = {challenger.id: challenger, candidate.id: candidate}
    evidence_times = {challenger.id: "2026-07-15", candidate.id: "2026-07-01"}
    low_id, high_id = sorted(by_id)
    await db.db.execute(
        """INSERT INTO cross_document_relations (
               memory_low_id, memory_high_id, label, low_content_hash, high_content_hash,
               low_evidence_time, high_evidence_time, decided_by, decided_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, 'review', ?)""",
        (
            low_id,
            high_id,
            label.value,
            by_id[low_id].content_hash,
            by_id[high_id].content_hash,
            evidence_times[low_id],
            evidence_times[high_id],
            "2026-07-20T00:00:00+00:00",
        ),
    )
    await db.db.commit()


@pytest.mark.asyncio
async def test_direct_memory_write_to_a_configured_sources_document_is_rejected(db: Database) -> None:
    memory = Memory(
        id="mem-direct-bypass",
        memory_type="fact",
        content="This bypass has no Source Observation lineage.",
        content_hash=content_hash("This bypass has no Source Observation lineage."),
    )

    with pytest.raises(ValueError, match="projected lifecycle required"):
        await db.insert_memory_with_source_and_relation(
            memory,
            doc_id="confluence-123",
            source_type="confluence",
            excerpt=memory.content,
            entity_ids=None,
            relation_outcome=None,
            source_updated_at=None,
        )

    assert await db.get_memory(memory.id) is None


@pytest.mark.asyncio
async def test_direct_memory_write_to_a_user_memory_document_is_allowed(db: Database) -> None:
    now = datetime(2026, 7, 15, tzinfo=timezone.utc)
    await db.upsert_document(
        DocumentRecord(
            doc_id="user-memory-direct",
            source="user_memory",
            source_url="apive://user-memory/user-memory-direct",
            title="User memory",
            space_or_project="UNSORTED",
            author="owner-1",
            last_modified=now,
            labels=["user_memory"],
            version="1",
            content_hash="user-memory-direct-hash",
            token_count=3,
            last_synced=now,
        )
    )
    memory = Memory(
        id="mem-user-direct",
        memory_type="fact",
        content="The owner wrote this memory directly.",
        content_hash=content_hash("The owner wrote this memory directly."),
    )

    await db.insert_memory_with_source_and_relation(
        memory,
        doc_id="user-memory-direct",
        source_type="user_memory",
        excerpt=memory.content,
        entity_ids=None,
        relation_outcome=None,
        source_updated_at=None,
    )

    assert await db.get_memory(memory.id) is not None


@pytest.mark.asyncio
async def test_direct_terminal_transition_rejects_active_source_support(db: Database) -> None:
    projection = _projection(run_id="projection-before-direct-terminal", body="A7 is removed.")
    await db.record_source_projection(projection)
    incumbent = await _seed_incumbent_support(db, projection=projection)

    with pytest.raises(ValueError, match="active source support"):
        await db.update_memory_status(incumbent.id, "retired", reason="direct bypass")
    with pytest.raises(ValueError, match="active source support"):
        await db.update_memory_status(incumbent.id, "pending_review", reason="direct bypass")
    with pytest.raises(ValueError, match="active source support"):
        await db.update_memory_content(incumbent.id, "A7 was mutated in place.")

    # Rewriting the same content does not invalidate source evidence.
    await db.update_memory_content(incumbent.id, incumbent.content)

    replacement = Memory(
        id="mem-direct-replacement",
        memory_type="decision",
        content="A7 is retained.",
        content_hash=content_hash("A7 is retained."),
    )
    with pytest.raises(ValueError, match="active source support"):
        await store_access.supersede_memory(db,
            incumbent.id,
            replacement,
            replacement_reason="direct bypass",
            replacement_kind="revision",
        )

    stored = await db.get_memory(incumbent.id)
    assert stored is not None and stored.status == "active"
    assert stored.content == incumbent.content
    assert await db.get_memory(replacement.id) is None


@pytest.mark.asyncio
async def test_exact_replay_schema_is_removed(db: Database) -> None:
    async with db.db.execute(
        "SELECT name FROM sqlite_master "
        "WHERE name IN ("
        "'lifecycle_replay_ledgers', 'lifecycle_replay_claims', "
        "'idx_lifecycle_plans_exact_replay', 'idx_lifecycle_replay_claims_memory'"
        ")"
    ) as cursor:
        assert await cursor.fetchall() == []


async def _judged_labels(db: Database) -> dict[str, dict[str, str]]:
    """The labels each challenger's latest relation run recorded, by challenger."""

    rows = await db.db.execute_fetchall("SELECT result_memory_id, audit_json FROM relation_runs ORDER BY started_at, id")
    return {row["result_memory_id"]: json.loads(row["audit_json"])["labels"] for row in rows}


