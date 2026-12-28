"""Release selection, passive refresh and local cache isolation."""

import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import httpx
import pytest

from apive import update_check as checks
from apive.local_agent import package_index
from apive.local_agent.upgrade import InstallEnvironment
from apive.paths import resolve_paths
from apive.private_file import atomic_write


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    for key in (
        "APIVE_PYPI_INDEX_URL",
        "UV_DEFAULT_INDEX",
        "UV_INDEX_URL",
        "PIP_INDEX_URL",
        "APPDATA",
        "XDG_CONFIG_HOME",
        "UV_NO_CONFIG",
        "UV_CONFIG_FILE",
        "PIP_CONFIG_FILE",
    ):
        monkeypatch.delenv(key, raising=False)
    for key in list(os.environ):
        if key.lower() in {"no_proxy", "http_proxy", "https_proxy", "all_proxy"}:
            monkeypatch.delenv(key)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("APIVE_NO_UPDATE_CHECK", raising=False)
    return resolve_paths().cache_dir


def _mock_index(monkeypatch, handler):
    monkeypatch.setattr(package_index, "system_proxy_sync_transport", lambda: httpx.MockTransport(handler))


@pytest.fixture
def cache():
    return checks.ReleaseCache("apive", datetime.now(timezone.utc).isoformat(), "0.6.1", "0.7.0b2")


def test_release_selection_and_private_cache(monkeypatch, home):
    files = [
        {"filename": "apive-0.6.1.tar.gz", "yanked": True},
        {"filename": "apive-0.6.1-py3-none-any.whl"},
        {"filename": "apive-0.7.0b2.zip"},
        {"filename": "apive-0.7.0.tar.gz", "yanked": "broken"},
        {"filename": "apive-0.8.dev1.tar.gz"},
    ]

    def get(request):
        url = str(request.url)
        assert request.extensions["timeout"] == httpx.Timeout(20, connect=10).as_dict()
        assert url == "https://pypi.org/simple/apive/"
        assert request.headers["accept"] == package_index.SIMPLE_API_ACCEPT
        return httpx.Response(200, json={"files": files}, request=httpx.Request("GET", url))

    _mock_index(monkeypatch, get)
    cache, releases_seen = checks.fetch_releases("apive")
    assert {str(v) for v in releases_seen} == {"0.6.1", "0.7.0b2"}
    assert (cache.latest_stable, cache.latest_prerelease) == ("0.6.1", "0.7.0b2")
    assert checks.read_cache("apive") == cache
    assert checks.read_cache("apive-collector") is None
    assert (home / "update-check-apive.json").stat().st_mode & 0o777 == 0o600
    files.append({"filename": "apive-0.7.0.tar.gz"})
    newer, _ = checks.fetch_releases("apive")
    assert newer.latest_stable == newer.latest_prerelease == "0.7.0"


@pytest.mark.parametrize(
    "media", ["application/vnd.pypi.simple.v1+json; charset=utf-8", "application/json", "text/plain"]
)
def test_simple_json_distribution_names_and_file_selection(media):
    files = [
        {"filename": "Apive_Collector-1.0-1-py3-none-any.WHL"},
        {"filename": "apive-collector-2.0.tar.gz"},
        {"url": "../apive.collector-2.1%2Bbuild.ZIP#sha256=hash"},
        {"filename": "apive_collector-3.dev1-py3-none-any.whl"},
        {"filename": "apive_collector-3.whl"},
        {"filename": "apive_collector-4.tar.gz.asc"},
        {"filename": "apive_collector-5-py3-none-any.whl.metadata"},
        {"filename": "apive_collector-bad.tar.gz"},
        {"filename": "apive-6.tar.gz"},
        {"filename": "apive_collector-7.zip", "yanked": True},
        {"filename": "apive_collector-8.zip", "yanked": "withdrawn"},
        {"filename": "apive_collector-9.zip", "yanked": ""},
        {"url": "https://[invalid"},
        None,
    ]
    versions = checks.resolve_simple_releases(
        "apive-collector", content_type=media, body="  " + json.dumps({"files": files})
    )
    assert {str(v) for v in versions} == {"1.0", "2.0", "2.1+build"}


