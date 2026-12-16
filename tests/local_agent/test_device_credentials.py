"""The provider credentials a device holds for the Sources it executes, and its readiness report for them (ADR 0058)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

import apive.main as main
from apive.local_agent import device_credentials, device_identity
from apive.local_agent.credential_check import SiteTokenChecks, run_credential_check
from apive.local_agent.device_credentials import (
    DEVICE_CREDENTIALS_KEYRING_SERVICE,
    CredentialSite,
    DeviceCredentialsMissing,
    DeviceCredentialStore,
)
from apive.local_agent.device_lease import DeviceLeaseAnswers
from apive.local_agent.device_identity import DeviceIdentityStore
from apive.local_agent.device_report import (
    DeviceReport,
    NotReadyReason,
    declared_acquisition_contracts,
)
from apive.llm.structured import failure_retryable
from apive.release import installed_version
from tests.local_agent.test_daemon_service import FakeKeyring


def _lease_answers(store: DeviceCredentialStore, *, log) -> DeviceLeaseAnswers:
    """Lease answers for Sources that need no site token check: a check would fail the test."""

    def no_gene(source_type, source_id, config):
        pytest.fail(f"no site token check opens a Gene for {source_id}")

    return DeviceLeaseAnswers(store, site_tokens=SiteTokenChecks(store, open_gene=no_gene, log=log), log=log)


# The server the installed daemon service serves in these tests (FakeServiceManager's environment).
SERVER = "https://stored.example"
OTHER_SERVER = "https://other.example"


def test_secrets_live_in_the_keyring_per_source_and_field_and_the_index_names_only_fields(tmp_path) -> None:
    keyring = FakeKeyring()
    store = DeviceCredentialStore(tmp_path / "device-credentials.json", server=SERVER, keyring_store=keyring)

    store.set("src-wiki", {"token": "wiki-token-secret"}, site=None)
    store.set("src-notes", {}, site=None)

    assert store.source_ids() == frozenset({"src-wiki", "src-notes"})
    assert store.get("src-wiki") == {"token": "wiki-token-secret"}
    assert store.get("src-notes") == {}
    assert store.get("src-other") is None
    assert keyring.values == {(DEVICE_CREDENTIALS_KEYRING_SERVICE, f"{SERVER}#src-wiki/token"): "wiki-token-secret"}
    assert "wiki-token-secret" not in (tmp_path / "device-credentials.json").read_text(encoding="utf-8")


def test_setting_a_sources_credentials_again_replaces_them_and_deleting_forgets_them(tmp_path) -> None:
    keyring = FakeKeyring()
    store = DeviceCredentialStore(tmp_path / "device-credentials.json", server=SERVER, keyring_store=keyring)
    store.set("src-wiki", {"token": "old", "cookie": "session"}, site=None)

    store.set("src-wiki", {"token": "new"}, site=None)
    assert store.get("src-wiki") == {"token": "new"}
    assert keyring.values == {(DEVICE_CREDENTIALS_KEYRING_SERVICE, f"{SERVER}#src-wiki/token"): "new"}

    store.delete("src-wiki")
    assert store.source_ids() == frozenset()
    assert keyring.values == {}


def test_an_origins_session_is_deleted_with_the_last_held_source_that_signs_in_with_it(tmp_path) -> None:
    keyring = FakeKeyring()
    store = DeviceCredentialStore(tmp_path / "device-credentials.json", server=SERVER, keyring_store=keyring)
    store.hold_session("src-issues", "jira", "https://jira.example.test", "SESSION=one")
    store.hold_session("src-bugs", "jira", "https://jira.example.test", "SESSION=two")

    store.delete("src-issues")
    assert store.session("jira", "https://jira.example.test") == "SESSION=two"

    store.delete("src-bugs")
    assert store.session("jira", "https://jira.example.test") is None
    assert keyring.values == {}
    assert "SESSION" not in (tmp_path / "device-credentials.json").read_text(encoding="utf-8")


def test_a_shared_session_outlives_the_source_its_owner_signed_in_from(tmp_path) -> None:
    keyring = FakeKeyring()
    store = DeviceCredentialStore(tmp_path / "device-credentials.json", server=SERVER, keyring_store=keyring)
    origin = "https://jira.example.test"

    def jira(source_id: str, **config) -> dict:
        return {"id": source_id, "type": "jira", "config": {"base_url": origin, "auth_mode": "browser_cookie", **config}}

    def executes(*sources: dict) -> list[str]:
        released = store.keep_only(sources, request=store.lease_request_number())
        assert released is not None
        return released[0]

    signed_in, sharing = jira("src-signed-in"), jira("src-sharing")
    with_token = jira("src-token", auth_mode="pat")
    unreadable = jira("src-unreadable", base_url="http://[")
    store.hold_session("src-signed-in", "jira", origin, "SESSION=one")
    assert executes(signed_in, sharing, with_token, unreadable) == []

    assert executes(sharing, with_token, unreadable) == ["src-signed-in"]
    assert store.session("jira", origin) == "SESSION=one"
    assert store.holds_credentials("src-sharing", "jira", sharing["config"])

    # A Source added later shares the session too, so it may outlive every Source that had it before.
    added = jira("src-added")
    assert executes(sharing, added) == []
    assert executes(added) == ["src-sharing"]
    assert store.session("jira", origin) == "SESSION=one"

    assert executes(with_token) == ["src-added"]
    assert store.session("jira", origin) is None
    assert keyring.values == {}


def test_concurrent_changes_to_the_index_each_keep_their_source(tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    keyring = FakeKeyring()
    path = tmp_path / "device-credentials.json"
    source_ids = [f"src-{number}" for number in range(24)]

    def hold(source_id: str) -> None:
        DeviceCredentialStore(path, server=SERVER, keyring_store=keyring).set(
            source_id, {"token": source_id}, site=None
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(hold, source_ids))

    assert DeviceCredentialStore(path, server=SERVER, keyring_store=keyring).source_ids() == frozenset(source_ids)


def test_what_the_device_holds_for_one_server_is_apart_from_another_servers(tmp_path) -> None:
    keyring = FakeKeyring()
    path = tmp_path / "device-credentials.json"
    first = DeviceCredentialStore(path, server=SERVER, keyring_store=keyring)
    second = DeviceCredentialStore(path, server=OTHER_SERVER, keyring_store=keyring)
    first.set("src-wiki", {"token": "first-token"}, site=None)
    first.hold_session("src-issues", "jira", "https://jira.example.test", "SESSION=first")
    second.set("src-wiki", {"token": "second-token"}, site=None)
    second.hold_session("src-bugs", "jira", "https://jira.example.test", "SESSION=second")

    second.delete("src-wiki")
    second.delete("src-bugs")

    assert second.source_ids() == frozenset()
    assert first.source_ids() == frozenset({"src-wiki", "src-issues"})
    assert first.get("src-wiki") == {"token": "first-token"}
    assert first.session("jira", "https://jira.example.test") == "SESSION=first"


def test_a_daemon_leasing_from_another_server_keeps_the_first_servers_credentials(monkeypatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring())
    device_credentials.device_credentials(SERVER).set("src-wiki", {"token": "first-token"}, site=None)
    other = device_credentials.device_credentials(OTHER_SERVER)

    # The other server's answer names none of the Sources this device runs for the first server.
    answers = _lease_answers(other, log=lambda message: None)
    answers.observe({"jobs": [], "sources": []}, request=answers.request_number())

    assert device_credentials.device_credentials(SERVER).get("src-wiki") == {"token": "first-token"}


def test_a_secret_missing_from_the_keyring_is_an_error(tmp_path) -> None:
    keyring = FakeKeyring()
    store = DeviceCredentialStore(tmp_path / "device-credentials.json", server=SERVER, keyring_store=keyring)
    store.set("src-wiki", {"token": "secret"}, site=None)
    keyring.values.clear()

    with pytest.raises(ValueError, match="token of Source src-wiki"):
        store.get("src-wiki")


def test_the_daemons_report_names_this_device_its_version_contracts_and_its_readiness_per_source(
    keyring, tmp_path
) -> None:
    _store().set("src-token", {"pat": "secret"}, site=JIRA_SITE)
    notes = tmp_path / "notes"
    notes.mkdir()
    executed = [
        {"id": "src-token", "type": "jira", "config": JIRA_TOKEN_CONFIG},
        {"id": "src-unsigned", "type": "jira", "config": JIRA_TOKEN_CONFIG},
        {"id": "src-public", "type": "documentation_website", "config": PUBLIC_DOCS_CONFIG},
        {"id": "src-notes", "type": "local_markdown", "config": {"root": str(notes)}},
        {"id": "src-gone", "type": "local_markdown", "config": {"root": str(tmp_path / "moved")}},
    ]

    first = DeviceReport.from_payload(main._this_device_report(SERVER, executed))
    second = DeviceReport.from_payload(main._this_device_report(SERVER, executed))

    identity = DeviceIdentityStore(device_identity.device_identity_path()).load()
    assert identity is not None
    assert first == second
    assert (first.device_id, first.name) == (identity.device_id, identity.name)
    assert first.version == installed_version()
    assert dict(first.acquisition_contracts) == declared_acquisition_contracts()
    # A Source whose type needs no credential and no folder is ready with nothing stored.
    assert first.ready_source_ids() == frozenset({"src-token", "src-public", "src-notes"})
    assert first.sources["src-unsigned"].reasons == (NotReadyReason(kind="credential"),)
    assert first.sources["src-gone"].reasons == (
        NotReadyReason(kind="location", field="root", path=str(tmp_path / "moved")),
    )
    assert "secret" not in json.dumps(main._this_device_report(SERVER, executed))


# -- What the device runs a Source's Gene with --

JIRA_ORIGIN = "https://jira.example.test"
JIRA_TOKEN_CONFIG = {"base_url": JIRA_ORIGIN, "auth_mode": "pat", "jql": "project = ACME"}
JIRA_SITE = CredentialSite(source_type="jira", origin=JIRA_ORIGIN)
JIRA_COOKIE_CONFIG = {"base_url": JIRA_ORIGIN, "auth_mode": "browser_cookie", "jql": "project = ACME"}
PUBLIC_DOCS_CONFIG = {"base_url": "https://docs.example.test/handbook/", "page_scope": "whole_site"}


@pytest.fixture
def keyring(monkeypatch) -> FakeKeyring:
    """The OS keyring this device's credential store reaches."""

    import sys

    fake = FakeKeyring()
    monkeypatch.setitem(sys.modules, "keyring", fake)
    return fake


