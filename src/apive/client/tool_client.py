"""HTTP client for Apive read-tool CLI commands."""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from functools import partial
import json
import ssl
from typing import Any
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

import httpx

from apive.client.api_target import ApiveTarget, Edition
from apive.client.plugin_mcp_proxy import (
    ToolError,
    get_attachment,
    http_tool_error,
    read_document,
    read_json_response,
    unavailable_error,
)
from apive.config import DEFAULT_SEARCH_LIMIT
from apive.system_proxy import system_proxy_sync_transport


DEFAULT_TIMEOUT_SECONDS = 60.0
# The slowest upload a request body is given time for. Python bounds a whole
# body send by the socket timeout, so a fixed timeout fails every large upload
# over a slow link, such as a 50 MB image from a device on VPN.
MIN_UPLOAD_BYTES_PER_SECOND = 256 * 1024
# Error bodies are small JSON documents; a larger body is kept as bounded text.
ERROR_BODY_MAX_BYTES = 64_000
ERROR_TEXT_MAX_CHARS = 1000
# The error of a request the Apive server never answered: it could not be
# reached, the connection broke or timed out, or its answer was not JSON.
API_UNAVAILABLE_ERROR = "Apive API unavailable"
# The error code of a Memory request to an open-source server, which has no Memory.
MEMORY_UNAVAILABLE_CODE = "memory_unavailable"
MEMORY_UNAVAILABLE_ERROR = "This Apive server is the open-source edition, which has no Memory."


class NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


