"""The provider credentials a device holds for its device Sources (ADR 0058).

Each secret lives in the operating-system keyring. A token belongs to a
**site**, a type at one origin (:func:`credential_site`): the device Sources
of that type at that origin share it, so its owner enters it once. A Source
may have a token of its own, for another account, which it then uses whole
instead of its site's; a type that declares no site holds every token per
Source. Every token is kept with the site it was entered for and serves only
a configuration of that site. The keyring cannot be listed, so an index beside
the daemon configuration names the fields held for each site and Source, never
their values.

A token that signs in at a site need not reach every Source there, as a
GitHub fine-grained token reaches only the repositories it names, so a site's
token serves a Source only once it has signed in with that Source's
configuration. The index records, beside each site's token, the Sources it
serves and those it was refused for; storing a new token for the site starts
both lists again from the Source it was entered for
(:class:`apive.local_agent.credential_check.SiteTokenChecks` checks the
rest). Each stored token has an id of its own, so the answer of a check made
with a token another process has since replaced is dropped.

A token can stop working after it was accepted, as one that expires does,
and a type whose token is optional, such as GitHub repository, runs with none
until a provider asks for one. So a sign-in the provider refuses is recorded
against the credential the Source ran with (:class:`CredentialInUse`): its
site's token, as above, its own token, or no token at all. A refused credential
is not held, so the Source waits for its owner to enter a token, and a new one
clears the refusal because it is another credential. The index keeps the
provider's answer with each refusal (401, 403 or 404), which the device report
carries, so the owner reads why, as a 404 says the token cannot see what the
Source reads.

A device can serve more than one Apive server, each with its own Sources,
so everything it holds belongs to the server it holds it for: the index keeps
one entry per server's API origin, and every keyring account starts with that
origin. A store is opened for one server (:func:`device_credentials`); the
daemon releases, on that server's lease answers, only what it holds for it
(:meth:`DeviceCredentialStore.keep_only`).

A browser session lives in the keyring per server, provider and origin,
because one sign-in serves every Source of that site. The index names the
session each Source signs in with, whichever of them its owner signed in from,
so the session is deleted together with the last Source that uses it. The device's Gene reads a Source's secrets and
session from here (:meth:`DeviceCredentialStore.gene_config`), and the
session is checked against the provider before each run
(:meth:`DeviceCredentialStore.check_browser_session`), on the device, never on the server.

The owner enters a token in the admin UI, sealed to the device
(:mod:`apive.local_agent.sealed_entry`); the daemon stores it only once
the provider accepts it. The index holds every server's entry, and the daemon
of each target, or a run of ``apive adapter daemon once``, may change it at the
same time from its own process, so each change holds an exclusive lock on a
file beside it, with the operating system's own file lock: ``flock`` on macOS
and Linux, ``msvcrt.locking`` on Windows.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from apive.local_agent.device_report import SourceToken
from apive.local_agent.service import SecretStore
from apive.paths import resolve_paths
from apive.private_file import lock_exclusively as _lock_exclusively


__all__ = [
    "DEVICE_CREDENTIALS_KEYRING_SERVICE",
    "DEVICE_SESSIONS_KEYRING_SERVICE",
    "SIGN_IN_INSTRUCTION",
    "TOKEN_INSTRUCTION",
    "CredentialInUse",
    "CredentialSite",
    "DeviceCredentialStore",
    "SiteTokenCheck",
    "SiteTokenUse",
    "DeviceCredentialsMissing",
    "credential_site",
    "device_credentials",
    "device_credentials_path",
]

# The keyring entries already on users' computers carry these service names.
DEVICE_CREDENTIALS_KEYRING_SERVICE = "memforge-device-source"
DEVICE_SESSIONS_KEYRING_SERVICE = "memforge-device-session"
DEVICE_CREDENTIALS_FILENAME = "device-credentials.json"
DEVICE_CREDENTIALS_VERSION = 1
# What the owner does for a device Source whose credential the device lacks, as `apive daemon status` says it.
SIGN_IN_INSTRUCTION = "Sign in from the Source's Configure page in Apive"
TOKEN_INSTRUCTION = "Enter the token in the Source's Configure page in Apive"


def _status(value: object) -> int | None:
    """A refusal's recorded HTTP status, or ``None`` for an index written before statuses were kept."""

    return value if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599 else None


