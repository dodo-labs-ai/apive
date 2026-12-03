"""What a documentation site is before it is a Source: its URLs, its root, its sitemap and its sign-in.

A person adds a documentation site by pasting a URL. The site check
(:func:`check_site`) requests it the way a reader's browser does, without any
credential, and answers one outcome:

- ``opens``: the page answers 2xx HTML, so the site is read as a
  documentation website; ``site_url`` is its root and ``sitemap_url`` its
  sitemap, when it has one that lists a page under the root;
- ``github_sign_in``: a redirect reaches GitHub's sign-in on the GitHub host
  the URL's Pages layout names, so the site is read from its repository;
  ``repo_url`` names it when the layout does;
- ``sign_in``: any other redirect to a sign-in page, or 401;
- ``unreachable``: no answer, a TLS failure, a redirect loop, more than
  :data:`MAX_REDIRECTS` redirects, or another status.

A run classifies every redirect it meets with the same rule
(:func:`sign_in_redirect`), so a site that starts asking for a sign-in fails
its run the way the check would have refused it. A redirect that stays on the
site is a sign-in only when it leads to the site's sign-in page, such as
``/login`` or ``/oauth2/authorize``; a documentation page about OAuth or SSO
is not one.

Pages layouts
-------------

The documented GitHub Pages URLs name the GitHub host that signs their
readers in, and most name the repository::

    https://pages.<host>/<owner>/<repo>/...    root /<owner>/<repo>/, repository <host>/<owner>/<repo>
    https://<host>/pages/<owner>/<repo>/...    root /pages/<owner>/<repo>/, repository <host>/<owner>/<repo>
    https://<owner>.github.io/<repo>/...       root /<repo>/, repository github.com/<owner>/<repo>
    https://<owner>.github.io/                 root /, repository github.com/<owner>/<owner>.github.io
    https://<random>.pages.github.io/...       root /, no repository: the host names none

Any other site's root is the folder of the sitemap its ``robots.txt`` names,
when the page lies under it; else the deepest folder of the page whose
``sitemap.xml`` answers; else the origin. A versioned site, such as one
``mike`` publishes under ``/latest/``, so keeps its version in its root.
The check follows a ``robots.txt`` or sitemap's redirects on its own HTTPS
origin, as a run does, short of a sign-in page.

A Pages layout is recognized by the URL's shape alone, so another site whose
URLs share it, such as ``https://docs.example.com/pages/team/guide/``, is taken
for one: its root is the layout's, and its own ``/login`` reads as a GitHub
sign-in whose repository does not exist, which the repository's setup then
cannot open.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from memforge.genes.toolkit.config import tls_verify
from memforge.genes.toolkit.http import ConnectorHttpClient, RetryPolicy

__all__ = [
    "MAX_REDIRECTS",
    "PagesLayout",
    "SITE_CHECK_TIMEOUT_SECONDS",
    "SiteCheck",
    "SiteCheckOutcome",
    "Sitemap",
    "canonical_page_url",
    "canonical_site_url",
    "check_site",
    "find_sitemap",
    "is_under",
    "pages_layout",
    "parse_sitemap",
    "require_https_url",
    "sign_in_redirect",
    "site_check_client",
    "sitemap_answering",
]

SiteCheckOutcome = Literal["opens", "github_sign_in", "sign_in", "unreachable"]

MAX_REDIRECTS = 20
"""The redirects one request follows, in the site check and in a run alike."""

SITE_CHECK_TIMEOUT_SECONDS = 15.0

GITHUB_COM = "github.com"
_GITHUB_IO = ".github.io"
_PRIVATE_PAGES = ".pages.github.io"
# The sign-in pages of a GitHub host: its login form, and the bounce a
# private Pages site sends a reader through on the way to it.
_GITHUB_SIGN_IN_PATHS = ("/login", "/sessions/_auth_request_bounce")
# The path segments and host names a sign-in page is served under. On the
# site's own host only a first segment counts, as ``/login`` or ``/sso/start``
# (``/.auth/login`` on Azure); on another host, such as an identity
# provider's, any segment does.
_SIGN_IN_WORDS = r"(?:login|logon|signin|sign-in|sign_in|sso|saml|saml2|oauth|oauth2|authorize|openid-connect|adfs)"
_SIGN_IN_SEGMENT = re.compile(rf"(?:^|/){_SIGN_IN_WORDS}(?:/|$|\.)")
_SIGN_IN_FIRST_SEGMENT = re.compile(rf"^/(?:\.auth/)?{_SIGN_IN_WORDS}(?:/|$|\.)")
_SIGN_IN_HOST_LABELS = frozenset({"login", "logon", "signin", "sso", "auth", "accounts", "idp", "adfs"})
_HTML_MEDIA_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_SITEMAP_LINE = re.compile(r"^\s*sitemap\s*:\s*(\S+)", re.IGNORECASE | re.MULTILINE)
# A folder's index page, which the folder's own URL serves.
_FOLDER_INDEX = re.compile(r"/index\.html?$")


def canonical_page_url(url: str) -> str:
    """A page's canonical URL: lowercase scheme and host, no query or fragment, repeated slashes collapsed, no final ``index.html`` and no trailing slash.

    ``https://Docs.Example.com//guide/intro/?tab=1#setup`` and
    ``https://docs.example.com/guide/intro/index.html`` both become
    ``https://docs.example.com/guide/intro``, since a folder's ``index.html``
    is the page its URL serves; the site's own root stays
    ``https://docs.example.com/``.
    """

    value = str(url or "").strip()
    if not value:
        return ""
    parts = urlsplit(value)
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    path = _FOLDER_INDEX.sub("/", path).rstrip("/") or "/"
    return urlunsplit(((parts.scheme or "https").lower(), parts.netloc.lower(), path, "", ""))


def canonical_site_url(url: str) -> str:
    """A site root or section as a folder: :func:`canonical_page_url` with one trailing slash."""

    canonical = canonical_page_url(url)
    return canonical if not canonical or canonical.endswith("/") else canonical + "/"


def is_under(url: str, root: str) -> bool:
    """Whether ``url`` is ``root`` or lies in the folder ``root`` names, on the same origin."""

    page = urlsplit(canonical_page_url(url))
    folder = urlsplit(canonical_site_url(root))
    if not page.netloc or page.scheme != folder.scheme or page.netloc != folder.netloc:
        return False
    return (page.path.rstrip("/") + "/").startswith(folder.path)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), "/", "", ""))


@dataclass(frozen=True)
class PagesLayout:
    """A documented GitHub Pages URL: the GitHub host that signs its readers in, its repository and its root."""

    github_host: str
    repo_url: str | None
    site_url: str

    @property
    def repository(self) -> str | None:
        """The repository as ``owner/repo``, or ``None`` for a privately published site."""

        if self.repo_url is None:
            return None
        return "/".join(urlsplit(self.repo_url).path.strip("/").split("/")[:2])


def pages_layout(url: str) -> PagesLayout | None:
    """The Pages layout ``url`` follows, or ``None`` for any other site (see the module docstring)."""

    canonical = canonical_page_url(url)
    if not canonical:
        return None
    parts = urlsplit(canonical)
    host = (parts.hostname or "").lower()
    segments = [segment for segment in parts.path.split("/") if segment]

    def at(path: str) -> str:
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))

    if host.endswith(_PRIVATE_PAGES):
        return PagesLayout(github_host=GITHUB_COM, repo_url=None, site_url=at("/"))
    if host.endswith(_GITHUB_IO):
        owner = host.removesuffix(_GITHUB_IO)
        if "." in owner or not owner:
            return None
        if segments:
            repo = segments[0]
            return PagesLayout(
                github_host=GITHUB_COM, repo_url=f"https://{GITHUB_COM}/{owner}/{repo}", site_url=at(f"/{repo}/")
            )
        return PagesLayout(github_host=GITHUB_COM, repo_url=f"https://{GITHUB_COM}/{owner}/{host}", site_url=at("/"))
    if host.startswith("pages.") and len(segments) >= 2:
        github_netloc = parts.netloc[len("pages.") :]
        owner, repo = segments[:2]
        return PagesLayout(
            github_host=github_netloc,
            repo_url=f"https://{github_netloc}/{owner}/{repo}",
            site_url=at(f"/{owner}/{repo}/"),
        )
    if len(segments) >= 3 and segments[0] == "pages":
        owner, repo = segments[1:3]
        return PagesLayout(
            github_host=parts.netloc,
            repo_url=f"https://{parts.netloc}/{owner}/{repo}",
            site_url=at(f"/pages/{owner}/{repo}/"),
        )
    return None


def sign_in_redirect(source: str, target: str, layout: PagesLayout | None) -> SiteCheckOutcome | None:
    """What a redirect from ``source`` to ``target`` says about the site: ``github_sign_in``, ``sign_in``, or ``None``.

    - A redirect to ``/login`` or ``/sessions/_auth_request_bounce`` on the
      GitHub host of the URL's Pages ``layout`` is a GitHub sign-in.
    - A redirect to another host is a sign-in when its host is a sign-in host
      (``login.``, ``sso.``, ``auth.`` ...) or a segment of its path names a
      sign-in page (``/saml2/sso``, ``/protocol/openid-connect/auth`` ...).
    - A redirect on the same host is a sign-in only when its path starts with
      a sign-in page (``/login``, ``/sso/...``, ``/oauth2/authorize``), so
      ``/guides/oauth`` to ``/guides/oauth/`` stays a page of the site.
    """

    parts = urlsplit(target)
    path = (parts.path or "/").rstrip("/").lower() or "/"
    if layout is not None and parts.netloc.lower() == layout.github_host.lower():
        if any(path == sign_in or path.startswith(f"{sign_in}/") for sign_in in _GITHUB_SIGN_IN_PATHS):
            return "github_sign_in"
    if parts.netloc.lower() == urlsplit(source).netloc.lower():
        return "sign_in" if _SIGN_IN_FIRST_SEGMENT.search(path) else None
    host_label = (parts.hostname or "").split(".", 1)[0].lower()
    if _SIGN_IN_SEGMENT.search(path) or host_label in _SIGN_IN_HOST_LABELS:
        return "sign_in"
    return None


def _media_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").split(";", 1)[0].strip().lower()


# -- sitemaps --


@dataclass(frozen=True)
class Sitemap:
    """A sitemap that answered: its URL, and each page it lists with the ``lastmod`` it gives, in its order."""

    url: str
    pages: tuple[tuple[str, str | None], ...]


def parse_sitemap(body: bytes) -> tuple[str, list[tuple[str, str | None]]]:
    """A sitemap's root element name (``urlset`` or ``sitemapindex``) and each ``<loc>`` with its ``<lastmod>``.

    The XML declares its own encoding, UTF-8 by default. Anything else raises ``ValueError``.
    """

    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ValueError(f"the sitemap is not XML: {exc}") from None
    namespace = root.tag.split("}", 1)[0] + "}" if root.tag.startswith("{") else ""
    kind = root.tag.rsplit("}", 1)[-1]
    if kind not in {"urlset", "sitemapindex"}:
        raise ValueError(f"the sitemap's root element is {kind}, not urlset or sitemapindex")
    entry = "url" if kind == "urlset" else "sitemap"
    entries: list[tuple[str, str | None]] = []
    for node in root.findall(f"{namespace}{entry}"):
        loc = node.find(f"{namespace}loc")
        if loc is None or not (loc.text or "").strip():
            continue
        lastmod = node.find(f"{namespace}lastmod")
        entries.append((loc.text.strip(), (lastmod.text or "").strip() or None if lastmod is not None else None))
    return kind, entries


Get = Callable[[str], Awaitable[httpx.Response]]


async def _answer(get: Get, url: str, *, tolerate_unanswered: bool) -> httpx.Response | None:
    """The site's answer at ``url``; a request that got none raises, or is ``None`` when ``tolerate_unanswered``.

    No answer is a transport failure, or a 5xx or 429 the client raised
    after its retries: an answered 4xx or redirect is returned as it arrived.
    """

    try:
        return await get(url)
    except httpx.HTTPError:
        if tolerate_unanswered:
            return None
        raise


async def sitemap_answering(
    get: Get, url: str, *, strict: bool = False, tolerate_unanswered: bool = False
) -> Sitemap | None:
    """The sitemap at ``url`` when it answers 2xx and parses, a sitemap index followed one level; else ``None``.

    An answer that is not 2xx, or a body that is not a sitemap, is no
    sitemap. A child sitemap of an index that cannot be read, or that lies
    off the index's own HTTPS origin, means the index lists less than the
    site holds: ``strict`` raises ``ValueError``, otherwise the sitemap does
    not answer. The site never sends a request anywhere else through its
    sitemap. A request that gets no answer raises (:func:`_answer`), unless
    ``tolerate_unanswered``.
    """

    response = await _answer(get, url, tolerate_unanswered=tolerate_unanswered)
    if response is None or not 200 <= response.status_code < 300:
        return None
    try:
        kind, entries = parse_sitemap(response.content)
    except ValueError:
        return None
    if kind == "urlset":
        return Sitemap(url=url, pages=tuple(entries))
    pages: list[tuple[str, str | None]] = []
    for child_url, _lastmod in entries:
        try:
            pages.extend(await _child_sitemap(get, url, urljoin(url, child_url), tolerate_unanswered))
        except ValueError:
            if strict:
                raise
            return None
    return Sitemap(url=url, pages=tuple(pages))


async def _child_sitemap(
    get: Get, index_url: str, child_url: str, tolerate_unanswered: bool
) -> list[tuple[str, str | None]]:
    """The pages a sitemap index's child lists; ``ValueError`` when the child cannot be read as one."""

    if not is_under(child_url, _origin(index_url)):
        raise ValueError(f"the sitemap index at {index_url} names {child_url}, off the site")
    child = await _answer(get, child_url, tolerate_unanswered=tolerate_unanswered)
    if child is None or not 200 <= child.status_code < 300:
        answered = f"answered HTTP {child.status_code}" if child is not None else "did not answer"
        raise ValueError(f"the sitemap {child_url}, which the sitemap index at {index_url} names, {answered}")
    child_kind, child_entries = parse_sitemap(child.content)
    if child_kind != "urlset":
        raise ValueError(f"the sitemap index at {index_url} names another index, {child_url}")
    return child_entries


