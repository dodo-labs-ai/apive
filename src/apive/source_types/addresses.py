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
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit

__all__ = [
    "ADDRESS_KEY_MAX_LENGTH",
    "confluence_address",
    "github_address",
    "jira_address",
    "notion_address",
    "page_address",
    "provider_address",
    "web_address",
]

ADDRESS_KEY_MAX_LENGTH = 2000
"""The longest address key a store indexes; a longer address cannot be looked up."""

_DEFAULT_PORTS = {"http": 80, "https": 443}
_FOLDER_INDEX = re.compile(r"/index\.html?$", re.IGNORECASE)
_CONFLUENCE_PAGE = re.compile(r"^(?P<site>.*?)/spaces/[^/]+/pages/(?P<page>\d+)(?:/.*)?$")
_CONFLUENCE_VIEW = re.compile(r"^(?P<site>.*?)/pages/viewpage\.action$")
_JIRA_ISSUE = re.compile(r"^(?P<site>.*?)/browse/(?P<key>[A-Za-z][A-Za-z0-9_]*-\d+)$")
_NOTION_ID = re.compile(r"(?:^|[-/])([0-9a-f]{32})$", re.IGNORECASE)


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
    """A repository file: owner and repository in any case, without view options or line fragments."""

    parts = _web_parts(url)
    if parts is None:
        return None
    site, path, _query = parts
    segments = path.split("/")
    return site + "/".join((*(segment.lower() for segment in segments[:3]), *segments[3:]))


def jira_address(url: str) -> str | None:
    """An issue: its key under the site, whichever comment or tab the link opens."""

    parts = _web_parts(url)
    match = _JIRA_ISSUE.match(parts[1]) if parts is not None else None
    return f"{parts[0]}{match['site']}/browse/{match['key'].upper()}" if parts is not None and match else None


def confluence_address(url: str) -> str | None:
    """A page by its id where the link holds one, else by its space and title."""

    parts = _web_parts(url)
    if parts is None:
        return None
    site, path, query = parts
    if match := _CONFLUENCE_PAGE.match(path):
        return f"{site}{match['site']}/pages/{match['page']}"
    if match := _CONFLUENCE_VIEW.match(path):
        page = parse_qs(query).get("pageId", [""])[0]
        return f"{site}{match['site']}/pages/{page}" if page.isdecimal() else None
    return site + path.replace("+", " ")


def notion_address(url: str) -> str | None:
    """A page by the id that ends its path: Notion serves it under several hosts and any title."""

    parts = _web_parts(url)
    if parts is None or not re.search(r"//(?:[^/]+\.)?notion\.(?:so|com|site)$", parts[0]):
        return None
    _site, path, query = parts
    # A page opened over a database view is named by ``p``.
    opened = parse_qs(query).get("p", [""])[0]
    match = _NOTION_ID.search(opened) or _NOTION_ID.search(path.replace("-", "")) or _NOTION_ID.search(path)
    return f"notion/{match[1].lower()}" if match else None


def _web_parts(url: str) -> tuple[str, str, str] | None:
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
    return site, re.sub(r"/{2,}", "/", unquote(parts.path)).rstrip("/"), parts.query
