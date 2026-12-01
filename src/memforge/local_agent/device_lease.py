"""What a daemon does with the server's answer to its lease (ADR 0058).

Besides the jobs, every lease answer names:

- ``sources``: the Sources this device executes, each with its type and its
  configuration without secrets. The device reports its readiness for each
  of them with its next lease and heartbeats, and deletes the credentials it
  holds, on the server it leases from, for every other Source: one deleted,
  moved to the server or moved to another device. A site's token goes once
  none of them uses it. It holds nothing for another server there. A daemon's
  two lanes lease at once, so an answer is applied only in order: its request
  numbered after the last applied answer's and after the last credential
  write (ADR 0059). The token checker
  (:meth:`DeviceLeaseAnswers.check_site_tokens_until`), beside the lanes, signs
  each of them in with its site's token where that token has not yet signed in
  with the Source's configuration.
- ``server``: the server's MemForge version and the acquisition contract of
  each document type. A device whose contracts differ takes none of their
  jobs; the daemon says so in one log line when its contracts stop matching
  the server's, and in another when they match again, not on every lease.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import Any

from memforge.local_agent.credential_check import SITE_TOKEN_RETRY_SECONDS, SiteTokenChecks
from memforge.local_agent.device_credentials import DeviceCredentialStore, credential_changes
from memforge.local_agent.device_report import declared_acquisition_contracts

__all__ = ["EXECUTED_SOURCES_FIELD", "UPGRADE_COMMAND", "DeviceLeaseAnswers"]

EXECUTED_SOURCES_FIELD = "sources"
UPGRADE_COMMAND = "memforge upgrade"


class DeviceLeaseAnswers:
    """Applies each lease answer to this device: keeps the Sources it executes, releases credentials, tracks contracts."""

    def __init__(
        self, credentials: DeviceCredentialStore, *, site_tokens: SiteTokenChecks, log: Callable[[str], None]
    ) -> None:
        self._credentials = credentials
        self._site_tokens = site_tokens
        self._log = log
        self._matching: bool | None = None
        self._applying = threading.Lock()
        self._applied = 0
        self._sources: tuple[Mapping[str, Any], ...] = ()

    @property
    def sources(self) -> tuple[Mapping[str, Any], ...]:
        """The Sources the latest applied lease answer says this device executes; none before the first."""

        return self._sources

    def request_number(self) -> int:
        """Number a lease request as it is sent; :meth:`observe` takes the number with its answer."""

        return self._credentials.lease_request_number()

    def check_site_tokens_until(self, stop: threading.Event) -> None:
        """The token checker: sign the applied Sources in with their site's token, until ``stop`` is set.

        It runs on a thread of its own, beside the lanes, so no lease waits for
        a provider. A credential write or an applied answer wakes it; a check
        that got no answer is made again a minute later at the earliest. It
        makes one pass before it looks at ``stop``, so with ``stop`` already
        set it checks once and returns. A pass that fails, such as on an
        unreadable credential index, is logged and made again on the next wake.
        """

        changes = credential_changes()
        while True:
            changes.clear()
            try:
                self._site_tokens.check(self._sources)
            except Exception as exc:
                self._log(f"Could not check this device's site tokens: {exc}. They are checked again in a minute.")
            waited = 0.0
            while waited < SITE_TOKEN_RETRY_SECONDS and not stop.is_set() and not changes.wait(1.0):
                waited += 1.0
            if stop.is_set():
                return

    def observe(self, answer: Mapping[str, Any], *, request: int) -> None:
        """Apply the answer to lease request ``request``, unless a newer answer or a credential write came first."""

        executed = answer.get(EXECUTED_SOURCES_FIELD)
        if isinstance(executed, list):
            sources = tuple(source for source in executed if isinstance(source, Mapping) and source.get("id"))
            released = self._credentials.keep_only(sources, request=request)
            if released is not None:
                with self._applying:
                    if request > self._applied:
                        self._applied = request
                        self._sources = sources
                credential_changes().set()
                released_sources, released_sites = released
                for source_id in released_sources:
                    self._log(
                        f"Deleted this device's credentials for Source {source_id}: this device no longer runs it."
                    )
                for site in released_sites:
                    self._log(f"Deleted this device's token for {site.origin}: none of its Sources here uses it.")
        server = answer.get("server")
        if not isinstance(server, Mapping) or not isinstance(server.get("acquisition_contracts"), Mapping):
            return
        matching = dict(server["acquisition_contracts"]) == declared_acquisition_contracts()
        if matching == self._matching or (self._matching is None and matching):
            self._matching = matching
            return
        self._matching = matching
        if matching:
            self._log("This device's acquisition contracts match the server's again; its document Sources sync.")
        else:
            self._log(
                f"The server runs MemForge {server.get('version')} with other acquisition contracts; "
                f"document Sources on this device wait until `{UPGRADE_COMMAND}` installs that version."
            )