def _store() -> DeviceCredentialStore:
    return device_credentials.device_credentials(SERVER)


def test_the_device_gene_runs_with_the_sources_secrets_and_its_origins_browser_session(keyring) -> None:
    store = _store()
    store.set("src-token", {"pat": "device-pat"}, site=JIRA_SITE)
    store.hold_session("src-cookie", "jira", JIRA_ORIGIN, "SESSION=device")

    assert store.gene_config("src-token", "jira", JIRA_TOKEN_CONFIG) == {**JIRA_TOKEN_CONFIG, "pat": "device-pat"}
    assert store.gene_config("src-cookie", "jira", JIRA_COOKIE_CONFIG) == {
        **JIRA_COOKIE_CONFIG,
        "jira_cookie": "SESSION=device",
    }
    with pytest.raises(DeviceCredentialsMissing, match="holds no token for Source src-other"):
        store.gene_config("src-other", "jira", JIRA_TOKEN_CONFIG)
    # A configuration that needs no credential runs with nothing stored.
    assert store.gene_config("src-public", "documentation_website", PUBLIC_DOCS_CONFIG) == PUBLIC_DOCS_CONFIG
    keyring.values.clear()
    with pytest.raises(DeviceCredentialsMissing, match="sign in to the Source again"):
        store.gene_config("src-cookie", "jira", JIRA_COOKIE_CONFIG)


