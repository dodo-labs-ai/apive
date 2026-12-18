"""GitHub Repository Gene -- syncs repository files as source documents.

A selected file is one Document. A Markdown file's images that the same
pinned tree holds become that file's Artifacts (ADR 0014, ADR 0060): an image
is read with the file that shows it, whether or not the scope also selects it
as a file of its own.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from apive.genes.document_gene import DocumentGene
from apive.genes.local_markdown_gene import _to_markdown
from apive.genes.toolkit.markdown_images import markdown_image_sources
from apive.genes.toolkit.config import (
    FieldIssue,
    SourceConfigInvalid,
    int_config,
    list_config,
    resolve_pat,
    tls_verify,
)
from apive.genes.toolkit.github_api import (
    GitHubApi,
    GitHubRepository,
    GitHubTreeSelectionExceeded,
    github_rate_limit_wait,
)
from apive.genes.toolkit.http import AnsweredByIntermediary, ConnectorHttpClient, provider_answer
from apive.genes.toolkit.github_repo import (
    DEFAULT_INCLUDE_EXTENSIONS,
    GITHUB_SYMLINK_MODE,
    build_github_repo_doc_id,
    GitHubBlobBuffer,
    GitHubResolvedTreeEntry,
    GitHubTreeEntryResolver,
    decode_github_text,
    github_content_paths,
    github_content_type,
    github_content_type_is_binary,
    github_exclude_paths,
    github_extension_allowed,
    github_include_extensions,
    github_include_paths,
    github_markdown_file_revision,
    github_markdown_image_path,
    github_path_in_scope,
    github_path_is_excluded,
    normalize_github_scope_paths,
    normalize_github_relative_path,
    parse_github_repo_url,
    validate_github_file_mode,
)
from apive.models import (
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
from apive.client.repo_identity import normalize_repo_identifier
from apive.sources.time import SOURCE_UPDATED_AT_KEY, latest_source_time
from apive.sources.artifacts import (
    MAX_SOURCE_ARTIFACT_STORAGE_BYTES,
    MAX_SOURCE_ARTIFACT_STORAGE_BYTES_PER_UNIT,
    SOURCE_ARTIFACT_INFERENCE_IMAGE_FORMATS,
    SUPPORTED_SOURCE_ARTIFACT_MEDIA_TYPES,
    RawSourceArtifact,
    SourceArtifactContractError,
    SourceArtifactDownload,
    parse_source_artifact_content_length,
)

logger = logging.getLogger(__name__)
# Why a selected binary file, an image or a PDF, has no text body: its content is its Artifact.
_BINARY_FILE_EMPTY_EVIDENCE = "github_binary_file_has_no_text_body"

__all__ = ["RepositoryPagesSource", "GitHubRepoGene", "github_renamed_from"]

GITHUB_REPO_CONTENT_ROLE = "repository_file"
GITHUB_REPO_SOURCE_TYPE = "github_repo"
DEFAULT_MAX_FILES = 500
# ``ContentItem.extra`` key for the file's latest commit time at the collection commit.
LAST_COMMIT_AT_KEY = "last_commit_at"
# The media types a Markdown file's image becomes an Artifact in: the images a model reads.
MARKDOWN_IMAGE_MEDIA_TYPES = frozenset(SOURCE_ARTIFACT_INFERENCE_IMAGE_FORMATS)
# MkDocs' configuration files, and the folder it reads pages from when one names none.
_MKDOCS_CONFIGS = ("mkdocs.yml", "mkdocs.yaml")
_MKDOCS_DEFAULT_DOCS_DIR = "docs"
_MKDOCS_DOCS_DIR = re.compile(r"""^docs_dir\s*:\s*['"]?([^'"#\r\n]+?)['"]?\s*(?:#.*)?$""", re.MULTILINE)


def github_renamed_from(
    *,
    source_id: str,
    repo_url: str,
    repo_ref: str,
    previous_filename: object,
    rename_evidence_authoritative: object,
) -> str | None:
    """The ``renamed_from`` of a discovered file: the Document id of the path it was renamed from.

    Only authoritative evidence names a predecessor, such as a validated
    Compare API ``renamed`` record, which reports ``previous_filename`` once.
    A matching blob SHA is never read as a rename, because a copy followed by
    a delete looks the same.
    """

    if rename_evidence_authoritative is not True or not previous_filename:
        return None
    return build_github_repo_doc_id(
        source_id=source_id,
        repo_url=repo_url,
        repo_ref=repo_ref,
        relative_path=normalize_github_relative_path(str(previous_filename)),
    )


@dataclass(frozen=True)
class _RepoRef:
    repo_url: str
    origin: str
    host: str
    owner: str
    repo: str

    @property
    def repository(self) -> GitHubRepository:
        return GitHubRepository(origin=self.origin, owner=self.owner, name=self.repo)


@dataclass(frozen=True)
class RepositoryPagesSource:
    """Where a GitHub Pages site built from the repository keeps its pages, as setup suggests it.

    ``folder`` is the folder to sync: MkDocs' ``docs_dir``, else ``docs``
    when the repository has one, else ``None`` for the whole repository.
    ``page_file`` is the Markdown file that builds the page the person
    pasted, when the tree holds one.
    """

    folder: str | None
    page_file: str | None


@dataclass(frozen=True)
class _ScopeTree:
    """The repository tree at the collected commit and the entries the configured scope selects."""

    repo_ref: _RepoRef
    ref: str
    commit_sha: str
    root_tree: str
    selected: list[dict]
    entries_by_path: dict[str, dict]
    exclude_paths: list[str]


class GitHubRepoGene(DocumentGene):
    """GitHub repository file source: the files a ref's tree selects, read through the GitHub REST API."""

    # GitHub, on github.com and on GitHub Enterprise Server, names every API answer with a request id.
    provider_header_prefixes = ("x-github-request-id",)

    listing_kinds = frozenset({ScopeListingKind.EXISTENCE})
    # Opened by ``authenticate``.
    _client: ConnectorHttpClient | None = None
    # Each tree read since ``authenticate``, by tree sha: every entry by its path.
    _trees: dict[str, dict[str, dict]]

    @classmethod
    def metadata(cls) -> GeneMetadata:
        return GeneMetadata(
            name=GITHUB_REPO_SOURCE_TYPE,
            display_name="GitHub Repository",
            description="Repository files from GitHub or GitHub Enterprise, scoped by folders and file types",
            default_sync_interval_minutes=1440,
            auth_method="github_repo",
            data_shape="document",
        )

    @classmethod
    def config_schema(cls) -> GeneConfigSchema:
        return GeneConfigSchema(
            groups=[
                ConfigGroup(key="connection", label="Repository access", order=0, purpose="connection"),
                ConfigGroup(key="scope", label="Files to sync", order=1, purpose="content"),
            ],
            fields=[
                ConfigField(
                    key="repo_url",
                    label="Repository URL",
                    field_type=ConfigFieldType.URL,
                    required=True,
                    placeholder="https://github.com/org/repo",
                    help_text="GitHub or GitHub Enterprise repository URL.",
                    group="connection",
                    order=1,
                ),
                ConfigField(
                    key="pat",
                    label="Personal Access Token",
                    field_type=ConfigFieldType.SECRET,
                    required=False,
                    help_text="Optional token for private repositories. Leave blank for public repositories.",
                    group="connection",
                    order=2,
                ),
                ConfigField(
                    key="ref",
                    label="Branch, Tag, or Commit",
                    field_type=ConfigFieldType.STRING,
                    required=False,
                    default="main",
                    placeholder="main",
                    help_text="Git ref to sync. Leave as main unless the repository uses another branch.",
                    group="scope",
                    order=0,
                ),
                ConfigField(
                    key="include_paths",
                    label="Folders or Files",
                    field_type=ConfigFieldType.TAG_LIST,
                    required=False,
                    placeholder="Payroll Processing/, Flexible Payroll/README.md",
                    help_text="Repo-relative folders or files to sync. Empty means the whole repository, filtered by extension.",
                    group="scope",
                    order=1,
                    widget="github_repo_paths",
                ),
                ConfigField(
                    key="exclude_paths",
                    label="Folders or Files to Exclude",
                    field_type=ConfigFieldType.TAG_LIST,
                    required=False,
                    placeholder="docs/archived/, docs/outdated.md",
                    help_text="Repository-relative folders or files to leave out. Exclusions override selected paths.",
                    group="scope",
                    order=2,
                    widget="github_repo_paths",
                ),
                ConfigField(
                    key="include_extensions",
                    label="File Extensions",
                    field_type=ConfigFieldType.TAG_LIST,
                    required=False,
                    default=DEFAULT_INCLUDE_EXTENSIONS,
                    placeholder=DEFAULT_INCLUDE_EXTENSIONS,
                    help_text="Text-like extensions to sync. Binary assets are skipped unless explicitly allowed.",
                    group="scope",
                    order=3,
                    advanced=True,
                ),
                ConfigField(
                    key="max_files",
                    label="Max Files",
                    field_type=ConfigFieldType.INTEGER,
                    required=False,
                    default=str(DEFAULT_MAX_FILES),
                    help_text="Stop with an error if the selected scope contains more files.",
                    group="scope",
                    order=4,
                    advanced=True,
                ),
            ],
        )

    @classmethod
    def normalize_config(cls, config: dict) -> None:
        repo_url = str(config.get("repo_url") or "").strip()
        if repo_url:
            try:
                repo_ref = _parse_repo_url(repo_url)
            except ValueError as exc:
                raise SourceConfigInvalid([FieldIssue("repo_url", str(exc))]) from None
            config["repo_url"] = repo_ref.repo_url
            config["base_url"] = repo_ref.origin
        if not str(config.get("ref") or "").strip():
            config["ref"] = "main"
        config["include_paths"] = normalize_github_scope_paths(list_config(config.get("include_paths")))
        config["exclude_paths"] = normalize_github_scope_paths(list_config(config.get("exclude_paths")))

    async def authenticate(self) -> None:
        """Open the client for the configured repository.

        The token is optional: a public repository is read without one. TLS
        trusts ``tls_ca_bundle``, else ``REQUESTS_CA_BUNDLE``, else the
        default trust store, so a GitHub Enterprise Server behind a private
        CA is reached however its users already trust that CA.
        """
        await self.close()
        self._repo_ref = _parse_repo_url(str(self.config.get("repo_url") or ""))
        self._trees = {}
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "apive-github-repo-source",
        }
        if str(self.config.get("pat") or "").strip() or str(self.config.get("pat_env_var") or "").strip():
            headers["Authorization"] = f"Bearer {resolve_pat(self.config, 'GitHub Repository')}"
        self._client = ConnectorHttpClient(
            product_name="GitHub",
            headers=headers,
            timeout=30.0,
            verify=tls_verify(self.config, honor_requests_ca_bundle=True),
            follow_redirects=True,
            rate_limit=github_rate_limit_wait,
            provider_header_prefixes=self.provider_header_prefixes,
        )

    def github_api(self) -> GitHubApi:
        """The configured repository's REST API, read through this Gene's client; ``authenticate`` first.

        The admin folder browse reads the tree this way, with the client and
        TLS a sync would use::

            await gene.authenticate()
            entries = await gene.github_api().tree("main", max_requests=BROWSE_TREE_REQUEST_BUDGET)
        """
        return GitHubApi(self._connected_client(), self._repo_ref.repository)

    async def pages_source(self, page_url: str, entries: list[dict]) -> RepositoryPagesSource:
        """Where the Pages site that published ``page_url`` keeps its pages in ``entries``, the tree at the ref.

        The folder is suggested, never applied: the person confirms it in the
        tree picker. The page file is the folder's Markdown file at the
        page's path below the site's root (``guide/setup/`` is
        ``guide/setup.md``, ``guide/setup/index.md`` or
        ``guide/setup/README.md``); a first segment that names no folder,
        such as a version mike publishes under (``/latest/``), is skipped.
        ``authenticate`` first.
        """

        from apive.genes.documentation_site import canonical_page_url, pages_layout

        by_path = _entries_by_path(entries)
        folder = await self._pages_folder(by_path)
        url = canonical_page_url(page_url)
        layout = pages_layout(url)
        root_path = urlsplit(layout.site_url).path if layout is not None else "/"
        # The canonical URL has no trailing slash, so the site's root page is
        # its root folder without one.
        page_path = urlsplit(url).path.rstrip("/") + "/"
        relative = page_path[len(root_path) :] if page_path.startswith(root_path) else page_path
        segments = [segment for segment in relative.split("/") if segment]
        if segments:
            segments[-1] = re.sub(r"\.html?$", "", segments[-1])
        page_file = _page_file(by_path, folder, segments) or (
            _page_file(by_path, folder, segments[1:]) if len(segments) > 1 else None
        )
        return RepositoryPagesSource(folder=folder, page_file=page_file)

    async def _pages_folder(self, by_path: Mapping[str, Mapping[str, Any]]) -> str | None:
        for name in _MKDOCS_CONFIGS:
            entry = by_path.get(name)
            if entry is None or entry.get("type") != "blob":
                continue
            text = decode_github_text(
                await self._read_text_blob(
                    blob_url=self._repo_ref.repository.blob_url(str(entry.get("sha") or "")),
                    blob_sha=str(entry.get("sha") or ""),
                    blob_size=entry.get("size"),
                    label=name,
                ),
                label=name,
            )
            declared = _MKDOCS_DOCS_DIR.search(text)
            docs_dir = declared.group(1).strip().strip("/") if declared else _MKDOCS_DEFAULT_DOCS_DIR
            if by_path.get(docs_dir, {}).get("type") == "tree":
                return docs_dir
        if by_path.get(_MKDOCS_DEFAULT_DOCS_DIR, {}).get("type") == "tree":
            return _MKDOCS_DEFAULT_DOCS_DIR
        return None

    async def health_check(self) -> dict:
        """Whether GitHub answers the repository with this credential, or without one for a public repository.

        GitHub refuses a token it does not accept even for a public
        repository, and answers 404 for a private one the token cannot read.
        ``authenticate`` first.
        """
        return await provider_answer(self.github_api().default_branch)

    def _connected_client(self) -> ConnectorHttpClient:
        if self._client is None:
            raise RuntimeError("GitHub Repository is not connected: call authenticate() first")
        return self._client

    @classmethod
    def lists_scope(cls, config: Mapping[str, Any]) -> bool:
        """The tree at the collected commit holds the whole scope."""
        return True

    async def list_scope(self) -> ScopeListing:
        """Every file the branch's tree selects at its current commit, by Document id.

        The tree at a commit is everything the repository holds in scope, so
        this is an existence listing: a file it no longer names was removed or
        renamed. Discovery reads the same tree on every run, so a run that
        discovered returns that tree's listing.
        """
        if self._discovered_scope is not None:
            return self._discovered_scope
        tree = await self._scope_tree()
        return ScopeListing(kind=ScopeListingKind.EXISTENCE, doc_ids=frozenset(self._listed_doc_ids(tree)))

    async def _scope_tree(self) -> _ScopeTree:
        """Read the repository's complete tree at the ref's current commit and select the files in scope, or raise.

        The whole tree is read, not only the selected folders, because a
        selected symbolic link resolves anywhere in it. Reading stops as soon
        as more than ``max_files`` files are selected.
        """
        github = self.github_api()
        repo_ref = self._repo_ref
        ref = str(self.config.get("ref") or "").strip()
        if not ref:
            ref = await github.default_branch()
        commit = await github.commit(ref)
        include_paths = github_include_paths(self.config)
        exclude_paths = github_exclude_paths(self.config)
        include_exts = github_include_extensions(self.config)
        max_files = int_config(self.config, "max_files", default=DEFAULT_MAX_FILES)

        def selects(entry: Mapping[str, Any]) -> bool:
            path = str(entry.get("path") or "")
            return (
                (entry.get("type") in {"blob", "commit"} or entry.get("mode") == GITHUB_SYMLINK_MODE)
                and github_path_in_scope(path, include_paths, exclude_paths)
                and github_extension_allowed(path, include_exts)
            )

        try:
            entries = await github.tree(commit.tree_sha, selects=selects, max_selected=max_files)
        except GitHubTreeSelectionExceeded as exc:
            count = str(exc.selected) if exc.exact else f"at least {exc.selected}"
            raise RuntimeError(
                f"GitHub Repository discovery matched {count} files, exceeding max_files={max_files}"
            ) from exc
        entries_by_path = _entries_by_path(entries)
        self._trees[commit.tree_sha] = entries_by_path
        return _ScopeTree(
            repo_ref=repo_ref,
            ref=ref,
            commit_sha=commit.sha,
            root_tree=commit.tree_sha,
            selected=[entry for entry in entries if selects(entry)],
            entries_by_path=entries_by_path,
            exclude_paths=exclude_paths,
        )

    def _listed_doc_ids(self, tree: _ScopeTree) -> set[str]:
        """The Document id of every file the tree selects; a file's path is part of its id."""
        return {
            build_github_repo_doc_id(
                source_id=self.source_id,
                repo_url=tree.repo_ref.repo_url,
                repo_ref=tree.ref,
                relative_path=normalize_github_relative_path(str(entry.get("path") or "")).rstrip("/"),
            )
            for entry in tree.selected
        }

    async def discover(self, since: datetime | None = None) -> AsyncIterator[ContentItem]:
        tree = await self._scope_tree()
        repo_ref = tree.repo_ref
        ref = tree.ref
        commit_sha = tree.commit_sha
        root_tree = tree.root_tree
        for entry in tree.selected:
            resolved = await self._resolve_repo_entry(
                repo_ref,
                entry,
                entries_by_path=tree.entries_by_path,
                exclude_paths=tree.exclude_paths,
            )
            path = resolved.logical_path
            content_entry = resolved.content_entry
            blob_sha = str(content_entry.get("sha") or "")
            content_type = github_content_type(path)
            resolved_content_type = github_content_type(resolved.resolved_relative_path or path)
            if resolved.symlink_chain and (
                github_content_type_is_binary(content_type)
                or github_content_type_is_binary(resolved_content_type)
            ):
                raise RuntimeError(
                    f"GitHub symlink {path} selects a binary Artifact; symlinked Artifacts are unsupported"
                )
            doc_id = build_github_repo_doc_id(
                source_id=self.source_id,
                repo_url=repo_ref.repo_url,
                repo_ref=ref,
                relative_path=path,
            )
            yield ContentItem(
                item_id=doc_id,
                title=title_from_path(path),
                source_url=_file_url(repo_ref, ref, path),
                # Discovery time. The file's source time is its commit time, read in fetch.
                last_modified=datetime.now(timezone.utc),
                content_type=content_type,
                version=blob_sha,
                space_or_project=f"{repo_ref.owner}/{repo_ref.repo}",
                labels=["github_repo"],
                extra={
                    "file_identity_contract": "repository_path",
                    "repo_url": repo_ref.repo_url,
                    "repo_host": repo_ref.host,
                    "repo_owner": repo_ref.owner,
                    "repo_name": repo_ref.repo,
                    "repo_ref": ref,
                    "relative_path": path,
                    "blob_sha": blob_sha,
                    "blob_size": content_entry.get("size"),
                    "file_mode": content_entry.get("mode"),
                    "logical_file_mode": entry.get("mode"),
                    "symlink_chain": [dict(item) for item in resolved.symlink_chain],
                    "resolved_relative_path": resolved.resolved_relative_path,
                    "commit_sha": commit_sha,
                    "root_tree_sha": root_tree,
                    "repo_blob_url": repo_ref.repository.blob_url(blob_sha),
                },
            )
        self.record_scope_listing(ScopeListingKind.EXISTENCE, self._listed_doc_ids(tree))

    async def fetch(self, item: ContentItem) -> RawContent:
        """Read the file at its pinned blob; a selected image or PDF is its Artifact instead of a text body.

        A Markdown file's images become its Artifacts (:meth:`_markdown_images`),
        and the file's revision then covers them: ``item.version`` becomes a
        hash of the file's blob sha and its images' paths and blob shas, so a
        replaced image is a new revision of every file that shows it. A file
        with no image keeps its blob sha.
        """
        try:
            validate_github_file_mode(item.extra.get("file_mode"), label=str(item.extra.get("relative_path")))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        if (
            github_content_type_is_binary(item.content_type)
            and item.content_type not in SUPPORTED_SOURCE_ARTIFACT_MEDIA_TYPES
        ):
            raise SourceArtifactContractError(
                f"GitHub selected file has unsupported binary media type: {item.content_type}"
            )
        # Kept with the item so reprocessing from the stored document reads it too.
        item.extra[LAST_COMMIT_AT_KEY] = await self._last_commit_at(item)

        if item.content_type in SUPPORTED_SOURCE_ARTIFACT_MEDIA_TYPES:
            relative_path = str(item.extra.get("relative_path") or "").strip()
            blob_sha = str(item.extra.get("blob_sha") or "").strip()
            blob_url = str(item.extra.get("repo_blob_url") or "").strip()
            if not relative_path or not blob_sha or not blob_url:
                raise SourceArtifactContractError("GitHub binary Artifact identity is incomplete")
            blob_size = item.extra.get("blob_size")
            declared_size = (
                blob_size if isinstance(blob_size, int) and not isinstance(blob_size, bool) and blob_size >= 0 else None
            )
            return RawContent(
                item=item,
                body=b"",
                content_type=item.content_type,
                authoritative_empty=True,
                empty_evidence=_BINARY_FILE_EMPTY_EVIDENCE,
                artifacts=(
                    RawSourceArtifact(
                        provider_key=relative_path,
                        parent_observation_type="file_content",
                        parent_provider_key="content",
                        provider_revision=blob_sha,
                        filename=Path(relative_path).name,
                        media_type=item.content_type,
                        declared_size_bytes=declared_size,
                        locator={
                            "blob_sha": blob_sha,
                            "blob_url": blob_url,
                        },
                    ),
                ),
            )

        try:
            raw = await self._read_text_blob(
                blob_url=str(item.extra["repo_blob_url"]),
                blob_sha=str(item.extra.get("blob_sha") or ""),
                blob_size=item.extra.get("blob_size"),
                label=str(item.extra.get("relative_path") or item.item_id),
            )
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        images = await self._markdown_images(item, raw) if item.content_type == "text/markdown" else ()
        item.version = github_markdown_file_revision(
            str(item.extra.get("blob_sha") or ""),
            {image.provider_key: image.provider_revision for image in images},
        )
        return RawContent(
            item=item,
            body=raw,
            content_type=item.content_type or "text/plain",
            authoritative_empty=not raw.strip(),
            empty_evidence=(
                "github_raw_blob_verified_empty_file"
                if not raw.strip()
                else None
            ),
            artifacts=images,
        )

    async def _markdown_images(self, item: ContentItem, body: bytes) -> tuple[RawSourceArtifact, ...]:
        """The images the Markdown file shows that the same pinned tree holds, each pinned by its blob sha.

        A reference counts when it is relative, or a ``raw`` URL of the
        repository at the configured ref or the collected commit, and its
        path, after symbolic links as for a selected file, is a PNG, JPEG,
        GIF or WebP blob that no exclusion covers, within the Artifact size
        limits. ``include_paths`` and ``include_extensions`` select files,
        not a file's images. Any other reference stays only as its link in
        the Markdown and never fails the file.
        """

        label = str(item.extra.get("relative_path") or item.item_id)
        try:
            sources = markdown_image_sources(decode_github_text(body, label=label))
        except ValueError:
            # ``normalize`` refuses the file's text with its own error.
            return ()
        if not sources:
            return ()
        repo_ref = _parse_repo_url(str(item.extra.get("repo_url") or ""))
        entries = await self._tree_entries(str(item.extra.get("root_tree_sha") or ""))
        exclude_paths = github_exclude_paths(self.config)
        markdown_path = str(item.extra.get("resolved_relative_path") or item.extra.get("relative_path") or "")
        refs = (str(item.extra.get("repo_ref") or ""), str(item.extra.get("commit_sha") or ""))
        images: dict[str, RawSourceArtifact] = {}
        remaining = MAX_SOURCE_ARTIFACT_STORAGE_BYTES_PER_UNIT
        for source in sources:
            path = github_markdown_image_path(source, markdown_path=markdown_path, repo_url=repo_ref.repo_url, refs=refs)
            entry = entries.get(path) if path is not None else None
            if entry is None or github_path_is_excluded(str(path), exclude_paths):
                continue
            try:
                resolved = await self._resolve_repo_entry(
                    repo_ref, entry, entries_by_path=entries, exclude_paths=exclude_paths
                )
            except RuntimeError:
                continue
            image_path = resolved.resolved_relative_path or resolved.logical_path
            blob_sha = str(resolved.content_entry.get("sha") or "")
            size = resolved.content_entry.get("size")
            media_type = github_content_type(image_path)
            if (
                image_path in images
                or not blob_sha
                or media_type not in MARKDOWN_IMAGE_MEDIA_TYPES
                or not isinstance(size, int)
                or isinstance(size, bool)
                or size > min(MAX_SOURCE_ARTIFACT_STORAGE_BYTES, remaining)
            ):
                continue
            remaining -= size
            images[image_path] = RawSourceArtifact(
                provider_key=image_path,
                parent_observation_type="file_content",
                parent_provider_key="content",
                provider_revision=blob_sha,
                filename=Path(image_path).name,
                media_type=media_type,
                declared_size_bytes=size,
                locator={"blob_sha": blob_sha, "blob_url": repo_ref.repository.blob_url(blob_sha)},
            )
        return tuple(images.values())

    async def _tree_entries(self, tree_sha: str) -> dict[str, dict]:
        """Every entry of the tree ``tree_sha`` names, by path: the one discovery read, else read now."""

        if not tree_sha:
            raise RuntimeError("GitHub file identity is missing its collection tree")
        entries = self._trees.get(tree_sha)
        if entries is None:
            entries = _entries_by_path(await self.github_api().tree(tree_sha))
            self._trees[tree_sha] = entries
        return entries

    @asynccontextmanager
    async def open_source_artifact(self, artifact: RawSourceArtifact):
        """Open one immutable Git blob without buffering it in the Gene."""

        blob_url = str(artifact.locator.get("blob_url") or "").strip()
        blob_sha = str(artifact.locator.get("blob_sha") or "").strip()
        if not blob_url or not blob_sha or not blob_url.rstrip("/").endswith(f"/{quote(blob_sha, safe='')}"):
            raise SourceArtifactContractError("GitHub binary Artifact locator is incomplete")
        async with self._connected_client().stream(
            "GET",
            blob_url,
            headers={"Accept": "application/vnd.github.raw+json"},
        ) as response:
            response.raise_for_status()
            yield SourceArtifactDownload(
                chunks=response.aiter_bytes(),
                # GitHub raw blob responses may use application/octet-stream.
                # The immutable tree descriptor supplies the scoped media type.
                media_type=None,
                content_length=parse_source_artifact_content_length(response.headers.get("content-length")),
                content_encoding=response.headers.get("content-encoding"),
            )

    def raw_from_stored_input(self, item: ContentItem, body: bytes, content_type: str) -> RawContent:
        """Rebuild a stored file, or a selected binary file.

        A binary file, an image or a PDF, is stored with no text body, as it was
        fetched, and its item names its media type; that is the evidence the
        fetch gave for its empty text. Its bytes come from the committed Artifact.
        """
        if item.content_type in SUPPORTED_SOURCE_ARTIFACT_MEDIA_TYPES and not body.strip():
            return RawContent(
                item=item,
                body=body,
                content_type=item.content_type,
                authoritative_empty=True,
                empty_evidence=_BINARY_FILE_EMPTY_EVIDENCE,
            )
        return super().raw_from_stored_input(item, body, content_type)

    async def normalize(self, raw: RawContent) -> NormalizedContent:
        # The body is the file itself, described by its discovered item.
        text = decode_github_text(raw.body, label=str(raw.item.extra.get("relative_path") or raw.item.item_id))
        markdown = _to_markdown(raw.content_type, text)
        semantics = {
            SOURCE_UPDATED_AT_KEY: raw.item.extra.get(LAST_COMMIT_AT_KEY),
            "source_type": GITHUB_REPO_SOURCE_TYPE,
            "repo_url": raw.item.extra.get("repo_url"),
            "repo_identifier": _validated_repo_identifier(str(raw.item.extra.get("repo_url") or "")),
            "repo_host": raw.item.extra.get("repo_host"),
            "repo_owner": raw.item.extra.get("repo_owner"),
            "repo_name": raw.item.extra.get("repo_name"),
            "repo_ref": raw.item.extra.get("repo_ref"),
            "relative_path": raw.item.extra.get("relative_path"),
            "blob_sha": raw.item.extra.get("blob_sha"),
            "content_type": raw.item.content_type,
            "canonical_url": raw.item.source_url,
        }
        if raw.item.extra.get("logical_file_mode") == GITHUB_SYMLINK_MODE:
            semantics.update({
                "logical_file_mode": GITHUB_SYMLINK_MODE,
                "symlink_chain": raw.item.extra.get("symlink_chain"),
                "resolved_relative_path": raw.item.extra.get("resolved_relative_path"),
            })
        return NormalizedContent(item=raw.item, markdown_body=markdown, source_semantics=semantics)

    async def _last_commit_at(self, item: ContentItem) -> str | None:
        """The latest commit time of the file, or its symlink target, at the collection commit.

        A blob synced before keeps the time recorded then: a later commit that
        leaves the blob unchanged does not change its content. Otherwise one
        commits request per path. GitHub lists no commit only for a path with
        no history, and a refused request tells nothing about the content; both
        leave the time unknown, and the next sync asks again.
        """

        stored_time = item.stored_extra.get(LAST_COMMIT_AT_KEY)
        if stored_time and item.stored_extra.get("blob_sha") == item.extra.get("blob_sha"):
            return str(stored_time)
        commit_sha = str(item.extra.get("commit_sha") or "").strip()
        relative_path = str(item.extra.get("relative_path") or "").strip()
        if not commit_sha or not relative_path:
            raise RuntimeError("GitHub file identity is missing its collection commit or path")
        github = self.github_api()
        commit_times = []
        for path in github_content_paths(relative_path, item.extra.get("resolved_relative_path")):
            try:
                commit_times.append(await github.latest_commit_time(path, ref=commit_sha))
            except AnsweredByIntermediary:
                raise
            except httpx.HTTPStatusError as exc:
                logger.warning("GitHub commit time for %s is unknown: %s", path, exc)
                return None
        return latest_source_time(commit_times)

    async def _resolve_repo_entry(
        self,
        repo_ref: _RepoRef,
        entry: dict,
        *,
        entries_by_path: dict[str, dict],
        exclude_paths: list[str],
    ) -> GitHubResolvedTreeEntry:
        resolver = GitHubTreeEntryResolver(
            entry,
            entries_by_path=entries_by_path,
            exclude_paths=exclude_paths,
        )
        try:
            while link := resolver.next_symlink_read():
                raw_target = await self._read_text_blob(
                    blob_url=repo_ref.repository.blob_url(link.blob_sha),
                    blob_sha=link.blob_sha,
                    blob_size=link.blob_size,
                    label=link.path,
                )
                resolver.accept_symlink_target(raw_target)
            return resolver.result()
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc

    async def _read_text_blob(
        self,
        *,
        blob_url: str,
        blob_sha: str,
        blob_size: object,
        label: str,
    ) -> bytes:
        async with self._connected_client().stream(
            "GET",
            blob_url,
            headers={"Accept": "application/vnd.github.raw+json", "Accept-Encoding": "identity"},
        ) as response:
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError("GitHub raw blob returned unsupported content encoding")
            length_header = response.headers.get("content-length")
            if length_header is not None and not re.fullmatch(r"[0-9]+", str(length_header).strip()):
                raise ValueError("GitHub raw blob has an invalid transport length")
            buffer = GitHubBlobBuffer(
                sha=blob_sha,
                size=blob_size,
                content_length=int(length_header) if length_header is not None else None,
                label=label,
            )
            async for chunk in response.aiter_bytes():
                buffer.write(chunk)
            return buffer.finish()