def _statuses(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {str(source_id): status for source_id, raw in value.items() if (status := _status(raw)) is not None}


def device_credentials_path() -> Path:
    """Where this installation keeps its credential index: beside the daemon service configuration."""

    return resolve_paths().device_credentials_path


def device_credentials(server: str) -> DeviceCredentialStore:
    """What this installation holds for the server at the API origin ``server``."""

    return DeviceCredentialStore(device_credentials_path(), server=server)


@dataclass(frozen=True, slots=True)
class CredentialSite:
    """The site a token belongs to: a type at one origin, so one product's token never serves another's."""

    source_type: str
    origin: str

    @property
    def key(self) -> str:
        return f"{self.source_type} {self.origin}"

    @classmethod
    def from_key(cls, key: str) -> CredentialSite:
        source_type, _, origin = key.partition(" ")
        if not source_type or not origin:
            raise ValueError(f"Invalid credential site: {key!r}")
        return cls(source_type=source_type, origin=origin)


def credential_site(source_type: str, config: Mapping[str, Any]) -> CredentialSite | None:
    """The site whose token the Source's configuration uses, or ``None`` when the type holds tokens per Source.

    That is the origin of the URL in the type's ``credential_site_field``,
    with the scheme and host in lower case and a default port left out. A
    configuration without a usable URL there has no site.
    """

    from apive.source_types import source_type_descriptor

    descriptor = source_type_descriptor(source_type)
    site_field = descriptor.credential_site_field if descriptor is not None else None
    if site_field is None:
        return None
    try:
        parsed = urlsplit(str(config.get(site_field) or "").strip())
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    default_port = {"http": 80, "https": 443}[scheme]
    origin = f"{scheme}://{host}" if port in {None, default_port} else f"{scheme}://{host}:{port}"
    return CredentialSite(source_type=source_type, origin=origin)


class DeviceCredentialsMissing(RuntimeError):
    """This device holds no credential the Source's configuration needs.

    It never passes by itself: the owner enters the token or signs in again.
    """

    retryable = False


@dataclass(frozen=True, slots=True)
class CredentialInUse:
    """The token a device Source runs with: its site's (``site``), its own (``source``), or ``none``.

    ``token_id`` is the stored token's id, empty for no token, and ``site``
    the site its configuration names. A refusal is recorded only while the
    Source still runs with this credential.
    """

    scope: Literal["site", "source", "none"]
    token_id: str
    site: CredentialSite | None

    @property
    def refusal(self) -> str:
        """How the index names this credential when a Source's own token or no token is refused."""

        return f"{self.scope}:{self.token_id}"


@dataclass(frozen=True, slots=True)
class _HeldSource:
    """What the index records for one Source.

    That is its own token's fields, site and id, the browser session it
    signs in with, and ``refused``, the :attr:`CredentialInUse.refusal` of its
    own token or of no token once the provider refused it, with
    ``refused_status``, the provider's answer.
    """

    fields: tuple[str, ...] = ()
    site: str | None = None
    session: str | None = None
    token_id: str = ""
    refused: str | None = None
    refused_status: int | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"fields": sorted(self.fields)}
        if self.site is not None:
            payload["site"] = self.site
        if self.session is not None:
            payload["session"] = self.session
        if self.token_id:
            payload["token_id"] = self.token_id
        if self.refused is not None:
            payload["refused"] = self.refused
        if self.refused_status is not None:
            payload["refused_status"] = self.refused_status
        return payload

    @property
    def empty(self) -> bool:
        return not self.fields and self.session is None and self.refused is None

    def own_token_for(self, site: CredentialSite | None) -> bool:
        """Whether the Source holds a token of its own entered for ``site``, the site its configuration names now."""

        return bool(self.fields) and self.site == (site.key if site is not None else None)


SiteTokenCheck = Literal["accepted", "refused", "pending"]
"""Whether a site's token has signed in with a Source's configuration: accepted, refused, or not answered yet."""


@dataclass(frozen=True, slots=True)
class SiteTokenUse:
    """A Source's use of its site's token: the site, the stored token's id, and the token's check for the Source.

    ``refused_status`` is the provider's answer to a refused check, when the device recorded it.
    """

    site: CredentialSite
    token_id: str
    check: SiteTokenCheck
    refused_status: int | None = None