def test_the_browser_session_is_checked_against_the_provider_on_the_device(keyring, monkeypatch) -> None:
    from apive.auth import browser_session

    store = _store()
    checked: list[tuple] = []

    async def accept(origin, cookie_header, tls_config):
        checked.append((origin, cookie_header))
        return {"name": "ada"}

    async def unreachable(origin, cookie_header, tls_config):
        raise httpx.ConnectError("All connection attempts failed")

    async def gateway_refuses(origin, cookie_header, tls_config):
        request = httpx.Request("GET", f"{origin}/rest/api/2/myself")
        raise httpx.HTTPStatusError(
            "Client error '403 Forbidden'", request=request, response=httpx.Response(403, request=request)
        )

    provider = browser_session.get_provider("jira")
    store.hold_session("src-cookie", "jira", JIRA_ORIGIN, "SESSION=device")
    config = {**JIRA_COOKIE_CONFIG, "jira_cookie": "SESSION=device"}
    monkeypatch.setitem(browser_session._PROVIDERS, "jira", replace(provider, validate_session=accept))
    asyncio.run(store.check_browser_session("jira", config))
    asyncio.run(store.check_browser_session("jira", JIRA_TOKEN_CONFIG))
    monkeypatch.setitem(browser_session._PROVIDERS, "jira", replace(provider, validate_session=unreachable))

    assert checked == [(JIRA_ORIGIN, "SESSION=device")]
    # A check that never reached the provider says nothing about the session:
    # its own error is raised, stays retryable, and the session is kept.
    with pytest.raises(httpx.ConnectError) as unreached:
        asyncio.run(store.check_browser_session("jira", config))
    assert failure_retryable(unreached.value)
    # A gateway that refuses this device, as one does off VPN, is not an expired session either.
    monkeypatch.setitem(browser_session._PROVIDERS, "jira", replace(provider, validate_session=gateway_refuses))
    with pytest.raises(httpx.HTTPStatusError, match="403 Forbidden"):
        asyncio.run(store.check_browser_session("jira", config))
    assert store.session("jira", JIRA_ORIGIN) == "SESSION=device"
    assert store.holds_credentials("src-cookie", "jira", config)


