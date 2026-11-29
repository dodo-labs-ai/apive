"""Sealed token entry: a token typed in the admin UI reaches the device that runs its Source, and only it (ADR 0058).

The owner of a device Source enters its token in Configure. Two setup jobs on
the Source's execution device carry the entry, and the server relays both
without holding the token in plain form:

1. ``credential_key``: the daemon makes an ECDH P-256 key pair for this one
   entry, keeps the private key in its memory for ten minutes with the
   workspace and Source it was made for (:class:`EntryKeys`), and completes
   the job with the public key.
2. The browser makes its own P-256 key pair. From the raw ECDH shared secret,
   HKDF-SHA256 derives an AES-256-GCM key (salt: the key job id; info:
   :data:`SEALED_ENTRY_INFO`, then the browser's and the device's public
   key). The token fields, as a JSON object of strings, are sealed with a
   random 96-bit IV, and the entry's binding (:class:`EntryBinding`) is the
   additional data.
3. ``credential_store`` carries the sealed token. The daemon takes the
   private key out of its memory, so a key opens one entry, and opens the
   token with the binding it builds from the job itself, so a token sealed
   for another workspace, Source, scope or site does not open. It checks the
   fields against the type's form, signs in to the provider with the token,
   and stores it only when the provider accepts it: for the Source's site or
   for the Source alone, as the scope says.

Example: a Jira Source ``src-jira`` at ``https://jira.example.com``. The
first job's result is ``{"public_key": "BOx…", "expires_at": "…"}``; the
second job's payload carries ``{"key_job_id": "laj-1", "scope": "site",
"sealed": {"public_key": "BKq…", "iv": "…", "ciphertext": "…"}}``, sealed
with the binding ``{"key_job_id": "laj-1", "scope": "site", "site": "jira
https://jira.example.com", "source_id": "src-jira", "workspace_id": "…"}``,
and the daemon stores ``{"pat": "…"}`` for every Jira Source at that origin.

:func:`seal` is the browser's half, kept here so tests seal exactly as the
admin UI does.
"""

from __future__ import annotations

import base64
import json
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from memforge.local_agent.credential_check import sign_in_with_provider
from memforge.local_agent.device_credentials import DeviceCredentialStore, credential_site
from memforge.local_agent.setup_results import CredentialCheckResult, CredentialKeyResult
from memforge.source_types import SOURCE_EXECUTOR_DEVICE

__all__ = [
    "CREDENTIAL_ENTRY_UNREADABLE",
    "CREDENTIAL_KEY_EXPIRED",
    "CREDENTIAL_KEY_OPERATION",
    "CREDENTIAL_STORE_OPERATION",
    "DAEMON_ENTRY_KEYS",
    "ENTRY_SCOPES",
    "SCOPE_SITE",
    "SCOPE_SOURCE",
    "SEALED_ENTRY_INFO",
    "SEALED_ENTRY_KEY_SECONDS",
    "EntryBinding",
    "EntryKeys",
    "run_credential_key",
    "run_credential_store",
    "seal",
]

CREDENTIAL_KEY_OPERATION = "credential_key"
CREDENTIAL_STORE_OPERATION = "credential_store"
SCOPE_SITE = "site"
SCOPE_SOURCE = "source"
ENTRY_SCOPES = frozenset({SCOPE_SITE, SCOPE_SOURCE})
SEALED_ENTRY_INFO = b"memforge device credential v1"
SEALED_ENTRY_KEY_SECONDS = 600
CREDENTIAL_KEY_EXPIRED = "credential_key_expired"
CREDENTIAL_ENTRY_UNREADABLE = "credential_entry_unreadable"
_CURVE = ec.SECP256R1()
_IV_BYTES = 12
_REDACTED = "[redacted]"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: object) -> bytes:
    if not isinstance(text, str) or not text:
        raise ValueError("expected base64url text")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True, slots=True)
class EntryBinding:
    """What a sealed token is for: its entry, workspace, Source, scope and site; the seal's additional data."""

    key_job_id: str
    workspace_id: str
    source_id: str
    scope: str
    site: str | None

    def associated_data(self) -> bytes:
        """The canonical JSON of the binding: keys sorted, no spaces."""

        payload = {
            "key_job_id": self.key_job_id,
            "scope": self.scope,
            "site": self.site,
            "source_id": self.source_id,
            "workspace_id": self.workspace_id,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _public_bytes(private_key: ec.EllipticCurvePrivateKey) -> bytes:
    return private_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def _entry_key(
    own_key: ec.EllipticCurvePrivateKey, peer_public_key: bytes, *, browser_key: bytes, device_key: bytes, salt: str
) -> AESGCM:
    """The AES-256-GCM key both sides derive: HKDF-SHA256 over the raw ECDH secret, binding both public keys."""

    peer = ec.EllipticCurvePublicKey.from_encoded_point(_CURVE, peer_public_key)
    shared = own_key.exchange(ec.ECDH(), peer)
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt.encode(), info=SEALED_ENTRY_INFO + browser_key + device_key
    ).derive(shared)
    return AESGCM(key)


