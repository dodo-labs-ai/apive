"""Sealed token entry: a token typed in Configure reaches the device's keyring, and the server never holds it (ADR 0058).

The admin UI queues a ``credential_key`` job on the Source's execution
device, seals the token to the public key it answers, and queues a
``credential_store`` job with the sealed token. The daemon opens it with the
binding it builds from the job, signs in to the provider with it, and stores
it for the Source's site or for the Source alone.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from apive.local_agent.device_credentials import (
    DEVICE_CREDENTIALS_KEYRING_SERVICE,
    CredentialSite,
    DeviceCredentialStore,
    credential_site,
)
from apive.local_agent.credential_check import SITE_TOKEN_RETRY_SECONDS, SiteTokenChecks
from apive.local_agent.device_report import SourceToken, declared_acquisition_contracts
from apive.local_agent.sealed_entry import (
    CREDENTIAL_ENTRY_UNREADABLE,
    CREDENTIAL_KEY_EXPIRED,
    EntryBinding,
    EntryKeys,
    run_credential_key,
    run_credential_store,
    seal,
)
from apive.source_types.descriptor import SourceTypeDescriptor
from apive.storage.database import Database
from tests.support.device_report_fixture import DEVICE_ID, device_report
from tests.local_agent.test_daemon_service import FakeKeyring
from tests.server.test_device_sources import JIRA_COOKIE_CONFIG, JIRA_TOKEN_CONFIG, OWNER, PRINCIPAL_HEADER, _app, _source

SERVER = "https://apive.example.test"
WORKSPACE = "ws-a"
NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
JIRA_SITE = CredentialSite(source_type="jira", origin="https://jira.example.test")
TOKEN = "jira-pat-0123456789"


class _Gene:
    """The type's Gene as the store job opens it: records the configuration; its health check refuses a token it is told to."""

    opened: list[dict] = []
    refuse_with: str | None = None
    refuse_status: int = 401

    def __init__(self, config) -> None:
        _Gene.opened.append(dict(config))

    async def authenticate(self) -> None:
        return None

    async def health_check(self) -> dict:
        if _Gene.refuse_with is not None:
            return {"healthy": False, "status_code": _Gene.refuse_status, "error": _Gene.refuse_with}
        return {"healthy": True}

    async def close(self) -> None:
        return None


@pytest.fixture
def database(tmp_path):
    database = Database(str(tmp_path / "sources.db"))
    asyncio.run(database.connect())
    try:
        yield database
    finally:
        asyncio.run(database.close())


@pytest.fixture(autouse=True)
def _gene():
    _Gene.opened = []
    _Gene.refuse_with = None
    _Gene.refuse_status = 401


def _store(tmp_path) -> DeviceCredentialStore:
    return DeviceCredentialStore(tmp_path / "device-credentials.json", server=SERVER, keyring_store=FakeKeyring())


def _key(keys: EntryKeys, source_id: str = "src-a", *, key_job_id: str = "laj-key", now: datetime = NOW) -> str:
    result = run_credential_key(
        {"source_id": source_id}, key_job_id=key_job_id, workspace_id=WORKSPACE, keys=keys, now=now
    )
    assert result.error is None and result.public_key
    return result.public_key


def _payload(sealed, *, source_id="src-a", scope="site", key_job_id="laj-key", config=JIRA_TOKEN_CONFIG) -> dict:
    return {
        "source_id": source_id,
        "source_type": "jira",
        "executor": "device",
        "config": config,
        "key_job_id": key_job_id,
        "scope": scope,
        "sealed": sealed,
    }


def _binding(*, source_id="src-a", scope="site", key_job_id="laj-key", workspace_id=WORKSPACE, site=JIRA_SITE.key):
    return EntryBinding(key_job_id=key_job_id, workspace_id=workspace_id, source_id=source_id, scope=scope, site=site)


def _site_checks(store, *, log=None, clock=None) -> SiteTokenChecks:
    return SiteTokenChecks(
        store,
        open_gene=lambda source_type, source_id, config: _Gene(config),
        log=log if log is not None else (lambda message: None),
        **({"clock": clock} if clock is not None else {}),
    )


def _run(payload, keys, store, *, now=NOW):
    return asyncio.run(
        run_credential_store(
            payload,
            workspace_id=WORKSPACE,
            keys=keys,
            credentials=store,
            open_gene=lambda source_id, config: _Gene(config),
            now=now,
        )
    )