def test_a_session_the_provider_refuses_is_deleted_so_its_sources_ask_for_a_sign_in(keyring, monkeypatch) -> None:
    from apive.auth import browser_session
    from apive.auth.jira_auth import JiraAuthSessionMissingError

    store = _store()

    async def refuse(origin, cookie_header, tls_config):
        raise JiraAuthSessionMissingError("Jira browser session is expired or not accepted")

    provider = browser_session.get_provider("jira")
    monkeypatch.setitem(browser_session._PROVIDERS, "jira", replace(provider, validate_session=refuse))
    store.hold_session("src-issues", "jira", JIRA_ORIGIN, "SESSION=expired")
    store.hold_session("src-bugs", "jira", JIRA_ORIGIN, "SESSION=expired")
    assert store.holds_credentials("src-bugs", "jira", JIRA_COOKIE_CONFIG)

    with pytest.raises(DeviceCredentialsMissing, match="has expired"):
        asyncio.run(store.check_browser_session("jira", {**JIRA_COOKIE_CONFIG, "jira_cookie": "SESSION=expired"}))

    assert store.session("jira", JIRA_ORIGIN) is None
    assert not store.holds_credentials("src-issues", "jira", JIRA_COOKIE_CONFIG)
    assert not store.holds_credentials("src-bugs", "jira", JIRA_COOKIE_CONFIG)


def test_a_sign_in_during_the_check_keeps_its_new_session(keyring, monkeypatch) -> None:
    from apive.auth import browser_session
    from apive.auth.jira_auth import JiraAuthSessionMissingError

    store = _store()

    async def refuse_after_a_new_sign_in(origin, cookie_header, tls_config):
        store.hold_session("src-issues", "jira", JIRA_ORIGIN, "SESSION=new")
        raise JiraAuthSessionMissingError("Jira browser session is expired or not accepted")

    provider = browser_session.get_provider("jira")
    monkeypatch.setitem(
        browser_session._PROVIDERS, "jira", replace(provider, validate_session=refuse_after_a_new_sign_in)
    )
    store.hold_session("src-issues", "jira", JIRA_ORIGIN, "SESSION=expired")

    with pytest.raises(DeviceCredentialsMissing):
        asyncio.run(store.check_browser_session("jira", {**JIRA_COOKIE_CONFIG, "jira_cookie": "SESSION=expired"}))

    assert store.session("jira", JIRA_ORIGIN) == "SESSION=new"


# -- The lease answer --