def _page_file(by_path: Mapping[str, Mapping[str, Any]], folder: str | None, segments: list[str]) -> str | None:
    """The Markdown file under ``folder`` that builds the page at ``segments`` below the site's root, if any."""

    base = "/".join([*([folder] if folder else []), *segments])
    stem = f"{base}/" if base else ""
    candidates = [f"{stem}index.md", f"{stem}README.md"]
    if segments:
        candidates[:0] = [f"{base}.md", f"{base}.markdown"]
    return next((path for path in candidates if by_path.get(path, {}).get("type") == "blob"), None)


def _entries_by_path(entries: list[dict]) -> dict[str, dict]:
    return {normalize_github_relative_path(str(entry.get("path") or "")).rstrip("/"): entry for entry in entries}


def _parse_repo_url(url: str) -> _RepoRef:
    value = str(url or "").strip()
    if not value:
        raise ValueError("GitHub Repository URL is required")
    try:
        parsed = parse_github_repo_url(value)
    except ValueError as exc:
        raise ValueError(str(exc).replace("repo_url", "GitHub Repository URL")) from exc
    return _RepoRef(
        repo_url=parsed["repo_url"],
        origin=parsed["origin"],
        host=parsed["host"],
        owner=parsed["owner"],
        repo=parsed["repo"],
    )


def _file_url(ref: _RepoRef, repo_ref: str, relative_path: str) -> str:
    return f"{ref.repo_url}/blob/{quote(repo_ref, safe='')}/{quote(relative_path, safe='/')}"


def title_from_path(relative_path: str) -> str:
    filename = relative_path.rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"\.[^.]+$", "", filename) or filename


def _validated_repo_identifier(repo_url: str) -> str:
    """Validate a GitHub URL and map it to the shared repository identity."""

    repo = _parse_repo_url(repo_url)
    identifier = normalize_repo_identifier(repo.repo_url)
    if identifier is None:
        raise ValueError("GitHub repository URL is required")
    return identifier
