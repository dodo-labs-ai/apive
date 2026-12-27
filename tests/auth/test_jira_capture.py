from __future__ import annotations

import pytest

from apive.auth.jira_auth import JiraAuthSessionMissingError


class FakeBrowserSession:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []
        self.stored = []

    def capture(self, **kwargs):
        self.calls.append(kwargs)
        return self.results.pop(0)

    def store(self, **kwargs):
        self.stored.append(kwargs)


async def test_capture_prefers_silent_profile_before_system_browser_cookie():
    from apive.auth import jira_capture
    from apive.auth.jira_browser_session import JiraBrowserCapture

    session = FakeBrowserSession([JiraBrowserCapture.captured("SESSION=silent")])

    result = await jira_capture.capture_and_prevalidate(
        "https://jira.example.test",
        browser_session=session,
        extractor=lambda *_args: (_ for _ in ()).throw(AssertionError("system browser should not be read")),
        validator=lambda origin, cookie, tls_config=None: {"accountId": "user-1"},
    )

    assert result.cookie_header == "SESSION=silent"
    assert session.calls[0]["interactive"] is False


async def test_capture_runs_sync_browser_boundary_outside_the_event_loop():
    import asyncio

    from apive.auth import jira_capture
    from apive.auth.jira_browser_session import JiraBrowserCapture

    class LoopCheckingBrowserSession(FakeBrowserSession):
        def capture(self, **kwargs):
            with pytest.raises(RuntimeError, match="no running event loop"):
                asyncio.get_running_loop()
            return super().capture(**kwargs)

    result = await jira_capture.capture_and_prevalidate(
        "https://jira.example.test",
        browser_session=LoopCheckingBrowserSession([JiraBrowserCapture.captured("SESSION=silent")]),
        extractor=lambda *_args: (_ for _ in ()).throw(AssertionError("system browser should not be read")),
        validator=lambda origin, cookie, tls_config=None: {"accountId": "user-1"},
    )

    assert result.cookie_header == "SESSION=silent"


async def test_capture_uses_interactive_profile_only_after_silent_paths_fail():
    from apive.auth import jira_capture
    from apive.auth.jira_browser_session import JiraBrowserCapture

    session = FakeBrowserSession(
        [
            JiraBrowserCapture.captured("SESSION=expired"),
            JiraBrowserCapture.captured("SESSION=interactive"),
        ]
    )

    async def validator(_origin, cookie, _tls_config=None):
        if cookie == "SESSION=expired":
            raise JiraAuthSessionMissingError("expired")
        return {"accountId": "user-1"}

    result = await jira_capture.capture_and_prevalidate(
        "https://jira.example.test",
        interactive=True,
        browser_session=session,
        extractor=lambda *_args: (_ for _ in ()).throw(JiraAuthSessionMissingError("no system cookie")),
        validator=validator,
    )

    assert result.cookie_header == "SESSION=interactive"
    assert [call["interactive"] for call in session.calls] == [False, True]
    assert session.calls[1]["rejected_cookie_hashes"]


async def test_capture_rejects_invalid_system_cookie_before_interactive_profile():
    from apive.auth import jira_capture
    from apive.auth.jira_browser_session import JiraBrowserCapture

    session = FakeBrowserSession(
        [
            JiraBrowserCapture.interaction_required(),
            JiraBrowserCapture.captured("SESSION=interactive"),
        ]
    )

    async def validator(_origin, cookie, _tls_config=None):
        if cookie == "SESSION=system-expired":
            raise JiraAuthSessionMissingError("expired")
        return {"accountId": "user-1"}

    result = await jira_capture.capture_and_prevalidate(
        "https://jira.example.test",
        interactive=True,
        browser_session=session,
        extractor=lambda *_args: ("SESSION=system-expired", "Chrome"),
        validator=validator,
    )

    assert result.cookie_header == "SESSION=interactive"
    assert session.calls[1]["rejected_cookie_hashes"]


