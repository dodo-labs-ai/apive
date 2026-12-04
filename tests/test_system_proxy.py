"""Outbound requests follow the operating system's proxy exceptions, by host name and by resolved address."""

from __future__ import annotations

import asyncio
import ipaddress
import threading

import httpx
import pytest

from memforge import system_proxy
from memforge.genes.toolkit.http import ConnectorHttpClient
from memforge.llm.transport import NoRedirectAsyncClient
from memforge.system_proxy import SystemProxyRoutes, system_proxy_sync_transport, system_proxy_transport

PROXY = "http://127.0.0.1:7890"
_EXCEPTED_NETWORK = ipaddress.ip_network("10.0.0.0/8")


def _bypass(host: str) -> bool:
    """A platform exception list of ``*.local`` and ``10.0.0.0/8``, matched as the standard library does."""
    if host.endswith(".local"):
        return True
    try:
        return ipaddress.ip_address(host) in _EXCEPTED_NETWORK
    except ValueError:
        return False


def _routes(addresses: dict[str, list[str]], resolved: list[str] | None = None, **proxies: str) -> SystemProxyRoutes:
    def resolve(host: str) -> list[str]:
        if resolved is not None:
            resolved.append(host)
        if host not in addresses:
            raise OSError("not found")
        return addresses[host]

    return SystemProxyRoutes(proxies or {"http": PROXY, "https": PROXY}, bypass=_bypass, resolve=resolve)


def test_a_host_that_resolves_into_an_excepted_range_goes_directly() -> None:
    routes = _routes({"git.corp.example": ["10.20.30.40"]})

    assert routes.proxy_for(httpx.URL("https://git.corp.example/api/v3")) is None


def test_a_host_the_exceptions_name_goes_directly_without_resolving() -> None:
    resolved: list[str] = []
    routes = _routes({}, resolved)

    assert routes.proxy_for(httpx.URL("https://printer.local/status")) is None
    assert resolved == []


def test_a_public_host_keeps_the_proxy() -> None:
    routes = _routes({"api.github.com": ["20.27.177.116"]})

    assert routes.proxy_for(httpx.URL("https://api.github.com/repos")) == PROXY


def test_a_host_with_any_address_outside_the_exceptions_keeps_the_proxy() -> None:
    routes = _routes({"mixed.example": ["10.1.1.1", "203.0.113.9"]})

    assert routes.proxy_for(httpx.URL("https://mixed.example/")) == PROXY


def test_a_host_that_does_not_resolve_keeps_the_proxy() -> None:
    routes = _routes({})

    assert routes.proxy_for(httpx.URL("https://unknown.example/")) == PROXY


def test_a_host_that_failed_to_resolve_keeps_the_proxy_until_it_is_resolved_again() -> None:
    now = [0.0]
    addresses: dict[str, list[str]] = {}
    resolved: list[str] = []

    def resolve(host: str) -> list[str]:
        resolved.append(host)
        if host not in addresses:
            raise OSError("not found")
        return addresses[host]

    routes = SystemProxyRoutes({"https": PROXY}, bypass=_bypass, resolve=resolve, clock=lambda: now[0])
    url = httpx.URL("https://git.corp.example/")

    assert routes.proxy_for(url) == PROXY
    addresses["git.corp.example"] = ["10.20.30.40"]
    now[0] = system_proxy.RETRY_RESOLVE_AFTER_SECONDS - 1
    assert routes.proxy_for(url) == PROXY
    assert resolved == ["git.corp.example"]

    now[0] = system_proxy.RETRY_RESOLVE_AFTER_SECONDS
    assert routes.proxy_for(url) is None
    assert resolved == ["git.corp.example", "git.corp.example"]


def _bypass_simple_names(host: str) -> bool:
    """The platform rule with simple host names excepted: any host without a dot, which includes an IPv6 address."""
    return "." not in host or _bypass(host)


@pytest.mark.parametrize("addresses", [["2001:db8::1"], ["10.1.1.1", "2001:db8::1"]])
def test_an_ipv6_address_never_counts_as_excepted(addresses: list[str]) -> None:
    routes = SystemProxyRoutes({"https": PROXY}, bypass=_bypass_simple_names, resolve=lambda host: addresses)

    assert routes.proxy_for(httpx.URL("https://dual.corp.example/")) == PROXY


