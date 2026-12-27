from __future__ import annotations

import pytest

from apive.auth.jira_auth import JiraAuthSessionMissingError


class _Client:
    def __init__(self, upload_result=None):
        self.uploaded = []
        self.expired = []
        self._upload_result = upload_result or {"status": "active"}

    def upload_jira_session(self, *, base_url, cookie_header, browser=None, confirm_principal_change=False):
        self.uploaded.append(cookie_header)
        return self._upload_result

    def mark_jira_session_expired(self, *, base_url, error):
        self.expired.append(error)
        return {"ok": True}


async def _capture_good(base_url, *, browser=None):
    from apive.auth.jira_capture import JiraCaptureResult

    return JiraCaptureResult(
        origin=base_url, cookie_header="SESSION=good", browser="Chrome", principal={"accountId": "u1"}
    )


async def _capture_dead(base_url, *, browser=None):
    raise JiraAuthSessionMissingError("dead")


async def test_tick_uploads_changed_cookie():
    from apive.main import run_watch_tick

    client = _Client()
    action, new_hash = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"ws-a": client},
        last_hash=None,
        capture=_capture_good,
        log=lambda m: None,
    )
    assert action == "uploaded"
    assert client.uploaded == ["SESSION=good"]
    assert new_hash is not None


async def test_tick_skips_unchanged_cookie():
    from apive.main import run_watch_tick, _cookie_hash

    client = _Client()
    same = _cookie_hash("SESSION=good")
    action, new_hash = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"ws-a": client},
        last_hash=same,
        capture=_capture_good,
        log=lambda m: None,
    )
    assert action == "unchanged"
    assert client.uploaded == []
    assert new_hash == same


async def test_tick_marks_expired_when_session_dead():
    from apive.main import run_watch_tick

    client = _Client()
    action, new_hash = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"ws-a": client},
        last_hash="abc",
        capture=_capture_dead,
        log=lambda m: None,
    )
    assert action == "expired"
    assert client.expired and new_hash is None


def _principal_changed():
    return {
        "error": "Apive API request failed",
        "status_code": 409,
        "code": "jira_principal_changed",
        "detail": {
            "code": "jira_principal_changed",
            "origin": "https://jira.example.test",
            "old_principal_id": "old-user",
            "new_principal_id": "new-user",
        },
    }


async def test_tick_flags_principal_conflict():
    from apive.main import run_watch_tick

    client = _Client(upload_result=_principal_changed())
    action, _ = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"ws-a": client},
        last_hash=None,
        capture=_capture_good,
        log=lambda m: None,
    )
    assert action == "principal_conflict"


async def test_tick_reports_transport_error_on_upload_failure():
    from apive.main import run_watch_tick

    client = _Client(upload_result={"error": "Apive API unavailable", "detail": "connection refused"})
    action, new_hash = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"ws-a": client},
        last_hash="abc",
        capture=_capture_good,
        log=lambda m: None,
    )
    assert action == "transport_error"
    # On a failed upload the old hash is retained so the next tick retries.
    assert new_hash == "abc"


async def test_tick_does_not_report_workspace_selection_conflict_as_principal_change():
    from apive.main import run_watch_tick

    messages = []
    client = _Client(
        upload_result={
            "error": "Apive API request failed",
            "status_code": 409,
            "code": "workspace_selection_required",
            "detail": "Select a workspace for this request.",
            "workspace_ids": ["ws-a", "ws-b"],
        }
    )
    action, new_hash = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"ws-a": client},
        last_hash="abc",
        capture=_capture_good,
        log=messages.append,
    )

    assert action == "transport_error"
    assert new_hash == "abc"
    assert not any("different Jira user" in message for message in messages)
    assert any("workspace_selection_required" in message for message in messages)


async def test_tick_uploads_to_every_workspace_and_reports_each_result():
    from apive.main import run_watch_tick

    messages = []
    accepted = _Client()
    changed = _Client(upload_result=_principal_changed())
    action, new_hash = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"ws-a": accepted, "ws-b": changed},
        last_hash=None,
        capture=_capture_good,
        log=messages.append,
    )

    assert action == "principal_conflict"
    assert new_hash is None
    assert accepted.uploaded == ["SESSION=good"]
    assert changed.uploaded == ["SESSION=good"]
    assert any(message.startswith("[ws-a] Refreshed") for message in messages)
    assert any(message.startswith("[ws-b] A different Jira user") for message in messages)


async def test_tick_marks_every_workspace_expired():
    from apive.main import run_watch_tick

    first, second = _Client(), _Client()
    action, _ = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"ws-a": first, "ws-b": second},
        last_hash="abc",
        capture=_capture_dead,
        log=lambda m: None,
    )

    assert action == "expired"
    assert first.expired and second.expired


async def test_capture_unavailable_preserves_every_session_and_hash():
    from apive.auth.browser_session import BrowserCaptureOperationalError, BrowserPrerequisiteMissingError
    from apive.main import run_watch_tick

    for error, action in [
        (BrowserPrerequisiteMissingError("chrome_not_found", "Install Chrome"), "prerequisite_missing"),
        (BrowserCaptureOperationalError("browser_launch_failed", "Close Chrome"), "operational_error"),
    ]:

        async def unavailable(*args, failure=error, **kwargs):
            raise failure

        clients = {"a": _Client(), "b": _Client()}
        logs = []
        assert await run_watch_tick(
            base_url="https://jira.example.test",
            browser=None,
            clients=clients,
            last_hash="old",
            capture=unavailable,
            log=logs.append,
        ) == (action, "old")
        assert all(not c.uploaded and not c.expired for c in clients.values())
        assert error.message in logs[0]


