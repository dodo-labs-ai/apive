"""Stable references and origin-bound downloads for files embedded in Linear Markdown."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import unquote, urlsplit

from apive.genes.toolkit.http import ConnectorHttpClient
from apive.sources.artifacts import (
    MAX_SOURCE_ARTIFACT_STORAGE_BYTES,
    SUPPORTED_SOURCE_ARTIFACT_MEDIA_TYPES,
    RawSourceArtifact,
    SourceArtifactContractError,
    SourceArtifactDownload,
    normalize_source_artifact_media_type,
    parse_source_artifact_content_length,
)

UPLOAD_ORIGIN = "https://uploads.linear.app"
_URL = re.compile(
    r"""(?P<destination>\]\(\s*|\]:[ \t]+)?(?P<angle><)?"""
    r"""(?P<url>https?://(?:[^\s<>"'()]|\([^\s<>"'()]*\))+)(?(angle)>)""",
    re.IGNORECASE,
)
_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_KEY = re.compile(rf"{_UUID}/{_UUID}" + r"(?:/(?:[\w.()~+-]|%[0-9a-fA-F]{2})+)?")


def _valid_key(key: str) -> bool:
    if not _KEY.fullmatch(key):
        return False
    name = unquote(key.rsplit("/", 1)[-1])
    return name.strip() not in {"", ".", ".."} and not re.search(r"[/\\\x00-\x1f\x7f]", name)


def linear_file_reference(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc.lower() != "uploads.linear.app":
        return None
    key = parts.path.removeprefix("/")
    return key if _valid_key(key) else None


class LinearFiles:
    """One issue's uploads, owned by the first observation to name each file."""

    def __init__(self) -> None:
        self.owners: dict[str, tuple[str, str]] = {}

    def stabilize(self, text: str, observation_type: str, provider_key: str) -> str:
        def replace(match: re.Match[str]) -> str:
            matched = match["url"]
            url = matched if match["destination"] else matched.rstrip(".,;!*_~")
            key = linear_file_reference(url)
            if key is None:
                return match.group()
            self.owners.setdefault(key, (observation_type, provider_key))
            address = f"linear-file:{key}"
            if destination := match["destination"]:
                return destination + address
            name = unquote(key.rsplit("/", 1)[-1])
            label = re.sub(r"([\[\]<>*_~])", r"\\\1", name)
            return f"[{label}]({address})" + matched[len(url) :]

        return _URL.sub(replace, text)

    async def artifacts(self, client: ConnectorHttpClient) -> tuple[RawSourceArtifact, ...]:
        artifacts = []
        for key, (owner, parent) in self.owners.items():
            path = f"/{key}"
            response = await client.request("HEAD", path)
            response.raise_for_status()
            media_type = normalize_source_artifact_media_type(response.headers.get("content-type"))
            size = parse_source_artifact_content_length(response.headers.get("content-length"))
            if (
                media_type not in SUPPORTED_SOURCE_ARTIFACT_MEDIA_TYPES
                or size is None
                or size > MAX_SOURCE_ARTIFACT_STORAGE_BYTES
            ):
                continue
            artifacts.append(
                RawSourceArtifact(
                    provider_key=key,
                    provider_revision=key,
                    parent_observation_type=owner,
                    parent_provider_key=parent,
                    filename=unquote(key.rsplit("/", 1)[-1]),
                    media_type=media_type,
                    declared_size_bytes=size,
                    locator={"path": path},
                )
            )
        return tuple(artifacts)


@asynccontextmanager
async def open_upload(
    client: ConnectorHttpClient, artifact: RawSourceArtifact
) -> AsyncIterator[SourceArtifactDownload]:
    path = f"/{artifact.provider_key}"
    if not _valid_key(artifact.provider_key) or artifact.locator.get("path") != path:
        raise SourceArtifactContractError("The Linear upload path does not match its file key.")
    async with client.stream("GET", path) as response:
        response.raise_for_status()
        yield SourceArtifactDownload(
            chunks=response.aiter_bytes(),
            media_type=response.headers.get("content-type"),
            content_length=parse_source_artifact_content_length(response.headers.get("content-length")),
            content_encoding=response.headers.get("content-encoding"),
        )