def test_a_sealed_token_opens_on_the_device_signs_in_and_serves_every_source_of_its_site(tmp_path) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    sealed = seal(_key(keys), _binding(), {"pat": TOKEN})

    result = _run(_payload(sealed), keys, store)

    assert (result.authenticated, result.error, result.origin) == (True, None, JIRA_SITE.origin)
    assert _Gene.opened == [{**JIRA_TOKEN_CONFIG, "pat": TOKEN}]
    assert TOKEN not in json.dumps(sealed)
    assert store.token_of("src-a", "jira", JIRA_TOKEN_CONFIG) == SourceToken(
        scope="site", site=JIRA_SITE.key, check="accepted"
    )
    # Another Jira Source at the same origin is ready without entering the token again, once it signs in with it.
    assert not store.holds_credentials("src-b", "jira", JIRA_TOKEN_CONFIG)
    _site_checks(store).check([{"id": "src-b", "type": "jira", "config": JIRA_TOKEN_CONFIG}])
    assert store.holds_credentials("src-b", "jira", JIRA_TOKEN_CONFIG)
    assert store.gene_config("src-b", "jira", JIRA_TOKEN_CONFIG)["pat"] == TOKEN
    # A Source of another origin, or another type at the origin, is not.
    other_origin = {**JIRA_TOKEN_CONFIG, "base_url": "https://jira.other.test"}
    assert not store.holds_credentials("src-c", "jira", other_origin)
    assert not store.holds_credentials("src-d", "confluence", {"base_url": JIRA_SITE.origin, "spaces": ["ENG"]})


def test_a_sites_token_not_accepted_for_one_source_stays_refused_until_the_site_gets_a_new_token(tmp_path) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    assert _run(_payload(seal(_key(keys), _binding(), {"pat": TOKEN})), keys, store).authenticated is True
    logged: list[str] = []
    checks = _site_checks(store, log=logged.append)
    other = [{"id": "src-b", "type": "jira", "config": JIRA_TOKEN_CONFIG}]

    _Gene.refuse_with, _Gene.refuse_status = "401 Unauthorized", 401
    checks.check(other)
    checks.check(other)

    assert len(_Gene.opened) == 2  # the entry, then one check for src-b
    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG) == SourceToken(
        scope="site", site=JIRA_SITE.key, check="refused", refused_status=401
    )
    assert not store.holds_credentials("src-b", "jira", JIRA_TOKEN_CONFIG)
    assert logged == [
        "https://jira.example.test refused this device's jira token for Source src-b: "
        "The provider did not accept the credential: 401 Unauthorized. "
        "Enter a token for that Source in its Configure page in Apive."
    ]
    # A token the provider does not accept is not checked again by itself, not even by a daemon that starts anew.
    _site_checks(store).check(other)
    assert len(_Gene.opened) == 2

    # A new token for the site is checked again for every other Source.
    _Gene.refuse_with = None
    sealed = seal(_key(keys, key_job_id="laj-new"), _binding(key_job_id="laj-new"), {"pat": "new-token"})
    assert _run(_payload(sealed, key_job_id="laj-new"), keys, store).authenticated is True
    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG).check == "pending"
    checks.check(other)
    assert store.holds_credentials("src-b", "jira", JIRA_TOKEN_CONFIG)


@pytest.mark.parametrize("status", [404, 403])
def test_a_sites_token_refused_for_what_a_source_reads_is_checked_again_by_itself(tmp_path, status) -> None:
    # GitHub answers 404 for a repository the token's account cannot see. Once the owner gives it access, the
    # Source uses its site's token without the token being entered again.
    keys, store = EntryKeys(), _store(tmp_path)
    assert _run(_payload(seal(_key(keys), _binding(), {"pat": TOKEN})), keys, store).authenticated is True
    now = [0.0]
    logged: list[str] = []
    checks = _site_checks(store, log=logged.append, clock=lambda: now[0])
    other = [{"id": "src-b", "type": "jira", "config": JIRA_TOKEN_CONFIG}]

    _Gene.refuse_with, _Gene.refuse_status = f"{status} refused", status
    checks.check(other)
    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG).refused_status == status
    assert logged[0].endswith(
        "Give the token's account access to what the Source reads, and the device checks it again by itself, "
        "or enter a token for that Source in its Configure page in Apive."
    )

    # Checked again 15 minutes later, then after twice as long each time it is still refused, up to six hours.
    opened = len(_Gene.opened)
    waits = []
    for _ in range(7):
        start = now[0]
        while len(_Gene.opened) == opened:
            now[0] += 60
            checks.check(other)
        opened = len(_Gene.opened)
        waits.append(now[0] - start)
    assert waits == [15 * 60, 30 * 60, 60 * 60, 120 * 60, 240 * 60, 360 * 60, 360 * 60]
    assert len(logged) == 1  # a refusal is logged once

    # The owner gave the token access: the next check accepts it, and the Source runs with the site's token.
    _Gene.refuse_with = None
    now[0] += 360 * 60
    checks.check(other)
    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG) == SourceToken(
        scope="site", site=JIRA_SITE.key, check="accepted"
    )
    assert store.holds_credentials("src-b", "jira", JIRA_TOKEN_CONFIG)


