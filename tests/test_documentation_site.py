"""The documentation site check: each outcome, each Pages layout, the site's root, and where setup asks it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin

import httpx
import pytest
from fastapi.testclient import TestClient

from memforge.evals.source_snapshots import SNAPSHOT_CONFIG_FIELD, SNAPSHOT_ROOT_VARIABLE
from memforge.genes import documentation_site
from memforge.genes.documentation_site import (
    MAX_REDIRECTS,
    PagesLayout,
    SiteCheck,
    check_site,
    pages_layout,
    sign_in_redirect,
)
from memforge.local_agent.documentation_site_check import DOCUMENTATION_SITE_CHECK_OPERATION
from memforge.local_agent.setup_results import SETUP_RESULT_MODELS, DocumentationSiteCheckResult
from memforge.server.admin_api import LOCAL_AGENT_SETUP_OPERATION_SOURCE_TYPES
from tests.connector_http_fixture import FakeConnectorHttp
from tests.test_local_agent_setup_results import _run
from tests.test_source_authority_api import _app, _connect_database

Answer = Callable[[httpx.Request], httpx.Response]

SITE_CHECK_ROUTE = "/api/v1/genes/documentation_website/site-check"


def page(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, text="<html><body><main>Docs</main></body></html>", headers={"Content-Type": "text/html"}
    )


def sitemap_of(*urls: str) -> Answer:
    entries = "".join(f"<url><loc>{url}</loc></url>" for url in urls)
    body = f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'
    return lambda _request: httpx.Response(200, text=body, headers={"Content-Type": "application/xml"})


def xml(request: httpx.Request) -> httpx.Response:
    """A sitemap that lists the folder it is served from."""

    return sitemap_of(urljoin(str(request.url), "."))(request)


def redirect(location: str, status: int = 302) -> Answer:
    return lambda _request: httpx.Response(status, headers={"Location": location})


def status(code: int, content_type: str = "text/html") -> Answer:
    return lambda _request: httpx.Response(code, text="answer", headers={"Content-Type": content_type})


class Web:
    """The sites behind the check: an answer per URL, 404 for any other; ``requests`` lists each one."""

    def __init__(self, answers: dict[str, Answer]) -> None:
        self.answers = answers
        self.requests: list[str] = []
        self.http = FakeConnectorHttp(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        return self.answers.get(str(request.url), status(404))(request)

    def check(self, url: str) -> SiteCheck:
        with self.http.serving(documentation_site):
            return asyncio.run(check_site(url))


# -- outcomes --


def test_a_page_that_opens_answers_its_site_root_and_sitemap():
    web = Web(
        {
            "https://docs.example.test/handbook/guides/deploy/": page,
            "https://docs.example.test/handbook/sitemap.xml": xml,
        }
    )

    result = web.check("https://docs.example.test/handbook/guides/deploy/")

    assert result == SiteCheck(
        outcome="opens",
        site_url="https://docs.example.test/handbook/",
        sitemap_url="https://docs.example.test/handbook/sitemap.xml",
        status=200,
    )
    assert all(client.is_closed for client in web.http.clients)


def test_the_root_is_the_folder_of_the_sitemap_robots_txt_names():
    web = Web(
        {
            "https://docs.example.test/handbook/guides/": page,
            "https://docs.example.test/robots.txt": lambda _request: httpx.Response(
                200, text="User-agent: *\nSitemap: https://docs.example.test/handbook/maps/sitemap.xml\n"
            ),
            "https://docs.example.test/handbook/maps/sitemap.xml": xml,
        }
    )

    result = web.check("https://docs.example.test/handbook/guides/")

    # The page does not lie under /handbook/maps/, so robots.txt does not name its root.
    assert result.site_url == "https://docs.example.test/"
    assert result.sitemap_url is None

    web.answers["https://docs.example.test/handbook/maps/guides/"] = page
    assert (
        web.check("https://docs.example.test/handbook/maps/guides/").site_url
        == "https://docs.example.test/handbook/maps/"
    )


def test_a_site_without_a_sitemap_is_rooted_at_its_origin():
    web = Web({"https://docs.example.test/handbook/guides/": page})

    result = web.check("https://docs.example.test/handbook/guides/")

    assert (result.outcome, result.site_url, result.sitemap_url) == ("opens", "https://docs.example.test/", None)


def test_the_check_passes_over_a_sitemap_that_gets_no_answer():
    web = Web(
        {
            "https://docs.example.test/handbook/guides/deploy/": page,
            "https://docs.example.test/robots.txt": status(503),
            "https://docs.example.test/handbook/guides/deploy/sitemap.xml": status(500),
            "https://docs.example.test/handbook/sitemap.xml": xml,
        }
    )

    result = web.check("https://docs.example.test/handbook/guides/deploy/")

    # The check sends each request once; a run that met these answers would fail instead.
    assert (result.outcome, result.site_url) == ("opens", "https://docs.example.test/handbook/")


def test_a_versioned_site_keeps_the_version_its_root_redirects_to():
    web = Web(
        {
            "https://docs.example.test/": redirect("/latest/"),
            "https://docs.example.test/latest/": page,
            "https://docs.example.test/latest/sitemap.xml": xml,
        }
    )

    result = web.check("https://docs.example.test/")

    assert (result.site_url, result.sitemap_url) == (
        "https://docs.example.test/latest/",
        "https://docs.example.test/latest/sitemap.xml",
    )


@pytest.mark.parametrize(
    "listed",
    ["http://docs.example.test/handbook/guides/", "https://acme.github.io/handbook/guides/"],
)
def test_a_sitemap_that_lists_no_page_under_the_root_is_not_the_sites(listed):
    # MkDocs writes its site_url into the sitemap, which may name http:// or the github.io host.
    web = Web(
        {
            "https://docs.example.test/handbook/guides/": page,
            "https://docs.example.test/handbook/sitemap.xml": sitemap_of(listed),
        }
    )

    result = web.check("https://docs.example.test/handbook/guides/")

    # The sitemap's folder is still the root, but the sitemap cannot list the site.
    assert (result.site_url, result.sitemap_url) == ("https://docs.example.test/handbook/", None)


def test_a_sitemap_and_robots_txt_that_redirect_on_the_site_are_followed_as_a_run_follows_them():
    web = Web(
        {
            "https://docs.example.test/handbook/guides/": page,
            "https://docs.example.test/robots.txt": redirect("/static/robots.txt", 301),
            "https://docs.example.test/static/robots.txt": lambda _request: httpx.Response(
                200, text="Sitemap: https://docs.example.test/handbook/sitemap.xml\n"
            ),
            "https://docs.example.test/handbook/sitemap.xml": redirect("/handbook/en/sitemap.xml", 301),
            "https://docs.example.test/handbook/en/sitemap.xml": sitemap_of(
                "https://docs.example.test/handbook/guides/"
            ),
        }
    )

    result = web.check("https://docs.example.test/handbook/guides/")

    assert (result.site_url, result.sitemap_url) == (
        "https://docs.example.test/handbook/",
        "https://docs.example.test/handbook/sitemap.xml",
    )


def test_a_sitemap_that_redirects_off_the_site_or_to_a_sign_in_is_not_followed():
    web = Web(
        {
            "https://docs.example.test/handbook/guides/": page,
            "https://docs.example.test/handbook/guides/sitemap.xml": redirect("https://cdn.example.test/sitemap.xml"),
            "https://docs.example.test/handbook/sitemap.xml": redirect("/login?next=/handbook/sitemap.xml"),
            "https://cdn.example.test/sitemap.xml": xml,
        }
    )

    result = web.check("https://docs.example.test/handbook/guides/")

    assert (result.site_url, result.sitemap_url) == ("https://docs.example.test/", None)
    assert not any(
        url.startswith(("https://cdn.example.test/", "https://docs.example.test/login")) for url in web.requests
    )


@pytest.mark.parametrize(
    ("location", "repo_url"),
    [
        ("https://github.example.test/login?return_to=x", "https://github.example.test/acme/handbook"),
        ("https://github.example.test/sessions/_auth_request_bounce?x=1", "https://github.example.test/acme/handbook"),
    ],
    ids=["login", "auth-request-bounce"],
)
def test_a_pages_site_that_sends_the_reader_to_github_sign_in_names_its_repository(location, repo_url):
    web = Web({"https://pages.github.example.test/acme/handbook/": redirect(location)})

    result = web.check("https://pages.github.example.test/acme/handbook/")

    assert result == SiteCheck(outcome="github_sign_in", repo_url=repo_url, status=302)


def test_a_site_that_sends_the_reader_to_its_own_login_page_is_a_sign_in():
    # A site that is not on GitHub Pages, redirecting to /login on its own host.
    web = Web({"https://docs.example.test/handbook/": redirect("/login?next=/handbook/")})

    assert web.check("https://docs.example.test/handbook/") == SiteCheck(outcome="sign_in", status=302)


@pytest.mark.parametrize(
    "location",
    [
        "https://login.example.test/authorize?client_id=docs",
        "https://idp.example.test/saml2/sso",
        "https://docs.example.test/oauth2/authorize",
    ],
)
def test_a_redirect_to_an_identity_provider_is_a_sign_in(location):
    web = Web({"https://docs.example.test/": redirect(location)})

    assert web.check("https://docs.example.test/").outcome == "sign_in"


def test_401_is_a_sign_in():
    web = Web({"https://docs.example.test/": status(401)})

    assert web.check("https://docs.example.test/") == SiteCheck(outcome="sign_in", status=401)


@pytest.mark.parametrize(
    ("answer", "expected_status"),
    [(status(404), 404), (status(503), 503), (status(200, "application/pdf"), 200)],
    ids=["not-found", "unavailable", "not-html"],
)
def test_any_other_answer_is_unreachable(answer, expected_status):
    web = Web({"https://docs.example.test/": answer})

    assert web.check("https://docs.example.test/") == SiteCheck(outcome="unreachable", status=expected_status)


def test_a_redirect_loop_is_unreachable():
    web = Web(
        {
            "https://docs.example.test/a/": redirect("/b/"),
            "https://docs.example.test/b/": redirect("/a/"),
        }
    )

    assert web.check("https://docs.example.test/a/") == SiteCheck(outcome="unreachable", status=302)
    assert web.requests == ["https://docs.example.test/a/", "https://docs.example.test/b/"]


def test_more_redirects_than_a_reader_follows_is_unreachable():
    hops = MAX_REDIRECTS + 1
    web = Web({f"https://docs.example.test/{n}/": redirect(f"/{n + 1}/") for n in range(hops)})
    web.answers[f"https://docs.example.test/{hops}/"] = page

    assert web.check("https://docs.example.test/0/").outcome == "unreachable"
    assert len(web.requests) == MAX_REDIRECTS + 1

    within = Web({f"https://docs.example.test/{n}/": redirect(f"/{n + 1}/") for n in range(MAX_REDIRECTS)})
    within.answers[f"https://docs.example.test/{MAX_REDIRECTS}/"] = page
    assert within.check("https://docs.example.test/0/").outcome == "opens"


def test_a_redirect_away_from_https_is_unreachable():
    web = Web({"https://docs.example.test/": redirect("http://docs.example.test/")})

    assert web.check("https://docs.example.test/").outcome == "unreachable"


def test_no_answer_is_unreachable_without_a_status():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    web = Web({"https://docs.example.test/": refuse})

    assert web.check("https://docs.example.test/") == SiteCheck(outcome="unreachable")


def test_no_request_carries_a_credential():
    web = Web({"https://docs.example.test/": page})
    seen: list[httpx.Request] = []
    handle = web.handle
    web.http = FakeConnectorHttp(lambda request: (seen.append(request), handle(request))[1])

    web.check("https://docs.example.test/")

    assert seen and all("authorization" not in request.headers and "cookie" not in request.headers for request in seen)


def test_only_an_https_url_is_checked():
    with pytest.raises(ValueError, match="https://"):
        asyncio.run(check_site("http://docs.example.test/"))


# -- Pages layouts --


@pytest.mark.parametrize(
    ("url", "layout"),
    [
        (
            "https://pages.github.example.test/acme/handbook/guides/",
            PagesLayout(
                "github.example.test",
                "https://github.example.test/acme/handbook",
                "https://pages.github.example.test/acme/handbook/",
            ),
        ),
        (
            "https://github.example.test/pages/acme/handbook/guides/",
            PagesLayout(
                "github.example.test",
                "https://github.example.test/acme/handbook",
                "https://github.example.test/pages/acme/handbook/",
            ),
        ),
        (
            "https://acme.github.io/handbook/guides/",
            PagesLayout("github.com", "https://github.com/acme/handbook", "https://acme.github.io/handbook/"),
        ),
        (
            "https://acme.github.io/",
            PagesLayout("github.com", "https://github.com/acme/acme.github.io", "https://acme.github.io/"),
        ),
        (
            "https://fuzzy-garden-1a2b3c.pages.github.io/guides/",
            PagesLayout("github.com", None, "https://fuzzy-garden-1a2b3c.pages.github.io/"),
        ),
        ("https://docs.example.test/handbook/", None),
    ],
    ids=["pages-host", "pages-path", "github-io-project", "github-io-user", "private-pages", "other-site"],
)
def test_each_pages_layout_names_its_github_host_repository_and_root(url, layout):
    assert pages_layout(url) == layout


@pytest.mark.parametrize(
    ("url", "repository"),
    [
        ("https://pages.github.example.test/acme/handbook/", "acme/handbook"),
        ("https://acme.github.io/", "acme/acme.github.io"),
        ("https://fuzzy-garden-1a2b3c.pages.github.io/", None),
    ],
)
def test_a_layouts_repository_is_its_owner_and_name(url, repository):
    assert pages_layout(url).repository == repository


def test_a_pages_site_that_opens_is_rooted_at_its_layout_root():
    web = Web(
        {
            "https://acme.github.io/handbook/guides/deploy/": page,
            "https://acme.github.io/handbook/sitemap.xml": xml,
        }
    )

    result = web.check("https://acme.github.io/handbook/guides/deploy/")

    assert (result.outcome, result.site_url, result.sitemap_url, result.repo_url) == (
        "opens",
        "https://acme.github.io/handbook/",
        "https://acme.github.io/handbook/sitemap.xml",
        None,
    )


def test_a_private_pages_site_sends_its_reader_to_github_com_sign_in_without_a_repository():
    web = Web({"https://fuzzy-garden-1a2b3c.pages.github.io/": redirect("https://github.com/login?return_to=x")})

    assert web.check("https://fuzzy-garden-1a2b3c.pages.github.io/") == SiteCheck(
        outcome="github_sign_in", repo_url=None, status=302
    )


def test_github_sign_in_is_only_on_the_github_host_the_layout_names():
    layout = pages_layout("https://pages.github.example.test/acme/handbook/")
    page = "https://pages.github.example.test/acme/handbook/"

    assert sign_in_redirect(page, "https://github.example.test/login", layout) == "github_sign_in"
    # The same path on another host is a sign-in, not a GitHub one.
    assert sign_in_redirect(page, "https://other.example.test/login", layout) == "sign_in"
    assert sign_in_redirect(page, "https://github.example.test/login", None) == "sign_in"
    assert sign_in_redirect(page, "https://github.example.test/acme/handbook", layout) is None


@pytest.mark.parametrize(
    "target",
    [
        "https://docs.example.test/guides/oauth/",
        "https://docs.example.test/docs/sso",
        "https://docs.example.test/admin/saml/setup/",
        "https://docs.example.test/Guides/OAuth",
    ],
)
def test_a_redirect_to_a_page_about_sign_in_on_the_same_site_is_not_a_sign_in(target):
    assert sign_in_redirect("https://docs.example.test/guides/oauth", target, None) is None


@pytest.mark.parametrize(
    "target",
    [
        "https://docs.example.test/login?next=/guides/",
        "https://docs.example.test/sso/start",
        "https://docs.example.test/oauth2/authorize",
        "https://docs.example.test/.auth/login/aad",
    ],
)
def test_a_redirect_to_the_sites_own_sign_in_page_is_a_sign_in(target):
    assert sign_in_redirect("https://docs.example.test/guides/", target, None) == "sign_in"


def test_a_page_about_oauth_that_adds_its_trailing_slash_opens():
    web = Web(
        {
            "https://docs.example.test/guides/oauth": redirect("/guides/oauth/", 301),
            "https://docs.example.test/guides/oauth/": page,
        }
    )

    assert web.check("https://docs.example.test/guides/oauth").outcome == "opens"


def test_a_trailing_slash_redirect_is_followed_not_read_as_a_loop():
    web = Web(
        {
            "https://docs.example.test/guide": redirect("/guide/", 301),
            "https://docs.example.test/guide/": page,
        }
    )

    result = web.check("https://docs.example.test/guide")

    assert (result.outcome, result.status) == ("opens", 200)
    assert web.requests[:2] == ["https://docs.example.test/guide", "https://docs.example.test/guide/"]


def test_a_sitemap_index_never_sends_a_request_off_the_site():
    index = (
        b'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        b"<sitemap><loc>https://internal.example.test/private.xml</loc></sitemap></sitemapindex>"
    )
    web = Web(
        {
            "https://docs.example.test/guides/": page,
            "https://docs.example.test/guides/sitemap.xml": lambda _request: httpx.Response(
                200, content=index, headers={"Content-Type": "application/xml"}
            ),
        }
    )

    result = web.check("https://docs.example.test/guides/")

    assert (result.outcome, result.site_url, result.sitemap_url) == ("opens", "https://docs.example.test/", None)
    assert not any(url.startswith("https://internal.example.test/") for url in web.requests)


# -- where setup asks it --


@pytest.fixture
def client(tmp_path):
    database = _connect_database(tmp_path)
    try:
        with TestClient(_app(tmp_path, database)) as test_client:
            yield test_client
    finally:
        asyncio.run(database.close())


def test_the_server_answers_the_site_check_route(client):
    web = Web({"https://docs.example.test/": page})

    with web.http.serving(documentation_site):
        answered = client.post(SITE_CHECK_ROUTE, json={"url": "https://docs.example.test/"})
        refused = client.post(SITE_CHECK_ROUTE, json={"url": "http://docs.example.test/"})

    assert answered.status_code == 200, answered.text
    assert answered.json() == {
        "outcome": "opens",
        "site_url": "https://docs.example.test/",
        "sitemap_url": None,
        "repo_url": None,
        "status": 200,
    }
    assert refused.status_code == 400
    assert refused.json()["detail"]["code"] == "config_invalid"
    assert refused.json()["detail"]["fields"][0]["key"] == "base_url"


def test_a_my_computer_sources_setup_checks_the_site_on_that_computer():
    web = Web({"https://pages.github.example.test/acme/handbook/": redirect("https://github.example.test/login")})

    with web.http.serving(documentation_site):
        result = _run(DOCUMENTATION_SITE_CHECK_OPERATION, {"url": "https://pages.github.example.test/acme/handbook/"})
    refused = _run(DOCUMENTATION_SITE_CHECK_OPERATION, {"url": "http://docs.example.test/"})

    assert LOCAL_AGENT_SETUP_OPERATION_SOURCE_TYPES[DOCUMENTATION_SITE_CHECK_OPERATION] == "documentation_website"
    assert SETUP_RESULT_MODELS[DOCUMENTATION_SITE_CHECK_OPERATION] is DocumentationSiteCheckResult
    assert (
        result
        == DocumentationSiteCheckResult(
            operation=DOCUMENTATION_SITE_CHECK_OPERATION,
            outcome="github_sign_in",
            repo_url="https://github.example.test/acme/handbook",
            status=302,
        ).model_dump()
    )
    assert refused["outcome"] is None and "https://" in refused["error"]


def test_a_server_source_is_created_only_for_a_site_that_opens(client):
    web = Web(
        {
            "https://docs.example.test/handbook/": page,
            "https://private.example.test/": redirect("https://login.example.test/authorize"),
        }
    )

    with web.http.serving(documentation_site):
        created = _create_site(client, "https://docs.example.test/handbook/")
        refused = _create_site(client, "https://private.example.test/")

    assert created.status_code == 200, created.text
    assert created.json()["type"] == "documentation_website"
    assert refused.status_code == 400
    assert refused.json()["detail"]["fields"] == [
        {"key": "base_url", "message": "This site needs a sign-in, which MemForge cannot use for a website."}
    ]


def test_create_checks_the_page_a_run_starts_from_not_a_root_kept_behind_a_sign_in(client):
    # A host with no sitemap roots the site at its origin, which here asks for a sign-in; its docs folder opens.
    web = Web(
        {
            "https://app.example.test/": redirect("https://app.example.test/login"),
            "https://app.example.test/docs/intro": page,
            "https://app.example.test/docs/": page,
            "https://app.example.test/admin/": redirect("https://app.example.test/login"),
        }
    )
    root = "https://app.example.test/"

    with web.http.serving(documentation_site):
        selected = _create_site(
            client, root, page_scope="selected_pages", page_urls=["https://app.example.test/docs/intro"]
        )
        section = _create_site(client, root, page_scope="section", section_url="https://app.example.test/docs/")
        closed_section = _create_site(client, root, page_scope="section", section_url="https://app.example.test/admin/")
        scoped_requests = list(web.requests)
        whole_site = _create_site(client, root)

    assert selected.status_code == 200, selected.text
    assert section.status_code == 200, section.text
    assert root not in scoped_requests
    assert closed_section.status_code == 400
    assert closed_section.json()["detail"]["fields"] == [
        {"key": "section_url", "message": "This site needs a sign-in, which MemForge cannot use for a website."}
    ]
    assert whole_site.status_code == 400
    assert whole_site.json()["detail"]["fields"][0]["key"] == "base_url"


def test_a_source_that_replays_an_evaluation_snapshot_is_created_without_asking_the_site(client, monkeypatch):
    snapshots = Path(__file__).resolve().parents[1] / "evals" / "quality" / "quick" / "snapshots"
    monkeypatch.setenv(SNAPSHOT_ROOT_VARIABLE, str(snapshots))
    web = Web({})

    with web.http.serving(documentation_site):
        created = _create_site(
            client,
            "https://acme.github.io/kestrel/",
            page_scope="selected_pages",
            page_urls=["https://acme.github.io/kestrel/handbook/on-call/"],
            **{SNAPSHOT_CONFIG_FIELD: {"set": "documentation_website", "revision": 1}},
        )

    assert created.status_code == 200, created.text
    assert web.requests == []


def _create_site(client: TestClient, base_url: str, **scope: object):
    return client.post(
        "/api/v1/sources",
        json={
            "type": "documentation_website",
            "name": "Handbook",
            "access_policy": "workspace",
            "config": {"base_url": base_url, **scope},
        },
    )
