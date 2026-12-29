"""A Linear upload is identified by its path, from Markdown through download."""

from dataclasses import replace

import httpx
import pytest

from apive.genes.linear_files import LinearFiles, linear_file_reference, open_upload
from apive.pipeline.canonical_markdown import canonicalize_markdown
from apive.retrieval.documents import named_attachments
from apive.sources.artifacts import (
    MAX_SOURCE_ARTIFACT_STORAGE_BYTES,
    SourceArtifactContractError,
    read_source_artifact_bytes,
)
from apive.storage.adapters.protocols import DocumentAttachment
from tests.contracts.document_fakes.linear import TEAM, UPLOAD, _Provider, connected, stored, uuid
from tests.support.connector_http_fixture import FakeConnectorHttp


WORKSPACE = uuid(20)
FILE = uuid(21)
KEY = f"{WORKSPACE}/{FILE}"
ORIGIN = "https://uploads.linear.app"


@pytest.mark.parametrize(
    "url",
    [
        f"http://uploads.linear.app/{KEY}",
        f"https://uploads.linear.app.example.com/{KEY}",
        f"https://uploads.linear.app@other.example.com/{KEY}",
        f"https://user@uploads.linear.app/{KEY}",
        f"https://uploads.linear.app:443/{KEY}",
        f"{ORIGIN}//{KEY}",
        f"{ORIGIN}/{FILE}",
        f"{ORIGIN}/ws/{FILE}",
        f"{ORIGIN}/{WORKSPACE}/file",
        f"{ORIGIN}/{KEY}.pdf",
        f"{ORIGIN}/{KEY}/name/extra",
        f"{ORIGIN}/{KEY}/..",
        f"{ORIGIN}/{KEY}/%2e%2e",
        f"{ORIGIN}/{KEY}/a%2fb",
    ],
)
def test_only_upload_paths_are_stabilized(url):
    files = LinearFiles()
    assert linear_file_reference(url) is None
    assert files.stabilize(url, "comment", "id") == url
    assert not files.owners


def test_adjacent_references_survive_canonical_markdown_and_resolve_by_provider_key():
    files = LinearFiles()
    pdf = f"{WORKSPACE}/{uuid(22)}/p%20q.pdf"
    text = f"![a]({ORIGIN}/{KEY}?x=y)[b]({ORIGIN}/{pdf}#fragment)text"
    stable = files.stabilize(text, "issue_core", "issue:core")
    assert stable == f"![a](linear-file:{KEY})[b](linear-file:{pdf})text"
    files.stabilize(text, "comment", "comment-id")
    assert files.owners == {KEY: ("issue_core", "issue:core"), pdf: ("issue_core", "issue:core")}
    attachments = tuple(DocumentAttachment(str(i), "unrelated", key) for i, key in enumerate(files.owners))
    assert named_attachments(canonicalize_markdown(stable), attachments) == attachments


async def test_extensionless_upload_uses_head_and_get_reports_its_own_headers():
    def handle(request):
        assert request.url.host == "uploads.linear.app"
        mime = "application/pdf" if request.method == "HEAD" else "image/png"
        length = MAX_SOURCE_ARTIFACT_STORAGE_BYTES + 1 if request.url.path.endswith(uuid(22)) else 5
        if request.url.path.endswith(uuid(23)):
            mime = "text/html"
        return httpx.Response(200, headers={"Content-Type": mime, "Content-Length": str(length)}, content=b"12345")

    files = LinearFiles()
    for key in (FILE, uuid(22), uuid(23)):
        files.stabilize(f"[proof]({ORIGIN}/{WORKSPACE}/{key})", "comment", "c")
    async with FakeConnectorHttp(handle).client("https://uploads.linear.app", follow_redirects=False) as client:
        (artifact,) = await files.artifacts(client)
        assert (artifact.provider_key, artifact.provider_revision, artifact.media_type) == (
            KEY,
            KEY,
            "application/pdf",
        )
        assert (artifact.parent_observation_type, artifact.parent_provider_key) == ("comment", "c")
        async with open_upload(client, artifact) as download:
            assert (download.media_type, download.content_length) == ("image/png", 5)
        with pytest.raises(SourceArtifactContractError, match="media type changed"):
            await read_source_artifact_bytes(
                artifact=artifact, remaining_unit_bytes=100, open_artifact=lambda a: open_upload(client, a)
            )


async def test_fetch_and_open_one_image_with_no_external_card_requests():
    async with connected(_Provider()) as conn:
        raw = await conn.gene.fetch(stored(1))
        (artifact,) = raw.artifacts
        assert artifact.locator == {"path": f"/{UPLOAD}"}
        assert artifact.parent_provider_key == stored(1).extra["issue_id"] + ":core"
        assert b"signature" not in raw.body
        _, body = await read_source_artifact_bytes(
            artifact=artifact,
            remaining_unit_bytes=MAX_SOURCE_ARTIFACT_STORAGE_BYTES,
            open_artifact=conn.gene.open_source_artifact,
        )
        assert body.startswith(b"\x89PNG")
        for path in ("//evil.example.com", "https://evil.example.com/file", "/ws/other"):
            with pytest.raises(SourceArtifactContractError):
                async with conn.gene.open_source_artifact(replace(artifact, locator={"path": path})):
                    pytest.fail("Opened an untrusted locator")
        assert conn.requests[-2:] == [f"HEAD /{UPLOAD}", f"GET /{UPLOAD}"]


@pytest.mark.parametrize("redirect", ["HEAD", "GET"])
async def test_file_client_refuses_redirects(redirect):
    provider = _Provider()

    def handle(request):
        assert request.url.host in {"api.linear.app", "uploads.linear.app"}
        assert request.headers["Authorization"] == TEAM["api_key"]
        if request.method == redirect:
            return httpx.Response(302, headers={"Location": "https://evil.example.com"})
        return provider.handle(request)

    provider.http = FakeConnectorHttp(handle)
    async with connected(provider) as conn:
        with pytest.raises(httpx.HTTPStatusError) as error:
            raw = await conn.gene.fetch(stored(1))
            async with conn.gene.open_source_artifact(raw.artifacts[0]):
                pytest.fail("Redirect was accepted")
        assert error.value.response.status_code == 302


@pytest.mark.parametrize(
    "template,expected_template",
    [
        ("See {url}?signature=temporary.", "See [{label}](linear-file:{key})."),
        ("Check **{url}**!", "Check **[{label}](linear-file:{key})**!"),
    ],
)
@pytest.mark.parametrize("filename", ["", "/report%20v2.pdf"])
def test_bare_upload_resolves_as_a_named_attachment(filename, template, expected_template):
    key = KEY + filename
    label = "report v2.pdf" if filename else FILE
    files = LinearFiles()
    stable = files.stabilize(template.format(url=f"{ORIGIN}/{key}"), "comment", "c")
    assert stable == expected_template.format(label=label, key=key)
    attachment = DocumentAttachment("revision", "unrelated", key)
    assert named_attachments(canonicalize_markdown(stable), (attachment,)) == (attachment,)
    assert files.owners == {key: ("comment", "c")}


def test_markdown_destinations_keep_their_label_and_title():
    url = f"{ORIGIN}/{UPLOAD}?signature=temporary"
    text = f'![graph](<{url}> "Latency") [file]({url})'
    assert LinearFiles().stabilize(text, "comment", "c") == (
        f'![graph](linear-file:{UPLOAD} "Latency") [file](linear-file:{UPLOAD})'
    )
