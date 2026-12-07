"""Public delivery mechanics; fake replies do not establish image understanding."""
from io import BytesIO
from types import SimpleNamespace
from PIL import Image, ImageDraw
from pydantic import BaseModel
import pytest
from tests.support.memory_schema_fixture import MemoryStructuredClient
from apive.llm.structured import (
    StructuredLlmConfig,
)
MODEL = "litellm_proxy/team-claude-sonnet"
class Reply(BaseModel):
    answer: str


def client(transport=None, **options):
    limits = {"max_input_tokens": 1_000_000, "context_window_tokens": 1_000_000, "max_output_tokens": 64_000}
    return MemoryStructuredClient(StructuredLlmConfig(
        MODEL, None, None, 60, native_schema_transport="json_schema_response_format", **{**limits, **options},
    ), completion_transport=transport)


def edge_client(input_tokens, transport=None):
    """A client whose route holds exactly ``input_tokens`` of input when no correction room is kept."""
    return client(transport, max_input_tokens=input_tokens, input_budget_fraction=1.0)


def answering(calls, *replies):
    """A transport that answers with ``replies`` in turn, then with a valid reply."""
    async def transport(**kwargs):
        calls.append(kwargs)
        content = replies[len(calls) - 1] if len(calls) <= len(replies) else '{"answer":"yes"}'
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop",
                                                        message=SimpleNamespace(content=content))])
    return transport


def tall_png():
    """A PNG larger than one native view, with distinct pixels in every tile."""
    image = Image.new("RGB", (2040, 2410))
    draw = ImageDraw.Draw(image)
    for top in range(0, 2410, 10):
        for left in range(0, 2040, 10):
            draw.rectangle((left, top, left + 9, top + 9), fill=(left % 256, top % 256, (left + top) % 256))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_falsey_completion_transport_is_not_the_default_provider(monkeypatch):
    calls = []

    async def forbidden_default(**kwargs):
        raise AssertionError("explicit transport must not call the default provider")

    class FalseyTransport:
        def __bool__(self):
            return False

        async def __call__(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(
                finish_reason="stop", message=SimpleNamespace(content='{"answer":"fake-only"}'),
            )])

    # Defensive provider-boundary interception keeps a regression offline.
    monkeypatch.setattr("apive.llm.structured.litellm.acompletion", forbidden_default)
    response = await client(FalseyTransport()).evaluate_revision_work(
        "fixture prompt", response_format=Reply, model=MODEL,
    )
    assert response.answer == "fake-only" and len(calls) == 1


