"""Resolve the installer's package index and read its Simple Repository API."""

from __future__ import annotations

import configparser
import ipaddress
import json
import os
import re
import socket
import sys
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

import httpx
from packaging.utils import canonicalize_name, parse_sdist_filename, parse_wheel_filename
from packaging.version import Version

from apive.system_proxy import system_proxy_sync_transport

DEFAULT_SIMPLE_INDEX_URL = "https://pypi.org/simple/"
SIMPLE_API_ACCEPT = "application/vnd.pypi.simple.v1+json, application/vnd.pypi.simple.v1+html;q=0.9, text/html;q=0.8"
_MAX_REDIRECTS = 5


def unnamed_url(url: str) -> str:
    name, _, address = url.partition("=")
    return address if name and "://" not in name and address.startswith(("http://", "https://")) else url


def _index_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0 or parts.netloc.endswith(":"):
            return None
        authority = parts.netloc.rsplit("@", 1)[-1]
        if authority.startswith("[") and not re.fullmatch(r"\[[^]]+\](?::[0-9]+)?", authority):
            return None
        if any(c.isspace() or ord(c) < 32 for c in url) or not httpx.URL(url).host:
            return None
    except (ValueError, httpx.InvalidURL):
        return None
    return url


def apive_index_url(env: Mapping[str, str]) -> str | None:
    value = env.get("APIVE_PYPI_INDEX_URL", "").strip()
    if value and not _index_url(value):
        raise ValueError("APIVE_PYPI_INDEX_URL must be an HTTP or HTTPS Simple Repository URL.")
    return value or None


def redact_index_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname:
            return parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()
    except ValueError:
        pass
    return "<invalid index URL>"