def test_the_device_deletes_released_credentials_and_logs_only_when_contract_agreement_changes(keyring) -> None:
    store = _store()
    store.set("src-kept", {"pat": "kept"}, site=JIRA_SITE)
    store.set("src-moved", {"pat": "moved"}, site=JIRA_SITE)
    wiki = CredentialSite(source_type="confluence", origin="https://wiki.example.test")
    store.set_site(wiki, {"pat": "wiki"}, source_id="src-wiki")
    logged: list[str] = []
    answers = _lease_answers(store, log=logged.append)
    ours = declared_acquisition_contracts()
    other = {**ours, "jira": ours["jira"] + 1}

    def answer(contracts):
        # src-moved was deleted, moved to the server or moved to another device.
        return {
            "jobs": [],
            "server": {"version": "9.9.9", "acquisition_contracts": contracts},
            "sources": [{"id": "src-kept", "type": "jira", "config": JIRA_TOKEN_CONFIG}],
        }

    answers.observe(answer(ours), request=answers.request_number())
    answers.observe(answer(ours), request=answers.request_number())
    answers.observe(answer(other), request=answers.request_number())
    answers.observe(answer(other), request=answers.request_number())
    answers.observe(answer(ours), request=answers.request_number())

    assert store.source_ids() == frozenset({"src-kept"})
    assert [source["id"] for source in answers.sources] == ["src-kept"]
    assert (DEVICE_CREDENTIALS_KEYRING_SERVICE, f"{SERVER}#src-moved/pat") not in keyring.values
    assert store.site_secrets(wiki) is None
    assert len(logged) == 4
    assert "src-moved" in logged[0]
    assert logged[1] == "Deleted this device's token for https://wiki.example.test: none of its Sources here uses it."
    assert "9.9.9" in logged[2] and "apive upgrade" in logged[2]
    assert "match the server's again" in logged[3]


# -- credential_check --


def _capture_provider(monkeypatch):
    from apive.auth import browser_session

    async def capture(base_url, *, browser, tls_config):
        return browser_session.CapturedBrowserSession(
            origin=JIRA_ORIGIN, cookie_header="SESSION=captured", browser=browser, principal={"name": "ada"}
        )

    monkeypatch.setitem(
        browser_session._PROVIDERS, "jira", replace(browser_session.get_provider("jira"), capture_session=capture)
    )


def _check(payload, *, uploaded=None, opened=None):
    uploads: list[tuple] = []

    def upload(provider, captured):
        uploads.append((provider, captured.origin, captured.cookie_header))
        return uploaded or {"status": "active"}

    result = asyncio.run(
        run_credential_check(
            payload,
            credentials=_store(),
            open_gene=opened or (lambda source_id, config: pytest.fail("no Gene is opened")),
            upload_session=upload,
            browser="chrome",
        )
    )
    return result, uploads


def test_a_device_sources_browser_session_stays_in_the_devices_keyring(monkeypatch, keyring) -> None:
    _capture_provider(monkeypatch)

    result, uploads = _check(
        {"source_id": "src-cookie", "source_type": "jira", "executor": "device", "config": JIRA_COOKIE_CONFIG}
    )

    assert (result.authenticated, result.origin, result.error) == (True, JIRA_ORIGIN, None)
    assert uploads == []
    assert _store().session("jira", JIRA_ORIGIN) == "SESSION=captured"
    # The device now holds the Source, so its report names it.
    assert _store().source_ids() == frozenset({"src-cookie"})


def test_a_server_sources_browser_session_is_stored_on_the_server(monkeypatch, keyring) -> None:
    _capture_provider(monkeypatch)

    result, uploads = _check(
        {"source_id": "src-cookie", "source_type": "jira", "executor": "server", "config": JIRA_COOKIE_CONFIG}
    )
    changed, _ = _check(
        {"source_id": "src-cookie", "source_type": "jira", "executor": "server", "config": JIRA_COOKIE_CONFIG},
        uploaded={"code": "jira_principal_changed", "detail": {"origin": JIRA_ORIGIN, "new_principal_id": "bob"}},
    )

    assert result.authenticated is True
    assert uploads == [("jira", JIRA_ORIGIN, "SESSION=captured")]
    assert keyring.values == {}
    assert (changed.error, changed.new_principal_id, changed.retryable) == ("principal_changed", "bob", False)


