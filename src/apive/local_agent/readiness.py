"""Provider-neutral readiness exposed for local source connections."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal, NotRequired, TypedDict

from apive.local_agent.device_credentials import CredentialSite
from apive.local_agent.device_report import NOT_READY_CREDENTIAL, DeviceBrowserStatus, DeviceReport, LocalAgentDevice


class BrowserSessionStatus(TypedDict, total=False):
    status: str
    principal_changed: bool


SourceConnectionState = Literal["ready", "action_required"]
SourceConnectionReason = Literal["authentication", "configuration", "identity_conflict"]


class SourceConnectionStatus(TypedDict):
    state: SourceConnectionState
    reason: NotRequired[SourceConnectionReason | None]


def connection_status_from_browser_session(
    session: BrowserSessionStatus,
) -> SourceConnectionStatus:
    """Translate provider-specific browser auth into the shared source contract."""
    if session.get("principal_changed"):
        return {"state": "action_required", "reason": "identity_conflict"}
    if session.get("status") == "active":
        return {"state": "ready", "reason": None}
    return {"state": "action_required", "reason": "authentication"}


LOCAL_AGENT_DEVICE_STALE_SECONDS = 90
"""How long a device stays online after its latest report; the daemon reports with every lease and heartbeat."""

DeviceState = Literal["online", "offline", "update_required"]
DeviceCredential = Literal["secret", "browser_session"]
"""How a device Source's credential reaches its device: a secret the owner enters sealed to the device in the
admin UI, or a browser session a ``credential_check`` job captures."""


class SourceNotReadyReason(TypedDict):
    """Why the execution device cannot run the Source yet: a missing credential, or a missing device location."""

    kind: Literal["credential", "location"]
    field: NotRequired[str]
    path: NotRequired[str]


class TokenSharingSource(TypedDict):
    id: str
    name: str


class SourceTokenInUse(TypedDict):
    """The token the execution device runs a device Source with, as its latest report names it (design §10.7).

    ``scope`` is ``site`` for the site's token or ``source`` for the Source's
    own; ``check`` says, for the site's, whether it has signed in with this
    Source's configuration. ``shared_with`` names the other Sources the
    viewer sees that use the site's token, by name, and ``other_sources``
    counts the rest, such as Sources of other workspaces: for the Source's
    own token too, as the Sources a token stored for the site would change.
    A Source uses it unless the token was refused for it; ``refused_status``
    is then the provider's answer (401, 403 or 404), when the device
    recorded one.
    """

    scope: Literal["site", "source"]
    check: Literal["accepted", "refused", "pending"] | None
    refused_status: int | None
    shared_with: list[TokenSharingSource]
    other_sources: int


class TeamsBrowserSummary(TypedDict):
    online: int
    capable: int
    missing_playwright: int
    missing_chrome: int
    unknown: int


def teams_browser_summary(devices: Sequence[LocalAgentDevice], now: datetime) -> TeamsBrowserSummary:
    summary = TeamsBrowserSummary(online=0, capable=0, missing_playwright=0, missing_chrome=0, unknown=0)
    for device in devices:
        if (now - device.last_seen_at).total_seconds() > LOCAL_AGENT_DEVICE_STALE_SECONDS:
            continue
        summary["online"] += 1
        browser = device.report.browser
        if browser is None:
            summary["unknown"] += 1
        elif not browser.playwright:
            summary["missing_playwright"] += 1
        elif not browser.can_renew_teams:
            summary["missing_chrome"] += 1
        else:
            summary["capable"] += 1
    return summary


class SourceExecutionDevice(TypedDict):
    """The execution device of a device Source, as the source API exposes it (design §10.7).

    ``name`` and ``not_ready`` are shown only to the Source's execution
    owner, and are ``None`` and empty for any other viewer.
    ``installed_version`` is the Apive version of the device's latest
    report, and ``required_version`` the server's, which ``apive upgrade``
    installs. ``credential`` says how the Source's credential reaches the
    device; ``token`` is the token the device runs it with, and ``not_ready``
    what the device's latest report says it lacks. The site whose token it
    may share is the Source's own ``execution.credential_site``, whatever
    runs it.
    """

    id: str
    name: str | None
    browser: DeviceBrowserStatus | None
    state: DeviceState
    installed_version: str
    required_version: str
    credential: DeviceCredential
    token: SourceTokenInUse | None
    not_ready: list[SourceNotReadyReason]


def device_source_readiness(
    *,
    source_id: str,
    source_type: str,
    execution_device_id: str | None,
    devices: Sequence[LocalAgentDevice],
    server_contracts: Mapping[str, int],
    server_version: str,
    now: datetime,
    reveal_device: bool,
    credential: DeviceCredential,
    credential_site: str | None,
    source_names: Mapping[str, str],
) -> tuple[SourceExecutionDevice | None, SourceConnectionStatus | None]:
    """Device and connection readiness of a device Source from its execution device's latest report.

    A Source without an execution device, or whose device its owner no
    longer has, has no device and needs its owner to choose one
    (``configuration``). Otherwise the device is offline without a recent
    report, ``update_required`` while its acquisition contract for the type
    differs from the server's, and online else. Its report says whether it is
    ready for the Source: a missing credential needs a sign-in
    (``authentication``), a missing device location a finished setup
    (``configuration``). Until its report names the Source at all, the
    connection is not observed yet and is ``None``, as it is while the
    device is still checking its site's token with the Source.

    ``credential_site`` is the Source's site
    (:func:`~apive.local_agent.credential_check.token_site`), whose token on
    the device its own token would change. ``source_names`` are the names of the
    Sources the viewer sees, by id, which name the Sources that share the
    device's token for this one.
    """

    device = next((device for device in devices if device.report.device_id == execution_device_id), None)
    if device is None:
        return None, {"state": "action_required", "reason": "configuration"}
    if (now - device.last_seen_at).total_seconds() > LOCAL_AGENT_DEVICE_STALE_SECONDS:
        state: DeviceState = "offline"
    elif not device.report.acquires(source_type, server_contracts):
        state = "update_required"
    else:
        state = "online"
    readiness = device.report.sources.get(source_id)
    connection: SourceConnectionStatus | None
    if readiness is None:
        connection = None
    elif readiness.ready:
        connection = {"state": "ready", "reason": None}
    elif (
        readiness.token is not None
        and readiness.token.check == "pending"
        and not any(reason.kind != NOT_READY_CREDENTIAL for reason in readiness.reasons)
    ):
        # The device is still checking its site's token with the Source: nothing for anyone to do yet.
        connection = None
    elif any(reason.kind == NOT_READY_CREDENTIAL for reason in readiness.reasons):
        connection = {"state": "action_required", "reason": "authentication"}
    else:
        connection = {"state": "action_required", "reason": "configuration"}
    not_ready: list[SourceNotReadyReason] = []
    if reveal_device and readiness is not None:
        for reason in readiness.reasons:
            entry: SourceNotReadyReason = {"kind": reason.kind}
            if reason.field is not None:
                entry["field"] = reason.field
            if reason.path is not None:
                entry["path"] = reason.path
            not_ready.append(entry)
    return (
        {
            "id": device.report.device_id,
            "name": device.report.name if reveal_device else None,
            "browser": device.report.browser.to_payload() if reveal_device and device.report.browser else None,
            "state": state,
            "installed_version": device.report.version,
            "required_version": server_version,
            "credential": credential,
            "token": (
                _token_in_use(source_id, source_type, credential_site, device, source_names) if reveal_device else None
            ),
            "not_ready": not_ready,
        },
        connection,
    )


def _token_in_use(
    source_id: str,
    source_type: str,
    credential_site: str | None,
    device: LocalAgentDevice,
    source_names: Mapping[str, str],
) -> SourceTokenInUse | None:
    readiness = device.report.sources.get(source_id)
    token = readiness.token if readiness is not None else None
    if token is None:
        return None
    site = token.site if token.scope == "site" else None
    if site is None and credential_site is not None:
        site = CredentialSite(source_type=source_type, origin=credential_site).key
    users = device.report.site_token_users().get(site, frozenset()) if site is not None else frozenset()
    sharing = users - {source_id}
    shown = sorted(
        ({"id": other_id, "name": source_names[other_id]} for other_id in sharing if other_id in source_names),
        key=lambda entry: (entry["name"].casefold(), entry["id"]),
    )
    return {
        "scope": token.scope,
        "check": token.check,
        "refused_status": token.refused_status,
        "shared_with": shown,
        "other_sources": len(sharing) - len(shown),
    }


class DeviceSiteToken(TypedDict):
    """A site's token a device keeps, as its latest report shows it in use (design §10.4).

    ``source_type`` and ``origin`` name the site as the report does, and
    ``sources`` counts the Sources on the device that use the token, in
    every workspace: each whose check is not ``refused``.
    """

    source_type: str
    origin: str
    sources: int


def device_site_tokens(report: DeviceReport) -> list[DeviceSiteToken]:
    """The site tokens the device's latest report shows in use, by site, with how many Sources use each."""

    tokens: list[DeviceSiteToken] = []
    for key, users in sorted(report.site_token_users().items()):
        site = CredentialSite.from_key(key)
        tokens.append({"source_type": site.source_type, "origin": site.origin, "sources": len(users)})
    return tokens
