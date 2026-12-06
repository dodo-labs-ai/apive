"""Compact transport retains exact Support coverage and evidence authority."""
from tests.evidence_display_fixture import (
    evidence_displays,
)
import json
import pytest
from pydantic import ValidationError
from apive.llm.structured import SupportAssessmentWireResponse
SUPPORTED = {
    'work_id': 'WRK-0001', 'status': 'supported', 'primary_ref': 'PRM-0002',
    'required_refs': ['REQ-0003'],
 "evidence_displays": evidence_displays('PRM-0002', ['REQ-0003'])}
CONTINUE = {
    'work_id': 'WRK-0001', 'status': 'continue',
    'witness_delta': {'support_witness_refs': ['PRM-0002'], 'opposing_witness_refs': ['REQ-0003']},
}
def row_schema():
    schema = SupportAssessmentWireResponse.model_json_schema()
    assert schema['properties']['results']['items'] == {'$ref': '#/$defs/SupportAssessmentWireRow'}
    return schema['$defs']['SupportAssessmentWireRow']


def test_every_status_answers_in_one_flat_row():
    row = row_schema()
    assert set(row['properties']) == {
        'work_id', 'status', 'witness_delta', 'primary_ref', 'required_refs', 'evidence_displays',
    }
    assert row['properties']['status']['enum'] == ['continue', 'supported', 'unsupported']
    assert row['additionalProperties'] is False
    with pytest.raises(ValidationError):
        SupportAssessmentWireResponse.model_validate({'results': [{**SUPPORTED, 'reason': 'A long explanation'}]})


def test_strict_transport_requires_every_row_field():
    from litellm.utils import type_to_response_format_param
    from apive.llm.structured import _native_schema_request_kwargs
    wire_format = type_to_response_format_param(SupportAssessmentWireResponse)['json_schema']
    row = wire_format['schema']['$defs']['SupportAssessmentWireRow']
    assert wire_format['strict'] is True and set(row['required']) == set(row['properties'])
    assert 'oneOf' not in json.dumps(wire_format)
    # An explicit wire contract sends the model's own schema: a closed row whose unused fields may be null.
    explicit = _native_schema_request_kwargs(SupportAssessmentWireResponse, 'json_schema_response_format')
    row = explicit['response_format']['json_schema']['schema']['$defs']['SupportAssessmentWireRow']
    assert row['additionalProperties'] is False and set(row['required']) == {'work_id', 'status'}
    assert {'type': 'null'} in row['properties']['primary_ref']['anyOf']


@pytest.mark.asyncio
async def test_live_client_contract_uses_compact_schema_and_rejects_truncated_json(monkeypatch):
    from apive.llm.structured import LiteLlmStructuredClient, StructuredLlmConfig, StructuredLlmError
    from tests.test_structured_llm import CompletionResponse, set_native_schema_support
    reply = CompletionResponse(json.dumps({'results': [{**SUPPORTED, 'required_refs': [],
        'evidence_displays': evidence_displays(SUPPORTED['primary_ref'])}]}))
    seen = []
    async def completion(**kwargs):
        seen.append(kwargs)
        return reply
    monkeypatch.setattr('apive.llm.structured.litellm.acompletion', completion)
    set_native_schema_support(monkeypatch, True)
    client = LiteLlmStructuredClient(StructuredLlmConfig(
        model='openai/gpt-4o', base_url=None, api_key=None, timeout_s=10, num_retries=0))
    result = await client.evaluate_revision_work('fixture', response_format=SupportAssessmentWireResponse)
    assert len(result.results) == 1 and 'reason' not in result.results[0].model_dump()
    assert len(seen) == 1
    reply.choices[0].finish_reason = 'length'
    with pytest.raises(StructuredLlmError):
        await client.evaluate_revision_work('fixture', response_format=SupportAssessmentWireResponse)


def _object_unions(schema):
    """Paths of every anyOf or oneOf that offers more than one object shape."""
    defs = schema.get('$defs', {})

    def is_object(branch):
        branch = defs[branch['$ref'].rsplit('/', 1)[-1]] if '$ref' in branch else branch
        return 'properties' in branch

    def walk(node, path):
        if isinstance(node, dict):
            for key in ('anyOf', 'oneOf'):
                if sum(is_object(branch) for branch in node.get(key, [])) > 1:
                    yield path
            for key, value in node.items():
                yield from walk(value, f'{path}/{key}')
        elif isinstance(node, list):
            for index, value in enumerate(node):
                yield from walk(value, f'{path}[{index}]')

    return list(walk(schema, ''))


def test_no_response_schema_asks_a_provider_to_choose_between_object_shapes():
    # Strict decoders on some OpenAI-compatible endpoints rarely reach every branch of
    # an object union, so a response row is one flat object and its decoder checks meaning.
    import inspect
    from pydantic import BaseModel
    from apive.llm import capability, structured
    responses = [
        model for module in (structured, capability) for name, model in inspect.getmembers(module, inspect.isclass)
        if issubclass(model, BaseModel) and model.__module__ == module.__name__ and name.endswith('Response')
    ]
    assert SupportAssessmentWireResponse in responses
    assert {model.__name__: _object_unions(model.model_json_schema()) for model in responses} == {
        model.__name__: [] for model in responses
    }


