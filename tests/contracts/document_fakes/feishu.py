"""Feishu OpenAPI with a paginated Wiki, a shortcut, an outside page and a deleted page."""

from __future__ import annotations

from contextlib import asynccontextmanager

import httpx

from apive.genes import feishu_gene
from apive.genes.feishu_api import DOCS, WIKI
from apive.genes.feishu_gene import FeishuGene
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

CONFIG = {"app_id": "cli_example", "app_secret": "sample", "edition": "feishu", "wiki_spaces": ["123"]}
AUTH = "/open-apis/auth/v3/tenant_access_token/internal"


def reply(code=0, status=200, **data):
    return httpx.Response(status, json={"code": code, "data": data}, headers={"x-tt-logid": "example"})


def token_response(token="tenant"):
    return httpx.Response(200, json={"code": 0, "tenant_access_token": token, "expire": 7200})


def node(key, parent="", *, children=False, edited=LONG_AGO, **fields):
    return {
        "node_token": key,
        "obj_token": "Doc" + key,
        "obj_type": "docx",
        "node_type": "origin",
        "parent_node_token": parent,
        "has_child": children,
        "space_id": "123",
        "title": key,
        "obj_edit_time": str(int(edited.timestamp())),
        "node_create_time": str(int(LONG_AGO.timestamp())),
        **fields,
    }


def stored(key="Root"):
    return ContentItem(
        f"feishu-Doc{key}",
        key,
        f"https://www.feishu.cn/wiki/{key}",
        LONG_AGO,
        extra={"obj_token": "Doc" + key, "node_token": key, "space_id": "123"},
    )


_TREE = [
    node("Root", children=True),
    node(
        "Shortcut", "Root", obj_token="DocMoved", node_type="shortcut", node_create_time=str(int(RECENTLY.timestamp()))
    ),
    node("Sheet", "Root", children=True, obj_type="sheet"),
    node("Moved", "Root"),
    node("Cursor", "Sheet", edited=IN_THE_CURSOR_MINUTE),
    node("Outside", space_id="456"),
]


def connected(handler, config=CONFIG):
    return _connect(FakeConnectorHttp(handler), config)


@asynccontextmanager
async def _connect(http: FakeConnectorHttp, config):
    gene = FeishuGene(dict(config), "src-feishu")
    with http.serving(feishu_gene):
        await gene.authenticate()
    try:
        yield gene, http
    finally:
        await gene.close()


class _Provider:
    def __init__(self, listing: ProviderListing) -> None:
        self.listing = listing
        self.requests: list[str] = []
        self.http = FakeConnectorHttp(self.handle)
        self.tree = [dict(entry) for entry in _TREE]
        self.bodies: dict[str, tuple[int, str]] = {}

    def handle(self, request):
        path, query = request.url.path, request.url.params
        self.requests.append(str(request.url))
        if path == AUTH:
            return token_response()
        assert request.headers["authorization"] == "Bearer tenant"
        if path == WIKI:
            return reply(items=[{"space_id": "123"}], has_more=False)
        if path.startswith(DOCS + "/"):
            obj, _, resource = path.removeprefix(DOCS + "/").partition("/")
            doc = next(n for n in self.tree if n["obj_token"] == obj and n["node_type"] == "origin")
            revision, body = self.bodies.get(obj, (1, f"Guide for {doc['title']}."))
            if not resource:
                return reply(document={"document_id": obj, "revision_id": revision, "title": doc["title"]})
            assert resource == "blocks" and query["document_revision_id"] == "-1"
            text = {"text_run": {"content": body}}
            blocks = [
                {"block_id": obj, "block_type": 1, "children": ["Text"]},
                {"block_id": "Text", "block_type": 2, "text": {"elements": [text]}},
            ]
            return reply(items=blocks, has_more=False)
        if path == WIKI + "/get_node":
            field = "obj_token" if query.get("obj_type") == "docx" else "node_token"
            found = next((n for n in self.tree if n[field] == query["token"]), None)
            return reply(node=found) if found else reply(131005, 400)
        assert path == WIKI + "/123/nodes" and query["page_size"] == "50"
        if self.listing == ProviderListing.FAILED:
            return reply(1, 503)
        if self.listing == ProviderListing.TRUNCATED:
            return reply(items=[], has_more=True)
        parent = query.get("parent_node_token", "")
        children = [n for n in self.tree if n["space_id"] == "123" and n["parent_node_token"] == parent]
        start = int(query.get("page_token", 0))
        return reply(items=children[start : start + 1], has_more=start + 1 < len(children), page_token=str(start + 1))


class FeishuFakes(DocumentConnectorFakes):
    listing_configs = {
        "space": ListingConfig(CONFIG, True, "feishu-DocCursor"),
        "subtree": ListingConfig({**CONFIG, "wiki_spaces": [], "wiki_nodes": ["Root"]}, True, "feishu-DocCursor"),
    }
    retry_waits = {429: (4, 4), 503: (4, 4)}

    @asynccontextmanager
    async def connect(self, config, listing=ProviderListing.COMPLETE):
        provider = _Provider(listing)
        async with _connect(provider.http, config) as (gene, http):
            yield FakeConnection(gene, provider.requests, http.clients, http.waits)

    @asynccontextmanager
    async def reading_by_id(self, status):
        requests = []

        def handle(request):
            requests.append(str(request.url))
            if request.url.path == AUTH:
                return token_response()
            assert request.url.path.startswith(DOCS + "/")
            # The suite's Gone scenario is a deleted Docx, which Feishu reports as 400/1770003.
            code = {410: 1770003, 404: 1770002, 403: 1770032, 200: 0}.get(status, 1)
            response = reply(code, 400 if status == 410 else status)
            response.headers["Retry-After"] = "4"
            return response

        async with connected(handle) as (gene, http):
            yield FakeConnection(gene, requests, http.clients, http.waits), [stored(), stored("Moved")]

    def rediscover_candidates(self, config):
        return [stored(key) for key in ("Root", "Cursor", "Moved", "Gone", "Outside")]


FAKES = FeishuFakes()
