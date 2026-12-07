"""The Memory vector index belongs to one Embedding Profile, and only its model's vectors reach it."""
from __future__ import annotations
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import chromadb
import pytest
from apive.config import AppConfig
from apive.llm.bindings import (
    ModelBinding,
    ValidationResult,
    build_binding,
    embedding_identity,
    embedding_profile,
)
from apive.llm.embedding import (
    EmbeddingIndexMismatch,
    EmbeddingRuntime,
    EmbeddingSettings,
    embed_documents_for_index,
    embed_query_for_index,
)
from apive.llm.embedding_profile import EmbeddingIdentity, EmbeddingProfile
from apive.server.model_settings import ModelSettings
from apive.retrieval.vector_index import (
    create_index_collection,
    delete_index_collection,
    index_collections,
    open_vector_index,
)
from apive.runtime import DefaultRuntimeProvider
from apive.storage.adapters.sqlite import SqliteVectorStore
from apive.storage.vector_corpora import MEMORY_CORPUS, PASSAGE_CORPUS, collection_name_for
from apive.storage.database import Database
from apive.storage.vector_index_errors import NoVectorIndex
from tests.support.embedding_fixture import (
    embedding_invocation,
    texts_transport,
)
from tests.support.vector_index_fixture import (
    EmbeddingModels,
)
ENDPOINT = "https://embed.example.test/v1"
IDENTITY_A = EmbeddingIdentity(provider="openai_compatible", route="openai/embed-a", endpoint=ENDPOINT, model_id="embed-a")
IDENTITY_B = EmbeddingIdentity(provider="openai_compatible", route="openai/embed-b", endpoint=ENDPOINT, model_id="embed-b")
@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "index.db"))
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def models(monkeypatch) -> EmbeddingModels:
    return EmbeddingModels(monkeypatch, **{"embed-a": 3, "embed-b": 4, "embed-c": 3})


def _config(tmp_path: Path, model: str = "embed-a") -> AppConfig:
    config = AppConfig(base_dir=tmp_path / "mem")
    config.llm.enrichment_api_key = ""
    config.llm.embedding_model = model
    config.llm.embedding_base_url = ENDPOINT
    config.llm.embedding_api_key = "embedding-key"
    config.server.jwt_secret = "test-secret"
    config.sync.scheduler_enabled = False
    config.sync.worker_enabled = False
    return config


def _stored_vectors(chroma_path: str, name: str) -> dict[str, list[float]]:
    collection = chromadb.PersistentClient(path=chroma_path).get_collection(name)
    stored = collection.get(include=["embeddings"])
    return {
        record_id: [round(float(value), 4) for value in vector]
        for record_id, vector in zip(stored["ids"], stored["embeddings"])
    }


def _collection_names(chroma_path: str) -> list[str]:
    return sorted(collection.name for collection in chromadb.PersistentClient(path=chroma_path).list_collections())


def test_a_profile_is_identified_by_its_six_fields() -> None:
    profile = IDENTITY_A.profile(3)

    assert profile.fields() == {
        "provider": "openai_compatible",
        "route": "openai/embed-a",
        "endpoint": ENDPOINT,
        "model_id": "embed-a",
        "requested_dimensions": None,
        "dimension": 3,
    }
    assert profile.fingerprint == IDENTITY_A.profile(3).fingerprint
    assert EmbeddingProfile.from_fields(profile.fields()) == profile


@pytest.mark.parametrize(
    "other",
    [
        EmbeddingIdentity("openai", "openai/embed-a", ENDPOINT, "embed-a").profile(3),
        EmbeddingIdentity("openai_compatible", "ollama/embed-a", ENDPOINT, "embed-a").profile(3),
        EmbeddingIdentity("openai_compatible", "openai/embed-a", "https://other.example.test/v1", "embed-a").profile(3),
        EmbeddingIdentity("openai_compatible", "openai/embed-a", ENDPOINT, "embed-A").profile(3),
        EmbeddingIdentity("openai_compatible", "openai/embed-a", ENDPOINT, "embed-a", 3).profile(3),
        IDENTITY_A.profile(4),
    ],
    ids=["provider", "route", "endpoint", "model", "requested_dimensions", "observed_dimension"],
)
def test_every_field_of_a_profile_changes_its_fingerprint(other: EmbeddingProfile) -> None:
    assert other.fingerprint != IDENTITY_A.profile(3).fingerprint


