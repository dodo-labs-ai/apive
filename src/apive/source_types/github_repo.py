"""GitHub repository: the files a ref's tree selects."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from apive.source_adapters import github_repo as adapter
from apive.source_adapters.contracts import FILE_ALTERNATIVE_EVIDENCE_PROFILES, MARKDOWN_STRUCTURAL_PROFILE
from apive.source_types.addresses import github_address
from apive.source_types.config import SourceConfigPolicy
from apive.source_types.descriptor import SourceTypeDescriptor


def _validate_input(config: dict[str, Any], existing_config: Mapping[str, Any]) -> None:
    if "repo_path" in config:
        raise ValueError("GitHub Repository reads the configured remote repository; repo_path is not a supported field")


def _validate_config(config: dict[str, Any], existing_config: Mapping[str, Any]) -> None:
    from apive.genes.toolkit.config import FieldIssue, SourceConfigInvalid

    try:
        if int(config.get("max_files", 500)) < 1:
            raise ValueError
    except (TypeError, ValueError):
        raise SourceConfigInvalid(
            [FieldIssue("max_files", "GitHub Repository Max Files must be a positive integer")]
        ) from None


def _facts(config: Mapping[str, Any]) -> list[tuple[str, str]]:
    from apive.genes.toolkit.github_repo import parse_github_repo_url

    try:
        repo = parse_github_repo_url(str(config.get("repo_url") or ""))
    except ValueError:
        return []
    return [("Host", repo["host"]), ("Repository", f"{repo['owner']}/{repo['repo']}")]


def _suggested_name(config: Mapping[str, Any], submitted: Mapping[str, Any]) -> str | None:
    """The repository as ``owner/repo``, followed by its first include path."""
    from apive.genes.toolkit.config import list_config
    from apive.genes.toolkit.github_repo import parse_github_repo_url

    try:
        repo = parse_github_repo_url(str(config.get("repo_url") or ""))
    except ValueError:
        return None
    paths = [path.strip("/") for path in list_config(config.get("include_paths")) if path.strip("/")]
    return "/".join([repo["owner"], repo["repo"], *paths[:1]])


DESCRIPTOR = SourceTypeDescriptor(
    source_type="github_repo",
    gene="apive.genes.github_repo_gene:GitHubRepoGene",
    unit_noun="file",
    namespace_fields=("repo_url",),
    scope_fields=("ref", "include_paths", "exclude_paths", "include_extensions"),
    project_native=adapter.project_native,
    evidence_profiles={"file_content": MARKDOWN_STRUCTURAL_PROFILE},
    alternative_evidence_profiles={"file_content": FILE_ALTERNATIVE_EVIDENCE_PROFILES},
    acquisition_contract=4,
    credential_site_field="repo_url",
    config=SourceConfigPolicy(
        validate_input=_validate_input,
        validate=_validate_config,
        facts=_facts,
        suggested_name=_suggested_name,
    ),
    normalize_address=github_address,
)
