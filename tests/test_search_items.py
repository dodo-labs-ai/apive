"""Search over both corpora returns items: passages with the Memories whose Evidence they hold, and Memories alone.

The engine is the one the runtime composes: the Memory corpus over the SQLite
adapters, with real Evidence, and the Source Passage corpus over
``SqlitePassageStore``. Two stand-ins fix what a test cannot otherwise order:
the Memory vector collection returns the seeded Memories in the order the
test seeds them, and the passage vector index returns the passages the test
names, best first, whatever has changed in storage since it was written.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from memforge.config import RetrievalConfig
from memforge.evidence_role import EvidenceRole
from memforge.memory.evidence import EvidenceContentProvenance, EvidenceReference, EvidenceUnit
from memforge.models import SHARED_PROJECT_KEY, DocumentRecord, Memory, MemorySource, content_hash
from memforge.retrieval.contracts import MemoryQuery
from memforge.retrieval.hits import PassageHit, SearchHit
from memforge.retrieval.items import ITEM_FUSION_K
from memforge.retrieval.passage_ranking import PassageRanking
from memforge.retrieval.query_embedding import QueryEmbedder
from memforge.retrieval.search import SearchEngine
from memforge.search_assembly import assemble_search_engine
from memforge.source_access_transition import SourceAccessTransitionService
from memforge.source_adapters.notion import CURRENT_OBSERVATION_PROFILES
from memforge.source_projection import (
    AnchorKind,
    ProjectionCoverage,
    SourceAnchor,
    SourceObservation,
    SourceObservationRevision,
    SourceProjection,
    SourceUnit,
    SourceUnitRevision,
    UnitTitle,
)
from memforge.source_structure.source_passages import compile_source_passages, passage_id
from memforge.storage.adapters.context import AccessScope
from memforge.storage.adapters.sqlite import build_sqlite_adapters
from memforge.storage.database import Database
from memforge.storage.filters import MemorySourceFilter, MemoryTimeRange
from tests.search_item_fixture import MemoryCollection, PassageVectors
from tests.source_passage_fixture import NoVectors, page_projection
from tests.embedding_fixture import unconfigured_embedding
from tests.unit_support_fixture import record_unit_support


def _scope(user: str, *, private: bool = False, mode: str = "project-first", project: str | None = None) -> AccessScope:
    return AccessScope(
        user_id=user, include_private=private, allowed_statuses=("active",), active_project=project, scope_mode=mode,
    )


ALICE = _scope("alice")
CAROL = _scope("carol")
QUERY_VECTOR = [1.0, 0.0, 0.0]
# Words no Memory and no passage holds: only the vector channels rank.
VECTOR_ONLY_QUERY = "zebra"

MONTHLY, APPROVERS = passage_id("rev-1", 0), passage_id("rev-1", 1)
COMPILED_MONTHLY, COMPILED_APPROVERS = compile_source_passages(page_projection("run-1", "rev-1").observation_revisions[0])

OPS_RUNBOOK = "# Runbook\n\nThe approvers rota lives in the ops calendar.\n"
OPS = passage_id("rev-ops", 0)

ROW_BODY, REVISED_ROW_BODY = "# Cutoff\n\nPayroll closes on the 25th.\n", "# Cutoff\n\nPayroll closes on the 20th.\n"
ROW_PROPERTIES = (
    '{"properties":[{"name":"Late approvals","type":"rich_text","value":"They move to the next run."}],'
    '"representation":"notion-row-properties:1"}'
)


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "items.db"))
    await database.connect()
    await database.upsert_source(
        "src-1", "notion", "Handbook", "{}", "workspace", "alice",
        created_by_user_id="alice", project_binding={"mode": "fixed", "project_key": "PAYR"},
    )
    await database.record_source_projection(page_projection("run-1", "rev-1"))
    yield database
    await database.close()


@pytest.fixture
def memories() -> MemoryCollection:
    return MemoryCollection()


def _engine(db: Database, memories: MemoryCollection | None, vectors: PassageVectors) -> SearchEngine:
    """The engine over both corpora; without ``memories``, over the passages alone."""
    adapters = build_sqlite_adapters(db, memories or MemoryCollection())
    passages = PassageRanking(adapters.passages, vectors)
    if memories is None:
        embedder = QueryEmbedder(unconfigured_embedding(), adapters.vector, provider=lambda _query: QUERY_VECTOR)
        return SearchEngine(memories=None, passages=passages, embedder=embedder, config=RetrievalConfig())
    return assemble_search_engine(
        relational=adapters.relational,
        keyword=adapters.keyword,
        vector=adapters.vector,
        embedding=unconfigured_embedding(),
        config=RetrievalConfig(),
        embedding_provider=lambda _query: QUERY_VECTOR,
        passages=passages,
    )


async def _memory(db: Database, collection: MemoryCollection, memory_id: str, *, project_key: str = "PAYR") -> None:
    """A workspace Memory of the Handbook, ranked after every Memory seeded before it."""
    now = datetime.now(timezone.utc)
    content = f"Fact {memory_id} about the quarterly ledger."
    await db.insert_memory(Memory(
        id=memory_id, memory_type="fact", content=content, content_hash=content_hash(content),
        visibility="workspace", owner_user_id=None, project_key=project_key,
        created_at=now, updated_at=now, status="active",
    ))
    doc_id = f"doc-{memory_id}"
    await db.upsert_document(DocumentRecord(
        doc_id=doc_id, source="src-1", source_url=f"https://example.test/{doc_id}", title=doc_id,
        space_or_project=project_key, author="alice", last_modified=now, labels=[], version="1",
        content_hash=f"hash-{doc_id}", token_count=1, last_synced=now,
    ))
    await db.restore_memory_source_snapshot(MemorySource(
        memory_id=memory_id, doc_id=doc_id, source_id="src-1", source_type="notion", source_updated_at=now,
    ))
    collection.ids.append(memory_id)


async def _support(
    db: Database,
    memory_id: str,
    *references: tuple[EvidenceRole, SourceAnchor],
    unit: str = "unit-1",
    unit_revision: str = "unitrev-run-1",
) -> None:
    """Record ``memory_id``'s Support by one Evidence Unit of the Handbook's ``unit``."""
    await record_unit_support(db, memory_id=memory_id, unit=EvidenceUnit(
        id=f"eu-{memory_id}-{unit}", source_id="src-1", doc_id=None, doc_revision_id=unit_revision,
        source_type="notion", source_anchor=None, source_lineage_id=unit, project_key="PAYR",
        visibility="workspace", owner_user_id=None, repo_identifier=None, content=memory_id, excerpt=None,
        evidence_provenance=EvidenceContentProvenance.SOURCE_EXCERPT, access_context_hash="workspace",
    ), references=[EvidenceReference(role=role, anchor=anchor) for role, anchor in references])


def _inside(observation_id: str, revision_id: str, passage) -> SourceAnchor:
    """An anchor that starts inside the compiled ``passage`` of ``revision_id``."""
    start = passage.ranges[0][0] + 1
    return SourceAnchor(
        kind=AnchorKind.REVISION_RANGE, observation_id=observation_id, observation_revision_id=revision_id,
        range_start=start, range_end=start + 1,
    )


def _guide(passage) -> SourceAnchor:
    return _inside("obs-unit-1", "rev-1", passage)


def _row_projection(run_id: str, body_revision: str, body: str) -> SourceProjection:
    """A Notion database row of the Handbook: a page body and a properties Observation."""
    observations = tuple(
        SourceObservation(
            id=f"obs-row-{kind}", source_id="src-1", source_unit_id="unit-row", observation_type=kind,
            provider_key=f"row:{kind}", locator={},
        )
        for kind in ("page_body", "properties")
    )
    revisions = tuple(
        SourceObservationRevision(
            id=revision_id, observation_id=f"obs-row-{kind}", semantic_hash=revision_id, content=content,
            observed_at="2026-07-01T00:00:00Z", evidence_profile=CURRENT_OBSERVATION_PROFILES[kind],
        )
        for kind, revision_id, content in (
            ("page_body", body_revision, body), ("properties", "rev-properties", ROW_PROPERTIES),
        )
    )
    return SourceProjection(
        run_id=run_id, source_id="src-1", source_type="notion", scope={},
        coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
        observations=observations, observation_revisions=revisions,
        source_units=(SourceUnit(id="unit-row", source_id="src-1", unit_type="notion_page", provider_key="unit-row"),),
        source_unit_revisions=(SourceUnitRevision(
            id=f"unitrev-{run_id}", source_unit_id="unit-row", semantic_hash=f"unit-{body_revision}",
            observation_revision_ids=tuple(revision.id for revision in revisions),
        ),),
        relations=(), deltas=(), checkpoint={},
        unit_title=UnitTitle("Notion page", (("Title", "Payroll cutoff"),)),
    )


def _shape(hits: Sequence[SearchHit]) -> list[tuple[str, ...]]:
    """Each hit as its kind and identity: a passage with its Memories, best ranked first, or a Memory."""
    return [
        ("passage", hit.passage.id, *(memory.memory_id for memory in hit.memories))
        if isinstance(hit, PassageHit) else ("memory", hit.memory.memory_id)
        for hit in hits
    ]


def _rrf(*ranks: int) -> float:
    return sum(1.0 / (ITEM_FUSION_K + rank) for rank in ranks)


async def test_both_corpora_fuse_into_passage_and_memory_items(db, memories) -> None:
    for memory_id in ("m-1", "m-2", "m-3"):
        await _memory(db, memories, memory_id)
    # m-1's Primary falls in APPROVERS and its Required in MONTHLY; the Primary sets its passage.
    await _support(
        db, "m-1", (EvidenceRole.PRIMARY, _guide(COMPILED_APPROVERS)), (EvidenceRole.REQUIRED, _guide(COMPILED_MONTHLY)),
    )
    await _support(db, "m-3", (EvidenceRole.PRIMARY, _guide(COMPILED_APPROVERS)))
    engine = _engine(db, memories, PassageVectors([MONTHLY, APPROVERS]))

    result = await engine.search("approvers", scope=ALICE)

    hits = result["results"]
    # APPROVERS: Memory rank 1 (m-1), vector rank 2, BM25 rank 1. MONTHLY: vector rank 1. m-2: Memory rank 2.
    assert _shape(hits) == [("passage", APPROVERS, "m-1", "m-3"), ("passage", MONTHLY), ("memory", "m-2")]
    assert [hit.score for hit in hits] == pytest.approx([_rrf(1, 2, 1), _rrf(1), _rrf(2)])
    assert [(c.channel, c.rank) for c in hits[0].contributions] == [
        ("memory", 1), ("passage_vector", 2), ("passage_bm25", 1),
    ]
    assert [(c.channel, c.rank) for c in hits[2].contributions] == [("memory", 2)]
    passage = hits[0].passage
    assert (passage.source_id, passage.title, passage.heading_path, passage.text, passage.document_time) == (
        "src-1", "Notion page\nTitle: Payroll guide", ("Payroll", "Approvals"), "A7 needs two approvers.",
        "2026-07-01T00:00:00Z",
    )
    # A Memory card's relevance_score stays the Memory's own ranking score.
    assert hits[2].memory.relevance_score != hits[2].score
    assert (result["total_candidates"], result["offset"], result["has_more"]) == (3, 0, False)
    assert {"passage_vector", "passage_bm25"} <= set(result["query_analysis"]["strategies_used"])


async def test_passages_alone_are_ranked_and_a_query_without_words_lists_nothing(db) -> None:
    engine = _engine(db, None, PassageVectors([MONTHLY]))

    ranked = await engine.search("approvers payroll", scope=ALICE)
    listed = await engine.search("  ", scope=ALICE, top_k=5, offset=10)

    # MONTHLY: vector rank 1, BM25 rank 2. APPROVERS: BM25 rank 1.
    assert _shape(ranked["results"]) == [("passage", MONTHLY), ("passage", APPROVERS)]
    assert [hit.score for hit in ranked["results"]] == pytest.approx([_rrf(1, 2), _rrf(1)])
    assert (ranked["total_candidates"], ranked["has_more"]) == (2, False)
    assert {key: listed[key] for key in (
        "results", "total_candidates", "total_count", "limit", "offset", "has_more",
    )} == {"results": [], "total_candidates": 0, "total_count": 0, "limit": 5, "offset": 10, "has_more": False}


async def test_a_memory_falls_through_to_its_required_reference_when_its_primary_has_no_passage(
    db, memories,
) -> None:
    row = _row_projection("row-1", "rev-body-1", ROW_BODY)
    await db.record_source_projection(row)
    [body] = compile_source_passages(row.observation_revisions[0])
    [properties] = compile_source_passages(row.observation_revisions[1])
    body_anchor = _inside("obs-row-page_body", "rev-body-1", body)
    properties_anchor = _inside("obs-row-properties", "rev-properties", properties)
    await _memory(db, memories, "m-row")
    await _memory(db, memories, "m-body-only")
    await _support(
        db, "m-row", (EvidenceRole.PRIMARY, body_anchor), (EvidenceRole.REQUIRED, properties_anchor),
        unit="unit-row", unit_revision="unitrev-row-1",
    )
    await _support(
        db, "m-body-only", (EvidenceRole.PRIMARY, body_anchor), unit="unit-row", unit_revision="unitrev-row-1",
    )
    engine = _engine(db, memories, PassageVectors())
    body_passage, properties_passage = passage_id("rev-body-1", 0), passage_id("rev-properties", 0)

    before = await engine.search(VECTOR_ONLY_QUERY, scope=ALICE)
    await db.record_source_projection(_row_projection("row-2", "rev-body-2", REVISED_ROW_BODY))
    after = await engine.search(VECTOR_ONLY_QUERY, scope=ALICE)

    assert _shape(before["results"]) == [("passage", body_passage, "m-row", "m-body-only")]
    # The body's revision was replaced, so the Primary's position maps to no passage.
    assert _shape(after["results"]) == [("passage", properties_passage, "m-row"), ("memory", "m-body-only")]


async def test_a_memory_whose_passage_the_caller_cannot_see_is_an_item_of_its_own(db, memories) -> None:
    # A SHARED Memory is seen in every project; its Evidence lies in a PAYR passage.
    await _memory(db, memories, "m-shared", project_key=SHARED_PROJECT_KEY)
    await _support(db, "m-shared", (EvidenceRole.PRIMARY, _guide(COMPILED_APPROVERS)))
    engine = _engine(db, memories, PassageVectors())

    in_ops = await engine.search(VECTOR_ONLY_QUERY, scope=_scope("alice", mode="project", project="OPS"))
    in_payroll = await engine.search(VECTOR_ONLY_QUERY, scope=_scope("alice", mode="project", project="PAYR"))

    assert _shape(in_ops["results"]) == [("memory", "m-shared")]
    assert _shape(in_payroll["results"]) == [("passage", APPROVERS, "m-shared")]


async def test_a_passage_whose_source_access_changed_drops_out_though_its_vector_still_returns_it(db) -> None:
    vectors = PassageVectors([APPROVERS])
    engine = _engine(db, None, vectors)
    assert _shape((await engine.search(VECTOR_ONLY_QUERY, scope=CAROL))["results"]) == [("passage", APPROVERS)]

    service = SourceAccessTransitionService(db=db, memory_store=NoVectors())
    transition = await service.start(
        source_id="src-1", actor_user_id="alice", target_policy="private", idempotency_key="private-once",
    )
    await service.run(transition["operation_id"])

    assert vectors.nearest == [APPROVERS]
    assert (await engine.search(VECTOR_ONLY_QUERY, scope=CAROL))["results"] == []
    owner = await engine.search(VECTOR_ONLY_QUERY, scope=_scope("alice", private=True))
    assert _shape(owner["results"]) == [("passage", APPROVERS)]


async def test_project_mode_ranks_only_the_active_projects_passages(db) -> None:
    await db.upsert_source(
        "src-ops", "notion", "Ops", "{}", "workspace", "alice",
        created_by_user_id="alice", project_binding={"mode": "fixed", "project_key": "OPS"},
    )
    await db.record_source_projection(
        page_projection("run-ops", "rev-ops", OPS_RUNBOOK, unit="unit-ops", source_id="src-ops"),
    )
    engine = _engine(db, None, PassageVectors([OPS]))

    async def ranked(scope: AccessScope) -> list[tuple[str, ...]]:
        return _shape((await engine.search("approvers", scope=scope))["results"])

    # OPS: vector rank 1, BM25 rank 2. APPROVERS: BM25 rank 1.
    assert await ranked(ALICE) == [("passage", OPS), ("passage", APPROVERS)]
    assert await ranked(_scope("alice", mode="project", project="PAYR")) == [("passage", APPROVERS)]
    assert await ranked(_scope("alice", mode="project", project="OPS")) == [("passage", OPS)]


async def test_near_duplicate_passages_merge_into_the_later_one_with_both_members_memories(db, memories) -> None:
    await db.record_source_projection(page_projection(
        "run-copy", "rev-copy", unit="unit-copy", observed_at="2026-09-01T00:00:00Z",
    ))
    copy = passage_id("rev-copy", 1)
    await _memory(db, memories, "m-original")
    await _memory(db, memories, "m-copy")
    await _support(db, "m-original", (EvidenceRole.PRIMARY, _guide(COMPILED_APPROVERS)))
    await _support(
        db, "m-copy", (EvidenceRole.PRIMARY, _inside("obs-unit-copy", "rev-copy", COMPILED_APPROVERS)),
        unit="unit-copy", unit_revision="unitrev-run-copy",
    )
    engine = _engine(db, memories, PassageVectors(
        [APPROVERS, copy], embeddings={APPROVERS: [0.0, 1.0, 0.0], copy: [0.0, 0.99, 0.05]},
    ))

    result = await engine.search(VECTOR_ONLY_QUERY, scope=ALICE)

    # APPROVERS ranks first (Memory rank 1, vector rank 1) and keeps its place and score;
    # the copy has the later document time, so the item shows it.
    [hit] = result["results"]
    assert _shape([hit]) == [("passage", copy, "m-original", "m-copy")]
    assert hit.passage.document_time == "2026-09-01T00:00:00Z"
    assert hit.score == pytest.approx(_rrf(1, 1))
    assert result["has_more"] is False


async def test_a_facet_passages_do_not_carry_leaves_only_memory_items(db, memories) -> None:
    await _memory(db, memories, "m-1")
    await _support(db, "m-1", (EvidenceRole.PRIMARY, _guide(COMPILED_APPROVERS)))
    engine = _engine(db, memories, PassageVectors([MONTHLY, APPROVERS]))
    memory_time = MemoryTimeRange(after=datetime(2020, 1, 1, tzinfo=timezone.utc), date_type="memory_updated_at")
    by_repository = MemorySourceFilter(repo_identifiers=("github.example.com/acme/payroll",))

    # The Memory's Source changed now, after its passage's document time.
    since_august = MemoryTimeRange(after=datetime(2026, 8, 1, tzinfo=timezone.utc))

    by_memory_time = await engine.search("approvers", scope=ALICE, time_range=memory_time)
    by_source_time = await engine.search("approvers", scope=ALICE, time_range=since_august)
    by_source = await engine.search("approvers", scope=ALICE, source_filter=MemorySourceFilter(source_ids=("src-1",)))

    assert _shape(by_memory_time["results"]) == [("memory", "m-1")]
    assert _shape(by_source_time["results"]) == [("memory", "m-1")]
    assert _shape(by_source["results"]) == [("passage", APPROVERS, "m-1"), ("passage", MONTHLY)]
    assert (await engine.search("approvers", scope=ALICE, source_filter=by_repository))["results"] == []


async def test_a_memory_type_or_a_status_without_active_ranks_memories_alone(db, memories) -> None:
    await _memory(db, memories, "m-1")
    await _support(db, "m-1", (EvidenceRole.PRIMARY, _guide(COMPILED_APPROVERS)))
    engine = _engine(db, memories, PassageVectors([MONTHLY, APPROVERS]))

    by_type = await engine.search("approvers", scope=ALICE, memory=MemoryQuery(memory_types=("fact",)))
    with_superseded = await engine.search("approvers", scope=replace(ALICE, allowed_statuses=("active", "superseded")))
    superseded_only = await engine.search("approvers", scope=replace(ALICE, allowed_statuses=("superseded",)))

    assert _shape(by_type["results"]) == [("memory", "m-1")]
    assert _shape(with_superseded["results"]) == [("passage", APPROVERS, "m-1"), ("passage", MONTHLY)]
    assert superseded_only["results"] == []
    assert "passage_bm25" not in by_type["query_analysis"]["strategies_used"]


class FailingPassageVectors(PassageVectors):
    """A passage vector index that cannot be read."""

    async def query(
        self, embedding: Sequence[float], scope: AccessScope, limit: int, *, source_filter, time_range
    ) -> list[tuple[str, float]]:
        raise RuntimeError("index unavailable")

    async def get_embeddings(self, passage_ids: Sequence[str]) -> dict[str, list[float]]:
        raise RuntimeError("index unavailable")


async def test_a_passage_channel_that_fails_leaves_the_others_ranking(db, memories, caplog) -> None:
    await _memory(db, memories, "m-1")
    engine = _engine(db, memories, FailingPassageVectors())

    result = await engine.search("approvers", scope=ALICE)

    # m-1 is first in the Memory channel and APPROVERS first in BM25: one rank each.
    assert sorted(_shape(result["results"])) == [("memory", "m-1"), ("passage", APPROVERS)]
    assert {hit.score for hit in result["results"]} == {_rrf(1)}
    assert "Channel passage_vector failed" in caplog.text


async def test_pages_count_items(db, memories) -> None:
    for memory_id in ("m-1", "m-2", "m-3"):
        await _memory(db, memories, memory_id)
    await _support(db, "m-3", (EvidenceRole.PRIMARY, _guide(COMPILED_MONTHLY)))
    engine = _engine(db, memories, PassageVectors([APPROVERS, MONTHLY]))

    pages = [await engine.search("approvers", scope=ALICE, top_k=2, offset=offset) for offset in (0, 2, 4)]

    # APPROVERS: vector 1, BM25 1. MONTHLY: Memory 3 (m-3), vector 2. m-1: Memory 1. m-2: Memory 2.
    assert [_shape(page["results"]) for page in pages] == [
        [("passage", APPROVERS), ("passage", MONTHLY, "m-3")],
        [("memory", "m-1"), ("memory", "m-2")],
        [],
    ]
    assert [(page["offset"], page["limit"], page["has_more"]) for page in pages] == [
        (0, 2, True), (2, 2, False), (4, 2, False),
    ]
    assert {page["total_candidates"] for page in pages} == {4}

