"""Provider refusals, GraphQL error evidence and HTTP retry behavior."""

import json
from datetime import datetime, timezone
from hashlib import sha256
from unittest.mock import patch

import httpx
import pytest

from apive.genes import linear_gene
from apive.genes.base import SourceConfigurationError
from apive.genes.linear_api import (
    KEY_REFUSED,
    OTHER_WORKSPACE,
    LinearApi,
    LinearAuthenticationError,
    LinearQueryError,
    linear_rate_limit_wait,
)
from apive.genes.linear_gene import LinearGene
from apive.genes.toolkit.http import AnsweredByIntermediary, ConnectorRateLimited
from apive.local_agent.credential_check import ProviderRefused, refused_by_provider, sign_in_with_provider
from apive.models import AbsenceAnswer
from tests.contracts.document_fakes.linear import TEAM, _Provider, connected
from tests.support.connector_http_fixture import FakeConnectorHttp


def _error(code):
    return {"extensions": {"code": code}}


async def test_authenticate_opens_only_fixed_origins_without_sending_a_request():
    http = FakeConnectorHttp(lambda request: pytest.fail(str(request.url)))
    gene = LinearGene({**TEAM, "base_url": "https://other.example.com"}, "src")
    await gene.close()
    with http.serving(linear_gene), patch.object(linear_gene, "shared_rate_limiter", return_value=None) as limiter:
        await gene.authenticate()
    limiter.assert_called_once_with(
        "linear:" + sha256(TEAM["api_key"].encode()).hexdigest()[:16], requests_per_minute=40
    )
    api, files = http.options
    assert api["base_url"] == "https://api.linear.app"
    assert api["provider_header_prefixes"] == ("x-request-id", "x-ratelimit-")
    assert files["base_url"] == "https://uploads.linear.app"
    for options in http.options:
        assert options["headers"]["Authorization"] == TEAM["api_key"]
        assert options["follow_redirects"] is False
        assert options["rate_limit"] is linear_rate_limit_wait
    await gene.close()
    await gene.close()
    assert all(client.is_closed for client in http.clients)


@pytest.mark.parametrize(
    "status,code", [(401, None), (403, "FORBIDDEN"), (200, "AUTHENTICATION_ERROR"), (400, "AUTHENTICATION_ERROR")]
)
async def test_health_refusal_reaches_device(status, code):
    def handle(request):
        assert "viewer" in json.loads(request.content)["query"]
        return httpx.Response(status, headers={"x-request-id": "provider"}, json={"errors": [_error(code)]})

    http = FakeConnectorHttp(handle)
    gene = LinearGene(TEAM, "src")
    with http.serving(linear_gene):
        await gene.authenticate()
        assert await gene.health_check() == {"healthy": False, "status_code": 401, "error": KEY_REFUSED}
        with pytest.raises(ProviderRefused) as refused:
            await sign_in_with_provider(gene)
        assert refused.value.status_code == 401
    assert all(client.is_closed for client in http.clients)


@pytest.mark.parametrize(
    "status,exception",
    [
        (401, AnsweredByIntermediary),
        (429, ConnectorRateLimited),
        (503, httpx.HTTPStatusError),
        (None, httpx.TransportError),
    ],
)
async def test_transient_health_failure_does_not_reject_credentials(status, exception):
    def handle(request):
        if status is None:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(status)

    http = FakeConnectorHttp(handle)
    gene = LinearGene(TEAM, "src")
    with http.serving(linear_gene):
        await gene.authenticate()
    try:
        with pytest.raises(exception) as exc:
            await gene.health_check()
        assert not refused_by_provider(exc.value)
    finally:
        await gene.close()