async def robots_sitemaps(get: Get, site_url: str, *, tolerate_unanswered: bool = False) -> list[str]:
    """The sitemaps the site's ``robots.txt`` names with a ``Sitemap:`` line, absolute; empty when it has none.

    A ``robots.txt`` that answers anything but 2xx names none; one that gets
    no answer raises (:func:`_answer`), unless ``tolerate_unanswered``.
    """

    robots_url = urljoin(_origin(site_url), "robots.txt")
    response = await _answer(get, robots_url, tolerate_unanswered=tolerate_unanswered)
    if response is None or not 200 <= response.status_code < 300:
        return []
    served_url = str(response.url) or robots_url
    return [urljoin(served_url, match) for match in _SITEMAP_LINE.findall(response.text)]


# -- the site check --


@dataclass(frozen=True)
class SiteCheck:
    """The site check's answer; ``site_url``, ``sitemap_url``, ``repo_url`` and ``status`` are ``None`` where they do not apply."""

    outcome: SiteCheckOutcome
    site_url: str | None = None
    sitemap_url: str | None = None
    repo_url: str | None = None
    status: int | None = None


def site_check_client() -> ConnectorHttpClient:
    """The client a site check sends its requests with: no credential, one attempt, and the type's TLS settings."""

    return ConnectorHttpClient(
        product_name="Documentation website",
        headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
        timeout=SITE_CHECK_TIMEOUT_SECONDS,
        verify=tls_verify({}, honor_requests_ca_bundle=True),
        follow_redirects=False,
        retry=RetryPolicy(attempts=1),
    )