async def test_capture_and_prevalidate_returns_cookie_and_principal():
    from apive.auth import jira_capture
    from apive.auth.jira_browser_session import JiraBrowserCapture

    session = FakeBrowserSession([JiraBrowserCapture.interaction_required()])
    result = await jira_capture.capture_and_prevalidate(
        "https://jira.example.test",
        browser=None,
        extractor=lambda origin, browser: ("SESSION=good", "Chrome"),
        validator=lambda origin, cookie, tls_config=None: {"accountId": "user-1", "displayName": "Ann"},
        browser_session=session,
    )
    assert result.cookie_header == "SESSION=good"
    assert result.browser == "Chrome"
    assert result.principal["accountId"] == "user-1"
    assert result.cookie_header == session.stored[0]["cookie_header"]


async def test_capture_and_prevalidate_awaits_async_validator_principal():
    from apive.auth import jira_capture
    from apive.auth.jira_browser_session import JiraBrowserCapture

    async def async_validator(origin, cookie, tls_config=None):
        return {"accountId": "user-2", "displayName": "Bo"}

    result = await jira_capture.capture_and_prevalidate(
        "https://jira.example.test",
        browser="Edge",
        extractor=lambda origin, browser: ("SESSION=ok", "Edge"),
        validator=async_validator,
        browser_session=FakeBrowserSession([JiraBrowserCapture.interaction_required()]),
    )
    assert result.principal["accountId"] == "user-2"
    assert result.browser == "Edge"


async def test_capture_keeps_valid_system_session_when_profile_store_fails():
    from apive.auth import jira_capture
    from apive.auth.jira_browser_session import JiraBrowserCapture

    class StoreFailingBrowserSession(FakeBrowserSession):
        def store(self, **kwargs):
            raise RuntimeError("profile busy")

    result = await jira_capture.capture_and_prevalidate(
        "https://jira.example.test",
        extractor=lambda origin, browser: ("SESSION=valid", "Chrome"),
        validator=lambda origin, cookie, tls_config=None: {"accountId": "user-1"},
        browser_session=StoreFailingBrowserSession([JiraBrowserCapture.interaction_required()]),
    )

    assert result.cookie_header == "SESSION=valid"


async def test_capture_and_prevalidate_raises_when_session_dead():
    from apive.auth import jira_capture
    from apive.auth.jira_browser_session import JiraBrowserCapture

    async def dead_validator(origin, cookie, tls_config=None):
        raise JiraAuthSessionMissingError("not accepted")

    with pytest.raises(JiraAuthSessionMissingError):
        await jira_capture.capture_and_prevalidate(
            "https://jira.example.test",
            browser=None,
            extractor=lambda origin, browser: ("SESSION=dead", "Chrome"),
            validator=dead_validator,
            browser_session=FakeBrowserSession([JiraBrowserCapture.interaction_required()]),
        )


@pytest.mark.parametrize(
    "code,expected",
    [
        ("chrome_not_found", "BrowserPrerequisiteMissingError"),
        ("browser_extra_missing", "BrowserPrerequisiteMissingError"),
        ("browser_launch_failed", "BrowserCaptureOperationalError"),
        ("browser_capture_failed", "BrowserCaptureOperationalError"),
        (None, "JiraAuthSessionMissingError"),
    ],
)
async def test_empty_jar_only_expires_a_checked_profile(code, expected):
    from apive.auth.jira_browser_session import JiraBrowserCapture
    from apive.auth.jira_capture import capture_and_prevalidate

    attempt = JiraBrowserCapture.failed("detail", code) if code else JiraBrowserCapture.interaction_required()
    session = FakeBrowserSession([attempt])

    def empty(*args):
        raise JiraAuthSessionMissingError("no cookies")

    with pytest.raises(RuntimeError) as caught:
        await capture_and_prevalidate(
            "https://jira.example.test",
            browser_session=session,
            extractor=empty,
            interactive=expected == "BrowserPrerequisiteMissingError",
        )
    assert type(caught.value).__name__ == expected
    assert len(session.calls) == 1


