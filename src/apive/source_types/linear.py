"""Linear issues selected by team in one workspace."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from apive.source_adapters import linear as adapter
from apive.source_types.addresses import linear_address, linear_path
from apive.source_types.config import SourceConfigPolicy, secret_replaced
from apive.source_types.descriptor import SOURCE_EXECUTORS, SourceTypeDescriptor

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
_TEAM = re.compile(r"[A-Z0-9_-]{1,20}")
_FILTERS = (("team_keys", "Teams"), ("project_names", "Projects"), ("labels", "Labels"))


def workspace_slug(value: object) -> str:
    text = str(value or "").strip()
    path = linear_path(text)
    return (path.split("/")[1] if path else text).lower()


def _validate_input(config: dict[str, Any], existing_config: Mapping[str, Any]) -> None:
    from apive.genes.toolkit.config import FieldIssue, SourceConfigInvalid

    value = config.get("workspace_slug")
    if value is not None and (not isinstance(value, str) or not _SLUG.fullmatch(workspace_slug(value))):
        raise SourceConfigInvalid(
            [FieldIssue("workspace_slug", "Enter a workspace slug or a linear.app workspace URL.")]
        )


def _validate(config: dict[str, Any], existing_config: Mapping[str, Any]) -> None:
    from apive.genes.toolkit.config import FieldIssue, SourceConfigInvalid, list_config

    issues = []
    if not _SLUG.fullmatch(str(config.get("workspace_slug") or "")):
        issues.append(FieldIssue("workspace_slug", "Enter a valid Linear workspace slug."))
    keys = list_config(config.get("team_keys"))
    if not keys or any(not _TEAM.fullmatch(key) for key in keys):
        issues.append(
            FieldIssue(
                "team_keys", "Enter one or more team keys with up to 20 letters, digits, underscores or hyphens each."
            )
        )
    if issues:
        raise SourceConfigInvalid(issues)


def _canonical_scope(scope: dict[str, object]) -> dict[str, object]:
    from apive.genes.toolkit.config import bool_config, list_config

    for key, _ in _FILTERS:
        values = list_config(scope.pop(key, None))
        if values:
            scope[key] = sorted({v.upper() if key == "team_keys" else v for v in values})
    for key, default in DESCRIPTOR.scope_defaults.items():
        scope[key] = bool_config(scope, key, default=default)
    return scope


def _credentials_changed(config: dict[str, Any], existing_config: Mapping[str, Any]) -> bool:
    return secret_replaced("api_key", config, existing_config)


def _facts(config: Mapping[str, Any]) -> list[tuple[str, str]]:
    from apive.genes.toolkit.config import list_config

    facts = [("Workspace", workspace_slug(config["workspace_slug"]))] if config.get("workspace_slug") else []
    for key, label in _FILTERS:
        if values := list_config(config.get(key)):
            facts.append((label, ", ".join(values)))
    return facts


def _suggested_name(config: Mapping[str, Any], submitted: Mapping[str, Any]) -> str | None:
    from apive.genes.toolkit.config import list_config

    return ", ".join(list_config(config.get("team_keys"))) or None


DESCRIPTOR = SourceTypeDescriptor(
    source_type="linear",
    gene="apive.genes.linear_gene:LinearGene",
    unit_noun="issue",
    namespace_fields=("workspace_slug",),
    credential_site_field=None,
    scope_fields=("team_keys", "project_names", "labels", "include_comments", "include_archived"),
    scope_defaults={"include_comments": True, "include_archived": False},
    canonical_scope=_canonical_scope,
    project_native=adapter.project_native,
    evidence_profiles=adapter.CURRENT_OBSERVATION_PROFILES,
    record_schemas=adapter.CANONICAL_RECORD_SCHEMAS,
    acquisition_contract=1,
    executors=SOURCE_EXECUTORS,
    config=SourceConfigPolicy(
        validate_input=_validate_input,
        validate=_validate,
        credentials_changed=_credentials_changed,
        facts=_facts,
        suggested_name=_suggested_name,
    ),
    normalize_address=linear_address,
    author_headings={"Comment author": "Comment by {}"},
    created_labels=frozenset({"Comment created"}),
)
