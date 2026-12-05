"""The adaptive in-flight limit of a model endpoint, and the Embedding Runtime's parallel requests under it."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from memforge.llm.embedding import EmbeddingRuntime, EmbeddingSettings
from memforge.llm.providers import ResolvedInvocation
from memforge.llm.request_concurrency import AdaptiveConcurrency, concurrency_for, is_throttling_status
from tests.embedding_fixture import embedding_response

_ENDPOINT = ResolvedInvocation(route="openai/embedding-model", api_base="https://embeddings.example.com/v1", api_key="k1")


def test_the_limit_starts_at_one_and_answers_raise_it_to_the_ceiling() -> None:
    limit = AdaptiveConcurrency(ceiling=4)
    assert limit.limit == 1

    grown = []
    for _ in range(12):
        limit.answered()
        grown.append(limit.limit)

    # One more request per round of ``limit`` answers, never past the ceiling.
    assert grown[:4] == [2, 2, 2, 3]
    assert max(grown) == 4 and grown[-1] == 4


async def test_throttling_halves_the_limit_once_for_the_requests_already_in_flight() -> None:
    limit = AdaptiveConcurrency(ceiling=8)
    for _ in range(60):
        limit.answered()
    assert limit.limit == 8

    async with limit.slot() as first, limit.slot() as second:
        limit.throttled(first, retry_after_s=None)
        limit.throttled(second, retry_after_s=None)
    assert limit.limit == 4

    async with limit.slot() as later:
        limit.throttled(later, retry_after_s=None)
    assert limit.limit == 2


async def test_the_limit_never_falls_below_one() -> None:
    limit = AdaptiveConcurrency(ceiling=8)
    for _ in range(5):
        async with limit.slot() as slot:
            limit.throttled(slot, retry_after_s=None)
    assert limit.limit == 1


async def test_requests_in_flight_never_exceed_the_limit() -> None:
    limit = AdaptiveConcurrency(ceiling=3)
    for _ in range(10):
        limit.answered()
    assert limit.limit == 3
    highest = 0

    async def request() -> None:
        nonlocal highest
        async with limit.slot():
            highest = max(highest, limit.in_flight)
            await asyncio.sleep(0.01)

    await asyncio.gather(*(request() for _ in range(12)))

    assert highest == 3
    assert limit.in_flight == 0


async def test_a_retry_after_holds_every_new_request_until_it_has_passed() -> None:
    limit = AdaptiveConcurrency(ceiling=4)
    async with limit.slot() as slot:
        limit.throttled(slot, retry_after_s=0.1)

    started = time.monotonic()
    async with limit.slot():
        waited = time.monotonic() - started

    assert waited >= 0.09


@pytest.mark.parametrize(("status_code", "throttling"), [(429, True), (503, True), (500, False), (None, False)])
def test_throttling_is_429_or_503(status_code, throttling) -> None:
    assert is_throttling_status(status_code) is throttling


async def test_runtimes_of_one_endpoint_and_credential_share_one_limit() -> None:
    other_key = ResolvedInvocation(route=_ENDPOINT.route, api_base=_ENDPOINT.api_base, api_key="k2")

    assert concurrency_for(_ENDPOINT, ceiling=8) is concurrency_for(_ENDPOINT, ceiling=8)
    assert concurrency_for(_ENDPOINT, ceiling=8) is not concurrency_for(other_key, ceiling=8)


class CountingProvider:
    """Answer after a short wait, counting the requests in flight and failing chosen ones with 429."""

    def __init__(self, *, throttle_first: int = 0) -> None:
        self.in_flight = 0
        self.highest = 0
        self.requests = 0
        self._throttle_left = throttle_first

    async def __call__(self, *, input: list[str], **_request: Any) -> dict[str, Any]:
        self.requests += 1
        self.in_flight += 1
        self.highest = max(self.highest, self.in_flight)
        try:
            await asyncio.sleep(0.01)
            if self._throttle_left:
                self._throttle_left -= 1
                raise _RateLimited()
            return embedding_response([[float(len(text)), 1.0] for text in input])
        finally:
            self.in_flight -= 1


class _RateLimited(Exception):
    status_code = 429


def _runtime(provider: CountingProvider, **settings: Any) -> EmbeddingRuntime:
    return EmbeddingRuntime(
        EmbeddingSettings(invocation=_ENDPOINT, max_inputs_per_request=2, **settings), transport=provider,
    )


async def test_slices_are_requested_in_parallel_as_the_endpoint_answers() -> None:
    provider = CountingProvider()
    runtime = _runtime(provider, max_concurrent_requests=4)

    await runtime.embed_documents([f"warm {n}" for n in range(8)])
    vectors = await runtime.embed_documents([f"text {n:02d}" for n in range(16)])

    assert vectors == [[7.0, 1.0]] * 16
    assert 1 < provider.highest <= 4


async def test_a_rate_limited_endpoint_gets_fewer_requests_in_flight(monkeypatch) -> None:
    monkeypatch.setattr("memforge.llm.embedding.random.uniform", lambda low, high: 0.0)
    provider = CountingProvider()
    runtime = _runtime(provider, max_concurrent_requests=8, retry_pauses_s=(0.0,))
    await runtime.embed_documents([f"warm {n}" for n in range(40)])
    limit = concurrency_for(_ENDPOINT, ceiling=8)
    before = limit.limit

    provider._throttle_left = 1
    await runtime.embed_documents(["after throttling"])

    assert limit.limit < before