@dataclass(frozen=True, slots=True)
class _HeldSite:
    """What the index records for one site's token: its fields, its id, and its checks by Source.

    ``refused_statuses`` keeps the provider's answer to each refused check, by Source.
    """

    fields: tuple[str, ...]
    token_id: str
    serves: frozenset[str] = frozenset()
    refused: frozenset[str] = frozenset()
    refused_statuses: Mapping[str, int] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "fields": sorted(self.fields),
            "token_id": self.token_id,
            "serves": sorted(self.serves),
            "refused": sorted(self.refused),
            "refused_statuses": dict(sorted(self.refused_statuses.items())),
        }

    def check_of(self, source_id: str) -> SiteTokenCheck:
        if source_id in self.serves:
            return "accepted"
        return "refused" if source_id in self.refused else "pending"

    def checked(self, source_id: str, *, accepted: bool, status: int | None = None) -> _HeldSite:
        serves, refused = self.serves - {source_id}, self.refused - {source_id}
        statuses = {key: value for key, value in self.refused_statuses.items() if key != source_id}
        if accepted:
            serves |= {source_id}
        else:
            refused |= {source_id}
            if status is not None:
                statuses[source_id] = status
        return replace(self, serves=serves, refused=refused, refused_statuses=statuses)

    def only_for(self, source_ids: frozenset[str]) -> _HeldSite:
        return replace(
            self,
            serves=self.serves & source_ids,
            refused=self.refused & source_ids,
            refused_statuses={key: value for key, value in self.refused_statuses.items() if key in source_ids},
        )


@dataclass(slots=True)
class _Held:
    """What the index records for one server: its Sources by id, and each site's token by site key."""

    sources: dict[str, _HeldSource] = field(default_factory=dict)
    sites: dict[str, _HeldSite] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.sources or self.sites)

    def to_payload(self) -> dict[str, Any]:
        return {
            "sources": {key: self.sources[key].to_payload() for key in sorted(self.sources)},
            "sites": {key: self.sites[key].to_payload() for key in sorted(self.sites)},
        }


class _CredentialOrder:
    """Orders the lease answers a daemon applies against its credential writes (ADR 0059).

    A daemon's two lanes lease at once, so an answer can arrive after a newer
    one, or after a setup job stored a credential the answer's Sources predate.
    One counter numbers both lease requests and credential writes. An answer is
    applied only when its request was numbered after the last applied answer's
    and after the last write, so it never releases a credential stored since it
    was asked for. The counter is read and moved only under the credential
    index's lock. ``changed`` is set by each write, and by the daemon once it
    has applied an answer's Sources.
    """

    def __init__(self) -> None:
        self._counter = 0
        self._last_write = 0
        self._last_applied = 0
        self.changed = threading.Event()

    def next_request(self) -> int:
        self._counter += 1
        return self._counter

    def wrote(self) -> None:
        self._counter += 1
        self._last_write = self._counter
        self.changed.set()

    def applies(self, request: int) -> bool:
        if request <= self._last_applied or request <= self._last_write:
            return False
        self._last_applied = request
        return True


_ORDER = _CredentialOrder()


def credential_changes() -> threading.Event:
    """Set when this process stores a credential or applies a lease answer; the token checker waits on it."""

    return _ORDER.changed