def test_a_refusal_recorded_without_its_status_is_checked_again_once_the_daemon_starts(tmp_path) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    assert _run(_payload(seal(_key(keys), _binding(), {"pat": TOKEN})), keys, store).authenticated is True
    use = store.credential_in_use("src-b", "jira", JIRA_TOKEN_CONFIG)
    store.record_answer("src-b", use, accepted=False)  # as a device recorded it before statuses were kept
    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG).refused_status is None

    _Gene.refuse_with = None
    _site_checks(store).check([{"id": "src-b", "type": "jira", "config": JIRA_TOKEN_CONFIG}])

    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG).check == "accepted"


@pytest.mark.parametrize("no_answer", ["unreachable", "503"])
def test_a_site_token_check_without_an_answer_stays_pending_and_is_made_again_a_minute_later(
    tmp_path, monkeypatch, no_answer
) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    assert _run(_payload(seal(_key(keys), _binding(), {"pat": TOKEN})), keys, store).authenticated is True
    now = [0.0]
    logged: list[str] = []
    checks = _site_checks(store, log=logged.append, clock=lambda: now[0])
    other = [{"id": "src-b", "type": "jira", "config": JIRA_TOKEN_CONFIG}]

    async def unanswered(self) -> dict:
        if no_answer == "unreachable":
            raise httpx.ConnectError("jira.example.test did not answer")
        return {"healthy": False, "status_code": 503, "error": "503 Service Unavailable"}

    with monkeypatch.context() as patched:
        patched.setattr(_Gene, "health_check", unanswered)
        checks.check(other)
        now[0] = SITE_TOKEN_RETRY_SECONDS - 1
        checks.check(other)
        now[0] = SITE_TOKEN_RETRY_SECONDS
        checks.check(other)
    assert len(_Gene.opened) == 3  # the entry, then a check now and one a minute later
    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG).check == "pending"
    assert len(logged) == 1 and logged[0].startswith(
        "Could not check this device's jira token for https://jira.example.test with Source src-b:"
    )

    now[0] = 2 * SITE_TOKEN_RETRY_SECONDS
    checks.check(other)
    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG).check == "accepted"


def test_the_answer_of_a_check_made_with_a_replaced_site_token_is_dropped(tmp_path) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    assert _run(_payload(seal(_key(keys), _binding(), {"pat": TOKEN})), keys, store).authenticated is True
    used = store.credential_in_use("src-b", "jira", JIRA_TOKEN_CONFIG)
    assert used is not None and used.scope == "site"
    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG).check == "pending"

    # Another process stores a new token for the site while a check with the old one is out.
    store.set_site(JIRA_SITE, {"pat": "new-token"}, source_id="src-a")
    store.record_answer("src-b", used, accepted=True)

    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG).check == "pending"


def test_a_sources_own_token_is_reported_and_released_sources_leave_the_sites_lists(tmp_path) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    assert _run(_payload(seal(_key(keys), _binding(), {"pat": TOKEN})), keys, store).authenticated is True
    sealed = seal(
        _key(keys, "src-b", key_job_id="laj-b"),
        _binding(source_id="src-b", scope="source", key_job_id="laj-b"),
        {"pat": "own"},
    )
    assert _run(_payload(sealed, source_id="src-b", scope="source", key_job_id="laj-b"), keys, store).authenticated

    assert store.token_of("src-b", "jira", JIRA_TOKEN_CONFIG) == SourceToken(scope="source")
    assert store.token_of("src-c", "confluence", {"base_url": JIRA_SITE.origin, "spaces": ["ENG"]}) is None

    store.keep_only(
        request=store.lease_request_number(),
        executed=[
            {"id": "src-b", "type": "jira", "config": JIRA_TOKEN_CONFIG},
            {"id": "src-c", "type": "jira", "config": JIRA_TOKEN_CONFIG},
        ],
    )
    # src-a is gone: the site's token stays for src-c, which still waits for its check, and no longer names src-a.
    assert store.site_secrets(JIRA_SITE) == {"pat": TOKEN}
    assert store.token_of("src-c", "jira", JIRA_TOKEN_CONFIG).check == "pending"
    assert "src-a" not in (tmp_path / "device-credentials.json").read_text(encoding="utf-8")


