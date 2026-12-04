"""GET /api/v1/passages/{passage_id}/resource reads one Source Passage the caller may read, with its neighbours."""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest

from memforge.config import AppConfig
from memforge.runtime import DefaultRuntimeProvider
from memforge.source_structure.source_passages import passage_id
from memforge.storage.adapters.context import LOCAL_DEV_USER_ID
from memforge.storage.database import Database
from tests.source_passage_fixture import page_projection

MONTHLY, APPROVERS = passage_id("rev-1", 0), passage_id("rev-1", 1)


def _url(identifier: str) -> str:
    return f"/api/v1/passages/{identifier}/resource"


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(str(tmp_path / "resource.db"))
    await database.connect()
    await database.upsert_source(
        "src-1", "notion", "Handbook", "{}", "workspace", "alice",
        created_by_user_id="alice", project_binding={"mode": "fixed", "project_key": "PAYR"},
    )
    await database.record_source_projection(page_projection("run-1", "rev-1"))
    yield database
    await database.close()


class NoPassagesRuntime:
    """A runtime provider whose datastore keeps no Source Passages."""

    async def build_search_engine(self, *_args, **_kwargs):
        raise AssertionError("reading a passage does not search")


async def _get(db: Database, tmp_path: Path, url: str, runtime_provider=None) -> httpx.Response:
    config = AppConfig(base_dir=tmp_path / "memforge")
    config.sync.worker_enabled = False
    from memforge.server.admin_api import create_admin_app

    app = create_admin_app(db=db, config=config, runtime_provider=runtime_provider or DefaultRuntimeProvider())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        return await client.get(url)


async def test_a_passage_reads_with_links_to_the_passages_before_and_after_it(db, tmp_path) -> None:
    first = await _get(db, tmp_path, _url(MONTHLY))
    second = await _get(db, tmp_path, _url(APPROVERS))

    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "private, no-store"
    assert first.headers["x-content-sha256"] == hashlib.sha256(first.content).hexdigest()
    assert first.json() == {
        "passage": {
            "id": MONTHLY,
            "source_id": "src-1",
            "title": "Notion page\nTitle: Payroll guide",
            "heading_path": ["Payroll"],
            "text": "Payroll runs monthly.",
            "document_time": "2026-07-01T00:00:00Z",
            "resource_url": _url(MONTHLY),
        },
        "previous_url": None,
        "next_url": _url(APPROVERS),
    }
    assert (second.json()["previous_url"], second.json()["next_url"]) == (_url(MONTHLY), None)
    assert second.json()["passage"]["heading_path"] == ["Payroll", "Approvals"]


async def test_a_passage_the_caller_cannot_read_is_not_found(db, tmp_path) -> None:
    await db.upsert_source(
        "src-2", "notion", "Bob's notes", "{}", "private", "bob",
        created_by_user_id="bob", project_binding={"mode": "fixed", "project_key": "PAYR"},
    )
    await db.record_source_projection(page_projection("run-2", "rev-2", unit="unit-2", source_id="src-2"))
    bobs = await _get(db, tmp_path, _url(passage_id("rev-2", 0)))
    missing = await _get(db, tmp_path, _url("missing"))

    await db.set_source_subscription("src-1", LOCAL_DEV_USER_ID, False)
    unsubscribed = await _get(db, tmp_path, _url(MONTHLY))

    assert [bobs.status_code, missing.status_code, unsubscribed.status_code] == [404, 404, 404]
    assert bobs.json() == missing.json() == unsubscribed.json() == {"error": "Passage not found", "status_code": 404}


async def test_a_datastore_without_passages_finds_none(db, tmp_path) -> None:
    response = await _get(db, tmp_path, _url(MONTHLY), runtime_provider=NoPassagesRuntime())

    assert response.status_code == 404
    assert response.json() == {"error": "Passage not found", "status_code": 404}
