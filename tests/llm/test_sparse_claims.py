"""Sparse catalog contract: explicit edges, omission, and candidate completeness."""
from tests.support.memory_schema_fixture import MemoryStructuredClient
import pytest
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("finish", "error_code"),
    [("length", "output_truncated"), ("max_tokens", "output_truncated"), ("content_filter", "claim_response_incomplete")],
)
async def test_valid_json_with_incomplete_finish_is_not_empty_success(monkeypatch, finish, error_code):
    from apive.llm.structured import StructuredLlmConfig, StructuredLlmError
    from tests.llm.test_structured_llm import CompletionResponse
    async def provider(**kwargs):
        response = CompletionResponse('{"results":[]}')
        response.choices[0].finish_reason = finish
        return response
    monkeypatch.setattr("apive.llm.structured.litellm.acompletion", provider)
    client = MemoryStructuredClient(StructuredLlmConfig(model="openai/gpt-4o-mini", api_key="fixture", base_url=None,
        timeout_s=5, num_retries=0, native_schema_transport="response_format"))
    with pytest.raises(StructuredLlmError) as caught:
        await client.assess_claim_revisions("fixture")
    assert caught.value.error_code == error_code


