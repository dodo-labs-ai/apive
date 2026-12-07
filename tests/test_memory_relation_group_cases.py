from __future__ import annotations
import json
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from tests.memory_schema_fixture import RelationCandidateResponse
from apive.models import Memory, content_hash
from apive.storage.database import Database
from tests.llm_fixture import (
    fixture_budget,
)
from tests.relation_evidence_fixture import (
    primary_evidence_unit_fixture,
    primary_observation_revision_fixture,
)
ACTOR = "operator@example.test"
LABELLED_BY = "two reviewers, consensus only"
SOURCE_ID = "src-teams"
UPDATED_AT = datetime(2026, 7, 20, 8, 0, tzinfo=timezone.utc)
# mem-earlier's Evidence is recorded before its challenger's, so an ``updates``
# label on that pair is ordered by the Evidence times.
EARLIER_OBSERVED_AT = "2026-03-01T10:00:00.000+0000"
# Two candidates that repeat each other and say nothing about the subject.
REPEATED_STATEMENT = "The export job runs nightly."
STATEMENTS = {
    "mem-subject": "Payroll runs weekly.",
    "mem-monthly": "Payroll runs monthly.",
    "mem-earlier": "Payroll ran fortnightly until March.",
    "mem-same-time": "Payroll runs every second week.",
    "mem-repeat-1": REPEATED_STATEMENT,
    "mem-repeat-2": REPEATED_STATEMENT,
    "mem-other": "The export job writes CSV files.",
    "mem-second": "Payslips are sent by email.",
    "mem-second-candidate": "Payslips are sent by post.",
    "mem-private": "Private note.",
    "mem-retired": "Retired statement.",
}
def _memory(memory_id: str, **overrides) -> Memory:
    content = STATEMENTS[memory_id]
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


class _GroupStore:
    def __init__(self, db: Database, memories: list[Memory]) -> None:
        self.db = db
        self.memories = {memory.id: memory for memory in memories}
        self.units = {
            memory.id: (replace(primary_evidence_unit_fixture(memory.id), source_id=SOURCE_ID),)
            for memory in memories
        }
        self.observed_at: dict[str, str] = {}
        self.unit_reads: dict[str, int] = {}
        self.revision_reads: dict[str, int] = {}

    async def list_memories_by_ids(self, memory_ids):
        return [self.memories[memory_id] for memory_id in memory_ids if memory_id in self.memories]

    async def get_memory_evidence_units(self, memory_id):
        self.unit_reads[memory_id] = self.unit_reads.get(memory_id, 0) + 1
        return self.units.get(memory_id, ())

    async def get_document(self, doc_id):
        return SimpleNamespace(title=f"Title {doc_id}")

    async def get_current_source_observation_revisions(self, source_unit_id):
        self.revision_reads[source_unit_id] = self.revision_reads.get(source_unit_id, 0) + 1
        memory_id = source_unit_id.removeprefix("unit-")
        revision = primary_observation_revision_fixture(memory_id)
        if memory_id in self.observed_at:
            revision = replace(revision, observed_at=self.observed_at[memory_id])
        return {f"obs-{memory_id}": revision}

    async def get_source(self, source_id):
        return await self.db.get_source(source_id)


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "relation-group-cases.db"))
    await database.connect()
    await database.upsert_source(
        id=SOURCE_ID,
        type="teams",
        name="Teams",
        config_json="{}",
        owner_user_id="owner-1",
        access_policy="workspace",
    )
    yield database
    await database.close()


def _group_store(db: Database) -> _GroupStore:
    store = _GroupStore(
        db,
        [
            *(
                _memory(memory_id)
                for memory_id in STATEMENTS
                if memory_id not in {"mem-private", "mem-retired"}
            ),
            _memory("mem-private", visibility="private", owner_user_id="owner-1"),
            _memory("mem-retired", status="retired"),
        ],
    )
    store.observed_at["mem-earlier"] = EARLIER_OBSERVED_AT
    return store


def _questions(prompt: str) -> list[dict]:
    return json.loads(prompt.split("<questions>")[1].split("</questions>")[0])


class _RecordingClient:
    """Answers every question with ``label_for`` and records each request's prompt."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def request_budget(self, model=None):
        return fixture_budget(input_tokens=100_000, output_tokens=64_000, correction_reserve=0)

    def request_fits(self, prompt, **_kwargs):
        return True

    def label_for(self, question: dict, questions: list[dict]) -> str:
        statement = question["candidate"]["statement"]
        return "contradicts" if "monthly" in statement else "none"

    async def classify_relation_candidates(self, prompt, *, model=None):
        self.prompts.append(prompt)
        questions = _questions(prompt)
        return RelationCandidateResponse(
            decisions=[
                {"pair_index": question["pair_index"], "label": self.label_for(question, questions)}
                for question in questions
            ]
        )


class _ContaminatedClient(_RecordingClient):
    """Judges a candidate equivalent to the subject when another candidate repeats it.

    This is the contamination grouped requests showed: candidates that repeat
    one another read as repeating the subject.
    """

    def label_for(self, question: dict, questions: list[dict]) -> str:
        statement = question["candidate"]["statement"]
        repeats = sum(other["candidate"]["statement"] == statement for other in questions)
        if repeats > 1:
            return "equivalent"
        return super().label_for(question, questions)


class _UnlabelledRelationClient(_RecordingClient):
    """Relates the unlabelled candidate mem-other, besides the base labels."""

    def label_for(self, question: dict, questions: list[dict]) -> str:
        if question["candidate"]["statement"] == "The export job writes CSV files.":
            return "equivalent"
        return super().label_for(question, questions)


