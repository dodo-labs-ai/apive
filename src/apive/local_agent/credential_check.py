"""The ``credential_check`` job: a Source's credential checked, or its browser session captured, on the device.

The admin UI's Sign in starts one for any document type (ADR 0058). The
server builds the job from the Source and hands it to the requester's daemon:

- A configuration that signs in with a browser session has the session
  captured from the user's browser, through the type's browser-session
  provider, which also checks it against the provider. A **device Source**
  keeps the session in the device's keyring for the session's origin, and the
  device then holds the Source with that session, so its device report names
  it. A **server
  Source** has the session stored on the server, which serves server Sources
  only.
- A device Source that signs in with a token has the token the device holds
  (entered through :mod:`apive.local_agent.sealed_entry`) checked with the
  provider by :func:`sign_in_with_provider`, and the answer is recorded
  against the credential it ran with: a site's token's check for that
  Source, or a refusal of its own token or of no token.

:class:`SiteTokenChecks` makes the same check, without a job, for each
Source a lease answer names whose site's token has not yet signed in with its
configuration. :func:`confirm_refusal` makes it after the provider refused a
``document_acquisition`` run, so a token that stopped working, or a site that
asks for a token the Source runs without, stops the Source until its owner
enters one.

The server holds no credential for a device Source and never sends one in
the job; it builds the job from the configuration without secrets.
"""

from __future__ import annotations

import asyncio
import logging
import time
import traceback
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import httpx

from apive.auth.browser_session import (
    BrowserCaptureError,
    CapturedBrowserSession,
    ensure_builtin_providers,
    provider_for_source_type,
)
from apive.genes.toolkit.http import AnsweredByIntermediary
from apive.local_agent.device_credentials import (
    TOKEN_INSTRUCTION,
    CredentialInUse,
    DeviceCredentialsMissing,
    DeviceCredentialStore,
    credential_site,
)
from apive.local_agent.device_report import REFUSING_STATUSES
from apive.local_agent.document_acquisition import acquisition_job_config
from apive.local_agent.setup_results import CredentialCheckResult
from apive.local_agent.source_contract import source_executor
from apive.source_types import SOURCE_EXECUTOR_DEVICE


__all__ = [
    "CREDENTIAL_CHECK_OPERATION",
    "ProviderRefused",
    "ProviderUnavailable",
    "REFUSING_STATUSES",
    "SessionUploader",
    "SiteTokenChecks",
    "confirm_refusal",
    "credential_check_job_payload",
    "refused_by_provider",
    "run_credential_check",
    "sign_in_failure",
    "sign_in_with_provider",
    "signs_in_with_browser_session",
    "token_site",
]

_log = logging.getLogger(__name__)

CREDENTIAL_CHECK_OPERATION = "credential_check"
_REDACTED = "[redacted]"
PRINCIPAL_CHANGED_ERROR = "principal_changed"

SessionUploader = Callable[[str, CapturedBrowserSession], Mapping[str, Any]]
"""Stores a server Source's captured session on the server: ``(provider, session) -> answer``.

The server answers a session of another account than the one it holds with
the provider's ``principal_changed_code``.
"""



