"""POST /api/v1/documents/read opens a stored document, and /api/v1/attachments/read an image or file stored with it."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from apive.config import AppConfig
from apive.models import ContentItem, SourceUnitInput
from apive.runtime import DefaultRuntimeProvider
from apive.server.admin_api import create_admin_app
from apive.source_structure.source_passages import passage_id
from apive.storage.adapters.context import LOCAL_DEV_USER_ID, AccessScope
from apive.storage.adapters.sqlite.passages import SqlitePassageStore
from apive.storage.database import Database
from apive.pipeline.source_projection_adapters import project_source_unit_tombstone
from apive.server import document_api
from apive.sources.projection import SourceUnit
from tests.support.source_passage_fixture import page_projection

PAGE_ID = "0123456789abcdef0123456789abcdef"
ADDRESS = f"https://www.notion.so/acme/Payroll-guide-{PAGE_ID}"
MONTHLY, APPROVERS = passage_id("rev-1", 0), passage_id("rev-1", 1)


async def _store_page(
    db: Database, run: str, revision: str, *, unit: str, source_id: str, address: str = ADDRESS, **page: Any
) -> None:
    projection = page_projection(run, revision, unit=unit, source_id=source_id, **page)
    item = ContentItem(
        item_id=f"notion-{unit}",
        title="Payroll  guide",
        source_url=address,
        last_modified=datetime(2026, 7, 1, tzinfo=timezone.utc),
    )
    await db.record_source_projection(projection, unit_input=SourceUnitInput(
        source_unit_id=unit,
        unit_revision_id=projection.source_unit_revisions[0].id,
        source_id=source_id,
        document_id=item.item_id,
        item=item,
        raw_content_uri=None,
        raw_content_type="text/markdown",
        raw_content_sha256=None,
        normalized_content_uri=None,
        normalized_content_hash=None,
    ))


async def _source(db: Database, source_id: str, access: str, owner: str) -> None:
    await db.upsert_source(
        source_id, "notion", source_id, "{}", access, owner,
        created_by_user_id=owner, project_binding={"mode": "fixed", "project_key": "PAYR"},
    )


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(str(tmp_path / "documents.db"))
    await database.connect()
    await _source(database, "src-1", "workspace", "alice")
    await _store_page(database, "run-1", "rev-1", unit="unit-1", source_id="src-1")
    yield database
    await database.close()


class NoPassagesRuntime:
    """A runtime provider whose datastore keeps no Source Passages."""

    async def build_search_engine(self, *_args, **_kwargs):
        raise AssertionError("reading a document does not search")


async def _read(db: Database, tmp_path: Path, runtime_provider=None, **body: Any) -> httpx.Response:
    config = AppConfig(base_dir=tmp_path / "apive")
    config.sync.worker_enabled = False
    app = create_admin_app(db=db, config=config, runtime_provider=runtime_provider or DefaultRuntimeProvider())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        return await client.post("/api/v1/documents/read", json=body)


async def test_every_reference_and_the_address_open_the_same_document(db, tmp_path) -> None:
    answers = [
        await _read(db, tmp_path, **target)
        for target in (
            {"id": f"psg_{APPROVERS}"},
            {"id": "doc_unit-1"},
            {"url": ADDRESS},
            {"url": f"https://acme.notion.site/{PAGE_ID}?pvs=4#heading"},
        )
    ]

    for answer in answers:
        assert answer.status_code == 200, answer.text
        assert answer.headers["cache-control"] == "private, no-store"
        assert answer.headers["x-content-sha256"] == hashlib.sha256(answer.content).hexdigest()
        assert answer.json() == {
            "id": "doc_unit-1",
            "title": "Payroll guide",
            "url": ADDRESS,
            "document_time": "2026-07-01T00:00:00+00:00",
            "source_id": "src-1",
            "text": "# Payroll\n\nPayroll runs monthly.\n\n## Approvals\n\nA7 needs two approvers.",
            "next_offset": None,
            "attachments": [],
            "resource_url": None,
        }


async def test_a_window_says_where_the_document_goes_on(db, tmp_path) -> None:
    first = (await _read(db, tmp_path, id="doc_unit-1", limit=1)).json()
    rest = (await _read(db, tmp_path, id=first["id"], limit=1, offset=first["next_offset"])).json()
    around = (await _read(db, tmp_path, id=f"psg_{APPROVERS}", limit=1)).json()

    assert (first["text"], first["next_offset"]) == ("# Payroll\n\nPayroll runs monthly.", 1)
    # A window that starts inside a section shows the headings above it.
    assert (rest["text"], rest["next_offset"]) == ("# Payroll\n\n## Approvals\n\nA7 needs two approvers.", None)
    assert around["text"] == rest["text"]


async def test_the_newest_copy_the_caller_may_read_answers_an_address(db, tmp_path) -> None:
    await _source(db, "src-2", "workspace", "alice")
    await _store_page(db, "run-2", "rev-2", unit="unit-2", source_id="src-2")
    await _source(db, "src-3", "private", "bob")
    await _store_page(db, "run-3", "rev-3", unit="unit-3", source_id="src-3")

    newest = await _read(db, tmp_path, url=ADDRESS)
    await db.set_source_subscription("src-2", LOCAL_DEV_USER_ID, False)
    remaining = await _read(db, tmp_path, url=ADDRESS)

    assert [newest.json()["source_id"], remaining.json()["source_id"]] == ["src-2", "src-1"]


async def test_an_address_the_caller_may_not_read_answers_like_an_unknown_one(db, tmp_path) -> None:
    await _source(db, "src-2", "private", "bob")
    bobs = f"https://www.notion.so/{'b' * 32}"
    await _store_page(db, "run-2", "rev-2", unit="unit-2", source_id="src-2", address=bobs)

    answers = [
        await _read(db, tmp_path, url=url) for url in (bobs, f"https://www.notion.so/{'c' * 32}", "not an address")
    ]

    assert {answer.status_code for answer in answers} == {404}
    assert {answer.text for answer in answers} == {'{"error":"not indexed or not readable","status_code":404}'}


async def test_a_reference_that_opens_nothing_says_the_document_changed(db, tmp_path) -> None:
    await _source(db, "src-2", "private", "bob")
    await _store_page(db, "run-2", "rev-2", unit="unit-2", source_id="src-2")
    await _store_page(
        db, "run-3", "rev-3", unit="unit-1", source_id="src-1", content="# Payroll\n\nPayroll runs weekly.\n",
    )

    answers = [
        await _read(db, tmp_path, id=reference)
        for reference in (
            f"psg_{MONTHLY}",
            "doc_unit-2",
            f"psg_{passage_id('rev-2', 0)}",
            "art_pdf:unit-2",
            "doc_missing",
            "evd_mem-1:eu-1",
            "unit-1",
        )
    ]

    assert {answer.status_code for answer in answers} == {410}
    assert {answer.text for answer in answers} == {'{"detail":"the document changed"}'}


async def test_a_document_removed_at_its_provider_opens_by_no_reference(db, tmp_path) -> None:
    await db.record_source_projection(project_source_unit_tombstone(
        source_type="notion",
        run_id="run-removal",
        source_unit=SourceUnit(id="unit-1", source_id="src-1", unit_type="notion_page", provider_key="unit-1"),
        prior_unit_revision=await db.get_current_source_unit_revision("unit-1"),
        prior_observation_revisions=await db.get_current_source_observation_revisions("unit-1"),
        reason="not_returned_by_authoritative_snapshot",
    ))

    answers = [await _read(db, tmp_path, id=reference) for reference in ("doc_unit-1", f"psg_{MONTHLY}")]

    assert [answer.status_code for answer in answers] == [410] * 2
    assert (await _read(db, tmp_path, url=ADDRESS)).status_code == 404


async def test_a_document_with_nothing_indexed_answers_with_its_stored_content(db, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(document_api, "source_unit_content_url", lambda *_args: "/api/v1/source-units/unit-1/content")
    await db.db.execute("DELETE FROM source_passages")
    await db.db.commit()

    answer = (await _read(db, tmp_path, id="doc_unit-1")).json()

    assert (answer["text"], answer["resource_url"]) == (None, "/api/v1/source-units/unit-1/content")


FLOW = "# Payroll\n\nThe approval flow:\n\n![flow.png](flow.png)\n\n## Approvals\n\nSee [attachment: rules.pdf]."


async def _attach(db: Database, unit: str, source_id: str, name: str, media_type: str, *, current: bool = True) -> str:
    """Store one binary Artifact of the unit's page body; returns the id of its revision."""
    observation, revision = f"obs-{unit}-{name}", f"artrev-{unit}-{name}"
    metadata = {"source_artifact": {
        "artifact_id": f"artifact-{name}", "parent_observation_id": f"obs-{unit}", "provider_revision": "1",
        "filename": name, "media_type": media_type, "size_bytes": 4, "sha256": "a" * 64,
        "uri": f"docs/{source_id}/{unit}/{name}",
    }}
    await db.db.execute(
        "INSERT INTO source_observations (id, source_id, source_unit_id, observation_type, provider_key, "
        "current_revision_id, updated_at) VALUES (?, ?, ?, 'binary_artifact', ?, ?, '2026-07-01T00:00:00Z')",
        (observation, source_id, unit, f"artifact:{name}", revision if current else None),
    )
    await db.db.execute(
        "INSERT INTO source_observation_revisions (id, observation_id, semantic_hash, content, metadata_json, "
        "created_at) VALUES (?, ?, ?, '', ?, '2026-07-01T00:00:00Z')",
        (revision, observation, revision, json.dumps(metadata)),
    )
    await db.db.commit()
    return revision


