"""An HTTP-level Linear workspace with issue, regular comment and inline comment edits."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from uuid import UUID

import httpx

from apive.genes import linear_gene
from apive.genes.linear_gene import LinearGene
from apive.models import ContentItem
from tests.contracts.document_fakes import (
    IN_THE_CURSOR_MINUTE,
    LONG_AGO,
    RECENTLY,
    DocumentConnectorFakes,
    FakeConnection,
    ListingConfig,
    ProviderListing,
)
from tests.support.connector_http_fixture import FakeConnectorHttp

TEAM = {"workspace_slug": "acme", "api_key": "contract-key", "team_keys": ["ENG"]}
FILTERED = {**TEAM, "project_names": ["Gateway"], "labels": ["latency"], "include_archived": True}


def uuid(number: int) -> str:
    return str(UUID(int=number))


UPLOAD = f"{uuid(20)}/{uuid(21)}/latency.png"


def _summary(n: int) -> dict:
    team = "OPS" if n == 6 else "ENG"
    identifier = f"{team}-{n}"
    return {
        "id": uuid(n),
        "identifier": identifier,
        "title": f"Delivery {n}",
        "team": {"id": uuid(10 if team == "ENG" else 11), "key": team},
        "url": f"https://linear.app/acme/issue/{identifier}",
        "updatedAt": {1: IN_THE_CURSOR_MINUTE, 2: RECENTLY, 5: RECENTLY, 6: RECENTLY}.get(n, LONG_AGO).isoformat(),
        "archivedAt": RECENTLY.isoformat() if n == 5 else None,
        "trashed": n == 7,
    }


def page(nodes: list, after: str | None = None, *, size: int = 2, truncated: bool = False) -> dict:
    start = int(after or 0)
    end = start + size
    return {
        "nodes": nodes[start:end],
        "pageInfo": {"hasNextPage": truncated or end < len(nodes), "endCursor": None if truncated else str(end)},
    }


def _comment(n: int) -> dict:
    return {
        "id": uuid(100 + n),
        "createdAt": LONG_AGO.isoformat(),
        "updatedAt": RECENTLY.isoformat(),
        "body": "Review the **gateway** timeout.",
        "user": {"name": "Ada"},
    }


def hydrated(n: int) -> dict:
    return {
        **_summary(n),
        "createdAt": LONG_AGO.isoformat(),
        "state": {"name": "Open"},
        "priorityLabel": "High",
        "description": f"![Latency](https://uploads.linear.app/{UPLOAD}?signature=short)"
        if n == 1
        else "Check delivery.",
        "project": {"name": "Queue" if n == 2 else "Gateway"},
        "labels": page([] if n == 4 else [{"name": "latency"}]),
        "attachments": page([{"title": "Review", "url": "https://github.example.com/acme/api/pull/7"}]),
        "comments": page([_comment(n)] if n in (1, 3, 4, 5, 6) else []),
    }


class _Provider:
    def __init__(self, listing: ProviderListing = ProviderListing.COMPLETE, status: int | None = None) -> None:
        self.listing = listing
        self.status = status
        self.http = FakeConnectorHttp(self.handle)
        self.requests: list[str] = []
        self.issues = {uuid(n): hydrated(n) for n in range(1, 9)}

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == TEAM["api_key"]
        if request.url.host == "uploads.linear.app":
            assert request.url.path == f"/{UPLOAD}" and not request.url.query
            self.requests.append(f"{request.method} {request.url.path}")
            image = (
                Path(__file__).parents[2]
                / "fixtures/evaluation_snapshots/linear/KES-42/1/artifacts/webhook-latency.png"
            )
            return httpx.Response(200, content=image.read_bytes(), headers={"Content-Type": "image/png"})
        assert request.method == "POST" and str(request.url) == "https://api.linear.app/graphql"
        body = json.loads(request.content)
        query, variables = body["query"], body["variables"]
        name = query.split()[1].split("(")[0]
        self.requests.append(f"POST /graphql {name}")
        after = variables.get("after")
        if name == "Teams":
            teams = [{"id": uuid(11), "key": "OPS"}, {"id": uuid(10), "key": "ENG"}]
            data = {"organization": {"urlKey": "acme"}, "teams": page(teams, after, size=1)}
        elif name == "Viewer":
            data = {"viewer": {"id": uuid(20)}, "organization": {"urlKey": "acme"}}
        elif name == "CheckIssues":
            assert "includeArchived: true" in query and len(variables["ids"]) <= 100
            nodes = [self.issues[key] for key in variables["ids"] if key in self.issues and self.status is None]
            data = {"issues": {"nodes": nodes}}
        elif name == "Issue":
            issue = self.issues.get(variables["id"])
            status = self.status or (200 if issue else 404)
            if status != 200:
                headers = {"x-request-id": "check"}
                if status == 429:
                    headers["Retry-After"] = "600"
                code = {403: "FORBIDDEN", 404: "ENTITY_NOT_FOUND", 410: "NOT_FOUND"}.get(status)
                return httpx.Response(
                    status,
                    headers=headers,
                    json={
                        "errors": [{"path": ["issue"], "extensions": {"code": code}}],
                        "data": None,
                    },
                )
            data = {"issue": {key: value for key, value in issue.items() if key != "comments" or "comments(" in query}}
        else:
            if self.listing is ProviderListing.FAILED:
                return httpx.Response(500)
            filters = variables["filter"]
            since = filters.get("updatedAt", {}).get("gte")
            assert f"orderBy: {'updatedAt' if since else 'createdAt'}" in query
            if since:
                assert datetime.fromisoformat(since).microsecond == 0
            floor = datetime.fromisoformat(since) if since else LONG_AGO
            if name == "Comments":
                direct, inline = filters["or"]
                assert direct["issue"] == inline["documentContent"]["issue"]
                assert "documentContent" in query
                filters = direct["issue"]
            else:
                assert name == "Issues"
            matches = []
            for key, issue in self.issues.items():
                if issue["trashed"] or (name == "Issues" and issue["archivedAt"] and not variables["includeArchived"]):
                    continue
                if issue["team"]["id"] not in filters["team"]["id"]["in"]:
                    continue
                if "id" in filters and key != filters["id"]["eq"]:
                    continue
                if "project" in filters and issue["project"]["name"] not in filters["project"]["name"]["in"]:
                    continue
                if "labels" in filters and not any(
                    label["name"] in filters["labels"]["some"]["name"]["in"] for label in issue["labels"]["nodes"]
                ):
                    continue
                if name == "Comments":
                    for comment in issue["comments"]["nodes"]:
                        if datetime.fromisoformat(comment["updatedAt"]) >= floor:
                            matches.append(
                                {"issue": None, "documentContent": {"issue": issue}}
                                if key == uuid(3)
                                else {"issue": issue}
                            )
                elif datetime.fromisoformat(issue["updatedAt"]) >= floor:
                    matches.append({"id": key} if "first: 250" in query else issue)
            data = {name.lower(): page(matches, after, truncated=self.listing is ProviderListing.TRUNCATED)}
        return httpx.Response(200, json={"data": data})


@asynccontextmanager
async def connected(provider: _Provider, config: Mapping[str, object] = TEAM) -> AsyncIterator[FakeConnection]:
    gene = LinearGene(dict(config), "src-contract")
    with provider.http.serving(linear_gene):
        await gene.authenticate()
    try:
        yield FakeConnection(gene, provider.requests, provider.http.clients, provider.http.waits)
    finally:
        await gene.close()


def stored(n: int) -> ContentItem:
    issue = _summary(n)
    return ContentItem(
        item_id=f"linear-issue-{uuid(n)}",
        title=issue["title"],
        source_url=issue["url"],
        last_modified=LONG_AGO,
        extra={"issue_id": uuid(n)},
    )


class LinearFakes(DocumentConnectorFakes):
    retry_waits = {429: (60.0, 60.0), 503: (2.0, 2.0)}
    listing_configs = {
        "team": ListingConfig(TEAM, False, stored(1).item_id),
        "filtered": ListingConfig(FILTERED, False, stored(1).item_id),
    }

    def connect(self, config: Mapping[str, object], listing: ProviderListing = ProviderListing.COMPLETE):
        return connected(_Provider(listing), config)

    @asynccontextmanager
    async def reading_by_id(self, status: int) -> AsyncIterator[tuple[FakeConnection, Sequence[ContentItem]]]:
        async with connected(_Provider(status=status)) as connection:
            yield connection, [stored(1)]

    def rediscover_candidates(self, config: Mapping[str, object]) -> list[ContentItem]:
        return [stored(n) for n in range(1, 10)]


FAKES = LinearFakes()
