"""Outbound HTTP routing that follows the operating system's proxy settings.

macOS and Windows keep one proxy configuration for the whole computer: the
proxy server for each scheme, and a list of exceptions that are reached
directly. An exception is a host pattern (``*.local``, ``*.example.com``) or an
address range (``10.0.0.0/8`` on macOS, ``10.*`` on Windows).

httpx reads only the proxy servers from that configuration and sends every
request to them. The standard library matches an address range only against a
host written as an address, so a host on a private network that is reached by
name, such as a company server that the computer's VPN resolves to ``10.x``,
does not match its range.

:func:`system_proxy_transport` and :func:`system_proxy_sync_transport` return an
httpx transport that sends a request directly when the operating system's
exceptions cover its host, and through the configured proxy otherwise:

- A host the exceptions match by name or by address is reached directly, as
  :func:`urllib.request.proxy_bypass` decides for the platform.
- A host reached by name is also reached directly when the operating system
  resolves it, as the connection would, and every address it resolves to is an
  IPv4 address that falls in the exceptions. A resolved IPv6 address never
  counts as excepted, because the platform rules treat any host without a dot as a
  simple host name.
- Every other host keeps the proxy configured for its scheme, and a scheme
  without one is reached directly, as httpx does.

A host that does not resolve keeps the proxy, and so does a host whose lookup
outlasts :data:`RESOLVE_TIMEOUT_SECONDS` in the async transport. Either way its
requests go through the proxy without waiting for a lookup until
:data:`RETRY_RESOLVE_AFTER_SECONDS` have passed, so a lookup that hangs delays
only the first of them. The async transport runs one lookup at a time for each
host, and a lookup that answers late still decides the host's later requests.

Proxy environment variables take precedence over the operating system, as in
the standard library and httpx. When the environment sets any of them,
including only ``NO_PROXY``, or when the operating system configures no proxy,
both functions return ``None`` and httpx keeps its own handling.

Each transport reads the settings once when it is created, and keeps each
resolved host's route for its lifetime.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping

import httpx

RESOLVE_TIMEOUT_SECONDS = 2.0
"""How long an async request waits for its host to resolve before it goes through the proxy."""

RETRY_RESOLVE_AFTER_SECONDS = 30.0
"""How long a host that did not resolve keeps the proxy before it is resolved again."""

_PROXY_SCHEMES = ("http", "https", "all")

Resolve = Callable[[str], list[str]]
"""Return the addresses the operating system resolves a host name to."""


def _resolve(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _is_ipv4(address: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(address), ipaddress.IPv4Address)
    except ValueError:
        return False


def _host(url: httpx.URL) -> str:
    """The host as the connection uses it: ASCII, with an international name in its punycode form."""
    return url.raw_host.decode("ascii")


class SystemProxyRoutes:
    """Decide, for each host, whether a request goes directly or through the operating system's proxy.

    ``proxies`` maps ``http``, ``https`` and ``all`` to a proxy URL, as
    :func:`urllib.request.getproxies` reports them. ``bypass`` is the
    platform's exception check, :func:`urllib.request.proxy_bypass` by default,
    ``resolve`` returns the addresses of a host name, and ``clock`` reads
    monotonic time. All three exist for tests.
    """

    def __init__(
        self,
        proxies: Mapping[str, str],
        *,
        bypass: Callable[[str], bool] = urllib.request.proxy_bypass,
        resolve: Resolve = _resolve,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._proxies = {
            scheme: url if "://" in url else f"http://{url}"
            for scheme, url in proxies.items()
            if scheme in _PROXY_SCHEMES and url
        }
        self._bypass = bypass
        self._resolve = resolve
        self._clock = clock
        self._direct_hosts: dict[str, bool] = {}
        self._unresolved_until: dict[str, float] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_system(cls) -> SystemProxyRoutes | None:
        """The operating system's proxy routes, or ``None`` when the environment or nothing configures the proxy."""
        if urllib.request.getproxies_environment():
            return None
        routes = cls(urllib.request.getproxies())
        return routes if routes.proxy_urls else None

    @property
    def proxy_urls(self) -> frozenset[str]:
        """Every proxy URL a request may be sent through."""
        return frozenset(self._proxies.values())

    def scheme_proxy(self, url: httpx.URL) -> str | None:
        """The proxy configured for ``url``'s scheme, before the exceptions are checked."""
        return self._proxies.get(url.scheme) or self._proxies.get("all")

    def proxy_for(self, url: httpx.URL) -> str | None:
        """The proxy URL a request to ``url`` goes through, or ``None`` when it goes directly."""
        proxy = self.scheme_proxy(url)
        if proxy is None or self.is_direct(_host(url)):
            return None
        return proxy

    def known_direct(self, host: str) -> bool | None:
        """The route ``host`` takes without a lookup, or ``None`` when it must be resolved first.

        A resolved host keeps its route; a host that did not resolve keeps the
        proxy until :data:`RETRY_RESOLVE_AFTER_SECONDS` have passed.
        """
        with self._lock:
            known = self._direct_hosts.get(host)
            if known is not None:
                return known
            until = self._unresolved_until.get(host)
            if until is not None and self._clock() < until:
                return False
            return None

    def is_direct(self, host: str) -> bool:
        """Whether the operating system's exceptions cover ``host``, by name or by every address it resolves to."""
        known = self.known_direct(host)
        if known is not None:
            return known
        direct = self._covers(host)
        with self._lock:
            if direct is None:
                self._unresolved_until[host] = self._clock() + RETRY_RESOLVE_AFTER_SECONDS
                return False
            self._unresolved_until.pop(host, None)
            self._direct_hosts[host] = direct
        return direct

    def defer(self, host: str) -> None:
        """Send ``host``'s requests through the proxy without a lookup for :data:`RETRY_RESOLVE_AFTER_SECONDS`."""
        with self._lock:
            if host not in self._direct_hosts:
                self._unresolved_until[host] = self._clock() + RETRY_RESOLVE_AFTER_SECONDS

    def _covers(self, host: str) -> bool | None:
        if self._bypass(host):
            return True
        if _is_address(host):
            return False
        try:
            addresses = self._resolve(host)
        except (OSError, UnicodeError):
            return None
        if not addresses:
            return None
        return all(_is_ipv4(address) and self._bypass(address) for address in addresses)


