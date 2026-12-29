"""Linear issues in selected teams, identified across team moves by their UUIDs."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any

import httpx

from apive.genes.base import SourceConfigurationError
from apive.genes.document_gene import DocumentGene
from apive.genes.linear_api import (
    API_ORIGIN,
    KEY_REFUSED,
    OTHER_WORKSPACE,
    LinearApi,
    LinearAuthenticationError,
    LinearQueryError,
    linear_rate_limit_wait,
)
from apive.genes.linear_files import UPLOAD_ORIGIN, LinearFiles, open_upload
from apive.genes.toolkit.config import bool_config, list_config, tls_verify
from apive.genes.toolkit.http import AnsweredByIntermediary, ConnectorHttpClient, ConnectorRateLimited
from apive.genes.toolkit.pacing import shared_rate_limiter
from apive.models import (
    AbsenceAnswer,
    ConfigField,
    ConfigFieldType,
    ConfigGroup,
    ContentItem,
    GeneConfigSchema,
    GeneMetadata,
    NormalizedContent,
    RawContent,
    ScopeListing,
    ScopeListingKind,
)
from apive.source_adapters.linear import comment_record, issue_record, linear_envelope
from apive.source_types.linear import workspace_slug
from apive.sources.artifacts import RawSourceArtifact, SourceArtifactDownload
from apive.sources.time import SOURCE_UPDATED_AT_KEY, latest_source_time, parse_source_time

_PREFIX = "linear-issue-"
_BATCH = """
query CheckIssues($ids: [ID!]!) {
    issues(includeArchived: true, first: 100, filter: { id: { in: $ids } }) {
        nodes { id trashed archivedAt }
    }
}
"""


def _doc_id(issue: dict) -> str:
    uuid = issue.get("id")
    if not isinstance(uuid, str) or not uuid.strip():
        raise RuntimeError("Linear returned an issue without an ID.")
    return _PREFIX + uuid


def _uuid(item: ContentItem) -> str:
    uuid = item.item_id.removeprefix(_PREFIX)
    if not uuid or uuid == item.item_id or item.extra.get("issue_id", uuid) != uuid:
        raise ValueError("The stored Linear issue ID is invalid.")
    return uuid


def _item(issue: dict) -> ContentItem:
    updated = parse_source_time(issue["updatedAt"])
    if updated is None:
        raise RuntimeError("Linear returned an issue without an update time.")
    return ContentItem(
        item_id=_doc_id(issue),
        title=f"{issue['identifier']}: {issue['title']}",
        source_url=issue["url"],
        last_modified=updated,
        content_type="application/json",
        version=issue["updatedAt"],
        space_or_project=issue["team"]["key"],
        extra={"issue_id": issue["id"], "identifier": issue["identifier"], "team_key": issue["team"]["key"]},
    )


def _read(raw: RawContent) -> dict:
    if raw.content_type != "application/json":
        raise ValueError("Linear requires an application/json snapshot.")
    return linear_envelope(json.loads(raw.body.decode("utf-8")), raw.item.item_id)


class LinearGene(DocumentGene):
    listing_kinds = frozenset({ScopeListingKind.QUERY})
    provider_header_prefixes = ("x-request-id", "x-ratelimit-")

    @classmethod
    def metadata(cls) -> GeneMetadata:
        return GeneMetadata(
            name="linear",
            display_name="Linear",
            description="Sync issues and comments from selected Linear teams.",
            default_sync_interval_minutes=360,
            auth_method="api_key",
            data_shape="ticket",
        )

    @classmethod
    def config_schema(cls) -> GeneConfigSchema:
        return GeneConfigSchema(
            groups=[
                ConfigGroup(
                    "connection",
                    "Connection",
                    order=0,
                    purpose="connection",
                    description=(
                        "Create a read-only personal API key in Linear under Settings → Security & access → Personal API keys. "
                        "Restrict it to the teams you want to sync."
                    ),
                ),
                ConfigGroup(
                    "scope",
                    "Issues to sync",
                    order=1,
                    purpose="content",
                    description=(
                        "Enter one or more team keys. Use Projects and Labels to narrow the selection. "
                        "People who can access this source in Apive can read its synced issues, "
                        "even if they cannot access those teams in Linear."
                    ),
                ),
            ],
            fields=[
                ConfigField(
                    "workspace_slug",
                    "Workspace URL or slug",
                    ConfigFieldType.STRING,
                    group="connection",
                    order=0,
                    placeholder="acme or https://linear.app/acme",
                ),
                ConfigField("api_key", "Personal API key", ConfigFieldType.SECRET, group="connection", order=1),
                ConfigField(
                    "team_keys", "Team keys", ConfigFieldType.TAG_LIST, group="scope", order=0, placeholder="ENG, PROD"
                ),
                ConfigField(
                    "project_names",
                    "Projects (optional)",
                    ConfigFieldType.TAG_LIST,
                    required=False,
                    group="scope",
                    order=1,
                    placeholder="Q3 Launch, Platform",
                ),
                ConfigField(
                    "labels",
                    "Labels (optional)",
                    ConfigFieldType.TAG_LIST,
                    required=False,
                    group="scope",
                    order=2,
                    placeholder="architecture, incident",
                    help_text="Include issues with any of these labels.",
                ),
                ConfigField(
                    "include_comments",
                    "Include comments",
                    ConfigFieldType.BOOLEAN,
                    required=False,
                    group="scope",
                    order=3,
                    default="true",
                ),
                ConfigField(
                    "include_archived",
                    "Include archived issues",
                    ConfigFieldType.BOOLEAN,
                    required=False,
                    group="scope",
                    order=4,
                    default="false",
                ),
            ],
        )

    @classmethod
    def normalize_config(cls, config: dict) -> None:
        config["base_url"] = API_ORIGIN
        config["workspace_slug"] = workspace_slug(config.get("workspace_slug"))
        for key in ("team_keys", "project_names", "labels"):
            if key in config:
                values = list_config(config[key])
                config[key] = list(dict.fromkeys(v.upper() if key == "team_keys" else v for v in values))

    def __init__(self, config: dict, source_id: str) -> None:
        config = dict(config)
        self.normalize_config(config)
        super().__init__(config, source_id)
        self._api: LinearApi | None = None
        self._file_client: ConnectorHttpClient | None = None
        self._scope: dict | None = None
        self._include_comments = bool_config(config, "include_comments", default=True)
        self._include_archived = bool_config(config, "include_archived", default=False)

    async def authenticate(self) -> None:
        await self.close()
        key = str(self.config.get("api_key") or "").strip()
        if not key:
            raise SourceConfigurationError("Enter a Linear Personal API key.")
        verify = tls_verify(self.config)
        self._client = ConnectorHttpClient(
            product_name="Linear",
            base_url=API_ORIGIN,
            headers={"Authorization": key},
            timeout=30.0,
            verify=verify,
            follow_redirects=False,
            provider_header_prefixes=self.provider_header_prefixes,
            limiter=shared_rate_limiter("linear:" + sha256(key.encode()).hexdigest()[:16], requests_per_minute=40),
            rate_limit=linear_rate_limit_wait,
        )
        self._api = LinearApi(self._client)
        self._file_client = ConnectorHttpClient(
            product_name="Linear uploads",
            base_url=UPLOAD_ORIGIN,
            headers={"Authorization": key},
            timeout=60.0,
            verify=verify,
            follow_redirects=False,
            rate_limit=linear_rate_limit_wait,
        )

    async def close(self) -> None:
        files, self._file_client = self._file_client, None
        self._api = self._scope = None
        self.reset_scope_listing()
        try:
            if files is not None:
                await files.aclose()
        finally:
            await super().close()

    def _linear(self) -> LinearApi:
        if self._api is None:
            raise RuntimeError("Connect to Linear first.")
        return self._api

    async def health_check(self) -> dict:
        try:
            if not await self._linear().check_workspace(self.config["workspace_slug"]):
                return {"healthy": False, "status_code": 403, "error": OTHER_WORKSPACE}
        except (ConnectorRateLimited, AnsweredByIntermediary):
            raise
        except (httpx.HTTPStatusError, LinearAuthenticationError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in (401, 403):
                raise
            return {"healthy": False, "status_code": 401, "error": KEY_REFUSED}
        return {"healthy": True}

    async def _filters(self) -> dict:
        """Bind this connection to the workspace before any issue read, including absence checks."""
        if self._scope is None:
            ids = await self._linear().team_ids(self.config["workspace_slug"], self.config.get("team_keys", []))
            scope = {"team": {"id": {"in": ids}}}
            if projects := self.config.get("project_names"):
                scope["project"] = {"name": {"in": projects}}
            if labels := self.config.get("labels"):
                scope["labels"] = {"some": {"name": {"in": labels}}}
            self._scope = scope
        return self._scope

    @classmethod
    def lists_scope(cls, config: Mapping[str, Any]) -> bool:
        return True

    @classmethod
    def rediscovers_documents(cls, config: Mapping[str, Any]) -> bool:
        return True

    def _visible(self, issue: dict) -> bool:
        return issue.get("trashed") is not True and (self._include_archived or not issue.get("archivedAt"))

    async def discover(self, since: datetime | None = None) -> AsyncIterator[ContentItem]:
        self.reset_scope_listing()
        scope = await self._filters()
        floor = since.astimezone(timezone.utc).replace(microsecond=0).isoformat() if since else None
        walked: set[str] = set()
        async for issue in self._linear().issues(scope, self._include_archived, since=floor):
            doc_id = _doc_id(issue)
            if self._visible(issue) and doc_id not in walked:
                walked.add(doc_id)
                yield _item(issue)
        if floor is None:
            self.record_scope_listing(ScopeListingKind.QUERY, walked)
        elif self._include_comments:
            async for comment in self._linear().comments(scope, self._include_archived, floor):
                issue = comment.get("issue") or (comment.get("documentContent") or {}).get("issue")
                if not issue:
                    raise RuntimeError("Linear returned a matching comment without its issue.")
                doc_id = _doc_id(issue)
                if self._visible(issue) and doc_id not in walked:
                    walked.add(doc_id)
                    yield _item(issue)

    async def list_scope(self) -> ScopeListing:
        if self._discovered_scope is not None:
            return self.finalize_scope_listing(self._discovered_scope)
        issues = self._linear().issues(await self._filters(), self._include_archived, identifiers_only=True)
        ids = {_doc_id(issue) async for issue in issues if self._visible(issue)}
        return self.finalize_scope_listing(ScopeListing(kind=ScopeListingKind.QUERY, doc_ids=frozenset(ids)))

    async def rediscover(self, item: ContentItem) -> ContentItem | None:
        uuid = _uuid(item)
        issues = self._linear().issues(await self._filters(), self._include_archived, issue_id=uuid)
        matches = [issue async for issue in issues]
        if not matches:
            return None
        if len(matches) != 1 or matches[0].get("id") != uuid:
            raise RuntimeError("Linear returned another issue during rediscovery.")
        return _item(matches[0]) if self._visible(matches[0]) else None

    async def confirm_absent(self, items: Sequence[ContentItem]) -> Mapping[str, AbsenceAnswer]:
        if not items:
            return {}
        await self._filters()
        answers = {}
        for start in range(0, len(items), 100):
            ids = [_uuid(item) for item in items[start : start + 100]]
            data = await self._linear().query(_BATCH, {"ids": ids})
            nodes = data["issues"]["nodes"]
            if not isinstance(nodes, list):
                raise RuntimeError("Linear returned an invalid absence check.")
            found = {}
            for node in nodes:
                if node["id"] not in ids or node["id"] in found:
                    raise RuntimeError("Linear returned an unexpected issue during the absence check.")
                found[node["id"]] = node
            for uuid in ids:
                issue = found.get(uuid)
                if issue is None:
                    try:
                        issue = await self._linear().issue(uuid)
                    except LinearQueryError as exc:
                        verdict = exc.item_error()
                        if verdict is None:
                            raise
                        answers[_PREFIX + uuid] = verdict
                        continue
                answers[_PREFIX + uuid] = AbsenceAnswer.ABSENT if issue.get("trashed") is True else AbsenceAnswer.EXISTS
        return answers

    async def fetch(self, item: ContentItem) -> RawContent:
        await self._filters()
        uuid = _uuid(item)
        issue, truncated = await self._linear().hydrate(uuid, self._include_comments)
        if issue.get("trashed") is True:
            self.record_query_membership(item.item_id, matches=False)
            raise RuntimeError("The Linear issue was moved to the trash after discovery.")
        if not self._visible(issue) or issue["team"]["key"] not in self.config["team_keys"]:
            raise RuntimeError("The Linear issue left the selected teams or was archived after discovery.")
        projects = self.config.get("project_names")
        if projects and (issue.get("project") or {}).get("name") not in projects:
            raise RuntimeError("The Linear issue left the selected projects after discovery.")
        if labels := self.config.get("labels"):
            if "labels" in truncated:
                raise RuntimeError("Linear returned incomplete labels for a label-filtered issue.")
            if not any(label.get("name") in labels for label in issue["labels"]):
                raise RuntimeError("The Linear issue no longer has any selected labels.")
        self.record_query_membership(item.item_id, matches=True)
        parent = issue.get("parent")
        if parent and (parent.get("team") or {}).get("key") not in self.config["team_keys"]:
            issue["parent"] = {"identifier": parent["identifier"]}
        comments = issue.pop("comments", [])
        comments.sort(key=lambda c: (parse_source_time(c["createdAt"]), c["id"]))
        files = LinearFiles()
        if issue["description"] is not None:
            issue["description"] = files.stabilize(issue["description"], "issue_core", f"{uuid}:core")
        for comment in comments:
            comment["body"] = files.stabilize(comment["body"], "comment", comment["id"])
        envelope = linear_envelope(
            {
                "linear_raw": 1,
                "issue": issue,
                "comments": comments,
                "comments_included": self._include_comments,
                "truncated": bool(truncated),
            },
            item.item_id,
        )
        return RawContent(
            item=item,
            body=json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
            artifacts=await files.artifacts(self._uploads()),
        )

    def _uploads(self) -> ConnectorHttpClient:
        if self._file_client is None:
            raise RuntimeError("Connect to Linear first.")
        return self._file_client

    @asynccontextmanager
    async def open_source_artifact(self, artifact: RawSourceArtifact) -> AsyncIterator[SourceArtifactDownload]:
        async with open_upload(self._uploads(), artifact) as download:
            yield download

    def raw_from_stored_input(self, item: ContentItem, body: bytes, content_type: str) -> RawContent:
        raw = RawContent(item=item, body=body, content_type=content_type)
        _read(raw)
        return raw

    async def normalize(self, raw: RawContent) -> NormalizedContent:
        envelope = _read(raw)
        issue, comments = envelope["issue"], envelope["comments"]
        core = issue_record(issue)
        parts = [f"# {core['identifier']} {core['title']}", core["description"], *core["links"]]
        for comment in comments:
            record = comment_record(comment, issue["identifier"])
            parts.extend([f"## Comment by {record['author_name'] or 'Unknown'}", record["body"]])
        return NormalizedContent(
            item=raw.item,
            markdown_body="\n\n".join(part for part in parts if part),
            source_semantics={
                SOURCE_UPDATED_AT_KEY: latest_source_time(
                    [issue["updatedAt"], *(comment["updatedAt"] for comment in comments)]
                )
            },
        )
