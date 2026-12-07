from __future__ import annotations

from apive.client.repo_identity import normalize_repo_identifier


def test_normalize_repo_identifier_prefers_canonical_remote_slug():
    assert (
        normalize_repo_identifier("git@github.example.com:Acme/apive-cloud.git")
        == "github.example.com/acme/apive-cloud"
    )
    assert (
        normalize_repo_identifier("https://github.com/dodo-labs-ai/apive.git")
        == "github.com/dodo-labs-ai/apive"
    )
    assert normalize_repo_identifier("HTTPS://GitHub.com/Dodo-Labs-AI/Apive.GIT?ref=main") == (
        "github.com/dodo-labs-ai/apive"
    )
    assert normalize_repo_identifier("mem-inception") == "mem-inception"
    assert normalize_repo_identifier(None) is None
