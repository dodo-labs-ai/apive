from __future__ import annotations

import logging

import httpx
import pytest

from apive.local_agent.credential_check import ProviderRefused, ProviderUnavailable, sign_in_failure
from apive.local_agent.device_credentials import DeviceCredentialsMissing


def test_a_provider_answer_says_what_it_answered_then_what_to_do_without_the_token() -> None:
    refused = ProviderRefused("The provider did not accept the credential: 401 Unauthorized for token tok-123")
    unavailable = ProviderUnavailable("The provider could not check the credential now: 503 Service Unavailable", 503)
    rejected = ProviderUnavailable("The provider could not check the credential now: 400 Bad Request", 400)

    assert sign_in_failure(refused, ["tok-123"]) == (
        "The provider did not accept the credential: 401 Unauthorized for token [redacted]. Enter another token."
    )
    assert sign_in_failure(unavailable) == (
        "The provider could not check the credential now: 503 Service Unavailable. Try again in a few minutes."
    )
    assert sign_in_failure(rejected) == (
        "The provider could not check the credential now: 400 Bad Request. "
        "Check the source's connection settings, then try again."
    )


def test_a_credential_the_computer_does_not_hold_says_where_to_enter_it() -> None:
    missing = DeviceCredentialsMissing(
        "This device holds no token for Source src-1. Enter the token in the Source's Configure page in Apive."
    )

    assert sign_in_failure(missing) == str(missing)


def test_a_provider_the_computer_cannot_reach_says_to_check_its_connection() -> None:
    assert sign_in_failure(httpx.ConnectError("[Errno 8] nodename nor servname provided")) == (
        "This computer could not reach the provider. Check its network connection or VPN, then try again."
    )


def test_an_unexpected_fault_points_to_the_daemon_log_which_records_it_without_the_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = "tok-123"
    try:
        raise KeyError(f"{token} missing from the response")
    except KeyError as exc:
        fault = exc

    with caplog.at_level(logging.ERROR, logger="apive.local_agent.credential_check"):
        sentence = sign_in_failure(fault, ["tok-123"])

    assert sentence == (
        "This computer could not sign in to the provider because of an unexpected error. "
        "Try again; the Apive daemon log on this computer has the details."
    )
    assert "KeyError" in caplog.text
    assert "test_an_unexpected_fault_points_to_the_daemon_log" in caplog.text
    assert "[redacted] missing from the response" in caplog.text
    assert "tok-123" not in caplog.text


@pytest.mark.asyncio
async def test_a_sign_in_a_proxy_refused_records_no_refusal() -> None:
    from apive.genes.toolkit.http import AnsweredByIntermediary
    from apive.llm.structured import failure_retryable
    from apive.local_agent.credential_check import refused_by_provider, sign_in_with_provider

    request = httpx.Request("GET", "https://github.example.com/api/v3/repos/acme/runbooks")
    answered = AnsweredByIntermediary(
        "403 from github.example.com without the provider's own response headers: a proxy or gateway in front of "
        "the provider answered, not the provider",
        request=request,
        response=httpx.Response(403, request=request),
    )

    class Gene:
        async def authenticate(self) -> None:
            return None

        async def health_check(self) -> dict:
            raise answered

        async def close(self) -> None:
            return None

    with pytest.raises(ProviderUnavailable, match="a proxy or gateway in front of the provider answered") as raised:
        await sign_in_with_provider(Gene())
    assert sign_in_failure(raised.value).endswith("Check this computer's network connection, then try again.")
    # A run that failed this way refuses no token, and is retried.
    assert refused_by_provider(answered) is False
    assert failure_retryable(answered) is True