async def test_system_cookie_validation_takes_precedence_over_missing_chrome():
    from apive.auth.jira_browser_session import JiraBrowserCapture
    from apive.auth.jira_capture import capture_and_prevalidate

    session = FakeBrowserSession([JiraBrowserCapture.failed("Install Chrome", "chrome_not_found")] * 2)

    def reject(*args):
        raise JiraAuthSessionMissingError("rejected")

    async def capture(validator):
        return await capture_and_prevalidate(
            "https://jira.example.test",
            browser_session=session,
            extractor=lambda *_: ("sid=value", "Chrome"),
            validator=validator,
            interactive=True,
        )

    assert (await capture(lambda *_: {"name": "user"})).browser == "Chrome"
    with pytest.raises(JiraAuthSessionMissingError, match="rejected"):
        await capture(reject)


def test_system_cookie_errors_are_distinct(monkeypatch):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from apive.auth.browser_session import BrowserCaptureOperationalError, BrowserPrerequisiteMissingError
    from apive.auth.jira_capture import extract_browser_cookie_header

    monkeypatch.setitem(sys.modules, "browser_cookie3", None)
    with pytest.raises(BrowserPrerequisiteMissingError) as caught:
        extract_browser_cookie_header("https://jira.example.test")
    assert caught.value.code == "cookie_reader_missing"
    monkeypatch.setitem(sys.modules, "browser_cookie3", SimpleNamespace(chrome=Mock(side_effect=PermissionError)))
    with pytest.raises(BrowserCaptureOperationalError) as caught:
        extract_browser_cookie_header("https://jira.example.test")
    assert caught.value.code == "cookie_store_unavailable"


async def test_validation_outage_is_operational_and_does_not_leak_redirect_urls():
    import httpx
    from apive.auth.browser_session import BrowserCaptureOperationalError
    from apive.auth.jira_browser_session import JiraBrowserCapture
    from apive.auth.jira_capture import capture_and_prevalidate

    def unavailable(*args):
        httpx.Response(503, request=httpx.Request("GET", "https://id.example.test?private=value")).raise_for_status()

    with pytest.raises(BrowserCaptureOperationalError) as caught:
        await capture_and_prevalidate(
            "https://jira.example.test",
            validator=unavailable,
            browser_session=FakeBrowserSession([JiraBrowserCapture.interaction_required()]),
            extractor=lambda *_: ("sid=value", "Chrome"),
        )
    assert "private" not in str(caught.value)


@pytest.mark.parametrize(
    "status,media_type,body",
    [
        (200, "application/json", b"{"),
        (200, "application/json", b"{}"),
        (200, "application/json", b"[]"),
        (200, "application/json", b'{"name":" "}'),
        (200, "application/json", b'{"accountId":{"id":"1"}}'),
        (200, "", b"{}"),
        (200, "text/html", b"<html>Gateway failure</html>"),
        (200, "text/html", b"<html>The login service is temporarily unavailable.</html>"),
        (204, "", b""),
    ],
)
async def test_malformed_myself_is_operational_for_both_validators(monkeypatch, status, media_type, body):
    from unittest.mock import Mock
    import httpx
    from apive.auth.browser_session import BrowserCaptureOperationalError
    from apive.auth.jira_browser_session import JiraBrowserCapture, _PlaywrightContext
    from apive.auth.jira_capture import capture_and_prevalidate

    response = httpx.Response(
        status,
        headers={"content-type": media_type} if media_type else {},
        content=body,
        request=httpx.Request("GET", "https://jira.example.test"),
    )
    context = Mock()
    context.request.get.return_value = Mock(
        status=status, headers=response.headers, json=response.json, text=lambda: response.text
    )
    with pytest.raises(BrowserCaptureOperationalError):
        _PlaywrightContext(context, Mock()).jira_session_is_active("https://jira.example.test/rest/api/2/myself")

    async def probe(client, origin):
        return response

    monkeypatch.setattr("apive.auth.jira_auth._probe_jira_myself", probe)
    session = FakeBrowserSession([JiraBrowserCapture.interaction_required()])
    with pytest.raises(BrowserCaptureOperationalError):
        await capture_and_prevalidate(
            "https://jira.example.test", browser_session=session, extractor=lambda *_: ("sid=cached", "Chrome")
        )
    assert not session.calls[0]["rejected_cookie_hashes"]


