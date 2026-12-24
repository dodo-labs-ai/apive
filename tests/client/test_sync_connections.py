"""Device sync reuses the connection to the API for the lifetime of one job."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from apive import main
from apive.client.api_target import build_target
from apive.client.tool_client import API_UNAVAILABLE_ERROR, ToolClient


@pytest.fixture
def endpoint(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    calls = []
    replies = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            calls.append((self.connection, urlsplit(self.path), self.headers, body))
            status, data = replies.pop(0)
            if status is None:
                self.close_connection = True
                return
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Set-Cookie", "session=server; Path=/")
            if status == 307:
                self.send_header("Location", "/unexpected")
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            target = build_target(origin=f"http://127.0.0.1:{server.server_port}", edition="cloud")
            yield ToolClient(target=target, api_token="test-token"), calls, replies
        finally:
            server.shutdown()
            worker.join()


ATTEMPT = dict(source_id="src-1", local_agent_job_id="job-1", local_agent_attempt_count=1)


@pytest.fixture
def runner(endpoint, monkeypatch, tmp_path):
    client, _, _ = endpoint
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(main, "_local_agent_tool_client", lambda ctx: client)
    return main._build_local_agent_runner(None, browser=None)


def test_runner_reuses_one_connection_for_json_and_binary_within_each_sync(endpoint, runner, monkeypatch):
    _, calls, replies = endpoint

    def collect(job, client, **kwargs):
        scoped = client.for_workspace(job["workspace_id"])
        assert scoped.read_held_acquired_bodies(**ATTEMPT, body_sha256s=["abc"]) == {"held": []}
        assert scoped.push_source_artifact(
            **ATTEMPT,
            source_unit_key="unit",
            provider_key="img",
            provider_revision="1",
            parent_observation_type="page",
            parent_provider_key="p",
            filename="a b.png",
            media_type="image/png",
            content=b"\x00\xff",
        ) == {"input_sha256": "abc"}
        return scoped.upload_acquired_input(**ATTEMPT, package={"id": "unit"}, body=b"test")

    monkeypatch.setattr(main, "_run_cloud_document_acquisition_job", collect)
    for workspace in ("alpha", "beta"):
        replies.extend([(200, b'{"held":[]}'), (200, b'{"input_sha256":"abc"}'), (200, b'{"ok":true}')])
        assert runner.cloud_job_handler({"operation": "document_acquisition", "workspace_id": workspace}) == {
            "ok": True
        }
        assert len({call[0] for call in calls[-3:]}) == 1
        for _, url, headers, _ in calls[-3:]:
            assert parse_qs(url.query)["workspace_id"] == [workspace]
            assert headers["Authorization"] == "Bearer test-token"
            assert "Cookie" not in headers
        assert calls[-2][3] == b"\x00\xff"
        assert calls[-2][2]["Content-Type"] == "image/png"
        assert json.loads(calls[-1][3])["body"] == "dGVzdA=="
    assert calls[0][0] is not calls[-1][0]


def test_sync_preserves_errors_and_never_redirects_or_replays_process(endpoint):
    client, calls, replies = endpoint
    replies.extend([(409, b'{"detail":{"code":"lease_lost"},"reason":"expired"}'), (307, b""), (None, b"")])
    with client.sync_session() as session:
        scoped = session.for_workspace("alpha")
        failure = scoped.start_source_processing(**ATTEMPT)
        assert (failure["status_code"], failure["code"], failure["reason"]) == (409, "lease_lost", "expired")
        assert scoped.start_source_processing(**ATTEMPT)["status_code"] == 307
        assert scoped.start_source_processing(**ATTEMPT)["error"] == API_UNAVAILABLE_ERROR
    assert [url.path.rsplit("/", 1)[-1] for _, url, _, _ in calls] == ["process"] * 3


def test_conversation_job_keeps_its_connection_after_workspace_selection(endpoint, runner, monkeypatch):
    from apive.local_agent.conversation_executor import DeviceCollectionResult

    _, calls, replies = endpoint
    replies.extend([(200, b"{}"), (200, b'{"changed":1}')])

    async def collect(job, payload, source_id, client, report_progress):
        client.conversation_collection_request(**ATTEMPT)
        plan = client.plan_conversation_collection(**ATTEMPT)
        return DeviceCollectionResult("attempt", 1, 1, 0, plan=plan)

    monkeypatch.setattr(main, "_collect_conversation_on_device", collect)
    result = runner.cloud_job_handler({"operation": "teams_sync", "workspace_id": "alpha", "source_id": "src-1"})
    assert result["plan"] == {"changed": 1}
    assert calls[0][0] is calls[1][0]
    assert all(parse_qs(url.query)["workspace_id"] == ["alpha"] for _, url, _, _ in calls)


def test_sync_scales_timeout_for_encoded_upload_and_limits_gateway_errors(monkeypatch):
    client = ToolClient(target=build_target(origin=None), api_token=None, timeout_seconds=10)

    def upload(request):
        timeout = client.request_timeout(len(request.content))
        assert timeout > 11
        assert request.extensions["timeout"]["write"] == timeout
        return httpx.Response(502, content=b"x" * 100_000)

    monkeypatch.setattr(
        "apive.client.tool_client.system_proxy_sync_transport", lambda **kw: httpx.MockTransport(upload)
    )
    with client.sync_session() as session:
        result = session.upload_acquired_input(**ATTEMPT, package={}, body=b"a" * 300_000)
    assert result["status_code"] == 502
    assert result["detail"] == "x" * 1000
