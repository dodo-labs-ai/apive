"""Linear GraphQL reads, including errors carried by successful HTTP responses."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from apive.genes.base import SourceConfigurationError
from apive.genes.toolkit.http import ConnectorHttpClient, retry_after_seconds
from apive.genes.toolkit.paging import CursorPage, paged_by_cursor
from apive.models import AbsenceAnswer

API_ORIGIN = "https://api.linear.app"
KEY_REFUSED = "Linear did not accept this Personal API key. Enter another one."
OTHER_WORKSPACE = "The API key belongs to another Linear workspace."
_ORGANIZATION = "organization { id name urlKey previousUrlKeys }"
_PAGE_INFO = "pageInfo { hasNextPage endCursor }"
_SUMMARY = "id identifier title url updatedAt trashed archivedAt team { key }"
_CORE = """
    identifier title description url createdAt updatedAt completedAt canceledAt
    dueDate estimate priority priorityLabel branchName archivedAt
    state { name type } assignee { id name displayName } creator { id name displayName }
    team { id key name } project { id name slugId } projectMilestone { id name }
    cycle { id number name } parent { id identifier title team { key } }
"""
_CONNECTIONS = {
    "labels": (50, "name"),
    "attachments": (50, "id title subtitle url sourceType"),
    "comments": (
        100,
        """id body createdAt updatedAt editedAt resolvedAt url parent { id }
                          user { id name displayName } botActor { id name } externalUser { id name }""",
    ),
}
_MAX_NESTED_PAGES = 100


class LinearAuthenticationError(SourceConfigurationError):
    """Linear explicitly refused this key inside a GraphQL response."""


class LinearQueryError(RuntimeError):
    """A GraphQL error. Only the single-issue absence probe can interpret an item refusal."""

    def __init__(self, errors: list[dict], data: object, *, status_code: int) -> None:
        super().__init__("Linear could not complete the GraphQL query.")
        self.status_code = status_code
        self.errors = errors
        self.data = data

    def item_error(self) -> AbsenceAnswer | None:
        """Only a single error for the requested item may settle an absence probe."""
        if len(self.errors) != 1 or self.data not in (None, {"issue": None}):
            return None
        error = self.errors[0]
        if error.get("path") != ["issue"]:
            return None
        extensions = _extensions(error)
        code = extensions.get("code")
        types = [value for value in (extensions.get("type"), error.get("type")) if value is not None]
        if code == "FORBIDDEN" and not types and self.status_code in (200, 403):
            return AbsenceAnswer.HIDDEN
        if code == "INPUT_ERROR":
            return AbsenceAnswer.ABSENT if self._missing_issue_input(error) else None
        if self.status_code not in (200, 404, 410):
            return None
        if any(value != "EntityNotFoundError" for value in types):
            return None
        if code in ("NOT_FOUND", "ENTITY_NOT_FOUND") or (code is None and types):
            return AbsenceAnswer.ABSENT
        return None

    def _missing_issue_input(self, error: dict) -> bool:
        """Only this issue resolver diagnostic distinguishes a miss from other input errors."""
        if self.status_code != 200 or self.data is not None or "type" in error:
            return False
        match error:
            case {
                "message": "Entity not found: Issue",
                "extensions": {"type": "invalid input", "statusCode": 400, "userError": True},
            }:
                return True
        return False


def _extensions(error: object) -> dict:
    extensions = error.get("extensions") if isinstance(error, dict) else None
    return extensions if isinstance(extensions, dict) else {}


def linear_rate_limit_wait(response: httpx.Response) -> float | None:
    """Read Linear's reset instants without consuming an open file stream."""
    if response.status_code != 429:
        if not response.is_stream_consumed or response.is_server_error:
            return None
        try:
            payload = response.json()
        except (ValueError, httpx.ResponseNotRead):
            return None
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if not isinstance(errors, list) or not any(_extensions(e).get("code") == "RATELIMITED" for e in errors):
            return None
    retry = retry_after_seconds(response)
    if retry is not None:
        return retry
    resets = []
    for kind in ("Requests", "Complexity"):
        reset = response.headers.get(f"X-RateLimit-{kind}-Reset", "")
        if reset.isascii() and reset.isdigit() and len(reset) <= 16:
            resets.append(int(reset) / 1000)
    return max(0.0, max(resets) - time.time()) if resets else 2.0