async def test_malformed_profile_principal_and_denied_cookie_store_preserve_remote_sessions(tmp_path):
    from functools import partial
    from unittest.mock import Mock

    from apive.auth.browser_session import BrowserCaptureOperationalError
    from apive.auth.jira_browser_session import JiraBrowserSession, _PlaywrightContext
    from apive.auth.jira_capture import capture_and_prevalidate
    from apive.main import run_watch_tick

    context = Mock()
    context.new_page.return_value.goto.return_value.status = 200
    context.cookies.return_value = [{"name": "sid", "value": "cached"}]
    response = context.request.get.return_value
    response.status = 200
    response.headers = {"content-type": "application/json"}
    response.json.return_value = {}
    launcher = Mock()
    launcher.launch_persistent_context.return_value = _PlaywrightContext(context, Mock())
    store = Mock()
    store.load.return_value = None
    session = JiraBrowserSession(profile_root=tmp_path, browser_launcher=launcher, cookie_store=store)
    denied = Mock(side_effect=BrowserCaptureOperationalError("cookie_store_unavailable", "Allow access."))
    clients = {"one": _Client(), "two": _Client()}
    result = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients=clients,
        last_hash="accepted",
        capture=partial(capture_and_prevalidate, browser_session=session, extractor=denied, silent_timeout_seconds=0),
        log=lambda _: None,
    )
    response.json.assert_called_once()
    denied.assert_called_once()
    assert result == ("operational_error", "accepted")
    assert all(not client.expired and not client.uploaded for client in clients.values())


async def test_empty_profile_and_empty_chrome_with_safari_absent_expire_session(monkeypatch):
    from functools import partial
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock

    from apive.auth.jira_browser_session import JiraBrowserCapture
    from apive.auth.jira_capture import capture_and_prevalidate
    from apive.main import run_watch_tick

    monkeypatch.setattr(sys, "platform", "linux")
    reader = SimpleNamespace(chrome=Mock(return_value=[]), safari=Mock(side_effect=FileNotFoundError))
    monkeypatch.setitem(sys.modules, "browser_cookie3", reader)
    session = Mock()
    session.capture.return_value = JiraBrowserCapture.interaction_required()
    client = _Client()
    result = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"one": client},
        last_hash="accepted",
        capture=partial(capture_and_prevalidate, browser_session=session),
        log=lambda _: None,
    )
    assert reader.chrome.called
    reader.safari.assert_not_called()
    assert result == ("expired", None)
    assert len(client.expired) == 1


async def test_cross_origin_maintenance_redirect_is_operational_not_expired(monkeypatch):
    from functools import partial
    from unittest.mock import Mock
    import httpx

    from apive.auth import jira_auth
    from apive.auth.browser_session import BrowserCaptureOperationalError
    from apive.auth.jira_browser_session import JiraBrowserCapture
    from apive.auth.jira_capture import capture_and_prevalidate
    from apive.main import run_watch_tick

    real_async_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jira.example.test":
            return httpx.Response(302, headers={"location": "https://status.example.test/maintenance"})
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html>The login service is temporarily unavailable.</html>",
        )

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(jira_auth.httpx, "AsyncClient", patched)
    session = Mock()
    session.capture.return_value = JiraBrowserCapture.captured("SESSION=still-valid")
    client = _Client()
    result = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"one": client},
        last_hash="accepted",
        capture=partial(
            capture_and_prevalidate,
            browser_session=session,
            extractor=lambda *_: (_ for _ in ()).throw(
                BrowserCaptureOperationalError("cookie_store_unavailable", "denied")
            ),
        ),
        log=lambda _: None,
    )
    assert result == ("operational_error", "accepted")
    assert client.expired == []
    assert client.uploaded == []


@pytest.mark.parametrize(
    "html_body",
    [
        '<html><body><form action="/subscribe?component=auth"><input name="email"/></form></body></html>',
        '<html><body><form action="/subscribe?action=/auth/status"><input name="email"/></form></body></html>',
        '<html><body><form action="/subscribe" data-action="login"><input name="email"/></form></body></html>',
        '<html><body><!-- <form action="/login.jsp"><input type="password"/></form> -->Maintenance</body></html>',
        '<html><body><form action="http://[::1"><input name="email"/></form></body></html>',
    ],
)
async def test_maintenance_page_with_auth_query_form_is_operational_not_expired(monkeypatch, html_body):
    from functools import partial
    from unittest.mock import Mock
    import httpx

    from apive.auth import jira_auth
    from apive.auth.browser_session import BrowserCaptureOperationalError
    from apive.auth.jira_browser_session import JiraBrowserCapture
    from apive.auth.jira_capture import capture_and_prevalidate
    from apive.main import run_watch_tick

    real_async_client = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda _r: httpx.Response(200, headers={"content-type": "text/html"}, text=html_body)
        )
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(jira_auth.httpx, "AsyncClient", patched)
    session = Mock()
    session.capture.return_value = JiraBrowserCapture.captured("SESSION=still-valid")
    client = _Client()
    result = await run_watch_tick(
        base_url="https://jira.example.test",
        browser=None,
        clients={"one": client},
        last_hash="accepted",
        capture=partial(
            capture_and_prevalidate,
            browser_session=session,
            extractor=lambda *_: (_ for _ in ()).throw(
                BrowserCaptureOperationalError("cookie_store_unavailable", "denied")
            ),
        ),
        log=lambda _: None,
    )
    assert result == ("operational_error", "accepted")
    assert client.expired == []
    assert client.uploaded == []