def test_a_key_opens_one_entry_and_none_once_it_expires(tmp_path) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    sealed = seal(_key(keys), _binding(), {"pat": TOKEN})
    assert _run(_payload(sealed), keys, store).authenticated is True

    again = _run(_payload(sealed), keys, store)
    late_sealed = seal(_key(keys, key_job_id="laj-late"), _binding(key_job_id="laj-late"), {"pat": TOKEN})
    late = _run(_payload(late_sealed, key_job_id="laj-late"), keys, store, now=NOW + timedelta(minutes=10))

    assert (again.error_type, again.retryable) == (CREDENTIAL_KEY_EXPIRED, False)
    assert late.error_type == CREDENTIAL_KEY_EXPIRED


@pytest.mark.parametrize(
    "sealed_for",
    [
        {"workspace_id": "ws-other"},
        {"source_id": "src-other"},
        {"scope": "source"},
        {"site": "jira https://jira.other.test"},
    ],
)
def test_a_token_sealed_for_another_workspace_source_scope_or_site_does_not_open(tmp_path, sealed_for) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    sealed = seal(_key(keys), _binding(**sealed_for), {"pat": TOKEN})

    result = _run(_payload(sealed), keys, store)

    assert result.error_type == CREDENTIAL_ENTRY_UNREADABLE
    assert _Gene.opened == []
    assert store.site_secrets(JIRA_SITE) is None


def test_a_key_made_for_one_source_does_not_open_anothers_entry(tmp_path) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    sealed = seal(_key(keys, "src-a"), _binding(source_id="src-b"), {"pat": TOKEN})

    assert _run(_payload(sealed, source_id="src-b"), keys, store).error_type == CREDENTIAL_KEY_EXPIRED


def test_a_token_the_provider_refuses_is_not_stored_and_its_value_is_not_in_the_result(tmp_path) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    _Gene.refuse_with = f"401 Unauthorized for token {TOKEN}"
    sealed = seal(_key(keys), _binding(), {"pat": TOKEN})

    result = _run(_payload(sealed), keys, store)

    assert result.authenticated is None
    assert result.error == (
        "The provider did not accept the credential: 401 Unauthorized for token [redacted]. Enter another token."
    )
    assert store.site_secrets(JIRA_SITE) is None


@pytest.mark.parametrize(
    ("secrets", "message"),
    [
        ({"pat": TOKEN, "password": "x"}, "fields this source does not have"),
        ({"pat": " "}, "Enter the token."),
        ({}, "Enter the token."),
    ],
)
def test_an_entry_must_hold_exactly_the_types_token_fields(tmp_path, secrets, message) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    sealed = seal(_key(keys), _binding(), secrets)

    result = _run(_payload(sealed), keys, store)

    assert result.error_type == CREDENTIAL_ENTRY_UNREADABLE and message in (result.error or "")
    assert _Gene.opened == []


def test_a_sources_own_token_replaces_its_sites_whole_and_storing_for_the_site_removes_it(tmp_path) -> None:
    keys, store = EntryKeys(), _store(tmp_path)
    store.set_site(JIRA_SITE, {"pat": "site-token"}, source_id="src-b")
    own = seal(_key(keys), _binding(scope="source"), {"pat": "own-token"})

    assert _run(_payload(own, scope="source"), keys, store).authenticated is True
    assert store.gene_config("src-a", "jira", JIRA_TOKEN_CONFIG)["pat"] == "own-token"
    assert store.gene_config("src-b", "jira", JIRA_TOKEN_CONFIG)["pat"] == "site-token"

    for_site = seal(_key(keys, key_job_id="laj-2"), _binding(key_job_id="laj-2"), {"pat": "new-site-token"})
    assert _run(_payload(for_site, key_job_id="laj-2"), keys, store).authenticated is True
    assert store.get("src-a") is None
    assert store.gene_config("src-a", "jira", JIRA_TOKEN_CONFIG)["pat"] == "new-site-token"