def require_https_url(url: str) -> str:
    """``url`` stripped, or ``ValueError`` when it is not an absolute HTTPS URL."""

    value = str(url or "").strip()
    parts = urlsplit(value)
    if parts.scheme.lower() != "https" or not parts.netloc:
        raise ValueError("Enter the site's address as an https:// URL")
    return value


async def check_site(url: str, client: ConnectorHttpClient | None = None) -> SiteCheck:
    """Whether the page at ``url`` opens for a reader without credentials, and the site's root when it does.

    Redirects are followed one at a time, at most :data:`MAX_REDIRECTS`, so
    each one is classified (:func:`sign_in_redirect`) before it is followed. A
    redirect back to a URL already requested, exactly as requested, is a loop;
    ``/guide`` to ``/guide/`` is not. ``ValueError`` when ``url`` is not an
    HTTPS URL.
    """

    current = require_https_url(url)
    layout = pages_layout(current)
    owned = client is None
    http = client or site_check_client()
    try:
        seen = {_requested(current)}
        for _hop in range(MAX_REDIRECTS + 1):
            try:
                response = await http.get(current)
            except httpx.HTTPStatusError as exc:
                return SiteCheck(outcome="unreachable", status=exc.response.status_code)
            except httpx.HTTPError:
                return SiteCheck(outcome="unreachable")
            if response.status_code == 401:
                return SiteCheck(outcome="sign_in", status=401)
            location = response.headers.get("location") if response.is_redirect else None
            if location:
                target = urljoin(current, location)
                outcome = sign_in_redirect(current, target, layout)
                if outcome is not None:
                    repo_url = layout.repo_url if outcome == "github_sign_in" and layout is not None else None
                    return SiteCheck(outcome=outcome, repo_url=repo_url, status=response.status_code)
                if urlsplit(target).scheme.lower() != "https" or _requested(target) in seen:
                    return SiteCheck(outcome="unreachable", status=response.status_code)
                seen.add(_requested(target))
                current = target
                continue
            if 200 <= response.status_code < 300 and _media_type(response) in _HTML_MEDIA_TYPES:
                site_url, sitemap_url = await _site_root(_following_redirects(http.get), current)
                return SiteCheck(
                    outcome="opens", site_url=site_url, sitemap_url=sitemap_url, status=response.status_code
                )
            return SiteCheck(outcome="unreachable", status=response.status_code)
        return SiteCheck(outcome="unreachable", status=response.status_code)
    finally:
        if owned:
            await http.aclose()


