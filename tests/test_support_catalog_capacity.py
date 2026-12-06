"""Model-wire and real request-budget boundaries; no provider or source writes."""
from tests.evidence_display_fixture import (
    evidence_displays,
)
import json
import pytest
from apive.llm.structured import (
    LiteLlmStructuredClient, StructuredLlmConfig, StructuredLlmError,
    SupportAssessmentWireResponse,
)
@pytest.mark.asyncio
@pytest.mark.parametrize('signal', ['length', 'max_tokens', 'refusal', 'stop_max_tokens'])
async def test_valid_support_json_with_incomplete_transport_is_rejected(monkeypatch, signal):
    from tests.test_structured_llm import CompletionResponse, set_native_schema_support
    response = CompletionResponse(json.dumps({'results': [{
        'work_id': 'WRK-0000', 'status': 'supported', 'primary_ref': 'PRM-0001',
        'required_refs': [],
     "evidence_displays": evidence_displays('PRM-0001', [])}]}))
    if signal == 'refusal':
        response.choices[0].message.refusal = 'refused'
    elif signal == 'stop_max_tokens':
        response.choices[0].stop_reason = 'max_tokens'
    else:
        response.choices[0].finish_reason = signal
    async def completion(**kwargs):
        return response
    monkeypatch.setattr('apive.llm.structured.litellm.acompletion', completion)
    set_native_schema_support(monkeypatch, True)
    client = LiteLlmStructuredClient(StructuredLlmConfig(
        model='gpt-4o', base_url=None, api_key=None, timeout_s=10, num_retries=0))
    with pytest.raises(StructuredLlmError):
        await client.evaluate_revision_work('fixture', response_format=SupportAssessmentWireResponse)