def workspace_matches(organization: dict, slug: str) -> bool:
    previous = organization.get("previousUrlKeys")
    if previous is None:
        previous = []
    if not isinstance(previous, list) or not all(
        isinstance(key, str) and key.strip() for key in [organization.get("urlKey"), *previous]
    ):
        raise RuntimeError("Linear returned an invalid workspace.")
    return slug in {key.lower() for key in [organization["urlKey"], *previous]}


def _page(connection: object) -> CursorPage[dict]:
    if not isinstance(connection, dict):
        raise RuntimeError("Linear returned no connection.")
    nodes, info = connection.get("nodes"), connection.get("pageInfo")
    if not isinstance(nodes, list) or not all(isinstance(node, dict) for node in nodes):
        raise RuntimeError("Linear returned an invalid list of nodes.")
    if not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
        raise RuntimeError("Linear did not report whether the page is complete.")
    cursor = info.get("endCursor")
    return CursorPage(nodes, info["hasNextPage"], cursor if isinstance(cursor, str) and cursor.strip() else None)


class LinearApi:
    def __init__(self, client: ConnectorHttpClient) -> None:
        self._client = client

    async def query(self, query: str, variables: dict[str, Any] | None = None, *, item_probe: bool = False) -> dict:
        response = await self._client.post(
            "/graphql", json={"query": query, "variables": variables or {}}, safe_read=True
        )
        if response.status_code == 401 or response.is_server_error or (response.status_code == 403 and not item_probe):
            response.raise_for_status()
        try:
            payload = response.json()
        except ValueError:
            response.raise_for_status()
            raise RuntimeError("Linear returned an invalid GraphQL response.") from None
        if not isinstance(payload, dict):
            raise RuntimeError("Linear returned an invalid GraphQL response.")
        errors = payload.get("errors", [])
        if not isinstance(errors, list) or not all(isinstance(error, dict) for error in errors):
            raise RuntimeError("Linear returned malformed GraphQL errors.")
        if any(_extensions(error).get("code") == "AUTHENTICATION_ERROR" for error in errors):
            # The device confirms a refusal by following the HTTP error chain.
            refusal = httpx.Response(401, request=response.request)
            raise LinearAuthenticationError(KEY_REFUSED) from httpx.HTTPStatusError(
                KEY_REFUSED, request=response.request, response=refusal
            )
        if errors:
            # A non-null root field propagates an execution error to data: null.
            # A request error without a data entry identifies no missing item.
            failure = LinearQueryError(errors, payload.get("data", {}), status_code=response.status_code)
            if response.status_code == 403 and failure.item_error() is not AbsenceAnswer.HIDDEN:
                response.raise_for_status()
            raise failure
        response.raise_for_status()
        if not isinstance(payload.get("data"), dict):
            raise RuntimeError("Linear returned no GraphQL data.")
        return payload["data"]

    async def check_workspace(self, slug: str) -> bool:
        data = await self.query("query Viewer { viewer { id name } " + _ORGANIZATION + " }")
        if not (data.get("viewer") or {}).get("id"):
            raise RuntimeError("Linear returned no viewer.")
        return workspace_matches(data["organization"], slug)

    async def team_ids(self, slug: str, keys: list[str]) -> list[str]:
        if not keys:
            raise SourceConfigurationError("Enter at least one Linear team key.")

        async def fetch(cursor: str | None) -> CursorPage[dict]:
            data = await self.query(
                f"""query Teams($after: String) {{
                    {_ORGANIZATION}
                    teams(first: 250, after: $after) {{ nodes {{ id key }} {_PAGE_INFO} }}
                }}""",
                {"after": cursor},
            )
            if not workspace_matches(data["organization"], slug):
                raise SourceConfigurationError(OTHER_WORKSPACE)
            return _page(data["teams"])

        teams = {team["key"].upper(): team["id"] async for team in paged_by_cursor(fetch)}
        unknown = [key for key in keys if not teams.get(key)]
        if unknown:
            raise SourceConfigurationError(
                f"Linear could not find or access these teams: {', '.join(unknown)}. Check the keys and permissions."
            )
        return [teams[key] for key in keys]

    def issues(
        self,
        scope: dict,
        include_archived: bool,
        *,
        since: str | None = None,
        identifiers_only: bool = False,
        issue_id: str | None = None,
    ) -> AsyncIterator[dict]:
        first = 1 if issue_id else 250 if identifiers_only else 100
        fields = "id" if identifiers_only else _SUMMARY
        order = "updatedAt" if since else "createdAt"
        filters = dict(scope)
        if since:
            filters["updatedAt"] = {"gte": since}
        if issue_id:
            filters["id"] = {"eq": issue_id}
        query = f"""query Issues($filter: IssueFilter!, $includeArchived: Boolean!, $after: String) {{
            issues(filter: $filter, includeArchived: $includeArchived, orderBy: {order}, first: {first}, after: $after)
            {{ nodes {{ {fields} }} {_PAGE_INFO} }}
        }}"""
        return self._nodes("issues", query, {"filter": filters, "includeArchived": include_archived})

    def comments(self, scope: dict, include_archived: bool, since: str) -> AsyncIterator[dict]:
        query = f"""query Comments($filter: CommentFilter!, $includeArchived: Boolean!, $after: String) {{
            comments(filter: $filter, includeArchived: $includeArchived, orderBy: updatedAt, first: 100, after: $after) {{
                nodes {{ issue {{ {_SUMMARY} }} documentContent {{ issue {{ {_SUMMARY} }} }} }}
                {_PAGE_INFO}
            }}
        }}"""
        filters = {"updatedAt": {"gte": since}, "or": [{"issue": scope}, {"documentContent": {"issue": scope}}]}
        return self._nodes("comments", query, {"filter": filters, "includeArchived": include_archived})

    def _nodes(self, name: str, query: str, variables: dict) -> AsyncIterator[dict]:
        async def fetch(cursor: str | None) -> CursorPage[dict]:
            data = await self.query(query, {**variables, "after": cursor})
            return _page(data[name])

        return paged_by_cursor(fetch)

    async def issue(self, issue_id: str, fields: str = "", **variables: str) -> dict:
        after = ", $after: String!" if "after" in variables else ""
        data = await self.query(
            f"query Issue($id: String!{after}) {{ issue(id: $id) {{ id trashed {fields} }} }}",
            {"id": issue_id, **variables},
            item_probe=not fields,
        )
        issue = data.get("issue")
        if not isinstance(issue, dict) or issue.get("id") != issue_id:
            raise RuntimeError("Linear did not return the requested issue.")
        return issue

    async def hydrate(self, issue_id: str, include_comments: bool) -> tuple[dict, set[str]]:
        """Read each nested connection from its own cursor, retaining explicit partial coverage."""
        names = [name for name in _CONNECTIONS if include_comments or name != "comments"]
        fields = " ".join(_connection(name) for name in names)
        issue = await self.issue(issue_id, _CORE + fields)
        if issue.get("trashed") is True:
            return issue, set()
        truncated: set[str] = set()
        for name in names:
            nodes, cut = await self._nested(issue, name)
            issue[name] = nodes
            if cut:
                truncated.add(name)
            if issue.get("trashed") is True:
                break
        return issue, truncated

    async def _nested(self, issue: dict, name: str) -> tuple[list[dict], bool]:
        count = 0
        truncated = False

        async def fetch(cursor: str | None) -> CursorPage[dict]:
            nonlocal count, truncated
            current = (
                issue if cursor is None else await self.issue(issue["id"], _connection(name, after=True), after=cursor)
            )
            if current.get("trashed") is True:
                issue["trashed"] = True
                return CursorPage([], False)
            page = _page(current[name])
            count += 1
            if count == _MAX_NESTED_PAGES and page.has_more:
                truncated = True
                return CursorPage(page.items, False)
            return page

        return [node async for node in paged_by_cursor(fetch)], truncated


def _connection(name: str, *, after: bool = False) -> str:
    size, fields = _CONNECTIONS[name]
    cursor = ", after: $after" if after else ""
    return f"{name}(first: {size}{cursor}) {{ nodes {{ {fields} }} {_PAGE_INFO} }}"
