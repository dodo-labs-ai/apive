"""A refused run stops a device Source until its owner enters a token (ADR 0058).

When the provider refuses a ``document_acquisition`` run, the device signs
the Source in again with the credential it ran with. A refusal is recorded
against that credential, the Source's site token, its own token or no token
at all, and the device no longer holds it, so its report names the Source
not ready for a credential until another token replaces it.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from apive.genes.toolkit.http import ConnectorRateLimited, provider_answer
from apive.local_agent.credential_check import (
    ProviderUnavailable,
    SiteTokenChecks,
    sign_in_failure,
    sign_in_with_provider,
    _sign_in_and_record,
    confirm_refusal,
    refused_by_provider,
)
from apive.local_agent.device_credentials import CredentialSite, DeviceCredentialStore
from apive.local_agent.device_report import NOT_READY_CREDENTIAL, SourceToken
from apive.local_agent.device_sources import source_readiness_on_device
from tests.local_agent.test_daemon_service import FakeKeyring

SERVER = "https://apive.example.test"
REPO_CONFIG = {"repo_url": "https://github.example.com/acme/docs", "ref": "main"}
OTHER_REPO_CONFIG = {"repo_url": "https://github.example.com/acme/handbook", "ref": "main"}
SITE = CredentialSite(source_type="github_repo", origin="https://github.example.com")
TOKEN = "ghp-site-0123456789"


class _Provider:
    """What the provider answers a sign-in: accepted, refused with a status, or no answer at all."""

    def __init__(self) -> None:
        self.answer: int | Exception | None = None
        self.signed_in_with: list[str | None] = []

    def open_gene(self, source_id: str, config) -> _Gene:
        self.signed_in_with.append(config.get("pat"))
        return _Gene(self)


class _Gene:
    def __init__(self, provider: _Provider) -> None:
        self._provider = provider

    async def authenticate(self) -> None:
        return None

    async def health_check(self) -> dict:
        answer = self._provider.answer
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            return {"healthy": True}
        return {"healthy": False, "status_code": answer, "error": f"Client error '{answer}' for url"}

    async def close(self) -> None:
        return None


@pytest.fixture
def store(tmp_path) -> DeviceCredentialStore:
    return DeviceCredentialStore(tmp_path / "device-credentials.json", server=SERVER, keyring_store=FakeKeyring())


@pytest.fixture
def provider() -> _Provider:
    return _Provider()


def _confirm(store: DeviceCredentialStore, provider: _Provider, source_id: str = "src-a", config=REPO_CONFIG):
    return asyncio.run(confirm_refusal(store, provider.open_gene, source_id, "github_repo", config))


def _reopened(store: DeviceCredentialStore) -> DeviceCredentialStore:
    """The same index read by another process, so a refusal is kept on disk and not only in memory."""

    return DeviceCredentialStore(store.path, server=SERVER, keyring_store=store.keyring)


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://github.example.com/api/v3/repos/acme/docs/commits/main")
    return httpx.HTTPStatusError(f"{status}", request=request, response=httpx.Response(status, request=request))


def test_a_site_that_asks_for_a_token_the_source_runs_without_stops_the_source_until_one_is_entered(store, provider):
    assert store.holds_credentials("src-a", "github_repo", REPO_CONFIG)
    provider.answer = 401

    sentence = _confirm(store, provider)

    assert sentence == (
        "https://github.example.com requires a token for Source src-a. "
        "Enter the token in the Source's Configure page in Apive."
    )
    assert provider.signed_in_with == [None]
    reopened = _reopened(store)
    readiness = source_readiness_on_device("src-a", "github_repo", REPO_CONFIG, reopened)
    assert [reason.kind for reason in readiness.reasons] == [NOT_READY_CREDENTIAL]
    assert readiness.token is None
    # Another Source of the site that runs without a token is not refused with it.
    assert reopened.holds_credentials("src-b", "github_repo", OTHER_REPO_CONFIG)

    # The owner enters a token for the site; the Source now runs with it, and the refusal no longer applies.
    store.set_site(SITE, {"pat": TOKEN}, source_id="src-a")
    assert store.holds_credentials("src-a", "github_repo", REPO_CONFIG)
    assert store.token_of("src-a", "github_repo", REPO_CONFIG) == SourceToken(
        scope="site", site=SITE.key, check="accepted"
    )


def test_a_site_token_that_stopped_working_is_refused_for_the_source_it_failed_for(store, provider):
    store.set_site(SITE, {"pat": TOKEN}, source_id="src-a")
    provider.answer = 401

    sentence = _confirm(store, provider)

    assert sentence == (
        "https://github.example.com did not accept this device's token for Source src-a. "
        "Enter another token in the Source's Configure page in Apive."
    )
    assert provider.signed_in_with == [TOKEN]
    assert _reopened(store).token_of("src-a", "github_repo", REPO_CONFIG) == SourceToken(
        scope="site", site=SITE.key, check="refused", refused_status=401
    )
    assert not store.holds_credentials("src-a", "github_repo", REPO_CONFIG)

    # The token signs in again with the Source: the refusal and its answer go.
    provider.answer = None
    assert _confirm(store, provider) is None
    assert store.token_of("src-a", "github_repo", REPO_CONFIG) == SourceToken(
        scope="site", site=SITE.key, check="accepted"
    )


def test_a_sources_own_token_that_stopped_working_waits_for_a_new_one(store, provider):
    store.set("src-a", {"pat": "ghp-own-1"}, site=SITE)
    provider.answer = 403

    assert _confirm(store, provider) is not None

    # The provider's answer is kept with the refusal, so the owner reads why.
    assert _reopened(store).token_of("src-a", "github_repo", REPO_CONFIG) == SourceToken(
        scope="source", refused_status=403
    )
    assert not _reopened(store).holds_credentials("src-a", "github_repo", REPO_CONFIG)
    store.set("src-a", {"pat": "ghp-own-2"}, site=SITE)
    assert store.holds_credentials("src-a", "github_repo", REPO_CONFIG)
    assert store.token_of("src-a", "github_repo", REPO_CONFIG) == SourceToken(scope="source")


@pytest.mark.parametrize("answer", [None, 429, 503, httpx.ConnectError("unreachable"), "rate_limited"])
def test_a_sign_in_that_does_not_refuse_the_token_leaves_the_source_ready_and_the_runs_error(store, provider, answer):
    # A run refused for its scope, such as a branch the repository lacks, signs in; a busy, rate limiting or
    # unreachable provider says nothing about the token.
    provider.answer = (
        ConnectorRateLimited(
            "GitHub rate limit persisted", request=_status_error(403).request, response=_status_error(403).response
        )
        if answer == "rate_limited"
        else answer
    )

    assert _confirm(store, provider) is None

    assert store.holds_credentials("src-a", "github_repo", REPO_CONFIG)


def test_a_refusal_of_a_token_replaced_during_the_check_is_dropped(store, provider):
    store.set("src-a", {"pat": "ghp-own-1"}, site=SITE)
    used = store.credential_in_use("src-a", "github_repo", REPO_CONFIG)
    assert used is not None and used.scope == "source"

    # The owner saves a new token while the check with the old one is out.
    store.set("src-a", {"pat": "ghp-own-2"}, site=SITE)
    store.record_answer("src-a", used, accepted=False)

    assert store.holds_credentials("src-a", "github_repo", REPO_CONFIG)


def test_a_refusal_without_a_token_is_dropped_once_the_site_holds_one(store, provider):
    used = store.credential_in_use("src-a", "github_repo", REPO_CONFIG)
    assert used is not None and used.scope == "none"

    store.set_site(SITE, {"pat": TOKEN}, source_id="src-b")
    store.record_answer("src-a", used, accepted=False)
    store.set_site(SITE, {"pat": TOKEN}, source_id="src-a")

    assert store.holds_credentials("src-a", "github_repo", REPO_CONFIG)


def test_a_sign_in_the_provider_accepts_clears_a_refusal_without_a_token(store, provider):
    provider.answer = 401
    _confirm(store, provider)
    provider.answer = None

    asyncio.run(_sign_in_and_record(store, provider.open_gene, "src-a", "github_repo", REPO_CONFIG))

    assert store.holds_credentials("src-a", "github_repo", REPO_CONFIG)
    assert not store.path.read_text(encoding="utf-8").count("src-a")


def test_a_configuration_without_token_fields_has_nothing_to_refuse(store, provider):
    provider.answer = 401

    assert store.credential_in_use("src-a", "local_markdown", {"root": "/tmp"}) is None
    assert asyncio.run(confirm_refusal(store, provider.open_gene, "src-a", "local_markdown", {"root": "/tmp"})) is None
    assert provider.signed_in_with == []


def test_only_a_refusing_provider_answer_in_the_error_or_its_causes_asks_for_the_check() -> None:
    def raised_from(cause: BaseException) -> RuntimeError:
        try:
            raise cause
        except BaseException as exc:
            try:
                raise RuntimeError("GitHub could not list the repository") from exc
            except RuntimeError as wrapped:
                return wrapped

    def rate_limited() -> ConnectorRateLimited:
        error = _status_error(403)
        return ConnectorRateLimited("GitHub rate limit persisted", request=error.request, response=error.response)

    class TransientRefusal(RuntimeError):
        retryable = True

    assert refused_by_provider(_status_error(401))
    assert not refused_by_provider(rate_limited())
    assert not refused_by_provider(raised_from(rate_limited()))
    transient = TransientRefusal("GitHub rate limit reached")
    transient.__cause__ = _status_error(403)
    assert not refused_by_provider(transient)
    assert refused_by_provider(raised_from(_status_error(404)))
    assert not refused_by_provider(_status_error(429))
    assert not refused_by_provider(_status_error(502))
    assert not refused_by_provider(httpx.ConnectError("unreachable"))
    assert not refused_by_provider(RuntimeError("asking which bodies the server holds failed: 401"))


def test_a_health_check_that_a_rate_limit_ends_gives_no_answer() -> None:
    error = _status_error(403)

    async def limited() -> None:
        raise ConnectorRateLimited("GitHub rate limit persisted", request=error.request, response=error.response)

    async def refused() -> None:
        raise _status_error(401)

    with pytest.raises(ConnectorRateLimited):
        asyncio.run(provider_answer(limited))
    assert asyncio.run(provider_answer(refused))["status_code"] == 401


def test_a_refusal_outlives_a_new_session_and_leaves_with_its_source(store, provider):
    provider.answer = 401
    _confirm(store, provider)

    store.hold_session("src-a", "github", "https://github.example.com", "session=1")
    assert not store.holds_credentials("src-a", "github_repo", REPO_CONFIG)

    released = store.keep_only([], request=store.lease_request_number())
    assert released is not None and released[0] == ["src-a"]
    assert store.holds_credentials("src-a", "github_repo", REPO_CONFIG)


def test_an_index_written_before_refusals_reads_back_and_its_own_tokens_refuse_by_their_scope(store, provider):
    store.set("src-a", {"pat": "ghp-own-1"}, site=SITE)
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    payload["servers"][SERVER]["sources"]["src-a"].pop("token_id")
    store.path.write_text(json.dumps(payload), encoding="utf-8")

    assert store.holds_credentials("src-a", "github_repo", REPO_CONFIG)
    provider.answer = 401
    assert _confirm(store, provider) is not None
    assert not store.holds_credentials("src-a", "github_repo", REPO_CONFIG)


def test_a_sign_in_a_rate_limit_ends_asks_to_try_again_later() -> None:
    error = _status_error(403)

    class Limited(_Gene):
        async def health_check(self) -> dict:
            raise ConnectorRateLimited("GitHub rate limit persisted", request=error.request, response=error.response)

    with pytest.raises(ProviderUnavailable) as raised:
        asyncio.run(sign_in_with_provider(Limited(_Provider())))

    assert sign_in_failure(raised.value).endswith("Try again in a few minutes.")


@pytest.mark.parametrize("status", [404, 403])
def test_a_sources_own_token_refused_for_what_it_reads_is_checked_again_by_itself(store, provider, status):
    # As a site's token: once the token's account can see the repository, the Source runs again without a new token.
    store.set("src-a", {"pat": "ghp-own-1"}, site=SITE)
    provider.answer = status
    assert _confirm(store, provider) is not None
    now = [0.0]
    logged: list[str] = []
    checks = SiteTokenChecks(
        store,
        open_gene=lambda source_type, source_id, config: provider.open_gene(source_id, config),
        log=logged.append,
        clock=lambda: now[0],
    )
    source = [{"id": "src-a", "type": "github_repo", "config": REPO_CONFIG}]

    signed_in = len(provider.signed_in_with)
    checks.check(source)  # a daemon that starts checks it at once
    assert len(provider.signed_in_with) == signed_in + 1
    now[0] += 29 * 60
    checks.check(source)  # still refused: 15, then 30 minutes later
    assert len(provider.signed_in_with) == signed_in + 2
    now[0] += 29 * 60
    checks.check(source)
    assert len(provider.signed_in_with) == signed_in + 2
    assert logged == []  # the run's refusal was reported where it was recorded

    provider.answer = None
    now[0] += 60
    checks.check(source)
    assert provider.signed_in_with[-1] == "ghp-own-1"
    assert store.token_of("src-a", "github_repo", REPO_CONFIG) == SourceToken(scope="source")
    assert store.holds_credentials("src-a", "github_repo", REPO_CONFIG)


def test_a_sources_own_token_not_accepted_is_not_checked_again(store, provider):
    store.set("src-a", {"pat": "ghp-own-1"}, site=SITE)
    provider.answer = 401
    assert _confirm(store, provider) is not None
    signed_in = len(provider.signed_in_with)

    SiteTokenChecks(
        store, open_gene=lambda source_type, source_id, config: provider.open_gene(source_id, config), log=print
    ).check([{"id": "src-a", "type": "github_repo", "config": REPO_CONFIG}])

    assert len(provider.signed_in_with) == signed_in
    assert store.own_token_refusal("src-a", "github_repo", REPO_CONFIG)[1] == 401
