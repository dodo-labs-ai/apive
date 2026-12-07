import pytest

from apive.genes.toolkit.github_repo import (
    github_exclude_paths,
    github_include_paths,
    github_path_in_scope,
    normalize_github_scope_paths,
)
from apive.source_types.github_repo import DESCRIPTOR as GITHUB_REPO


def test_repository_exclusions_override_the_base_scope() -> None:
    config = {
        "include_paths": ["docs"],
        "exclude_paths": ["docs/archived", "docs/drafts/obsolete.md"],
    }

    included = github_include_paths(config)
    excluded = github_exclude_paths(config)

    assert github_path_in_scope("docs/current/overview.md", included, excluded) is True
    assert github_path_in_scope("docs/archived/old.md", included, excluded) is False
    assert github_path_in_scope("docs/drafts/obsolete.md", included, excluded) is False
    assert github_path_in_scope("src/main.py", included, excluded) is False


def test_whole_repository_scope_still_honors_exclusions() -> None:
    assert (
        github_path_in_scope(
            "docs/current.md",
            include_paths=[],
            exclude_paths=["docs/archived"],
        )
        is True
    )
    assert (
        github_path_in_scope(
            "docs/archived/old.md",
            include_paths=[],
            exclude_paths=["docs/archived"],
        )
        is False
    )


def test_scope_paths_are_canonical_and_collapse_descendants() -> None:
    assert normalize_github_scope_paths(
        [
            "/docs/current/",
            "docs",
            "docs/current/overview.md",
            "src/main.py",
            "src/main.py",
        ]
    ) == ["docs", "src/main.py"]


def test_source_config_rejects_local_clone_paths() -> None:
    with pytest.raises(ValueError, match="remote repository"):
        GITHUB_REPO.config.validate_input(
            {
                "repo_url": "https://github.example/org/repo",
                "repo_path": "/tmp/repo",
            },
            {},
        )