def test_a_token_serves_only_the_origin_it_was_entered_for(tmp_path) -> None:
    store = _store(tmp_path)
    store.set("src-a", {"pat": "own-token"}, site=JIRA_SITE)
    elsewhere = {**JIRA_TOKEN_CONFIG, "base_url": "https://attacker.example.test"}

    assert not store.holds_credentials("src-a", "jira", elsewhere)
    assert store.secrets("src-a", "jira", elsewhere) == {}


def test_a_sites_token_is_deleted_once_no_source_the_lease_answer_names_uses_it(tmp_path) -> None:
    store = _store(tmp_path)
    repo_site = credential_site("github_repo", {"repo_url": "https://github.com/acme/docs"})
    assert repo_site is not None
    store.set_site(JIRA_SITE, {"pat": "jira-token"}, source_id="src-a")
    store.set_site(repo_site, {"pat": "github-token"}, source_id="src-repo")
    store.set("src-own", {"pat": "own"}, site=JIRA_SITE)
    public_repo = {"id": "src-repo", "type": "github_repo", "config": {"repo_url": "https://github.com/acme/docs"}}

    # A Source with a token of its own and a browser-session Source do not use the site's token.
    released = store.keep_only(
        request=store.lease_request_number(),
        executed=[
            {"id": "src-own", "type": "jira", "config": JIRA_TOKEN_CONFIG},
            {"id": "src-cookie", "type": "jira", "config": JIRA_COOKIE_CONFIG},
            public_repo,
        ],
    )

    assert released == ([], [JIRA_SITE])
    assert store.site_secrets(JIRA_SITE) is None
    # A public repository still shows its optional token field, so it keeps the site's token.
    assert store.site_secrets(repo_site) == {"pat": "github-token"}
    assert (DEVICE_CREDENTIALS_KEYRING_SERVICE, f"{SERVER}#jira@{JIRA_SITE.origin}/pat") not in store.keyring.values  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("HTTPS://Jira.Example.TEST:443/browse", "https://jira.example.test"),
        ("http://jira.example.test:8080/", "http://jira.example.test:8080"),
        ("https://[::1]:8443/jira", "https://[::1]:8443"),
    ],
)
def test_a_site_is_the_types_lower_case_origin_without_a_default_port(url, origin) -> None:
    assert credential_site("jira", {"base_url": url}) == CredentialSite(source_type="jira", origin=origin)
    assert credential_site("jira", {"base_url": "not a url"}) is None
    assert credential_site("notion", {"token": "x"}) is None


def test_a_types_credential_site_field_is_one_of_its_namespace_fields() -> None:
    with pytest.raises(ValueError, match="not a namespace field"):
        SourceTypeDescriptor(source_type="tracker", gene="x:y", credential_site_field="base_url")


# -- Through the routes --


def _lease(client):
    return client.post(
        "/api/cloud/local-agent/jobs/lease",
        headers={PRINCIPAL_HEADER: OWNER},
        json={"limit": 1, "device": device_report().to_payload()},
    ).json()["jobs"]


def _complete(client, job, result):
    return client.post(
        f"/api/cloud/local-agent/jobs/{job['job_id']}/complete",
        headers={PRINCIPAL_HEADER: OWNER},
        json={"status": "succeeded", "attempt_count": 1, "device_id": DEVICE_ID, "result": result},
    )


def _queue(client, operation, payload=None, *, source_id="src-device", user=OWNER):
    return client.post(
        "/api/v1/local-agent/jobs",
        headers={PRINCIPAL_HEADER: user},
        json={"source_id": source_id, "source_type": "jira", "operation": operation, "payload": payload or {}},
    )


