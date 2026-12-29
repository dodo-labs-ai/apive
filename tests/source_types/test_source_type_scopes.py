"""Canonical scope, namespace and fingerprints per built-in source type.

A change here changes every stored Source's scope fingerprint and opens a scope
transition on each, so the expected values are fixed.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from apive.genes import GENE_REGISTRY, list_available_genes
from apive.local_agent.source_contract import local_agent_sync_operation
from apive.sources.projection_config import (
    canonical_projection_scope,
    canonical_provider_namespace,
    projection_scope_fingerprint,
)
from apive.source_types import source_type_descriptor
from apive.sources.sync_progress import source_progress_unit

_CONFIGS = {
    "confluence": [
        {
            "base_url": "https://wiki.example/",
            "sync_mode": "",
            "page_tree_root": "123",
            "spaces": "PAY, HR",
            "include_children": True,
        },
        {
            "base_url": "https://wiki.example",
            "sync_mode": "space",
            "spaces": ["HR", "PAY", "PAY"],
            "page_tree_root": "9",
            "exclude_labels": "draft",
        },
    ],
    "jira": [
        {
            "base_url": "https://jira.example/",
            "query_mode": "advanced",
            "jql": " project = PAY ",
            "projects": ["PAY"],
            "include_comments": True,
        },
        {
            "base_url": "https://jira.example",
            "projects": "PAY,HR",
            "jql_filter": "status != Done",
            "issue_types": ["Bug"],
            "jql": "x",
        },
        {"base_url": "https://jira.example", "projects": ["PAY"], "query_mode": ""},
    ],
    "github_repo": [
        {
            "repo_url": "https://github.example/org/repo/",
            "ref": "main",
            "include_paths": "docs, src",
            "include_extensions": [".md"],
        }
    ],
    "documentation_website": [
        {
            "base_url": "https://docs.example/x/",
            "page_scope": "section",
            "section_url": "https://Docs.example/x/guide",
            "max_depth": 3,
            "exclude_url_patterns": ["b", "a"],
        },
        # How the pages are listed is not part of the scope, and a field the page scope does not read is dropped.
        {
            "base_url": "https://docs.example/x/",
            "page_scope": "whole_site",
            "max_pages": 50,
            "sitemap_authoritative": True,
            "section_url": "https://docs.example/x/guide/",
        },
        # A selected page is its canonical URL, once.
        {
            "base_url": "https://docs.example/x/",
            "page_scope": "selected_pages",
            "page_urls": "https://docs.example/x/b/, https://docs.example/x/a/ , https://docs.example/x/a",
            "max_depth": 2,
        },
    ],
    "feishu": [
        {
            "edition": "lark",
            "app_id": "cli_example",
            "app_secret": "sample",
            "wiki_spaces": ["123", "https://team.larksuite.com/wiki/space/123"],
            "wiki_nodes": ["PageB", "https://team.larksuite.com/wiki/PageA"],
        }
    ],
    "linear": [
        {"workspace_slug": "acme", "api_key": "sample", "team_keys": "ops, ENG, eng"},
        {
            "workspace_slug": "acme",
            "team_keys": ["ENG"],
            "project_names": ["Release", "Platform"],
            "labels": "support, incident",
            "include_comments": False,
            "include_archived": True,
        },
    ],
    "local_markdown": [{"vault_id": "v", "include": "docs/**, *.md", "exclude": []}],
    "notion": [
        # A pasted link and a dashed id read as the id they name; the token and the API origin are not scope.
        {
            "token": "ntn_secret",
            "base_url": "https://api.notion.com",
            "root_pages": [
                "2a3b4c5d6e7f40818293a4b5c6d7e8f9",
                "https://www.notion.so/team/Runbook-1f3c2a4b5d6e4f708a9b0c1d2e3f4a5b",
            ],
            "databases": "9c0d1e2f-3a4b-4c5d-8e6f-7a8b9c0d1e2f",
        },
        {"token": "other", "root_pages": ["1f3c2a4b5d6e4f708a9b0c1d2e3f4a5b"], "databases": []},
    ],
    "teams": [{"conversation_ids": ["b", "a"], "rolling_retention_days": 365, "channels": "c1"}],
}

_EXPECTED = {
    "confluence": [
        [
            {"base_url": "https://wiki.example"},
            {"include_children": True, "page_tree_root": "123", "sync_mode": "page_tree"},
            "60fc16d7331fc7a54a0c473c24cf313a7a690173da7bc0830d163b2f6362c49d",
        ],
        [
            {"base_url": "https://wiki.example"},
            {"exclude_labels": ["draft"], "spaces": ["HR", "PAY"], "sync_mode": "space"},
            "2341c157d6a90c1c4b171c71867e736a0bed24f9f578a8604ff17d453fe5346b",
        ],
    ],
    "documentation_website": [
        [
            {"base_url": "https://docs.example/x"},
            {
                "exclude_url_patterns": ["a", "b"],
                "max_depth": 3,
                "page_scope": "section",
                "section_url": "https://docs.example/x/guide/",
            },
            "02a04ae325e9d11bc2554c73992083fbc11ed2354132295f1369502ceee1534a",
        ],
        [
            {"base_url": "https://docs.example/x"},
            {"page_scope": "whole_site"},
            "44d2e45e1d7101170203f02543137aedc5e412110e03f4218fb072429c0a405f",
        ],
        [
            {"base_url": "https://docs.example/x"},
            {"page_scope": "selected_pages", "page_urls": ["https://docs.example/x/a", "https://docs.example/x/b"]},
            "d8ee1dfaa98d7652042fd276c51ba67c0495aa9d23fd5f7c530f9eb666f70100",
        ],
    ],
    "github_repo": [
        [
            {"repo_url": "https://github.example/org/repo"},
            {"include_extensions": [".md"], "include_paths": ["docs", "src"], "ref": "main"},
            "cf6d646c7c0b4c7797fea6d5dda8ab6f0a230fa54f28fd982bf4cc134a1bd19a",
        ]
    ],
    "jira": [
        [
            {"base_url": "https://jira.example"},
            {"include_comments": True, "jql": "project = PAY", "query_mode": "advanced"},
            "d3c6eed76bfa8c9ff9acda68f157c34afee8dd94e9a68c96e51c4578b6a60852",
        ],
        [
            {"base_url": "https://jira.example"},
            {"issue_types": ["Bug"], "jql_filter": "status != Done", "projects": ["HR", "PAY"], "query_mode": "simple"},
            "e7d53081af440de59f1ac89404a3133847e1be10eeb9e3b250ad0e54739c5848",
        ],
        [
            {"base_url": "https://jira.example"},
            {"projects": ["PAY"], "query_mode": "simple"},
            "82ec6b18956f787310aa5aa20e4b4cb8f95fb513526801751488f581c003707a",
        ],
    ],
    "feishu": [
        [
            {"edition": "lark", "app_id": "cli_example"},
            {"wiki_spaces": ["123"], "wiki_nodes": ["PageA", "PageB"]},
            "5f2d7788a614b318381cb97f631f2e90ebdeacb455f8bf0a3c93f98f76ab0317",
        ]
    ],
    "linear": [
        [
            {"workspace_slug": "acme"},
            {"team_keys": ["ENG", "OPS"], "include_comments": True, "include_archived": False},
            "f7ec2558afa63d1bcd5f6260df01eb6171f7db845c4084d1bebfa0ca5efbb348",
        ],
        [
            {"workspace_slug": "acme"},
            {
                "team_keys": ["ENG"],
                "project_names": ["Platform", "Release"],
                "labels": ["incident", "support"],
                "include_comments": False,
                "include_archived": True,
            },
            "eff4c622f28011901e7ec73f8806162bd6d234d88ecfe9a2f9e96160b7ea8062",
        ],
    ],
    "local_markdown": [
        [
            {"vault_id": "v"},
            {"include": ["*.md", "docs/**"]},
            "5a9239481ecca3317f1a37017ed5dfb0eea05cedee0b4cf2cc446e52ae9c6988",
        ]
    ],
    "notion": [
        [
            {},
            {
                "databases": ["9c0d1e2f3a4b4c5d8e6f7a8b9c0d1e2f"],
                "root_pages": ["1f3c2a4b5d6e4f708a9b0c1d2e3f4a5b", "2a3b4c5d6e7f40818293a4b5c6d7e8f9"],
            },
            "2902d288a411e0738feceee479d1920b2a34935b662e949046618dcce8ce5385",
        ],
        [
            {},
            {"root_pages": ["1f3c2a4b5d6e4f708a9b0c1d2e3f4a5b"]},
            "f04560355f4b26f91f193722cef287a2bb37bf0e29f8c1f3eeec530b59f324ed",
        ],
    ],
    "teams": [
        [
            {},
            {"channels": ["c1"], "conversation_ids": ["a", "b"], "rolling_retention_days": 365},
            "32832b1315d6fb6331f24406501b2fedeeb47d5ec1fe1472e4c2a307686d8e0e",
        ]
    ],
}


@pytest.mark.parametrize("source_type", sorted(_CONFIGS))
def test_canonical_scope_and_namespace_are_fixed(source_type: str) -> None:
    actual = [
        [
            canonical_provider_namespace(source_type, config),
            canonical_projection_scope(source_type, config),
            projection_scope_fingerprint(canonical_projection_scope(source_type, config)),
        ]
        for config in _CONFIGS[source_type]
    ]

    assert actual == _EXPECTED[source_type]


def test_progress_nouns_and_available_genes() -> None:
    assert {name: source_progress_unit(name) for name in GENE_REGISTRY} == {
        "confluence": "page",
        "documentation_website": "page",
        "feishu": "page",
        "github_repo": "file",
        "jira": "issue",
        "linear": "issue",
        "local_markdown": "file",
        "notion": "page",
        "teams": "message",
    }
    assert source_progress_unit("outlook") == "item"
    assert [metadata.name for metadata in list_available_genes()] == sorted(GENE_REGISTRY)


def test_a_source_type_name_matches_exactly() -> None:
    assert source_type_descriptor("Jira") is None
    assert source_type_descriptor(" jira ") is None
    assert "Jira" not in GENE_REGISTRY
    assert canonical_projection_scope("Jira", {"projects": ["PAY"]}) == {}
    # The local-agent contract accepts the loose spelling its callers send.
    assert local_agent_sync_operation(" TEAMS ", {}) == "teams_sync"


def test_a_built_in_gene_that_cannot_load_fails_the_import() -> None:
    probe = """
import importlib.abc, sys
class Refuse(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "apive.genes.jira_gene":
            raise ImportError("broken connector")
        return None
sys.meta_path.insert(0, Refuse())
import apive.genes
"""
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)

    assert result.returncode != 0
    assert "broken connector" in result.stderr


def test_a_scope_default_names_a_scope_field() -> None:
    from apive.source_types.descriptor import SourceTypeDescriptor

    with pytest.raises(ValueError, match="not a scope field"):
        SourceTypeDescriptor(
            source_type="example",
            gene="apive.genes.jira_gene:JiraGene",
            scope_fields=("projects",),
            scope_defaults={"query_mode": "simple"},
        )