class DeviceCredentialStore:
    """The provider credentials the device holds for one server's Sources: values in the keyring, names in the index."""

    def __init__(self, path: Path, *, server: str, keyring_store: SecretStore | None = None) -> None:
        self.path = path
        self.server = server
        self._keyring = keyring_store

    @property
    def keyring(self) -> SecretStore:
        if self._keyring is None:
            import keyring

            self._keyring = keyring
        return self._keyring

    def _account(self, source_id: str, field_name: str) -> str:
        return f"{self.server}#{source_id}/{field_name}"

    def _site_account(self, site: CredentialSite, field_name: str) -> str:
        return f"{self.server}#{site.source_type}@{site.origin}/{field_name}"

    def _session_account(self, provider: str, origin: str) -> str:
        return f"{self.server}#{provider}:{origin}"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold the index's lock: a reader too, because Windows cannot replace a file another process has open."""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(self.path.with_name(f".{self.path.name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _lock_exclusively(handle)
            yield
        finally:
            os.close(handle)

    @contextmanager
    def _changing(self) -> Iterator[_Held]:
        """This server's entry in the index, held exclusively while the caller changes it, then written back."""

        with self._locked():
            servers = self._servers()
            held = servers.setdefault(self.server, _Held())
            yield held
            if not held:
                del servers[self.server]
            self._write_servers(servers)

    def _held(self) -> _Held:
        with self._locked():
            return self._servers().get(self.server, _Held())

    def _servers(self) -> dict[str, _Held]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Could not read the device credential index: {self.path}") from exc
        servers = payload.get("servers") if isinstance(payload, dict) else None
        if payload.get("version") != DEVICE_CREDENTIALS_VERSION or not isinstance(servers, dict):
            raise ValueError(f"Invalid device credential index: {self.path}")
        index: dict[str, _Held] = {}
        for server, entry in servers.items():
            sources = entry.get("sources") if isinstance(entry, dict) else None
            sites = entry.get("sites") if isinstance(entry, dict) else None
            if not isinstance(sources, dict) or not isinstance(sites, dict):
                raise ValueError(f"Invalid device credential index: {self.path}")
            held = _Held()
            for source_id, recorded in sources.items():
                if not isinstance(recorded, dict) or not isinstance(recorded.get("fields"), list):
                    raise ValueError(f"Invalid device credential index: {self.path}")
                session = recorded.get("session")
                site = recorded.get("site")
                refused = recorded.get("refused")
                refused_status = recorded.get("refused_status")
                held.sources[str(source_id)] = _HeldSource(
                    fields=tuple(str(name) for name in recorded["fields"]),
                    site=CredentialSite.from_key(str(site)).key if site is not None else None,
                    session=str(session) if session is not None else None,
                    token_id=str(recorded.get("token_id") or ""),
                    refused=str(refused) if refused is not None else None,
                    refused_status=_status(refused_status),
                )
            for key, recorded in sites.items():
                if (
                    not isinstance(recorded, dict)
                    or not all(isinstance(recorded.get(name), list) for name in ("fields", "serves", "refused"))
                    or not isinstance(recorded.get("token_id"), str)
                ):
                    raise ValueError(f"Invalid device credential index: {self.path}")
                held.sites[CredentialSite.from_key(str(key)).key] = _HeldSite(
                    fields=tuple(str(name) for name in recorded["fields"]),
                    token_id=recorded["token_id"],
                    serves=frozenset(str(source_id) for source_id in recorded["serves"]),
                    refused=frozenset(str(source_id) for source_id in recorded["refused"]),
                    refused_statuses=_statuses(recorded.get("refused_statuses")),
                )
            index[str(server)] = held
        return index

    @classmethod
    def keyring_accounts(cls, path: Path) -> Iterator[tuple[str, str]]:
        """Enumerate keyring references from an offline credential index, never their values."""
        for server, held in cls(path, server="")._servers().items():
            store = cls(path, server=server)
            for source_id, source in held.sources.items():
                for field_name in source.fields:
                    yield DEVICE_CREDENTIALS_KEYRING_SERVICE, store._account(source_id, field_name)
                if source.session:
                    if not source.session.startswith(f"{server}#"):
                        raise ValueError("Invalid session in the device credential index.")
                    yield DEVICE_SESSIONS_KEYRING_SERVICE, source.session
            for key, site in held.sites.items():
                for field_name in site.fields:
                    yield DEVICE_CREDENTIALS_KEYRING_SERVICE, store._site_account(CredentialSite.from_key(key), field_name)

    def _write_servers(self, servers: Mapping[str, _Held]) -> None:
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        body = {
            "version": DEVICE_CREDENTIALS_VERSION,
            "servers": {server: held.to_payload() for server, held in servers.items()},
        }
        try:
            temporary.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            temporary.chmod(0o600)
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def lease_request_number(self) -> int:
        """Number a lease request as it is sent, under the index's lock, so its answer can be ordered (ADR 0059)."""

        with self._locked():
            return _ORDER.next_request()

    def source_ids(self) -> frozenset[str]:
        """The Sources of this server this device keeps an entry for: a token of their own, a session, or a refusal."""

        return frozenset(self._held().sources)

    def set(self, source_id: str, secrets: Mapping[str, str], *, site: CredentialSite | None) -> None:
        """Hold exactly ``secrets`` as the Source's own token for ``site``, replacing what it held, its session included."""

        with self._changing() as held:
            previous = held.sources.get(source_id, _HeldSource())
            for name, value in secrets.items():
                self.keyring.set_password(DEVICE_CREDENTIALS_KEYRING_SERVICE, self._account(source_id, name), value)
            for name in set(previous.fields) - set(secrets):
                self._delete_secret(DEVICE_CREDENTIALS_KEYRING_SERVICE, self._account(source_id, name))
            held.sources[source_id] = _HeldSource(
                fields=tuple(secrets), site=site.key if site is not None else None, token_id=uuid.uuid4().hex
            )
            self._release_unused_session(held, previous.session)
            _ORDER.wrote()

    def set_site(self, site: CredentialSite, secrets: Mapping[str, str], *, source_id: str) -> None:
        """Hold exactly ``secrets`` as the site's token, entered for ``source_id``, which then keeps none of its own.

        The token signed in with ``source_id``'s configuration before it was
        stored, so it serves that Source; every other Source of the site waits
        for its own check.
        """

        with self._changing() as held:
            previous = held.sites.get(site.key, _HeldSite(fields=(), token_id=""))
            for name, value in secrets.items():
                self.keyring.set_password(DEVICE_CREDENTIALS_KEYRING_SERVICE, self._site_account(site, name), value)
            for name in set(previous.fields) - set(secrets):
                self._delete_secret(DEVICE_CREDENTIALS_KEYRING_SERVICE, self._site_account(site, name))
            held.sites[site.key] = _HeldSite(
                fields=tuple(secrets), token_id=uuid.uuid4().hex, serves=frozenset({source_id})
            )
            own = held.sources.pop(source_id, _HeldSource())
            for name in own.fields:
                self._delete_secret(DEVICE_CREDENTIALS_KEYRING_SERVICE, self._account(source_id, name))
            self._release_unused_session(held, own.session)
            _ORDER.wrote()

    def hold_session(self, source_id: str, provider: str, origin: str, cookie_header: str) -> None:
        """Keep the provider's session for ``origin`` and record that the Source signs in with it."""

        session = self._session_account(provider, origin)
        with self._changing() as held:
            previous = held.sources.get(source_id, _HeldSource())
            self.keyring.set_password(DEVICE_SESSIONS_KEYRING_SERVICE, session, cookie_header)
            held.sources[source_id] = replace(previous, session=session)
            self._release_unused_session(held, previous.session)
            _ORDER.wrote()

    def get(self, source_id: str) -> dict[str, str] | None:
        """The Source's own token by field: empty when it keeps only a session or a refusal, ``None`` without an entry."""

        with self._locked():
            return self._own_secrets(self._servers().get(self.server, _Held()), source_id)

    def _own_secrets(self, held: _Held, source_id: str) -> dict[str, str] | None:
        recorded = held.sources.get(source_id)
        if recorded is None:
            return None
        return {
            name: self._read(self._account(source_id, name), f"{name} of Source {source_id}")
            for name in recorded.fields
        }

    def site_secrets(self, site: CredentialSite) -> dict[str, str] | None:
        """The site's token by field, or ``None`` when this device holds none for it."""

        with self._locked():
            return self._site_secrets(self._servers().get(self.server, _Held()), site)

    def _site_secrets(self, held: _Held, site: CredentialSite) -> dict[str, str] | None:
        recorded = held.sites.get(site.key)
        if recorded is None:
            return None
        return {
            name: self._read(self._site_account(site, name), f"{name} of {site.origin}") for name in recorded.fields
        }

    def site_token_use(self, source_id: str, source_type: str, config: Mapping[str, Any]) -> SiteTokenUse | None:
        """The site's token the Source runs with, and its check for the Source; ``None`` when it runs with no site's token."""

        return self._site_token_use(source_id, source_type, config, self._held())

    def own_token_refusal(
        self, source_id: str, source_type: str, config: Mapping[str, Any]
    ) -> tuple[str, int | None] | None:
        """The id of the Source's own token and the provider's answer, when the provider refused that token; else ``None``.

        The answer is ``None`` for a refusal recorded before the device kept it.
        """

        own = self._held().sources.get(source_id, _HeldSource())
        if not own.own_token_for(credential_site(source_type, config)) or own.refused != f"source:{own.token_id}":
            return None
        return own.token_id, own.refused_status

    def credential_in_use(self, source_id: str, source_type: str, config: Mapping[str, Any]) -> CredentialInUse | None:
        """The token the Source runs with, or ``None`` when its configuration shows no token field."""

        return self._credential_in_use(source_id, source_type, config, self._held())

    def _credential_in_use(
        self, source_id: str, source_type: str, config: Mapping[str, Any], held: _Held
    ) -> CredentialInUse | None:
        from apive.local_agent.device_sources import credential_fields

        try:
            if not credential_fields(source_type, config):
                return None
        except ValueError:
            return None
        site = credential_site(source_type, config)
        own = held.sources.get(source_id, _HeldSource())
        if own.own_token_for(site):
            return CredentialInUse(scope="source", token_id=own.token_id, site=site)
        recorded = held.sites.get(site.key) if site is not None else None
        if recorded is not None:
            return CredentialInUse(scope="site", token_id=recorded.token_id, site=site)
        return CredentialInUse(scope="none", token_id="", site=site)

    def record_answer(
        self, source_id: str, used: CredentialInUse, *, accepted: bool, status: int | None = None
    ) -> None:
        """Record whether the provider accepted ``used`` for the Source's configuration; ``status`` its refusing answer.

        A site's token keeps its answer in the site's lists. A Source's own
        token, or no token, keeps a refusal in the Source's entry, and an
        acceptance clears it. The answer is dropped when the Source runs with
        another credential by now, such as a token stored since.
        """

        with self._changing() as held:
            own = held.sources.get(source_id, _HeldSource())
            if used.scope == "site":
                recorded = held.sites.get(used.site.key) if used.site is not None else None
                if recorded is not None and recorded.token_id == used.token_id and not own.own_token_for(used.site):
                    held.sites[used.site.key] = recorded.checked(source_id, accepted=accepted, status=status)
                return
            if used.scope == "source":
                current = own.own_token_for(used.site) and own.token_id == used.token_id
            else:
                current = not own.own_token_for(used.site) and (used.site is None or used.site.key not in held.sites)
            if not current:
                return
            entry = replace(
                own,
                refused=None if accepted else used.refusal,
                refused_status=None if accepted else status,
            )
            if entry.empty:
                held.sources.pop(source_id, None)
            else:
                held.sources[source_id] = entry

    def token_of(self, source_id: str, source_type: str, config: Mapping[str, Any]) -> SourceToken | None:
        """The token this device runs the Source with, and for a site's token its check; ``None`` when it holds none."""

        held = self._held()
        own = held.sources.get(source_id, _HeldSource())
        if own.own_token_for(credential_site(source_type, config)):
            refused = own.refused is not None and own.refused == f"source:{own.token_id}"
            return SourceToken(scope="source", refused_status=own.refused_status if refused else None)
        use = self._site_token_use(source_id, source_type, config, held)
        if use is None:
            return None
        return SourceToken(scope="site", site=use.site.key, check=use.check, refused_status=use.refused_status)

    def _site_token_use(
        self, source_id: str, source_type: str, config: Mapping[str, Any], held: _Held
    ) -> SiteTokenUse | None:
        site = self._site_using(source_id, source_type, config, held)
        recorded = held.sites.get(site.key) if site is not None else None
        if site is None or recorded is None:
            return None
        check = recorded.check_of(source_id)
        status = recorded.refused_statuses.get(source_id) if check == "refused" else None
        return SiteTokenUse(site=site, token_id=recorded.token_id, check=check, refused_status=status)

    def secrets(self, source_id: str, source_type: str, config: Mapping[str, Any]) -> dict[str, str]:
        """The token the Source runs with: its own whole, when it has one for its site, else its site's.

        The index and the token's fields are read under one hold of the lock,
        so a token being replaced is read whole, old or new.
        """

        site = credential_site(source_type, config)
        with self._locked():
            held = self._servers().get(self.server, _Held())
            if held.sources.get(source_id, _HeldSource()).own_token_for(site):
                return self._own_secrets(held, source_id) or {}
            return (self._site_secrets(held, site) if site is not None else None) or {}

    def _read(self, account: str, what: str) -> str:
        value = self.keyring.get_password(DEVICE_CREDENTIALS_KEYRING_SERVICE, account)
        if value is None:
            raise ValueError(f"The keyring no longer holds {what}")
        return value

    def delete(self, source_id: str) -> None:
        """Forget the Source's own token on this device, and its session once no held Source uses it."""

        with self._changing() as held:
            recorded = held.sources.pop(source_id, _HeldSource())
            for name in recorded.fields:
                self._delete_secret(DEVICE_CREDENTIALS_KEYRING_SERVICE, self._account(source_id, name))
            self._release_unused_session(held, recorded.session)

    def keep_only(
        self, executed: Iterable[Mapping[str, Any]], *, request: int
    ) -> tuple[list[str], list[CredentialSite]] | None:
        """Forget what no Source in ``executed`` uses; return the Sources and sites forgotten.

        ``executed`` are the Sources the answer to lease request ``request``
        says this device executes, each with its id, type and configuration. A
        Source not among them loses its own token; a browser session goes with
        the last Source that signs in with it, and a site's token once none of
        them is of its type at its origin and needs a token it does not keep
        apart. An answer to a request numbered before the last
        applied answer's or the last credential write is not applied, and
        ``None`` is returned (ADR 0059).
        """

        named = {str(source["id"]): source for source in executed}
        with self._changing() as held:
            if not _ORDER.applies(request):
                return None
            self._record_sessions_used(held, named)
            released_sources = sorted(set(held.sources) - set(named))
            for source_id in released_sources:
                recorded = held.sources.pop(source_id)
                for name in recorded.fields:
                    self._delete_secret(DEVICE_CREDENTIALS_KEYRING_SERVICE, self._account(source_id, name))
                self._release_unused_session(held, recorded.session)
            used = {
                site.key
                for source_id, source in named.items()
                if (
                    site := self._site_using(
                        source_id,
                        str(source.get("type") or ""),
                        source.get("config") if isinstance(source.get("config"), Mapping) else {},
                        held,
                    )
                )
                is not None
            }
            released_sites = [CredentialSite.from_key(key) for key in sorted(set(held.sites) - used)]
            for site in released_sites:
                for name in held.sites.pop(site.key).fields:
                    self._delete_secret(DEVICE_CREDENTIALS_KEYRING_SERVICE, self._site_account(site, name))
            for key, recorded in held.sites.items():
                held.sites[key] = recorded.only_for(frozenset(named))
        return released_sources, released_sites

    def _site_using(
        self, source_id: str, source_type: str, config: Mapping[str, Any], held: _Held
    ) -> CredentialSite | None:
        """The site whose token the Source runs with: ``None`` when its configuration shows no token field or it has its own."""

        from apive.local_agent.device_sources import credential_fields

        try:
            shows_token = bool(credential_fields(source_type, config))
        except ValueError:
            return None
        site = credential_site(source_type, config)
        if not shows_token or held.sources.get(source_id, _HeldSource()).own_token_for(site):
            return None
        return site

    def _record_sessions_used(self, held: _Held, named: Mapping[str, Mapping[str, Any]]) -> None:
        """Name, for each Source in ``named``, the held session its configuration signs in with."""

        sessions = {recorded.session for recorded in held.sources.values()} - {None}
        if not sessions:
            return
        for source_id, source in named.items():
            config = source.get("config")
            try:
                used = self._session_of(str(source.get("type") or ""), config if isinstance(config, Mapping) else {})
            except ValueError:
                continue
            session = self._session_account(*used) if used is not None else None
            if session in sessions:
                recorded = held.sources.get(source_id, _HeldSource())
                held.sources[source_id] = replace(recorded, session=session)

    def _release_unused_session(self, held: _Held, session: str | None) -> None:
        if session is not None and all(recorded.session != session for recorded in held.sources.values()):
            self._delete_secret(DEVICE_SESSIONS_KEYRING_SERVICE, session)

    def _delete_secret(self, service: str, account: str) -> None:
        try:
            self.keyring.delete_password(service, account)
        except Exception as exc:
            if exc.__class__.__name__ != "PasswordDeleteError":
                raise

    def session(self, provider: str, origin: str) -> str | None:
        """The browser session this device holds for the provider's origin."""

        return self.keyring.get_password(DEVICE_SESSIONS_KEYRING_SERVICE, self._session_account(provider, origin))

    def _forget_refused_session(self, provider: str, origin: str, cookie_header: str) -> None:
        """Delete the origin's session if it is still the one refused: a sign-in during the check keeps its own."""

        with self._locked():
            if self.session(provider, origin) == cookie_header:
                self._delete_secret(DEVICE_SESSIONS_KEYRING_SERVICE, self._session_account(provider, origin))

    async def check_browser_session(self, source_type: str, gene_config: Mapping[str, Any]) -> None:
        """Check the browser session a device Gene configuration carries against its provider.

        Does nothing for a configuration that signs in otherwise. A session the
        provider refuses raises :class:`DeviceCredentialsMissing`, because only
        a new sign-in renews it, and is deleted from the device, so the device
        reports every Source of that origin as lacking its credential and their
        owner is offered Sign in. A check that fails otherwise, such as a host
        that cannot be reached or a proxy in front of it that refuses the request,
        says nothing about the session: its error is raised as it is, keeps the
        session, and is as retryable as its cause.
        """

        from apive.auth.browser_session import (
            BrowserSessionMissingError,
            ensure_builtin_providers,
            provider_for_source_type,
        )

        ensure_builtin_providers()
        provider = provider_for_source_type(source_type)
        if provider is None or not provider.uses_browser_session(dict(gene_config)):
            return
        origin = provider.canonical_origin(str(gene_config.get("base_url") or ""))
        cookie_header = str(gene_config[provider.cookie_config_key])
        try:
            await provider.validate_session(origin, cookie_header, dict(gene_config))
        except BrowserSessionMissingError as exc:
            self._forget_refused_session(provider.provider, origin, cookie_header)
            raise DeviceCredentialsMissing(
                f"The {provider.label} session for {origin} has expired; sign in to the Source again ({exc})"
            ) from exc

    def holds_credentials(self, source_id: str, source_type: str, config: Mapping[str, Any]) -> bool:
        """Whether this device holds every credential the Source's configuration needs on it.

        That is a value for each required secret field the configuration
        shows, in the Source's own token for its site or, without one, in its
        site's, which must have signed in with this Source's configuration;
        and, when it signs in with a browser session, the session of its
        origin. A configuration
        that needs neither is held with nothing stored. A Source's own token,
        or no token, that the provider refused for it is not held either,
        until another credential replaces it. The check reads which fields the
        index records, not their values.
        """

        held = self._held()
        own = held.sources.get(source_id, _HeldSource())
        used = self._credential_in_use(source_id, source_type, config, held)
        if used is not None and used.scope != "site" and own.refused == used.refusal:
            return False
        site = credential_site(source_type, config)
        if own.own_token_for(site):
            fields = own.fields
        elif (use := self._site_token_use(source_id, source_type, config, held)) is not None:
            if use.check != "accepted":
                return False
            fields = held.sites[use.site.key].fields
        else:
            fields = ()
        if not set(self._required_fields(source_type, config)) <= set(fields):
            return False
        session = self._session_of(source_type, config)
        return session is None or self.session(*session) is not None

    def gene_config(self, source_id: str, source_type: str, config: Mapping[str, Any]) -> dict[str, Any]:
        """The configuration the device runs the Source's Gene with: the job's, plus what this device holds.

        That is the Source's token by field, its own or its site's, and, when
        the configuration signs in with a browser session, the session of its
        origin under the key the type's Gene reads it from. Raises
        :class:`DeviceCredentialsMissing` when this device lacks a credential
        the configuration needs.
        """

        from apive.auth.browser_session import provider_for_source_type

        secrets = self.secrets(source_id, source_type, config)
        if any(not secrets.get(key) for key in self._required_fields(source_type, config)):
            raise DeviceCredentialsMissing(f"This device holds no token for Source {source_id}. {TOKEN_INSTRUCTION}.")
        gene_config = {**config, **secrets}
        session = self._session_of(source_type, gene_config)
        if session is not None:
            provider = provider_for_source_type(source_type)
            assert provider is not None
            cookie_header = self.session(*session)
            if cookie_header is None:
                raise DeviceCredentialsMissing(
                    f"This device holds no {provider.label} session for {session[1]}; sign in to the Source again"
                )
            gene_config[provider.cookie_config_key] = cookie_header
        return gene_config

    @staticmethod
    def _required_fields(source_type: str, config: Mapping[str, Any]) -> list[str]:
        from apive.local_agent.device_sources import credential_fields

        return [entry.key for entry in credential_fields(source_type, config) if entry.required]

    @staticmethod
    def _session_of(source_type: str, config: Mapping[str, Any]) -> tuple[str, str] | None:
        """The provider and origin of the browser session the configuration signs in with, if it signs in with one."""

        from apive.auth.browser_session import ensure_builtin_providers, provider_for_source_type

        ensure_builtin_providers()
        provider = provider_for_source_type(source_type)
        if provider is None or not provider.uses_browser_session(dict(config)):
            return None
        return provider.provider, provider.canonical_origin(str(config.get("base_url") or ""))