def test_a_token_entered_through_the_routes_reaches_the_devices_keyring_and_the_server_holds_it_sealed(
    tmp_path, database
) -> None:
    _source(database, "src-device", executor="device")
    keys, store = EntryKeys(), _store(tmp_path)

    with TestClient(_app(tmp_path, database)) as client:
        assert _queue(client, "credential_key").status_code == 201
        [key_job] = _lease(client)
        key = run_credential_key(
            key_job["payload"], key_job_id=key_job["job_id"], workspace_id=key_job["workspace_id"], keys=keys, now=NOW
        )
        assert _complete(client, key_job, key.model_dump()).status_code == 200
        binding = EntryBinding(
            key_job_id=key_job["job_id"],
            workspace_id=key_job["workspace_id"],
            source_id="src-device",
            scope="site",
            site=JIRA_SITE.key,
        )
        sealed = seal(key.public_key or "", binding, {"pat": TOKEN})
        entry = {"key_job_id": key_job["job_id"], "scope": "site", "sealed": sealed}
        queued = _queue(client, "credential_store", entry)
        [store_job] = _lease(client)

    assert queued.status_code == 201, queued.text
    assert store_job["payload"] == {
        "source_id": "src-device",
        "source_type": "jira",
        "executor": "device",
        "config": JIRA_TOKEN_CONFIG,
        **entry,
    }
    result = asyncio.run(
        run_credential_store(
            store_job["payload"],
            workspace_id=store_job["workspace_id"],
            keys=keys,
            credentials=store,
            open_gene=lambda source_id, config: _Gene(config),
            now=NOW,
        )
    )
    assert result.authenticated is True
    assert store.site_secrets(JIRA_SITE) == {"pat": TOKEN}
    rows = asyncio.run(database.db.execute_fetchall("SELECT payload_json, result_json FROM local_agent_jobs"))
    assert all(TOKEN not in json.dumps(list(row)) for row in rows)


