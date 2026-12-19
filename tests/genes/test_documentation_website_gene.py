"""The documentation website Gene: discovery, sign-in, author Markdown, page content and page images."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime, timezone

import httpx
import pytest

from apive.genes import GENE_REGISTRY, documentation_website_gene
from apive.genes.base import SourceConfigurationError
from apive.genes.documentation_website_gene import (
    DocumentationSiteSignIn,
    DocumentationWebsiteGene,
    page_doc_id,
)
from apive.genes.toolkit.config import SourceConfigInvalid
from apive.models import ConfigCondition, ConfigFieldType, ContentItem, ScopeListingKind
from apive.sources.artifacts import SourceArtifactContractError
from apive.source_types import source_type_descriptor
from tests.support.connector_http_fixture import FakeConnectorHttp

Answer = Callable[[httpx.Request], httpx.Response]

SITE = "https://docs.example.test/handbook/"
LAST_MODIFIED = {"Last-Modified": "Tue, 26 May 2026 14:51:21 GMT"}
PNG = b"\x89PNG\r\n\x1a\n" + b"pipeline"
GIF = b"GIF89a" + b"spinner"


def html(body: str, *, head: str = "", status: int = 200) -> Answer:
    """An HTML page answered afresh for each request."""

    text = f"<html><head>{head}</head><body><main>{body}</main></body></html>"
    return lambda _request: httpx.Response(status, text=text, headers={"Content-Type": "text/html", **LAST_MODIFIED})


def text(body: str, content_type: str, status: int = 200) -> Answer:
    return lambda _request: httpx.Response(status, text=body, headers={"Content-Type": content_type})


def binary(body: bytes, content_type: str) -> Answer:
    return lambda _request: httpx.Response(200, content=body, headers={"Content-Type": content_type})


def redirect(location: str, status: int = 302) -> Answer:
    return lambda _request: httpx.Response(status, headers={"Location": location})


def not_found(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(404, text="missing")


def sitemap(*urls: str, lastmod: str | None = None) -> Answer:
    stamp = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
    entries = "".join(f"<url><loc>{url}</loc>{stamp}</url>" for url in urls)
    return text(f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>', "application/xml")


class Site:
    """A documentation site behind the Gene: an answer per URL, 404 for any other; ``requests`` lists each one."""

    def __init__(self, pages: dict[str, Answer] | None = None, *, fallback: Answer = not_found) -> None:
        self.pages = pages or {}
        self.fallback = fallback
        self.requests: list[str] = []
        self.http = FakeConnectorHttp(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        return self.pages.get(str(request.url), self.fallback)(request)

    async def connect(self, config: dict, *, base_url: str = SITE) -> DocumentationWebsiteGene:
        gene = DocumentationWebsiteGene(config={"base_url": base_url, **config}, source_id="src-docs")
        with self.http.serving(documentation_website_gene):
            await gene.authenticate()
        return gene


async def discovered(gene: DocumentationWebsiteGene, since: datetime | None = None) -> list[ContentItem]:
    return [item async for item in gene.discover(since)]


def selected(*urls: str) -> dict:
    return {"page_scope": "selected_pages", "page_urls": list(urls)}


# -- the type --


def test_the_type_is_registered_with_the_documented_form():
    gene_cls = GENE_REGISTRY["documentation_website"]
    metadata = gene_cls.metadata()
    schema = gene_cls.config_schema()
    fields = {field.key: field for field in schema.fields}

    assert metadata.display_name == "Documentation website"
    assert metadata.description == "Any documentation site that opens without a sign-in, GitHub Pages included"
    assert [(group.key, group.label, group.purpose) for group in schema.groups] == [
        ("connection", "Documentation site", "connection"),
        ("scope", "Pages to sync", "content"),
    ]
    assert list(fields) == [
        "base_url",
        "page_scope",
        "section_url",
        "page_urls",
        "max_depth",
        "max_pages",
        "exclude_url_patterns",
        "sitemap_authoritative",
    ]
    assert fields["base_url"].label == "Site URL" and fields["base_url"].required
    assert [(choice.value, choice.label) for choice in fields["page_scope"].choices] == [
        ("whole_site", "Whole site"),
        ("section", "One section"),
        ("selected_pages", "Selected pages"),
    ]
    assert fields["page_scope"].default == "whole_site"
    assert fields["section_url"].visible_when == (ConfigCondition("page_scope", ("section",)),)
    assert fields["page_urls"].visible_when == (ConfigCondition("page_scope", ("selected_pages",)),)
    for key in ("max_depth", "max_pages", "exclude_url_patterns", "sitemap_authoritative"):
        assert fields[key].advanced
        assert fields[key].visible_when == (ConfigCondition("page_scope", ("whole_site", "section")),)
    assert fields["sitemap_authoritative"].help_text == (
        "Pages missing from the sitemap are removed. Turn this off if the sitemap lists only some pages."
    )
    # No credential of any kind, and none a device keeps.
    assert not any(field.field_type is ConfigFieldType.SECRET for field in schema.fields)
    descriptor = source_type_descriptor("documentation_website")
    assert descriptor.namespace_fields == ("base_url",)
    assert descriptor.credential_site_field is None


def test_normalize_config_stores_the_site_root_as_a_folder():
    config = {"base_url": "https://Docs.Example.test//handbook", "page_scope": "section", "section_url": f"{SITE}ops/"}

    DocumentationWebsiteGene.normalize_config(config)

    assert config["base_url"] == SITE
    assert config["section_url"] == f"{SITE}ops/"


@pytest.mark.parametrize(
    ("config", "key"),
    [
        ({"base_url": "http://docs.example.test/"}, "base_url"),
        (
            {"base_url": SITE, "page_scope": "section", "section_url": "https://other.example.test/handbook/ops/"},
            "section_url",
        ),
        (
            {"base_url": SITE, "page_scope": "section", "section_url": "https://docs.example.test/elsewhere/"},
            "section_url",
        ),
        ({"base_url": SITE, **selected(f"{SITE}a/", "https://other.example.test/a/")}, "page_urls"),
    ],
    ids=["not-https", "section-on-another-origin", "section-outside-the-root", "page-on-another-origin"],
)
def test_normalize_config_refuses_a_scope_url_outside_the_site(config, key):
    with pytest.raises(SourceConfigInvalid) as refused:
        DocumentationWebsiteGene.normalize_config(config)

    assert [issue.key for issue in refused.value.issues] == [key]


@pytest.mark.parametrize(
    ("config", "name"),
    [
        ({"base_url": "https://pages.github.example.test/acme/handbook/"}, "acme/handbook"),
        ({"base_url": "https://acme.github.io/handbook/"}, "acme/handbook"),
        ({"base_url": "https://abc123.pages.github.io/"}, "abc123.pages.github.io"),
        ({"base_url": "https://docs.example.test/latest/"}, "docs.example.test"),
        (
            {
                "base_url": "https://docs.example.test/latest/",
                "page_scope": "section",
                "section_url": "https://docs.example.test/latest/guides/deploy/",
            },
            "docs.example.test/guides/deploy",
        ),
        (
            {
                "base_url": "https://acme.github.io/handbook/",
                "page_scope": "section",
                "section_url": "https://acme.github.io/handbook/ops",
            },
            "acme/handbook/ops",
        ),
    ],
)
def test_the_suggested_name_is_the_pages_repository_or_the_host_and_the_section(config, name):
    suggested_name = source_type_descriptor("documentation_website").config.suggested_name

    assert suggested_name(config, config) == name


def test_a_page_is_known_by_its_canonical_url():
    expected = "web-page-" + hashlib.sha256(b"https://docs.example.test/handbook/guides/deploy").hexdigest()

    assert page_doc_id("https://Docs.Example.test/handbook//guides/deploy/?tab=2#rollback") == expected
    assert page_doc_id("https://docs.example.test/handbook/guides/deploy/index.html") == expected


# -- discovery and listing --


@pytest.mark.asyncio
async def test_selected_pages_are_read_by_their_published_url_and_list_the_scope():
    site = Site({f"{SITE}guides/deploy/": html("<h1>Deploy</h1>")})
    gene = await site.connect(selected(f"{SITE}guides/deploy/"))

    [item] = await discovered(gene)
    listing = await gene.list_scope()

    assert item.item_id == page_doc_id(f"{SITE}guides/deploy")
    # The Document links to the URL the page is served from; its identity is the canonical URL.
    assert item.source_url == f"{SITE}guides/deploy/"
    assert item.extra["canonical_url"] == f"{SITE}guides/deploy"
    assert item.version.startswith("sha256:")
    assert listing.kind is ScopeListingKind.EXISTENCE and listing.doc_ids == {item.item_id}
    assert DocumentationWebsiteGene.lists_scope({"page_scope": "selected_pages"})


@pytest.mark.asyncio
async def test_the_sitemap_robots_txt_names_is_read_first():
    site = Site(
        {
            "https://docs.example.test/robots.txt": text(
                f"User-agent: *\nSitemap: {SITE}maps/pages.xml\n", "text/plain"
            ),
            f"{SITE}maps/pages.xml": sitemap(f"{SITE}guides/deploy/", "https://docs.example.test/blog/post/"),
            f"{SITE}guides/deploy/": html("<h1>Deploy</h1>"),
        }
    )
    gene = await site.connect({"sitemap_authoritative": True})

    items = await discovered(gene)

    assert [item.source_url for item in items] == [f"{SITE}guides/deploy/"]
    assert f"{SITE}sitemap.xml" not in site.requests
    assert (await gene.list_scope()).doc_ids == {page_doc_id(f"{SITE}guides/deploy")}


@pytest.mark.asyncio
async def test_a_section_lists_only_the_sitemap_pages_under_it():
    site = Site(
        {
            f"{SITE}sitemap.xml": sitemap(f"{SITE}guides/deploy/", f"{SITE}guides/setup/", f"{SITE}faq/"),
            f"{SITE}guides/deploy/": html("<h1>Deploy</h1>"),
            f"{SITE}guides/setup/": html("<h1>Setup</h1>"),
        }
    )
    gene = await site.connect({"page_scope": "section", "section_url": f"{SITE}guides/", "sitemap_authoritative": True})

    items = await discovered(gene)

    assert [item.source_url for item in items] == [f"{SITE}guides/deploy/", f"{SITE}guides/setup/"]


@pytest.mark.asyncio
async def test_a_versioned_mkdocs_site_is_read_from_the_sitemap_of_the_version_its_root_redirects_to():
    # mike publishes each version under its own folder and sends the root to /latest/.
    pages_site = "https://pages.github.example.test/acme/handbook/"
    latest = f"{pages_site}latest/"
    site = Site(
        {
            pages_site: redirect(latest),
            latest: html("<h1>Handbook</h1>"),
            f"{latest}sitemap.xml": sitemap(f"{latest}guides/deploy/", f"{latest}guides/setup/"),
            f"{latest}guides/deploy/": html("<h1>Deploy</h1>"),
            f"{latest}guides/setup/": html("<h1>Setup</h1>"),
        }
    )
    gene = await site.connect({"sitemap_authoritative": True}, base_url=pages_site)

    items = await discovered(gene)

    # Each Document links to the page readers open, version folder included.
    assert [item.source_url for item in items] == [f"{latest}guides/deploy/", f"{latest}guides/setup/"]


@pytest.mark.asyncio
async def test_without_a_sitemap_a_bounded_crawl_reads_the_site_but_never_lists_it():
    site = Site(
        {
            SITE: html(
                '<a href="guides/deploy">Deploy</a><a href="https://other.example.test/">Off site</a>'
                '<a href="/elsewhere/">Outside the root</a>'
            ),
            f"{SITE}guides/deploy": redirect(f"{SITE}guides/deploy/", 301),
            f"{SITE}guides/deploy/": html('<h1>Deploy</h1><img src="../../img/flow.png" alt="Flow">'),
            f"{SITE}img/flow.png": binary(PNG, "image/png"),
        }
    )
    gene = await site.connect({})

    items = await discovered(gene)

    assert [item.source_url for item in items] == ["https://docs.example.test/handbook/", f"{SITE}guides/deploy/"]
    # Links and images resolve against the URL each page is served from.
    assert [artifact.provider_key for artifact in (await gene.fetch(items[1])).artifacts] == [f"{SITE}img/flow.png"]
    assert gene._discovered_scope is None
    assert not DocumentationWebsiteGene.lists_scope({"page_scope": "whole_site"})
    assert not any("other.example.test" in url or "/elsewhere" in url for url in site.requests)


@pytest.mark.asyncio
async def test_a_crawl_reads_a_versioned_root_by_the_version_it_redirects_to():
    site = Site(
        {
            SITE: redirect(f"{SITE}latest/"),
            f"{SITE}latest/": html('<a href="guides/deploy/">Deploy</a><a href="../">Versions</a>'),
            f"{SITE}latest/guides/deploy/": html("<h1>Deploy</h1>"),
        }
    )
    gene = await site.connect({})

    items = await discovered(gene)

    assert [item.source_url for item in items] == [f"{SITE}latest/", f"{SITE}latest/guides/deploy/"]
    assert [item.extra["body_url"] for item in items] == [f"{SITE}latest/", f"{SITE}latest/guides/deploy/"]
    assert (await gene.normalize(await gene.fetch(items[1]))).markdown_body == "# Deploy\n"


@pytest.mark.asyncio
async def test_a_crawled_link_that_redirects_is_read_once_by_the_page_it_reaches():
    site = Site(
        {
            SITE: html('<a href="old/deploy/">Old</a><a href="guides/deploy/">Deploy</a>'),
            f"{SITE}old/deploy/": redirect(f"{SITE}guides/deploy/", 301),
            f"{SITE}guides/deploy/": html("<h1>Deploy</h1>"),
        }
    )
    gene = await site.connect({})

    items = await discovered(gene)

    assert [item.source_url for item in items] == ["https://docs.example.test/handbook/", f"{SITE}guides/deploy/"]


@pytest.mark.asyncio
async def test_a_crawl_reads_a_folders_index_html_as_the_folders_page():
    # Sphinx, Jekyll and Hugo with ugly URLs link a folder's page by its index.html.
    site = Site(
        {
            SITE: html('<a href="index.html">Home</a><a href="guide/index.html">Guide</a><a href="guide/">Guide</a>'),
            f"{SITE}index.html": html('<a href="guide/index.html">Guide</a>'),
            f"{SITE}guide/index.html": html("<h1>Guide</h1>"),
            f"{SITE}guide/": html("<h1>Guide</h1>"),
        }
    )
    gene = await site.connect({})

    items = await discovered(gene)

    assert [item.item_id for item in items] == [page_doc_id(SITE), page_doc_id(f"{SITE}guide/")]
    assert f"{SITE}index.html" not in site.requests


@pytest.mark.asyncio
async def test_a_crawl_reads_only_pages_never_the_files_they_link_to():
    site = Site(
        {
            SITE: html(
                '<a href="img/flow.png"><img src="img/flow.png" alt="Flow"></a>'
                '<a href="files/runbook.pdf">Runbook</a><a href="export">Export</a><a href="guides/">Guides</a>'
            ),
            f"{SITE}img/flow.png": binary(PNG, "image/png"),
            f"{SITE}files/runbook.pdf": binary(b"%PDF-1.7", "application/pdf"),
            f"{SITE}export": binary(b"PK\x03\x04", "application/zip"),
            f"{SITE}guides/": html("<h1>Guides</h1>"),
        }
    )
    gene = await site.connect({"max_pages": 2})

    items = await discovered(gene)

    assert [item.source_url for item in items] == ["https://docs.example.test/handbook/", f"{SITE}guides/"]
    # A link that names a file is never requested; an answer that is not HTML is no page.
    assert f"{SITE}img/flow.png" not in site.requests and f"{SITE}files/runbook.pdf" not in site.requests
    assert f"{SITE}export" in site.requests


@pytest.mark.asyncio
async def test_a_crawl_that_reaches_max_pages_fails_instead_of_syncing_part_of_the_site():
    site = Site(fallback=html('<a href="a/">a</a><a href="b/">b</a><a href="c/">c</a>'))
    gene = await site.connect({"max_pages": 2, "max_depth": 3})

    with pytest.raises(SourceConfigurationError, match="Max pages"):
        await discovered(gene)


@pytest.mark.asyncio
async def test_a_complete_sitemap_that_cannot_be_read_fails_and_never_falls_back_to_the_crawl():
    site = Site(fallback=html("<h1>Page</h1>"))
    gene = await site.connect({"sitemap_authoritative": True})

    with pytest.raises(RuntimeError, match="No sitemap"):
        await discovered(gene)


@pytest.mark.asyncio
async def test_a_crawl_passes_over_a_dead_link_but_fails_when_the_start_page_is_gone():
    site = Site(
        {
            SITE: html(
                '<a href="good/">Good</a><a href="gone/">Gone</a><a href="removed/">Removed</a>'
                '<a href="missing-object/">Missing object</a>'
            )
        }
    )
    site.pages[f"{SITE}good/"] = html("<h1>Good</h1>")
    site.pages[f"{SITE}removed/"] = text("removed", "text/html", status=410)
    # A bucket host answers 403 for an object that does not exist.
    site.pages[f"{SITE}missing-object/"] = text("AccessDenied", "application/xml", status=403)
    gene = await site.connect({})

    items = await discovered(gene)

    assert [item.source_url for item in items] == [SITE, f"{SITE}good/"]
    assert f"{SITE}gone/" in site.requests and f"{SITE}missing-object/" in site.requests

    gone = Site()
    with pytest.raises(httpx.HTTPStatusError, match="404"):
        await discovered(await gone.connect({}))


@pytest.mark.asyncio
async def test_a_crawl_fails_on_a_page_that_errors_instead_of_passing_over_it():
    site = Site(
        {
            SITE: html('<a href="good/">Good</a><a href="broken/">Broken</a>'),
            f"{SITE}good/": html("<h1>Good</h1>"),
            f"{SITE}broken/": text("error", "text/html", status=500),
        }
    )
    gene = await site.connect({})

    with pytest.raises(httpx.HTTPStatusError, match="500"):
        await discovered(gene)


@pytest.mark.asyncio
async def test_a_partial_sitemaps_removed_page_is_no_page_but_a_complete_sitemaps_fails_the_run():
    pages = {
        f"{SITE}sitemap.xml": sitemap(f"{SITE}guides/deploy/", f"{SITE}guides/retired/", f"{SITE}guides/withdrawn/"),
        f"{SITE}guides/deploy/": html("<h1>Deploy</h1>"),
        f"{SITE}guides/withdrawn/": text("AccessDenied", "application/xml", status=403),
    }
    site = Site(dict(pages))

    items = await discovered(await site.connect({}))

    assert [item.source_url for item in items] == [f"{SITE}guides/deploy/"]

    with pytest.raises(httpx.HTTPStatusError, match="404"):
        await discovered(await Site(dict(pages)).connect({"sitemap_authoritative": True}))


@pytest.mark.asyncio
async def test_a_partial_sitemaps_page_that_redirects_is_read_by_the_page_it_reaches_but_a_complete_sitemaps_fails():
    pages = {
        f"{SITE}sitemap.xml": sitemap(f"{SITE}guides/deploy.html", f"{SITE}guides/deploy", f"{SITE}moved.html"),
        f"{SITE}guides/deploy.html": redirect("/handbook/guides/deploy", status=308),
        f"{SITE}guides/deploy": html("<h1>Deploy</h1>"),
        f"{SITE}moved.html": redirect("https://elsewhere.example.test/moved", status=301),
    }

    items = await discovered(await Site(dict(pages)).connect({}))

    # Two entries reach one page, and an entry that leaves the site is no page.
    assert [(item.item_id, item.source_url) for item in items] == [
        (page_doc_id(f"{SITE}guides/deploy"), f"{SITE}guides/deploy")
    ]

    with pytest.raises(RuntimeError, match=f"{SITE}guides/deploy.html redirects to another page"):
        await discovered(await Site(dict(pages)).connect({"sitemap_authoritative": True}))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing", "complete"),
    [("sitemap.xml", False), ("robots.txt", False), ("robots.txt", True), ("sitemap.xml", True)],
    ids=["sitemap", "robots-txt", "robots-txt-complete", "sitemap-complete"],
)
async def test_a_sitemap_or_robots_txt_without_an_answer_fails_discovery_instead_of_crawling(failing, complete):
    site = Site(
        {
            SITE: html('<a href="guides/deploy/">Deploy</a>'),
            f"{SITE}guides/deploy/": html("<h1>Deploy</h1>"),
            f"{SITE}guides/sitemap.xml": sitemap(f"{SITE}guides/deploy/"),
            f"{SITE}sitemap.xml": sitemap(f"{SITE}guides/deploy/"),
            "https://docs.example.test/robots.txt": text("User-agent: *\n", "text/plain"),
        }
    )
    config: dict = {"sitemap_authoritative": complete}
    if failing == "sitemap.xml":
        site.pages[f"{SITE}sitemap.xml"] = text("busy", "text/html", status=503)
    else:
        # The robots.txt that names the site's sitemap; the section's own sitemap must not stand in for it.
        site.pages["https://docs.example.test/robots.txt"] = text("busy", "text/html", status=503)
        config |= {"page_scope": "section", "section_url": f"{SITE}guides/"}
    gene = await site.connect(config)

    with pytest.raises(httpx.HTTPStatusError, match="503"):
        await discovered(gene)
    # Nothing stood in for the sitemap: no page was read.
    assert f"{SITE}guides/deploy/" not in site.requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listed", "host"),
    [
        ("http://docs.example.test/handbook/guides/deploy/", "http://docs.example.test"),
        ("https://acme.github.io/handbook/guides/deploy/", "https://acme.github.io"),
    ],
)
async def test_a_complete_sitemap_that_lists_no_page_under_the_site_fails_instead_of_removing_every_page(listed, host):
    site = Site({f"{SITE}sitemap.xml": sitemap(listed), SITE: html('<a href="guides/deploy/">Deploy</a>')})
    gene = await site.connect({"sitemap_authoritative": True})

    with pytest.raises(SourceConfigurationError, match=f"sitemap {SITE}sitemap.xml lists pages at {host}"):
        await discovered(gene)
    assert gene._discovered_scope is None


@pytest.mark.asyncio
async def test_a_partial_sitemap_that_lists_no_page_in_scope_leaves_the_site_to_the_crawl():
    site = Site(
        {
            f"{SITE}sitemap.xml": sitemap("http://docs.example.test/handbook/guides/deploy/"),
            SITE: html('<a href="guides/deploy/">Deploy</a>'),
            f"{SITE}guides/deploy/": html("<h1>Deploy</h1>"),
        }
    )
    gene = await site.connect({})

    items = await discovered(gene)

    assert [item.source_url for item in items] == [SITE, f"{SITE}guides/deploy/"]


@pytest.mark.asyncio
async def test_a_sitemap_index_is_followed_one_level():
    site = Site(
        {
            f"{SITE}sitemap.xml": text(
                '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f"<sitemap><loc>{SITE}sitemap-guides.xml</loc></sitemap></sitemapindex>",
                "application/xml",
            ),
            f"{SITE}sitemap-guides.xml": sitemap(f"{SITE}guides/deploy/"),
            f"{SITE}guides/deploy/": html("<h1>Deploy</h1>"),
        }
    )
    gene = await site.connect({"sitemap_authoritative": True})

    assert [item.source_url for item in await discovered(gene)] == [f"{SITE}guides/deploy/"]


# -- sign-in --


@pytest.mark.asyncio
async def test_a_pages_site_that_sends_the_reader_to_github_sign_in_fails_the_run_at_once():
    pages_site = "https://pages.github.example.test/acme/handbook/"
    site = Site(
        {
            f"{pages_site}guides/deploy/": redirect(
                "https://github.example.test/login?return_to=https%3A%2F%2Fpages.github.example.test%2Facme"
            ),
        }
    )
    gene = await site.connect(selected(f"{pages_site}guides/deploy/"), base_url=pages_site)

    with pytest.raises(DocumentationSiteSignIn) as signed_in:
        await discovered(gene)

    assert signed_in.value.outcome == "github_sign_in"
    assert signed_in.value.repo_url == "https://github.example.test/acme/handbook"
    assert str(signed_in.value) == (
        "This site needs a sign-in. Read it from its repository at https://github.example.test/acme/handbook."
    )
    assert signed_in.value.retryable is False
    # The run stopped at the first sign-in, without asking again.
    assert site.requests.count(f"{pages_site}guides/deploy/") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [redirect("https://docs.example.test/login?next=/handbook/guides/deploy"), text("Unauthorized", "text/html", 401)],
    ids=["own-login-page", "401"],
)
async def test_any_other_sign_in_fails_the_run_with_the_site_checks_reason(answer):
    site = Site({f"{SITE}guides/deploy": answer})
    gene = await site.connect(selected(f"{SITE}guides/deploy"))

    with pytest.raises(DocumentationSiteSignIn) as signed_in:
        await discovered(gene)

    assert signed_in.value.outcome == "sign_in"
    assert str(signed_in.value) == "This site needs a sign-in, which Apive cannot use for a website."


@pytest.mark.asyncio
async def test_a_crawled_link_or_partial_sitemap_page_behind_a_sign_in_is_no_page():
    login = redirect("https://docs.example.test/login?next=/handbook/account/")
    crawl = Site({SITE: html('<a href="account/">Account</a><a href="guides/">Guides</a>'), f"{SITE}account/": login})
    crawl.pages[f"{SITE}guides/"] = html("<h1>Guides</h1>")

    assert [item.source_url for item in await discovered(await crawl.connect({}))] == [SITE, f"{SITE}guides/"]
    # The sign-in page itself is never requested.
    assert not any("/login" in url for url in crawl.requests)

    partial = Site(
        {
            f"{SITE}sitemap.xml": sitemap(f"{SITE}account/", f"{SITE}guides/"),
            f"{SITE}account/": login,
            f"{SITE}guides/": html("<h1>Guides</h1>"),
        }
    )
    assert [item.source_url for item in await discovered(await partial.connect({}))] == [f"{SITE}guides/"]

    # The crawl's start page must open.
    start = Site({f"{SITE}account/": login})
    with pytest.raises(DocumentationSiteSignIn):
        await discovered(await start.connect({"page_scope": "section", "section_url": f"{SITE}account/"}))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (redirect("https://docs.example.test/other/"), "is served from https://docs.example.test/other/"),
        (redirect("https://www.example.test/handbook/"), "is served from https://www.example.test/handbook/"),
        (binary(b"%PDF-1.7", "application/pdf"), "answers application/pdf, not an HTML page"),
    ],
    ids=["out-of-scope", "other-host", "not-html"],
)
async def test_a_crawl_whose_start_page_is_not_a_page_in_scope_fails(answer, message):
    site = Site({SITE: answer, "https://docs.example.test/other/": html("<h1>Other</h1>")})
    gene = await site.connect({})

    with pytest.raises(SourceConfigurationError, match=message):
        await discovered(gene)


@pytest.mark.asyncio
async def test_a_redirect_off_https_or_to_another_host_is_never_followed():
    site = Site(
        {
            SITE: html('<a href="cleartext/">Cleartext</a><a href="away/">Away</a>'),
            f"{SITE}cleartext/": redirect("http://docs.example.test/handbook/cleartext/"),
            f"{SITE}away/": redirect("https://tracker.example.test/handbook/away/"),
        },
        fallback=html("<h1>Never requested</h1>"),
    )

    items = await discovered(await site.connect({}))

    assert [item.source_url for item in items] == [SITE]
    assert not any(url.startswith(("http://", "https://tracker.example.test")) for url in site.requests)


# -- author Markdown --

AUTHORED = (
    b"---\ntitle: Deploy the service\nweight: 3\n---\n\n# Deploy the service\n\n"
    b"Deploys run on Tuesday.\n\n![Pipeline](pipeline.png)\n"
)


@pytest.mark.asyncio
async def test_a_declared_markdown_alternate_is_the_page_body():
    site = Site(
        {
            f"{SITE}guides/deploy/": html(
                "<h1>Deploy the service</h1><p>Rendered</p>",
                head='<link rel="alternate" type="text/markdown" href="index.md">',
            ),
            f"{SITE}guides/deploy/index.md": binary(AUTHORED, "text/markdown; charset=utf-8"),
            f"{SITE}guides/deploy/pipeline.png": binary(PNG, "image/png"),
        }
    )
    gene = await site.connect(selected(f"{SITE}guides/deploy/"))
    [item] = await discovered(gene)

    raw = await gene.fetch(item)
    normalized = await gene.normalize(raw)

    assert item.content_type == "text/markdown"
    assert item.version == f"sha256:{hashlib.sha256(AUTHORED).hexdigest()}"
    assert normalized.markdown_body == "# Deploy the service\n\nDeploys run on Tuesday.\n\n![Pipeline](pipeline.png)\n"
    assert [artifact.provider_key for artifact in raw.artifacts] == [f"{SITE}guides/deploy/pipeline.png"]


@pytest.mark.asyncio
async def test_an_llms_txt_entry_supplies_a_pages_markdown_but_never_decides_which_pages_exist():
    site = Site(
        {
            f"{SITE}llms.txt": text(
                f"# Handbook\n\n- [Deploy]({SITE}guides/deploy.md)\n- [Unpublished]({SITE}drafts/next.md)\n",
                "text/plain",
            ),
            f"{SITE}sitemap.xml": sitemap(f"{SITE}guides/deploy/"),
            f"{SITE}guides/deploy/": html("<h1>Deploy</h1><p>Rendered</p>"),
            f"{SITE}guides/deploy.md": binary(b"# Deploy\n\nFrom llms.txt.\n", "text/markdown"),
        }
    )
    gene = await site.connect({"sitemap_authoritative": True})

    items = await discovered(gene)

    assert [item.source_url for item in items] == [f"{SITE}guides/deploy/"]
    assert items[0].extra["body_url"] == f"{SITE}guides/deploy.md"
    assert (await gene.normalize(await gene.fetch(items[0]))).markdown_body == "# Deploy\n\nFrom llms.txt.\n"
    assert f"{SITE}drafts/next.md" not in site.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["llms.txt", "guides/deploy.md"])
async def test_author_markdown_that_cannot_be_read_fails_the_run_instead_of_reading_the_html(failing):
    # Reading the HTML once would change the page's revision now and again
    # when the Markdown answers, so a failed request fails the run.
    site = Site(
        {
            f"{SITE}llms.txt": text(f"- [Deploy]({SITE}guides/deploy.md)\n", "text/plain"),
            f"{SITE}guides/deploy/": html("<h1>Deploy</h1>"),
            f"{SITE}guides/deploy.md": binary(b"# Deploy\n", "text/markdown"),
        }
    )
    site.pages[f"{SITE}{failing}"] = text("Unavailable", "text/html", 503)
    gene = await site.connect(selected(f"{SITE}guides/deploy/"))

    with pytest.raises(httpx.HTTPStatusError):
        await discovered(gene)


@pytest.mark.asyncio
async def test_a_site_without_llms_txt_reads_the_rendered_page():
    site = Site({f"{SITE}guides/deploy/": html("<h1>Deploy</h1>")})
    gene = await site.connect(selected(f"{SITE}guides/deploy/"))

    [item] = await discovered(gene)

    assert item.extra["body_url"] == f"{SITE}guides/deploy/"


@pytest.mark.asyncio
async def test_a_page_about_oauth_reached_through_its_trailing_slash_is_no_sign_in():
    site = Site(
        {
            f"{SITE}guides/oauth": redirect(f"{SITE}guides/oauth/", 301),
            f"{SITE}guides/oauth/": html("<h1>OAuth</h1>"),
        }
    )
    gene = await site.connect(selected(f"{SITE}guides/oauth"))

    [item] = await discovered(gene)

    assert item.source_url == f"{SITE}guides/oauth/"


@pytest.mark.asyncio
async def test_markdown_that_does_not_answer_as_markdown_leaves_the_rendered_page():
    site = Site(
        {
            f"{SITE}guides/deploy/": html(
                "<h1>Deploy</h1><p>Rendered</p>", head='<link rel="alternate" type="text/markdown" href="../deploy.md">'
            ),
            f"{SITE}guides/deploy.md": html("<p>Not Markdown</p>"),
        }
    )
    gene = await site.connect(selected(f"{SITE}guides/deploy/"))

    [item] = await discovered(gene)

    assert item.extra["body_url"] == f"{SITE}guides/deploy/"
    assert (await gene.normalize(await gene.fetch(item))).markdown_body == "# Deploy\n\nRendered\n"


# -- content --


@pytest.mark.asyncio
async def test_the_site_and_page_stay_in_source_semantics_and_out_of_the_body():
    site = Site({f"{SITE}guides/deploy/": html("<h1>Deploy</h1><p>Body</p>")})
    gene = await site.connect(selected(f"{SITE}guides/deploy/"))
    [item] = await discovered(gene)

    normalized = await gene.normalize(await gene.fetch(item))

    assert normalized.markdown_body == "# Deploy\n\nBody\n"
    assert normalized.source_semantics["source_type"] == "documentation_website"
    assert normalized.source_semantics["site_url"] == SITE
    assert normalized.source_semantics["page_url"] == f"{SITE}guides/deploy"
    assert normalized.source_semantics["title"] == "Deploy"
    assert normalized.source_semantics["version"] == item.version


@pytest.mark.asyncio
async def test_an_empty_page_stays_empty():
    site = Site({f"{SITE}guides/deploy": text("", "text/html")})
    gene = await site.connect(selected(f"{SITE}guides/deploy"))
    [item] = await discovered(gene)

    raw = await gene.fetch(item)
    normalized = await gene.normalize(raw)

    assert raw.authoritative_empty and raw.artifacts == ()
    assert normalized.markdown_body == ""


@pytest.mark.asyncio
async def test_fetch_hands_over_the_body_discovery_read_for_a_page_that_differs_on_every_request():
    # A per-request nonce changes the HTML each time the page is served.
    nonces = iter(range(100))
    site = Site(
        {
            f"{SITE}page": lambda _request: httpx.Response(
                200, text=f'<main nonce="{next(nonces)}">Body</main>', headers={"Content-Type": "text/html"}
            )
        }
    )
    gene = await site.connect(selected(f"{SITE}page"))
    [item] = await discovered(gene)

    raw = await gene.fetch(item)

    assert b'nonce="0"' in raw.body
    assert site.requests.count(f"{SITE}page") == 1


@pytest.mark.asyncio
async def test_fetch_in_another_connection_refuses_a_page_that_changed_since_discovery():
    revisions = iter(["<main>Revision B</main>", "<main>Revision A</main>"])
    site = Site(
        {
            f"{SITE}page": lambda _request: httpx.Response(
                200, text=next(revisions), headers={"Content-Type": "text/html"}
            )
        }
    )
    [item] = await discovered(await site.connect(selected(f"{SITE}page")))
    gene = await site.connect(selected(f"{SITE}page"))

    with pytest.raises(RuntimeError, match="changed between discovery and fetch"):
        await gene.fetch(item)


# -- images --

IMAGES_PAGE = (
    "<h1>Deploy</h1>"
    '<p><img src="../img/pipeline.png" alt="Pipeline"></p>'
    '<p><img src="https://docs.example.test/handbook/img/pipeline.png?v=2" alt="Pipeline again"></p>'
    '<p><img src="data:image/png;base64,iVBORw0KGgo=" alt=""></p>'
    '<p><img src="../img/spacer.png" role="presentation" alt=""></p>'
    '<p><img src="../img/hidden.png" aria-hidden="true" alt=""></p>'
    '<p><span class="twemoji"><img src="../img/smile.png" alt=":)"></span></p>'
    '<p><img src="../img/architecture.svg" alt="Architecture"></p>'
    '<p><img src="../img/not-an-image.png" alt="Broken"></p>'
    '<p><img src="../img/missing.png" alt="Missing"></p>'
    '<p><img src="../img/spinner.gif" alt="Spinner"></p>'
    '<p><img src="https://cdn.example.test/badge.png" alt="Badge"></p>'
)


def images_site() -> Site:
    return Site(
        {
            f"{SITE}guides/deploy": html(IMAGES_PAGE),
            f"{SITE}guides/rollback": html(
                '<h1>Rollback</h1><p><img src="/handbook/img/pipeline.png" alt="Pipeline"></p>'
            ),
            f"{SITE}img/pipeline.png": binary(PNG, "image/png"),
            f"{SITE}img/pipeline.png?v=2": binary(PNG, "image/png"),
            f"{SITE}img/spinner.gif": binary(GIF, "image/gif"),
            f"{SITE}img/not-an-image.png": text("<html>Not found</html>", "text/html"),
            f"{SITE}img/architecture.svg": binary(b"<svg></svg>", "image/svg+xml"),
        }
    )


@pytest.mark.asyncio
async def test_a_pages_own_images_become_its_artifacts_pinned_by_their_bytes():
    site = images_site()
    gene = await site.connect(selected(f"{SITE}guides/deploy", f"{SITE}guides/rollback"))
    deploy, rollback = await discovered(gene)

    raw = await gene.fetch(deploy)

    assert [(artifact.provider_key, artifact.media_type) for artifact in raw.artifacts] == [
        (f"{SITE}img/pipeline.png", "image/png"),
        (f"{SITE}img/spinner.gif", "image/gif"),
    ]
    pipeline = raw.artifacts[0]
    assert pipeline.provider_revision == hashlib.sha256(PNG).hexdigest()
    assert (pipeline.parent_observation_type, pipeline.parent_provider_key) == ("page_content", "content")
    assert pipeline.filename == "pipeline.png"
    async with gene.open_source_artifact(pipeline) as download:
        assert b"".join([chunk async for chunk in download.chunks]) == PNG
    # Decorative, inline, SVG and off-site images are never requested.
    for skipped in ("spacer.png", "hidden.png", "smile.png", "architecture.svg", "cdn.example.test"):
        assert not any(skipped in url for url in site.requests)

    normalized = await gene.normalize(raw)
    # Every image the page shows stays in the Markdown as its absolute link, an Artifact or not.
    assert f"![Pipeline]({SITE}img/pipeline.png)" in normalized.markdown_body
    assert f"![Broken]({SITE}img/not-an-image.png)" in normalized.markdown_body
    assert f"![Missing]({SITE}img/missing.png)" in normalized.markdown_body
    assert f"![Architecture]({SITE}img/architecture.svg)" in normalized.markdown_body
    assert "data:image" not in normalized.markdown_body and "smile.png" not in normalized.markdown_body

    # One image on two pages is an Artifact of each.
    rollback_raw = await gene.fetch(rollback)
    assert [(artifact.provider_key, artifact.provider_revision) for artifact in rollback_raw.artifacts] == [
        (pipeline.provider_key, pipeline.provider_revision)
    ]


@pytest.mark.asyncio
async def test_images_served_by_query_are_two_images_and_a_cache_busting_query_is_one():
    other = PNG + b"other"
    site = Site(
        {
            f"{SITE}page": html(
                '<img src="img?id=1" alt="One"><img src="img?id=2" alt="Two"><img src="img?id=1&amp;v=2" alt="Again">'
            ),
            f"{SITE}img?id=1": binary(PNG, "image/png"),
            f"{SITE}img?id=2": binary(other, "image/png"),
            f"{SITE}img?id=1&v=2": binary(PNG, "image/png"),
        }
    )
    gene = await site.connect(selected(f"{SITE}page"))
    [item] = await discovered(gene)

    raw = await gene.fetch(item)

    assert [(artifact.provider_key, artifact.provider_revision) for artifact in raw.artifacts] == [
        (f"{SITE}img?id=1", hashlib.sha256(PNG).hexdigest()),
        (f"{SITE}img?id=2", hashlib.sha256(other).hexdigest()),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing",
    [
        lambda _request: httpx.Response(503, text="busy"),
        lambda _request: httpx.Response(429, text="slow down"),
        lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused", request=request)),
    ],
    ids=["5xx", "429", "no answer"],
)
async def test_an_image_the_site_does_not_answer_fails_the_page_instead_of_dropping_its_evidence(failing):
    site = Site({f"{SITE}page": html('<img src="img/flow.png" alt="Flow">'), f"{SITE}img/flow.png": failing})
    gene = await site.connect(selected(f"{SITE}page"))
    [item] = await discovered(gene)

    with pytest.raises(httpx.HTTPError):
        await gene.fetch(item)


@pytest.mark.asyncio
async def test_each_pages_images_are_held_until_opened_while_other_pages_are_fetched():
    site = images_site()
    gene = await site.connect(selected(f"{SITE}guides/deploy", f"{SITE}guides/rollback"))
    deploy, rollback = await discovered(gene)

    deploy_raw = await gene.fetch(deploy)
    await gene.fetch(rollback)
    requests = len(site.requests)
    for artifact in deploy_raw.artifacts:
        async with gene.open_source_artifact(artifact):
            pass

    # The deploy page's images were held through the rollback page's fetch, not read again.
    assert len(site.requests) == requests


@pytest.mark.asyncio
async def test_an_image_opened_after_it_changed_is_refused():
    site = images_site()
    gene = await site.connect(selected(f"{SITE}guides/rollback"))
    [item] = await discovered(gene)
    [pipeline] = (await gene.fetch(item)).artifacts
    gene._image_bodies.clear()
    site.pages[f"{SITE}img/pipeline.png"] = binary(PNG + b"v2", "image/png")

    with pytest.raises(SourceArtifactContractError, match="changed"):
        async with gene.open_source_artifact(pipeline):
            pass


# -- sitemap times --


async def _sitemap_discovery(lastmod: str, since: datetime, *, headers: dict[str, str] | None = None):
    site = Site(
        {
            f"{SITE}sitemap.xml": sitemap(f"{SITE}guide/", lastmod=lastmod),
            f"{SITE}guide/": lambda _request: httpx.Response(
                200, text="<main><h1>Deployment guide</h1></main>", headers={"Content-Type": "text/html", **(headers or {})}
            ),
        }
    )
    gene = await site.connect({"sitemap_authoritative": True})
    try:
        return await discovered(gene, since)
    finally:
        await gene.close()


@pytest.mark.asyncio
async def test_a_date_only_lastmod_is_found_by_a_cursor_later_that_day():
    items = await _sitemap_discovery("2026-05-25", datetime(2026, 5, 25, 13, 50, tzinfo=timezone.utc))

    # The page's own heading, not its URL, names it.
    assert [item.title for item in items] == ["Deployment guide"]
    assert items[0].last_modified == datetime(2026, 5, 26, 11, 59, 59, 999_999, tzinfo=timezone.utc)
    assert items[0].extra["content_updated_at"] == "2026-05-25T00:00:00+00:00"


@pytest.mark.asyncio
async def test_a_date_only_lastmod_is_skipped_once_no_timezone_can_still_be_on_that_day():
    assert await _sitemap_discovery("2026-05-25", datetime(2026, 5, 26, 12, 0, tzinfo=timezone.utc)) == []


@pytest.mark.asyncio
async def test_a_page_deployed_after_its_lastmod_is_found_by_its_last_modified():
    items = await _sitemap_discovery(
        "2026-05-25T08:00:00Z",
        datetime(2026, 5, 25, 9, 0, tzinfo=timezone.utc),
        headers={"Last-Modified": "Mon, 25 May 2026 10:00:00 GMT"},
    )

    assert items[0].last_modified == datetime(2026, 5, 25, 10, 0, tzinfo=timezone.utc)
    assert items[0].extra["content_updated_at"] == "2026-05-25T08:00:00+00:00"


@pytest.mark.parametrize(
    ("since", "yielded"),
    [
        (datetime(2026, 5, 26, 14, 51, 21, 500_000, tzinfo=timezone.utc), True),
        (datetime(2026, 5, 26, 14, 51, 22, tzinfo=timezone.utc), False),
    ],
)
@pytest.mark.asyncio
async def test_a_last_modified_header_is_compared_with_since_at_whole_seconds(since, yielded):
    site = Site({f"{SITE}page": html("<h1>Page</h1>")})
    gene = await site.connect(selected(f"{SITE}page"))

    assert bool(await discovered(gene, since)) is yielded


LATIN1_PAGE = (
    '<html><head><meta charset="iso-8859-1"></head><body><a href="guide/">x</a><a href="café/">y</a></body></html>'
)


def test_links_are_read_in_the_encoding_the_page_declares():
    assert documentation_website_gene._links_from_html(LATIN1_PAGE.encode("latin-1"), base_url=SITE) == [
        f"{SITE}guide/",
        f"{SITE}café/",
    ]
    utf8_page = '<html><body><a href="café/">x</a></body></html>'.encode()
    assert documentation_website_gene._links_from_html(utf8_page, base_url=SITE, encoding="utf-8") == [f"{SITE}café/"]


# -- connection --


@pytest.mark.asyncio
async def test_no_request_carries_a_credential():
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="<main><h1>Page</h1></main>", headers={"Content-Type": "text/html"})

    gene = await Site(fallback=answer).connect(selected(f"{SITE}page"))
    await discovered(gene)

    assert seen and all("authorization" not in request.headers for request in seen)


@pytest.mark.asyncio
async def test_the_health_check_opens_the_page_a_run_starts_from():
    gene = await Site({SITE: html("<h1>Handbook</h1>")}).connect({})

    assert await gene.health_check() == {"healthy": True}

    # The site's root may need a sign-in that the selected pages never meet.
    site = Site({SITE: redirect(f"{SITE}login"), f"{SITE}guides/deploy/": html("<h1>Deploy</h1>")})
    gene = await site.connect(selected(f"{SITE}guides/deploy/"))

    assert await gene.health_check() == {"healthy": True}
    assert site.requests == [f"{SITE}guides/deploy/"]


@pytest.mark.asyncio
async def test_a_closed_gene_does_not_reconnect_on_its_own():
    gene = await Site(fallback=html("<h1>Page</h1>")).connect(selected(f"{SITE}a"))
    await gene.close()

    with pytest.raises(RuntimeError, match="not connected"):
        await discovered(gene)
