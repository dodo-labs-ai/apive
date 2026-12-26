"""Changing the embedding model rebuilds the vector index, from the server or the command line."""
from __future__ import annotations
import asyncio

import httpx
import pytest
from click.testing import CliRunner
from rich.console import Console
from apive import runtime
from apive.config import AppConfig
from apive.llm.bindings import resolve_active_binding
from apive.retrieval import vector_indexes
from apive.server.model_settings import CandidateDraft, ModelSettings
from apive.runtime import DefaultRuntimeProvider
from apive.server.admin_api import create_admin_app
from apive.storage.vector_corpora import MEMORY_CORPUS, PASSAGE_CORPUS
from apive.storage.adapters.sqlite import SqlitePassageStore
from apive.sources.activity import SourceActivityKind
from apive.storage.database import Database
from apive.retrieval.vector_index import collection_name_for
from tests.support.source_passage_fixture import (
    page_projection,
)
from tests.storage.test_vector_index import (
    ENDPOINT,
    IDENTITY_A,
    IDENTITY_B,
    _collection_names,
    _config as _environment_config,
)
from tests.support.vector_index_fixture import (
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
        "rebuild_drops": [],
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


# -- The command line ------------------------------------------------------------------


async def _installation(db: Database, settings: ModelSettings) -> None:
    """An installation whose embedding model is embed-a, with the two passages of a page in its index."""
    await settings.save_candidate(db, "embedding", _draft("embed-a", KEY_A))
    assert (await settings.validate_candidate(db, "embedding")).promoted is True
    await _passages_of_a_page(db)


async def _active_route(db: Database, config: AppConfig) -> str:
    return (await resolve_active_binding(db, config, "embedding")).route


def _cli(config: AppConfig, monkeypatch, *arguments: str, embedding_model: str = ""):
    from apive.main import cli

    monkeypatch.setenv("APIVE_BASE_DIR", str(config.base_dir))
    monkeypatch.setenv("APIVE_EMBEDDING_MODEL", embedding_model)
    monkeypatch.setenv("APIVE_EMBEDDING_BASE_URL", ENDPOINT if embedding_model else "")
    monkeypatch.setenv("APIVE_EMBEDDING_API_KEY", "embedding-key" if embedding_model else "")
    # A fixed width keeps tables and messages on one line whatever the terminal.
    monkeypatch.setattr("apive.main.console", Console(width=200))
    return CliRunner().invoke(cli, ["maintenance", "reindex", *arguments])


async def test_the_reindex_command_offers_the_rebuild_for_a_changed_environment_model(
    db, tmp_path, models, monkeypatch
) -> None:
    config = _environment_config(tmp_path)
    unchecked = await asyncio.to_thread(_cli, config, monkeypatch, "--check", embedding_model="embed-a")
    assert unchecked.exit_code == 0, unchecked.output
    assert "the embedding model has not passed a check yet" in unchecked.output
    # The first run checks embed-a, which settles the first index.
    await asyncio.to_thread(_cli, config, monkeypatch, "--apply", embedding_model="embed-a")
    assert (await db.get_active_vector_index())["fingerprint"] == PROFILE_A.fingerprint
    await _passages_of_a_page(db)
    asked = len(models.requests)

    check = await asyncio.to_thread(_cli, config, monkeypatch, "--check", embedding_model="embed-b")
    asked_by_the_check = len(models.requests) - asked
    applied = await asyncio.to_thread(_cli, config, monkeypatch, "--apply", embedding_model="embed-b")

    assert check.exit_code == 0, check.output
    assert "reindex required" in check.output
    assert "the embedding model in use" in check.output
    assert "no rebuild can start" not in check.output
    assert "maintenance reindex --apply" in check.output
    assert asked_by_the_check == 0
    assert applied.exit_code == 0, applied.output
    assert f"2 passages in {collection_name_for(PASSAGE_CORPUS, PROFILE_B.fingerprint)}" in applied.output


async def test_the_reindex_command_checks_without_changing_anything(db, config, settings, models, monkeypatch) -> None:
    await _installation(db, settings)
    await _candidate_b(db, settings)

    default = await asyncio.to_thread(_cli, config, monkeypatch)
    check = await asyncio.to_thread(_cli, config, monkeypatch, "--check")

    for result in (default, check):
        assert result.exit_code == 0, result.output
        assert "ready" in result.output
        assert collection_name_for(PASSAGE_CORPUS, PROFILE_A.fingerprint) in result.output
        assert "embed-a, 3 dimensions" in result.output
        assert "Source passages        │ 2" in result.output
        assert "memories" not in result.output.lower()
        assert "the embedding candidate that waits for the index" in result.output
        assert "maintenance reindex --apply" in result.output
    assert await db.get_latest_vector_reindex() is None
    assert await _active_route(db, config) == "openai/embed-a"
    assert KEY_A not in default.output and KEY_B not in default.output


async def test_the_reindex_command_applies_the_same_rebuild_as_the_server(db, config, settings, models, monkeypatch) -> None:
    await _installation(db, settings)
    await _candidate_b(db, settings)

    applied = await asyncio.to_thread(_cli, config, monkeypatch, "--apply")
    again = await asyncio.to_thread(_cli, config, monkeypatch, "--apply")

    assert applied.exit_code == 0, applied.output
    assert "2/2 passages embedded" in applied.output
    assert f"2 passages in {collection_name_for(PASSAGE_CORPUS, PROFILE_B.fingerprint)}" in applied.output
    assert await _active_route(db, config) == "openai/embed-b"
    assert (await db.get_active_vector_index())["fingerprint"] == PROFILE_B.fingerprint
    assert _collection_names(config.storage.chroma_path) == [collection_name_for(PASSAGE_CORPUS, PROFILE_B.fingerprint)]
    assert again.exit_code == 1, again.output
    assert "reindex_not_required" in again.output


async def test_the_reindex_command_reports_a_failed_rebuild_and_leaves_the_index_in_use(
    db, config, settings, models, monkeypatch
) -> None:
    await _installation(db, settings)
    await _candidate_b(db, settings)

    async def fail_the_rebuild(request: dict) -> None:
        if request["model"] == "openai/embed-b":
            raise Rejection("the key was revoked")

    models.before_answer = fail_the_rebuild

    failed = await asyncio.to_thread(_cli, config, monkeypatch, "--apply")

    assert failed.exit_code == 1, failed.output
    assert "The rebuild failed (authentication_failed)" in failed.output
    assert "run the command again" in failed.output
    assert (await db.get_active_vector_index())["fingerprint"] == PROFILE_A.fingerprint


async def test_the_reindex_command_does_not_start_while_a_source_is_syncing(
    db, config, settings, models, monkeypatch
) -> None:
    await _installation(db, settings)
    await _candidate_b(db, settings)
    await db.acquire_source_activity(activity_id="running-sync", source_id="src-1", kind=SourceActivityKind.SYNC)

    refused = await asyncio.to_thread(_cli, config, monkeypatch, "--apply")

    assert refused.exit_code == 1, refused.output
    assert "sync_in_progress" in refused.output
    assert await db.get_latest_vector_reindex() is None


async def _with_the_memory_collection_of_release_0_3(db: Database) -> None:
    """Give the index in use the Memory collection an index 0.3.0b1 built holds."""
    in_use = await db.get_active_vector_index()
    await db.db.execute(
        "INSERT INTO vector_index_collections (index_id, corpus, collection_name, item_count, vector_count)"
        " VALUES (?, ?, ?, 0, 0)",
        (in_use["id"], MEMORY_CORPUS, collection_name_for(MEMORY_CORPUS, in_use["fingerprint"])),
    )
    await db.db.commit()


async def test_a_rebuild_that_drops_the_memory_vectors_of_release_0_3_is_reported_and_applied_only_when_asked(
    db, config, settings, models, monkeypatch
) -> None:
    await _installation(db, settings)
    await _with_the_memory_collection_of_release_0_3(db)
    await _candidate_b(db, settings)

    assert (await settings.vector_index(db)).rebuild_drops == (MEMORY_CORPUS,)
    async with _client(create_admin_app(db=db, config=config)) as client:
        answer = await client.get(API)
    assert answer.json()["vector_index"]["rebuild_drops"] == [MEMORY_CORPUS]
    check = await asyncio.to_thread(_cli, config, monkeypatch)
    assert check.exit_code == 0, check.output
    assert "Apive 0.3.0b1 cannot open an index 0.4 rebuilt" in " ".join(check.output.split())
    refused = await asyncio.to_thread(_cli, config, monkeypatch, "--apply")
    assert refused.exit_code == 1, refused.output
    assert "--drop-earlier-vectors" in refused.output
    assert await db.get_latest_vector_reindex() is None

    applied = await asyncio.to_thread(_cli, config, monkeypatch, "--apply", "--drop-earlier-vectors")

    assert applied.exit_code == 0, applied.output
    assert list((await db.get_active_vector_index())["collections"]) == [PASSAGE_CORPUS]
    assert (await settings.vector_index(db)).rebuild_drops == ()


async def test_kept_index_survives_restart_and_return_to_original_profile(config, settings, models, monkeypatch):
    import json
    from apive.storage.recovery_points import RecoveryPoints

    def owner():
        return Database(config.storage.db_path, recovery_points=RecoveryPoints.for_config(config), exclusive_owner=True)

    db = owner()
    await db.connect()
    try:
        await _installation(db, settings)
        await _candidate_b(db, settings)
        await settings.vector_index(db, count_vectors=True)
        first = await db.get_active_vector_index()
        original = first["collections"][PASSAGE_CORPUS]["collection_name"]
    finally:
        await db.close()
    applied = await asyncio.to_thread(_cli, config, monkeypatch, "--apply", "--keep-previous-index")
    assert applied.exit_code == 0, applied.output
    manifest = json.loads((config.base_dir / "manifest.json").read_text())
    assert manifest["generation"] == 2 and manifest["embedding_profile"] == PROFILE_B.fields()
    assert manifest["retained_index_ids"] == [first["id"]]
    db = owner()
    await db.connect()
    try:
        await settings.prepare_vector_index(db)
        assert original in _collection_names(config.storage.chroma_path)
        await settings.save_candidate(db, "embedding", _draft("embed-a", KEY_A))
        assert (await settings.validate_candidate(db, "embedding")).reindex_required
        active = await settings.run_reindex(db)
        assert active["state"] == "active" and active["fingerprint"] == PROFILE_A.fingerprint
        assert active["collections"][PASSAGE_CORPUS]["collection_name"] != original
        assert original in _collection_names(config.storage.chroma_path)
    finally:
        await db.close()


async def test_manifest_io_error_rolls_back_the_rebuild(db, config, settings, models, monkeypatch):
    await _installation(db, settings)
    await _candidate_b(db, settings)

    async def fail(**options):
        assert options["increment_generation"]
        raise OSError("no space")

    monkeypatch.setattr(db, "commit_manifest", fail)
    result = await settings.run_reindex(db)
    assert result["state"] == "failed"
    assert (await db.get_active_vector_index())["fingerprint"] == PROFILE_A.fingerprint
    assert await _active_route(db, config) == "openai/embed-a"