def seal(device_public_key: str, binding: EntryBinding, secrets: Mapping[str, str]) -> dict[str, str]:
    """Seal ``secrets`` to the device's public key as the admin UI does; the ``sealed`` object of the store job."""

    browser = ec.generate_private_key(_CURVE)
    browser_key = _public_bytes(browser)
    device_key = _unb64(device_public_key)
    iv = os.urandom(_IV_BYTES)
    ciphertext = _entry_key(
        browser, device_key, browser_key=browser_key, device_key=device_key, salt=binding.key_job_id
    ).encrypt(iv, json.dumps(dict(secrets), separators=(",", ":")).encode(), binding.associated_data())
    return {"public_key": _b64(browser_key), "iv": _b64(iv), "ciphertext": _b64(ciphertext)}


class SealedEntryRefused(ValueError):
    """The entry cannot be opened on this device; ``code`` says why, and the message is a sentence for the owner."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class _HeldKey:
    workspace_id: str
    source_id: str
    private_key: ec.EllipticCurvePrivateKey
    expires_at: datetime


class EntryKeys:
    """The private keys of this daemon's open entries, in its memory only, each until it opens one entry or expires."""

    def __init__(self, *, lifetime: timedelta = timedelta(seconds=SEALED_ENTRY_KEY_SECONDS)) -> None:
        self._lifetime = lifetime
        self._keys: dict[str, _HeldKey] = {}
        self._lock = threading.Lock()

    def make(self, key_job_id: str, *, workspace_id: str, source_id: str, now: datetime) -> tuple[str, datetime]:
        """A new key pair for the entry ``key_job_id`` of the Source; its public key and when it expires."""

        private_key = ec.generate_private_key(_CURVE)
        expires_at = now + self._lifetime
        with self._lock:
            self._drop_expired(now)
            self._keys[key_job_id] = _HeldKey(
                workspace_id=workspace_id, source_id=source_id, private_key=private_key, expires_at=expires_at
            )
        return _b64(_public_bytes(private_key)), expires_at

    def take(self, key_job_id: str, *, workspace_id: str, source_id: str, now: datetime) -> ec.EllipticCurvePrivateKey:
        """The entry's private key, removed so it opens nothing else; refused when expired, unknown or another Source's."""

        with self._lock:
            self._drop_expired(now)
            held = self._keys.pop(key_job_id, None)
        if held is None or (held.workspace_id, held.source_id) != (workspace_id, source_id):
            raise SealedEntryRefused(
                CREDENTIAL_KEY_EXPIRED, "This token entry has expired on the device; enter the token again."
            )
        return held.private_key

    def _drop_expired(self, now: datetime) -> None:
        for key_job_id in [key for key, held in self._keys.items() if held.expires_at <= now]:
            del self._keys[key_job_id]


DAEMON_ENTRY_KEYS = EntryKeys()
"""The open entries of this daemon process; a restart drops them, and their tokens are entered again."""


def run_credential_key(
    payload: Mapping[str, Any], *, key_job_id: str, workspace_id: str, keys: EntryKeys, now: datetime
) -> CredentialKeyResult:
    """Run one ``credential_key`` job: make the entry's key pair and answer its public key."""

    source_id = str(payload.get("source_id") or "")
    if not source_id or not key_job_id or not workspace_id:
        return CredentialKeyResult(
            operation=CREDENTIAL_KEY_OPERATION,
            source_id=source_id or None,
            error="The job names no entry, workspace or Source",
            error_type="ValueError",
            retryable=False,
        )
    public_key, expires_at = keys.make(key_job_id, workspace_id=workspace_id, source_id=source_id, now=now)
    return CredentialKeyResult(
        operation=CREDENTIAL_KEY_OPERATION,
        source_id=source_id,
        key_job_id=key_job_id,
        workspace_id=workspace_id,
        public_key=public_key,
        expires_at=expires_at.astimezone(timezone.utc).isoformat(),
    )