def test_a_device_sources_token_is_checked_with_the_provider_through_the_types_health_check(keyring) -> None:
    _store().set("src-token", {"pat": "device-pat"}, site=JIRA_SITE)
    payload = {"source_id": "src-token", "source_type": "jira", "executor": "device", "config": JIRA_TOKEN_CONFIG}
    opened: list[dict] = []

    class Gene:
        def __init__(self, config):
            opened.append(config)

        async def authenticate(self):
            return None

        async def health_check(self):
            return (
                {"healthy": False, "status_code": 401, "error": "401 Unauthorized"}
                if self_refuses
                else {"healthy": True}
            )

        async def close(self):
            return None

    self_refuses = False
    accepted, _ = _check(payload, opened=lambda source_id, config: Gene(config))
    self_refuses = True
    refused, _ = _check(payload, opened=lambda source_id, config: Gene(config))
    missing, _ = _check({**payload, "source_id": "src-unknown"})

    assert accepted.authenticated is True
    assert opened[0] == {**JIRA_TOKEN_CONFIG, "pat": "device-pat"}
    assert (refused.error, refused.error_type, refused.retryable) == (
        "The provider did not accept the credential: 401 Unauthorized. Enter another token.",
        "ProviderRefused",
        False,
    )
    assert "holds no token for Source src-unknown" in (missing.error or "")


def test_a_device_sources_failed_sign_in_says_why_in_a_sentence_without_the_token(keyring, caplog) -> None:
    import logging

    import httpx

    _store().set("src-token", {"pat": "device-pat"}, site=JIRA_SITE)
    payload = {"source_id": "src-token", "source_type": "jira", "executor": "device", "config": JIRA_TOKEN_CONFIG}

    def gene(health=None, fault=None):
        class Gene:
            async def authenticate(self):
                return None

            async def health_check(self):
                if fault is not None:
                    raise fault
                return health

            async def close(self):
                return None

        return lambda source_id, config: Gene()

    answered = {
        "healthy": False,
        "status_code": 401,
        "error": "Client error '401 Unauthorized' for url 'https://jira.example.com/rest?pat=device-pat'\n"
        "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/401",
    }
    refused, _ = _check(payload, opened=gene(answered))
    rejected, _ = _check(payload, opened=gene({"healthy": False, "status_code": 400, "error": "400 Bad Request."}))
    unreachable, _ = _check(payload, opened=gene(fault=httpx.ConnectError("nodename nor servname provided")))
    with caplog.at_level(logging.ERROR, logger="apive.local_agent.credential_check"):
        faulted, _ = _check(payload, opened=gene(fault=KeyError("device-pat")))

    assert refused.error == (
        "The provider did not accept the credential: Client error '401 Unauthorized' for url "
        "'https://jira.example.com/rest?pat=[redacted]'. Enter another token."
    )
    assert rejected.error == (
        "The provider could not check the credential now: 400 Bad Request. "
        "Check the source's connection settings, then try again."
    )
    assert unreachable.error == (
        "This computer could not reach the provider. Check its network connection or VPN, then try again."
    )
    assert faulted.error is not None and "daemon log" in faulted.error
    assert "KeyError" in caplog.text and "health_check" in caplog.text
    assert "device-pat" not in caplog.text


def test_a_credential_check_with_a_sites_token_records_an_acceptance_or_a_refusal_for_the_source(keyring) -> None:
    store = _store()
    store.set_site(JIRA_SITE, {"pat": "site-pat"}, source_id="src-first")
    payload = {"source_id": "src-other", "source_type": "jira", "executor": "device", "config": JIRA_TOKEN_CONFIG}
    answers = iter(
        [
            {"healthy": False, "status_code": 503, "error": "503 Service Unavailable"},
            {"healthy": False, "status_code": 403, "error": "403 Forbidden"},
            {"healthy": True},
        ]
    )

    class Gene:
        def __init__(self, config):
            pass

        async def authenticate(self):
            return None

        async def health_check(self):
            return next(answers)

        async def close(self):
            return None

    unavailable, _ = _check(payload, opened=lambda source_id, config: Gene(config))
    assert unavailable.error_type == "ProviderUnavailable"
    assert store.token_of("src-other", "jira", JIRA_TOKEN_CONFIG).check == "pending"

    refused, _ = _check(payload, opened=lambda source_id, config: Gene(config))
    assert refused.error_type == "ProviderRefused"
    assert store.token_of("src-other", "jira", JIRA_TOKEN_CONFIG).check == "refused"

    accepted, _ = _check(payload, opened=lambda source_id, config: Gene(config))
    assert accepted.authenticated is True
    assert store.token_of("src-other", "jira", JIRA_TOKEN_CONFIG).check == "accepted"
    assert store.holds_credentials("src-other", "jira", JIRA_TOKEN_CONFIG)


