"""The decision model setting and the registry of Decision tasks that passed their evaluation."""
from __future__ import annotations
from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace
import pytest
from apive.config import AppConfig
from apive.llm import decision_model
from apive.llm.decision_model import EVALUATED_DECISION_TASKS, DecisionTask, decision_task_model
from apive.llm.structured import StructuredLlmConfig
from tests.support.memory_schema_fixture import MemoryStructuredClient
from apive.runtime import DefaultRuntimeProvider, resolve_models
from tests.storage.test_memory_relation_classifier import (
    _Client as RelationClient,
)
from tests.storage.test_entity_resolver import (
    EntityClient,
)
MAIN_MODEL = "gateway/main-model"
DECISION_MODEL = "gateway/decision-model"
TASK = DecisionTask("fixture_task", "fixture-task-v2")
OLD_CONTRACT_VERSION = "fixture-task-v1"
def register(monkeypatch, entries: dict[str, str]) -> None:
    monkeypatch.setattr(decision_model, "EVALUATED_DECISION_TASKS", MappingProxyType(entries))


def test_no_task_has_passed_its_decision_evaluation() -> None:
    assert dict(EVALUATED_DECISION_TASKS) == {}


@pytest.mark.parametrize(
    ("configured", "registered", "expected"),
    [
        pytest.param(None, {}, MAIN_MODEL, id="unset"),
        pytest.param(None, {TASK.name: TASK.contract_version}, MAIN_MODEL, id="unset-registered"),
        pytest.param(DECISION_MODEL, {}, MAIN_MODEL, id="set-unregistered"),
        pytest.param(DECISION_MODEL, {TASK.name: TASK.contract_version}, DECISION_MODEL, id="set-registered"),
        pytest.param(DECISION_MODEL, {TASK.name: OLD_CONTRACT_VERSION}, MAIN_MODEL, id="set-old-contract"),
    ],
)
def test_a_task_uses_the_decision_model_only_when_set_and_registered_at_its_contract_version(
    monkeypatch, configured, registered, expected,
) -> None:
    register(monkeypatch, registered)
    client = MemoryStructuredClient(StructuredLlmConfig(
        model=MAIN_MODEL, base_url=None, api_key=None, timeout_s=1.0, decision_model=configured,
    ))

    assert decision_task_model(client, TASK, MAIN_MODEL) == expected


def test_a_client_that_names_no_decision_model_keeps_the_callers_model(monkeypatch) -> None:
    register(monkeypatch, {TASK.name: TASK.contract_version})

    assert decision_task_model(object(), TASK, MAIN_MODEL) == MAIN_MODEL
    assert decision_task_model(SimpleNamespace(decision_model=""), TASK, None) is None


def test_decision_model_setting_is_empty_by_default_and_read_from_the_environment(monkeypatch) -> None:
    monkeypatch.delenv("APIVE_DECISION_MODEL", raising=False)
    assert AppConfig().llm.decision_model == ""

    monkeypatch.setenv("APIVE_DECISION_MODEL", DECISION_MODEL)
    assert AppConfig().llm.decision_model == DECISION_MODEL


class _NoStoredBindings:
    async def get_model_binding(self, kind, slot):
        return None


def _generation_environment(monkeypatch, model: str) -> None:
    monkeypatch.setenv("APIVE_ENRICHMENT_MODEL", model)
    monkeypatch.setenv("APIVE_ENRICHMENT_BASE_URL", "")
    monkeypatch.setenv("APIVE_ENRICHMENT_API_KEY", "fixture-key")


@pytest.mark.asyncio
async def test_the_decision_model_comes_from_the_environment_and_shares_the_generation_route(monkeypatch) -> None:
    monkeypatch.setenv("APIVE_DECISION_MODEL", DECISION_MODEL)
    _generation_environment(monkeypatch, MAIN_MODEL)

    models = await resolve_models(_NoStoredBindings(), AppConfig())
    client = DefaultRuntimeProvider().build_structured_llm_client(models, max_concurrent=1)

    assert models.generation_route == MAIN_MODEL
    assert models.decision_route == DECISION_MODEL
    assert client.config.model == MAIN_MODEL
    assert client.decision_model == DECISION_MODEL