def test_an_international_host_is_resolved_in_the_form_the_connection_uses() -> None:
    resolved: list[str] = []
    routes = _routes({"xn--bcher-kva.example": ["10.1.2.3"]}, resolved)

    assert routes.proxy_for(httpx.URL("https://bücher.example/")) is None
    assert resolved == ["xn--bcher-kva.example"]


def test_an_address_outside_the_exceptions_keeps_the_proxy_without_resolving() -> None:
    resolved: list[str] = []
    routes = _routes({}, resolved)

    assert routes.proxy_for(httpx.URL("https://203.0.113.9/")) == PROXY
    assert resolved == []


def test_a_scheme_without_a_proxy_goes_directly_and_all_covers_every_scheme() -> None:
    https_only = _routes({}, https=PROXY)
    assert https_only.proxy_for(httpx.URL("http://plain.example/")) is None

    every_scheme = _routes({}, all="127.0.0.1:1080")
    assert every_scheme.proxy_for(httpx.URL("http://plain.example/")) == "http://127.0.0.1:1080"


def test_each_host_is_resolved_once() -> None:
    resolved: list[str] = []
    routes = _routes({"git.corp.example": ["10.20.30.40"]}, resolved)

    for _ in range(3):
        routes.proxy_for(httpx.URL("https://git.corp.example/"))

    assert resolved == ["git.corp.example"]


def test_proxy_environment_variables_keep_httpx_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system_proxy.urllib.request, "getproxies", lambda: {"https": PROXY})
    for env in ({"HTTPS_PROXY": PROXY}, {"NO_PROXY": "localhost"}):
        monkeypatch.setattr(system_proxy.urllib.request, "getproxies_environment", lambda env=env: env)
        assert SystemProxyRoutes.from_system() is None
        assert system_proxy_transport() is None
        assert system_proxy_sync_transport() is None


def test_no_proxy_configured_keeps_httpx_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system_proxy.urllib.request, "getproxies_environment", lambda: {})
    monkeypatch.setattr(system_proxy.urllib.request, "getproxies", lambda: {})

    assert system_proxy_transport() is None


def test_the_operating_system_proxy_gives_a_routing_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(system_proxy.urllib.request, "getproxies_environment", lambda: {})
    monkeypatch.setattr(system_proxy.urllib.request, "getproxies", lambda: {"https": PROXY, "socks": PROXY})

    routes = SystemProxyRoutes.from_system()

    assert routes is not None
    assert routes.proxy_urls == frozenset({PROXY})
    assert system_proxy_transport() is not None


async def _until_resolved_direct(routes: SystemProxyRoutes, host: str) -> None:
    while not routes.known_direct(host):
        await asyncio.sleep(0.01)


def _recording_transport(routes: SystemProxyRoutes) -> tuple[httpx.AsyncBaseTransport, list[str]]:
    seen: list[str] = []
    transport = system_proxy._SystemProxyAsyncTransport(routes, verify=True)
    transport._direct = httpx.MockTransport(lambda request: _answer(seen, "direct", request))
    transport._proxied = {
        url: httpx.MockTransport(lambda request, url=url: _answer(seen, url, request)) for url in routes.proxy_urls
    }
    return transport, seen


def _answer(seen: list[str], route: str, request: httpx.Request) -> httpx.Response:
    seen.append(f"{request.url.host} {route}")
    return httpx.Response(200)


async def test_the_async_transport_sends_each_request_by_its_route() -> None:
    routes = _routes({"git.corp.example": ["10.20.30.40"], "api.github.com": ["20.27.177.116"]})
    transport, seen = _recording_transport(routes)

    async with httpx.AsyncClient(transport=transport) as client:
        await client.get("https://git.corp.example/api/v3")
        await client.get("https://api.github.com/repos")

    assert seen == ["git.corp.example direct", f"api.github.com {PROXY}"]


async def test_a_host_that_resolves_too_slowly_goes_through_the_proxy_until_it_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(system_proxy, "RESOLVE_TIMEOUT_SECONDS", 0.05)
    release = threading.Event()

    def slow_resolve(host: str) -> list[str]:
        release.wait(5)
        return ["10.20.30.40"]

    routes = SystemProxyRoutes({"https": PROXY}, bypass=_bypass, resolve=slow_resolve)
    transport, seen = _recording_transport(routes)

    async with httpx.AsyncClient(transport=transport) as client:
        await client.get("https://git.corp.example/")
        release.set()
        await asyncio.wait_for(_until_resolved_direct(routes, "git.corp.example"), 2)
        await client.get("https://git.corp.example/")

    assert seen == [f"git.corp.example {PROXY}", "git.corp.example direct"]


