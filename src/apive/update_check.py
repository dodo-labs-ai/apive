"""Release discovery shared by the CLI, collector and local admin server."""

from __future__ import annotations

import argparse
import configparser
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies_environment

import httpcore
import httpx
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from apive.paths import resolve_paths
from apive.private_file import atomic_write
from apive.release import UNINSTALLED_VERSION
from apive.system_proxy import SystemProxyRoutes

if TYPE_CHECKING:
    from apive.local_agent.upgrade import InstallEnvironment

UPDATE_CHECK_DISABLE_ENV = "APIVE_NO_UPDATE_CHECK"
UPDATE_CHECK_TTL_SECONDS = 86_400
UPDATE_CHECK_RETRY_BACKOFF_SECONDS = 3_600
PASSIVE_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
EXPLICIT_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
DEFAULT_SIMPLE_INDEX_URL = "https://pypi.org/simple/"
SIMPLE_API_ACCEPT = "application/vnd.pypi.simple.v1+json, application/vnd.pypi.simple.v1+html;q=0.9, text/html;q=0.8"
RELEASE_NOTES_URL_TEMPLATE = "https://github.com/dodo-labs-ai/apive/releases/tag/apive-v{version}"
_PACKAGES = ("apive", "apive-collector")


def update_check_disabled() -> bool:
    return os.getenv(UPDATE_CHECK_DISABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class ReleaseCache:
    package: str
    checked_at: str
    latest_stable: str | None
    latest_prerelease: str | None
    schema_version: int = 1

    def fresh(self) -> bool:
        age = time.time() - datetime.fromisoformat(self.checked_at).timestamp()
        return 0 <= age < UPDATE_CHECK_TTL_SECONDS


@dataclass(frozen=True, slots=True)
class UpdateAvailability:
    package: str
    current_version: str
    latest_version: str | None
    latest_stable: str | None
    latest_prerelease: str | None
    channel: Literal["stable", "prerelease"]
    update_available: bool
    checked_at: str | None
    release_notes_url: str | None


def _cache_path(package: str) -> Path:
    if package not in _PACKAGES:
        raise ValueError("Unknown package")
    return resolve_paths().cache_dir / f"update-check-{package}.json"


def read_cache(package: str) -> ReleaseCache | None:
    try:
        data = json.loads(_cache_path(package).read_text(encoding="utf-8"))
        if type(data["schema_version"]) is not int or data["schema_version"] != 1 or data["package"] != package:
            return None
        cache = ReleaseCache(**data)
        if datetime.fromisoformat(cache.checked_at).tzinfo is None:
            return None
        for value in (cache.latest_stable, cache.latest_prerelease):
            if value is not None and (
                not isinstance(value, str) or str(Version(value)) != value or Version(value).is_devrelease
            ):
                return None
        if cache.latest_stable and Version(cache.latest_stable).is_prerelease:
            return None
        return cache
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return None


def unnamed_url(url: str) -> str:
    name, _, address = url.partition("=")
    if name and "://" not in name and address.startswith(("http://", "https://")):
        return address
    return url


def _validate_endpoint(url: str, schemes: tuple[str, ...]) -> None:
    """Validate the raw authority before URL normalization discards port syntax."""
    parts = urlsplit(url)
    authority = parts.netloc.rsplit("@", 1)[-1]
    if (
        parts.scheme not in schemes
        or not parts.hostname
        or authority.endswith(":")
        or parts.port == 0
        or any(char.isspace() or ord(char) < 32 for char in url)
    ):
        raise ValueError("Invalid network endpoint.")
    if authority.startswith("[") and not re.fullmatch(r"\[[^]]+\](?::[0-9]+)?", authority):
        raise ValueError("Invalid network endpoint.")


def _index_url(value: object, *, named: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if named:
        url = unnamed_url(url)
    try:
        _validate_endpoint(url, ("http", "https"))
    except ValueError:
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
    roots = (mac, config) if tool == "pip" and sys.platform == "darwin" else (config, mac)
    for root in roots:
        yield root / tool / filename
    if tool == "pip":
        yield home / ".pip" / filename


def configured_index(tool: Literal["uv", "pip"], env: Mapping[str, str], *, strict: bool = False) -> str | None:
    for path in _config_paths(tool, env):
        try:
            text = path.read_text(encoding="utf-8")
            if tool == "uv":
                config = tomllib.loads(text)
                indexes = config.get("index")
                if isinstance(indexes, list):
                    for entry in indexes:
                        if isinstance(entry, dict) and entry.get("default") is True:
                            if url := _index_url(entry.get("url")):
                                return url
                value = config.get("index-url")
            else:
                parser = configparser.RawConfigParser(interpolation=None)
                parser.read_string(text)
                value = parser.get("global", "index-url", fallback=None)
            if url := _index_url(value):
                return url
        except RecursionError as exc:
            if strict:
                raise ValueError("Package index configuration is nested too deeply.") from exc
        except (OSError, ValueError, configparser.Error):
            continue
    return None


def resolve_package_index_url(
    installer: Literal["uv", "pipx"] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    strict: bool = False,
) -> str:
    env = os.environ if env is None else env
    if override := apive_index_url(env):
        return override
    if installer != "pipx":
        for key in ("UV_DEFAULT_INDEX", "UV_INDEX_URL"):
            if url := _index_url(env.get(key), named=True):
                return url
        if url := configured_index("uv", env, strict=strict):
            return url
    if installer != "uv":
        if url := _index_url(env.get("PIP_INDEX_URL")):
            return url
        if installer == "pipx" and (url := configured_index("pip", env, strict=strict)):
            return url
    return DEFAULT_SIMPLE_INDEX_URL


def _version_from_distribution_filename(package: str, filename: str) -> Version | None:
    target = canonicalize_name(package)
    lower = filename.lower()
    if lower.endswith(".whl"):
        try:
            name, version, _, _ = parse_wheel_filename(filename[:-4] + ".whl")
        except ValueError:
            return None
        return version if name == target and not version.is_devrelease else None
    if not lower.endswith((".tar.gz", ".zip")):
        return None
    stem = filename[:-7] if lower.endswith(".tar.gz") else filename[:-4]
    for separator in re.finditer("-", stem):
        if canonicalize_name(stem[: separator.start()]) == target:
            try:
                version = Version(stem[separator.end() :])
            except ValueError:
                continue
            return None if version.is_devrelease else version
    return None


def _url_filename(url: object) -> str:
    if not isinstance(url, str):
        return ""
    try:
        return unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    except ValueError:
        return ""


class _SimpleLinks(HTMLParser):
    def __init__(self, package: str) -> None:
        super().__init__()
        self.package = package
        self.versions: set[Version] = set()
        self.href: str | None = None
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            attributes = dict(attrs)
            self.href = None if "data-yanked" in attributes else attributes.get("href")
            self.text.clear()

    def handle_data(self, data):
        if self.href is not None:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href is not None:
            basename = _url_filename(self.href)
            self.href = None
            if basename.lower().endswith((".asc", ".sig", ".metadata")):
                return
            for candidate in ("".join(self.text).strip(), basename):
                if (version := _version_from_distribution_filename(self.package, candidate)) is not None:
                    self.versions.add(version)
                    break


def resolve_simple_releases(package: str, *, content_type: str, body: bytes | str) -> set[Version]:
    """Retain every non-yanked release for exact pins as well as channel maxima."""
    text = body.decode("utf-8") if isinstance(body, bytes) else body
    media = content_type.lower()
    if "application/vnd.pypi.simple.v1+json" in media or "application/json" in media or text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Invalid JSON from the package index.") from exc
        if not isinstance(data, dict) or not isinstance(data.get("files"), list):
            raise ValueError("Invalid Simple Repository response. Expected a list of files.")
        versions = set()
        for entry in data["files"]:
            if not isinstance(entry, dict) or entry.get("yanked"):
                continue
            filename = entry.get("filename")
            if not isinstance(filename, str) or not filename:
                filename = _url_filename(entry.get("url"))
            if (version := _version_from_distribution_filename(package, filename)) is not None:
                versions.add(version)
        return versions

    links = _SimpleLinks(package)
    try:
        links.feed(text)
        links.close()
    except (AssertionError, ValueError) as exc:
        raise ValueError("Invalid HTML from the package index.") from exc
    return links.versions


_MAX_INDEX_REDIRECTS = 5


def _local_host(host: str) -> bool:
    host = unquote(host).lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # The system resolver also accepts shortened, octal and integer IPv4 literals.
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return not address.is_global or address.is_multicast or address.is_link_local or address.is_unspecified


def _origin(url: httpx.URL) -> tuple[str, str, int]:
    return url.scheme, url.host, url.port or (443 if url.scheme == "https" else 80)


def _validate_redirect(response: httpx.Response) -> None:
    # HTTPX prepares a next request even when automatic redirects are disabled.
    if not response.has_redirect_location:
        return
    location = response.headers["location"]
    try:
        if location.startswith("//"):
            _validate_endpoint("https:" + location, ("https",))
        elif urlsplit(location).scheme:
            _validate_endpoint(location, ("https", "http"))
        httpx.URL(location)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("Unsafe or invalid package index redirect.") from None


def _redirect_target(current: httpx.URL, location: str, *, index: httpx.URL) -> httpx.URL:
    try:
        target = current.join(location)
        if target.scheme not in ("https", "http") or not target.host or target.port == 0 or not location.strip():
            raise ValueError
        if current.scheme == "https" and target.scheme != "https":
            raise ValueError
        if _origin(target) != _origin(index) and _local_host(target.host):
            raise ValueError
    except (ValueError, httpx.InvalidURL) as exc:
        raise ValueError("Unsafe or invalid package index redirect.") from exc
    return target.copy_with(userinfo=current.userinfo if _origin(current) == _origin(target) else b"")


def _interleave_addresses(addresses: list[str]) -> Iterator[str]:
    """Preserve resolver preference within each family and alternate starting with the first."""
    first_ipv6 = ":" in addresses[0]
    first = [address for address in addresses if (":" in address) == first_ipv6]
    other = [address for address in addresses if (":" in address) != first_ipv6]
    for pair in zip_longest(first, other):
        yield from (address for address in pair if address is not None)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpcore.ConnectTimeout("Package index connection timed out.")
    return remaining


def _discard_stream(stream: httpcore.NetworkStream) -> None:
    """Keep the original connection failure even if the socket is already broken."""
    with suppress(Exception):
        stream.close()


@dataclass
class _PendingTLS(httpcore.NetworkStream):
    """A connected socket awaiting the TLS handshake within its TCP deadline."""

    stream: httpcore.NetworkStream
    deadline: float

    def close(self) -> None:
        self.stream.close()

    def start_tls(
        self, ssl_context: ssl.SSLContext, server_hostname: str | None = None, timeout: float | None = None
    ) -> httpcore.NetworkStream:
        try:
            secured = self.stream.start_tls(ssl_context, server_hostname, timeout=_remaining(self.deadline))
        except BaseException:
            _discard_stream(self.stream)
            raise
        if time.monotonic() > self.deadline:
            _discard_stream(secured)
            raise httpcore.ConnectTimeout("Package index TLS handshake timed out.")
        return secured


@dataclass
class _ConnectBackend(httpcore.SyncBackend):
    deadline: float | None
    tls: bool

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        if self.deadline is not None:
            timeout = _remaining(self.deadline)
        stream = super().connect_tcp(host, port, timeout, local_address, socket_options)
        if self.deadline is None:
            return stream
        if time.monotonic() >= self.deadline:
            _discard_stream(stream)
            raise httpcore.ConnectTimeout("Package index TCP connection timed out.")
        return _PendingTLS(stream, self.deadline) if self.tls else stream


class _DirectIndexTransport(httpx.BaseTransport):
    """Connect to a checked IP while retaining HTTP Host, TLS identity and cookie scope."""

    def __init__(self) -> None:
        self._private_index = False
        self._ssl_context = httpx.create_ssl_context()

    def _send(self, request: httpx.Request, deadline: float | None) -> httpx.Response:
        url = request.url
        backend = _ConnectBackend(deadline, url.scheme == "https")
        # Scope each connection to its validated destination. Different TLS origins
        # can share an IP address, so a pool keyed by IP must never span hops.
        try:
            with httpcore.ConnectionPool(ssl_context=self._ssl_context, network_backend=backend) as pool:
                with pool.stream(
                    "GET",
                    httpcore.URL(scheme=url.raw_scheme, host=url.raw_host, port=url.port, target=url.raw_path),
                    headers=request.headers.raw,
                    extensions=request.extensions,
                ) as raw:
                    body = raw.read() if 200 <= raw.status < 300 else b""
                    return httpx.Response(raw.status, headers=raw.headers, stream=httpx.ByteStream(body))
        except httpcore.ConnectTimeout as exc:
            raise httpx.ConnectTimeout(str(exc), request=request) from exc
        except httpcore.ConnectError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        except httpcore.TimeoutException as exc:
            raise httpx.TimeoutException(str(exc), request=request) from exc
        except httpcore.RemoteProtocolError as exc:
            raise httpx.RemoteProtocolError(str(exc), request=request) from exc
        except (httpcore.NetworkError, httpcore.ProtocolError) as exc:
            raise httpx.TransportError(str(exc), request=request) from exc

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        host = url.raw_host.decode("ascii")
        port = _origin(url)[2]
        try:
            records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise httpx.ConnectError("Cannot resolve the package index host.") from exc
        addresses = list(dict.fromkeys(record[4][0] for record in records))
        if not addresses:
            raise httpx.ConnectError("Cannot resolve the package index host.")
        if request.extensions["initial_index_request"]:
            self._private_index = all(_local_host(address) for address in addresses)
        allow_private = self._private_index and request.extensions["index_origin"]
        if not allow_private and any(_local_host(address) for address in addresses):
            raise ValueError("Unsafe package index redirect destination.")
        timeouts = request.extensions["timeout"]
        budget = timeouts["connect"]
        dual_stack = len({":" in address for address in addresses}) == 2
        started = time.monotonic()
        deadline = started + budget if budget is not None else None
        for attempt, address in enumerate(_interleave_addresses(addresses), 1):
            # Give the alternate family a chance even if the first one stalls.
            candidate = started + budget / 2 if dual_stack and attempt == 1 and budget is not None else deadline
            connect = candidate - time.monotonic() if candidate is not None else None
            if connect is not None and connect <= 0:
                raise httpx.ConnectTimeout("Package index connection timed out.")
            pinned = httpx.Request(
                "GET",
                url.copy_with(host=address),
                headers=request.headers,
                extensions={**request.extensions, "sni_hostname": host, "timeout": {**timeouts, "connect": connect}},
            )
            try:
                return self._send(pinned, candidate)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if attempt == len(addresses) or (deadline is not None and time.monotonic() >= deadline):
                    raise


def _matches_bypass_rule(url: httpx.URL, rule: str) -> bool:
    if rule == "*":
        return True
    scheme, _, port = _origin(url)
    host = url.raw_host.decode("ascii").rstrip(".")
    # Bracket bare IPv6 literals before parsing an optional port or CIDR prefix.
    authority, _, prefix = rule.partition("/")
    if "://" not in rule and authority.count(":") > 1 and not authority.startswith("["):
        rule = f"[{authority}]" + (f"/{prefix}" if prefix else "")
    parts = urlsplit(rule if "://" in rule else "//" + rule)
    if (parts.scheme and parts.scheme != scheme) or (parts.port is not None and parts.port != port):
        return False
    name = (parts.hostname or "").rstrip(".")
    if not name:
        return False
    if parts.path not in ("", "/"):
        return ipaddress.ip_address(host) in ipaddress.ip_network(name + parts.path, strict=False)
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        pass
    else:
        return ipaddress.ip_address(host) == address

    subdomains_only = name.startswith((".", "*."))
    # Compare the exact IDNA spelling HTTPX will use on the wire.
    name = httpx.URL(host=name.removeprefix("*.").removeprefix(".")).raw_host.decode("ascii")
    if subdomains_only:
        return host.endswith("." + name)
    return host == name or (not parts.scheme and host.endswith("." + name))


def _proxy_bypass(url: httpx.URL, rules: str) -> bool:
    """Match NO_PROXY against the URL itself without resolving a proxied hostname."""
    for entry in rules.lower().split(","):
        try:
            if entry.strip() and _matches_bypass_rule(url, entry.strip()):
                return True
        except (ValueError, httpx.InvalidURL):
            continue
    return False


def _proxy_transport(proxy: str) -> httpx.HTTPTransport:
    try:
        _validate_endpoint(proxy, ("http", "https", "socks5", "socks5h"))
        return httpx.HTTPTransport(proxy=proxy)
    except (ValueError, httpx.InvalidURL, ImportError):
        raise ValueError("Invalid proxy. Check HTTPS_PROXY, HTTP_PROXY or ALL_PROXY and the proxy port.") from None


class _IndexTransport(httpx.BaseTransport):
    """Route each hop before opening a transport for its destination."""

    def __init__(self) -> None:
        self.settings = getproxies_environment()
        self.system = None if self.settings else SystemProxyRoutes.from_system()
        self.transports: dict[str | None, httpx.BaseTransport] = {}

    def _route(self, url: httpx.URL) -> str | None:
        if self.system:
            return self.system.proxy_for(url)
        proxy = self.settings.get(url.scheme) or self.settings.get("all")
        if not proxy or _proxy_bypass(url, self.settings.get("no", "")):
            return None
        return proxy if "://" in proxy else "http://" + proxy

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        proxy = self._route(url)
        if proxy not in self.transports:
            self.transports[proxy] = _proxy_transport(proxy) if proxy else _DirectIndexTransport()
        if proxy and url.scheme == "https" and ":" in url.host and urlsplit(proxy).scheme in ("http", "https"):
            if Version(httpcore.__version__) <= Version("1.0.9"):
                raise ValueError("Use a mirror hostname instead of an IPv6 literal for HTTPS through this proxy.")
        return self.transports[proxy].handle_request(request)

    def close(self) -> None:
        for transport in self.transports.values():
            transport.close()


def _index_client(timeout: httpx.Timeout) -> httpx.Client:
    return httpx.Client(transport=_IndexTransport(), follow_redirects=False, timeout=timeout)


def _request_index(url: str, timeout: httpx.Timeout) -> httpx.Response:
    index = current = httpx.URL(url)
    try:
        client = _index_client(timeout)
    except ValueError as exc:
        # HTTPX configuration errors can contain the entire proxy URL.
        raise ValueError("Check the package index URL and HTTPS_PROXY settings.") from exc
    # Even Domain cookies belong exclusively to the origin which issued them.
    jars: dict[tuple[str, str, int], httpx.Cookies] = {}
    with client:
        client.event_hooks["response"].append(_validate_redirect)
        for hop in range(_MAX_INDEX_REDIRECTS + 1):
            origin = _origin(current)
            client.cookies = jars.get(origin, httpx.Cookies())
            # Keep credentials out of the cookie jar's host identity.
            with client.stream(
                "GET",
                current.copy_with(userinfo=b""),
                auth=(current.username, current.password) if current.userinfo else None,
                headers={"Accept": SIMPLE_API_ACCEPT},
                extensions={"initial_index_request": hop == 0, "index_origin": _origin(current) == _origin(index)},
            ) as response:
                if not response.has_redirect_location:
                    response.raise_for_status()
                    response.read()
                    return response
                jars[origin] = client.cookies
                if hop == _MAX_INDEX_REDIRECTS:
                    break
                current = _redirect_target(current, response.headers["location"], index=index)
    raise ValueError("Too many package index redirects.")


def fetch_releases(
    package: str,
    *,
    timeout: httpx.Timeout = EXPLICIT_TIMEOUT,
    installer: Literal["uv", "pipx"] | None = None,
    retries: int | None = None,
) -> tuple[ReleaseCache, set[Version]]:
    package = canonicalize_name(package)
    path = _cache_path(package)
    # Do not contact a different index if the selected configuration exceeded parser limits.
    index = urlsplit(resolve_package_index_url(installer, strict=True))
    url = index._replace(path=f"{index.path.rstrip('/')}/{package}/", fragment="").geturl()
    remaining = int(timeout == EXPLICIT_TIMEOUT) if retries is None else retries
    while True:
        try:
            response = _request_index(url, timeout)
            break
        except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError):
            if remaining <= 0:
                raise
            remaining -= 1
            time.sleep(1.0)
    versions = resolve_simple_releases(
        package, content_type=response.headers.get("content-type", ""), body=response.content
    )
    if not versions:
        raise ValueError(f"No installable releases found for {package}.")
    stable = max((v for v in versions if not v.is_prerelease), default=None)
    cache = ReleaseCache(
        package, datetime.now(timezone.utc).isoformat(), str(stable) if stable else None, str(max(versions))
    )
    try:
        atomic_write(path, json.dumps(asdict(cache)).encode())
    except OSError:
        pass  # A read-only cache must not prevent an explicit update.
    return cache, versions


def evaluate_update_availability(package: str, current_version: str, cache: ReleaseCache | None) -> UpdateAvailability:
    try:
        current = Version(current_version)
    except ValueError:
        current = None
    stable = cache.latest_stable if cache else None
    newest = cache.latest_prerelease if cache else None
    target = newest if current and current.is_prerelease else stable
    return UpdateAvailability(
        package,
        current_version,
        target,
        stable,
        newest,
        "prerelease" if target and Version(target).is_prerelease else "stable",
        bool(current and current_version != UNINSTALLED_VERSION and target and Version(target) > current),
        cache.checked_at if cache else None,
        RELEASE_NOTES_URL_TEMPLATE.format(version=target) if target else None,
    )


def docker_update_command(version: str | None = None) -> str:
    tag = str(Version(version)) if version is not None else "<VERSION>"
    return f"git fetch origin --tags && git checkout apive-v{tag} && docker compose up -d"


def recommended_update_command(env: InstallEnvironment, avail: UpdateAvailability) -> str | None:
    if not avail.update_available or not avail.latest_version:
        return None
    if env.kind in ("uv_tool", "pipx"):
        return "apive update --pre" if avail.channel == "prerelease" else "apive update"
    if env.kind == "docker":
        return docker_update_command(avail.latest_version)
    return None


def _reserve_attempt(package: str) -> str | None:
    stamp = _cache_path(package).with_name(f".update-check-{package}.attempt")
    try:
        age = time.time() - stamp.stat().st_mtime
        if 0 <= age < UPDATE_CHECK_RETRY_BACKOFF_SECONDS:
            return None
    except FileNotFoundError:
        pass
    ticket = str(time.time_ns())
    atomic_write(stamp, ticket.encode())
    return ticket


def refresh_if_stale(package: str, *, reserved: bool = False) -> int:
    """Return the delay until the server should check again."""
    if update_check_disabled():
        return UPDATE_CHECK_TTL_SECONDS
    try:
        cache = read_cache(package)
        if cache and cache.fresh():
            return max(
                1, int(datetime.fromisoformat(cache.checked_at).timestamp() + UPDATE_CHECK_TTL_SECONDS - time.time())
            )
        if not reserved and not _reserve_attempt(package):
            return UPDATE_CHECK_RETRY_BACKOFF_SECONDS
        fetch_releases(package, timeout=PASSIVE_TIMEOUT)
    except (OSError, httpx.HTTPError, httpx.InvalidURL, ValueError):
        return UPDATE_CHECK_RETRY_BACKOFF_SECONDS
    return UPDATE_CHECK_TTL_SECONDS


def spawn_refresh(package: str) -> None:
    if update_check_disabled():
        return
    try:
        if not _reserve_attempt(package):
            return
        options = (
            {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
            if sys.platform == "win32"
            else {"start_new_session": True}
        )
        subprocess.Popen(
            [sys.executable, "-I", "-m", "apive.update_check", "--refresh", "--package", package],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "_APIVE_REFRESH_RESERVED": "1"},
            **options,
        )
    except OSError:
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", required=True)
    parser.add_argument("--package", choices=_PACKAGES, required=True)
    refresh_if_stale(parser.parse_args().package, reserved=os.getenv("_APIVE_REFRESH_RESERVED") == "1")
