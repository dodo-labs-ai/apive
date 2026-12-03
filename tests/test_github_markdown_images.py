"""A GitHub repository Markdown file's images are its Artifacts (ADR 0060, GitHub repository remote scope).

An image the file references inside the same pinned tree is read with the
file, pinned by its blob sha, on the server and on the device alike; the
file's revision then covers its images. A reference that does not resolve
to a supported image stays only as its link and never fails the file.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

import pytest

from memforge.genes import github_repo_gene
from memforge.genes.github_repo_gene import GitHubRepoGene
from memforge.genes.toolkit.markdown_images import markdown_image_sources
from memforge.github_repo_utils import github_markdown_file_revision, github_markdown_image_path
from memforge.local_agent.acquisition_daemon import acquire_document_source
from memforge.local_agent.document_acquisition import AcquisitionManifest, AcquisitionRequests
from memforge.models import ContentItem
from memforge.source_artifacts import RawSourceArtifact
from tests.github_api_fixture import FakeGitHub, git_blob_sha

REPO_URL = "https://github.example.test/acme/handbook"
API = "https://github.example.test/api/v3/repos/acme/handbook"
FLOW = b"\x89PNG\r\n\x1a\nflow"
LOGO = b"GIF89a-logo"
SHARED = b"\xff\xd8\xff-shared"
GUIDE = (
    b"# Deploy\n\n"
    b"![Flow](img/flow.png)\n\n"
    b"![Shared](../assets/shared.jpg \"Shared picture\")\n\n"
    b"<img src=\"https://github.example.test/acme/handbook/raw/main/brand/logo.gif\" alt=\"Logo\">\n\n"
    b"![Diagram source](img/flow.svg) ![Gone](img/missing.png) ![Elsewhere](https://cdn.example.test/x.png)\n\n"
    b"![Secret](../private/secret.png) ![Linked](img/linked.png)\n\n"
    b"```markdown\n![Example](img/example.png)\n```\n"
)
FILES = {
    "docs/guide/deploy.md": GUIDE,
    "docs/guide/plain.md": b"# Plain\n\nNo pictures here.\n",
    "docs/guide/img/flow.png": FLOW,
    "docs/guide/img/flow.svg": b"<svg/>",
    "docs/guide/img/example.png": b"\x89PNG\r\n\x1a\nexample",
    # A symbolic link to the shared image, followed as a selected file's link is.
    "docs/guide/img/linked.png": b"../../assets/shared.jpg",
    "docs/assets/shared.jpg": SHARED,
    "brand/logo.gif": LOGO,
    "docs/private/secret.png": b"\x89PNG\r\n\x1a\nsecret",
}
CONFIG = {
    "repo_url": REPO_URL,
    "ref": "main",
    "include_paths": ["docs/guide/"],
    "exclude_paths": ["docs/private/"],
    "include_extensions": ["md"],
}
DEPLOY_IMAGES = {
    "docs/guide/img/flow.png": git_blob_sha(FLOW),
    "docs/assets/shared.jpg": git_blob_sha(SHARED),
    "brand/logo.gif": git_blob_sha(LOGO),
}


def _github(files: Mapping[str, bytes] = FILES) -> FakeGitHub:
    return FakeGitHub(API, files=files, symlinks={"docs/guide/img/linked.png"})


async def _connected(github: FakeGitHub, config: Mapping[str, object] = CONFIG) -> GitHubRepoGene:
    gene = GitHubRepoGene(config=dict(config), source_id="src-handbook")
    with github.http.serving(github_repo_gene):
        await gene.authenticate()
    return gene


async def _discovered(gene: GitHubRepoGene) -> dict[str, ContentItem]:
    return {item.extra["relative_path"]: item async for item in gene.discover()}


def _artifact_summary(artifacts: tuple[RawSourceArtifact, ...]) -> dict[str, tuple[str, str, int | None]]:
    return {
        artifact.provider_key: (artifact.provider_revision, artifact.media_type, artifact.declared_size_bytes)
        for artifact in artifacts
    }


def test_markdown_image_sources_names_each_image_once_in_order_and_skips_code_and_data():
    markdown = (
        "Intro ![Flow](img/flow.png \"Flow\") and `![not](code.png)`.\n\n"
        "![Ref][diagram] ![Shortcut]\n\n"
        "<img alt='x' src='logo.gif'> ![Again](img/flow.png) ![Inline](data:image/png;base64,AA==)\n\n"
        "~~~\n![Fenced](fenced.png)\n~~~\n\n"
        "[diagram]: <img/diagram one.png>\n[shortcut]: shortcut.webp\n"
    )

    assert markdown_image_sources(markdown) == (
        "img/flow.png",
        "img/diagram one.png",
        "shortcut.webp",
        "logo.gif",
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("img/flow.png", "docs/guide/img/flow.png"),
        ("./img/flow%20chart.png?raw=1#top", "docs/guide/img/flow chart.png"),
        ("../assets/shared.jpg", "docs/assets/shared.jpg"),
        ("/brand/logo.gif", "brand/logo.gif"),
        ("../../../outside.png", None),
        ("https://github.example.test/acme/handbook/raw/main/brand/logo.gif", "brand/logo.gif"),
        ("https://github.example.test/raw/acme/handbook/commit-main/brand/logo.gif", "brand/logo.gif"),
        ("https://raw.github.example.test/acme/handbook/main/brand/logo.gif", "brand/logo.gif"),
        ("https://github.example.test/acme/handbook/raw/release/brand/logo.gif", None),
        ("https://github.example.test/acme/other/raw/main/brand/logo.gif", None),
        ("https://github.example.test/acme/handbook/blob/main/brand/logo.gif", None),
        ("https://cdn.example.test/brand/logo.gif", None),
    ],
)
def test_an_image_reference_names_a_path_of_the_same_tree_or_none(source, expected):
    assert (
        github_markdown_image_path(
            source, markdown_path="docs/guide/deploy.md", repo_url=REPO_URL, refs=("main", "commit-main")
        )
        == expected
    )


def test_a_raw_githubusercontent_url_names_a_path_of_a_github_com_repository():
    assert (
        github_markdown_image_path(
            "https://raw.githubusercontent.com/acme/handbook/main/img/a.png",
            markdown_path="README.md",
            repo_url="https://github.com/acme/handbook",
            refs=("main",),
        )
        == "img/a.png"
    )


@pytest.mark.asyncio
async def test_a_markdown_files_images_in_the_pinned_tree_are_its_artifacts():
    github = _github()
    gene = await _connected(github)
    items = await _discovered(gene)

    # include_paths and include_extensions select files, not a file's images.
    assert sorted(items) == ["docs/guide/deploy.md", "docs/guide/plain.md"]
    deploy = items["docs/guide/deploy.md"]
    raw = await gene.fetch(deploy)

    assert _artifact_summary(raw.artifacts) == {
        "docs/guide/img/flow.png": (git_blob_sha(FLOW), "image/png", len(FLOW)),
        "docs/assets/shared.jpg": (git_blob_sha(SHARED), "image/jpeg", len(SHARED)),
        "brand/logo.gif": (git_blob_sha(LOGO), "image/gif", len(LOGO)),
    }
    assert {(artifact.parent_observation_type, artifact.parent_provider_key) for artifact in raw.artifacts} == {
        ("file_content", "content")
    }
    assert deploy.version == github_markdown_file_revision(git_blob_sha(GUIDE), DEPLOY_IMAGES)
    # The Markdown keeps every link as the author wrote it.
    assert "![Gone](img/missing.png)" in (await gene.normalize(raw)).markdown_body

    [logo] = [artifact for artifact in raw.artifacts if artifact.provider_key == "brand/logo.gif"]
    async with gene.open_source_artifact(logo) as download:
        assert b"".join([chunk async for chunk in download.chunks]) == LOGO


@pytest.mark.asyncio
async def test_a_file_without_images_keeps_its_blob_sha_as_its_revision():
    gene = await _connected(_github())
    plain = (await _discovered(gene))["docs/guide/plain.md"]

    raw = await gene.fetch(plain)

    assert raw.artifacts == ()
    assert plain.version == plain.extra["blob_sha"]


@pytest.mark.asyncio
async def test_replacing_an_image_is_a_new_revision_of_the_unchanged_file_that_shows_it():
    replaced_flow = b"\x89PNG\r\n\x1a\nflow-v2"
    before = await _connected(_github())
    after = await _connected(_github({**FILES, "docs/guide/img/flow.png": replaced_flow}))
    first = (await _discovered(before))["docs/guide/deploy.md"]
    second = (await _discovered(after))["docs/guide/deploy.md"]

    await before.fetch(first)
    raw = await after.fetch(second)

    assert first.extra["blob_sha"] == second.extra["blob_sha"]
    assert first.version != second.version
    assert _artifact_summary(raw.artifacts)["docs/guide/img/flow.png"][0] == git_blob_sha(replaced_flow)


@pytest.mark.asyncio
async def test_an_image_larger_than_an_artifact_may_be_stays_a_link(monkeypatch):
    monkeypatch.setattr(github_repo_gene, "MAX_SOURCE_ARTIFACT_STORAGE_BYTES", len(FLOW) - 1)
    gene = await _connected(_github())
    deploy = (await _discovered(gene))["docs/guide/deploy.md"]

    raw = await gene.fetch(deploy)

    assert "docs/guide/img/flow.png" not in _artifact_summary(raw.artifacts)
    assert set(_artifact_summary(raw.artifacts)) == {"docs/assets/shared.jpg", "brand/logo.gif"}


@pytest.mark.asyncio
async def test_a_file_fetched_without_this_runs_discovery_reads_its_pinned_tree():
    github = _github()
    discovered = (await _discovered(await _connected(github)))["docs/guide/deploy.md"]
    fresh = await _connected(github)
    github.requests.clear()

    raw = await fresh.fetch(discovered)

    assert f"GET {API}/git/trees/{discovered.extra['root_tree_sha']}?recursive=1" in github.requests
    assert set(_artifact_summary(raw.artifacts)) == set(DEPLOY_IMAGES)


class _CapturingTransport:
    """What one device attempt hands the server: each input and each artifact body."""

    def __init__(self) -> None:
        self.inputs: list[dict] = []
        self.artifacts: dict[tuple[str, str], bytes] = {}

    async def submit_manifest(self, manifest: AcquisitionManifest) -> AcquisitionRequests:
        return AcquisitionRequests()

    async def upload_artifact(self, item: ContentItem, artifact: RawSourceArtifact, body: bytes) -> str:
        self.artifacts[(item.extra["relative_path"], artifact.provider_key)] = body
        return hashlib.sha256(body).hexdigest()

    async def held_bodies(self, body_sha256s) -> frozenset[str]:
        return frozenset()

    async def upload_input(self, package, body) -> None:
        self.inputs.append(json.loads(json.dumps(package.to_payload(), default=str)))

    async def stored_extras(self, item_ids) -> dict:
        return {}

    async def submit_answers(self, answers) -> None:
        raise AssertionError("a run without requests has nothing to answer")


@pytest.mark.asyncio
async def test_the_device_uploads_a_markdown_files_images_with_it():
    github = _github()
    gene = await _connected(github)
    transport = _CapturingTransport()

    async def connected() -> None:
        return None

    gene.authenticate = connected  # type: ignore[method-assign]
    with github.http.serving(github_repo_gene):
        await acquire_document_source(
            {"config": dict(CONFIG), "since": None},
            open_gene=lambda _config: gene,
            transport=transport,
            exports_pdf=False,
        )

    assert transport.artifacts == {
        ("docs/guide/deploy.md", "docs/guide/img/flow.png"): FLOW,
        ("docs/guide/deploy.md", "docs/assets/shared.jpg"): SHARED,
        ("docs/guide/deploy.md", "brand/logo.gif"): LOGO,
    }
    versions = {package["item"]["extra"]["relative_path"]: package["item"]["version"] for package in transport.inputs}
    assert versions == {
        "docs/guide/deploy.md": github_markdown_file_revision(git_blob_sha(GUIDE), DEPLOY_IMAGES),
        "docs/guide/plain.md": git_blob_sha(FILES["docs/guide/plain.md"]),
    }
