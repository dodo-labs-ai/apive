from __future__ import annotations

import asyncio
import json

import pytest

import apive.client.capability_discovery as discovery
from apive.client.api_target import (
    LEGACY_CAPABILITY_PATH,
    UPGRADE_GUIDE_URL,
    Edition,
    TargetConfigurationError,
    capability_document,
    legacy_capability_document,
)


class _Response:
    def __init__(self, body: bytes, *, content_type: str = "application/json") -> None:
        self.body = body
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, limit: int) -> bytes:
        return self.body[:limit]


def test_discovery_fetches_exact_origin_well_known_document(monkeypatch):
    captured: dict[str, object] = {}
    body = json.dumps(capability_document(Edition.CLOUD)).encode("utf-8")

    class _Opener:
        def open(self, request, timeout):
            captured.update(url=request.full_url, accept=request.get_header("Accept"), timeout=timeout)
            return _Response(body)

    monkeypatch.setattr(discovery, "build_opener", lambda *_handlers: _Opener())

    target = discovery.discover_target("https://memory.example.com/")

    assert target.edition is Edition.CLOUD
    assert captured == {
        "url": "https://memory.example.com/.well-known/apive",
        "accept": "application/json",
        "timeout": 10.0,
    }


def test_discovery_fails_closed_on_wrong_media_type_or_oversized_body(monkeypatch):
    class _Opener:
        response = _Response(b"{}", content_type="text/html")

        def open(self, request, timeout):
            return self.response

    opener = _Opener()
    monkeypatch.setattr(discovery, "build_opener", lambda *_handlers: opener)

    with pytest.raises(TargetConfigurationError, match="apive_capability_content_type_invalid"):
        discovery.discover_target("https://memory.example.com")

    opener.response = _Response(b"x" * (discovery.MAX_CAPABILITY_BYTES + 1))
    with pytest.raises(TargetConfigurationError, match="apive_capability_too_large"):
        discovery.discover_target("https://memory.example.com")


# What a MemForge plugin, released before the rename, checks in the document it
# reads at /.well-known/memforge, in the order it checks it.
_MEMFORGE_KEYS = {"protocol", "protocol_version", "edition", "api_base", "health_path", "authentication"}


def _memforge_discovery_error(document: dict) -> str:
    if set(document) != _MEMFORGE_KEYS:
        return "memforge_capability_schema_invalid"
    if document["protocol"] != "memforge":
        return "memforge_capability_protocol_invalid"
    if type(document["protocol_version"]) is not int or document["protocol_version"] != 1:
        return "memforge_capability_version_unsupported"
    return "accepted"


@pytest.mark.parametrize("edition", list(Edition))
def test_a_memforge_plugin_stops_at_the_legacy_document_with_the_upgrade_error(edition):
    assert _memforge_discovery_error(legacy_capability_document(edition)) == "memforge_capability_version_unsupported"


def test_the_server_answers_the_legacy_path_as_json_with_the_upgrade_guide(tmp_path):
    from fastapi.testclient import TestClient

    from tests.server.test_workspace_contract import _app

    app, database = _app(tmp_path)
    try:
        with TestClient(app) as client:
            response = client.get(LEGACY_CAPABILITY_PATH)
    finally:
        asyncio.run(database.close())

    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "application/json"
    assert response.headers["link"] == f'<{UPGRADE_GUIDE_URL}>; rel="help"'
    assert response.json() == legacy_capability_document(Edition.OSS)


def test_a_version_mismatch_says_to_upgrade_the_plugin():
    error = TargetConfigurationError("apive_capability_version_unsupported")

    assert error.code == "apive_capability_version_unsupported"
    assert str(error).startswith("apive_capability_version_unsupported: ")
    assert "upgrade the plugin" in str(error) and UPGRADE_GUIDE_URL in str(error)
    assert str(TargetConfigurationError("apive_origin_required")) == "apive_origin_required"