async def _open(db: Database, tmp_path: Path, attachment: str) -> httpx.Response:
    config = AppConfig(base_dir=tmp_path / "apive")
    config.sync.worker_enabled = False
    app = create_admin_app(db=db, config=config, runtime_provider=DefaultRuntimeProvider())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        return await client.post("/api/v1/attachments/read", json={"id": attachment})


async def test_a_window_lists_the_attachments_its_text_names(db, tmp_path) -> None:
    await _store_page(db, "run-2", "rev-2", unit="unit-1", source_id="src-1", content=FLOW)
    flow = await _attach(db, "unit-1", "src-1", "flow.png", "image/png")
    rules = await _attach(db, "unit-1", "src-1", "rules.pdf", "application/pdf")
    await _attach(db, "unit-1", "src-1", "unused.png", "image/png")
    await _attach(db, "unit-1", "src-1", "removed.png", "image/png", current=False)

    whole = (await _read(db, tmp_path, id="doc_unit-1")).json()
    first = (await _read(db, tmp_path, id="doc_unit-1", limit=1)).json()

    assert whole["attachments"] == [
        {"id": f"rev_{flow}", "name": "flow.png"}, {"id": f"rev_{rules}", "name": "rules.pdf"},
    ]
    # A window lists only what its own text names.
    assert first["attachments"] == [{"id": f"rev_{flow}", "name": "flow.png"}]


