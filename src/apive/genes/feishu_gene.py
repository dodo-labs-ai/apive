"""Acquire Docx pages reachable through the Wiki roots shared with one Feishu or Lark app."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
from collections import Counter
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from email.message import Message
from hashlib import sha256
from typing import Any

from apive.genes.base import SourceConfigurationError
from apive.genes.document_gene import DocumentGene
from apive.genes.feishu_api import (
    API_ORIGINS,
    DOCS,
    WEB_HOSTS,
    WIKI,
    FeishuApi,
    FeishuError,
    feishu_rate_limit_wait,
    valid_token,
    wiki_id,
)
from apive.genes.feishu_markdown import (
    block_children,
    feishu_markdown,
    file_token,
    image_token,
    objects,
    valid_block_payload,
)
from apive.genes.toolkit.config import list_config, tls_verify
from apive.genes.toolkit.http import ConnectorHttpClient
from apive.genes.toolkit.pacing import shared_rate_limiter
from apive.models import (
    AbsenceAnswer,
    ConfigField,
    ConfigFieldType,
    ConfigGroup,
    ConfigOption,
    ContentItem,
    GeneConfigSchema,
    GeneMetadata,
    NormalizedContent,
    RawContent,
    ScopeListing,
    ScopeListingKind,
)
from apive.source_types.addresses import wiki_link
from apive.sources.artifacts import (
    MAX_SOURCE_ARTIFACT_STORAGE_BYTES,
    SUPPORTED_SOURCE_ARTIFACT_MEDIA_TYPES,
    RawSourceArtifact,
    SourceArtifactDownload,
    extension_for_media_type,
    normalize_source_artifact_media_type,
    parse_source_artifact_content_length,
)
from apive.sources.time import SOURCE_UPDATED_AT_KEY

logger = logging.getLogger(__name__)
FEISHU_RAW_VERSION = 1
_EMPTY_EVIDENCE = "feishu_docx_blocks_complete"
_DEPTH = 64
_ABSENCE = {
    (400, 1770003): AbsenceAnswer.ABSENT,
    (404, 1770002): AbsenceAnswer.ABSENT,
    (403, 1770032): AbsenceAnswer.HIDDEN,
}


class _RevisionChanged(RuntimeError):
    retryable = True


class FeishuGene(DocumentGene):
    listing_kinds = frozenset({ScopeListingKind.QUERY})

    @classmethod
    def metadata(cls) -> GeneMetadata:
        return GeneMetadata(
            name="feishu",
            display_name="Feishu / Lark",
            description="Sync Wiki pages shared with your Feishu or Lark app.",
            default_sync_interval_minutes=1440,
            auth_method="api_key",
            data_shape="document",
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
                        "Create a self-built app in the Feishu or Lark developer console. "
                        "Grant wiki:wiki:readonly, docx:document:readonly and drive:drive:readonly. "
                        "For names in mentions, also grant contact:user.base:readonly. "
                        "Publish the app and enter its ID and secret."
                    ),
                ),
                ConfigGroup(
                    "content",
                    "Content",
                    order=1,
                    purpose="content",
                    description=(
                        "In each Wiki space, open Space settings, select Members and add the app. "
                        "Enter at least one Wiki space or root page. Apive syncs only Docx pages."
                    ),
                ),
            ],
            fields=[
                ConfigField(
                    "edition",
                    "Region",
                    ConfigFieldType.SELECT,
                    default="feishu",
                    group="connection",
                    order=0,
                    choices=[
                        ConfigOption("feishu", "Feishu (China — open.feishu.cn)"),
                        ConfigOption("lark", "Lark (international — open.larksuite.com)"),
                    ],
                ),
                ConfigField(
                    "app_id",
                    "App ID",
                    ConfigFieldType.STRING,
                    placeholder="cli_a1b2c3d4e5f6g7h8",
                    group="connection",
                    order=1,
                ),
                ConfigField("app_secret", "App secret", ConfigFieldType.SECRET, group="connection", order=2),
                ConfigField(
                    "wiki_spaces",
                    "Wiki spaces",
                    ConfigFieldType.TAG_LIST,
                    required=False,
                    placeholder="Space ID or URL",
                    group="content",
                    order=0,
                ),
                ConfigField(
                    "wiki_nodes",
                    "Wiki root pages",
                    ConfigFieldType.TAG_LIST,
                    required=False,
                    placeholder="Page ID or URL",
                    help_text="Apive checks each root page and all its subpages for Docx pages.",
                    group="content",
                    order=1,
                ),
            ],
        )

    @classmethod
    def normalize_config(cls, config: dict) -> None:
        edition = config.setdefault("edition", "feishu")
        config["base_url"] = API_ORIGINS[edition]
        for field in ("wiki_spaces", "wiki_nodes"):
            if field not in config:
                continue
            ids = []
            for value in list_config(config[field]):
                link = wiki_link(value, space=field == "wiki_spaces")
                if link:
                    config.setdefault("web_host", link[0])
                ids.append(link[1] if link else value)
            config[field] = list(dict.fromkeys(ids))

    def __init__(self, config: dict, source_id: str) -> None:
        super().__init__(config, source_id)
        self._api: FeishuApi | None = None
        self._names: dict[str, str] = {}
        self._contacts = asyncio.Lock()
        self._contact_scope_missing = False
        self._locations: dict[str, set[str]] = {}

    async def authenticate(self) -> None:
        await self.close()
        edition = self.config.get("edition", "feishu")
        app_id, secret = self.config.get("app_id"), self.config.get("app_secret")
        if edition not in ("feishu", "lark") or not app_id or not secret:
            raise SourceConfigurationError("Select a region and enter the app ID and app secret.")
        self._client = ConnectorHttpClient(
            product_name="Feishu / Lark",
            base_url=API_ORIGINS[edition],
            timeout=60.0,
            verify=tls_verify(self.config),
            follow_redirects=False,
            provider_header_prefixes=("x-tt-logid", "x-ogw-"),
            rate_limit=feishu_rate_limit_wait,
            limiter=shared_rate_limiter(
                "feishu:" + sha256(f"{edition}:{app_id}".encode()).hexdigest()[:16], requests_per_minute=240
            ),
        )
        self._api = FeishuApi(self._client, app_id, secret)

    async def close(self) -> None:
        if self._api is not None:
            self._api.close()
            self._api = None
        self._names.clear()
        self._contact_scope_missing = False
        self.reset_scope_listing()
        await super().close()

    def reset_scope_listing(self) -> None:
        super().reset_scope_listing()
        self._locations.clear()

    @property
    def api(self) -> FeishuApi:
        if self._api is None:
            raise RuntimeError("Feishu Gene is not authenticated.")
        return self._api

    async def health_check(self) -> dict:
        try:
            await self.api.get(WIKI, page_size=1)
        except FeishuError as exc:
            if exc.refusal_status == 403:
                return {
                    "healthy": False,
                    "status_code": 403,
                    "error": "The app cannot read the Wiki. Grant wiki:wiki:readonly and publish the app.",
                }
            if exc.refusal_status == 401:
                return {
                    "healthy": False,
                    "status_code": 401,
                    "error": "The app credentials were not accepted. Check the region, app ID and app secret.",
                }
            raise
        return {"healthy": True}

    @classmethod
    def lists_scope(cls, config: Mapping[str, Any]) -> bool:
        return True

    @classmethod
    def rediscovers_documents(cls, config: Mapping[str, Any]) -> bool:
        return True

    def _roots(self) -> tuple[set[str], set[str]]:
        def roots(field: str) -> set[str]:
            ids = {wiki_id(value, space=field == "wiki_spaces") for value in list_config(self.config.get(field))}
            if None in ids:
                raise SourceConfigurationError("Enter valid Wiki space or page IDs or URLs.")
            return ids

        spaces, nodes = roots("wiki_spaces"), roots("wiki_nodes")
        if not spaces and not nodes:
            raise SourceConfigurationError("Enter at least one Wiki space or Wiki root page.")
        return spaces, nodes

    async def _node(self, token: str, *, by_object: bool = False, root: bool = False) -> dict:
        params = {"token": token}
        if by_object:
            params["obj_type"] = "docx"
        data = await self.api.get(f"{WIKI}/get_node", wiki_root=token if root else None, **params)
        node = data.get("node")
        _check_node(node)
        if node.get("obj_token" if by_object else "node_token") != token:
            raise RuntimeError("Feishu returned a different Wiki node.")
        return node

    def _item(self, node: dict, parent: str | None) -> ContentItem:
        obj, token = node["obj_token"], node["node_token"]
        edition = self.config.get("edition", "feishu")
        link = wiki_link(node.get("url") or "")
        host = link[0] if link and link[1] == token else self.config.get("web_host", WEB_HOSTS[edition])
        url = f"https://{host}/wiki/{token}"
        if wiki_link(url) != (host, token):
            raise SourceConfigurationError("Enter a valid Wiki URL.")
        edited, created = _time(node.get("obj_edit_time")), _time(node.get("node_create_time"))
        changed = max((t for t in (edited, created) if t), default=None)
        return ContentItem(
            item_id=f"feishu-{obj}",
            title=node.get("title") or obj,
            source_url=url,
            last_modified=changed or datetime.now(timezone.utc),
            content_type="text/markdown",
            space_or_project=node["space_id"],
            version=str(int(changed.timestamp())) if changed else "",
            extra={
                "obj_token": obj,
                "node_token": token,
                "space_id": node["space_id"],
                "parent_node_token": node.get("parent_node_token"),
                "parent_obj_token": parent,
                "obj_edit_time": node.get("obj_edit_time"),
            },
        )

    def _preview_limit(self) -> int | None:
        value = str(self.config.get("_apive_preview_limit", ""))
        return int(value) if value.isdecimal() and int(value) > 0 else None

    async def discover(self, since: datetime | None = None) -> AsyncIterator[ContentItem]:
        """A new shortcut can make an old document eligible while its origin supplies the URL."""
        self.reset_scope_listing()
        spaces, roots = self._roots()
        limit = self._preview_limit()
        if since is not None:
            since = since.replace(microsecond=0, tzinfo=since.tzinfo or timezone.utc)
        seen: set[str] = set()
        skipped: Counter[str] = Counter()
        pages: dict[str, dict] = {}
        parents: dict[str, str] = {}
        eligible: set[str] = set()
        locations: dict[str, set[str]] = {}

        async def visit(node: dict, depth: int, parent: str | None) -> None:
            _check_node(node)
            token = node["node_token"]
            if token in seen:
                return
            seen.add(token)
            if node["obj_type"] == "docx":
                obj = node["obj_token"]
                locations.setdefault(obj, set()).add(token)
                if parent and parent != obj:
                    parents[token] = parent
                if obj not in pages or (
                    pages[obj].get("node_type") == "shortcut" and node.get("node_type") == "origin"
                ):
                    pages[obj] = node
                times = [_time(node.get(field)) for field in ("obj_edit_time", "node_create_time")]
                latest = max(filter(None, times), default=None)
                if since is None or latest is None or latest >= since:
                    eligible.add(obj)
                parent = obj
            else:
                skipped[node["obj_type"]] += 1
            if node["has_child"] and not capped():
                if depth >= _DEPTH:
                    raise RuntimeError("Feishu Wiki exceeded the depth limit of 64.")
                await children(node["space_id"], token, depth + 1, parent)

        def capped() -> bool:
            return limit is not None and len(eligible) >= limit

        async def children(space: str, token: str | None, depth: int, parent: str | None) -> None:
            query = {"parent_node_token": token} if token else {}
            async for child in self.api.pages(
                f"{WIKI}/{space}/nodes", wiki_root=space if token is None else None, page_size=50, **query
            ):
                await visit(child, depth, parent)
                if capped():
                    break

        for space in sorted(spaces):
            if not capped():
                await children(space, None, 1, None)
        for token in sorted(roots):
            if token not in seen and not capped():
                await visit(await self._node(token, root=True), 1, None)
        logger.info(
            "Feishu Wiki walk for %s found %d Docx pages and skipped %s", self.source_id, len(pages), dict(skipped)
        )
        items = {obj: self._item(node, parents.get(node["node_token"])) for obj, node in pages.items()}
        if limit is None:
            self.record_scope_listing(ScopeListingKind.QUERY, {item.item_id for item in items.values()})
            self._locations = locations
        for obj, item in items.items():
            if obj in eligible:
                yield item

    async def list_scope(self) -> ScopeListing:
        if self._preview_limit():
            raise RuntimeError("A Feishu preview cannot list the complete scope.")
        if self._discovered_scope is None:
            async for _ in self.discover():
                pass
        return self._discovered_scope

    async def confirm_absent(self, items: Sequence[ContentItem]) -> Mapping[str, AbsenceAnswer]:
        answers = {}
        for item in items:
            try:
                await self.api.get(f"{DOCS}/{_object_id(item)}")
            except FeishuError as exc:
                answer = _ABSENCE.get((exc.status, exc.code))
                if answer is None:
                    raise
            else:
                answer = AbsenceAnswer.EXISTS
            answers[item.item_id] = answer
        return answers

    async def rediscover(self, item: ContentItem) -> ContentItem | None:
        obj = _object_id(item)
        spaces, roots = self._roots()
        token = item.extra.get("node_token")
        shortcut = None
        tried = set()
        candidates = [token] if token else []
        candidates.extend(sorted(self._locations.get(obj, set()) - set(candidates)))
        # A replaced shortcut can leave only the object lookup or another listed alias.
        candidates.append(None)
        for candidate in candidates:
            if candidate in tried:
                continue
            try:
                node = await self._node(candidate or obj, by_object=candidate is None)
            except FeishuError as exc:
                if exc.code != 131005:
                    raise
                continue
            if node["obj_type"] != "docx" or node.get("obj_token") != obj:
                continue
            if node["node_token"] in tried:
                continue
            tried.add(node["node_token"])
            if found := await self._in_scope(node, spaces, roots):
                if node.get("node_type") != "shortcut":
                    return found
                shortcut = shortcut or found
            if node.get("node_type") != "shortcut":
                tried.add(None)
        if shortcut is None and self._discovered_scope is None:
            # An object lookup can name an outside origin and omit every in-scope shortcut.
            async for current in self.discover():
                if current.item_id == item.item_id:
                    return current
        return shortcut

    async def _in_scope(self, node: dict, spaces: set[str], roots: set[str]) -> ContentItem | None:
        ancestor, parent = node, None
        for hops in range(_DEPTH + 1):
            token = ancestor.get("parent_node_token")
            in_space = ancestor["space_id"] in spaces
            if ancestor["node_token"] in roots or (in_space and (parent or not token)):
                return self._item(node, parent)
            if not token or (not roots and not in_space):
                return None
            if hops == _DEPTH:
                raise RuntimeError("Feishu Wiki ancestry exceeded 64 hops.")
            try:
                ancestor = await self._node(token)
            except FeishuError as exc:
                if exc.code != 131005:
                    raise
                return None
            if parent is None and ancestor["obj_type"] == "docx" and ancestor["obj_token"] != node["obj_token"]:
                parent = ancestor["obj_token"]

    async def _document(self, obj: str) -> dict:
        data = await self.api.get(f"{DOCS}/{obj}")
        doc = data.get("document")
        if not _valid_document(doc, obj):
            raise RuntimeError("Feishu returned an invalid Docx identity or revision.")
        return doc

    async def fetch(self, item: ContentItem) -> RawContent:
        obj = _object_id(item)
        for _ in range(2):
            document = await self._document(obj)
            blocks = [
                block async for block in self.api.pages(f"{DOCS}/{obj}/blocks", page_size=500, document_revision_id=-1)
            ]
            if (await self._document(obj))["revision_id"] == document["revision_id"]:
                break
        else:
            raise _RevisionChanged(f"Feishu document {obj} changed during both reads. Retry later.")

        envelope = {
            "feishu_raw": FEISHU_RAW_VERSION,
            "document": document,
            "revision_id": document["revision_id"],
            "blocks": blocks,
            "mention_names": await self._mention_names(blocks),
        }
        body = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        raw = self.raw_from_stored_input(item, body, "application/json")
        artifacts = tuple([artifact async for artifact in self._artifacts(obj, blocks)])
        item.title = document.get("title") or item.title
        item.version = str(document["revision_id"])
        return replace(raw, artifacts=artifacts)

    async def _mention_names(self, blocks: list[dict]) -> dict[str, str]:
        ids = sorted(
            {
                user["user_id"]
                for obj in objects(blocks)
                if isinstance(user := obj.get("mention_user"), dict) and user.get("user_id")
            }
        )
        if not ids:
            return {}
        async with self._contacts:
            missing = [user for user in ids if user not in self._names]
            for start in range(0, len(missing), 50):
                if self._contact_scope_missing:
                    break
                batch = missing[start : start + 50]
                try:
                    data = await self.api.get(
                        "/open-apis/contact/v3/users/batch", user_ids=batch, user_id_type="open_id"
                    )
                except FeishuError as exc:
                    if exc.code != 99991672 or exc.status == 401:
                        raise
                    self._contact_scope_missing = True
                    break
                users = data.get("items")
                if not isinstance(users, list):
                    raise RuntimeError("Feishu returned an incomplete contact list.")
                names = {user.get("open_id") or user.get("user_id"): user["name"] for user in users if user.get("name")}
                self._names.update({uid: names.get(uid, "") for uid in batch})
            return {uid: self._names[uid] for uid in ids if self._names.get(uid)}

    async def _artifacts(self, obj: str, blocks: list[dict]) -> AsyncIterator[RawSourceArtifact]:
        files: dict[str, dict] = {}
        images: dict[str, None] = {}
        for value in objects(blocks):
            if value.get("block_type") == 27 and (token := image_token(value.get("image"))):
                images[token] = None
            file = value.get("inline_file") or value.get("file")
            if isinstance(file, dict) and file.get("name") and valid_token(token := file_token(file)):
                files[token] = file
        for token in dict.fromkeys([*images, *files]):
            if token in images:
                async with self.api.media(token, probe=True) as response:
                    headers = response.headers
                    mime = normalize_source_artifact_media_type(headers.get("content-type"))
                    total = re.fullmatch(r"bytes 0-0/(\d+)", headers.get("content-range", ""), re.I)
                    if not total or not mime.startswith("image/"):
                        continue
                    size = int(total[1])
                    message = Message()
                    message["Content-Disposition"] = headers.get("content-disposition", "")
                    name = message.get_filename() or f"{token}{extension_for_media_type(mime)}"
            else:
                name = files[token]["name"]
                mime = mimetypes.guess_type(name)[0]
                size = parse_source_artifact_content_length(files[token].get("size"))
            if mime not in SUPPORTED_SOURCE_ARTIFACT_MEDIA_TYPES:
                continue
            if size is not None and not 0 < size <= MAX_SOURCE_ARTIFACT_STORAGE_BYTES:
                continue
            key = f"media/{token}"
            yield RawSourceArtifact(
                provider_key=key,
                provider_revision=key,
                parent_observation_type="page_body",
                parent_provider_key=f"{obj}:body",
                filename=name,
                media_type=mime,
                declared_size_bytes=size,
            )

    @asynccontextmanager
    async def open_source_artifact(self, artifact: RawSourceArtifact) -> AsyncIterator[SourceArtifactDownload]:
        if not artifact.provider_key.startswith("media/"):
            raise ValueError("Invalid Feishu media key.")
        async with self.api.media(artifact.provider_key.removeprefix("media/")) as response:
            media_type = response.headers.get("content-type")
            if not normalize_source_artifact_media_type(media_type) or response.status_code != 200:
                raise RuntimeError("Feishu returned an incomplete media download.")
            yield SourceArtifactDownload(
                chunks=response.aiter_bytes(),
                media_type=media_type,
                content_length=parse_source_artifact_content_length(response.headers.get("content-length")),
                content_encoding=response.headers.get("content-encoding"),
            )

    def raw_from_stored_input(self, item: ContentItem, body: bytes, content_type: str) -> RawContent:
        raw = RawContent(item=item, body=body, content_type=content_type)
        if not feishu_markdown(feishu_raw_envelope(raw)).strip():
            return replace(raw, authoritative_empty=True, empty_evidence=_EMPTY_EVIDENCE)
        return raw

    async def normalize(self, raw: RawContent) -> NormalizedContent:
        edited = _time(raw.item.extra.get("obj_edit_time"))
        return NormalizedContent(
            item=raw.item,
            markdown_body=feishu_markdown(feishu_raw_envelope(raw)),
            source_semantics={SOURCE_UPDATED_AT_KEY: edited.isoformat()} if edited else {},
        )


def _time(value: object) -> datetime | None:
    return datetime.fromtimestamp(int(value), timezone.utc) if value not in ("", None) else None


def _object_id(item: ContentItem) -> str:
    obj = item.item_id.removeprefix("feishu-")
    if not valid_token(obj) or item.item_id != f"feishu-{obj}" or item.extra.get("obj_token", obj) != obj:
        raise ValueError("Invalid Feishu document identity.")
    return obj


def _check_node(node: object) -> None:
    if not (
        isinstance(node, dict)
        and valid_token(node.get("node_token"))
        and valid_token(node.get("space_id"))
        and isinstance(node.get("obj_type"), str)
        and node["obj_type"]
        and isinstance(node.get("has_child"), bool)
        and (node["obj_type"] != "docx" or valid_token(node.get("obj_token")))
    ):
        raise RuntimeError("Feishu returned an incomplete Wiki node.")


def _valid_document(doc: object, obj: str) -> bool:
    return (
        isinstance(doc, dict)
        and doc.get("document_id") == obj
        and type(doc.get("revision_id")) is int
        and doc["revision_id"] >= 0
    )


def feishu_raw_envelope(raw: RawContent) -> dict:
    if raw.content_type != "application/json":
        raise ValueError("Expected a Feishu JSON document.")
    return feishu_envelope(json.loads(raw.body.decode("utf-8")), raw.item)


def feishu_envelope(envelope: object, item: ContentItem) -> dict:
    """Only one complete, connected Docx tree can attest an empty page."""
    obj = _object_id(item)
    if not (
        isinstance(envelope, dict)
        and type(envelope.get("feishu_raw")) is int
        and envelope["feishu_raw"] == FEISHU_RAW_VERSION
        and _valid_document(envelope.get("document"), obj)
        and type(envelope.get("revision_id")) is int
        and envelope["revision_id"] == envelope["document"]["revision_id"]
        and isinstance(envelope.get("mention_names"), dict)
        and all(
            isinstance(k, str) and k and isinstance(v, str) and v.strip() for k, v in envelope["mention_names"].items()
        )
        and isinstance(envelope.get("blocks"), list)
    ):
        raise ValueError(f"Invalid Feishu envelope for {item.item_id}.")
    blocks = {}
    for block in envelope["blocks"]:
        if not (
            isinstance(block, dict)
            and isinstance(block.get("block_id"), str)
            and block["block_id"]
            and block["block_id"] not in blocks
            and type(block.get("block_type")) is int
            and valid_block_payload(block)
            and isinstance(block.get("children", []), list)
            and isinstance(block.get("table", {}), dict)
            and isinstance(block_children(block), list)
            and all(isinstance(child, str) for child in block_children(block))
        ):
            raise ValueError(f"Invalid Feishu block for {obj}.")
        blocks[block["block_id"]] = block
    if [key for key, block in blocks.items() if block["block_type"] == 1] != [obj]:
        raise ValueError(f"Missing or inconsistent Feishu root for {obj}.")
    remaining = set(blocks)
    pending = [obj]
    while pending:
        key = pending.pop()
        if key not in remaining:
            raise ValueError(f"Missing or repeated Feishu block for {obj}.")
        remaining.remove(key)
        pending.extend(block_children(blocks[key]))
    if remaining:
        raise ValueError(f"Unreachable Feishu blocks for {obj}.")
    return envelope