def _binding_at(endpoint: str) -> ModelBinding:
    return build_binding(
        kind="embedding",
        provider="openai_compatible",
        endpoint=endpoint,
        model_id="embed-a",
        secret_ref="secret:one",
        config_source="settings",
    )


@pytest.mark.parametrize(
    "written",
    ["https://Embed.Example.Test/v1", "HTTPS://embed.example.test:443/v1", "https://embed.example.test./v1/"],
    ids=["host_case", "scheme_case_and_default_port", "trailing_dot_and_slash"],
)
def test_an_endpoint_written_another_way_is_the_same_vector_space(written: str) -> None:
    assert embedding_identity(_binding_at(written)) == IDENTITY_A


@pytest.mark.parametrize(
    "written",
    ["https://embed.example.test/V1", "https://embed.example.test:8443/v1", "http://embed.example.test/v1"],
    ids=["path_case", "port", "scheme"],
)
def test_another_address_is_another_vector_space(written: str) -> None:
    identity = embedding_identity(_binding_at(written))

    assert identity.endpoint == written
    assert identity.profile(3).fingerprint != IDENTITY_A.profile(3).fingerprint


def test_a_binding_has_a_profile_only_while_a_passed_check_vouches_for_it() -> None:
    binding = build_binding(
        kind="embedding",
        provider="openai_compatible",
        endpoint=ENDPOINT,
        model_id="embed-a",
        secret_ref="secret:one",
        config_source="settings",
    )
    passed = ValidationResult(
        checked_at="2026-10-14T00:00:00+00:00",
        digest=binding.digest,
        facts={"dimension": 3, "provider_model": "reported-by-a-gateway"},
    )
    failed = ValidationResult(checked_at=passed.checked_at, digest=binding.digest, error_code="timeout")
    stale = ValidationResult(checked_at=passed.checked_at, digest="another-digest", facts={"dimension": 3})

    assert embedding_profile(binding) is None
    assert embedding_profile(replace(binding, validation=failed)) is None
    assert embedding_profile(replace(binding, validation=stale)) is None
    profile = embedding_profile(replace(binding, validation=passed))
    assert profile == embedding_identity(binding).profile(3)
    assert profile.fingerprint == IDENTITY_A.profile(3).fingerprint
    assert "reported-by-a-gateway" not in str(profile.fields())


@pytest.mark.parametrize(
    ("identity", "dimension", "calibrated"),
    [
        (EmbeddingIdentity("openai", "openai/text-embedding-3-small", "https://api.openai.com/v1", "text-embedding-3-small"), 1536, True),
        (EmbeddingIdentity("openai", "openai/text-embedding-3-small", "https://api.openai.com/v1", "text-embedding-3-small", 512), 512, False),
        (EmbeddingIdentity("openai", "openai/text-embedding-3-large", "https://api.openai.com/v1", "text-embedding-3-large"), 3072, False),
        (EmbeddingIdentity("ollama", "ollama/nomic-embed-text", "http://localhost:11434", "nomic-embed-text"), 768, False),
    ],
    ids=["calibrated_model", "shortened", "another_openai_model", "local_model"],
)
def test_a_profile_says_whether_the_similarity_thresholds_were_tuned_on_its_model(identity, dimension, calibrated) -> None:
    assert identity.profile(dimension).thresholds_calibrated is calibrated


def _record(profile: EmbeddingProfile, *, index_id: str, adopted: bool = False) -> dict:
    return {
        "id": index_id,
        "fingerprint": profile.fingerprint,
        "adopted": adopted,
        "dimension": profile.dimension,
        "profile": profile.fields(),
        "collections": index_collections(profile.fingerprint, (MEMORY_CORPUS, PASSAGE_CORPUS), adopted=adopted),
    }


