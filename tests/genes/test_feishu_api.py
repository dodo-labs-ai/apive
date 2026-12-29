"""The real retry loop, tenant credentials, refusal classification and unopened streams."""

import asyncio
import json
from hashlib import sha256

import httpx
import pytest

from apive.genes.feishu_api import WIKI, FeishuError, feishu_rate_limit_wait
from apive.genes.toolkit.http import AnsweredByIntermediary, ConnectorRateLimited, ConnectorUnreachableError
from apive.genes.toolkit.pacing import shared_rate_limiter
from apive.local_agent.credential_check import refused_by_provider
from apive.sources.artifacts import RawSourceArtifact
from tests.contracts.document_fakes.feishu import AUTH, CONFIG, connected, reply, token_response


async def test_lark_app_has_one_lazy_token_and_one_limiter_until_close():
    requests = []
    now = 0

    def handle(request):
        assert request.url.host == "open.larksuite.com"
        if request.url.path == AUTH:
            assert request.method == "POST" and "authorization" not in request.headers
            assert json.loads(request.content) == {"app_id": CONFIG["app_id"], "app_secret": CONFIG["app_secret"]}
            requests.append(request)
            return token_response(str(len(requests)))
        assert request.headers["authorization"] == f"Bearer {len(requests)}"
        assert request.url.path == WIKI and request.url.params["page_size"] == "1"
        return reply(items=[])

    async with connected(handle, {**CONFIG, "edition": "lark", "base_url": "https://example.com"}) as (gene, http):
        assert not requests
        api = gene.api
        key = sha256(b"lark:cli_example").hexdigest()[:16]
        assert http.options[0]["limiter"] is shared_rate_limiter(f"feishu:{key}", requests_per_minute=240)
        assert http.options[0]["provider_header_prefixes"] == ("x-tt-logid", "x-ogw-")
        assert not http.options[0]["follow_redirects"]
        http.clients[0].clock = lambda: now
        assert await asyncio.gather(gene.health_check(), gene.health_check()) == [{"healthy": True}] * 2
        now = 6899
        await gene.health_check()
        assert len(requests) == 1
        now += 1
        await gene.health_check()
        assert len(requests) == 2
    assert not api._token and http.clients[0].is_closed


@pytest.mark.parametrize("expired_twice", [True, False])
async def test_expiry_reauthenticates_only_once(expired_twice):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == AUTH:
            return token_response(str(len(calls)))
        return reply(99991663, 400) if len(calls) == 2 or expired_twice else reply()

    async with connected(handle) as (gene, _):
        assert (await gene.health_check())["healthy"] is not expired_twice
    assert calls == [AUTH, WIKI, AUTH, WIKI]


@pytest.mark.parametrize(
    "status,code,expected",
    [
        (200, 10003, 401),
        (400, 10014, 401),
        (400, 99991664, 401),
        (400, 99991661, 401),
        (401, 1, 401),
        (403, 1, 403),
        (400, 99991672, 403),
    ],
)
@pytest.mark.parametrize("during_auth", [True, False])
async def test_health_refusal(status, code, expected, during_auth):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if not during_auth and request.url.path == AUTH:
            return token_response()
        return reply(code, status)

    async with connected(handle) as (gene, _):
        result = await gene.health_check()
        assert not result["healthy"] and result["status_code"] == expected
        assert result["error"].endswith(".") and CONFIG["app_secret"] not in result["error"]
        assert calls.count(AUTH) == 1


@pytest.mark.parametrize(
    "status,error",
    [
        (403, AnsweredByIntermediary),
        (500, httpx.HTTPStatusError),
        (0, ConnectorUnreachableError),
        (429, ConnectorRateLimited),
        (400, FeishuError),
    ],
)
async def test_health_never_reports_a_transient_or_unknown_error_as_refusal(status, error):
    def handle(request):
        if request.url.path == AUTH:
            return token_response()
        if not status:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(status, json={"code": 99991672 if status == 500 else 77})

    async with connected(handle) as (gene, _):
        with pytest.raises(error):
            await gene.health_check()


@pytest.mark.parametrize("during_auth", [True, False])
@pytest.mark.parametrize(
    "status,code,provider,error,refused",
    [
        (401, 10003, True, FeishuError, True),
        (403, 99991672, True, FeishuError, True),
        (200, 10003, True, FeishuError, True),
        (400, 99991661, True, FeishuError, True),
        (403, 10003, False, AnsweredByIntermediary, False),
        (500, 10003, True, httpx.HTTPStatusError, False),
        (429, 10003, True, ConnectorRateLimited, False),
        (403, 99991400, True, ConnectorRateLimited, False),
        (400, 131006, True, FeishuError, False),
    ],
)
async def test_discovery_refusal_reaches_device(during_auth, status, code, provider, error, refused):
    def handle(request):
        if not during_auth and request.url.path == AUTH:
            return token_response()
        return reply(code, status) if provider else httpx.Response(status, json={"code": code})

    async with connected(handle) as (gene, _):
        with pytest.raises(error) as raised:
            await anext(gene.discover())
        assert refused_by_provider(raised.value) is refused
        if refused:
            assert isinstance(raised.value.__cause__, httpx.HTTPStatusError)


async def test_media_refusal_reaches_device():
    def handle(request):
        return token_response() if request.url.path == AUTH else reply(10003, 401)

    async with connected(handle) as (gene, _):
        with pytest.raises(FeishuError) as raised:
            async with gene.api.media("AbC"):
                pytest.fail("A refused download must not yield a stream")
        assert refused_by_provider(raised.value)


class Stream(httpx.AsyncByteStream):
    def __init__(self, content):
        self.content = content
        self.closed = False

    async def __aiter__(self):
        yield self.content

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("code", [99991400, 1061045])
async def test_json_backoff_and_stream_classification(code):
    headers = {"x-ogw-ratelimit-reset": "7", "Retry-After": "2"}
    assert feishu_rate_limit_wait(httpx.Response(429, headers=headers, stream=Stream(b""))) == 7
    assert feishu_rate_limit_wait(httpx.Response(429, headers={"Retry-After": "3"}, stream=Stream(b""))) == 3
    stream = Stream(json.dumps({"code": code}).encode())
    response = httpx.Response(400, stream=stream, headers=headers)
    assert feishu_rate_limit_wait(response) is None and not response.is_stream_consumed

    def handle(request):
        if request.url.path == AUTH:
            return token_response()
        if request.url.path == WIKI:
            return httpx.Response(400, json={"code": code}, headers=headers)
        return response

    async with connected(handle) as (gene, http):
        with pytest.raises(ConnectorRateLimited):
            await gene.health_check()
        assert http.waits.count(7) == 3
        artifact = RawSourceArtifact(
            provider_key="media/AbC",
            provider_revision="media/AbC",
            parent_observation_type="page_body",
            parent_provider_key="Doc:body",
            filename="image.png",
            media_type="image/png",
        )
        with pytest.raises(ConnectorRateLimited) as exc:
            async with gene.open_source_artifact(artifact):
                pytest.fail("streamed rate limit reached the reader")
        assert exc.value.retryable and stream.closed and response.is_stream_consumed


async def test_media_expiry_refreshes_before_yielding():
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == AUTH:
            return token_response()
        if len(calls) == 2:
            return httpx.Response(400, stream=Stream(b'{"code":99991663}'))
        return httpx.Response(200, stream=Stream(b"image"))

    async with connected(handle) as (gene, _):
        async with gene.api.media("Img") as response:
            assert not response.is_stream_consumed
            assert await response.aread() == b"image"
    assert calls.count(AUTH) == 2