def test_discovery_ignores_only_absent_profiles_and_keeps_explicit_failures(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from apive.auth.browser_session import BrowserCaptureOperationalError
    from apive.auth.jira_capture import extract_browser_cookie_header

    class BrowserCookieError(Exception):
        pass

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "darwin")
    reader = SimpleNamespace(
        BrowserCookieError=BrowserCookieError,
        chrome=Mock(return_value=[]),
        edge=Mock(side_effect=BrowserCookieError("Failed to find cookies for Edge browser")),
        firefox=Mock(side_effect=BrowserCookieError("Could not find Firefox profile directory")),
        safari=Mock(side_effect=BrowserCookieError("Can not find Safari cookie file")),
        brave=Mock(side_effect=FileNotFoundError),
    )
    monkeypatch.setitem(sys.modules, "browser_cookie3", reader)
    origin = "https://jira.example.test"
    with pytest.raises(JiraAuthSessionMissingError):
        extract_browser_cookie_header(origin)
    with pytest.raises(BrowserCaptureOperationalError):
        extract_browser_cookie_header(origin, "firefox")
    for failure in (
        PermissionError(),
        BrowserCookieError("Unable to read database file"),
        FileNotFoundError(2, "Missing helper", "/usr/bin/security"),
    ):
        reader.edge.side_effect = failure
        with pytest.raises(BrowserCaptureOperationalError):
            extract_browser_cookie_header(origin)


def test_permission_denied_chrome_profile_is_operational_even_with_empty_firefox(monkeypatch, tmp_path):
    import os
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from apive.auth.browser_session import BrowserCaptureOperationalError
    from apive.auth.jira_capture import extract_browser_cookie_header

    if os.geteuid() == 0:
        pytest.skip("root bypasses chmod 000")

    class BrowserCookieError(Exception):
        pass

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "darwin")
    chrome_dir = tmp_path / "Library" / "Application Support" / "Google" / "Chrome" / "Default"
    chrome_dir.mkdir(parents=True)
    (chrome_dir / "Cookies").write_bytes(b"")
    chrome_dir.chmod(0o000)
    try:
        reader = SimpleNamespace(
            BrowserCookieError=BrowserCookieError,
            chrome=Mock(side_effect=BrowserCookieError("Failed to find cookies for Chrome browser")),
            edge=Mock(side_effect=BrowserCookieError("Failed to find cookies for Edge browser")),
            firefox=Mock(return_value=[]),
            safari=Mock(side_effect=BrowserCookieError("Can not find Safari cookie file")),
            brave=Mock(side_effect=FileNotFoundError),
        )
        monkeypatch.setitem(sys.modules, "browser_cookie3", reader)
        with pytest.raises(BrowserCaptureOperationalError):
            extract_browser_cookie_header("https://jira.example.test")
    finally:
        chrome_dir.chmod(0o700)