@pytest.mark.asyncio
async def test_the_decision_model_is_a_model_id_of_the_generation_provider(monkeypatch) -> None:
    monkeypatch.setenv("APIVE_DECISION_MODEL", "claude-haiku")
    _generation_environment(monkeypatch, "claude-sonnet")

    models = await resolve_models(_NoStoredBindings(), AppConfig())

    assert models.generation_route == "anthropic/claude-sonnet"
    assert models.decision_route == "anthropic/claude-haiku"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("generation_model", "decision_setting", "decision_route"),
    [
        ("claude-sonnet", "anthropic/claude-haiku", "anthropic/claude-haiku"),
        ("claude-sonnet", "anthropic/anthropic/claude-haiku", "anthropic/anthropic/claude-haiku"),
        ("claude-sonnet", "vendor/claude-haiku", "anthropic/vendor/claude-haiku"),
    ],
    ids=["own_route", "model_id_that_starts_with_the_prefix", "slashed_model_id"],
)
async def test_a_decision_model_written_as_a_route_of_the_generation_provider_is_that_route(
    monkeypatch, generation_model, decision_setting, decision_route
) -> None:
    monkeypatch.setenv("APIVE_DECISION_MODEL", decision_setting)
    _generation_environment(monkeypatch, generation_model)

    models = await resolve_models(_NoStoredBindings(), AppConfig())
    client = DefaultRuntimeProvider().build_structured_llm_client(models, max_concurrent=1)

    assert models.generation_route == f"anthropic/{generation_model}"
    assert models.decision_route == decision_route
    assert client.decision_model == decision_route


@pytest.mark.asyncio
async def test_a_decision_model_the_generation_provider_cannot_route_is_left_out(monkeypatch) -> None:
    monkeypatch.setenv("APIVE_DECISION_MODEL", "not-a-route")
    _generation_environment(monkeypatch, MAIN_MODEL)

    models = await resolve_models(_NoStoredBindings(), AppConfig())

    assert models.decision_route is None


@pytest.mark.asyncio
async def test_unset_decision_model_builds_a_client_that_runs_every_task_on_the_main_model(monkeypatch) -> None:
    monkeypatch.delenv("APIVE_DECISION_MODEL", raising=False)
    _generation_environment(monkeypatch, MAIN_MODEL)

    models = await resolve_models(_NoStoredBindings(), AppConfig())
    client = DefaultRuntimeProvider().build_structured_llm_client(models, max_concurrent=1)

    assert client.decision_model is None


@dataclass
class DecisionRelationClient(RelationClient):
    decision_model: str = DECISION_MODEL

    def __post_init__(self):
        self.models = []

    async def classify_relation_candidates(self, prompt, *, model=None):
        self.models.append(model)
        return await super().classify_relation_candidates(prompt, model=model)


@dataclass
class DecisionEntityClient(EntityClient):
    decision_model: str = DECISION_MODEL
    models: list[str | None] = field(default_factory=list)

    async def validate_entity_batch(self, prompt, *, model):
        self.models.append(model)
        return await super().validate_entity_batch(prompt, model=model)


def test_decision_model_capacity_resolves_for_its_own_route(monkeypatch) -> None:
    capacities = {
        MAIN_MODEL: {"max_input_tokens": 200_000, "max_output_tokens": 64_000},
        DECISION_MODEL: {"max_input_tokens": 100_000, "max_output_tokens": 8_000},
    }
    monkeypatch.setattr("apive.llm.request_budget.litellm.get_model_info", lambda model: capacities[model])
    client = MemoryStructuredClient(StructuredLlmConfig(
        model=MAIN_MODEL, base_url=None, api_key=None, timeout_s=1.0, decision_model=DECISION_MODEL,
    ))

    assert client.request_budget(DECISION_MODEL).output_limit == capacities[DECISION_MODEL]["max_output_tokens"]
    assert client.request_budget().output_limit == capacities[MAIN_MODEL]["max_output_tokens"]
    assert client.input_policy_identity_for(DECISION_MODEL) != client.input_policy_identity


class _Message:
    def __init__(self, content):
        self.content = content


class _Choice:
    def __init__(self, content):
        self.message = _Message(content)


class _Completion:
    def __init__(self, content):
        self.choices = [_Choice(content)]


@pytest.mark.asyncio
async def test_decision_model_calls_use_their_own_schema_transport_and_report_their_model(monkeypatch) -> None:
    calls = []

    async def fake_acompletion(**kwargs):
        calls.append(kwargs)
        return _Completion('{"decisions":[]}')

    monkeypatch.setattr("apive.llm.structured.litellm.acompletion", fake_acompletion)
    monkeypatch.setattr("apive.llm.structured.litellm.supports_response_schema", lambda **_kwargs: False)
    telemetry = []
    client = MemoryStructuredClient(
        StructuredLlmConfig(
            model=MAIN_MODEL, base_url=None, api_key=None, timeout_s=1.0,
            decision_model=DECISION_MODEL, decision_native_schema_transport="json_schema_response_format",
        ),
        telemetry_sink=telemetry.append,
    )

    await client.classify_relation_candidates("classify", model=DECISION_MODEL)
    await client.classify_relation_candidates("classify")

    assert [call["model"] for call in calls] == [DECISION_MODEL, MAIN_MODEL]
    assert calls[0]["response_format"]["type"] == "json_schema"
    assert "response_format" not in calls[1]
    assert [item.model for item in telemetry] == [DECISION_MODEL, MAIN_MODEL]


