"""Documentation website Gene: the pages of a site that opens without a sign-in, as its readers see them.

A Source names its site by ``base_url``, the root the site check found
(:mod:`apive.genes.documentation_site`), and chooses its pages with
``page_scope``:

- ``whole_site``: every page under ``base_url``;
- ``section``: every page under ``section_url``;
- ``selected_pages``: exactly the ``page_urls``.

A whole site or a section is read from the site's sitemap when it lists a
page in scope, else by a bounded same-origin link crawl. Only a sitemap the Source declares complete
(``sitemap_authoritative``) and a list of selected pages list the scope; a
crawl never does, so a crawled Source never removes a page that disappeared.

Each page is read from the Markdown its author published for it, when the
site publishes one, else from its rendered HTML under the generator's policy
(:mod:`apive.genes.documentation_page`). The page's own images become its
revision-pinned Artifacts. Nothing is sent with a credential, and a redirect
is followed only on the site's HTTPS origin. A crawled link or a page of a
sitemap not declared complete that meets a sign-in is no page; any other
request that does fails the run at once, with a message that names the
repository a GitHub Pages site is read from instead
(:class:`DocumentationSiteSignIn`).
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import deque
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, overload
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from apive.genes.base import SourceConfigurationError
from apive.genes.document_gene import DocumentGene
from apive.genes.documentation_page import (
    author_markdown,
    author_markdown_url,
    llms_txt_markdown_url,
    llms_txt_pages,
    markdown_image_urls,
    read_rendered_page,
    rendered_page_title,
)
from apive.genes.documentation_site import (
    MAX_REDIRECTS,
    PagesLayout,
    Sitemap,
    canonical_page_url,
    canonical_site_url,
    find_sitemap,
    is_under,
    pages_layout,
    require_https_url,
    sign_in_redirect,
)
from apive.genes.toolkit.config import (
    FieldIssue,
    SourceConfigInvalid,
    bool_config,
    int_config,
    list_config,
    tls_verify,
)
from apive.genes.toolkit.http import ConnectorHttpClient
from apive.models import (
    ConfigCondition,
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
    UnlistedScopeMode,
)
from apive.pipeline.canonical_markdown import canonicalize_markdown
from apive.sources.artifacts import (
    MAX_SOURCE_ARTIFACT_STORAGE_BYTES,
    MAX_SOURCE_ARTIFACT_STORAGE_BYTES_PER_UNIT,
    RawSourceArtifact,
    SourceArtifactContractError,
    SourceArtifactDownload,
)
from apive.sources.time import SOURCE_UPDATED_AT_KEY, WESTERNMOST_ZONE, parse_source_time

logger = logging.getLogger(__name__)

__all__ = ["DocumentationSiteSignIn", "DocumentationWebsiteGene", "page_doc_id"]

PAGE_SCOPE_WHOLE_SITE = "whole_site"
PAGE_SCOPE_SECTION = "section"
PAGE_SCOPE_SELECTED_PAGES = "selected_pages"
PAGE_SCOPES = (PAGE_SCOPE_WHOLE_SITE, PAGE_SCOPE_SECTION, PAGE_SCOPE_SELECTED_PAGES)
DEFAULT_MAX_DEPTH = 5
DEFAULT_MAX_PAGES = 200
DOCUMENT_ID_PREFIX = "web-page-"
# ``ContentItem.extra`` key for the page's source time: its sitemap ``lastmod``
# or HTTP ``Last-Modified``. ``ContentItem.last_modified`` is the discovery
# marker compared with ``since``: the source time, except that a sitemap
# page's marker is the later of its ``lastmod`` marker (see ``_Lastmod``) and
# its HTTP ``Last-Modified``.
CONTENT_UPDATED_AT_KEY = "content_updated_at"
# The parent of every page image: the page's one Observation.
PAGE_OBSERVATION = ("page_content", "content")
_MARKDOWN_MEDIA_TYPES = frozenset({"text/markdown", "text/x-markdown", "text/plain"})
_HTML_MEDIA_TYPES = frozenset({"text/html", "application/xhtml+xml"})
# Links a crawl never requests: the files a page links to, such as the full
# image a lightbox opens or a PDF to download, are not pages.
_FILE_SUFFIXES = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".pdf",
    ".zip",
    ".gz",
    ".tgz",
    ".css",
    ".js",
    ".json",
    ".xml",
    ".mp4",
    ".webm",
    ".woff",
    ".woff2",
)
# The image formats an Artifact holds, by the bytes each file starts with.
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


class DocumentationSiteSignIn(SourceConfigurationError):
    """A request met a sign-in, as the site check classifies it: the run fails at once and is not retried.

    ``outcome`` is ``github_sign_in`` or ``sign_in``; ``repo_url`` names the
    repository a GitHub Pages site is built from, when its URL names one. The
    message is the run's error, which the admin reads for the Source's
    attention: a GitHub sign-in offers **Use the repository** with the
    repository the message names::

        This site needs a sign-in. Read it from its repository at https://github.com/acme/handbook.
        This site needs a sign-in. Read it from its repository.
        This site needs a sign-in, which Apive cannot use for a website.
    """

    def __init__(self, outcome: str, repo_url: str | None = None) -> None:
        self.outcome = outcome
        self.repo_url = repo_url
        if outcome == "github_sign_in":
            message = f"This site needs a sign-in. Read it from its repository{f' at {repo_url}' if repo_url else ''}."
        else:
            message = "This site needs a sign-in, which Apive cannot use for a website."
        super().__init__(message)


def page_doc_id(url: str) -> str:
    """A page's Document id: ``web-page-`` and the SHA-256 of its canonical URL."""

    return DOCUMENT_ID_PREFIX + hashlib.sha256(canonical_page_url(url).encode("utf-8")).hexdigest()