@pytest.mark.parametrize("body", ['{"files":{}}', "[]", "{}", "not json"])
def test_simple_json_requires_files(body):
    with pytest.raises(ValueError):
        checks.resolve_simple_releases("apive", content_type="application/json", body=body)


def test_html_index_and_presence_of_yanked_attribute():
    versions = checks.resolve_simple_releases(
        "apive",
        content_type="text/html",
        body=b"""
        <a href="download/1"> apive-1.0-py3-none-any.whl </a>
        <a href="../apive-1.1%2Blocal.tar.gz?token=private#hash"></a>
        <a data-yanked href="2">apive-2.zip</a>
        <a href="3" data-yanked="broken">apive-3.zip</a>
        <a href="4" data-yanked="">apive-4.zip</a>
        <a href="5">apive-5.dev0.zip</a>
        <a href="6">apive-collector-6.zip</a>
        <a href="7">apive-7.tar.gz.sig</a>
    """,
    )
    assert {str(v) for v in versions} == {"1.0", "1.1+local"}


def test_index_precedence_and_named_urls(tmp_path):
    env = dict(
        HOME=str(tmp_path),
        APIVE_PYPI_INDEX_URL=" https://shared/simple ",
        UV_DEFAULT_INDEX="primary=https://uv/simple",
        UV_INDEX_URL="legacy=http://legacy/simple",
        PIP_INDEX_URL="https://pip/simple",
    )
    resolve = checks.resolve_package_index_url
    for method in ("uv", "pipx", None):
        assert resolve(method, env) == "https://shared/simple"
    del env["APIVE_PYPI_INDEX_URL"]
    assert resolve("pipx", env) == "https://pip/simple"
    assert resolve("uv", env) == resolve(None, env) == "https://uv/simple"
    del env["UV_DEFAULT_INDEX"]
    assert resolve("uv", env) == "http://legacy/simple"
    env["UV_INDEX_URL"] = "https://a=b:p%20w@host/simple?next=https://other"
    assert resolve("uv", env) == env["UV_INDEX_URL"]
    del env["UV_INDEX_URL"]
    assert resolve(None, env) == "https://pip/simple"
    assert resolve("uv", env) == checks.DEFAULT_SIMPLE_INDEX_URL


@pytest.mark.parametrize(
    "path",
    [".config/uv/uv.toml", "Library/Application Support/uv/uv.toml", "app/uv/uv.toml", "xdg/uv/uv.toml", "custom.toml"],
)
def test_uv_config_paths(tmp_path, path):
    env = {"HOME": str(tmp_path), "PIP_INDEX_URL": "https://pip"}
    config = tmp_path / path
    if path.startswith("app/"):
        env["APPDATA"] = str(tmp_path / "app")
    if path.startswith("xdg/"):
        env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    if path == "custom.toml":
        env["UV_CONFIG_FILE"] = str(config)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('index-url = "https://legacy/simple"\n')
    assert checks.resolve_package_index_url("uv", env) == "https://legacy/simple"
    config.write_text(
        config.read_text()
        + """[[index]]
url="https://extra"
[[index]]
default=true
url="https://default/simple"
"""
    )
    assert checks.resolve_package_index_url(None, env) == "https://default/simple"
    assert checks.resolve_package_index_url("uv", env | {"UV_INDEX_URL": "https://env"}) == "https://env"
    config.write_text("not valid toml")
    assert checks.resolve_package_index_url("uv", env) == checks.DEFAULT_SIMPLE_INDEX_URL