class ProviderRefused(RuntimeError):
    """The provider refused a credential for the configuration: ``health_check`` answered one of :data:`REFUSING_STATUSES`.

    ``status_code`` is the provider's answer, one of :data:`REFUSING_STATUSES`,
    and ``credential`` the device Source's credential the refusal was recorded
    against, if any.
    """

    credential: CredentialInUse | None = None

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ProviderUnavailable(RuntimeError):
    """The provider answered ``health_check`` without judging the credential, such as with 429 or 503.

    ``status_code`` is its answer's status, if it gave one.
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


async def sign_in_with_provider(gene: Any) -> None:
    """Sign in to the provider with the credential ``gene`` was opened with, then close it.

    ``authenticate`` prepares the connection, and for most types sends
    nothing; ``health_check`` makes the authenticated request that proves
    the credential, such as Jira's ``/rest/api/2/myself``. Raises
    :class:`ProviderRefused` when the provider refuses the credential,
    :class:`ProviderUnavailable` when it answers with another error status or
    with an error that declares itself transient, such as a rate limit that
    outlasted the request's retries, and whatever else ``authenticate`` or
    ``health_check`` raise, such as for a provider that cannot be reached.
    """

    try:
        await gene.authenticate()
        health = await gene.health_check()
    except Exception as exc:
        if getattr(exc, "retryable", False) is True and not isinstance(exc, httpx.TransportError):
            raise ProviderUnavailable(f"The provider could not check the credential now: {exc}") from exc
        raise
    finally:
        await gene.close()
    if health.get("healthy"):
        return
    status = health.get("status_code")
    # The first line of the provider's answer, as a clause: an HTTP error's further lines point to reference pages.
    detail = (str(health.get("error") or "").strip().splitlines() or [f"HTTP {status}"])[0].rstrip(" .")
    if status in REFUSING_STATUSES:
        raise ProviderRefused(f"The provider did not accept the credential: {detail}", status)
    raise ProviderUnavailable(
        f"The provider could not check the credential now: {detail}", status if isinstance(status, int) else None
    )


def sign_in_failure(exc: Exception, secrets: Iterable[str] = ()) -> str:
    """The sentence a failed sign-in reports to the admin UI: what happened, then what to do.

    A refusal or an unavailable provider says what the provider answered:
    a refusal asks for another token, a busy or failing provider (429, 5xx)
    for another try later, and any other answer, such as 400 or a redirect
    to a sign-in page, for a look at the Source's connection settings. A
    credential the device does not hold says where to enter it, and a
    provider the device cannot reach says to check the connection. Anything
    else is a fault on the device: the daemon's log records it with its
    causes and stack, and the sentence points there instead of carrying the
    exception's own text. ``secrets`` are the values signed in with, which
    neither the sentence nor the log carries.
    """

    if isinstance(exc, ProviderRefused):
        return f"{_without(str(exc), secrets)}. Enter another token."
    if isinstance(exc, ProviderUnavailable):
        busy = exc.status_code is None or exc.status_code == 429 or exc.status_code >= 500
        if isinstance(exc.__cause__, AnsweredByIntermediary):
            advice = "Check this computer's network connection, then try again."
        elif busy:
            advice = "Try again in a few minutes."
        else:
            advice = "Check the source's connection settings, then try again."
        return f"{_without(str(exc), secrets)}. {advice}"
    if isinstance(exc, DeviceCredentialsMissing):
        return str(exc)
    if isinstance(exc, httpx.TransportError):
        return "This computer could not reach the provider. Check its network connection or VPN, then try again."
    _log.error("Signing in to the provider failed:\n%s", _without("".join(traceback.format_exception(exc)), secrets))
    return (
        "This computer could not sign in to the provider because of an unexpected error. "
        "Try again; the Apive daemon log on this computer has the details."
    )


def _without(text: str, values: Iterable[str]) -> str:
    """``text`` with every value signed in with replaced, so a provider's answer never carries the token."""

    for value in values:
        if value:
            text = text.replace(value, _REDACTED)
    return text


def signs_in_with_browser_session(source_type: str, config: Mapping[str, Any]) -> bool:
    """Whether the Source's configuration signs in with a browser session of its type's provider."""

    ensure_builtin_providers()
    provider = provider_for_source_type(source_type)
    return provider is not None and provider.uses_browser_session(dict(config))


def token_site(source_type: str, config: Mapping[str, Any]) -> str | None:
    """The origin of the site whose token a Source with this configuration keeps on a device, or ``None``.

    That is :func:`~apive.local_agent.device_credentials.credential_site`'s
    origin: the device Sources of the type at that origin share one token. It
    is ``None`` when the type keeps each token per Source, the configuration
    names no site yet, or it signs in with a browser session rather than a
    token. ``config`` is the configuration as saved, completed and normalized,
    so a site a type derives from what was submitted is named.
    """

    if signs_in_with_browser_session(source_type, config):
        return None
    site = credential_site(source_type, config)
    return site.origin if site is not None else None


def credential_check_job_payload(source: Mapping[str, Any]) -> dict[str, Any]:
    """The job's payload: the Source, where it runs, and its configuration without secrets."""

    source_type = str(source["type"])
    return {
        "source_id": str(source["id"]),
        "source_type": source_type,
        "executor": source_executor(source),
        "config": acquisition_job_config(source_type, dict(source.get("config") or {})),
    }