async def test_an_installation_has_at_most_one_index_in_use(db) -> None:
    first = IDENTITY_A.profile(3)

    assert await db.get_active_vector_index() is None
    assert await db.record_active_vector_index(_record(first, index_id="first")) is True
    assert await db.record_active_vector_index(_record(IDENTITY_B.profile(4), index_id="second")) is False

    in_use = await db.get_active_vector_index()
    assert (in_use["id"], in_use["fingerprint"], in_use["collections"][MEMORY_CORPUS]["collection_name"]) == ("first", first.fingerprint, collection_name_for(MEMORY_CORPUS, first.fingerprint))
    assert (in_use["state"], in_use["adopted"], in_use["dimension"]) == ("active", False, 3)
    assert in_use["profile"] == first.fields()
    assert in_use["activated_at"] is not None
    with sqlite3.connect(db.db_path) as raw, pytest.raises(sqlite3.IntegrityError):
        raw.execute(
            """INSERT INTO vector_indexes (id, fingerprint, state, dimension, created_at)
               VALUES ('forced', 'f', 'active', 3, '2026-10-14T00:00:00+00:00')"""
        )


async def test_the_migration_adds_the_index_table_to_a_database_that_has_none(tmp_path) -> None:
    database = Database(str(tmp_path / "earlier.db"))
    await database.connect()
    await database.db.execute("DROP TABLE vector_indexes")
    await database.db.execute("DELETE FROM schema_migrations WHERE version = 114")
    await database.db.commit()
    await database.close()

    reopened = Database(str(tmp_path / "earlier.db"))
    await reopened.connect()
    try:
        assert await reopened.get_active_vector_index() is None
        with sqlite3.connect(reopened.db_path) as raw:
            applied = raw.execute("SELECT description FROM schema_migrations WHERE version = 114").fetchone()
        assert applied == ("Record each Memory vector index with the fingerprint it was built with",)
    finally:
        await reopened.close()


class _PagedVectors:
    """A collection that hands out its vectors a page at a time."""

    def __init__(self, vectors: list[list[float]]) -> None:
        self._vectors = vectors

    def get(self, *, include, limit, offset):
        page = self._vectors[offset : offset + limit]
        return {"ids": [f"mem-{offset + index}" for index in range(len(page))], "embeddings": page}


