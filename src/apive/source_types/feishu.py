"""Wiki spaces and page subtrees shared with a Feishu or Lark app."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from apive.source_adapters import feishu as adapter
from apive.source_types.addresses import feishu_address, wiki_link
from apive.source_types.config import SourceConfigPolicy, secret_replaced
from apive.source_types.descriptor import SOURCE_EXECUTORS, SourceTypeDescriptor

_ROOTS = ("wiki_spaces", "wiki_nodes")


def _canonical_scope(scope: dict[str, object]) -> dict[str, object]:
    from apive.genes.feishu_api import wiki_id
    from apive.genes.toolkit.config import list_config

    return {
        field: sorted({wiki_id(value, space=field == "wiki_spaces") or value for value in values})
        for field in _ROOTS
        if (values := list_config(scope.get(field)))
    }


def _validate_input(config: dict[str, Any], existing_config: Mapping[str, Any]) -> None:
    """Check the edition while the submitted links still carry their hosts."""
    from apive.genes.feishu_api import wiki_id
    from apive.genes.toolkit.config import FieldIssue, SourceConfigInvalid, list_config

    edition = config.get("edition", existing_config.get("edition", "feishu"))
    issues = []
    if edition not in ("feishu", "lark"):
        issues.append(FieldIssue("edition", "Select Feishu or Lark."))
    for field in _ROOTS:
        space = field == "wiki_spaces"
        kind = "space" if space else "page"
        raw = config.get(field, [])
        if not isinstance(raw, str) and not (isinstance(raw, list) and all(isinstance(v, str) for v in raw)):
            issues.append(FieldIssue(field, f"Enter a list of Wiki {kind} IDs or URLs."))
            continue
        for value in list_config(config.get(field)):
            if wiki_id(value, space=space) is None:
                issues.append(FieldIssue(field, f"Enter a Wiki {kind} ID or a valid HTTPS Wiki {kind} URL."))
                break
            link = wiki_link(value, space=space)
            if link:
                domain = link[0].split(".")[-2]
                if (domain == "feishu" and edition == "lark") or (domain == "larksuite" and edition == "feishu"):
                    issues.append(
                        FieldIssue(field, "The Wiki URL does not match the selected region. Check the URL or region.")
                    )
                    break
    if issues:
        raise SourceConfigInvalid(issues)


def _validate(config: dict[str, Any], existing_config: Mapping[str, Any]) -> None:
    from apive.genes.toolkit.config import FieldIssue, SourceConfigInvalid

    issues = []
    if not re.fullmatch(r"cli_[a-zA-Z0-9]+", str(config.get("app_id", ""))):
        issues.append(FieldIssue("app_id", "Enter an app ID that starts with cli_ followed by letters or digits."))
    if not any(config.get(field) for field in _ROOTS):
        issues.append(FieldIssue("wiki_spaces", "Enter at least one Wiki space or Wiki root page."))
    if issues:
        raise SourceConfigInvalid(issues)


def _credentials_changed(config: dict[str, Any], existing_config: Mapping[str, Any]) -> bool:
    return secret_replaced("app_secret", config, existing_config)


def _facts(config: Mapping[str, Any]) -> list[tuple[str, str]]:
    return [
        (label, str(config[key])) for key, label in (("edition", "Region"), ("app_id", "App ID")) if config.get(key)
    ]


def _suggested_name(config: Mapping[str, Any], submitted: Mapping[str, Any]) -> str | None:
    from apive.genes.feishu_api import wiki_id
    from apive.genes.toolkit.config import list_config

    for field in _ROOTS:
        values = list_config(config.get(field))
        if values and (root := wiki_id(values[0], space=field == "wiki_spaces")):
            product = "Lark" if config.get("edition") == "lark" else "Feishu"
            return f"{product} Wiki {root}"
    return None


DESCRIPTOR = SourceTypeDescriptor(
    source_type="feishu",
    gene="apive.genes.feishu_gene:FeishuGene",
    unit_noun="page",
    namespace_fields=("edition", "app_id"),
    credential_site_field=None,
    scope_fields=_ROOTS,
    canonical_scope=_canonical_scope,
    project_native=adapter.project_native,
    evidence_profiles=adapter.CURRENT_OBSERVATION_PROFILES,
    acquisition_contract=1,
    executors=SOURCE_EXECUTORS,
    config=SourceConfigPolicy(
        validate_input=_validate_input,
        validate=_validate,
        credentials_changed=_credentials_changed,
        facts=_facts,
        suggested_name=_suggested_name,
    ),
    normalize_address=feishu_address,
)