@pytest.mark.parametrize("is_relative", ["0", "1"])
def test_permission_denied_firefox_custom_profile_is_operational(monkeypatch, tmp_path, is_relative):
    import os
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from apive.auth.browser_session import BrowserCaptureOperationalError
    from apive.auth.jira_capture import extract_browser_cookie_header

    if os.geteuid() == 0:
        pytest.skip("root bypasses chmod 000")

    class BrowserCookieError(Exception):
        pass

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "darwin")
    ff_root = tmp_path / "Library" / "Application Support" / "Firefox"
    ff_root.mkdir(parents=True)
    if is_relative == "0":
        profile_dir = tmp_path / "custom-firefox-profile"
        path_value = str(profile_dir)
    else:
        profile_dir = ff_root / "nested" / "work.default"
        path_value = "nested/work.default"
    profile_dir.mkdir(parents=True)
    cookies_db = profile_dir / "cookies.sqlite"
    cookies_db.write_bytes(b"")
    (ff_root / "profiles.ini").write_text(
        f"[Profile0]\nName=work\nIsRelative={is_relative}\nPath={path_value}\n",
        encoding="utf-8",
    )
    cookies_db.chmod(0o000)
    try:
        reader = SimpleNamespace(
            BrowserCookieError=BrowserCookieError,
            chrome=Mock(return_value=[]),
            edge=Mock(side_effect=BrowserCookieError("Failed to find cookies for Edge browser")),
            firefox=Mock(side_effect=BrowserCookieError("Could not find Firefox profile directory")),
            safari=Mock(side_effect=BrowserCookieError("Can not find Safari cookie file")),
            brave=Mock(side_effect=FileNotFoundError),
        )
        monkeypatch.setitem(sys.modules, "browser_cookie3", reader)
        with pytest.raises(BrowserCaptureOperationalError):
            extract_browser_cookie_header("https://jira.example.test")
    finally:
        cookies_db.chmod(0o600)


def test_firefox_profiles_ini_with_percent_sign_does_not_raise_interpolation_error(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from apive.auth.jira_capture import extract_browser_cookie_header

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "darwin")
    ff_root = tmp_path / "Library" / "Application Support" / "Firefox"
    ff_root.mkdir(parents=True)
    (ff_root / "profiles.ini").write_text(
        "[Profile0]\nName=work\nIsRelative=0\nPath=/custom/100% Work\n",
        encoding="utf-8",
    )

    class BrowserCookieError(Exception):
        pass

    reader = SimpleNamespace(
        BrowserCookieError=BrowserCookieError,
        chrome=Mock(return_value=[]),
        edge=Mock(side_effect=BrowserCookieError("Failed to find cookies for Edge browser")),
        firefox=Mock(side_effect=BrowserCookieError("Could not find Firefox profile directory")),
        safari=Mock(side_effect=BrowserCookieError("Can not find Safari cookie file")),
        brave=Mock(side_effect=FileNotFoundError),
    )
    monkeypatch.setitem(sys.modules, "browser_cookie3", reader)
    with pytest.raises(JiraAuthSessionMissingError):
        extract_browser_cookie_header("https://jira.example.test")


async def test_native_cookie_reader_failure_permits_interactive_capture(monkeypatch):
    import builtins
    from apive.auth.browser_session import BrowserCaptureOperationalError
    from apive.auth.jira_browser_session import JiraBrowserCapture
    from apive.auth.jira_capture import capture_and_prevalidate

    original_import = builtins.__import__

    def load(name, *args, **kwargs):
        if name == "browser_cookie3":
            raise OSError("native dependency failed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", load)
    session = FakeBrowserSession(
        [
            JiraBrowserCapture.interaction_required(),
            JiraBrowserCapture.interaction_required(),
            JiraBrowserCapture.captured("sid=interactive"),
        ]
    )
    with pytest.raises(BrowserCaptureOperationalError, match="Repair"):
        await capture_and_prevalidate("https://jira.example.test", browser_session=session)
    result = await capture_and_prevalidate(
        "https://jira.example.test", browser_session=session, interactive=True, validator=lambda *_: {"key": "one"}
    )
    assert result.cookie_header == "sid=interactive"
    assert [call["interactive"] for call in session.calls] == [False, False, True]