async def test_workspace_alias_and_wrong_key_on_health_and_team_resolution():
    def handle(request):
        return httpx.Response(
            200,
            json={
                "data": {
                    "viewer": {"id": "user"},
                    "organization": {"urlKey": "NEW", "previousUrlKeys": ["AcMe"]},
                    "teams": {"nodes": [{"key": "ENG", "id": "team"}], "pageInfo": {"hasNextPage": False}},
                }
            },
        )

    for slug in ("acme", "new", "foreign"):
        provider = _Provider()
        provider.http = FakeConnectorHttp(handle)
        async with connected(provider, {**TEAM, "workspace_slug": slug}) as conn:
            if slug == "foreign":
                assert await conn.gene.health_check() == {
                    "healthy": False,
                    "status_code": 403,
                    "error": OTHER_WORKSPACE,
                }
                with pytest.raises(SourceConfigurationError, match="another Linear workspace"):
                    await conn.gene.list_scope()
            else:
                assert await conn.gene.health_check() == {"healthy": True}
                assert await LinearApi(conn.clients[0]).team_ids(slug, ["ENG"]) == ["team"]


async def test_unknown_team_fails_before_reading_issues():
    async with connected(_Provider(), {**TEAM, "team_keys": ["ENG", "MISSING"]}) as conn:
        with pytest.raises(SourceConfigurationError, match="MISSING"):
            await conn.gene.list_scope()
        assert conn.requests == ["POST /graphql Teams"] * 2


@pytest.mark.parametrize("code", ["AUTHENTICATION_ERROR", "UNEXPECTED", "RATELIMITED"])
async def test_partial_graphql_results_are_never_successful(code):
    http = FakeConnectorHttp(lambda _: httpx.Response(200, json={"data": {"issues": {}}, "errors": [_error(code)]}))
    async with http.client("https://api.linear.app", rate_limit=linear_rate_limit_wait) as client:
        error = {"AUTHENTICATION_ERROR": LinearAuthenticationError, "RATELIMITED": ConnectorRateLimited}.get(
            code, LinearQueryError
        )
        with pytest.raises(error) as raised:
            await LinearApi(client).query("query { viewer { id } }")
        assert refused_by_provider(raised.value) is (code == "AUTHENTICATION_ERROR")
        if code == "AUTHENTICATION_ERROR":
            assert raised.value.__cause__.response.status_code == 401
        if code == "RATELIMITED":
            assert http.waits == [2, 2, 2]


@pytest.mark.parametrize("kind", ["Requests", "Complexity"])
def test_reset_is_epoch_milliseconds_and_retry_after_wins(kind, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr("apive.genes.linear_api.time.time", lambda: now)
    headers = {f"X-RateLimit-{kind}-Reset": str(int(now * 1000 + 4500))}
    response = httpx.Response(400, headers=headers, json={"errors": [_error("RATELIMITED")]})
    assert linear_rate_limit_wait(response) == 4.5
    response.headers["Retry-After"] = "7"
    assert linear_rate_limit_wait(response) == 7
    assert linear_rate_limit_wait(httpx.Response(200, headers=headers, json={"data": {}})) is None
    assert linear_rate_limit_wait(httpx.Response(429, headers=headers)) == 4.5
    assert linear_rate_limit_wait(httpx.Response(200, stream=httpx.ByteStream(b"file"))) is None


@pytest.mark.parametrize(
    "status,code,data,exception",
    [
        (403, "FORBIDDEN", {"data": None}, LinearQueryError),
        (403, "NOT_FOUND", {"data": None}, httpx.HTTPStatusError),
        (401, "ENTITY_NOT_FOUND", {"data": None}, httpx.HTTPStatusError),
        (200, "AUTHENTICATION_ERROR", {"data": None}, LinearAuthenticationError),
        (200, "NOT_FOUND", {}, LinearQueryError),
    ],
)
async def test_issue_probe_requires_execution_evidence_and_respects_http_refusals(status, code, data, exception):
    error = {"path": ["issue"], **_error(code)}
    http = FakeConnectorHttp(lambda _: httpx.Response(status, json={**data, "errors": [error]}))
    async with http.client("https://api.linear.app") as client:
        with pytest.raises(exception) as caught:
            await LinearApi(client).issue("issue-id")
    if isinstance(caught.value, LinearQueryError):
        assert caught.value.item_error() == (AbsenceAnswer.HIDDEN if status == 403 else None)
    else:
        assert refused_by_provider(caught.value)