# -- The device's Sources in `apive daemon status` --


class _StatusClient:
    status: dict = {}

    def __init__(self, *, target, api_token):
        self.target = target

    def get_local_agent_status(self):
        return self.status


def _this_device() -> str:
    return DeviceIdentityStore(device_identity.device_identity_path()).ensure().device_id


def _status(sources, contracts=None, *, device_id: str | None = None) -> dict:
    if device_id is not None:
        sources = [{**source, "execution_device_id": device_id} for source in sources]
    return {
        "status": "online",
        "last_seen_at": None,
        "devices": [],
        "sources": sources,
        "server": {
            "version": installed_version(),
            "acquisition_contracts": contracts or declared_acquisition_contracts(),
        },
        "checked_at": "2026-11-26T09:00:00+00:00",
        "stale_after_seconds": 90,
    }


@pytest.fixture
def daemon(monkeypatch):
    from tests.local_agent.test_daemon_service import FakeServiceManager

    monkeypatch.setattr(main, "_daemon_service_manager", FakeServiceManager)
    monkeypatch.setattr(main, "ToolClient", _StatusClient)
    monkeypatch.setattr(main, "_local_agent_status_payload", lambda ctx, verbose: {"status": "running"})
    return _StatusClient


def test_daemon_status_lists_each_source_this_device_runs_as_ready_or_waiting_with_what_moves_it_on(
    daemon, keyring, tmp_path
):
    from click.testing import CliRunner

    _store().set("src-ready", {"pat": "device-pat"}, site=JIRA_SITE)
    _store().set("src-notion", {"token": "device-token"}, site=None)
    ours = declared_acquisition_contracts()
    here = _this_device()
    missing_folder = str(tmp_path / "notes")
    daemon.status = _status(
        [
            {"id": "src-ready", "name": "Ready", "type": "jira", "config": JIRA_TOKEN_CONFIG},
            {"id": "src-token", "name": "Token", "type": "jira", "config": JIRA_TOKEN_CONFIG},
            {"id": "src-cookie", "name": "Cookie", "type": "jira", "config": JIRA_COOKIE_CONFIG},
            {"id": "src-notion", "name": "Notes", "type": "notion", "config": {}},
            {"id": "src-public", "name": "Docs", "type": "documentation_website", "config": PUBLIC_DOCS_CONFIG},
            {"id": "src-folder", "name": "Folder", "type": "local_markdown", "config": {"root": missing_folder}},
        ],
        contracts={**ours, "notion": ours["notion"] + 1},
        device_id=here,
    )
    daemon.status["sources"].append(
        {"id": "src-desk", "name": "Desk", "type": "jira", "config": JIRA_TOKEN_CONFIG, "execution_device_id": "dev-x"}
    )

    result = CliRunner().invoke(main.cli, ["daemon", "status"], env={"APIVE_CLI_CONFIG": str(tmp_path / "c.toml")})

    assert result.exit_code == 0, result.output
    states = {entry["id"]: entry for entry in json.loads(result.output)["sources"]}
    assert states["src-ready"]["state"] == "ready"
    assert states["src-token"]["state"] == "waits_for_credential"
    assert "Configure" in states["src-token"]["instruction"]
    assert states["src-cookie"]["state"] == "waits_for_credential"
    assert "Sign in" in states["src-cookie"]["instruction"]
    assert (states["src-notion"]["state"], states["src-notion"]["command"]) == ("waits_for_update", "apive upgrade")
    assert states["src-public"]["state"] == "ready"
    assert (states["src-folder"]["state"], states["src-folder"]["missing"]) == (
        "misses_location",
        [{"field": "root", "path": missing_folder}],
    )
    # Another device's Source is that device's to report.
    assert "src-desk" not in states
