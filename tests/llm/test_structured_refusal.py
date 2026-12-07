"""A schema names the error a refused reply fails with, and the core client honours it.

A judgment whose empty answer would read as "nothing found" declares
``refusal_error_code``; a reply the provider refused, by its finish reason or
by a ``refusal`` on its message, then fails with that code instead of parsing
as an empty answer. A schema without one parses the same reply.
"""

from __future__ import annotations

import inspect
from typing import ClassVar

import pytest
from pydantic import BaseModel

from apive.llm import capability, structured
from apive.llm.structured import LiteLlmStructuredClient, StructuredLlmConfig, StructuredLlmError, StructuredResponseModel
from tests.llm.test_structured_llm import CompletionResponse, set_native_schema_support


class _Judgment(StructuredResponseModel):
    refusal_error_code: ClassVar[str] = "judgment_response_incomplete"

    results: list[str]


class _PlainJudgment(BaseModel):
    """A plain pydantic schema declares the same class variable."""

    refusal_error_code: ClassVar[str] = "plain_judgment_response_incomplete"

    results: list[str]


class _Listing(StructuredResponseModel):
    results: list[str]


def _client(monkeypatch, *, finish_reason: str = "stop", refusal: str | None = None) -> LiteLlmStructuredClient:
    response = CompletionResponse('{"results":[]}')
    response.choices[0].finish_reason = finish_reason
    response.choices[0].message.refusal = refusal

    async def fake_acompletion(**_kwargs):
        return response

    monkeypatch.setattr("apive.llm.structured.litellm.acompletion", fake_acompletion)
    monkeypatch.setattr("apive.llm.structured.litellm.get_model_info", lambda *a, **k: {
        "max_input_tokens": 200000, "max_output_tokens": 64000,
    })
    set_native_schema_support(monkeypatch, True)
    return LiteLlmStructuredClient(StructuredLlmConfig(
        model="claude-sonnet-latest", base_url=None, api_key=None, timeout_s=1.0, num_retries=1,
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schema", "error_code"),
    [(_Judgment, "judgment_response_incomplete"), (_PlainJudgment, "plain_judgment_response_incomplete")],
)
@pytest.mark.parametrize(
    ("finish_reason", "refusal"),
    [("content_filter", None), ("refusal", None), ("stop", "I can't help with that.")],
)
async def test_a_refused_reply_fails_with_the_schemas_error(monkeypatch, schema, error_code, finish_reason, refusal):
    client = _client(monkeypatch, finish_reason=finish_reason, refusal=refusal)

    with pytest.raises(StructuredLlmError) as error:
        await client.answer_schema("prompt", response_format=schema)

    assert error.value.error_code == error_code


@pytest.mark.asyncio
async def test_a_schema_without_a_refusal_error_parses_the_same_reply(monkeypatch):
    client = _client(monkeypatch, finish_reason="stop", refusal="I can't help with that.")

    assert (await client.answer_schema("prompt", response_format=_Listing)).results == []


def _object_unions(schema: dict) -> list[str]:
    """Paths of every anyOf or oneOf that offers more than one object shape."""
    defs = schema.get("$defs", {})

    def is_object(branch: dict) -> bool:
        branch = defs[branch["$ref"].rsplit("/", 1)[-1]] if "$ref" in branch else branch
        return "properties" in branch

    def walk(node: object, path: str):
        if isinstance(node, dict):
            for key in ("anyOf", "oneOf"):
                if sum(is_object(branch) for branch in node.get(key, [])) > 1:
                    yield path
            for key, value in node.items():
                yield from walk(value, f"{path}/{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                yield from walk(value, f"{path}[{index}]")

    return list(walk(schema, ""))


def test_no_core_response_schema_asks_a_provider_to_choose_between_object_shapes():
    # Strict decoders on some OpenAI-compatible endpoints rarely reach every
    # branch of an object union, so a response row is one flat object.
    responses = [
        model
        for module in (structured, capability)
        for name, model in inspect.getmembers(module, inspect.isclass)
        if issubclass(model, BaseModel) and model.__module__ == module.__name__ and name.endswith("Response")
    ]

    assert {capability.CapabilityCheckResponse, capability.ImageReadingResponse} <= set(responses)
    assert {model.__name__: _object_unions(model.model_json_schema()) for model in responses} == {
        model.__name__: [] for model in responses
    }