async def test_a_search_result_lists_the_attachments_its_passage_names(db, tmp_path) -> None:
    await _store_page(db, "run-2", "rev-2", unit="unit-1", source_id="src-1", content=FLOW)
    flow = await _attach(db, "unit-1", "src-1", "flow.png", "image/png")
    await _attach(db, "unit-1", "src-1", "rules.pdf", "application/pdf")
    config = AppConfig(base_dir=tmp_path / "apive")
    config.sync.worker_enabled = False
    app = create_admin_app(db=db, config=config, runtime_provider=DefaultRuntimeProvider())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        answer = await client.post("/api/v1/memories/search", json={"query": "approval flow", "top_k": 5})

    assert answer.status_code == 200, answer.text
    cards = {row["passage"]["text"]: row["passage"]["attachments"] for row in answer.json()["results"]}
    assert cards["The approval flow:\n\n![flow.png](flow.png)"] == [{"id": f"rev_{flow}", "name": "flow.png"}]


async def test_a_document_read_by_its_address_lists_its_attachments_too(db, tmp_path) -> None:
    await _store_page(db, "run-2", "rev-2", unit="unit-1", source_id="src-1", content=FLOW)
    flow = await _attach(db, "unit-1", "src-1", "flow.png", "image/png")

    answer = (await _read(db, tmp_path, url=ADDRESS, limit=1)).json()

    assert answer["attachments"] == [{"id": f"rev_{flow}", "name": "flow.png"}]