async def run_credential_store(
    payload: Mapping[str, Any],
    *,
    workspace_id: str,
    keys: EntryKeys,
    credentials: DeviceCredentialStore,
    open_gene: Callable[[str, Mapping[str, Any]], Any],
    now: datetime,
) -> CredentialCheckResult:
    """Run one ``credential_store`` job: open the sealed token, sign in with it, and store it once accepted.

    ``open_gene(source_id, config)`` creates the type's Gene for a
    configuration. Nothing is stored when the entry cannot be opened, its
    fields are not the type's, or the provider refuses the token; a refusal
    reaches the result without any entered value.
    """

    from memforge.local_agent.device_sources import credential_fields

    source_id = str(payload.get("source_id") or "")
    source_type = str(payload.get("source_type") or "")
    config = dict(payload.get("config") or {})
    scope = str(payload.get("scope") or "")
    sealed = payload.get("sealed") if isinstance(payload.get("sealed"), Mapping) else {}

    def failed(error: str, error_type: str) -> CredentialCheckResult:
        return CredentialCheckResult(
            operation=CREDENTIAL_STORE_OPERATION,
            source_id=source_id or None,
            error=error,
            error_type=error_type,
            retryable=False,
        )

    key_job_id = str(payload.get("key_job_id") or "")
    if not source_id or not source_type or not key_job_id or not workspace_id or scope not in ENTRY_SCOPES:
        return failed("The job names no entry, workspace, Source or scope", "ValueError")
    if payload.get("executor") != SOURCE_EXECUTOR_DEVICE:
        return failed("Only a device Source's token is stored on the device", "ValueError")
    site = credential_site(source_type, config)
    if scope == SCOPE_SITE and site is None:
        return failed("This source type keeps each token for one source", "ValueError")
    binding = EntryBinding(
        key_job_id=key_job_id,
        workspace_id=workspace_id,
        source_id=source_id,
        scope=scope,
        site=site.key if site is not None else None,
    )
    try:
        private_key = keys.take(key_job_id, workspace_id=workspace_id, source_id=source_id, now=now)
        secrets = _open(private_key, sealed, binding)
        _check_fields(secrets, credential_fields(source_type, config))
    except SealedEntryRefused as exc:
        return failed(str(exc), exc.code)
    secrets = {key: value for key, value in secrets.items() if value}
    try:
        await sign_in_with_provider(open_gene(source_id, {**config, **secrets}))
    except Exception as exc:
        return failed(_without(str(exc), secrets.values()), type(exc).__name__)
    if scope == SCOPE_SITE:
        assert site is not None
        credentials.set_site(site, secrets, source_id=source_id)
    else:
        credentials.set(source_id, secrets, site=site)
    return CredentialCheckResult(
        operation=CREDENTIAL_STORE_OPERATION,
        source_id=source_id,
        authenticated=True,
        origin=site.origin if scope == SCOPE_SITE and site is not None else None,
    )


def _open(private_key: ec.EllipticCurvePrivateKey, sealed: Mapping[str, Any], binding: EntryBinding) -> dict[str, Any]:
    unreadable = SealedEntryRefused(
        CREDENTIAL_ENTRY_UNREADABLE, "The device could not open this token entry; enter the token again."
    )
    try:
        browser_key = _unb64(sealed.get("public_key"))
        aead = _entry_key(
            private_key,
            browser_key,
            browser_key=browser_key,
            device_key=_public_bytes(private_key),
            salt=binding.key_job_id,
        )
        secrets = json.loads(
            aead.decrypt(_unb64(sealed.get("iv")), _unb64(sealed.get("ciphertext")), binding.associated_data())
        )
    except (InvalidTag, ValueError, TypeError) as exc:
        raise unreadable from exc
    if not isinstance(secrets, dict):
        raise unreadable
    return secrets


def _check_fields(secrets: Mapping[str, Any], fields: list[Any]) -> None:
    """The entry holds a value, a text value for each required field the form shows, and no field the form lacks."""

    known = {entry.key for entry in fields}
    if set(secrets) - known or not all(isinstance(value, str) for value in secrets.values()):
        raise SealedEntryRefused(CREDENTIAL_ENTRY_UNREADABLE, "The token entry holds fields this source does not have.")
    if not any(str(value).strip() for value in secrets.values()):
        raise SealedEntryRefused(CREDENTIAL_ENTRY_UNREADABLE, "Enter the token.")
    missing = [entry.label for entry in fields if entry.required and not str(secrets.get(entry.key) or "").strip()]
    if missing:
        raise SealedEntryRefused(CREDENTIAL_ENTRY_UNREADABLE, f"Enter {', '.join(missing)}.")


def _without(text: str, values: Any) -> str:
    """``text`` with every entered value replaced, so a provider's refusal never carries the token."""

    for value in values:
        if value:
            text = text.replace(value, _REDACTED)
    return text
