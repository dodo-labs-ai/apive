"""Every OSS read surface returns all of the single owner's Source Passages (ADR 0054).

The OSS edition has one principal, ``LOCAL_DEV_USER_ID``. The passages of
the owner's private Source and of a workspace Source are returned by each
read surface, and never the passages of another user's private Source.

A new read surface is one more row in ``PASSAGE_SURFACES``. The Memory read
surfaces of a Cloud deployment are covered with the Memory module in Cloud.
"""

from __future__ import annotations

import io
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from apive.client import plugin_mcp_proxy

from apive.client import tool_client
from apive.client.api_target import build_target
from apive.config import AppConfig, RetrievalConfig
from apive.main import cli
from apive.retrieval.hits import PassageHit
from apive.retrieval.passage_ranking import PassageRanking
from apive.retrieval.query_embedding import QueryEmbedder
from apive.retrieval.search import SearchEngine
from apive.retrieval.vector_index import VectorCollection
from apive.runtime import DefaultRuntimeProvider
from apive.server.admin_api import create_admin_app
from apive.source_structure.source_passages import passage_id
from apive.storage.adapters.context import LOCAL_DEV_USER_ID
from apive.storage.adapters.sqlite import SqlitePassageStore, SqlitePassageVectorStore
from apive.storage.database import Database
from tests.support.embedding_fixture import unconfigured_embedding
from tests.support.source_passage_fixture import page_projection

OTHER_USER_ID = "u-other"
QUERY = "release checklist"

# The one passage of each configured Source, by the Source it lies in.
PASSAGE_TEXTS = {
    source_id: f"The {QUERY} in {source_id} names the deploy gates."
    for source_id in ("src-owner-notes", "src-team-wiki", "src-other-notes")
}
OWNER_READABLE_PASSAGES = {PASSAGE_TEXTS["src-owner-notes"], PASSAGE_TEXTS["src-team-wiki"]}
# Each Source's passage is the first of its one revision, named as _seed_passages stores it.
PASSAGE_REFERENCES = [f"psg_{passage_id(f'rev-{index}', 0)}" for index in range(len(PASSAGE_TEXTS))]


def _config(tmp_path: Path) -> AppConfig:
    cfg = AppConfig(base_dir=tmp_path / "mem")
    cfg.server.jwt_secret = "test-secret"
    cfg.llm.enrichment_api_key = ""
    cfg.llm.embedding_api_key = ""
    cfg.sync.worker_enabled = False
    return cfg


class _VectorCollection:
    """A vector collection that honours the access predicate's where-filter."""

    def __init__(self) -> None:
        self._metadata: dict[str, dict[str, Any]] = {}

    def add(self, memory_id: str, metadata: dict[str, Any]) -> None:
        self._metadata[memory_id] = metadata

    def query(self, *, query_embeddings, n_results, where=None, **_):
        ids = [mid for mid, meta in self._metadata.items() if where is None or _matches(meta, where)][:n_results]
        return {
            "ids": [list(ids) for _ in query_embeddings],
            "distances": [[0.1] * len(ids) for _ in query_embeddings],
            "metadatas": [[self._metadata[mid] for mid in ids] for _ in query_embeddings],
        }

    def upsert(self, **_):
        pass

    def delete(self, **_):
        pass

    def get(self, **_):
        return {"ids": []}


def _matches(metadata: dict[str, Any], clause: dict[str, Any]) -> bool:
    if "$and" in clause:
        return all(_matches(metadata, part) for part in clause["$and"])
    if "$or" in clause:
        return any(_matches(metadata, part) for part in clause["$or"])
    for key, expected in clause.items():
        if isinstance(expected, dict) and "$in" in expected:
            if metadata.get(key) not in expected["$in"]:
                return False
        elif metadata.get(key) != expected:
            return False
    return True


async def _seed_passages(db: Database, collection: _VectorCollection) -> None:
    """Store one passage in each configured Source, and its vector as the passage vector drain writes it."""
    for index, (source_id, text) in enumerate(PASSAGE_TEXTS.items()):
        await db.record_source_projection(page_projection(
            f"run-{index}", f"rev-{index}", f"# Release\n\n{text}\n", unit=f"unit-{index}", source_id=source_id,
        ))
    store = SqlitePassageStore(db)
    for item in await store.vector_items(await store.list_ids(limit=len(PASSAGE_TEXTS))):
        collection.add(item.passage_id, item.metadata)


