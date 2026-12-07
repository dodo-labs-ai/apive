"""Tests for the entity resolution pipeline."""
from __future__ import annotations
from tests.support import store_access
import json
from dataclasses import dataclass
import pytest
from tests.support.memory_schema_fixture import EntityBatchValidationDecision, EntityBatchValidationResponse
from apive.models import EntityAlias, canonicalize_entity_name
from apive.storage.database import Database
from apive.storage.adapters.protocols import EntityResolutionScope, EntityUpsert
from tests.support.llm_fixture import (
    FixtureBudgetClient,
)
_SCOPE = EntityResolutionScope(access_context_hash="access-a")
@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "entity-resolution.db"))
    await database.connect()
    yield database
    await database.close()


class TestCanonicalizeEntityName:
    def test_lowercase(self):
        assert canonicalize_entity_name("PostgreSQL") == "postgresql"

    def test_strip_whitespace(self):
        assert canonicalize_entity_name("  pay-api  ") == "pay api"

    def test_collapse_spaces(self):
        assert canonicalize_entity_name("auth   service") == "auth service"

    def test_hyphen_to_space(self):
        """Hyphens normalize to spaces so 'pay-api' and 'pay api' match."""
        assert canonicalize_entity_name("pay-api") == "pay api"

    def test_underscore_to_space(self):
        """Underscores normalize to spaces."""
        assert canonicalize_entity_name("pay_api") == "pay api"

    def test_mixed_separators(self):
        """Hyphens, underscores, and spaces all become single space."""
        assert canonicalize_entity_name("some-name_test  thing") == "some name test thing"

    def test_all_variants_equal(self):
        """pay-api, pay_api, pay api all produce the same canonical form."""
        expected = "pay api"
        assert canonicalize_entity_name("pay-api") == expected
        assert canonicalize_entity_name("pay_api") == expected
        assert canonicalize_entity_name("pay api") == expected
        assert canonicalize_entity_name("  PAY-API  ") == expected

    def test_no_expansion(self):
        """Abbreviations are NOT expanded — alias table handles them at runtime."""
        assert canonicalize_entity_name("PG") == "pg"
        assert canonicalize_entity_name("K8s") == "k8s"
        assert canonicalize_entity_name("JS") == "js"

    def test_empty_string(self):
        assert canonicalize_entity_name("") == ""

    def test_whitespace_only(self):
        """Whitespace-only input produces empty string."""
        assert canonicalize_entity_name("   ") == ""

    def test_dots_preserved(self):
        """Dots pass through unchanged (not hyphens/underscores)."""
        assert canonicalize_entity_name("auth.service") == "auth.service"

    def test_slashes_preserved(self):
        """Slashes pass through unchanged."""
        assert canonicalize_entity_name("auth/service") == "auth/service"

    def test_special_chars_preserved(self):
        """Characters other than hyphens/underscores are not normalized."""
        assert canonicalize_entity_name("auth@v2") == "auth@v2"


def _cases(prompt: str) -> list[dict]:
    return json.loads(prompt.split("Cases:\n", 1)[1].split("\n\nReturn one decision", 1)[0])


def _mentions(*names: str) -> dict[str, tuple[str, ...]]:
    """Mentions whose referencing Memory text does not matter to the test."""

    return dict.fromkeys(names, ())


@dataclass
class EntityClient(FixtureBudgetClient):
    """Answers through ``respond``; ``max_cases`` limits how many mentions one request fits."""

    max_cases: int | None = None

    @property
    def calls(self) -> int:
        return len(self.prompts)

    def request_fits(self, prompt, **kwargs):
        return (self.max_cases is None or len(_cases(prompt)) <= self.max_cases) and super().request_fits(
            prompt, **kwargs,
        )

    async def validate_entity_batch(self, prompt, *, model):
        return await self.call(prompt, model=model)


def _fixed_client(decisions: list[EntityBatchValidationDecision]) -> EntityClient:
    return EntityClient(respond=lambda _prompt: _entity_batch_response(decisions))


def _sequenced_client(responses: list[list[EntityBatchValidationDecision]]) -> EntityClient:
    pending = list(responses)
    return EntityClient(respond=lambda _prompt: _entity_batch_response(pending.pop(0)))


def _match_first_candidate(prompt: str) -> EntityBatchValidationResponse:
    return _entity_batch_response(
        [
            EntityBatchValidationDecision(mention=case["mention"], matched_id=case["candidates"][0]["id"], confidence=0.99)
            for case in _cases(prompt)
        ]
    )


def _entity_batch_response(
    decisions: list[EntityBatchValidationDecision],
) -> EntityBatchValidationResponse:
    return EntityBatchValidationResponse(decisions=decisions)


@pytest.mark.asyncio
async def test_sqlite_entity_resolution_context_is_bounded_and_bulk(db):
    exact_id = await db.upsert_entity("apive", "Apive")
    candidate_id = await db.upsert_entity("payroll service", "Payroll Service")
    await db.insert_alias(
        alias="MF",
        alias_normalized="mf",
        canonical_id=exact_id,
        source="admin_manual",
    )

    context = await db.load_entity_resolution_context(
        ("apive", "mf", "pay service", "missing"),
        candidate_limit=2,
        scope=_SCOPE,
    )

    assert context.exact_matches["apive"].id == exact_id
    assert context.alias_matches["mf"].canonical_id == exact_id
    assert [item.id for item in context.candidates["pay service"]] == [candidate_id]
    assert context.candidates["missing"] == ()

    created = await db.upsert_entities((EntityUpsert("new component", "New Component"),))
    await db.insert_aliases(
        (
            EntityAlias(
                alias="NC",
                alias_normalized="nc",
                canonical_id=created["new component"],
                source="resolver_confirmed",
                access_context_hash=_SCOPE.access_context_hash,
            ),
        )
    )
    current_scope = await db.load_entity_resolution_context(
        ("nc",),
        candidate_limit=2,
        scope=_SCOPE,
    )
    assert current_scope.alias_matches["nc"].canonical_id == created["new component"]
    assert await store_access.get_entity_by_alias(db, "nc") is None

    await db.insert_aliases(
        (
            EntityAlias(
                alias="NC",
                alias_normalized="nc",
                canonical_id=created["new component"],
                source="resolver_confirmed",
                access_context_hash="access-b",
            ),
        )
    )
    alias_rows = await db.db.execute_fetchall(
        "SELECT access_context_hash FROM entity_aliases WHERE alias_normalized = ? ORDER BY access_context_hash",
        ("nc",),
    )
    assert [row["access_context_hash"] for row in alias_rows] == ["access-a", "access-b"]

    other_scope = await db.load_entity_resolution_context(
        ("nc",),
        candidate_limit=2,
        scope=EntityResolutionScope(access_context_hash="access-b"),
    )
    assert other_scope.alias_matches["nc"].canonical_id == created["new component"]


@pytest.mark.asyncio
async def test_sqlite_entity_context_preserves_tail_mentions_beyond_global_term_cap(db):
    mentions = tuple(f"service{index:02d} request" for index in range(12))
    for index in range(12):
        await db.upsert_entity(f"service{index:02d} canonical", f"Service {index:02d}")

    context = await db.load_entity_resolution_context(
        mentions,
        candidate_limit=2,
        scope=_SCOPE,
    )

    assert [entity.canonical_name for entity in context.candidates[mentions[-1]]] == [
        "service11 canonical"
    ]