def test_the_store_job_names_a_succeeded_recent_key_job_of_the_same_source_and_owner(tmp_path, database) -> None:
    _source(database, "src-device", executor="device")
    _source(database, "src-second", executor="device")
    _source(database, "src-cookie", executor="device", config=JIRA_COOKIE_CONFIG)
    _source(database, "src-server", executor="server")
    _source(database, "src-no-site", executor="device", config={**JIRA_TOKEN_CONFIG, "base_url": "not a url"})
    sealed = {"public_key": "AA", "iv": "AA", "ciphertext": "AA"}

    def key_job_column(column: str, value: str) -> None:
        asyncio.run(
            database.db.execute(
                f"UPDATE local_agent_jobs SET {column} = ? WHERE job_id = ?", (value, key_job["job_id"])
            )
        )
        asyncio.run(database.db.commit())

    with TestClient(_app(tmp_path, database)) as client:
        assert _queue(client, "credential_key").status_code == 201
        queued_key = _queue(client, "credential_store", {"key_job_id": "laj-none", "scope": "site", "sealed": sealed})
        [key_job] = _lease(client)
        not_done = _queue(
            client, "credential_store", {"key_job_id": key_job["job_id"], "scope": "site", "sealed": sealed}
        )
        assert _complete(client, key_job, {"operation": "credential_key", "public_key": "AA"}).status_code == 200
        entry = {"key_job_id": key_job["job_id"], "scope": "site", "sealed": sealed}
        other_source = _queue(client, "credential_store", entry, source_id="src-second")
        other_owner = _queue(client, "credential_store", entry, user="owner-b")
        malformed = _queue(client, "credential_store", {**entry, "sealed": {**sealed, "extra": "x"}})
        cookie = _queue(client, "credential_key", source_id="src-cookie")
        server = _queue(client, "credential_key", source_id="src-server")
        oversized = _queue(client, "credential_store", {**entry, "sealed": {**sealed, "ciphertext": "A" * 16385}})
        no_site = _queue(client, "credential_store", entry, source_id="src-no-site")
        accepted = _queue(client, "credential_store", entry)
        key_job_column("device_id", "dev-other")
        other_device = _queue(client, "credential_store", entry)
        key_job_column("device_id", DEVICE_ID)
        key_job_column("workspace_id", "ws-other")
        other_workspace = _queue(client, "credential_store", entry)
        key_job_column("workspace_id", key_job["workspace_id"])
        key_job_column("finished_at", (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat())
        stale = _queue(client, "credential_store", entry)

    assert (queued_key.status_code, queued_key.json()["detail"]["code"]) == (409, "credential_key_not_ready")
    assert (not_done.status_code, not_done.json()["detail"]["code"]) == (409, "credential_key_not_ready")
    assert (other_source.status_code, other_source.json()["detail"]["code"]) == (409, "credential_key_not_ready")
    assert other_owner.status_code == 403
    assert (malformed.status_code, malformed.json()["detail"]["code"]) == (400, "credential_store_entry_invalid")
    assert (cookie.status_code, cookie.json()["detail"]["code"]) == (400, "token_entry_requires_token")
    assert (server.status_code, server.json()["detail"]["code"]) == (400, "token_entry_requires_device_source")
    assert (oversized.status_code, oversized.json()["detail"]["code"]) == (400, "credential_store_entry_invalid")
    assert (no_site.status_code, no_site.json()["detail"]["code"]) == (400, "credential_store_scope_invalid")
    assert accepted.status_code == 201, accepted.text
    assert (other_device.status_code, other_device.json()["detail"]["code"]) == (409, "credential_key_not_ready")
    assert (other_workspace.status_code, other_workspace.json()["detail"]["code"]) == (409, "credential_key_not_ready")
    assert (stale.status_code, stale.json()["detail"]["code"]) == (409, CREDENTIAL_KEY_EXPIRED)


def test_a_setup_job_is_leased_before_an_older_sync_job(database) -> None:
    from apive.local_agent.source_contract import LOCAL_AGENT_SYNC_OPERATIONS

    sync_operation = sorted(LOCAL_AGENT_SYNC_OPERATIONS - {"document_acquisition"})[0]
    for job_id, operation, created in [
        ("laj-sync", sync_operation, NOW),
        ("laj-setup", "credential_key", NOW + timedelta(minutes=1)),
    ]:
        asyncio.run(
            database.insert_local_agent_job(
                job_id=job_id,
                source_id="src-device",
                source_type="jira",
                operation=operation,
                payload={},
                created_by_user_id=OWNER,
                execution_owner_user_id=OWNER,
                workspace_id=WORKSPACE,
                now=created,
            )
        )

    leased = [
        asyncio.run(
            database.lease_local_agent_jobs(
                user_id=OWNER,
                device=device_report(),
                acquisition_contracts=declared_acquisition_contracts(),
                limit=1,
                lease_seconds=60,
                now=NOW + timedelta(minutes=2),
            )
        )[0]["job_id"]
        for _ in range(2)
    ]

    assert leased == ["laj-setup", "laj-sync"]


def test_the_device_opens_the_admin_uis_known_answer_vector() -> None:
    """The vector admin/src/features/sources/model/sealedEntry.test.ts seals with WebCrypto, byte for byte."""

    from cryptography.hazmat.primitives.asymmetric import ec

    from apive.local_agent import sealed_entry

    device = ec.derive_private_key(0x1F2E3D4C5B6A79881F2E3D4C5B6A79881F2E3D4C5B6A79881F2E3D4C5B6A7988, ec.SECP256R1())
    binding = EntryBinding(
        key_job_id="laj-vector",
        workspace_id="ws-vector",
        source_id="src-vector",
        scope="site",
        site="jira https://jira.example.test",
    )
    sealed = {
        "public_key": "BBYLBhUVnrvff9SxGU1CsphsayzMrXmVIbizJikrZBmzk6IOEkrSpW7Op0-NroTY2R0PWsSjPyISJtFoHNElUso",
        "iv": "AAECAwQFBgcICQoL",
        "ciphertext": "aU1e4ePPM44dFZKQWkGp-Etuyrc2L0HaHnQWw_HFHpghG6v2lLI",
    }

    assert sealed_entry._open(device, sealed, binding) == {"pat": "vector-token"}
    with pytest.raises(sealed_entry.SealedEntryRefused):
        sealed_entry._open(device, {**sealed, "public_key": sealed["public_key"][:-4] + "AAAA"}, binding)


def test_the_daemon_runs_both_entry_jobs_with_one_key_and_reports_results_their_models_describe(
    monkeypatch, tmp_path
) -> None:
    from apive import main
    from apive.local_agent import device_credentials as device_credentials_module
    from apive.local_agent import sealed_entry
    from apive.local_agent.setup_results import SETUP_RESULT_MODELS
    from tests.test_cli_agent_tools import _cloud_test_client

    client = _cloud_test_client()
    store = DeviceCredentialStore(
        tmp_path / "device-credentials.json", server=client.target.origin, keyring_store=FakeKeyring()
    )
    monkeypatch.setattr(sealed_entry, "DAEMON_ENTRY_KEYS", EntryKeys())
    monkeypatch.setattr(device_credentials_module, "device_credentials", lambda server: store)
    monkeypatch.setattr("apive.genes.gene_class", lambda source_type: lambda *, config, source_id: _Gene(config))

    def run(job_id, operation, payload):
        job = {"job_id": job_id, "workspace_id": WORKSPACE, "operation": operation, "payload": payload}
        result = main._run_cloud_local_agent_job(job, client)
        assert SETUP_RESULT_MODELS[operation].model_validate(result).model_dump() == result
        return result

    key = run("laj-key", "credential_key", {"source_id": "src-a", "source_type": "jira"})
    sealed = seal(key["public_key"], _binding(), {"pat": TOKEN})
    stored = run("laj-store", "credential_store", _payload(sealed))

    assert (key["key_job_id"], key["workspace_id"]) == ("laj-key", WORKSPACE)
    assert (stored["authenticated"], stored["error"]) == (True, None)
    assert store.site_secrets(JIRA_SITE) == {"pat": TOKEN}


def test_a_sealed_token_entry_completes_while_the_daemon_holds_an_acquisition_open(tmp_path, database) -> None:
    """ADR 0059: the daemon's setup lane runs both entry jobs while its sync lane acquires another Source."""

    import threading

    from apive.local_agent.runner import LocalAgentRunner
    from apive.local_agent.state import LocalAgentStateStore

    _source(database, "src-device", executor="device")
    _source(database, "src-acquired", executor="device")
    asyncio.run(
        database.insert_local_agent_job(
            job_id="laj-acquire",
            source_id="src-acquired",
            source_type="jira",
            operation="document_acquisition",
            payload={},
            created_by_user_id=OWNER,
            execution_owner_user_id=OWNER,
            workspace_id=WORKSPACE,
            device_id=DEVICE_ID,
        )
    )
    keys, store = EntryKeys(), _store(tmp_path)
    acquiring, keyed, stored = threading.Event(), threading.Event(), threading.Event()
    key_jobs: list[tuple[dict, str]] = []

    with TestClient(_app(tmp_path, database)) as client:

        def lease(*, limit, wait_seconds, lease_seconds, lane):
            body = {"limit": limit, "lease_seconds": lease_seconds, "lane": lane}
            body["device"] = device_report(("src-acquired",)).to_payload()
            return client.post("/api/cloud/local-agent/jobs/lease", headers={PRINCIPAL_HEADER: OWNER}, json=body).json()

        def complete(job_id, attempt_count, status, result, error=None):
            body = {"status": status, "attempt_count": attempt_count, "device_id": DEVICE_ID, "result": result}
            return client.post(
                f"/api/cloud/local-agent/jobs/{job_id}/complete", headers={PRINCIPAL_HEADER: OWNER}, json=body
            ).json()

        def handle(job):
            if job["operation"] == "document_acquisition":
                acquiring.set()
                assert stored.wait(10), "the token entry waited for the acquisition"
                return {}
            if job["operation"] == "credential_key":
                key = run_credential_key(
                    job["payload"], key_job_id=job["job_id"], workspace_id=job["workspace_id"], keys=keys, now=NOW
                )
                key_jobs.append((job, key.public_key or ""))
                keyed.set()
                return key.model_dump()
            result = asyncio.run(
                run_credential_store(
                    job["payload"],
                    workspace_id=job["workspace_id"],
                    keys=keys,
                    credentials=store,
                    open_gene=lambda source_id, config: _Gene(config),
                    now=NOW,
                )
            )
            stored.set()
            return result.model_dump()

        runner = LocalAgentRunner(
            state_store=LocalAgentStateStore(tmp_path / "state.json"),
            cloud_job_handler=handle,
            cloud_jobs_provider=lease,
            cloud_job_completer=complete,
            cloud_job_heartbeat=lambda *args, **kwargs: {"ok": True},
        )
        daemon = threading.Thread(
            target=runner.run_forever,
            kwargs={"poll_interval_seconds": 1, "stop_after_iterations": 1, "sleep": lambda seconds: None},
            daemon=True,
        )
        daemon.start()
        try:
            assert acquiring.wait(10)
            assert _queue(client, "credential_key").status_code == 201
            assert keyed.wait(10)
            [(key_job, public_key)] = key_jobs
            key_job_id = key_job["job_id"]
            for _ in range(100):
                if asyncio.run(database.get_local_agent_job(key_job_id))["status"] == "succeeded":
                    break
                threading.Event().wait(0.05)
            binding = EntryBinding(
                key_job_id=key_job_id,
                workspace_id=key_job["workspace_id"],
                source_id="src-device",
                scope="site",
                site=JIRA_SITE.key,
            )
            entry = {"key_job_id": key_job_id, "scope": "site", "sealed": seal(public_key, binding, {"pat": TOKEN})}
            assert _queue(client, "credential_store", entry).status_code == 201
            assert stored.wait(10)
        finally:
            stored.set()
            daemon.join(10)

    assert store.site_secrets(JIRA_SITE) == {"pat": TOKEN}
