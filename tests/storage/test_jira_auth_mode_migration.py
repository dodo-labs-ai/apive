"""Naming each Jira Source's authentication method (migration 133): every stored Source authenticates as before."""

from __future__ import annotations


import pytest

from apive.local_agent.source_contract import jira_config_with_auth_mode

JIRA = "https://jira.example.test"


@pytest.mark.parametrize(
    ("config", "auth_mode"),
    [
        ({"base_url": JIRA}, "browser_cookie"),
        ({"base_url": JIRA, "auth_mode": None}, "browser_cookie"),
        ({"base_url": JIRA, "auth_mode": ""}, "browser_cookie"),
        ({"base_url": JIRA, "auth_mode": "", "pat_encrypted": "ciphertext"}, "browser_cookie"),
        ({"base_url": JIRA, "sync_mode": "local_agent"}, "browser_cookie"),
        ({"base_url": JIRA, "sync_mode": "local_agent", "pat_encrypted": "ciphertext"}, "browser_cookie"),
        ({"base_url": JIRA, "pat_encrypted": "ciphertext"}, "pat"),
        ({"base_url": JIRA, "auth_mode": None, "pat_encrypted": "ciphertext"}, "pat"),
        ({"base_url": JIRA, "pat": "jira-pat"}, "pat"),
    ],
)
def test_a_configuration_without_a_method_names_the_one_it_used(config, auth_mode) -> None:
    assert jira_config_with_auth_mode(config) == {**config, "auth_mode": auth_mode}


@pytest.mark.parametrize("auth_mode", ["browser_cookie", "pat"])
def test_a_configuration_that_names_its_method_is_kept(auth_mode) -> None:
    assert jira_config_with_auth_mode({"base_url": JIRA, "auth_mode": auth_mode, "pat_encrypted": "c"}) is None
