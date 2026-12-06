"""Changing the embedding model rebuilds the Memory vector index, and nothing moves under a rebuild."""
from __future__ import annotations
import httpx
import pytest
from apive import runtime
from apive.config import AppConfig
from apive.retrieval import vector_indexes
from apive.model_settings import CandidateDraft, ModelSettings
from apive.runtime import DefaultRuntimeProvider
from apive.server.admin_api import create_admin_app
from apive.vector_corpora import MEMORY_CORPUS, PASSAGE_CORPUS
from apive.storage.adapters.sqlite import SqlitePassageStore
from apive.storage.database import Database
from tests.source_passage_fixture import (
    page_projection,
)
from tests.test_vector_index import (
    ENDPOINT,
    IDENTITY_A,
    IDENTITY_B,
)
from tests.vector_index_fixture import (
    EmbeddingModels,
)
async def _passages_of_a_page(db: Database) -> None:
    """Store the two Source Passages of one Notion page."""
    await db.upsert_source(
        "src-1", "notion", "Handbook", "{}", "workspace", "alice", created_by_user_id="alice",
    )
    await db.record_source_projection(page_projection("run-1", "rev-1"))
    assert await SqlitePassageStore(db).count() == 2


SECRET_KEY = "VV4JjZLLr2BcgRnhV90gCnxzchn43M900VQy3dXJI30="
KEY_A = "embedding-secret-key-aaaa"
KEY_B = "embedding-secret-key-bbbb"
API = "/api/v1/model-settings"
PROFILE_A = IDENTITY_A.profile(3)
PROFILE_B = IDENTITY_B.profile(4)
CONTENTS = {
    "mem-1": "Deploy through the release pipeline",
    "mem-2": "Rotate the signing key every quarter",
    "mem-3": "The staging cluster lives in the east region",
}
@pytest.fixture(autouse=True)
def secret_key(monkeypatch) -> None:
    monkeypatch.setenv("APIVE_SECRET_KEY", SECRET_KEY)


class Rejection(Exception):
    """A provider answer no retry changes."""

    status_code = 401


@pytest.fixture
async def db(tmp_path):
    """The database of the installation at ``tmp_path / "mem"``, which the command line opens too."""
    database = Database(AppConfig(base_dir=tmp_path / "mem").storage.db_path)
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def models(monkeypatch) -> EmbeddingModels:
    return EmbeddingModels(monkeypatch, **{"embed-a": 3, "embed-b": 4, "embed-c": 3})


@pytest.fixture
def config(tmp_path) -> AppConfig:
    config = AppConfig(base_dir=tmp_path / "mem")
    config.llm.enrichment_api_key = ""
    config.llm.embedding_model = ""
    config.llm.embedding_api_key = ""
    config.server.jwt_secret = "test-secret"
    config.sync.scheduler_enabled = False
    config.sync.worker_enabled = False
    return config


@pytest.fixture
def settings(config) -> ModelSettings:
    return ModelSettings(config, DefaultRuntimeProvider())


def _draft(model: str, key: str | None) -> CandidateDraft:
    return CandidateDraft(provider="openai_compatible", endpoint=ENDPOINT, model_id=model, api_key=key)


async def _candidate_b(db: Database, settings: ModelSettings) -> None:
    """Save and validate embed-b, which waits for a rebuild."""
    await settings.save_candidate(db, "embedding", _draft("embed-b", KEY_B))
    outcome = await settings.validate_candidate(db, "embedding")
    assert (outcome.promoted, outcome.reindex_required) == (False, True)


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


async def test_a_reindex_without_an_embedding_model_is_refused(db, config, settings, models) -> None:
    app = create_admin_app(db=db, config=config)

    async with _client(app) as client:
        response = await client.post(f"{API}/vector-index/reindex")
        status = (await client.get(f"{API}/vector-index")).json()

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "embedding_not_validated"
    assert status == {
        "status": "not_configured",
        "reindex_required": False,
        "serves_search": False,
        "reindex_target": None,
        "index": None,
        "reindex": None,
    }


def test_the_default_provider_manages_the_index_of_a_sqlite_database_only(db, config) -> None:
    provider = DefaultRuntimeProvider()

    class AnotherStore:
        """A workspace store that is not the SQLite database."""

    assert provider.vector_indexes(db, config) is not None
    assert provider.vector_indexes(AnotherStore(), config) is None
    assert runtime.vector_indexes(provider, AnotherStore(), config) is None
    assert runtime.first_index_settler(provider, AnotherStore(), config) is None


class _PassageOnlyProvider(DefaultRuntimeProvider):
    """A composition root whose edition registers the passage corpus alone, as one without Memories does."""

    def vector_indexes(self, db, config):
        return vector_indexes.VectorIndexes(db, config.storage.chroma_path, [vector_indexes.PassageVectorCorpus(db)])


async def test_an_index_holds_a_collection_only_for_the_corpora_its_edition_registers(db, config, models) -> None:
    settings = ModelSettings(config, _PassageOnlyProvider())
    await settings.save_candidate(db, "embedding", _draft("embed-a", KEY_A))
    assert (await settings.validate_candidate(db, "embedding")).promoted is True
    first = await db.get_active_vector_index()
    assert list(first["collections"]) == [PASSAGE_CORPUS]
    await _passages_of_a_page(db)
    await _candidate_b(db, settings)
    reported: list[tuple[str, int, int]] = []

    finished = await settings.run_reindex(db, progress=lambda *step: reported.append(step))

    assert finished["state"] == "active"
    assert list(finished["collections"]) == [PASSAGE_CORPUS]
    assert finished["collections"][PASSAGE_CORPUS]["vector_count"] == 2
    assert {corpus for corpus, _indexed, _total in reported} == {PASSAGE_CORPUS}
    indexes = settings._indexes(db)
    assert await indexes.in_use(MEMORY_CORPUS) is None
    assert (await indexes.in_use(PASSAGE_CORPUS)).fingerprint == PROFILE_B.fingerprint


async def test_a_vector_index_takes_each_corpus_once(db, config) -> None:
    passages = vector_indexes.PassageVectorCorpus(db)

    with pytest.raises(ValueError):
        vector_indexes.VectorIndexes(db, config.storage.chroma_path, [passages, passages])