def _requested(url: str) -> str:
    """``url`` as a request names it: lowercase scheme and host, its path and query as given, no fragment."""

    parts = urlsplit(url)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))


def _following_redirects(get: Get) -> Get:
    """``get`` that follows a ``robots.txt`` or sitemap's redirects, at most :data:`MAX_REDIRECTS`, as a run does.

    The check's client follows none itself. A redirect is followed only on
    the HTTPS origin it starts from and short of a sign-in page
    (:func:`sign_in_redirect`); any other is the answer, which is no sitemap.
    """

    async def follow(url: str) -> httpx.Response:
        current = url
        response = await get(current)
        for _hop in range(MAX_REDIRECTS):
            location = response.headers.get("location") if response.is_redirect else None
            if not location:
                break
            target = urljoin(current, location)
            parts, origin = urlsplit(target), urlsplit(current)
            if (
                parts.scheme.lower() != "https"
                or parts.netloc.lower() != origin.netloc.lower()
                or sign_in_redirect(current, target, pages_layout(current)) is not None
            ):
                break
            current = target
            response = await get(current)
        return response

    return follow


async def _site_root(get: Get, page_url: str) -> tuple[str, str | None]:
    """The root of the site ``page_url`` opened at, and its sitemap when one answers and lists a page under the root.

    The check sends each request once, so a sitemap whose request gets no
    answer is passed over here, where a run would fail (:func:`find_sitemap`).
    """

    layout = pages_layout(page_url)
    if layout is not None:
        sitemap = await find_sitemap(get, layout.site_url, tolerate_unanswered=True)
        return layout.site_url, _listing_sitemap(sitemap, layout.site_url)
    origin = urlsplit(page_url).netloc.lower()
    robots = [
        url
        for url in await robots_sitemaps(get, page_url, tolerate_unanswered=True)
        if urlsplit(url).netloc.lower() == origin
    ]
    for sitemap_url in sorted(robots, key=lambda url: len(urlsplit(url).path), reverse=True):
        folder = canonical_site_url(urljoin(sitemap_url, "."))
        if is_under(page_url, folder):
            sitemap = await sitemap_answering(get, sitemap_url, tolerate_unanswered=True)
            if sitemap is not None:
                return folder, _listing_sitemap(sitemap, folder)
    for folder in _folders(page_url):
        sitemap = await sitemap_answering(get, urljoin(folder, "sitemap.xml"), tolerate_unanswered=True)
        if sitemap is not None:
            return folder, _listing_sitemap(sitemap, folder)
    return _origin(page_url), None


