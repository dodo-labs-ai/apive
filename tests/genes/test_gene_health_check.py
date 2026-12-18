"""A Gene's ``health_check`` makes the authenticated request that proves its credential.

Sealed token entry and a device Source's credential check store or accept a
token only once the type's ``health_check`` answers healthy (ADR 0058), so a
type whose ``authenticate`` sends nothing still asks its provider. A provider
that answers with an error status is unhealthy with that status; one that
gives no answer raises, so the device does not take it for a refusal.
"""

from __future__ import annotations

from unittest.mock import ANY

import httpx
import pytest

from apive.genes import github_repo_gene, jira_gene
from apive.genes.github_repo_gene import GitHubRepoGene
from apive.genes.jira_gene import JiraGene
from apive.genes.toolkit.http import ATLASSIAN_RESPONSE_HEADERS, AnsweredByIntermediary, provider_answer
from tests.support.connector_http_fixture import FakeConnectorHttp

JIRA_CONFIG = {"base_url": "https://jira.example.test", "auth_mode": "pat", "pat": "jira-pat", "projects": ["PAY"]}
REPO_CONFIG = {"repo_url": "https://github.example.test/payroll/architecture", "ref": "main", "pat": "gh-pat"}


@pytest.fixture(autouse=True)
def own_origin_limiters(monkeypatch):
    monkeypatch.setattr("apive.genes.atlassian_auth._ATLASSIAN_REQUEST_LIMITERS", {})


def _provider(accepted_token: str, path: str, body: dict):
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(f"{request.method} {request.url.path}")
        if request.url.path != path:
            return httpx.Response(404)
        if request.headers.get("Authorization") != f"Bearer {accepted_token}":
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(200, json=body)

    return FakeConnectorHttp(handle), requests


@pytest.mark.asyncio
@pytest.mark.parametrize(("token", "healthy"), [("jira-pat", True), ("revoked-pat", False)])
async def test_jira_asks_myself_whether_it_accepts_the_token(token, healthy) -> None:
    http, requests = _provider("jira-pat", "/rest/api/2/myself", {"name": "ada"})
    gene = JiraGene(config={**JIRA_CONFIG, "pat": token}, source_id="src-jira")
    with http.serving(jira_gene):
        await gene.authenticate()
        assert requests == []
        health = await gene.health_check()
    await gene.close()

    assert health["healthy"] is healthy
    assert requests == ["GET /rest/api/2/myself"]
    assert healthy or (health["status_code"], "401" in health["error"]) == (401, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("token", "healthy"), [("gh-pat", True), ("revoked-pat", False)])
async def test_a_github_repository_asks_for_the_repository_with_the_token(token, healthy) -> None:
    http, requests = _provider("gh-pat", "/api/v3/repos/payroll/architecture", {"default_branch": "main"})
    gene = GitHubRepoGene(config={**REPO_CONFIG, "pat": token}, source_id="src-repo")
    with http.serving(github_repo_gene):
        await gene.authenticate()
        health = await gene.health_check()
    await gene.close()

    assert health["healthy"] is healthy
    assert requests == ["GET /api/v3/repos/payroll/architecture"]


@pytest.mark.asyncio
async def test_a_provider_that_cannot_be_reached_gives_no_health_answer() -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("jira.example.test did not answer", request=request)

    gene = JiraGene(config=JIRA_CONFIG, source_id="src-jira")
    with FakeConnectorHttp(unreachable).serving(jira_gene):
        await gene.authenticate()
        with pytest.raises(httpx.TransportError):
            await gene.health_check()
    await gene.close()


# Headers recorded from real answers: GitHub Enterprise Server and github.com, Jira Data Center and Cloud,
# and a clustered Confluence Data Center. A proxy in front of them sends none of these.
GITHUB_ANSWER = {"x-github-request-id": "A346:294053:8FCC6D:96CAD9:6B24B2EC", "x-github-media-type": "github.v3"}
JIRA_ANSWER = {"x-arequestid": "253x60242491x1", "x-ausername": "anonymous"}
JIRA_CLOUD_ANSWER = {"atl-traceid": "e659265d45d74187a0fae67cebb95463"}
CONFLUENCE_ANSWER = {"x-confluence-cluster-node": "4bccea17", "x-confluence-cluster-node-name": "node1"}
PROXY_ANSWER = {"server": "proxy", "via": "1.1 google", "content-type": "text/html"}


def _answering(status: int, headers: dict[str, str]):
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, text="Forbidden")

    return FakeConnectorHttp(handle)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "headers"), [(403, GITHUB_ANSWER), (404, GITHUB_ANSWER)])
async def test_github_refusing_the_repository_is_an_answer_about_the_token(status, headers) -> None:
    gene = GitHubRepoGene(config=REPO_CONFIG, source_id="src-repo")
    with _answering(status, headers).serving(github_repo_gene):
        await gene.authenticate()
        health = await gene.health_check()
    await gene.close()

    assert (health["healthy"], health["status_code"]) == (False, status)


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [JIRA_ANSWER, JIRA_CLOUD_ANSWER])
async def test_jira_refusing_the_account_is_an_answer_about_the_token(headers) -> None:
    gene = JiraGene(config=JIRA_CONFIG, source_id="src-jira")
    with _answering(403, headers).serving(jira_gene):
        await gene.authenticate()
        health = await gene.health_check()
    await gene.close()

    assert (health["healthy"], health["status_code"]) == (False, 403)


@pytest.mark.asyncio
@pytest.mark.parametrize(("module", "make_gene"), [
    (github_repo_gene, lambda: GitHubRepoGene(config=REPO_CONFIG, source_id="src-repo")),
    (jira_gene, lambda: JiraGene(config=JIRA_CONFIG, source_id="src-jira")),
])
async def test_a_403_a_proxy_sends_in_the_providers_place_is_no_answer_about_the_token(module, make_gene) -> None:
    gene = make_gene()
    with _answering(403, PROXY_ANSWER).serving(module):
        await gene.authenticate()
        with pytest.raises(AnsweredByIntermediary, match="a proxy or gateway in front of the provider answered") as raised:
            await gene.health_check()
    await gene.close()

    assert raised.value.retryable is True
    assert raised.value.response.status_code == 403


@pytest.mark.asyncio
async def test_a_provider_answer_is_told_by_its_own_headers() -> None:
    confluence = (*ATLASSIAN_RESPONSE_HEADERS, "x-confluence-")

    def failing(status: int, headers: dict[str, str]):
        async def request() -> None:
            response = httpx.Response(
                status, headers=headers, request=httpx.Request("GET", "https://wiki.example.com/rest/api/space")
            )
            response.raise_for_status()

        return request

    assert await provider_answer(failing(403, CONFLUENCE_ANSWER), provider_headers=confluence) == {
        "healthy": False,
        "status_code": 403,
        "error": ANY,
    }
    # 401 is the provider's own sign-in answer, whoever relays it.
    assert (await provider_answer(failing(401, PROXY_ANSWER), provider_headers=confluence))["status_code"] == 401
    # A Gene that names no headers trusts every answer.
    assert (await provider_answer(failing(403, PROXY_ANSWER)))["status_code"] == 403
    with pytest.raises(AnsweredByIntermediary):
        await provider_answer(failing(404, PROXY_ANSWER), provider_headers=confluence)
