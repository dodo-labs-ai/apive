"""Support Assessment cases: pinned from the receipts of a real Support read, then replayed.

The fixture client stands in for the model; this is contract coverage, not
model-accuracy evidence.
"""
from __future__ import annotations
import pytest
from apive.storage.memory_records.evaluation import (
    AcceptedGroundTruthRevision,
)
from apive.storage.database import Database
ACTOR = "dev"
DOC_ID = "doc"
CANDIDATE = {"model": "fixture"}
RUBRIC = {"expectations": ["No memory is judged unsupported."]}
@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "support-cases.db"))
    await database.connect()
    await database.upsert_source(
        id="source-1", type="github_repo", name="Support cases", config_json="{}",
        access_policy="workspace", owner_user_id="fixture-user",
    )
    yield database
    await database.close()


def _ground_truth(case, rubric) -> AcceptedGroundTruthRevision:
    return AcceptedGroundTruthRevision(
        ground_truth_revision_id="gtr", case_id=case.case_id, rubric=rubric, rubric_hash="h",
        accepted_by=ACTOR, accepted_at="2026-09-07T00:00:00+00:00",
    )


async def test_evidence_references_read_keeps_every_stored_column_as_stored(db) -> None:
    # A migrated reference without digests or excerpt, written directly as the migration left it.
    await db.db.execute("PRAGMA foreign_keys = OFF")
    await db.db.execute(
        """INSERT INTO evidence_references (id, evidence_unit_id, role, part_kind, anchor_kind, observation_id,
               observation_revision_id, range_start, range_end, created_at)
           VALUES ('eref-1', 'eu-1', 'primary', NULL, 'revision_range', 'obs-1', 'obsrev-1', 3, 9, 'now')"""
    )
    await db.db.commit()
    await db.db.execute("PRAGMA foreign_keys = ON")

    references = await db.get_evidence_references({"eref-1", "eref-2"})

    [reference] = references.values()
    assert (reference.id, reference.evidence_unit_id, reference.kind, reference.excerpt) == (
        "eref-1", "eu-1", None, None,
    )
    assert (reference.raw_content_sha256, reference.presentation_sha256) == (None, None)
    assert (reference.anchor.observation_revision_id, reference.anchor.range_start) == ("obsrev-1", 3)