async def test_requests_during_a_hanging_lookup_go_through_the_proxy_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(system_proxy, "RESOLVE_TIMEOUT_SECONDS", 0.05)
    release = threading.Event()
    resolved: list[str] = []

    def hanging_resolve(host: str) -> list[str]:
        resolved.append(host)
        release.wait(5)
        return ["10.20.30.40"]

    routes = SystemProxyRoutes({"https": PROXY}, bypass=_bypass, resolve=hanging_resolve)
    transport, seen = _recording_transport(routes)

    async with httpx.AsyncClient(transport=transport) as client:
        await client.get("https://git.corp.example/")
        started = asyncio.get_running_loop().time()
        await client.get("https://git.corp.example/")
        second_wait = asyncio.get_running_loop().time() - started
        release.set()
        await asyncio.wait_for(_until_resolved_direct(routes, "git.corp.example"), 2)
        await client.get("https://git.corp.example/")

    assert second_wait < system_proxy.RESOLVE_TIMEOUT_SECONDS
    assert resolved == ["git.corp.example"]
    assert seen == [f"git.corp.example {PROXY}", f"git.corp.example {PROXY}", "git.corp.example direct"]


async def test_concurrent_requests_to_a_new_host_share_one_lookup() -> None:
    release = threading.Event()
    resolved: list[str] = []

    def resolve(host: str) -> list[str]:
        resolved.append(host)
        release.wait(5)
        return ["10.20.30.40"]

    routes = SystemProxyRoutes({"https": PROXY}, bypass=_bypass, resolve=resolve)
    transport, seen = _recording_transport(routes)

    async with httpx.AsyncClient(transport=transport) as client:
        requests = [asyncio.create_task(client.get("https://git.corp.example/")) for _ in range(5)]
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(*requests)

    assert resolved == ["git.corp.example"]
    assert seen == ["git.corp.example direct"] * 5


async def test_closing_the_transport_closes_every_route() -> None:
    routes = _routes({})
    transport = system_proxy._SystemProxyAsyncTransport(routes, verify=True)
    closed: list[str] = []

    class Spy(httpx.AsyncBaseTransport):
        def __init__(self, name: str) -> None:
            self.name = name

        async def aclose(self) -> None:
            closed.append(self.name)

    transport._direct = Spy("direct")
    transport._proxied = {PROXY: Spy(PROXY)}
    await transport.aclose()

    assert closed == ["direct", PROXY]


def test_the_sync_transport_sends_each_request_by_its_route() -> None:
    routes = _routes({"git.corp.example": ["10.20.30.40"]})
    seen: list[str] = []
    transport = system_proxy._SystemProxySyncTransport(routes, verify=True)
    transport._direct = httpx.MockTransport(lambda request: _answer(seen, "direct", request))
    transport._proxied = {PROXY: httpx.MockTransport(lambda request: _answer(seen, PROXY, request))}

    with httpx.Client(transport=transport) as client:
        client.get("https://git.corp.example/")
        client.get("https://example.org/")

    assert seen == ["git.corp.example direct", f"example.org {PROXY}"]


async def test_a_connector_client_routes_through_the_system_proxy_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    asked: list[object] = []

    def transport(*, verify: object = True) -> httpx.AsyncBaseTransport:
        asked.append(verify)
        return httpx.MockTransport(lambda request: _answer(seen, "system", request))

    monkeypatch.setattr("memforge.genes.toolkit.http.system_proxy_transport", transport)
    client = ConnectorHttpClient(
        product_name="Wiki", base_url="https://wiki.corp.example", timeout=5.0, follow_redirects=False, verify=False
    )
    try:
        await client.get("/api/pages/1")
    finally:
        await client.aclose()

    assert asked == [False]
    assert seen == ["wiki.corp.example system"]


async def test_the_model_client_pool_routes_through_the_system_proxy_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(
        "memforge.llm.transport.system_proxy_transport",
        lambda: httpx.MockTransport(lambda request: _answer(seen, "system", request)),
    )
    client = NoRedirectAsyncClient()
    try:
        await client.get("https://models.corp.example/v1/models")
    finally:
        await client.aclose()

    assert seen == ["models.corp.example system"]