@pytest.mark.parametrize(
    "path",
    [
        ".config/pip/pip.conf",
        "Library/Application Support/pip/pip.conf",
        ".pip/pip.conf",
        "app/pip/pip.ini",
        "custom.ini",
    ],
)
def test_pip_config_paths_and_percent_encoding(tmp_path, path):
    config = tmp_path / path
    env = {"HOME": str(tmp_path), "APPDATA": str(tmp_path / "app")}
    if path == "custom.ini":
        env["PIP_CONFIG_FILE"] = str(config)
    config.parent.mkdir(parents=True, exist_ok=True)
    url = "https://user:p%40ss@[::1]:123/simple?secret=token"
    config.write_text(f"[global]\nindex-url = {url}")
    assert checks.resolve_package_index_url("pipx", env) == url
    assert checks.redact_index_url(url) == "https://[::1]:123/simple"
    assert checks.resolve_package_index_url("pipx", env | {"PIP_INDEX_URL": "https://env"}) == "https://env"
    config.write_text("[global]\nindex-url = file:///bad")
    assert checks.resolve_package_index_url("pipx", env) == checks.DEFAULT_SIMPLE_INDEX_URL


@pytest.mark.parametrize(
    "url",
    [
        "ftp://private@host",
        "http:///private",
        "https://[private",
        "https://private:bad",
        "https://private:0",
        "https://private:",
    ],
)
def test_invalid_explicit_index_never_echoes_value(url):
    with pytest.raises(ValueError, match="APIVE_PYPI_INDEX_URL") as error:
        checks.resolve_package_index_url(env={"APIVE_PYPI_INDEX_URL": url})
    assert "private" not in str(error.value)


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError])
def test_explicit_retry_and_html_mirror(monkeypatch, error):
    monkeypatch.setenv("UV_DEFAULT_INDEX", "mirror=https://index.example/simple?key=value")
    attempts = []
    delays = []

    def get(request):
        url = str(request.url)
        attempts.append(url)
        if len(attempts) == 1:
            raise error("transient")
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            headers={"content-type": "application/vnd.pypi.simple.v1+html"},
            content=b'<a href="apive_collector-1-py3-none-any.whl"></a>',
        )

    _mock_index(monkeypatch, get)
    monkeypatch.setattr(checks.time, "sleep", delays.append)
    cache, _ = checks.fetch_releases("Apive_Collector", installer="uv")
    assert cache.latest_stable == "1" and delays == [1.0]
    assert attempts == ["https://index.example/simple/apive-collector/?key=value"] * 2


@pytest.mark.parametrize("status", [401, 403, 404, 429, 503])
def test_http_failure_skips_body_and_retry(monkeypatch, status):
    attempts = []

    class Unreadable(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("Error bodies must not be read")

    def get(request):
        attempts.append(request)
        return httpx.Response(status, stream=Unreadable())

    _mock_index(monkeypatch, get)
    with pytest.raises(httpx.HTTPStatusError) as error:
        checks.fetch_releases("apive")
    assert error.value.response.status_code == status and len(attempts) == 1


@pytest.mark.parametrize(
    "current, expected, available",
    [
        ("0.6.0", "0.6.1", True),
        ("0.6.1", "0.6.1", False),
        ("0.7.0b1", "0.7.0b2", True),
        ("0.7.0b2", "0.7.0b2", False),
        ("0.0.0", "0.6.1", False),
        ("broken", "0.6.1", False),
    ],
)
def test_channels_and_commands(cache, current, expected, available):
    status = checks.evaluate_update_availability("apive", current, cache)
    assert (status.latest_version, status.update_available) == (expected, available)
    assert status.channel == ("prerelease" if "b" in expected else "stable")
    for kind in ("uv_tool", "pipx", "docker", "editable_checkout", "uvx_cache", "unknown"):
        command = checks.recommended_update_command(InstallEnvironment(kind, "apive"), status)
        if not available or kind in ("editable_checkout", "uvx_cache", "unknown"):
            assert command is None
        elif kind == "docker":
            assert command == f"git fetch origin --tags && git checkout apive-v{expected} && docker compose up -d"
        else:
            assert command == ("apive update --pre" if "b" in expected else "apive update")
    promoted = checks.evaluate_update_availability("apive", "0.7.0b1", replace(cache, latest_prerelease="0.7.0"))
    assert promoted.update_available and promoted.channel == "stable"
    with pytest.raises(ValueError):
        checks.docker_update_command("0.7.0 && echo injected")


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {"schema_version": 2},
        {"checked_at": "bad"},
        {"latest_stable": []},
        {"latest_prerelease": "invalid"},
        {"package": "apive-collector"},
    ],
)
def test_corrupt_cache_ignored(home, cache, bad):
    atomic_write(home / "update-check-apive.json", b"{" if bad is None else json.dumps(asdict(cache) | bad).encode())
    assert checks.read_cache("apive") is None


