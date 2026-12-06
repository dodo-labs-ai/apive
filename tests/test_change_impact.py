"""Change Impact routing, request shape, OR merge and failure handling; fixture labels are not model-accuracy evidence."""
import json
import pytest
from pydantic import ValidationError
from apive.llm.structured import (
    ChangeImpactWireResponse,
    LiteLlmStructuredClient,
    StructuredLlmConfig,
    StructuredLlmError,
)
GLOBAL_SCOPE_RULE = '"this document" or "discontinued from a given date", is affected.'
def current_texts(data):
    return {row[0]: row[1] for row in data["current"]["fragments"]}


def changed_texts(data):
    texts = current_texts(data)
    return sorted(texts[ref] for ref in data["changed_refs"])


def impact_works(store):
    return [work for work in store.works.values() if work.kind == "change_impact"]


def test_wire_row_is_only_a_work_id_and_a_label_for_strict_transport():
    schema = ChangeImpactWireResponse.model_json_schema()
    row = schema["$defs"]["ChangeImpactWireResult"]
    assert set(row["properties"]) == set(row["required"]) == {"work_id", "impact"}
    assert row["additionalProperties"] is False
    assert row["properties"]["impact"]["enum"] == ["affected", "unaffected"]
    for invalid in ({"impact": "unknown"}, {"reason": "The note is unrelated."}):
        with pytest.raises(ValidationError):
            ChangeImpactWireResponse.model_validate(
                {"results": [{"work_id": "WRK-0000", "impact": "unaffected", **invalid}]}
            )


@pytest.mark.asyncio
async def test_refused_change_impact_reply_is_a_failure_not_a_label(monkeypatch):
    from tests.test_structured_llm import CompletionResponse, set_native_schema_support

    response = CompletionResponse(json.dumps({"results": [{"work_id": "WRK-0000", "impact": "unaffected"}]}))
    response.choices[0].message.refusal = "refused"

    async def completion(**kwargs):
        return response

    monkeypatch.setattr("apive.llm.structured.litellm.acompletion", completion)
    set_native_schema_support(monkeypatch, True)
    client = LiteLlmStructuredClient(StructuredLlmConfig(
        model="gpt-4o", base_url=None, api_key=None, timeout_s=10, num_retries=0))
    with pytest.raises(StructuredLlmError) as raised:
        await client.evaluate_revision_work("fixture", response_format=ChangeImpactWireResponse)
    assert raised.value.error_code == "change_impact_response_incomplete"