def test_deleting_an_index_collection_removes_its_vector_files(tmp_path) -> None:
    chroma_path = str(tmp_path / "chroma")
    kept = create_index_collection(chroma_path, "memories-kept")
    kept.upsert(ids=["mem-kept"], embeddings=[[1.0, 0.0, 0.0]])
    kept_files = {entry.name for entry in Path(chroma_path).iterdir() if entry.is_dir()}
    dropped = create_index_collection(chroma_path, "memories-dropped")
    dropped.upsert(ids=["mem-1", "mem-2"], embeddings=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
    assert len({entry.name for entry in Path(chroma_path).iterdir() if entry.is_dir()}) == 2

    delete_index_collection(chroma_path, "memories-dropped")
    delete_index_collection(chroma_path, "memories-never-created")

    assert {entry.name for entry in Path(chroma_path).iterdir() if entry.is_dir()} == kept_files
    assert _collection_names(chroma_path) == ["memories-kept"]
    assert _stored_vectors(chroma_path, "memories-kept") == {"mem-kept": [1.0, 0.0, 0.0]}
    # The name is free again, and a collection made under it starts empty.
    again = create_index_collection(chroma_path, "memories-dropped")
    again.upsert(ids=["mem-3"], embeddings=[[0.0, 0.0, 1.0]])
    assert again.query(query_embeddings=[[0.0, 0.0, 1.0]], n_results=1)["ids"] == [["mem-3"]]


def test_verification_counts_the_vectors_and_those_of_the_declared_length_with_finite_values(monkeypatch) -> None:
    from apive.retrieval import vector_index

    monkeypatch.setattr(vector_index, "_VERIFY_PAGE_SIZE", 2)
    vectors = [
        [1.0, 2.0, 3.0],
        [1.0, 2.0],
        [1.0, float("nan"), 3.0],
        [1.0, float("inf"), 3.0],
        [0.0, 0.0, 0.0],
    ]

    assert vector_index.count_valid_vectors(_PagedVectors(vectors), dimension=3) == (5, 2)
    assert vector_index.count_valid_vectors(_PagedVectors([]), dimension=3) == (0, 0)


async def test_validating_the_active_model_settles_the_first_index(db, tmp_path, models) -> None:
    config = _config(tmp_path)
    settings = ModelSettings(config, DefaultRuntimeProvider())

    before = await settings.vector_index(db)
    await settings.validate_active(db, "embedding")
    after = await settings.vector_index(db)

    assert (before.status, before.in_use) == ("awaiting_validation", None)
    # With no vectors stored, the model's first answer leaves nothing to rebuild.
    assert (before.reindex_target, before.serves_search) == (None, False)
    assert (after.status, after.serves_search) == ("ready", True)
    assert after.in_use["fingerprint"] == IDENTITY_A.profile(3).fingerprint
    assert after.reindex_target is None


async def _with_pending_vector_work(db: Database, memory_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    await db.upsert_source("src-index", "confluence", "Index", "{}", access_policy="workspace", owner_user_id="dev")
    await db.db.execute(
        """INSERT INTO lifecycle_plans (
               id, reconciliation_scope_id, source_id, source_unit_id,
               target_unit_revision_id, status, payload_json, payload_hash, created_at
           ) VALUES ('plan-pending', 'scope-pending', 'src-index', 'unit-1', 'unitrev-1', 'applied', '{}', 'hash', ?)""",
        (now,),
    )
    await db.db.execute(
        """INSERT INTO lifecycle_vector_outbox (
               id, lifecycle_plan_id, memory_id, operation, status, created_at, updated_at
           ) VALUES ('task-pending', 'plan-pending', ?, 'upsert', 'pending', ?, ?)""",
        (memory_id, now, now),
    )
    await db.db.commit()


async def test_health_and_settings_say_a_reindex_is_required_for_another_model(db, tmp_path, models) -> None:
    config = _config(tmp_path)
    settings = ModelSettings(config, DefaultRuntimeProvider())
    await settings.validate_active(db, "embedding")
    assert (await settings.vector_index(db)).status == "ready"

    config.llm.embedding_model = "embed-c"
    not_checked = await settings.vector_index(db)
    await settings.validate_active(db, "embedding")
    checked = await settings.vector_index(db)

    # A model that has not answered yet is judged by its settings, so the rebuild is on offer at once.
    for view in (not_checked, checked):
        assert (view.status, view.reindex_target, view.serves_search) == ("reindex_required", "active", False)
    assert checked.in_use["fingerprint"] == IDENTITY_A.profile(3).fingerprint
    assert (await settings.health(db))["embedding"].vector_index == "reindex_required"


def _runtime(identity: EmbeddingIdentity | None, dimension: int, calls: list[list[str]] | None = None) -> EmbeddingRuntime:
    def embed(texts: list[str]) -> list[list[float]]:
        if calls is not None:
            calls.append(texts)
        return [[float(len(text))] * dimension for text in texts]

    return EmbeddingRuntime(
        EmbeddingSettings(invocation=embedding_invocation(), identity=identity),
        transport=texts_transport(embed),
    )


class _Collection:
    def __init__(self) -> None:
        self.vectors: dict[str, list[float]] = {}

    def upsert(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        self.vectors.update(zip(ids, embeddings))

    def get(self, **_kwargs):
        return {"ids": []}


async def test_a_runtime_knows_its_fingerprint_once_its_model_has_answered() -> None:
    embedding = _runtime(IDENTITY_A, 3)
    index = SqliteVectorStore(_Collection(), index_fingerprint=IDENTITY_A.profile(3).fingerprint)

    assert embedding.fingerprint is None
    assert embedding.embeds_for(IDENTITY_A.profile(3).fingerprint) is None
    vectors = await embed_documents_for_index(embedding, index, ["one"])

    assert vectors == [[3.0, 3.0, 3.0]]
    assert embedding.fingerprint == IDENTITY_A.profile(3).fingerprint
    assert embedding.embeds_for(IDENTITY_A.profile(3).fingerprint) is True
    assert embedding.embeds_for(IDENTITY_B.profile(3).fingerprint) is False


async def test_vectors_of_another_model_or_another_length_never_reach_an_index() -> None:
    index = SqliteVectorStore(_Collection(), index_fingerprint=IDENTITY_A.profile(3).fingerprint)
    another_model = _runtime(IDENTITY_B, 3)
    another_length = _runtime(IDENTITY_A, 4)
    unidentified = _runtime(None, 3)

    for embedding in (another_model, another_length, unidentified):
        with pytest.raises(EmbeddingIndexMismatch):
            await embed_documents_for_index(embedding, index, ["one"])
        with pytest.raises(EmbeddingIndexMismatch):
            await embed_query_for_index(embedding, index, "one")


async def test_an_index_that_records_no_fingerprint_takes_any_runtime() -> None:
    index = SqliteVectorStore(_Collection())

    assert await index.index_fingerprint() is None
    assert await embed_documents_for_index(_runtime(IDENTITY_B, 5), index, ["one"]) == [[3.0] * 5]
    assert await embed_query_for_index(_runtime(None, 2), index, "one") == [3.0, 3.0]


async def test_a_cached_vector_is_never_served_to_an_index_of_another_profile() -> None:
    calls: list[list[str]] = []
    embedding = _runtime(IDENTITY_A, 3, calls)
    own_index = SqliteVectorStore(_Collection(), index_fingerprint=IDENTITY_A.profile(3).fingerprint)
    other_index = SqliteVectorStore(_Collection(), index_fingerprint=IDENTITY_B.profile(3).fingerprint)

    await embed_query_for_index(embedding, own_index, "cached text")
    with pytest.raises(EmbeddingIndexMismatch):
        await embed_query_for_index(embedding, other_index, "cached text")
    with pytest.raises(EmbeddingIndexMismatch):
        await embed_documents_for_index(embedding, other_index, ["cached text"])

    assert await embed_query_for_index(embedding, own_index, "cached text") == [11.0, 11.0, 11.0]
    assert calls == [["cached text"]]


async def test_two_runtimes_never_share_a_cache() -> None:
    first_calls: list[list[str]] = []
    second_calls: list[list[str]] = []
    first = _runtime(IDENTITY_A, 3, first_calls)
    second = _runtime(IDENTITY_B, 4, second_calls)

    assert await first.embed_query("shared text") == [11.0] * 3
    assert await second.embed_query("shared text") == [11.0] * 4
    assert await first.embed_query("shared text") == [11.0] * 3

    assert (first_calls, second_calls) == ([["shared text"]], [["shared text"]])


async def test_a_store_with_no_index_in_use_reads_nothing_and_refuses_a_vector(db, tmp_path) -> None:
    async def no_index():
        return None

    store = SqliteVectorStore.of_index_in_use(no_index)

    assert await store.index_fingerprint() is None
    assert await store.open_collection() is None
    assert await store.get_record("mem-none") is None
    assert await store.query_many([[1.0]], [None], [None], 5) == [[]]
    await store.delete(["mem-none"])
    with pytest.raises(NoVectorIndex):
        await store.upsert(["mem-none"], [[1.0]], [{}])


async def test_a_database_opened_read_only_without_an_index_record_has_no_index_in_use(tmp_path) -> None:
    earlier = Database(str(tmp_path / "earlier.db"))
    await earlier.connect()
    await earlier.db.execute("DROP TABLE vector_indexes")
    await earlier.db.commit()
    await earlier.close()

    read_only = Database(str(tmp_path / "earlier.db"))
    await read_only.connect(run_migrations=False)
    try:
        assert await read_only.get_active_vector_index() is None
        assert await read_only.vector_reindex_running() is False
        assert await open_vector_index(read_only, str(tmp_path / "chroma"), MEMORY_CORPUS) is None
    finally:
        await read_only.close()


