from __future__ import annotations
import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import pytest
from tests.support.memory_schema_fixture import RelationCandidateResponse
from apive.storage.memory_records.memory_relation import (
    newest_evidence_unit_id,
)
from apive.models import Memory, content_hash
from apive.sources.projection import SourceObservationRevision
from apive.sources.representation import (
    representation_profile_for_observation_contract,
)
from tests.support.llm_fixture import (
    fixture_budget,
)
from tests.support.relation_evidence_fixture import (
    primary_evidence_unit_fixture,
    primary_observation_revision_fixture,
)
def _section(prompt: str, tag: str):
    return json.loads(prompt.split(f"<{tag}>\n", 1)[1].split(f"\n</{tag}>", 1)[0])


def _pair_indexes(prompt: str) -> list[int]:
    return [question["pair_index"] for question in _section(prompt, "questions")]


@dataclass
class _Client:
    """Answers every requested pair with ``label`` unless ``respond`` overrides it."""

    label: str = "none"
    input_tokens: int = 100_000
    respond: object = None
    prompts: list[str] = field(default_factory=list)

    def request_budget(self, model=None):
        return fixture_budget(input_tokens=self.input_tokens, output_tokens=64_000, correction_reserve=0)

    def request_fits(self, prompt, *, response_format, model=None, images=(), reserve_correction=True):
        return self.request_budget(model).fits(len(prompt.split()), reserve_correction=reserve_correction)

    async def classify_relation_candidates(self, prompt, *, model=None):
        self.prompts.append(prompt)
        if self.respond is not None:
            return self.respond(prompt)
        return RelationCandidateResponse(
            decisions=[
                {"pair_index": index, "label": self.label}
                for index in _pair_indexes(prompt)
            ]
        )


class _Document:
    def __init__(self, title: str, last_modified: datetime) -> None:
        self.title = title
        self.last_modified = last_modified


class _SubjectStore:
    def __init__(self, units, documents, revisions=None) -> None:
        self.units = units
        self.documents = documents
        self.revisions = revisions or {}
        self.document_reads: list[str] = []
        self.revision_reads: list[str] = []

    async def get_memory_evidence_units(self, memory_id):
        return self.units.get(memory_id, ())

    async def get_document(self, doc_id):
        self.document_reads.append(doc_id)
        return self.documents.get(doc_id)

    async def get_current_source_observation_revisions(self, source_unit_id):
        self.revision_reads.append(source_unit_id)
        return self.revisions.get(source_unit_id, {})


def _canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _jira_revision(memory_id: str, observation_type: str, value, observed_at: str | None) -> SourceObservationRevision:
    return replace(
        primary_observation_revision_fixture(memory_id),
        content=_canonical_json(value),
        observed_at=observed_at,
        evidence_profile=representation_profile_for_observation_contract(
            source_type="jira",
            observation_type=observation_type,
        ),
    )


def _memory(memory_id: str) -> Memory:
    return Memory(id=memory_id, memory_type="fact", content=memory_id, content_hash=content_hash(memory_id))


SYNC_TIME = datetime(2026, 7, 17, 3, 0, tzinfo=timezone.utc)
class _RelationClient:
    async def classify_relation_candidates(self, prompt, **kwargs):
        raise AssertionError("not called")


class _ClientWithoutDiscovery:
    pass


@pytest.mark.parametrize(
    ("evidence_times", "chosen"),
    [
        ({"eu-b": "2026-03-24T10:00:00+00:00", "eu-a": "2026-03-25T10:00:00+00:00"}, "eu-a"),
        ({"eu-a": "2026-03-24T10:00:00+00:00", "eu-b": "2026-03-25T10:00:00+00:00"}, "eu-b"),
        # Units of one day are chosen by instant.
        ({"eu-a": "2026-03-25T09:59:59+00:00", "eu-b": "2026-03-25T10:00:00.500000+00:00"}, "eu-b"),
        ({"eu-b": "2026-03-25T10:00:00+00:00", "eu-a": "2026-03-25T10:00:00+00:00"}, "eu-a"),
        ({"eu-a": None, "eu-b": "2026-03-01T10:00:00+00:00"}, "eu-b"),
        ({"eu-b": None, "eu-a": None}, "eu-a"),
        ({}, None),
    ],
)
def test_relation_evidence_is_the_newest_current_unit_with_ties_to_the_lowest_id(evidence_times, chosen) -> None:
    assert newest_evidence_unit_id(evidence_times) == chosen


def _second_evidence_unit(memory_id: str, *, evidence_unit_id: str, observed_at: str) -> tuple:
    """Another current Evidence Unit of ``memory_id`` in the same Source Unit, on its own Observation."""

    unit = primary_evidence_unit_fixture(memory_id)
    primary = unit.items[0]
    observation_id = f"obs-{evidence_unit_id}"
    revision = replace(
        primary_observation_revision_fixture(memory_id),
        id=f"rev-{evidence_unit_id}",
        observation_id=observation_id,
        content=f"Evidence of {evidence_unit_id}.",
        observed_at=observed_at,
    )
    item = replace(
        primary,
        reference_id=f"ref-{evidence_unit_id}",
        anchor=replace(primary.anchor, observation_id=observation_id, observation_revision_id=revision.id),
    )
    return replace(unit, evidence_unit_id=evidence_unit_id, items=(item,)), revision