def test_passive_ttl_and_offline_backoff(home, cache, monkeypatch):
    calls = []

    def offline(request):
        assert request.extensions["timeout"] == httpx.Timeout(5, connect=3).as_dict()
        calls.append(request.extensions["timeout"])
        raise httpx.ConnectError("offline")

    _mock_index(monkeypatch, offline)
    path = home / "update-check-apive.json"
    atomic_write(path, json.dumps(asdict(cache)).encode())
    checks.refresh_if_stale("apive")
    assert not calls
    stale = replace(cache, checked_at=(datetime.now(timezone.utc) - timedelta(hours=24)).isoformat())
    atomic_write(path, json.dumps(asdict(stale)).encode())
    for value in ("1", "TRUE", "yes", "On"):
        monkeypatch.setenv("APIVE_NO_UPDATE_CHECK", value)
        checks.refresh_if_stale("apive")
        checks.spawn_refresh("apive")
    stamp = home / ".update-check-apive.attempt"
    assert not calls and not stamp.exists()
    monkeypatch.delenv("APIVE_NO_UPDATE_CHECK")
    for _ in range(2):
        assert checks.refresh_if_stale("apive") == 3600
    assert calls == [checks.PASSIVE_TIMEOUT.as_dict()]
    assert stamp.exists() and checks.read_cache("apive") == stale
    os.utime(stamp, (0, 0))
    checks.refresh_if_stale("apive")
    assert calls == [checks.PASSIVE_TIMEOUT.as_dict()] * 2