def page_scope_for_config(config: Mapping[str, Any]) -> str:
    """The configured page scope, the whole site when none is set."""

    return str(config.get("page_scope") or PAGE_SCOPE_WHOLE_SITE).strip().lower()


def scope_urls_for_config(config: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The scope URLs the configured page scope names, each with its field: the section, or the selected pages."""

    scope = page_scope_for_config(config)
    if scope == PAGE_SCOPE_SECTION:
        url = str(config.get("section_url") or "").strip()
        return [("section_url", url)] if url else []
    if scope == PAGE_SCOPE_SELECTED_PAGES:
        return [("page_urls", url) for url in list_config(config.get("page_urls"))]
    return []


class DocumentationWebsiteGene(DocumentGene):
    """The rendered pages of a documentation website."""

    listing_kinds = frozenset({ScopeListingKind.EXISTENCE})
    # Opened by ``authenticate``; never carries a credential.
    _client: ConnectorHttpClient | None = None
    # The Pages layout of the site, which names the GitHub host a sign-in redirect reaches.
    _layout: PagesLayout | None = None
    # The pages the site's llms.txt lists, read once per connection.
    _llms_txt: frozenset[str] | None = None

    def __init__(self, config: dict, source_id: str) -> None:
        super().__init__(config, source_id)
        # Page bodies discovery read, by body URL and SHA-256, until ``fetch`` hands them over.
        self._page_bodies: dict[tuple[str, str], bytes] = {}
        # Image bodies ``fetch`` read, by page and then by URL and SHA-256, until the run opens them.
        self._image_bodies: dict[str, dict[tuple[str, str], tuple[bytes, str]]] = {}

    @classmethod
    def metadata(cls) -> GeneMetadata:
        return GeneMetadata(
            name="documentation_website",
            display_name="Documentation website",
            description="Any documentation site that opens without a sign-in, GitHub Pages included",
            default_sync_interval_minutes=1440,
            auth_method="none",
            data_shape="document",
        )

    @classmethod
    def config_schema(cls) -> GeneConfigSchema:
        crawled = (ConfigCondition("page_scope", (PAGE_SCOPE_WHOLE_SITE, PAGE_SCOPE_SECTION)),)
        return GeneConfigSchema(
            groups=[
                ConfigGroup(key="connection", label="Documentation site", order=0, purpose="connection"),
                ConfigGroup(key="scope", label="Pages to sync", order=1, purpose="content"),
            ],
            fields=[
                ConfigField(
                    key="base_url",
                    label="Site URL",
                    field_type=ConfigFieldType.URL,
                    required=True,
                    placeholder="https://docs.example.com/",
                    help_text="Paste any page of the site. Apive checks that it opens and finds the site's root.",
                    group="connection",
                    order=0,
                ),
                ConfigField(
                    key="page_scope",
                    label="Sync scope",
                    field_type=ConfigFieldType.SELECT,
                    required=False,
                    choices=[
                        ConfigOption(PAGE_SCOPE_WHOLE_SITE, "Whole site"),
                        ConfigOption(PAGE_SCOPE_SECTION, "One section"),
                        ConfigOption(PAGE_SCOPE_SELECTED_PAGES, "Selected pages"),
                    ],
                    default=PAGE_SCOPE_WHOLE_SITE,
                    group="scope",
                    order=0,
                ),
                ConfigField(
                    key="section_url",
                    label="Section URL",
                    field_type=ConfigFieldType.URL,
                    required=True,
                    placeholder="https://docs.example.com/guides/",
                    help_text="Every page under this URL is synced.",
                    group="scope",
                    order=1,
                    visible_when=(ConfigCondition("page_scope", (PAGE_SCOPE_SECTION,)),),
                ),
                ConfigField(
                    key="page_urls",
                    label="Page URLs",
                    field_type=ConfigFieldType.TAG_LIST,
                    required=True,
                    placeholder="https://docs.example.com/guides/setup/",
                    help_text="Exactly these pages are synced.",
                    group="scope",
                    order=2,
                    visible_when=(ConfigCondition("page_scope", (PAGE_SCOPE_SELECTED_PAGES,)),),
                ),
                ConfigField(
                    key="max_depth",
                    label="Max crawl depth",
                    field_type=ConfigFieldType.INTEGER,
                    required=False,
                    default=str(DEFAULT_MAX_DEPTH),
                    help_text="How many links deep a crawl follows when the site has no sitemap.",
                    group="scope",
                    order=3,
                    advanced=True,
                    visible_when=crawled,
                ),
                ConfigField(
                    key="max_pages",
                    label="Max pages",
                    field_type=ConfigFieldType.INTEGER,
                    required=False,
                    default=str(DEFAULT_MAX_PAGES),
                    help_text="A sync that finds more pages stops with an error instead of syncing part of the site.",
                    group="scope",
                    order=4,
                    advanced=True,
                    visible_when=crawled,
                ),
                ConfigField(
                    key="exclude_url_patterns",
                    label="Exclude URL patterns",
                    field_type=ConfigFieldType.TAG_LIST,
                    required=False,
                    placeholder="/blog/, /archive/",
                    help_text="Regular expressions; a page whose URL matches one is not synced.",
                    group="scope",
                    order=5,
                    advanced=True,
                    visible_when=crawled,
                ),
                ConfigField(
                    key="sitemap_authoritative",
                    label="Remove pages missing from the sitemap",
                    field_type=ConfigFieldType.BOOLEAN,
                    required=False,
                    default="false",
                    help_text=(
                        "Pages missing from the sitemap are removed. "
                        "Turn this off if the sitemap lists only some pages."
                    ),
                    group="scope",
                    order=6,
                    advanced=True,
                    visible_when=crawled,
                ),
            ],
        )

    @classmethod
    def normalize_config(cls, config: dict) -> None:
        """Store ``base_url`` as the site's root folder, and refuse a scope URL that does not lie under it.

        ``https://Docs.Example.com/latest`` is stored as
        ``https://docs.example.com/latest/``. The section and the selected
        pages are stored as given; each must be an HTTPS URL on the site's
        origin, under its root.
        """

        base_url = str(config.get("base_url") or "").strip()
        if not base_url:
            return
        try:
            require_https_url(base_url)
        except ValueError as exc:
            raise SourceConfigInvalid([FieldIssue("base_url", str(exc))]) from None
        config["base_url"] = canonical_site_url(base_url)
        issues = [
            FieldIssue(key, f"{url} is not under the Site URL, {config['base_url']}")
            for key, url in scope_urls_for_config(config)
            if not is_under(url, config["base_url"])
        ]
        if issues:
            raise SourceConfigInvalid(issues)

    @property
    def _base_url(self) -> str:
        return canonical_site_url(str(self.config.get("base_url") or ""))

    @property
    def _section_url(self) -> str | None:
        if page_scope_for_config(self.config) != PAGE_SCOPE_SECTION:
            return None
        return canonical_site_url(str(self.config.get("section_url") or "")) or None

    async def authenticate(self) -> None:
        """Open the client a run reads the site with. It sends no credential."""

        try:
            require_https_url(str(self.config.get("base_url") or ""))
        except ValueError as exc:
            raise SourceConfigurationError(f"Documentation website Site URL: {exc}") from None
        await self.close()
        self._layout = pages_layout(self._base_url)
        self._client = ConnectorHttpClient(
            product_name="Documentation website",
            headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
            timeout=30.0,
            verify=tls_verify(self.config, honor_requests_ca_bundle=True),
            follow_redirects=False,
        )

    def _connected_client(self) -> ConnectorHttpClient:
        if self._client is None:
            raise RuntimeError("Documentation website is not connected: call authenticate() first")
        return self._client

    async def close(self) -> None:
        """Release the client and forget what was read through it, so the next run reads afresh."""

        await super().close()
        self._llms_txt = None
        self._page_bodies = {}
        self._image_bodies = {}

    async def _get(self, url: str) -> httpx.Response:
        """GET a page, a sitemap or a page's Markdown, following its redirects on the site's HTTPS origin.

        Each redirect is classified before it is followed, as the site check
        does: a 401, or a redirect to a sign-in page, fails the run at once
        (:class:`DocumentationSiteSignIn`) without requesting the sign-in. A
        redirect off HTTPS or to another origin is not followed; it is the
        answer, so a run never sends a request the site check would refuse.
        More than :data:`MAX_REDIRECTS` fails. The answer carries the
        redirects it followed as its ``history``.
        """

        client = self._connected_client()
        current = url
        history: list[httpx.Response] = []
        while True:
            response = await client.get(current)
            if response.status_code == 401:
                raise DocumentationSiteSignIn("sign_in")
            location = response.headers.get("location") if response.is_redirect else None
            if not location:
                break
            target = urljoin(current, location)
            outcome = sign_in_redirect(current, target, self._layout)
            if outcome is not None:
                repo_url = self._layout.repo_url if outcome == "github_sign_in" and self._layout else None
                raise DocumentationSiteSignIn(outcome, repo_url)
            hop, origin = urlsplit(target), urlsplit(current)
            if hop.scheme.lower() != "https" or hop.netloc.lower() != origin.netloc.lower():
                break
            if len(history) >= MAX_REDIRECTS:
                raise RuntimeError(f"Documentation website {url} redirected more than {MAX_REDIRECTS} times")
            history.append(response)
            current = target
        response.history = history
        return response

    # -- scope --

    @classmethod
    def lists_scope(cls, config: Mapping[str, Any]) -> bool:
        """Selected pages list themselves; a whole site or a section lists from a sitemap declared complete.

        A link crawl reaches only the pages currently linked, and a sitemap
        the Source does not declare complete may leave pages out, so neither
        lists.
        """

        scope = page_scope_for_config(config)
        if scope == PAGE_SCOPE_SELECTED_PAGES:
            return True
        return scope in PAGE_SCOPES and bool_config(config, "sitemap_authoritative", default=False)

    @classmethod
    def unlisted_scope_mode(cls, config: Mapping[str, Any]) -> UnlistedScopeMode:
        """A whole site or a section without a complete sitemap is read by link crawl or by a partial sitemap."""

        return UnlistedScopeMode(
            mode="pages read by link crawl or by a sitemap not declared complete",
            suggestion=(
                "Turn on Remove pages missing from the sitemap when the site's sitemap lists every page, "
                "or choose Selected pages."
            ),
        )

    async def list_scope(self) -> ScopeListing:
        """Every selected page, or every page the complete sitemap lists under the scope.

        A run that discovered returns its own listing. A selected page that
        cannot be read, and a sitemap that cannot be read whole, fail the
        listing.
        """

        if not self.lists_scope(self.config):
            raise ValueError("This documentation website configuration does not list its scope")
        if self._discovered_scope is not None:
            return self._discovered_scope
        if page_scope_for_config(self.config) == PAGE_SCOPE_SELECTED_PAGES:
            doc_ids = []
            for url in self._selected_pages():
                item = await self._page_item(url)
                self._forget_body(item)
                doc_ids.append(item.item_id)
        else:
            doc_ids = [page_doc_id(url) for url, _lastmod in await self._complete_sitemap_pages()]
        return ScopeListing(kind=ScopeListingKind.EXISTENCE, doc_ids=frozenset(doc_ids))

    def _selected_pages(self) -> list[str]:
        return list_config(self.config.get("page_urls"))

    async def discover(self, since: datetime | None = None) -> AsyncIterator[ContentItem]:
        scope = page_scope_for_config(self.config)
        if scope not in PAGE_SCOPES:
            raise SourceConfigurationError(f"Unsupported documentation website page scope: {scope}")
        if scope == PAGE_SCOPE_SELECTED_PAGES:
            listed: set[str] = set()
            for url in self._selected_pages():
                item = await self._page_item(url)
                listed.add(item.item_id)
                if self._yields(item, since):
                    yield item
            # Every selected page was read: the selected pages are the scope.
            self.record_scope_listing(ScopeListingKind.EXISTENCE, listed)
            return

        if bool_config(self.config, "sitemap_authoritative", default=False):
            # The sitemap lists every page: a page it no longer lists is gone.
            # A sitemap that cannot be read fails discovery; a crawl would list less.
            items = await self._sitemap_items(await self._complete_sitemap_pages(), complete=True)
            for item in items:
                if self._yields(item, since):
                    yield item
            self.record_scope_listing(ScopeListingKind.EXISTENCE, {item.item_id for item in items})
            return

        sitemap = await find_sitemap(self._get, self._base_url, self._section_url)
        pages = self._scoped_pages(sitemap) if sitemap is not None else []
        if pages:
            for item in await self._sitemap_items(pages, complete=False):
                if self._yields(item, since):
                    yield item
            return

        # Without a sitemap that lists a page in scope, a bounded crawl reads
        # the site. It proves only the pages currently linked, never the whole
        # site, so it records no listing.
        async for item in self._crawl(since):
            yield item

    def _yields(self, item: ContentItem, since: datetime | None) -> bool:
        """Whether discovery yields ``item``, changed at or after ``since``; a page it skips lets go of its body."""

        if _is_modified_since(item.last_modified, since):
            return True
        self._forget_body(item)
        return False

    async def _complete_sitemap_pages(self) -> list[tuple[str, str | None]]:
        """The scope's pages from the sitemap declared complete.

        Raise when no sitemap can be read whole, or when the sitemap lists
        pages but none under ``base_url``: a sitemap of ``http://`` URLs, or
        of another host, such as one a generator wrote for the site's
        ``github.io`` address while it is served on its own domain, is not
        this site's, and an empty listing from it would remove every page.
        """

        sitemap = await find_sitemap(self._get, self._base_url, self._section_url, strict=True)
        if sitemap is None:
            raise RuntimeError(
                f"No sitemap of {self._base_url} could be read, and Remove pages missing from the sitemap is on"
            )
        if sitemap.pages and not any(is_under(url, self._base_url) for url, _lastmod in sitemap.pages):
            listed = urlsplit(sitemap.pages[0][0])
            raise SourceConfigurationError(
                f"The sitemap {sitemap.url} lists pages at {listed.scheme}://{listed.netloc}, none under the "
                f"Site URL, {self._base_url}. Fix the site's sitemap, or turn off Remove pages missing from the sitemap."
            )
        return self._scoped_pages(sitemap)

    def _scoped_pages(self, sitemap: Sitemap) -> list[tuple[str, str | None]]:
        """The sitemap's pages in scope, each once by its canonical URL, in that order and within Max pages.

        Each keeps the URL the sitemap names, which a run requests, and its ``lastmod``.
        """

        pages: dict[str, tuple[str, str | None]] = {}
        for url, lastmod in sitemap.pages:
            canonical = canonical_page_url(url)
            if canonical not in pages and self._in_scope(canonical):
                pages[canonical] = (url, lastmod)
        return _within_max_pages([pages[canonical] for canonical in sorted(pages)], self.config)

    async def _sitemap_items(self, pages: list[tuple[str, str | None]], *, complete: bool) -> list[ContentItem]:
        """The sitemap's pages, each once.

        A complete sitemap lists the scope, so a page it names that cannot be
        read as itself fails the run. Any other sitemap may name a page since
        removed or moved (:meth:`_page_item`), and two of its entries may
        lead to one page.
        """

        items: dict[str, ContentItem] = {}
        for url, lastmod_value in pages:
            if complete:
                item = await self._page_item(url)
            else:
                item = await self._page_item(url, from_partial_sitemap=True)
            if item is None:
                continue
            if item.item_id in items:
                if _body_key(item) != _body_key(items[item.item_id]):
                    self._forget_body(item)
                continue
            lastmod = _parse_lastmod(lastmod_value) if lastmod_value else None
            if lastmod is not None:
                # A lastmod may be the commit time, which a deploy can follow
                # by hours; the page's own Last-Modified is the deploy time.
                served_at = parse_source_time(item.extra.get(CONTENT_UPDATED_AT_KEY))
                item.last_modified = max(lastmod.discovery_marker, served_at or lastmod.discovery_marker)
                item.extra[CONTENT_UPDATED_AT_KEY] = lastmod.source_time.isoformat()
            items[item.item_id] = item
        return list(items.values())

    async def _crawl(self, since: datetime | None) -> AsyncIterator[ContentItem]:
        """Breadth-first from the section's root, on the site's origin, bounded by Max crawl depth and Max pages.

        Each page is requested by the link that reached it and known by the
        canonical URL it is served from, so a page linked twice, or reached
        through a redirect such as a versioned root's to ``/latest/``, is
        read once. A link to a file, an answer that is not HTML, a dead link,
        which answers a 4xx, a link that redirects off the pages to sync,
        and a link that meets a sign-in, such as a site's account page, are
        not pages and never count toward Max pages. The section's root must
        answer as an HTML page in scope, and a sign-in there fails the run.
        """

        start = self._section_url or self._base_url
        max_depth = int_config(self.config, "max_depth", default=DEFAULT_MAX_DEPTH)
        max_pages = _max_pages(self.config)
        queue: deque[tuple[str, int]] = deque([(start, 0)])
        requested: set[str] = set()
        read: set[str] = set()
        while queue:
            url, depth = queue.popleft()
            canonical = canonical_page_url(url)
            if canonical in requested or canonical in read or not self._crawls(canonical):
                continue
            requested.add(canonical)
            try:
                response = await self._get(url)
            except DocumentationSiteSignIn:
                if depth == 0:
                    raise
                continue
            if depth > 0 and _is_dead_link(response):
                continue
            if response.is_redirect:
                # Not followed: it leaves the site's HTTPS origin.
                if depth == 0:
                    raise _start_page_elsewhere(start, urljoin(str(response.url), response.headers["location"]))
                continue
            response.raise_for_status()
            page = canonical_page_url(str(response.url or url))
            html = _media_type(response) in _HTML_MEDIA_TYPES
            if depth == 0 and not self._in_scope(page):
                raise _start_page_elsewhere(start, str(response.url or url))
            if depth == 0 and not html:
                raise SourceConfigurationError(
                    f"{start} answers {_media_type(response) or 'without a content type'}, not an HTML page to "
                    "start reading the site from."
                )
            if page in read or not self._in_scope(page) or not html:
                continue
            read.add(page)
            if len(read) > max_pages:
                raise SourceConfigurationError(
                    f"Documentation website discovery reached Max pages ({max_pages}) before it read every page. "
                    "Increase Max pages, or narrow the scope to one section or with Exclude URL patterns, then retry."
                )
            item = await self._item_from_response(page, response)
            if self._yields(item, since):
                yield item
            if depth >= max_depth:
                continue
            served_url = str(response.url or url)
            for link in _links_from_html(response.content, base_url=served_url, encoding=response.charset_encoding):
                if canonical_page_url(link) not in requested | read and self._crawls(link):
                    queue.append((link, depth + 1))

    def _crawls(self, url: str) -> bool:
        """Whether a crawl requests ``url``: a link in scope that does not name a file."""

        return self._in_scope(url) and not unquote(urlsplit(url).path).lower().endswith(_FILE_SUFFIXES)

    def _in_scope(self, url: str) -> bool:
        if not is_under(url, self._base_url):
            return False
        section = self._section_url
        if section is not None and not is_under(url, section):
            return False
        return not _matches_any(url, list_config(self.config.get("exclude_url_patterns")))

    # -- pages --

    @overload
    async def _page_item(self, url: str) -> ContentItem: ...

    @overload
    async def _page_item(self, url: str, *, from_partial_sitemap: bool) -> ContentItem | None: ...

    async def _page_item(self, url: str, *, from_partial_sitemap: bool = False) -> ContentItem | None:
        """Read one page as discovery lists it: its identity, and its revision from the body a run reads.

        A selected page, or a page of a sitemap declared complete, must
        answer as itself. A page of a sitemap not declared complete may be
        gone or moved: one that answers a 4xx, meets a sign-in or
        redirects off the pages to sync is no page (``None``), and one that
        redirects to another page in scope is that page, known by the URL it
        is served from, as a crawl knows it.
        """

        canonical = canonical_page_url(url)
        if not is_under(canonical, self._base_url):
            raise SourceConfigurationError(f"{url} is not under the Site URL, {self._base_url}")
        try:
            response = await self._get(url.strip())
        except DocumentationSiteSignIn:
            if from_partial_sitemap:
                return None
            raise
        if from_partial_sitemap:
            if _is_dead_link(response) or response.is_redirect:
                return None
            response.raise_for_status()
            served = canonical_page_url(str(response.url or url))
            return await self._item_from_response(served, response) if self._in_scope(served) else None
        response.raise_for_status()
        return await self._item_from_response(canonical, response)

    async def _item_from_response(self, url: str, response: httpx.Response) -> ContentItem:
        """The item of the page ``url`` names canonically, from its answer; its body waits for ``fetch``.

        The Document links to the URL the page is served from, after its
        redirects, which is the URL its readers open; its identity is the
        canonical URL.
        """

        _require_same_page(response, url)
        body = response.content
        body_url = served_url = str(response.url or url)
        content_type = response.headers.get("content-type", "text/html") or "text/html"
        markdown_url = await self._author_markdown_url(response.content, served_url)
        if markdown_url is not None:
            markdown = await self._author_markdown(markdown_url)
            if markdown is not None:
                body, body_url, content_type = markdown, markdown_url, "text/markdown"
        header_time = _last_modified_from_headers(response.headers)
        body_hash = hashlib.sha256(body).hexdigest()
        self._page_bodies[(body_url, body_hash)] = body
        # The title normalize reads from the body, else the rendered page's, so the Document is listed and cited
        # under the title its readers see rather than its URL.
        authored = (
            author_markdown(body.decode("utf-8", errors="replace")).title if content_type == "text/markdown" else ""
        )
        title = authored or rendered_page_title(response.content)
        return ContentItem(
            item_id=page_doc_id(url),
            title=title or _title_from_url(url),
            source_url=served_url,
            last_modified=_discovery_time(header_time),
            content_type=content_type,
            version=f"sha256:{body_hash}",
            space_or_project=_site_label(self._base_url),
            extra={
                "canonical_url": url,
                # The URL the body is read from, after its redirects: the
                # page's relative links and images resolve against it.
                "body_url": body_url,
                "http_content_sha256": body_hash,
                CONTENT_UPDATED_AT_KEY: header_time.isoformat() if header_time is not None else None,
            },
        )

    async def _author_markdown_url(self, html: bytes, page_url: str) -> str | None:
        """The page's declared Markdown alternate, else its ``llms.txt`` entry; ``None`` when the site publishes neither."""

        declared = author_markdown_url(html, page_url)
        if declared is not None:
            return declared
        return llms_txt_markdown_url(await self._llms_txt_pages(), page_url)

    async def _llms_txt_pages(self) -> frozenset[str]:
        """The pages the site's ``llms.txt`` lists under ``base_url``; empty when the site publishes none.

        Only an answer says the site publishes none: a 4xx, a redirect, which
        the client does not follow, or another media type. A request that
        fails raises, so a passing outage never switches the site's pages
        from their Markdown to their HTML and back, which would change every
        page's revision twice.
        """

        if self._llms_txt is None:
            llms_txt_url = urljoin(self._base_url, "llms.txt")
            response = await self._connected_client().get(llms_txt_url)
            pages: frozenset[str] = frozenset()
            if response.status_code == 200 and _media_type(response) in _MARKDOWN_MEDIA_TYPES:
                pages = frozenset(
                    url for url in llms_txt_pages(response.text, llms_txt_url) if is_under(url, self._base_url)
                )
            self._llms_txt = pages
        return self._llms_txt

    async def _author_markdown(self, url: str) -> bytes | None:
        """The Markdown at ``url`` when it answers 200 as Markdown or plain text on the site; else ``None``.

        As for ``llms.txt``, only an answer leaves the rendered page, a
        sign-in included; a request that fails raises, and the page is read
        again by the next run.
        """

        try:
            response = await self._get(url)
        except DocumentationSiteSignIn:
            return None
        if response.status_code != 200 or _media_type(response) not in _MARKDOWN_MEDIA_TYPES:
            return None
        if not is_under(str(response.url), self._base_url):
            return None
        return response.content

    def _forget_body(self, item: ContentItem) -> None:
        self._page_bodies.pop(_body_key(item), None)

    async def fetch(self, item: ContentItem) -> RawContent:
        """The page's body as discovery read it.

        A page whose HTML differs on every request, such as one that carries
        a per-request nonce, is fetched as the revision discovery hashed. A
        body this connection did not read, as when another connection
        discovered the page, is requested again and must still have the
        revision discovery hashed.
        """

        body_url, expected_hash = _body_key(item)
        body = self._page_bodies.pop((body_url, expected_hash), None)
        if body is None:
            response = await self._get(body_url)
            response.raise_for_status()
            _require_same_page(response, body_url)
            body = response.content
            if not expected_hash or hashlib.sha256(body).hexdigest() != expected_hash:
                raise RuntimeError(f"Documentation website content changed between discovery and fetch for {body_url}")
        empty = not body.strip()
        return RawContent(
            item=item,
            body=body,
            content_type=item.content_type or "text/html",
            authoritative_empty=empty,
            empty_evidence="documentation_website_http_successful_empty_response" if empty else None,
            artifacts=() if empty else await self._page_images(item, body),
        )

    # -- images --

    async def _page_images(self, item: ContentItem, body: bytes) -> tuple[RawSourceArtifact, ...]:
        """The page's own images in a supported format, each read now and pinned by the SHA-256 of its bytes.

        An image is known by its URL without the fragment, its query kept, so
        ``/img?id=1`` and ``/img?id=2`` are two images; one whose bytes the
        page already shows, as under a cache-busting ``?v=2``, is not another.
        An image off the site, in another format or too large, or one the
        site answers with a 4xx or a redirect, stays only as its link in the
        Markdown. One that gets no answer, or a 5xx or 429 after its retries,
        fails the page, which keeps its revision until a run reads it, so a
        passing outage never drops an image's evidence.
        """

        body_url = str(item.extra.get("body_url") or item.source_url)
        if _is_markdown(item.content_type):
            urls = markdown_image_urls(body.decode("utf-8", errors="replace"), body_url)
        else:
            urls = read_rendered_page(body, body_url).images
        held: dict[tuple[str, str], tuple[bytes, str]] = {}
        self._image_bodies[item.item_id] = held
        artifacts: list[RawSourceArtifact] = []
        keys: set[str] = set()
        digests: set[str] = set()
        remaining = MAX_SOURCE_ARTIFACT_STORAGE_BYTES_PER_UNIT
        for url in urls:
            key = _image_key(url)
            if key in keys or not _is_site_image(url, self._base_url):
                continue
            keys.add(key)
            image = await self._read_image(url, min(remaining, MAX_SOURCE_ARTIFACT_STORAGE_BYTES))
            if image is None:
                continue
            content, media_type = image
            digest = hashlib.sha256(content).hexdigest()
            if digest in digests:
                continue
            digests.add(digest)
            remaining -= len(content)
            held[(url, digest)] = (content, media_type)
            artifacts.append(
                RawSourceArtifact(
                    provider_key=key,
                    parent_observation_type=PAGE_OBSERVATION[0],
                    parent_provider_key=PAGE_OBSERVATION[1],
                    provider_revision=digest,
                    filename=_image_filename(url),
                    media_type=media_type,
                    declared_size_bytes=len(content),
                    locator={"url": url},
                )
            )
        return tuple(artifacts)

    async def _read_image(self, url: str, limit: int) -> tuple[bytes, str] | None:
        """The image at ``url`` and its media type, read from its bytes; ``None`` when the site's answer is not one to keep.

        Not one to keep: any answer but 200, a redirect, which the client does
        not follow, more than ``limit`` bytes, or bytes in another format. A
        request that gets no answer, or a 5xx or 429 after its retries, raises.
        """

        async with self._connected_client().stream("GET", url) as response:
            if response.status_code != 200:
                return None
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    return None
                chunks.append(chunk)
        content = b"".join(chunks)
        media_type = _image_media_type(content)
        return (content, media_type) if media_type is not None else None

    @asynccontextmanager
    async def open_source_artifact(self, artifact: RawSourceArtifact):
        """Hand over the image ``fetch`` read; read it again, and check its bytes, when the run opens it later."""

        url = str(artifact.locator.get("url") or "").strip()
        if not url:
            raise SourceArtifactContractError("Documentation website image locator is incomplete")
        held = None
        for item_id, images in list(self._image_bodies.items()):
            held = images.pop((url, artifact.provider_revision), None)
            if held is not None:
                if not images:
                    del self._image_bodies[item_id]
                break
        if held is None:
            image = await self._read_image(url, MAX_SOURCE_ARTIFACT_STORAGE_BYTES)
            if image is None or hashlib.sha256(image[0]).hexdigest() != artifact.provider_revision:
                raise SourceArtifactContractError(f"The image {url} changed since its page was read")
            held = image
        content, media_type = held

        async def chunks() -> AsyncIterator[bytes]:
            yield content

        yield SourceArtifactDownload(chunks=chunks(), media_type=media_type, content_length=len(content))

    # -- interpretation --

    async def normalize(self, raw: RawContent) -> NormalizedContent:
        page_url = canonical_page_url(raw.item.source_url)
        semantics: dict[str, Any] = {
            "source_type": "documentation_website",
            "site_url": canonical_site_url(str(self.config.get("base_url") or "")),
            "page_url": page_url,
            "canonical_url": page_url,
            "version": raw.item.version,
            SOURCE_UPDATED_AT_KEY: raw.item.extra.get(CONTENT_UPDATED_AT_KEY),
        }
        if raw.authoritative_empty:
            semantics["title"] = raw.item.title.strip() or page_url
            return NormalizedContent(item=raw.item, markdown_body="", source_semantics=semantics)
        authored = _is_markdown(raw.content_type)
        if authored:
            page = author_markdown(raw.body.decode("utf-8", errors="replace"))
        else:
            page = read_rendered_page(raw.body, str(raw.item.extra.get("body_url") or page_url))
        title = page.title or raw.item.title.strip() or page_url
        semantics["title"] = title
        # The Markdown an author published is written in their generator's syntax, admonitions included.
        markdown = f"# {title}\n\n{canonicalize_markdown(page.markdown, admonitions=authored)}".strip() + "\n"
        return NormalizedContent(item=raw.item, markdown_body=markdown, source_semantics=semantics)

    async def health_check(self) -> dict:
        """Whether the page a run starts from opens for a reader without a sign-in; ``authenticate`` first.

        That page is the section's root, the first selected page, or the
        site's root when the whole site is read.
        """

        selected = page_scope_for_config(self.config) == PAGE_SCOPE_SELECTED_PAGES
        pages = list_config(self.config.get("page_urls")) if selected else []
        start = self._section_url or (pages[0] if pages else self._base_url)
        response = await self._get(start)
        if not response.is_success:
            raise RuntimeError(f"{start} answered HTTP {response.status_code}")
        return {"healthy": True}


def _is_markdown(content_type: str | None) -> bool:
    return str(content_type or "").split(";", 1)[0].strip().lower() in {"text/markdown", "text/x-markdown"}


def _body_key(item: ContentItem) -> tuple[str, str]:
    """The URL a page's body is read from and the SHA-256 discovery read it with."""

    return (
        str(item.extra.get("body_url") or item.source_url),
        str(item.extra.get("http_content_sha256") or "").strip(),
    )


def _media_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _is_dead_link(response: httpx.Response) -> bool:
    """Whether a page's answer says there is no page at its URL: any 4xx, such as a 404, or the 403 a bucket host answers for a missing object.

    A 401 never arrives here, since it is a sign-in, and neither does a 429,
    which the client raises once its retries run out.
    """

    return response.is_client_error


def _require_same_page(response: httpx.Response, expected_url: str) -> None:
    """Refuse an answer that came from another page than the one asked for, after its redirects."""

    final_url = canonical_page_url(str(response.url or expected_url))
    if final_url != canonical_page_url(expected_url):
        raise RuntimeError(f"Documentation website page {expected_url} redirects to another page, {final_url}")


def _start_page_elsewhere(start: str, served: str) -> SourceConfigurationError:
    """The error of a crawl whose start page is served outside the pages to sync."""

    return SourceConfigurationError(
        f"{start} is served from {served}, outside the pages to sync. "
        "Set the Site URL, or the section, to the address the site is served from."
    )


def _is_site_image(url: str, base_url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or parts.netloc.lower() != urlsplit(base_url).netloc.lower():
        return False
    return not unquote(parts.path).lower().endswith((".svg", ".svgz"))


def _image_media_type(content: bytes) -> str | None:
    for signature, media_type in _IMAGE_SIGNATURES:
        if content.startswith(signature):
            return media_type
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def _image_key(url: str) -> str:
    """An image's ``provider_key``: its URL with a lowercase scheme and host, its query kept, without the fragment."""

    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))