async def test_a_document_without_passages_lists_every_attachment_it_holds(db, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(document_api, "source_unit_content_url", lambda *_args: "/api/v1/source-units/unit-1/content")
    flow = await _attach(db, "unit-1", "src-1", "flow.png", "image/png")
    await db.db.execute("DELETE FROM source_passages")
    await db.db.commit()

    answer = (await _read(db, tmp_path, id="doc_unit-1")).json()

    assert (answer["text"], answer["attachments"]) == (None, [{"id": f"rev_{flow}", "name": "flow.png"}])


async def test_the_store_holds_a_documents_openable_attachments_in_name_order(db) -> None:
    flow = await _attach(db, "unit-1", "src-1", "flow.png", "image/png")
    approvals = await _attach(db, "unit-1", "src-1", "approvals.png", "image/png")
    await _attach(db, "unit-1", "src-1", "removed.png", "image/png", current=False)
    await db.db.execute(
        "UPDATE source_observation_revisions SET metadata_json = '{}' WHERE id = ?",
        (await _attach(db, "unit-1", "src-1", "unreadable.png", "image/png"),),
    )
    await db.db.commit()
    scope = AccessScope(user_id=LOCAL_DEV_USER_ID, include_private=True, active_project=None, scope_mode="workspace")

    [document] = (await SqlitePassageStore(db).documents(["unit-1"], scope)).values()

    assert [(attachment.name, attachment.key, attachment.revision_id) for attachment in document.attachments] == [
        ("approvals.png", "approvals.png", approvals), ("flow.png", "flow.png", flow),
    ]


async def test_an_attachment_id_names_the_route_of_its_bytes(db, tmp_path) -> None:
    flow = await _attach(db, "unit-1", "src-1", "flow.png", "image/png")

    answer = await _open(db, tmp_path, f"rev_{flow}")

    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "id": f"rev_{flow}",
        "name": "flow.png",
        "title": "Payroll guide",
        "url": ADDRESS,
        "source_id": "src-1",
        "resource_url": f"/api/v1/source-artifacts/{flow}",
    }


async def test_read_document_sends_an_attachment_id_to_the_attachment_route(db, tmp_path) -> None:
    flow = await _attach(db, "unit-1", "src-1", "flow.png", "image/png")

    answer = await _read(db, tmp_path, id=f"rev_{flow}")

    assert (answer.status_code, answer.json()) == (400, {"detail": "the id names an attachment"})


async def test_an_attachment_that_opens_nothing_for_the_caller_says_so_alike(db, tmp_path) -> None:
    await _source(db, "src-2", "private", "bob")
    await _store_page(db, "run-2", "rev-2", unit="unit-2", source_id="src-2")
    bobs = await _attach(db, "unit-2", "src-2", "secret.png", "image/png")
    removed = await _attach(db, "unit-1", "src-1", "removed.png", "image/png", current=False)

    answers = [
        await _open(db, tmp_path, reference)
        for reference in (f"rev_{bobs}", f"rev_{removed}", "rev_missing", "doc_unit-1", "flow.png")
    ]

    assert {answer.status_code for answer in answers} == {410}
    assert {answer.text for answer in answers} == {'{"detail":"the document changed"}'}


@pytest.mark.parametrize(
    "body", [{}, {"id": "doc_unit-1", "url": ADDRESS}, {"id": "doc_unit-1", "limit": 201}, {"id": "x", "offset": -1}],
)
async def test_a_malformed_request_is_refused(db, tmp_path, body) -> None:
    assert (await _read(db, tmp_path, **body)).status_code == 422


async def test_a_datastore_without_passages_opens_nothing(db, tmp_path) -> None:
    by_id = await _read(db, tmp_path, NoPassagesRuntime(), id="doc_unit-1")
    by_url = await _read(db, tmp_path, NoPassagesRuntime(), url=ADDRESS)

    assert [by_id.status_code, by_url.status_code] == [410, 404]