class _SystemProxyAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(self, routes: SystemProxyRoutes, *, verify: ssl.SSLContext | bool) -> None:
        self._routes = routes
        self._direct = httpx.AsyncHTTPTransport(verify=verify)
        self._proxied = {url: httpx.AsyncHTTPTransport(verify=verify, proxy=url) for url in routes.proxy_urls}
        self._lookups: dict[str, asyncio.Future[bool]] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        proxy = self._routes.scheme_proxy(request.url)
        if proxy is not None and await self._is_direct(_host(request.url)):
            proxy = None
        transport = self._direct if proxy is None else self._proxied[proxy]
        return await transport.handle_async_request(request)

    async def _is_direct(self, host: str) -> bool:
        known = self._routes.known_direct(host)
        if known is not None:
            return known
        lookup = self._lookups.get(host)
        if lookup is None:
            lookup = asyncio.ensure_future(asyncio.to_thread(self._routes.is_direct, host))
            self._lookups[host] = lookup
            lookup.add_done_callback(lambda done: self._forget_lookup(host, done))
        try:
            return await asyncio.wait_for(asyncio.shield(lookup), RESOLVE_TIMEOUT_SECONDS)
        except TimeoutError:
            self._routes.defer(host)
            return False

    def _forget_lookup(self, host: str, lookup: asyncio.Future[bool]) -> None:
        if self._lookups.get(host) is lookup:
            del self._lookups[host]

    async def aclose(self) -> None:
        await self._direct.aclose()
        for transport in self._proxied.values():
            await transport.aclose()


class _SystemProxySyncTransport(httpx.BaseTransport):
    def __init__(self, routes: SystemProxyRoutes, *, verify: ssl.SSLContext | bool) -> None:
        self._routes = routes
        self._direct = httpx.HTTPTransport(verify=verify)
        self._proxied = {url: httpx.HTTPTransport(verify=verify, proxy=url) for url in routes.proxy_urls}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        proxy = self._routes.proxy_for(request.url)
        transport = self._direct if proxy is None else self._proxied[proxy]
        return transport.handle_request(request)

    def close(self) -> None:
        self._direct.close()
        for transport in self._proxied.values():
            transport.close()


def system_proxy_transport(*, verify: ssl.SSLContext | bool = True) -> httpx.AsyncBaseTransport | None:
    """An async transport that follows the operating system's proxy settings, or ``None`` when httpx's own handling applies.

    Pass the same ``verify`` as the client, because a client's ``verify``
    configures only the transport it builds itself::

        httpx.AsyncClient(verify=verify, transport=system_proxy_transport(verify=verify))
    """
    routes = SystemProxyRoutes.from_system()
    return None if routes is None else _SystemProxyAsyncTransport(routes, verify=verify)


def system_proxy_sync_transport(*, verify: ssl.SSLContext | bool = True) -> httpx.BaseTransport | None:
    """The synchronous counterpart of :func:`system_proxy_transport`."""
    routes = SystemProxyRoutes.from_system()
    return None if routes is None else _SystemProxySyncTransport(routes, verify=verify)