async def run_credential_check(
    payload: Mapping[str, Any],
    *,
    credentials: DeviceCredentialStore,
    open_gene: Callable[[str, Mapping[str, Any]], Any],
    upload_session: SessionUploader,
    browser: str | None,
) -> CredentialCheckResult:
    """Run one ``credential_check`` job on this device.

    ``open_gene(source_id, config)`` creates the type's Gene for a
    configuration. ``upload_session`` stores a server Source's session on
    the server.
    """

    source_id = str(payload.get("source_id") or "")
    source_type = str(payload.get("source_type") or "")
    config = dict(payload.get("config") or {})
    on_device = payload.get("executor") == SOURCE_EXECUTOR_DEVICE

    def failed(error: str, error_type: str, **fields: Any) -> CredentialCheckResult:
        return CredentialCheckResult(
            operation=CREDENTIAL_CHECK_OPERATION,
            source_id=source_id or None,
            error=error,
            error_type=error_type,
            retryable=False,
            **fields,
        )

    if not source_id or not source_type:
        return failed("source_id and source_type are required", "ValueError")
    try:
        if signs_in_with_browser_session(source_type, config):
            provider = provider_for_source_type(source_type)
            assert provider is not None
            captured = await provider.capture_session(
                str(config.get("base_url") or ""), browser=browser, tls_config=config
            )
            if on_device:
                credentials.hold_session(source_id, provider.provider, captured.origin, captured.cookie_header)
            else:
                uploaded = upload_session(provider.provider, captured)
                if uploaded.get("code") == provider.principal_changed_code:
                    principal = uploaded.get("detail") if isinstance(uploaded.get("detail"), Mapping) else {}
                    return failed(
                        PRINCIPAL_CHANGED_ERROR,
                        "BrowserSessionPrincipalChangedError",
                        origin=principal.get("origin"),
                        old_principal_id=principal.get("old_principal_id"),
                        new_principal_id=principal.get("new_principal_id"),
                    )
                if uploaded.get("error"):
                    return failed(
                        f"Unable to store the {provider.label} session on the server", "BrowserSessionUploadError"
                    )
            return CredentialCheckResult(
                operation=CREDENTIAL_CHECK_OPERATION, source_id=source_id, authenticated=True, origin=captured.origin
            )
        if not on_device:
            return failed("A server Source's credential is checked on the server", "ValueError")
        try:
            await _sign_in_and_record(credentials, open_gene, source_id, source_type, config)
        except Exception as exc:
            return failed(
                sign_in_failure(exc, _held_secrets(credentials, source_id, source_type, config)), type(exc).__name__
            )
    except BrowserCaptureError as exc:
        return failed(exc.message, exc.code)
    except Exception as exc:
        return failed(str(exc), type(exc).__name__)
    return CredentialCheckResult(operation=CREDENTIAL_CHECK_OPERATION, source_id=source_id, authenticated=True)


def _held_secrets(
    credentials: DeviceCredentialStore, source_id: str, source_type: str, config: Mapping[str, Any]
) -> list[str]:
    """The secret values the device signs the Source in with, which a failure's sentence and log leave out."""

    try:
        return [str(value) for value in credentials.secrets(source_id, source_type, config).values() if value]
    except Exception:
        return []


async def _sign_in_and_record(
    credentials: DeviceCredentialStore,
    open_gene: Callable[[str, Mapping[str, Any]], Any],
    source_id: str,
    source_type: str,
    config: Mapping[str, Any],
) -> None:
    """Sign the Source in with the token it runs with, or none, and record whether the provider accepted it.

    A :class:`ProviderRefused` it raises names the credential it recorded the refusal against.
    """

    used = credentials.credential_in_use(source_id, source_type, config)
    try:
        await sign_in_with_provider(open_gene(source_id, credentials.gene_config(source_id, source_type, config)))
    except ProviderRefused as exc:
        if used is not None:
            credentials.record_answer(source_id, used, accepted=False, status=exc.status_code)
            exc.credential = used
        raise
    if used is not None:
        credentials.record_answer(source_id, used, accepted=True)


def refused_by_provider(exc: BaseException) -> bool:
    """Whether a failed run's error, or an error it was raised from, is a provider answer that refuses a credential.

    A rate limit the provider kept answering, or an error that declares
    itself transient, refuses nothing, whatever status it carries.
    """

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "retryable", False) is True:
            return False
        if isinstance(current, httpx.HTTPStatusError) and current.response.status_code in REFUSING_STATUSES:
            return True
        current = current.__cause__
    return False


async def confirm_refusal(
    credentials: DeviceCredentialStore,
    open_gene: Callable[[str, Mapping[str, Any]], Any],
    source_id: str,
    source_type: str,
    config: Mapping[str, Any],
) -> str | None:
    """After the provider refused a run, sign the Source in again with its token; on a refusal, say what to do.

    A run can be refused for its scope as well as its token, such as a
    branch GitHub does not have, so the sign-in the type's ``health_check``
    makes decides, as it does for an entered token. A refusal is recorded
    against the credential the Source runs with, which the device then no
    longer holds, and the returned sentence asks for a token. ``None`` when
    the Source signs in with no token field, or the sign-in is accepted or
    gets no answer, so the run's own error stands.
    """

    try:
        if credentials.credential_in_use(source_id, source_type, config) is None:
            return None
        await _sign_in_and_record(credentials, open_gene, source_id, source_type, config)
    except ProviderRefused as exc:
        refused = exc.credential
        if refused is None:
            return None
        where = refused.site.origin if refused.site is not None else "The provider"
        if refused.scope == "none":
            return f"{where} requires a token for Source {source_id}. {TOKEN_INSTRUCTION}."
        return (
            f"{where} did not accept this device's token for Source {source_id}. "
            "Enter another token in the Source's Configure page in Apive."
        )
    except Exception:
        return None
    return None


