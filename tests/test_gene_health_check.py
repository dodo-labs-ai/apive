"""A Gene's ``health_check`` makes the authenticated request that proves its credential.

Sealed token entry and a device Source's credential check store or accept a
token only once the type's ``health_check`` answers healthy (ADR 0058), so a
type whose ``authenticate`` sends nothing still asks its provider. A provider
that answers with an error status is unhealthy with that status; one that
gives no answer raises, so the device does not take it for a refusal.
"""

from __future__ import annotations

import httpx
import pytest

from memforge.genes import github_repo_gene, jira_gene
from memforge.genes.github_repo_gene import GitHubRepoGene
from memforge.genes.jira_gene import JiraGene
from tests.connector_http_fixture import FakeConnectorHttp

JIRA_CONFIG = {"base_url": "https://jira.example.test", "auth_mode": "pat", "pat": "jira-pat", "projects": ["PAY"]}
REPO_CONFIG = {"repo_url": "https://github.example.test/payroll/architecture", "ref": "main", "pat": "gh-pat"}


@pytest.fixture(autouse=True)
def own_origin_limiters(monkeypatch):
    monkeypatch.setattr("memforge.genes.atlassian_auth._ATLASSIAN_REQUEST_LIMITERS", {})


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