class ToolClient:
    """HTTP-backed implementation of MCP-aligned CLI read tools."""

    def __init__(
        self,
        *,
        target: ApiveTarget,
        api_token: str | None,
        workspace_id: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        session: httpx.Client | None = None,
    ) -> None:
        self.target = target
        self.api_token = api_token
        self.workspace_id = workspace_id.strip() if workspace_id else None
        self.timeout_seconds = timeout_seconds
        self._session = session

    @contextmanager
    def sync_session(self) -> Iterator[ToolClient]:
        """Give one sync its own pool, shared by its workspace calls and closed when the job ends."""
        verify = ssl.create_default_context()
        with httpx.Client(verify=verify, transport=system_proxy_sync_transport(verify=verify)) as session:
            yield ToolClient(
                target=self.target,
                api_token=self.api_token,
                workspace_id=self.workspace_id,
                timeout_seconds=self.timeout_seconds,
                session=session,
            )

    def for_workspace(self, workspace_id: str) -> ToolClient:
        """Return a client scoped to one workspace from a server-level client."""
        return ToolClient(
            target=self.target,
            api_token=self.api_token,
            workspace_id=workspace_id,
            timeout_seconds=self.timeout_seconds,
            session=self._session,
        )

    def _resource_url(self, path: str) -> str:
        return self.target.resource_url(path, workspace_id=self.workspace_id)

    def _host_url(self, path: str) -> str:
        if not path.startswith("/api/"):
            raise ValueError("host_path_must_start_with_api")
        return self._origin_url(path)

    def _origin_url(self, path: str) -> str:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("origin_path_must_be_absolute")
        return f"{self.target.origin}{path}"

    def search(
        self,
        *,
        query: str = "",
        limit: int = DEFAULT_SEARCH_LIMIT,
        memories_only: bool = False,
        memory_types: list[str] | tuple[str, ...] | None = None,
        time_range: dict[str, Any] | None = None,
        entities: list[str] | tuple[str, ...] | None = None,
        source_filter: dict[str, Any] | None = None,
        include_private: bool = True,
        include_superseded: bool = False,
        active_repo_identifier: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "top_k": limit,
            "include_private": include_private,
            "include_superseded": include_superseded,
        }
        if query:
            body["query"] = query
        if memories_only:
            body["memories_only"] = True
        if memory_types:
            body["memory_types"] = list(memory_types)
        if time_range is not None:
            body["time_range"] = time_range
        if entities:
            body["entities"] = list(entities)
        if source_filter:
            body["source_filter"] = source_filter
        if active_repo_identifier:
            body["active_repo_identifier"] = active_repo_identifier
        if status:
            body["status"] = status
        memory_only = bool(
            memories_only
            or memory_types
            or entities
            or status
            or include_superseded
            or (time_range or {}).get("date_type") == "memory_updated_at"
        )
        if memory_only and self._open_source():
            return _memory_unavailable()
        return self._resource_json("POST", "/memories/search", body)

    def get_memory(self, memory_id: str) -> dict[str, Any]:
        memory_id = memory_id.strip()
        if not memory_id:
            return {"error": "memory_id is required"}
        return self._memory_json("GET", f"/memories/{quote(memory_id, safe='')}?include_private=true", None)

    def push_source_artifact(
        self,
        *,
        source_id: str,
        source_unit_key: str,
        provider_key: str,
        provider_revision: str,
        parent_observation_type: str,
        parent_provider_key: str,
        filename: str,
        media_type: str,
        content: bytes,
        local_agent_job_id: str | None = None,
        local_agent_attempt_count: int | None = None,
    ) -> dict[str, Any]:
        """Upload one bounded binary input without Base64 or JSON expansion."""

        params: dict[str, Any] = {
            "source_unit_key": source_unit_key,
            "provider_key": provider_key,
            "provider_revision": provider_revision,
            "parent_observation_type": parent_observation_type,
            "parent_provider_key": parent_provider_key,
            "filename": filename,
            "media_type": media_type,
        }
        if local_agent_job_id is not None:
            params["local_agent_job_id"] = local_agent_job_id
        if local_agent_attempt_count is not None:
            params["local_agent_attempt_count"] = local_agent_attempt_count
        url = self._resource_url(f"/sources/{quote(source_id, safe='')}/adapter/artifacts?{urlencode(params)}")
        headers = self._headers()
        headers["Content-Type"] = media_type
        return self._request_json("POST", url, content, headers)

    def submit_acquisition_manifest(
        self,
        *,
        source_id: str,
        local_agent_job_id: str,
        local_agent_attempt_count: int,
        manifest: dict[str, Any],
    ) -> dict[str, Any]:
        """Submit a device run's manifest; the response names what the server run will ask beyond discovery."""

        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id, safe='')}/acquisition/manifest",
            {
                "local_agent_job_id": local_agent_job_id,
                "local_agent_attempt_count": local_agent_attempt_count,
                "manifest": manifest,
            },
        )

    def upload_acquired_input(
        self,
        *,
        source_id: str,
        local_agent_job_id: str,
        local_agent_attempt_count: int,
        package: dict[str, Any],
        body: bytes | None,
    ) -> dict[str, Any]:
        """Upload one acquired input of a device run, bound to its job attempt, with its body unless held."""

        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id, safe='')}/acquisition/inputs",
            {
                "local_agent_job_id": local_agent_job_id,
                "local_agent_attempt_count": local_agent_attempt_count,
                "package": package,
                "body": base64.b64encode(body).decode("ascii") if body is not None else None,
            },
        )

    def read_held_acquired_bodies(
        self,
        *,
        source_id: str,
        local_agent_job_id: str,
        local_agent_attempt_count: int,
        body_sha256s: list[str],
    ) -> dict[str, Any]:
        """Ask which of a device run's bodies the Source already holds, each by the hash of its bytes."""

        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id, safe='')}/acquisition/held-bodies",
            {
                "local_agent_job_id": local_agent_job_id,
                "local_agent_attempt_count": local_agent_attempt_count,
                "body_sha256s": body_sha256s,
            },
        )

    def read_acquisition_stored_extras(
        self,
        *,
        source_id: str,
        local_agent_job_id: str,
        local_agent_attempt_count: int,
        item_ids: list[str],
    ) -> dict[str, Any]:
        """Read, for a device run's ``fetch``, the ``extra`` the Source stored with each named item."""

        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id, safe='')}/acquisition/stored-extras",
            {
                "local_agent_job_id": local_agent_job_id,
                "local_agent_attempt_count": local_agent_attempt_count,
                "item_ids": item_ids,
            },
        )

    def submit_acquisition_answers(
        self,
        *,
        source_id: str,
        local_agent_job_id: str,
        local_agent_attempt_count: int,
        manifest_sha256: str,
        answers: dict[str, Any],
    ) -> dict[str, Any]:
        """Submit a device run's answers to what its manifest response asked."""

        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id, safe='')}/acquisition/answers",
            {
                "local_agent_job_id": local_agent_job_id,
                "local_agent_attempt_count": local_agent_attempt_count,
                "manifest_sha256": manifest_sha256,
                "answers": answers,
            },
        )

    def conversation_collection_request(
        self,
        *,
        source_id: str,
        local_agent_job_id: str,
        local_agent_attempt_count: int,
    ) -> dict[str, Any]:
        """Ask the server what this collection attempt of a conversation Source collects."""

        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id.strip(), safe='')}/conversation-collection/request",
            {"local_agent_job_id": local_agent_job_id, "local_agent_attempt_count": local_agent_attempt_count},
        )

    def submit_conversation_manifest(
        self,
        *,
        source_id: str,
        manifest: dict[str, Any],
        local_agent_job_id: str,
        local_agent_attempt_count: int,
    ) -> dict[str, Any]:
        """Upload one attempt's Collection Manifest; the answer names the bodies the server lacks."""

        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id.strip(), safe='')}/conversation-collection/manifest",
            {
                "manifest": manifest,
                "local_agent_job_id": local_agent_job_id,
                "local_agent_attempt_count": local_agent_attempt_count,
            },
        )

    def plan_conversation_collection(
        self,
        *,
        source_id: str,
        local_agent_job_id: str,
        local_agent_attempt_count: int,
    ) -> dict[str, Any]:
        """Ask the server what this uploaded attempt would change, without processing it."""

        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id.strip(), safe='')}/conversation-collection/plan",
            {"local_agent_job_id": local_agent_job_id, "local_agent_attempt_count": local_agent_attempt_count},
        )

    def submit_conversation_bodies(
        self,
        *,
        source_id: str,
        bodies: list[dict[str, Any]],
        local_agent_job_id: str,
        local_agent_attempt_count: int,
    ) -> dict[str, Any]:
        """Upload message bodies of one attempt, each ``{conversation_id, message_id, record}``."""

        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id.strip(), safe='')}/conversation-collection/bodies",
            {
                "bodies": bodies,
                "local_agent_job_id": local_agent_job_id,
                "local_agent_attempt_count": local_agent_attempt_count,
            },
        )

    def list_sources(self) -> dict[str, Any]:
        """List configured sources. Returns the API ``{"data": [...]}`` envelope."""
        return self._resource_json("GET", "/sources", None)

    def list_searchable_sources(self) -> dict[str, Any]:
        """List search-eligible sources for MCP/source-id discovery."""
        return self._resource_json("GET", "/sources/searchable", None)

    def admit_agent_evaluation_run(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Submit one pinned offline evaluation spec to the service."""

        return self._memory_json("POST", "/agent-evaluations/runs", spec)

    def seed_derivation_evaluation_cases(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Pin synced Documents as derivation cases with their rubrics and freeze their cohort."""

        return self._memory_json("POST", "/agent-evaluations/derivation-cases/seed", spec)

    def seed_support_evaluation_cases(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Pin applied updates of synced Documents as Support cases with their rubrics and freeze their cohort."""

        return self._memory_json("POST", "/agent-evaluations/support-cases/seed", spec)

    def seed_reconciliation_evaluation_cases(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Import hand-written reconciliation situations against synced Documents and freeze their cohort."""

        return self._memory_json("POST", "/agent-evaluations/reconciliation-cases/seed", spec)

    def get_agent_evaluation_run(self, run_id: str) -> dict[str, Any]:
        """Read one authorized content-free evaluation report."""

        run_id = run_id.strip()
        if not run_id:
            return {"error": "run_id is required"}
        return self._memory_json(
            "GET",
            f"/agent-evaluations/runs/{quote(run_id, safe='')}",
            None,
        )

    def approve_langfuse_annotation_policy(
        self,
        spec: dict[str, Any],
    ) -> dict[str, Any]:
        """Approve one Source-to-queue annotation content policy."""

        return self._memory_json(
            "POST",
            "/agent-evaluations/annotation-policies/langfuse",
            spec,
        )

    def export_langfuse_annotation(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Create or resume one reviewer-specific Langfuse task."""

        return self._memory_json(
            "POST",
            "/agent-evaluations/annotations/langfuse/export",
            spec,
        )

    def get_langfuse_annotation_task(self, task_id: str) -> dict[str, Any]:
        """Read one content-free external annotation task."""

        task_id = task_id.strip()
        if not task_id:
            return {"error": "task_id is required"}
        return self._memory_json(
            "GET",
            f"/agent-evaluations/annotations/langfuse/{quote(task_id, safe='')}",
            None,
        )

    def import_langfuse_annotation(self, task_id: str) -> dict[str, Any]:
        """Import one completed Langfuse human annotation."""

        task_id = task_id.strip()
        if not task_id:
            return {"error": "task_id is required"}
        return self._memory_json(
            "POST",
            f"/agent-evaluations/annotations/langfuse/{quote(task_id, safe='')}/import",
            {},
        )

    def get_source_schedule(self, source_id: str) -> dict[str, Any]:
        source_id = source_id.strip()
        if not source_id:
            return {"error": "source_id is required"}
        return self._resource_json("GET", f"/sources/{quote(source_id, safe='')}/schedule", None)

    def start_source_processing(
        self,
        *,
        source_id: str,
        force_full_sync: bool = False,
        sync_snapshot_id: str | None = None,
        local_agent_job_id: str | None = None,
        local_agent_attempt_count: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"force_full_sync": force_full_sync}
        if sync_snapshot_id is not None:
            body["sync_snapshot_id"] = sync_snapshot_id
        if local_agent_job_id is not None:
            body["local_agent_job_id"] = local_agent_job_id
        if local_agent_attempt_count is not None:
            body["local_agent_attempt_count"] = local_agent_attempt_count
        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id, safe='')}/process",
            body,
        )

    def reprocess_source_documents(
        self,
        *,
        source_id: str,
        document_ids: list[str],
        all_documents: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Reprocess the Source Units of these Documents, or of every current one, or preview it."""
        source_id = source_id.strip()
        if not source_id:
            return {"error": "source_id is required"}
        if not document_ids and not all_documents:
            return {"error": "at least one document id is required"}
        return self._resource_json(
            "POST",
            f"/sources/{quote(source_id, safe='')}/reprocess",
            {"document_ids": document_ids, "all_documents": all_documents, "dry_run": dry_run},
        )

    def stop_source_sync(self, *, source_id: str) -> dict[str, Any]:
        """Stop the source's sync in progress; the source stays active."""
        source_id = source_id.strip()
        if not source_id:
            return {"error": "source_id is required"}
        return self._resource_json("POST", f"/sources/{quote(source_id, safe='')}/sync/stop", None)

    def update_source_schedule(
        self,
        *,
        source_id: str,
        enabled: bool,
        interval_minutes: int,
    ) -> dict[str, Any]:
        source_id = source_id.strip()
        if not source_id:
            return {"error": "source_id is required"}
        return self._resource_json(
            "PUT",
            f"/sources/{quote(source_id, safe='')}/schedule",
            {"enabled": enabled, "interval_minutes": interval_minutes},
        )

    def lease_local_agent_jobs(
        self,
        *,
        device: Mapping[str, Any],
        limit: int = 5,
        lease_seconds: int = 60,
        wait_seconds: int = 0,
        lane: str | None = None,
    ) -> dict[str, Any]:
        """Lease this device's due jobs of ``lane``, or of either lane without one; ``device`` is its device report."""
        body: dict[str, Any] = {
            "limit": limit,
            "lease_seconds": lease_seconds,
            "wait_seconds": wait_seconds,
            "device": dict(device),
        }
        if lane is not None:
            body["lane"] = lane
        return self._host_json("POST", "/api/cloud/local-agent/jobs/lease", body)

    def get_local_agent_status(self) -> dict[str, Any]:
        """Return the authenticated user's devices as the server last heard from each."""
        return self._host_json("GET", "/api/cloud/local-agent/status", None)

    def heartbeat_local_agent_job(
        self,
        job_id: str,
        *,
        attempt_count: int,
        device: Mapping[str, Any],
        lease_seconds: int = 60,
        progress: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "attempt_count": attempt_count,
            "lease_seconds": lease_seconds,
            "device": dict(device),
        }
        if progress is not None:
            from apive.sources.sync_progress import normalize_sync_progress_snapshot

            body["progress"] = normalize_sync_progress_snapshot(progress)
        return self._host_json(
            "POST",
            f"/api/cloud/local-agent/jobs/{quote(job_id, safe='')}/heartbeat",
            body,
        )

    def complete_local_agent_job(
        self,
        job_id: str,
        *,
        device_id: str,
        attempt_count: int,
        status: str,
        result: dict[str, Any],
        error: str | None = None,
    ) -> dict[str, Any]:
        """End the attempt this device, ``device_id``, holds."""
        body: dict[str, Any] = {
            "status": status,
            "attempt_count": attempt_count,
            "device_id": device_id,
            "result": result,
        }
        if error is not None:
            body["error"] = error
        return self._host_json(
            "POST",
            f"/api/cloud/local-agent/jobs/{quote(job_id, safe='')}/complete",
            body,
        )

    def list_workspaces(self) -> dict[str, Any]:
        """List the workspaces the caller can select; this control-plane call takes no workspace."""
        return self._http_json("GET", self.target.resource_url("/workspaces"), None)

    def get_jira_session(self, base_url: str) -> dict[str, Any]:
        return self._resource_json("GET", f"/auth/jira-session?base_url={quote(base_url, safe='')}", None)

    def list_jira_origins(self) -> dict[str, Any]:
        return self._resource_json("GET", "/auth/jira-origins", None)

    def upload_browser_session(
        self, *, provider: str, base_url: str, cookie_header: str, browser: str | None = None
    ) -> dict[str, Any]:
        """Store a server Source's browser session of ``provider`` on the server, which checks it."""
        return self._resource_json(
            "POST",
            f"/auth/{quote(provider, safe='')}-session",
            {"base_url": base_url, "cookie_header": cookie_header, "browser": browser},
        )

    def upload_jira_session(
        self, *, base_url: str, cookie_header: str, browser: str | None = None,
        confirm_principal_change: bool = False,
    ) -> dict[str, Any]:
        return self._resource_json(
            "POST",
            "/auth/jira-session",
            {
                "base_url": base_url,
                "cookie_header": cookie_header,
                "browser": browser,
                "confirm_principal_change": confirm_principal_change,
            },
        )

    def forget_jira_session(self, base_url: str) -> dict[str, Any]:
        return self._resource_json("DELETE", f"/auth/jira-session?base_url={quote(base_url, safe='')}", None)

    def mark_jira_session_expired(self, *, base_url: str, error: str) -> dict[str, Any]:
        return self._resource_json("POST", "/auth/jira-session/expire", {"base_url": base_url, "error": error})

    def health(self) -> dict[str, Any]:
        return self._http_json("GET", self._origin_url(self.target.health_path), None)

    def read_document(
        self,
        *,
        id: str | None = None,
        url: str | None = None,
        offset: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Read a stored document as the MCP tool of the same name does, by reference or provider address."""
        args = {"id": id, "url": url, "offset": offset, "limit": limit}
        return self._tool(read_document, {key: value for key, value in args.items() if value is not None})

    def get_attachment(self, *, id: str) -> dict[str, Any]:
        """Save an image or file stored with a document on this machine, by an id a result listed it under."""
        return self._tool(partial(get_attachment, shows_images=False), {"id": id})

    def _tool(self, tool: Callable[[dict[str, Any], Any], dict[str, Any]], args: dict[str, Any]) -> dict[str, Any]:
        try:
            return tool(args, _DocumentApi(self))
        except ToolError as exc:
            return exc.payload()
        except ValueError as exc:
            return {"error": str(exc)}

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        return headers

    def _open_source(self) -> bool:
        return self.target.edition is Edition.OSS

    def _memory_json(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        """Call a route of the Memory module, which an open-source server does not have."""
        if self._open_source():
            return _memory_unavailable()
        return self._resource_json(method, path, body)

    def request_timeout(self, body_bytes: int) -> float:
        """Seconds a request may take: the client's timeout, plus time to send its body at the slowest upload rate."""

        return self.timeout_seconds + body_bytes / MIN_UPLOAD_BYTES_PER_SECOND

    def _resource_json(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        return self._http_json(method, self._resource_url(path), body)

    def _host_json(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        return self._http_json(method, self._host_url(path), body)

    def _http_json(self, method: str, url: str, body: dict[str, Any] | None) -> dict[str, Any]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        return self._request_json(method, url, data, self._headers(json_body=body is not None))

    def _request_json(
        self, method: str, url: str, data: bytes | None, headers: dict[str, str]
    ) -> dict[str, Any]:
        timeout = self.request_timeout(len(data) if data else 0)
        try:
            if self._session is None:
                request = Request(url, data=data, headers=headers, method=method)
                with build_opener(NoRedirectHandler).open(request, timeout=timeout) as response:
                    raw = response.read()
            else:
                # Explicit requests carry only this call's credentials, never response cookies.
                outgoing = httpx.Request(
                    method, url, headers=headers, content=data, extensions={"timeout": httpx.Timeout(timeout).as_dict()}
                )
                with closing(self._session.send(outgoing, stream=True, follow_redirects=False)) as response:
                    if not response.is_success:
                        raw = next(response.iter_bytes(chunk_size=ERROR_BODY_MAX_BYTES), b"")
                        return _api_error(response.status_code, raw)
                    raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
        except HTTPError as exc:
            with exc:
                return _api_error(exc.code, exc.read(ERROR_BODY_MAX_BYTES))
        except (OSError, URLError, httpx.HTTPError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return {
                "error": API_UNAVAILABLE_ERROR,
                "api_url": url,
                "detail": str(exc),
            }


class _DocumentApi:
    """The requests ``read_document`` and ``get_attachment`` make, through a client's own target, token and workspace."""

    def __init__(self, client: ToolClient) -> None:
        self._client = client

    def json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = Request(
            self._client._resource_url(path),
            data=data,
            headers=self._client._headers(json_body=body is not None),
            method=method,
        )
        try:
            with build_opener(NoRedirectHandler).open(request, timeout=self._client.timeout_seconds) as response:
                return read_json_response(response)
        except HTTPError as exc:
            raise http_tool_error(exc) from exc
        except (OSError, URLError, HTTPException, json.JSONDecodeError) as exc:
            raise unavailable_error(exc) from exc

    def open(self, path: str) -> Any:
        request = Request(self._client._resource_url(path), headers=self._client._headers(), method="GET")
        return build_opener(NoRedirectHandler).open(request, timeout=self._client.timeout_seconds)


def _api_error(status: int, data: bytes) -> dict[str, Any]:
    """Describe one HTTP error response with its machine-readable code.

    Services report a code either at the top level of the body (workspace
    routing) or inside a structured ``detail`` object (route errors). Both are
    surfaced as ``code``; ``detail`` keeps the parsed value, and any other
    top-level fields, such as selectable ``workspace_ids``, are carried through.
    """
    error = "Apive API request failed"
    raw = data.decode("utf-8", errors="replace")
    try:
        body = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        body = None
    if not isinstance(body, dict):
        return {"error": error, "status_code": status, "code": None, "detail": raw[:ERROR_TEXT_MAX_CHARS]}
    detail = body["detail"] if "detail" in body else body.get("error")
    code = body.get("code")
    if not isinstance(code, str) and isinstance(detail, dict):
        code = detail.get("code")
    extras = {key: value for key, value in body.items() if key not in {"code", "detail", "error", "status_code"}}
    return {
        **extras,
        "error": error,
        "status_code": status,
        "code": code if isinstance(code, str) else None,
        "detail": detail,
    }


def _memory_unavailable() -> dict[str, Any]:
    return {"error": MEMORY_UNAVAILABLE_ERROR, "code": MEMORY_UNAVAILABLE_CODE}