def _search_engine(db: Database, passages: _VectorCollection) -> SearchEngine:
    """The OSS search engine: passages only, ranked with a fixed query vector."""

    async def open_passage_index() -> VectorCollection:
        return VectorCollection(collection=passages)

    vectors = SqlitePassageVectorStore(open_passage_index)
    return SearchEngine(
        memories=None,
        passages=PassageRanking(SqlitePassageStore(db), vectors),
        embedder=QueryEmbedder(unconfigured_embedding(), vectors, provider=lambda _query: [0.1, 0.1, 0.1]),
        config=RetrievalConfig(),
    )


class _SingleOwnerRuntime(DefaultRuntimeProvider):
    def __init__(self, passages: _VectorCollection) -> None:
        self._passages = passages

    async def build_search_engine(self, db, config, *, audit_logger=None):
        return _search_engine(db, self._passages)


class _Response:
    def __init__(self, body: bytes, headers: Any) -> None:
        self._body = body
        self.headers = headers

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_exc) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        return self._body if size < 0 else self._body[:size]


class _AppOpener:
    """Serve the HTTP clients' urllib requests from the in-process app."""

    def __init__(self, client: TestClient) -> None:
        self._client = client

    def open(self, request, timeout=None):
        parts = urlsplit(request.full_url)
        path = f"{parts.path}?{parts.query}" if parts.query else parts.path
        response = self._client.request(
            request.get_method(),
            path,
            content=request.data,
            headers=dict(request.header_items()),
        )
        if response.status_code >= 400:
            raise HTTPError(
                request.full_url,
                response.status_code,
                response.reason_phrase,
                response.headers,
                io.BytesIO(response.content),
            )
        return _Response(response.content, response.headers)


@dataclass
class _OwnerDeployment:
    client: TestClient
    engine: SearchEngine


@pytest.fixture
async def owner_deployment(tmp_path, monkeypatch):
    """A standalone OSS deployment holding the owner's passages, and another user's."""
    for name in ("APIVE_API_URL", "APIVE_EDITION", "APIVE_WORKSPACE_ID", "APIVE_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APIVE_CLI_CONFIG", str(tmp_path / "cli.toml"))
    monkeypatch.setenv("APIVE_WORKSPACE_BINDINGS_FILE", str(tmp_path / "workspace-bindings.json"))
    monkeypatch.setattr(plugin_mcp_proxy, "configured_target", lambda *_args, **_options: build_target(origin=None))
    monkeypatch.setattr(plugin_mcp_proxy, "configured_api_token", lambda: "")
    monkeypatch.setattr(plugin_mcp_proxy, "_active_repo_identifier", lambda: None)

    database = Database(str(tmp_path / "single-owner.db"))
    await database.connect()
    passage_collection = _VectorCollection()
    try:
        await database.upsert_source(
            "src-other-notes", "notion", "Other user's notes", "{}",
            access_policy="private", owner_user_id=OTHER_USER_ID,
        )
        await database.upsert_source(
            "src-owner-notes", "notion", "Owner notes", "{}",
            access_policy="private", owner_user_id=LOCAL_DEV_USER_ID,
        )
        await database.upsert_source(
            "src-team-wiki", "notion", "Team wiki", "{}",
            access_policy="workspace", owner_user_id=LOCAL_DEV_USER_ID,
        )
        await _seed_passages(database, passage_collection)

        app = create_admin_app(
            db=database, config=_config(tmp_path), runtime_provider=_SingleOwnerRuntime(passage_collection)
        )
        with TestClient(app) as client:
            opener = _AppOpener(client)
            monkeypatch.setattr(tool_client, "build_opener", lambda *_handlers: opener)
            monkeypatch.setattr(plugin_mcp_proxy, "build_opener", lambda *_handlers: opener)
            yield _OwnerDeployment(client=client, engine=_search_engine(database, passage_collection))
    finally:
        await database.close()


