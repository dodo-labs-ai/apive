from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timezone
import pytest
from tests.memory_schema_fixture import RelationCandidateResponse
from apive.storage.memory_records.cross_source_review import CROSS_SOURCE_CONFLICT_REVIEW_KIND
from apive.models import Memory, MemoryReview, content_hash
from apive.storage.database import Database
from tests.llm_fixture import (
    fixture_budget,
)
from tests.relation_evidence_fixture import (
    primary_evidence_unit_fixture,
    primary_observation_revision_fixture,
)
UPDATED_AT = datetime(2026, 7, 20, 8, 0, tzinfo=timezone.utc)
ACTOR = "operator@example.test"
# rev-updated's candidate mem-d is recorded before its challenger, so an
# ``updates`` label on that pair is ordered by its Evidence times.
EARLIER_OBSERVED_AT = "2026-03-01T10:00:00.000+0000"
def _memory(memory_id: str, content: str, **overrides) -> Memory:
    return replace(
        Memory(
            id=memory_id,
            memory_type="decision",
            content=content,
            content_hash=content_hash(content),
            updated_at=UPDATED_AT,
        ),
        **overrides,
    )


def _review(review_id: str, status: str, challenger: str, incumbent: str) -> MemoryReview:
    return MemoryReview(
        id=review_id,
        kind=CROSS_SOURCE_CONFLICT_REVIEW_KIND,
        status=status,
        incumbent_memory_id=incumbent,
        challenger_memory_id=challenger,
        reviewer="reviewer@example.test",
        expected_incumbent_updated_at=UPDATED_AT.isoformat(),
        expected_challenger_updated_at=UPDATED_AT.isoformat(),
        resolved_at=UPDATED_AT,
    )


class _ReviewStore:
    def __init__(self, db: Database, memories: list[Memory], reviews: list[MemoryReview]) -> None:
        self.db = db
        self.memories = {memory.id: memory for memory in memories}
        self.reviews = reviews
        self.units = {memory.id: (replace(primary_evidence_unit_fixture(memory.id), source_id="src-teams"),) for memory in memories}
        self.observed_at: dict[str, str] = {}

    async def list_memory_reviews(self, status=None, kind=None, limit=100, offset=0):
        matching = [review for review in self.reviews if review.status == status and review.kind == kind]
        return matching[offset : offset + limit]

    async def list_memories_by_ids(self, memory_ids):
        return [self.memories[memory_id] for memory_id in memory_ids if memory_id in self.memories]

    async def get_memory_evidence_units(self, memory_id):
        return self.units.get(memory_id, ())

    async def get_document(self, doc_id):
        return type("Doc", (), {"title": f"Title {doc_id}"})()

    async def get_current_source_observation_revisions(self, source_unit_id):
        memory_id = source_unit_id.removeprefix("unit-")
        revision = primary_observation_revision_fixture(memory_id)
        if memory_id in self.observed_at:
            revision = replace(revision, observed_at=self.observed_at[memory_id])
        return {f"obs-{memory_id}": revision}

    async def get_source(self, source_id):
        return await self.db.get_source(source_id)


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "relation-cases.db"))
    await database.connect()
    await database.upsert_source(
        id="src-teams",
        type="teams",
        name="Teams",
        config_json="{}",
        owner_user_id="owner-1",
        access_policy="workspace",
    )
    yield database
    await database.close()


def _review_store(db: Database) -> _ReviewStore:
    memories = [
        _memory("mem-a", "Payroll runs weekly."),
        _memory("mem-b", "Payroll runs monthly."),
        _memory("mem-c", "The enum is called RETRO."),
        _memory("mem-d", "The enum is called RETRO_CHAIN."),
        _memory("mem-e", "Ticket 12 fixes the rounding bug."),
        _memory("mem-f", "Ticket 12 fixes the export bug."),
        _memory("mem-g", "Private note.", visibility="private", owner_user_id="owner-1"),
        _memory("mem-h", "Changed statement.", updated_at=datetime(2026, 8, 1, tzinfo=timezone.utc)),
    ]
    store = _ReviewStore(
        db,
        memories,
        [
            _review("rev-confirmed", "approved", "mem-a", "mem-b"),
            _review("rev-updated", "approved", "mem-c", "mem-d"),
            _review("rev-dismissed", "rejected", "mem-e", "mem-f"),
            _review("rev-private", "rejected", "mem-g", "mem-a"),
            _review("rev-changed", "approved", "mem-h", "mem-a"),
            _review("rev-pending", "pending", "mem-a", "mem-f"),
        ],
    )
    store.observed_at["mem-d"] = EARLIER_OBSERVED_AT
    return store


UNREADABLE_SOURCE_ID = "src-unreadable"
class _LabelClient:
    """Labels a pair contradicts when its challenger mentions weekly, otherwise none."""

    def request_budget(self, model=None):
        return fixture_budget(input_tokens=100_000, output_tokens=64_000, correction_reserve=0)

    def request_fits(self, prompt, **_kwargs):
        return True

    async def classify_relation_candidates(self, prompt, *, model=None):
        label = "contradicts" if "weekly" in prompt else "none"
        return RelationCandidateResponse(decisions=[{"pair_index": 0, "label": label}])


class _UpdatesClient(_LabelClient):
    """Labels every pair updates."""

    async def classify_relation_candidates(self, prompt, *, model=None):
        return RelationCandidateResponse(decisions=[{"pair_index": 0, "label": "updates"}])