def _image_filename(url: str) -> str:
    name = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]).strip()
    return name or "image"


def _site_label(base_url: str) -> str:
    """The site as a project hint: the Pages repository's ``owner/repo``, else the host and root path."""

    layout = pages_layout(base_url)
    if layout is not None and layout.repository:
        return layout.repository
    parts = urlsplit(base_url)
    return (parts.netloc + parts.path).rstrip("/")


def _max_pages(config: Mapping[str, Any]) -> int:
    return int_config(config, "max_pages", default=DEFAULT_MAX_PAGES)


def _within_max_pages(pages: list[tuple[str, str | None]], config: Mapping[str, Any]) -> list[tuple[str, str | None]]:
    max_pages = _max_pages(config)
    if len(pages) > max_pages:
        raise SourceConfigurationError(
            f"Documentation website discovery found {len(pages)} pages, more than Max pages ({max_pages}). "
            "Increase Max pages, or narrow the scope to one section or with Exclude URL patterns, then retry."
        )
    return pages


def _matches_any(value: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        try:
            if re.search(pattern, value):
                return True
        except re.error:
            logger.warning("Ignoring invalid documentation website exclude pattern: %s", pattern)
    return False


def _links_from_html(html: bytes, *, base_url: str, encoding: str | None = None) -> list[str]:
    """Every followable link of a page, absolute and without its query or fragment.

    The page is decoded by the charset its response declares, else by its own
    ``<meta charset>``, else as UTF-8 or Windows-1252, so a link is read
    correctly whatever the page's encoding.
    """

    soup = BeautifulSoup(html, "html.parser", from_encoding=encoding)
    links: list[str] = []
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        parts = urlsplit(urljoin(base_url, href))
        links.append(urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")))
    return links


def _title_from_url(url: str) -> str:
    path = urlsplit(url).path.rstrip("/")
    slug = unquote(path.rsplit("/", 1)[-1]) if path else ""
    return slug.replace("-", " ").replace("_", " ").strip() or urlsplit(url).netloc


def _discovery_time(source_time: datetime | None) -> datetime:
    """``ContentItem.last_modified`` for change detection: the source time, else now."""

    return source_time or datetime.now(timezone.utc)


def _last_modified_from_headers(headers: Mapping[str, str]) -> datetime | None:
    value = headers.get("last-modified")
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class _Lastmod:
    """A sitemap ``lastmod``, as the page's source time and as its discovery marker.

    W3C Datetime lets ``lastmod`` stop at the date or the minute, and leave
    out the offset, so it may name a span of time rather than one instant.
    MkDocs, for example, stamps every page with the build date: ``2026-03-01``.

    - ``source_time`` reads it as written, at UTC when it has no offset:
      ``2026-03-01T00:00:00+00:00``.
    - ``discovery_marker``, compared with ``since``, is the latest instant it
      can name: the end of the span it states, at UTC-12 when it has no offset.

    ======================== ====================================
    ``lastmod``              ``discovery_marker`` (UTC)
    ======================== ====================================
    ``2026-03-01``           ``2026-03-02T11:59:59.999999``
    ``2026-03-01T15:00``     ``2026-03-02T03:00:59.999999``
    ``2026-03-01T15:00Z``    ``2026-03-01T15:00:59.999999``
    ``2026-03-01T15:00:30Z`` ``2026-03-01T15:00:30``
    ======================== ====================================

    Read as its start, a date-only page rebuilt at 14:00 UTC after a 09:30
    run would compare earlier than the next ``since`` and be hidden; so would
    an edit at 15:00:30 stamped ``15:00Z`` for ``since`` 15:00:10. A value with
    seconds is taken as exact.

    The page's item compares the later of this marker and the page's HTTP
    ``Last-Modified``, when it has one. A generator that writes the commit
    time as ``lastmod`` (Hugo with ``enableGitInfo``, the MkDocs git revision
    plugin) can be deployed hours after the commit, and after a run started;
    the deploy time, which most hosts serve as ``Last-Modified``, still finds
    the page. Without ``Last-Modified`` the marker alone stays the same from
    run to run, so an unchanged page reads as the same revision.
    """

    source_time: datetime
    discovery_marker: datetime


def _parse_lastmod(value: str) -> _Lastmod | None:
    """A sitemap ``lastmod`` (see :class:`_Lastmod`), or ``None`` when it is not an ISO 8601 date or time."""

    source_time = _parse_datetime(value)
    if source_time is None:
        return None
    start = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if start.tzinfo is None:
        start = start.replace(tzinfo=WESTERNMOST_ZONE)
    span = _stated_span(value)
    marker = start + span - timedelta(microseconds=1) if span else start
    return _Lastmod(source_time=source_time, discovery_marker=marker.astimezone(timezone.utc))


# The clock of an ISO 8601 time: hours, then minutes and seconds when stated.
_ISO_CLOCK = re.compile(r"\d{2}(?::?(\d{2}))?(?::?(\d{2}))?")


def _stated_span(value: str) -> timedelta:
    """How long the time an ISO 8601 value states lasts, at the precision it states it.

    A day for ``2026-03-01``, an hour for ``…T15``, a minute for ``…T15:00``,
    and nothing for a value with seconds, which is exact.
    """

    parts = re.split(r"[T ]", value, maxsplit=1)
    if len(parts) == 1:
        return timedelta(days=1)
    clock = _ISO_CLOCK.match(parts[1])
    if clock is None or clock.group(2) is not None:
        return timedelta(0)
    return timedelta(minutes=1) if clock.group(1) is not None else timedelta(hours=1)


def _parse_datetime(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_modified_since(last_modified: datetime, since: datetime | None) -> bool:
    """Whether a page whose discovery marker is ``last_modified`` changed at or after ``since``.

    A page's times have whole seconds (HTTP ``Last-Modified``, most sitemaps),
    so ``since`` is compared at whole seconds too: a page stamped 09:30:10 is
    yielded for ``since`` 09:30:10.5.
    """

    if since is None:
        return True
    candidate = last_modified if last_modified.tzinfo else last_modified.replace(tzinfo=timezone.utc)
    baseline = since if since.tzinfo else since.replace(tzinfo=timezone.utc)
    return candidate >= baseline.replace(microsecond=0)
