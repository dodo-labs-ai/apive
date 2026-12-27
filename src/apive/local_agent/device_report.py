"""The device report: what a daemon tells the server about its device with every lease and job heartbeat.

Each installation of the daemon is one **device**, with an id and a name that
``apive setup`` gives it (:mod:`apive.local_agent.device_identity`).
The report also names the Apive version the device runs, the acquisition
contract of each document type its code declares, and, for each Source the
device executes, whether it is ready to run it (ADR 0058): it holds the
Source's credentials and finds each of its type's device locations, and
which token it runs the Source with. The server keeps the latest report of each device and routes a
``document_acquisition`` job only to the Source's execution device, while its
report names the Source ready and its contract for the type equals the
server's.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Literal, TypedDict

__all__ = [
    "DEVICE_ID_MAX_CHARS",
    "DEVICE_LOCATION_PATH_MAX_CHARS",
    "DEVICE_NAME_MAX_CHARS",
    "DEVICE_REPORT_MAX_SOURCES",
    "DEVICE_VERSION_MAX_CHARS",
    "LOCAL_AGENT_DEVICE_STALE_SECONDS",
    "ChromeStatus",
    "DeviceBrowserCapability",
    "DeviceBrowserStatus",
    "DeviceReport",
    "DeviceSourceReadiness",
    "LocalAgentDevice",
    "NOT_READY_CREDENTIAL",
    "NOT_READY_LOCATION",
    "READY",
    "REFUSING_STATUSES",
    "NotReadyReason",
    "SourceToken",
    "declared_acquisition_contracts",
    "this_device_report",
    "reported_device",
    "status_timestamp",
]

DEVICE_ID_MAX_CHARS = 128
DEVICE_NAME_MAX_CHARS = 200
DEVICE_VERSION_MAX_CHARS = 64
LOCAL_AGENT_DEVICE_STALE_SECONDS = 90
"""How long a device stays online after its latest report; the daemon reports with every lease and heartbeat."""
DEVICE_REPORT_MAX_SOURCES = 1_000
"""The most device Sources one report names."""
DEVICE_LOCATION_PATH_MAX_CHARS = 4_096
DEVICE_SITE_MAX_CHARS = 2_048
NOT_READY_CREDENTIAL = "credential"
NOT_READY_LOCATION = "location"
TOKEN_SCOPES = ("site", "source")
SITE_TOKEN_CHECKS = ("accepted", "refused", "pending")
REFUSING_STATUSES = frozenset({401, 403, 404})
"""The answers that refuse a credential for a configuration: not accepted (401), not allowed (403), or the
resource the configuration names is not visible with it (404, as GitHub answers for a private repository)."""


def declared_acquisition_contracts() -> dict[str, int]:
    """The acquisition contract of each registered document type, as this installation's code declares it.

    The server's are the contracts it interprets under; a device's are the
    contracts it acquires under.
    """

    from apive.source_types import registered_source_types

    return {
        descriptor.source_type: descriptor.acquisition_contract
        for descriptor in registered_source_types()
        if descriptor.acquisition_contract is not None
    }


@dataclass(frozen=True, slots=True)
class NotReadyReason:
    """Why a device cannot run a Source yet.

    ``credential``: it holds no value for a secret field the configuration
    shows, or no browser session for a configuration that signs in with one.
    ``location``: the folder at the type's device location ``field`` is
    missing or unreadable at ``path``.
    """

    kind: Literal["credential", "location"]
    field: str | None = None
    path: str | None = None

    def __post_init__(self) -> None:
        if self.kind == NOT_READY_CREDENTIAL:
            if self.field is not None or self.path is not None:
                raise ValueError("a missing credential names no field or path")
        elif self.kind == NOT_READY_LOCATION:
            if not isinstance(self.field, str) or not self.field or not isinstance(self.path, str):
                raise ValueError("a missing device location names its field and the path the device did not find")
            if len(self.field) > DEVICE_NAME_MAX_CHARS or len(self.path) > DEVICE_LOCATION_PATH_MAX_CHARS:
                raise ValueError("a missing device location's field or path is too long")
        else:
            raise ValueError("a Source is not ready for a missing credential or a missing device location")

    def to_payload(self) -> dict[str, Any]:
        if self.kind == NOT_READY_CREDENTIAL:
            return {"kind": self.kind}
        return {"kind": self.kind, "field": self.field, "path": self.path}

    @classmethod
    def from_payload(cls, payload: object) -> NotReadyReason:
        if not isinstance(payload, Mapping):
            raise ValueError("a not-ready reason is an object")
        return cls(kind=payload.get("kind"), field=payload.get("field"), path=payload.get("path"))  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class SourceToken:
    """The token a device runs a Source with: its own (``source``), or its site's (``site``).

    For a site's token, ``site`` is the site's key (the type and origin, as
    ``jira https://jira.example.com``) and ``check`` whether the token has
    signed in with this Source's configuration: ``accepted``, ``refused``,
    or ``pending`` until the device has an answer. ``refused_status`` is the
    provider's answer when it refused the token for this Source: 401 (not
    accepted), 403 (not allowed) or 404 (what the Source reads is not visible
    with it), or ``None`` when the device did not record one.
    """

    scope: Literal["site", "source"]
    site: str | None = None
    check: Literal["accepted", "refused", "pending"] | None = None
    refused_status: int | None = None

    def __post_init__(self) -> None:
        if self.scope == "source":
            if self.site is not None or self.check is not None:
                raise ValueError("a Source's own token names no site or check")
        elif self.scope == "site":
            if not isinstance(self.site, str) or len(self.site) > DEVICE_SITE_MAX_CHARS:
                raise ValueError("a site's token names its site")
            source_type, _, origin = self.site.partition(" ")
            if not source_type or not origin:
                raise ValueError("a site's token names its site as its type and origin")
            if self.check not in SITE_TOKEN_CHECKS:
                raise ValueError(f"a site's token check is one of {', '.join(SITE_TOKEN_CHECKS)}")
        else:
            raise ValueError(f"a token's scope is one of {', '.join(TOKEN_SCOPES)}")
        if self.refused_status is not None:
            if self.refused_status not in REFUSING_STATUSES:
                raise ValueError(f"a refusal's status is one of {', '.join(map(str, sorted(REFUSING_STATUSES)))}")
            if self.scope == "site" and self.check != "refused":
                raise ValueError("a site's token names a refusal's status only when refused")

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = (
            {"scope": self.scope}
            if self.scope == "source"
            else {"scope": self.scope, "site": self.site, "check": self.check}
        )
        if self.refused_status is not None:
            payload["refused_status"] = self.refused_status
        return payload

    @classmethod
    def from_payload(cls, payload: object) -> SourceToken:
        if not isinstance(payload, Mapping):
            raise ValueError("a Source's token is an object")
        status = payload.get("refused_status")
        return cls(
            scope=payload.get("scope"),  # type: ignore[arg-type]
            site=payload.get("site"),
            check=payload.get("check"),  # type: ignore[arg-type]
            refused_status=status if status in REFUSING_STATUSES and not isinstance(status, bool) else None,
        )


@dataclass(frozen=True, slots=True)
class DeviceSourceReadiness:
    """Whether a device is ready to run one Source it executes: ready without reasons, else not ready with them.

    ``token`` is the token the device runs it with, or ``None`` when it holds
    none for it.
    """

    reasons: tuple[NotReadyReason, ...] = ()
    token: SourceToken | None = None

    @property
    def ready(self) -> bool:
        return not self.reasons

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ready": self.ready, "reasons": [reason.to_payload() for reason in self.reasons]}
        if self.token is not None:
            payload["token"] = self.token.to_payload()
        return payload

    @classmethod
    def from_payload(cls, payload: object) -> DeviceSourceReadiness:
        if not isinstance(payload, Mapping) or not isinstance(payload.get("reasons"), list | tuple):
            raise ValueError("a Source's readiness on a device holds its reasons")
        token = payload.get("token")
        readiness = cls(
            reasons=tuple(NotReadyReason.from_payload(reason) for reason in payload["reasons"]),
            token=SourceToken.from_payload(token) if token is not None else None,
        )
        if payload.get("ready") is not readiness.ready:
            raise ValueError("a Source is ready on a device exactly when no reason holds it back")
        return readiness


READY = DeviceSourceReadiness()

ChromeStatus = Literal["available", "not_found", "invalid_path"]


class DeviceBrowserStatus(TypedDict):
    playwright: bool
    cookie_reader: bool
    chrome: ChromeStatus


@dataclass(frozen=True, slots=True)
class DeviceBrowserCapability:
    playwright: bool
    cookie_reader: bool
    chrome: ChromeStatus

    @classmethod
    def from_payload(cls, payload: object) -> DeviceBrowserCapability:
        if not isinstance(payload, Mapping):
            raise ValueError("browser capability must be an object")
        playwright, reader, chrome = payload.get("playwright"), payload.get("cookie_reader"), payload.get("chrome")
        if type(playwright) is not bool or type(reader) is not bool:
            raise ValueError("playwright and cookie_reader must be booleans")
        if chrome not in ("available", "not_found", "invalid_path"):
            raise ValueError("invalid Chrome status")
        return cls(playwright, reader, chrome)

    def to_payload(self) -> DeviceBrowserStatus:
        return {"playwright": self.playwright, "cookie_reader": self.cookie_reader, "chrome": self.chrome}

    @property
    def can_renew_teams(self) -> bool:
        return self.playwright and self.chrome == "available"

    @property
    def can_capture_jira_persistent(self) -> bool:
        return self.playwright and self.chrome == "available"

    @property
    def can_read_jira_system_cookies(self) -> bool:
        return self.cookie_reader

    @property
    def can_capture_jira_browser(self) -> bool:
        return self.can_capture_jira_persistent or self.can_read_jira_system_cookies

    @property
    def packages_installed(self) -> bool:
        return self.playwright and self.cookie_reader

    @property
    def complete(self) -> bool:
        return self.packages_installed and self.chrome == "available"


@dataclass(frozen=True, slots=True)
class DeviceReport:
    """One device's report: who it is, what it runs, and whether it is ready for each Source it executes.

    ``acquisition_contracts`` maps each document type to the contract the
    device's code declares for it, and ``sources`` maps each Source the device
    executes, as its latest lease answer named them, to its readiness there.
    """

    device_id: str
    name: str
    version: str
    acquisition_contracts: Mapping[str, int]
    sources: Mapping[str, DeviceSourceReadiness]
    browser: DeviceBrowserCapability | None = None

    def __post_init__(self) -> None:
        for field, value, bound in (
            ("device_id", self.device_id, DEVICE_ID_MAX_CHARS),
            ("name", self.name, DEVICE_NAME_MAX_CHARS),
            ("version", self.version, DEVICE_VERSION_MAX_CHARS),
        ):
            if not isinstance(value, str) or not value.strip() or len(value) > bound:
                raise ValueError(f"a device report's {field} is a non-empty string of at most {bound} characters")
        if self.browser is not None and not isinstance(self.browser, DeviceBrowserCapability):
            raise ValueError("a device browser report must be a browser capability")
        contracts = dict(self.acquisition_contracts)
        if not all(
            isinstance(source_type, str) and isinstance(contract, int) and not isinstance(contract, bool)
            for source_type, contract in contracts.items()
        ):
            raise ValueError("a device report maps each document type to an integer acquisition contract")
        sources = dict(self.sources)
        if len(sources) > DEVICE_REPORT_MAX_SOURCES or not all(
            isinstance(source_id, str) and source_id and isinstance(readiness, DeviceSourceReadiness)
            for source_id, readiness in sources.items()
        ):
            raise ValueError(f"a device report names at most {DEVICE_REPORT_MAX_SOURCES} Sources by id")
        object.__setattr__(self, "acquisition_contracts", MappingProxyType(contracts))
        object.__setattr__(self, "sources", MappingProxyType(sources))

    def acquires(self, source_type: str, server_contracts: Mapping[str, int]) -> bool:
        """Whether the device acquires this document type under the server's contract for it."""

        contract = self.acquisition_contracts.get(source_type)
        return contract is not None and contract == server_contracts.get(source_type)

    def ready_source_ids(self) -> frozenset[str]:
        """The Sources the device reports ready to run."""

        return frozenset(source_id for source_id, readiness in self.sources.items() if readiness.ready)

    def site_token_users(self) -> dict[str, frozenset[str]]:
        """The Sources that use each site's token the device keeps, by site key.

        A Source uses its site's token while the report names that token for
        it and its check is not ``refused``: ``accepted``, or ``pending``
        until the device has the provider's answer. A site has an entry while
        at least one Source uses its token; the device may still keep a token
        every Source was refused for, which no entry shows.
        """

        users: dict[str, set[str]] = {}
        for source_id, readiness in self.sources.items():
            token = readiness.token
            if token is not None and token.scope == "site" and token.site is not None and token.check != "refused":
                users.setdefault(token.site, set()).add(source_id)
        return {site: frozenset(source_ids) for site, source_ids in users.items()}

    def to_payload(self) -> dict[str, Any]:
        return {
            "browser": self.browser.to_payload() if self.browser else None,
            "device_id": self.device_id,
            "name": self.name,
            "version": self.version,
            "acquisition_contracts": dict(sorted(self.acquisition_contracts.items())),
            "sources": {source_id: self.sources[source_id].to_payload() for source_id in sorted(self.sources)},
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> DeviceReport:
        contracts = payload.get("acquisition_contracts")
        sources = payload.get("sources")
        if not isinstance(contracts, Mapping) or not isinstance(sources, Mapping):
            raise ValueError("a device report holds its acquisition contracts and its readiness per Source")
        if len(sources) > DEVICE_REPORT_MAX_SOURCES:
            raise ValueError(f"a device report names at most {DEVICE_REPORT_MAX_SOURCES} Sources by id")
        return cls(
            device_id=payload.get("device_id"),  # type: ignore[arg-type]
            name=payload.get("name"),  # type: ignore[arg-type]
            version=payload.get("version"),  # type: ignore[arg-type]
            acquisition_contracts=dict(contracts),
            browser=DeviceBrowserCapability.from_payload(payload["browser"])
            if payload.get("browser") is not None
            else None,
            sources={
                str(source_id): DeviceSourceReadiness.from_payload(readiness)
                for source_id, readiness in sources.items()
            },
        )


def this_device_report(device_id: str, name: str, sources: Mapping[str, DeviceSourceReadiness]) -> DeviceReport:
    """This installation's report: its identity, its Apive version, the contracts its code declares and ``sources``."""

    from apive.auth.browser_preflight import browser_capability
    from apive.release import installed_version

    return DeviceReport(
        device_id=device_id,
        name=name,
        version=installed_version(),
        browser=browser_capability(),
        acquisition_contracts=declared_acquisition_contracts(),
        sources=sources,
    )


@dataclass(frozen=True, slots=True)
class LocalAgentDevice:
    """A device of one user, as its latest report left it, and when the server received that report."""

    user_id: str
    report: DeviceReport
    last_seen_at: datetime


def status_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def reported_device(status: Mapping[str, Any], device_id: str) -> dict[str, Any] | None:
    """One device of a ``/local-agent/status`` answer, by id."""
    for device in status.get("devices") or ():
        if isinstance(device, Mapping) and device.get("device_id") == device_id:
            return dict(device)
    return None
