"""Feishu and Lark OpenAPI. Only the selected edition decides the credential origin."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from apive.genes.base import SourceConfigurationError
from apive.genes.toolkit.http import ConnectorHttpClient, ConnectorRateLimited, retry_after_seconds
from apive.genes.toolkit.paging import CursorPage, paged_by_cursor
from apive.source_types.addresses import wiki_link

API_ORIGINS = {"feishu": "https://open.feishu.cn", "lark": "https://open.larksuite.com"}
WEB_HOSTS = {"feishu": "www.feishu.cn", "lark": "www.larksuite.com"}
WIKI = "/open-apis/wiki/v2/spaces"
DOCS = "/open-apis/docx/v1/documents"
_TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
_TOKEN = re.compile(r"[a-zA-Z0-9]+")


def valid_token(value: object) -> bool:
    return isinstance(value, str) and bool(_TOKEN.fullmatch(value))


def wiki_id(value: str, *, space: bool = False) -> str | None:
    if valid_token(value):
        return value
    link = wiki_link(value, space=space)
    return link[1] if link else None


def _payload(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def feishu_rate_limit_wait(response: httpx.Response) -> float | None:
    """A media stream has only headers until its caller reads an error body."""
    if response.status_code != 429:
        if not response.is_stream_consumed or _payload(response).get("code") not in (99991400, 1061045):
            return None
    reset = response.headers.get("x-ogw-ratelimit-reset", "").strip()
    if reset.isascii() and reset.isdigit():
        return float(reset)
    wait = retry_after_seconds(response)
    return wait if wait is not None else 2.0


class FeishuError(RuntimeError):
    """A provider answer, identified by both the HTTP status and the OpenAPI code."""

    def __init__(self, status: int, code: int | None) -> None:
        self.status = status
        self.code = code
        super().__init__(f"Feishu returned HTTP {status} with code {code}.")

    @property
    def refusal_status(self) -> int | None:
        """The credential status represented by an HTTP or OpenAPI refusal."""
        if self.status in (401, 403):
            return self.status
        if self.status in (200, 400):
            if self.code == 99991672:
                return 403
            if self.code in (10003, 10014, 99991661, 99991663, 99991664):
                return 401
        return None


def _checked(response: httpx.Response) -> dict:
    if response.is_server_error:
        response.raise_for_status()
    data = _payload(response)
    code = data.get("code")
    if type(code) is not int or code or response.status_code != 200:
        error = FeishuError(response.status_code, code if type(code) is int else None)
        if status := error.refusal_status:
            refusal = response if response.status_code == status else httpx.Response(status, request=response.request)
            raise error from httpx.HTTPStatusError(str(error), request=response.request, response=refusal)
        raise error
    return data


class FeishuApi:
    """One app's tenant token, shared by concurrent reads within one run."""

    def __init__(self, client: ConnectorHttpClient, app_id: str, app_secret: str) -> None:
        self._client = client
        self._credentials = {"app_id": app_id, "app_secret": app_secret}
        self._lock = asyncio.Lock()
        self._token = ""
        self._expires = 0.0

    def close(self) -> None:
        self._token = ""
        self._expires = 0.0
        self._credentials.clear()

    async def _ensure_token(self) -> str:
        async with self._lock:
            now = self._client.clock()
            if self._token and now < self._expires:
                return self._token
            data = _checked(await self._client.post(_TOKEN_PATH, json=self._credentials))
            token, ttl = data.get("tenant_access_token"), data.get("expire")
            if not isinstance(token, str) or not token.strip() or type(ttl) is not int or ttl <= 0:
                raise RuntimeError("Feishu returned an incomplete tenant token.")
            self._token = token
            self._expires = now + ttl - 300
            return token

    def _expired(self, error: FeishuError, token: str) -> bool:
        if error.code != 99991663:
            return False
        if token == self._token:
            self._token = ""
        return True

    async def get(self, path: str, *, wiki_root: str | None = None, **params: Any) -> dict:
        """Read the data object. An expired token allows exactly one new attempt."""
        for attempt in range(2):
            token = await self._ensure_token()
            response = await self._client.get(path, params=params, headers={"Authorization": f"Bearer {token}"})
            try:
                data = _checked(response).get("data", {})
            except FeishuError as exc:
                if wiki_root and (
                    (exc.status, exc.code) == (400, 131005) or (exc.status == 404 and exc.code in (None, 0, 131005))
                ):
                    raise SourceConfigurationError(
                        f"Wiki root {wiki_root} was not found. Restore it or remove it from the Source."
                    ) from exc
                if not self._expired(exc, token) or attempt:
                    raise
                continue
            if not isinstance(data, dict):
                raise RuntimeError(f"Feishu returned no data for {path}.")
            return data

    async def pages(self, path: str, *, wiki_root: str | None = None, **params: Any) -> AsyncIterator[dict]:
        async def fetch(cursor: str | None) -> CursorPage[dict]:
            query = params | ({"page_token": cursor} if cursor else {})
            data = await self.get(path, wiki_root=wiki_root if cursor is None else None, **query)
            items, more, after = data.get("items"), data.get("has_more"), data.get("page_token")
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise RuntimeError(f"Feishu returned invalid items for {path}.")
            if not isinstance(more, bool) or (more and (not isinstance(after, str) or not after.strip())):
                raise RuntimeError(f"Feishu returned incomplete pagination for {path}.")
            return CursorPage(items=items, has_more=more, next_cursor=after)

        async for item in paged_by_cursor(fetch):
            yield item

    @asynccontextmanager
    async def media(self, media_token: str, *, probe: bool = False) -> AsyncIterator[httpx.Response]:
        """Stream a media body or its first byte. Never replay a stream after handing it to the caller."""
        if not valid_token(media_token):
            raise ValueError("Invalid Feishu media token.")
        path = f"/open-apis/drive/v1/medias/{media_token}/download"
        for attempt in range(2):
            token = await self._ensure_token()
            headers = {"Authorization": f"Bearer {token}"}
            if probe:
                headers["Range"] = "bytes=0-0"
            async with self._client.stream("GET", path, headers=headers) as response:
                if response.is_success:
                    yield response
                    return
                await response.aread()
                if feishu_rate_limit_wait(response) is not None:
                    raise ConnectorRateLimited(
                        "Feishu limited media downloads. Retry later.", request=response.request, response=response
                    )
                try:
                    _checked(response)
                except FeishuError as exc:
                    if not self._expired(exc, token) or attempt:
                        raise