def _config_paths(tool: Literal["uv", "pip"], env: Mapping[str, str]) -> Iterator[Path]:
    if tool == "uv" and env.get("UV_NO_CONFIG", "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    key = f"{tool.upper()}_CONFIG_FILE"
    try:
        if selected := env.get(key):
            if tool == "pip" and selected == os.devnull:
                return
            path = Path(selected).expanduser()
            if tool == "uv" or path.is_file():
                yield path
                return
        home = Path(env.get("HOME") or env.get("USERPROFILE") or "~").expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Cannot resolve the config path. Check {key} and your home directory.") from exc
    filename = "uv.toml" if tool == "uv" else "pip.conf"
    if env.get("APPDATA"):
        yield Path(env["APPDATA"]) / tool / ("pip.ini" if tool == "pip" else filename)
    config = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    mac = home / "Library" / "Application Support"
    for root in ((mac, config) if tool == "pip" and sys.platform == "darwin" else (config, mac)):
        yield root / tool / filename
    if tool == "pip":
        yield home / ".pip" / filename


def _uv_index(text: str) -> str | None:
    config = tomllib.loads(text)
    indexes = config.get("index")
    if isinstance(indexes, list):
        for entry in indexes:
            if isinstance(entry, dict) and entry.get("default") is True:
                if url := _index_url(entry.get("url")):
                    return url
    return _index_url(config.get("index-url"))


def configured_index(tool: Literal["uv", "pip"], env: Mapping[str, str], *, strict: bool = False) -> str | None:
    for path in _config_paths(tool, env):
        try:
            text = path.read_text(encoding="utf-8")
            if tool == "uv":
                url = _uv_index(text)
            else:
                parser = configparser.RawConfigParser()
                parser.read_string(text)
                url = _index_url(parser.get("global", "index-url", fallback=None))
            if url:
                return url
        except RecursionError as exc:
            if strict:
                raise ValueError("Package index configuration is nested too deeply.") from exc
        except (OSError, ValueError, configparser.Error):
            continue
    return None


def resolve_package_index_url(
    installer: Literal["uv", "pipx"] | None = None, env: Mapping[str, str] | None = None, *, strict: bool = False
) -> str:
    env = os.environ if env is None else env
    if override := apive_index_url(env):
        return override
    if installer != "pipx":
        for key in ("UV_DEFAULT_INDEX", "UV_INDEX_URL"):
            if url := _index_url(unnamed_url(env.get(key, "").strip())):
                return url
        if url := configured_index("uv", env, strict=strict):
            return url
    if installer != "uv" and (url := _index_url(env.get("PIP_INDEX_URL"))):
        return url
    if installer == "pipx" and (url := configured_index("pip", env, strict=strict)):
        return url
    return DEFAULT_SIMPLE_INDEX_URL


def _filename(url: object) -> str:
    try:
        return unquote(urlsplit(url).path.rsplit("/", 1)[-1]) if isinstance(url, str) else ""
    except ValueError:
        return ""


def _distributions(content_type: str, text: str) -> Iterator[tuple[str, ...]]:
    if "json" in content_type.lower() or text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Invalid JSON from the package index.") from exc
        if not isinstance(data, dict) or not isinstance(data.get("files"), list):
            raise ValueError("Invalid Simple Repository response. Expected a list of files.")
        for entry in data["files"]:
            if isinstance(entry, dict) and entry.get("yanked", False) is False:
                name = entry.get("filename")
                yield (name if isinstance(name, str) and name else _filename(entry.get("url")),)
        return

    from bs4 import BeautifulSoup, ParserRejectedMarkup

    try:
        page = BeautifulSoup(text, "html.parser")
    except (AssertionError, ValueError, ParserRejectedMarkup) as exc:
        raise ValueError("Invalid HTML from the package index.") from exc
    for link in page.find_all("a", href=True):
        filename = _filename(link["href"])
        if "data-yanked" not in link.attrs and not filename.lower().endswith((".asc", ".sig", ".metadata")):
            yield link.get_text(strip=True), filename


def resolve_simple_releases(package: str, *, content_type: str, body: bytes | str) -> set[Version]:
    """Keep all installable versions for exact pins as well as channel maxima."""
    target = canonicalize_name(package)
    versions = set()
    for candidates in _distributions(content_type, body.decode() if isinstance(body, bytes) else body):
        for filename in candidates:
            filename = filename.lower()
            try:
                parse = parse_wheel_filename if filename.endswith(".whl") else parse_sdist_filename
                name, version, *_ = parse(filename)
            except ValueError:
                continue
            if name == target and not version.is_devrelease:
                versions.add(version)
                break
    return versions


def _local_host(host: str) -> bool:
    host = unquote(host).lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            # Resolvers also accept shortened, octal and integer IPv4 literals.
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return not address.is_global or address.is_multicast or address.is_link_local


def _validate_location(response: httpx.Response) -> None:
    # HTTPX prepares next_request even with redirects disabled. Check the raw authority first.
    if not response.has_redirect_location:
        return
    location = response.headers["location"].strip()
    if location.startswith("//"):
        location = response.url.scheme + ":" + location
    try:
        if not location or (httpx.URL(location).scheme and not _index_url(location)):
            raise ValueError
    except (ValueError, httpx.InvalidURL):
        raise ValueError("Unsafe or invalid package index redirect.") from None


def _origin(url: httpx.URL) -> tuple[str, bytes, int | None]:
    return url.scheme, url.raw_host, url.port


def fetch_simple_index(url: str, timeout: httpx.Timeout) -> httpx.Response:
    if not _index_url(url):
        raise ValueError("Invalid package index URL.")
    current = httpx.URL(url)
    auth = (current.username, current.password) if current.userinfo else None
    jars = {}
    try:
        client = httpx.Client(transport=system_proxy_sync_transport(), follow_redirects=False, timeout=timeout)
    except (ValueError, httpx.InvalidURL) as exc:
        raise ValueError("Check the package index URL and HTTPS_PROXY settings.") from exc
    with client:
        client.event_hooks["response"].append(_validate_location)
        for _ in range(_MAX_REDIRECTS + 1):
            origin = _origin(current)
            client.cookies = jars.get(origin, httpx.Cookies())
            with client.stream(
                "GET", current.copy_with(userinfo=b""), auth=auth, headers={"Accept": SIMPLE_API_ACCEPT}
            ) as response:
                if response.next_request is None:
                    response.raise_for_status()
                    response.read()
                    return response
                jars[origin] = client.cookies
                target = response.next_request.url
                if _origin(target) != origin:
                    if (current.scheme == "https" and target.scheme != "https") or _local_host(target.host):
                        raise ValueError("Unsafe or invalid package index redirect.")
                    auth = None
                current = target
    raise ValueError("Too many package index redirects.")
