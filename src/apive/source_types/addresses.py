"""The provider address of a document, in the one form two spellings of it share.

A reader copies a page's address from a browser, with a tracking parameter, a
line fragment or another form of the same link. Each source type declares how
its addresses are normalised (``SourceTypeDescriptor.normalize_address``), and
the store indexes the result beside each document's stored input. A lookup
normalises the given address by every type's rule, so it needs no knowledge of
which type holds the page.

Normalisation reads the address alone and never requests it.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, parse_qsl, unquote, unquote_plus, urlencode, urlsplit

__all__ = [
    "ADDRESS_KEY_MAX_LENGTH",
    "confluence_address",
    "feishu_address",
    "github_address",
    "jira_address",
    "linear_address",
    "linear_path",
    "notion_address",
    "page_address",
    "provider_address",
    "web_address",
    "wiki_link",
]

ADDRESS_KEY_MAX_LENGTH = 2000
"""The longest address key a store indexes; a longer address cannot be looked up."""

_DEFAULT_PORTS = {"http": 80, "https": 443}
_FOLDER_INDEX = re.compile(r"/index\.html?$", re.IGNORECASE)
_CONFLUENCE_PAGE = re.compile(r"/spaces/[^/]+/pages/(?P<page>\d+)(?:/.*)?$")
_CONFLUENCE_VIEW = re.compile(r"/pages/viewpage\.action$")
_CONFLUENCE_OTHER = re.compile(r"/(?:display|spaces)/.+$")
_JIRA_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*-\d+")
_JIRA_ISSUE = re.compile(rf"/(?:browse|issues)/(?P<key>{_JIRA_KEY.pattern})$")
_GITHUB_FILE_VIEWS = frozenset({"blame", "edit", "raw"})
_LINEAR_ISSUE = re.compile(r"/([a-zA-Z0-9][a-zA-Z0-9-]*)/issue/([a-zA-Z0-9_-]{1,20}-[0-9]+)(?:/[^/]+)?/?")
_FEISHU_WEB_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*(feishu\.cn|larksuite\.com|larkoffice\.com)")
_NOTION_ID = re.compile(r"(?:^|[-/])([0-9a-f]{8}(?:-?[0-9a-f]{4}){3}-?[0-9a-f]{12})$", re.IGNORECASE)


def provider_address(url: object) -> str | None:
    """``url`` when it is a web address, the only kind a reader can open or cite; else ``None``."""

    text = str(url or "").strip()
    return text if _web_parts(text) is not None else None


def web_address(url: str) -> str | None:
    """Any web page: the query counts, in any order, and the fragment does not."""

    parts = _web_parts(url)
    if parts is None:
        return None
    site, path, query = parts
    ordered = urlencode(sorted(parse_qsl(query, keep_blank_values=True)))
    return f"{site}{path}" + (f"?{ordered}" if ordered else "")


def page_address(url: str) -> str | None:
    """A page its path names alone, where a folder's ``index.html`` is the folder."""

    parts = _web_parts(url)
    if parts is None:
        return None
    site, path, _query = parts
    return site + _FOLDER_INDEX.sub("", path).rstrip("/")


def github_address(url: str) -> str | None:
    """A repository file: owner and repository in any case, whichever view of it the link opens."""

    parts = _web_parts(url)
    if parts is None:
        return None
    site, path, _query = parts
    segments = path.split("/")
    if len(segments) > 4 and segments[3] in _GITHUB_FILE_VIEWS:
        segments[3] = "blob"
    return site + "/".join((*(segment.lower() for segment in segments[:3]), *segments[3:]))


def jira_address(url: str) -> str | None:
    """An issue: its key on its host, from its own page, its project's issue list or a board that has it open.

    The path Jira is served under is left out, because a board's address does
    not show where it ends.
    """

    parts = _web_parts(url)
    if parts is None:
        return None
    site, path, query = parts
    match = _JIRA_ISSUE.search(path)
    key = match["key"] if match else parse_qs(query).get("selectedIssue", [""])[0]
    return f"{site}/browse/{key.upper()}" if _JIRA_KEY.fullmatch(key) else None


def confluence_address(url: str) -> str | None:
    """A page by its id where the link holds one, else by its space and title, or as its space's overview.

    The path Confluence is served under, such as ``/wiki``, is left out:
    Confluence reports a page's address without it, and a browser shows it.
    """

    parts = _web_parts(url, plus_is_space=True)
    if parts is None:
        return None
    site, path, query = parts
    if match := _CONFLUENCE_PAGE.search(path):
        return f"{site}/pages/{match['page']}"
    if _CONFLUENCE_VIEW.search(path):
        page = parse_qs(query).get("pageId", [""])[0]
        return f"{site}/pages/{page}" if page.isdecimal() else None
    match = _CONFLUENCE_OTHER.search(path)
    return site + (match[0] if match else path)


def linear_path(url: str) -> str | None:
    if re.search(r"[\s\\]", url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    return parts.path if parts.scheme in ("http", "https") and parts.netloc.lower() == "linear.app" else None


def linear_address(url: str) -> str | None:
    """A Linear issue by workspace and key, independent of the title slug."""

    match = _LINEAR_ISSUE.fullmatch(linear_path(str(url or "").strip()) or "")
    return f"linear/{match[1].lower()}/issue/{match[2].upper()}" if match else None


def wiki_link(value: str, *, space: bool = False) -> tuple[str, str] | None:
    """The web host and case-sensitive id from an HTTPS Wiki link."""
    if re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return None
    try:
        url = urlsplit(value)
        host = url.hostname or ""
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc.lower() != host or not _FEISHU_WEB_HOST.fullmatch(host):
        return None
    path = r"/wiki/space/([a-zA-Z0-9]+)/?" if space else r"/wiki/([a-zA-Z0-9]+)/?"
    match = re.fullmatch(path, url.path)
    return (host, match[1]) if match else None


def feishu_address(url: str) -> str | None:
    """A Wiki page keeps its case-sensitive token across Feishu and Lark hosts."""

    link = wiki_link(str(url or "").strip())
    return f"feishu/wiki/{link[1]}" if link else None


def notion_address(url: str) -> str | None:
    """A page by the id that ends its path: Notion serves it under several hosts and any title."""

    parts = _web_parts(url)
    if parts is None or not re.search(r"//(?:[^/]+\.)?notion\.(?:so|com|site)$", parts[0]):
        return None
    _site, path, query = parts
    # A page opened over a database view is named by ``p``.
    opened = parse_qs(query).get("p", [""])[0]
    match = _NOTION_ID.search(opened) or _NOTION_ID.search(path)
    return f"notion/{match[1].replace('-', '').lower()}" if match else None


def _web_parts(url: str, *, plus_is_space: bool = False) -> tuple[str, str, str] | None:
    """``(site, path, query)`` of a web address: https, lowercase host, decoded path without empty segments."""

    try:
        parts = urlsplit(str(url or "").strip())
        port = parts.port
    except ValueError:
        return None
    scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    site = f"https://{host}" + ("" if port in (None, _DEFAULT_PORTS[scheme]) else f":{port}")
    path = unquote_plus(parts.path) if plus_is_space else unquote(parts.path)
    return site, re.sub(r"/{2,}", "/", path).rstrip("/"), parts.query