SITE_TOKEN_RETRY_SECONDS = 60.0
"""How long a check that got no answer waits before it is made again."""

REFUSED_RECHECK_FIRST_SECONDS = 15 * 60.0
REFUSED_RECHECK_MAX_SECONDS = 6 * 60 * 60.0
"""How long a site's token refused for a Source with 403 or 404 waits before it is checked again: 15 minutes, then
twice as long after each refusal, up to six hours. Such an answer can change without a new token, once the token's
account is given access to what the Source reads."""

RECHECKED_REFUSALS = frozenset({403, 404})
"""The refusals checked again on their own; a 401 is a token the provider does not accept, which only a new one fixes.
A refusal recorded before the device kept its status is checked again too."""


class SiteTokenChecks:
    """Signs each Source the device executes in with its site's token, until the provider accepts or refuses it.

    It also checks again a Source's own token the provider refused with 403
    or 404, as below, so either token recovers the same way.

    The daemon's token checker runs it on a thread of its own, on the Sources
    the latest applied lease answer named, so no lease waits for a provider
    (ADR 0059). A check that gets no answer, such as from a provider the
    device cannot reach, is made again :data:`SITE_TOKEN_RETRY_SECONDS` later
    at the earliest, so the checker does not call that provider again and
    again; its first failure for a token is logged once. A refusal is logged
    once, as it is recorded.

    A refusal with 403 or 404, of a site's token or of a Source's own, is
    checked again on its own, after
    :data:`REFUSED_RECHECK_FIRST_SECONDS` and then twice as long each time it
    is refused again, up to :data:`REFUSED_RECHECK_MAX_SECONDS`: GitHub
    answers 404 for a repository the token's account cannot see, and the
    owner fixes that on GitHub, so the Source then uses its site's token
    without the token being entered again. A daemon that starts checks such
    a refusal once at its start.
    """

    def __init__(
        self,
        credentials: DeviceCredentialStore,
        *,
        open_gene: Callable[[str, str, Mapping[str, Any]], Any],
        log: Callable[[str], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._credentials = credentials
        self._open_gene = open_gene
        self._log = log
        self._clock = clock
        self._not_before: dict[tuple[str, str], float] = {}
        self._recheck_after: dict[tuple[str, str], float] = {}

    def check(self, sources: Iterable[Mapping[str, Any]]) -> None:
        for source in sources:
            source_id = str(source["id"])
            source_type = str(source.get("type") or "")
            config = source.get("config") if isinstance(source.get("config"), Mapping) else {}
            use = self._credentials.site_token_use(source_id, source_type, config)
            if use is not None:
                if use.check == "accepted":
                    continue
                attempt = (source_id, use.token_id)
                rechecking, status, where = use.check == "refused", use.refused_status, use.site.origin
            else:
                # The Source runs with its own token, or none: only its own token's refusal is checked again.
                refusal = self._credentials.own_token_refusal(source_id, source_type, config)
                if refusal is None:
                    continue
                site = credential_site(source_type, config)
                attempt = (source_id, f"source:{refusal[0]}")
                rechecking, status, where = True, refusal[1], site.origin if site is not None else "the provider"
            if rechecking and status not in RECHECKED_REFUSALS | {None}:
                continue
            if self._clock() < self._not_before.get(attempt, 0.0):
                continue
            try:
                asyncio.run(
                    _sign_in_and_record(
                        self._credentials,
                        lambda source_id, config: self._open_gene(source_type, source_id, config),
                        source_id,
                        source_type,
                        config,
                    )
                )
            except ProviderRefused as exc:
                previous = self._recheck_after.get(attempt)
                wait = (
                    min(previous * 2, REFUSED_RECHECK_MAX_SECONDS)
                    if previous is not None
                    else REFUSED_RECHECK_FIRST_SECONDS
                )
                if not rechecking:
                    advice = (
                        "Give the token's account access to what the Source reads, and the device checks it again by "
                        "itself, or enter a token for that Source in its Configure page in Apive."
                        if exc.status_code in RECHECKED_REFUSALS
                        else "Enter a token for that Source in its Configure page in Apive."
                    )
                    self._log(
                        f"{where} refused this device's {source_type} token for Source {source_id}: {exc}. {advice}"
                    )
                self._recheck_after[attempt] = wait
                self._not_before[attempt] = self._clock() + wait
            except Exception as exc:
                if attempt not in self._not_before:
                    self._log(
                        f"Could not check this device's {source_type} token for {where} with Source "
                        f"{source_id}: {exc}. It is checked again in a minute."
                    )
                self._not_before[attempt] = self._clock() + SITE_TOKEN_RETRY_SECONDS