def _ok(response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()


def _passage_texts(payload: dict[str, Any]) -> set[str]:
    """The passages of a search page, by their text: a full row's passage, or a compact card's own text."""
    assert "error" not in payload, payload
    return {
        row["passage"]["text"] if "passage" in row else row["text"]
        for row in payload["results"]
        if row.get("kind") == "passage"
    }


def _cli_search(*args: str) -> dict[str, Any]:
    result = CliRunner().invoke(cli, [*args, QUERY, "--limit", "10"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


async def _search_api_passages(deployment: _OwnerDeployment) -> set[str]:
    return _passage_texts(
        _ok(deployment.client.post("/api/v1/memories/search", json={"query": QUERY, "top_k": 10}))
    )


async def _tool_client_search_passages(_deployment: _OwnerDeployment) -> set[str]:
    return _passage_texts(
        tool_client.ToolClient(target=build_target(origin=None), api_token=None).search(query=QUERY, limit=10)
    )


async def _cli_search_command_passages(_deployment: _OwnerDeployment) -> set[str]:
    return _passage_texts(_cli_search("search"))


async def _mcp_search_tool_passages(_deployment: _OwnerDeployment) -> set[str]:
    return _passage_texts(plugin_mcp_proxy._call_tool("search", {"query": QUERY, "limit": 10}))


async def _search_engine_without_request_scope_passages(deployment: _OwnerDeployment) -> set[str]:
    hits = (await deployment.engine.search(QUERY, top_k=10))["results"]
    return {hit.passage.text for hit in hits if isinstance(hit, PassageHit)}


async def _document_read_route_passages(deployment: _OwnerDeployment) -> set[str]:
    texts = set()
    for reference in PASSAGE_REFERENCES:
        response = deployment.client.post("/api/v1/documents/read", json={"id": reference})
        if response.status_code == 410:
            continue
        texts.add(_ok(response)["text"].removeprefix("# Release\n\n"))
    return texts


async def _mcp_read_document_passages(_deployment: _OwnerDeployment) -> set[str]:
    texts = set()
    for reference in PASSAGE_REFERENCES:
        read = plugin_mcp_proxy._call_tool("read_document", {"id": reference})
        if read.get("error") == "the document changed":
            continue
        assert "error" not in read, read
        texts.add(read["text"].removeprefix("# Release\n\n"))
    return texts


PASSAGE_SURFACES: tuple[Callable[[_OwnerDeployment], Awaitable[set[str]]], ...] = (
    _search_api_passages,
    _tool_client_search_passages,
    _cli_search_command_passages,
    _mcp_search_tool_passages,
    _search_engine_without_request_scope_passages,
    _document_read_route_passages,
    _mcp_read_document_passages,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("read_surface", PASSAGE_SURFACES, ids=lambda surface: surface.__name__.lstrip("_"))
async def test_read_surface_returns_every_owner_passage_and_no_other_users_private(owner_deployment, read_surface):
    assert await read_surface(owner_deployment) == OWNER_READABLE_PASSAGES


@pytest.mark.asyncio
async def test_a_search_result_opens_its_document_and_names_its_source(owner_deployment):
    page = plugin_mcp_proxy._call_tool("search", {"query": QUERY})

    assert sorted(source["name"] for source in page["sources"]) == ["Owner notes", "Team wiki"]
    for card in page["results"]:
        assert set(card) == {"kind", "id", "title", "section", "text", "document_time", "source_id"}
        assert (card["title"], card["section"]) == ("Payroll guide", "Release")
        read = plugin_mcp_proxy._call_tool("read_document", {"id": card["id"]})
        assert card["text"] in read["text"]
        assert (read["title"], read["source_id"]) == (card["title"], card["source_id"])


@pytest.mark.asyncio
async def test_a_memory_search_over_sources_without_memories_is_empty(owner_deployment):
    assert plugin_mcp_proxy._call_tool("search_memories", {"query": QUERY}) == {"results": []}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("get_memory", {"memory_id": "mem-1"}), ("list_memories", {}), ("read_document", {"id": "evd_a:b"})],
)
async def test_a_memory_route_this_server_lacks_is_no_missing_record(owner_deployment, tool, arguments):
    assert plugin_mcp_proxy._call_tool(tool, arguments)["error"] == "this server does not support this call"


@pytest.mark.asyncio
async def test_search_rejects_client_identity_and_preserves_owner_scope(owner_deployment):
    response = owner_deployment.client.post("/api/v1/memories/search", json={"query": QUERY, "user_id": "other"})
    assert response.status_code == 422
    assert any(
        error["loc"] == ["body", "user_id"] and error["type"] == "extra_forbidden"
        for error in response.json()["detail"]
    )
    assert await _search_api_passages(owner_deployment) == OWNER_READABLE_PASSAGES