def test_isolated_refresh_never_imports_a_package_from_cwd(tmp_path, home, cache):
    shadow = tmp_path / "apive"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("from pathlib import Path\nPath('executed').touch()\n")
    atomic_write(home / "update-check-apive.json", json.dumps(asdict(cache)).encode())
    result = subprocess.run(
        [sys.executable, "-I", "-m", "apive.update_check", "--refresh", "--package", "apive"],
        cwd=tmp_path,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0 and not result.stdout and not result.stderr
    assert not (tmp_path / "executed").exists()


@pytest.mark.parametrize("media", ["application/vnd.pypi.simple.v1+json", "text/html"])
def test_redirected_simple_index_with_httpx_transport(monkeypatch, media):
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", "https://user:password@mirror.example/simple/")
    urls = []

    def respond(request):
        urls.append(str(request.url))
        assert request.headers["accept"] == package_index.SIMPLE_API_ACCEPT
        if request.url.host == "mirror.example":
            assert "authorization" in request.headers
            return httpx.Response(302, headers={"Location": "https://cdn.example/files/"})
        assert "authorization" not in request.headers
        body = (
            '{"files":[{"filename":"apive-0.8.0.tar.gz"}]}'
            if media.endswith("json")
            else '<a href="apive-0.8.0.tar.gz">apive-0.8.0.tar.gz</a>'
        )
        return httpx.Response(200, headers={"Content-Type": media}, text=body)

    _mock_index(monkeypatch, respond)
    cache, _ = checks.fetch_releases("apive")
    assert len(urls) == 2 and urls[-1] == "https://cdn.example/files/"
    assert cache.latest_stable == "0.8.0"


def test_html_labels_use_decoded_distribution_links():
    versions = checks.resolve_simple_releases(
        "apive",
        content_type="text/html",
        body="""
        <a href="apive-0.8.0.tar.gz">Download</a>
        <a href="/dist/apive-0.8.1%2Btest-py3-none-any.whl#hash">apive-0.8.1%2Btest-py3-none-any.whl</a>
        <a href="apive-3.zip" data-yanked>Download</a>
        <a href="apive-4.zip.asc">Download</a>
        <a href="apive-5-py3-none-any.whl.metadata">Metadata</a>
        <a href="apive-6.tar.gz.asc">apive-6.tar.gz</a>
        <a href="apive-7-py3-none-any.whl.metadata">apive-7-py3-none-any.whl</a>""",
    )
    assert {str(v) for v in versions} == {"0.8.0", "0.8.1+test"}


@pytest.mark.parametrize("kind", ["html", "path"])
def test_invalid_discovery_input_is_safe_for_passive_refresh(monkeypatch, kind):
    def fail_feed(self, data):
        raise AssertionError("private parser detail")

    _mock_index(monkeypatch, lambda request: httpx.Response(200, text="<html></html>"))
    if kind == "html":
        monkeypatch.setattr(HTMLParser, "feed", fail_feed)
    else:
        monkeypatch.setenv("UV_CONFIG_FILE", "~unknownuserxxx/uv.toml")
    with pytest.raises(ValueError, match="HTML" if kind == "html" else "UV_CONFIG_FILE") as failure:
        checks.fetch_releases("apive")
    assert "private" not in str(failure.value) and "unknownuserxxx" not in str(failure.value)
    assert checks.refresh_if_stale("apive") == checks.UPDATE_CHECK_RETRY_BACKOFF_SECONDS


@pytest.mark.parametrize("body", ["", "<html>Sign in to continue</html>"])
def test_empty_or_unrecognized_html_has_no_installable_releases(monkeypatch, body):
    _mock_index(monkeypatch, lambda request: httpx.Response(200, text=body))
    with pytest.raises(ValueError, match="No installable releases"):
        checks.fetch_releases("apive")
    assert checks.refresh_if_stale("apive") == checks.UPDATE_CHECK_RETRY_BACKOFF_SECONDS


@pytest.mark.parametrize("flag", ["1", "true", "YES", "on"])
def test_uv_no_config_disables_only_files(flag, tmp_path):
    path = tmp_path / "uv.toml"
    path.write_text('index-url = "https://file.example/simple"')
    env = {"UV_CONFIG_FILE": str(path), "UV_NO_CONFIG": flag}
    assert checks.resolve_package_index_url("uv", env) == checks.DEFAULT_SIMPLE_INDEX_URL
    assert (
        checks.resolve_package_index_url("uv", env | {"UV_DEFAULT_INDEX": "https://uv.example"}) == "https://uv.example"
    )


def test_macos_pip_config_precedence_and_explicit_override(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    for root, host in [(".config", "xdg"), ("Library/Application Support", "mac")]:
        path = tmp_path / root / "pip/pip.conf"
        path.parent.mkdir(parents=True)
        path.write_text(f"[global]\nindex-url=https://{host}.example/simple")
    env = {"HOME": str(tmp_path)}
    assert checks.resolve_package_index_url("pipx", env) == "https://mac.example/simple"
    override = tmp_path / "override.ini"
    override.write_text("[global]\nindex-url=https://custom.example/simple")
    for path, expected in [
        ("", "https://mac.example/simple"),
        (str(tmp_path / "missing"), "https://mac.example/simple"),
        (str(override), "https://custom.example/simple"),
        (os.devnull, checks.DEFAULT_SIMPLE_INDEX_URL),
    ]:
        assert checks.resolve_package_index_url("pipx", env | {"PIP_CONFIG_FILE": path}) == expected


@pytest.mark.parametrize(
    "target",
    [
        "http://cdn.example/",
        "ftp://cdn.example/",
        "https:///bad",
        "https://cdn.example:-1/files",
        "https://cdn.example:0/files",
        "https://cdn.example:65536/files",
        "https://cdn.example:/files",
        "https://cdn.example:invalid/files",
        "//cdn.example:65536/files",
        "//:443/files",
        "https://[2606:4700:4700::1111]0/files",
        "https://127.0.0.1/",
        "https://127.1/",
        "https://localhost./",
        "https://169.254.169.254/",
        "https://10.1.2.3/",
        "https://100.64.0.1/",
        "https://224.0.0.1/",
        "https://172.16.0.5/",
        "https://192.168.1.1/",
        "https://0.0.0.0/",
        "https://[::]/",
        "https://[::1]/",
        "https://[::ffff:127.0.0.1]/",
        "https://[fe80::1]/",
        "https://[fc00::1]/",
    ],
)
def test_public_redirect_rejected_before_second_request(monkeypatch, target):
    requests = []

    def get(request):
        url = str(request.url)
        requests.append(url)
        return httpx.Response(302, headers={"Location": target + "?token=CANARY"}, request=httpx.Request("GET", url))

    _mock_index(monkeypatch, get)
    with pytest.raises(ValueError, match="redirect") as failure:
        checks.fetch_releases("apive")
    assert len(requests) == 1 and "CANARY" not in str(failure.value)


@pytest.mark.parametrize("host", ["mirror.example", "127.0.0.1"])
def test_index_redirect_origin_and_auth(monkeypatch, host):
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", f"https://user:pass@{host}/simple")
    destination = "cdn.example"

    def respond(request):
        if request.url.host == host:
            assert request.headers.get("authorization")
            location = (
                f"https://{host}/next" if request.url.path != "/next" else f"https://other:secret@{destination}/files"
            )
            return httpx.Response(307, headers={"Location": location})
        assert request.url.host == destination and not request.url.userinfo and "authorization" not in request.headers
        return httpx.Response(200, json={"files": [{"filename": "apive-1.zip"}]})

    _mock_index(monkeypatch, respond)
    assert checks.fetch_releases("apive")[0].latest_stable == "1"


def test_index_redirect_limit(monkeypatch):
    urls = []

    def get(request):
        url = str(request.url)
        urls.append(url)
        return httpx.Response(302, headers={"Location": "/loop"}, request=httpx.Request("GET", url))

    _mock_index(monkeypatch, get)
    with pytest.raises(ValueError, match="Too many"):
        checks.fetch_releases("apive")
    assert len(urls) == 6


@pytest.mark.parametrize("kind", ["json", "toml"])
def test_excessive_nesting_backs_off_safely(tmp_path, monkeypatch, kind):
    depth = 10_000 if kind == "json" else 2000
    nested = "[" * depth + "]" * depth

    def respond(request):
        assert kind == "json"
        return httpx.Response(200, headers={"Content-Type": "application/json"}, text=nested)

    _mock_index(monkeypatch, respond)
    if kind == "toml":
        path = tmp_path / "uv.toml"
        path.write_text("nested = " + nested)
        monkeypatch.setenv("UV_CONFIG_FILE", str(path))
        assert checks.resolve_package_index_url("uv") == checks.DEFAULT_SIMPLE_INDEX_URL
    with pytest.raises(ValueError, match="JSON|Simple Repository|nested too deeply"):
        checks.fetch_releases("apive")
    assert checks.refresh_if_stale("apive") == checks.UPDATE_CHECK_RETRY_BACKOFF_SECONDS


def test_passive_redirect_logs_exclude_signed_location(monkeypatch, capsys):
    import logging
    from apive import main

    def respond(request):
        transport = logging.getLogger("httpcore.http11")
        if request.url.path.endswith("/apive/"):
            location = "/affinity?signature=PRIVATE_CANARY"
            transport.debug("receive_response_headers.complete Location: %s", location)
            return httpx.Response(302, headers={"Location": location})
        assert request.url.params["signature"] == "PRIVATE_CANARY"
        transport.warning("test transport warning")
        return httpx.Response(200, json={"files": [{"filename": "apive-1.zip"}]})

    _mock_index(monkeypatch, respond)
    root = logging.getLogger()
    levels = {logging.getLogger(name): logging.getLogger(name).level for name in ("", "httpcore", "httpx")}
    handlers = root.handlers[:]
    try:
        logging.getLogger("httpcore").setLevel(logging.DEBUG)
        main.setup_logging(verbose=True)
        assert root.isEnabledFor(logging.DEBUG)
        assert checks.refresh_if_stale("apive") == checks.UPDATE_CHECK_TTL_SECONDS
    finally:
        root.handlers = handlers
        for logger, level in levels.items():
            logger.setLevel(level)
    logs = capsys.readouterr().err
    assert "test transport warning" in logs and "PRIVATE_CANARY" not in logs


@pytest.mark.parametrize("host", ["mirror.example", "127.0.0.1:9090"])
def test_same_origin_redirect_requires_session_cookie(host, monkeypatch):
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", f"https://{host}/simple")

    def respond(request):
        if request.url.path != "/session":
            return httpx.Response(302, headers={"Location": "/session", "Set-Cookie": "affinity=ok; Path=/; Secure"})
        assert request.headers["cookie"] == "affinity=ok"
        return httpx.Response(200, json={"files": [{"filename": "apive-1.zip"}]})

    _mock_index(monkeypatch, respond)
    assert checks.fetch_releases("apive")[0].latest_stable == "1"


@pytest.mark.parametrize("target", ["169.254.169.254", "127.0.0.1:9001", "10.0.0.1", "[::1]"])
def test_private_origin_cannot_redirect_to_another_private_origin(monkeypatch, target):
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", "https://127.0.0.1:9000/simple")

    def respond(request):
        assert request.url.port == 9000
        return httpx.Response(302, headers={"location": f"https://{target}/files"})

    _mock_index(monkeypatch, respond)
    with pytest.raises(ValueError, match="redirect"):
        checks.fetch_releases("apive")


def test_json_depth_limit_is_normalized(monkeypatch):
    def limited(text):
        raise RecursionError("private parser detail")

    monkeypatch.setattr(json, "loads", limited)
    with pytest.raises(ValueError, match="Invalid JSON") as error:
        checks.resolve_simple_releases("apive", content_type="application/json", body="[" * 2000 + "]" * 2000)
    assert "private" not in str(error.value)


@pytest.mark.parametrize("domain", ["", "; Domain=.example.com"])
def test_redirect_cookies_stay_on_exact_issuing_origin(monkeypatch, domain):
    origin = "https://mirror.example.com"
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", "https://alice:password@mirror.example.com/simple")
    destinations = [
        origin + "/session",
        "https://cdn.mirror.example.com/files",
        "https://other.example.net/files",
        "https://mirror.example.com:8443/files",
        origin + "/return",
    ]
    seen = []

    def respond(request):
        hop = len(seen)
        seen.append(str(request.url))
        if hop == 0:
            assert "authorization" in request.headers
            return httpx.Response(
                302,
                headers=[
                    ("Location", destinations[hop]),
                    ("Set-Cookie", f"affinity=original; Path=/; Secure{domain}"),
                    ("Set-Cookie", "scoped=path; Path=/session"),
                    ("Set-Cookie", "foreign=invalid; Domain=other.example.net"),
                ],
            )
        if hop == 1:
            assert request.headers["cookie"] == "scoped=path; affinity=original"
            assert "authorization" in request.headers
        else:
            assert "authorization" not in request.headers
            if hop == len(destinations):
                assert request.headers["cookie"] == "affinity=original"
                return httpx.Response(200, json={"files": [{"filename": "apive-1.zip"}]})
            assert "cookie" not in request.headers
        headers = {"Location": destinations[hop]}
        if hop != 1:
            headers["Set-Cookie"] = "away=foreign; Path=/"
        return httpx.Response(302, headers=headers)

    _mock_index(monkeypatch, respond)
    assert checks.fetch_releases("apive")[0].latest_stable == "1"
    assert seen[-1] == destinations[-1] and len(seen) == 6


def test_secure_cookie_is_not_sent_over_http(monkeypatch):
    monkeypatch.setenv("APIVE_PYPI_INDEX_URL", "http://mirror.example/simple")

    def respond(request):
        if request.url.path == "/session":
            assert "cookie" not in request.headers
            return httpx.Response(200, json={"files": [{"filename": "apive-1.zip"}]})
        return httpx.Response(302, headers={"Location": "/session", "Set-Cookie": "private=1; Secure; Path=/"})

    _mock_index(monkeypatch, respond)
    assert checks.fetch_releases("apive")[0].latest_stable == "1"