def _listing_sitemap(sitemap: Sitemap | None, root: str) -> str | None:
    """The sitemap's URL when it lists a page under ``root``; ``None`` for one of ``http://`` URLs or another host's.

    Only such a sitemap can list the site, so only it turns on Remove pages missing from the sitemap.
    """

    if sitemap is None or not any(is_under(url, root) for url, _lastmod in sitemap.pages):
        return None
    return sitemap.url


def _folders(page_url: str) -> list[str]:
    """The folders ``page_url`` lies in, deepest first, its own path included when it names a folder."""

    canonical = canonical_page_url(page_url)
    parts = urlsplit(canonical)
    segments = [segment for segment in parts.path.split("/") if segment]
    folders = []
    for depth in range(len(segments), -1, -1):
        path = "/" + "".join(f"{segment}/" for segment in segments[:depth])
        folders.append(urlunsplit((parts.scheme, parts.netloc, path, "", "")))
    return folders


async def find_sitemap(
    get: Get,
    site_url: str,
    section_url: str | None = None,
    *,
    strict: bool = False,
    tolerate_unanswered: bool = False,
) -> Sitemap | None:
    """The first sitemap that answers for a site (or one of its sections), in the order a run reads them.

    1. a ``Sitemap:`` line of the site's ``robots.txt`` under ``site_url``;
    2. ``sitemap.xml`` at the section's root;
    3. ``sitemap.xml`` at the URL ``site_url`` redirects to, as a versioned
       site serves ``/latest/``;
    4. ``sitemap.xml`` at ``site_url``.

    A candidate that answers anything but a sitemap is passed over. A
    request that gets no answer, a transport failure or a 5xx or 429 after
    the client's retries, raises, so a passing outage never makes a later
    candidate, or a crawl, stand in for the site's sitemap; the site check,
    which sends each request once, passes ``tolerate_unanswered`` instead.
    ``strict`` raises when a sitemap index that answered cannot be read whole
    (:func:`sitemap_answering`).
    """

    tolerate = tolerate_unanswered
    candidates = [
        url for url in await robots_sitemaps(get, site_url, tolerate_unanswered=tolerate) if is_under(url, site_url)
    ]
    if section_url:
        candidates.append(urljoin(canonical_site_url(section_url), "sitemap.xml"))
    redirected = await _redirect_target(get, site_url, tolerate_unanswered=tolerate)
    if redirected is not None and is_under(redirected, site_url):
        candidates.append(urljoin(canonical_site_url(redirected), "sitemap.xml"))
    candidates.append(urljoin(canonical_site_url(site_url), "sitemap.xml"))
    tried: set[str] = set()
    for candidate in candidates:
        if candidate in tried:
            continue
        tried.add(candidate)
        sitemap = await sitemap_answering(get, candidate, strict=strict, tolerate_unanswered=tolerate)
        if sitemap is not None:
            return sitemap
    return None


async def _redirect_target(get: Get, site_url: str, *, tolerate_unanswered: bool) -> str | None:
    """Where ``site_url`` sends a reader, when it answers with a redirect or lands elsewhere; else ``None``."""

    response = await _answer(get, canonical_site_url(site_url), tolerate_unanswered=tolerate_unanswered)
    if response is None:
        return None
    if response.is_redirect and response.headers.get("location"):
        return urljoin(canonical_site_url(site_url), response.headers["location"])
    final = str(response.url or "")
    if final and canonical_page_url(final) != canonical_page_url(site_url):
        return final
    return None
