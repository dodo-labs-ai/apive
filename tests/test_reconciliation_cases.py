"""Hand-written reconciliation cases: imported against a synced Document, then replayed.

The fixture client stands in for the model; this is contract coverage, not
model-accuracy evidence.
"""
from __future__ import annotations
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import pytest
from apive.models import DocumentRecord
from apive.storage.database import Database
ACTOR = "dev"
DOCUMENT = DocumentRecord(
    doc_id="doc-release", source="source-1", source_url="https://example.test/release", title="Release process",
    space_or_project="TEST", author=None, last_modified=datetime(2026, 10, 1, tzinfo=timezone.utc),
    labels=[], version="2", content_hash="hash", token_count=20, last_synced=datetime(2026, 10, 1, tzinfo=timezone.utc),
)
FRIDAY = {"id": "friday", "claim": "Production releases ship every Friday.", "memory_type": "convention"}
def situation(candidate_claim: str, *, support="supported") -> dict[str, object]:
    return {
        "candidates": [{
            "claim": candidate_claim,
            "memory_type": "convention",
            "evidence": [{"role": "primary", "excerpt": candidate_claim, "observation": "body", "revision": "v2"}],
        }],
        "incumbents": [FRIDAY],
        "support": {"friday": support},
    }


class Documents:
    """The synced Documents a case may be imported against."""

    async def get_document(self, doc_id):
        return DOCUMENT if doc_id == DOCUMENT.doc_id else None

    async def list_documents(self, source=None, search=None, limit=100):
        return [DOCUMENT]

    async def find_source_unit_by_document_id(self, source_id, document_id, *, current_only=False):
        return SimpleNamespace(id="unit-release") if document_id == DOCUMENT.doc_id else None


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "reconciliation-cases.db"))
    await database.connect()
    await database.upsert_source(
        id="source-1", type="confluence", name="Reconciliation cases", config_json="{}",
        access_policy="workspace", owner_user_id="fixture-user",
    )
    yield database
    await database.close()


RUBRIC = {"expectations": ["The outcome of the old memory `friday` is kept."]}
PUBLIC_SITUATIONS = sorted(
    (Path(__file__).resolve().parents[1] / "evals" / "quality" / "quick" / "reconciliation").glob("*.json")
)
