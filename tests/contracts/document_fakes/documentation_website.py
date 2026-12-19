"""A fake documentation website, published with a sitemap.

The site ``handbook`` holds the pages ``guides/setup/``, changed long ago,
and ``guides/deploy/``, changed in the cursor's minute, under the section
``guides``; ``other/faq/`` lies outside it. ``guides/setup/`` shows one PNG
image of the site, which becomes its Artifact. A truncated listing is a
sitemap index whose child sitemap cannot be read, and ``deploy`` no longer
exists; a failed one answers 500.

A page's time is its sitemap ``lastmod`` with seconds and an offset, or its
HTTP ``Last-Modified``, which has whole seconds; discovery compares each with
``since`` itself.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from email.utils import format_datetime

import httpx

from apive.genes import documentation_website_gene
from apive.genes.documentation_website_gene import DocumentationWebsiteGene, page_doc_id
from tests.support.connector_http_fixture import FakeConnectorHttp
from tests.contracts.document_fakes import (
    IN_THE_CURSOR_MINUTE,
    LONG_AGO,
    RECENTLY,
    DocumentConnectorFakes,
    FakeConnection,
    ListingConfig,
    ProviderListing,
)

# page path -> changed at
PAGES: dict[str, datetime] = {"guides/setup": LONG_AGO, "guides/deploy": IN_THE_CURSOR_MINUTE, "other/faq": RECENTLY}

SITE = "https://docs.example.test/handbook"
DIAGRAM = b"\x89PNG\r\n\x1a\n" + b"diagram"


class _Provider:
    def __init__(self, listing: ProviderListing) -> None:
        self.listing = listing
        self.requests: list[str] = []
        self.http = FakeConnectorHttp(self.handle)

    def connection(self, gene: DocumentationWebsiteGene) -> FakeConnection:
        return FakeConnection(gene=gene, requests=self.requests, clients=self.http.clients, waits=self.http.waits)

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(f"{request.method} {url}")
        if self.listing is ProviderListing.FAILED:
            return httpx.Response(500, text="error")
        if url == f"{SITE}/sitemap.xml":
            return self._sitemap()
        if url == f"{SITE}/guides/setup/diagram.png":
            return httpx.Response(200, content=DIAGRAM, headers={"Content-Type": "image/png"})
        page_path = url.removeprefix(f"{SITE}/").removesuffix("/")
        if (
            url.endswith("/")
            and page_path in PAGES
            and not (self.listing is ProviderListing.TRUNCATED and page_path == "guides/deploy")
        ):
            image = '<p><img src="diagram.png" alt="Deploy flow"></p>' if page_path == "guides/setup" else ""
            return httpx.Response(
                200,
                text=(
                    '<html><head><meta name="generator" content="mkdocs"></head><body><main class="md-content">'
                    f'<h1 id="page">{page_path}<a class="headerlink" href="#page">¶</a></h1>'
                    f"<p>Body</p>{image}</main></body></html>"
                ),
                headers={"Content-Type": "text/html", "Last-Modified": format_datetime(PAGES[page_path], usegmt=True)},
            )
        if url == f"{SITE}/":
            return httpx.Response(200, text="<main><h1>Handbook</h1></main>", headers={"Content-Type": "text/html"})
        return httpx.Response(404, text="missing")

    def _sitemap(self) -> httpx.Response:
        if self.listing is ProviderListing.TRUNCATED:
            # An index whose only child cannot be read lists less than the site holds.
            return httpx.Response(
                200,
                text=(
                    '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    f"<sitemap><loc>{SITE}/sitemap-1.xml</loc></sitemap></sitemapindex>"
                ),
            )
        entries = "".join(
            f"<url><loc>{SITE}/{page_path}/</loc><lastmod>{changed_at.isoformat()}</lastmod></url>"
            for page_path, changed_at in PAGES.items()
        )
        return httpx.Response(
            200, text=f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'
        )


class DocumentationWebsiteFakes(DocumentConnectorFakes):
    listing_configs = {
        "authoritative-sitemap": ListingConfig(
            {
                "base_url": f"{SITE}/",
                "page_scope": "section",
                "section_url": f"{SITE}/guides/",
                "sitemap_authoritative": True,
            },
            walks_scope=True,
            edited_in_the_cursor_minute=page_doc_id(f"{SITE}/guides/deploy"),
        ),
        "selected-pages": ListingConfig(
            {
                "base_url": f"{SITE}/",
                "page_scope": "selected_pages",
                "page_urls": [f"{SITE}/guides/setup/", f"{SITE}/guides/deploy/"],
            },
            walks_scope=True,
            edited_in_the_cursor_minute=page_doc_id(f"{SITE}/guides/deploy"),
        ),
    }
    non_listing_configs = {
        "crawl-or-sitemap": {"base_url": f"{SITE}/", "page_scope": "section", "section_url": f"{SITE}/guides/"},
    }

    @asynccontextmanager
    async def connect(
        self,
        config: Mapping[str, object],
        listing: ProviderListing = ProviderListing.COMPLETE,
    ) -> AsyncIterator[FakeConnection]:
        provider = _Provider(listing)
        gene = DocumentationWebsiteGene(config=dict(config), source_id="src-contract")
        with provider.http.serving(documentation_website_gene):
            await gene.authenticate()
        try:
            yield provider.connection(gene)
        finally:
            await gene.close()


FAKES = DocumentationWebsiteFakes()
