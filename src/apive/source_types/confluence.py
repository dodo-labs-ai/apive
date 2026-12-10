"""Confluence: the pages of configured spaces or of one page tree."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from apive.source_adapters import confluence as adapter
from apive.source_types.addresses import confluence_address
from apive.source_types.config import SourceConfigPolicy
from apive.source_types.descriptor import SourceTypeDescriptor


def _canonical_scope(scope: dict[str, object]) -> dict[str, object]:
    mode = str(scope.get("sync_mode") or "").lower()
    mode = mode if mode in {"page_tree", "space"} else ("page_tree" if scope.get("page_tree_root") else "space")
    scope["sync_mode"] = mode
    if mode == "page_tree":
        scope.pop("spaces", None)
    else:
        scope.pop("page_tree_root", None)
        scope.pop("include_children", None)
    return scope


def _facts(config: Mapping[str, Any]) -> list[tuple[str, str]]:
    from apive.genes.toolkit.config import list_config

    facts: list[tuple[str, str]] = []
    base_url = str(config.get("base_url") or "").strip()
    if base_url:
        facts.append(("Site", base_url))
    if str(config.get("sync_mode") or "").strip().lower() == "page_tree":
        root = str(config.get("page_tree_root") or "").strip()
        if root:
            facts.append(("Scope", f"The page tree under page {root}"))
    else:
        spaces = list_config(config.get("spaces"))
        if spaces:
            facts.append(("Scope", f"Whole spaces: {', '.join(spaces)}"))
    return facts


def _page_title(url: object) -> str | None:
    """The title a Confluence page link carries after its id, such as ``/spaces/PAY/pages/123/Payroll+FAQ``."""
    from urllib.parse import unquote_plus, urlsplit

    parts = [part for part in urlsplit(str(url or "").strip()).path.split("/") if part]
    for index, part in enumerate(parts[:-2]):
        if part == "pages" and parts[index + 1].isdigit():
            return unquote_plus(parts[index + 2]).strip() or None
    return None


def _suggested_name(config: Mapping[str, Any], submitted: Mapping[str, Any]) -> str | None:
    """The page tree's title, or its root page's id, else the spaces it reads."""
    from apive.genes.toolkit.config import list_config

    if str(config.get("sync_mode") or "").strip().lower() == "page_tree":
        root = str(config.get("page_tree_root") or "").strip()
        if not root:
            return None
        return _page_title(submitted.get("page_tree_root")) or _page_title(submitted.get("base_url")) or f"Page {root}"
    spaces = list_config(config.get("spaces"))
    return ", ".join(spaces) if spaces else None


DESCRIPTOR = SourceTypeDescriptor(
    source_type="confluence",
    gene="apive.genes.confluence_gene:ConfluenceGene",
    unit_noun="page",
    namespace_fields=("base_url",),
    scope_fields=("sync_mode", "spaces", "page_tree_root", "exclude_labels", "include_children"),
    canonical_scope=_canonical_scope,
    project_native=adapter.project_native,
    evidence_profiles=adapter.CURRENT_OBSERVATION_PROFILES,
    legacy_evidence_profiles=adapter.LEGACY_OBSERVATION_PROFILES,
    record_schemas=adapter.CANONICAL_RECORD_SCHEMAS,
    exports_pdf=True,
    acquisition_contract=2,
    credential_site_field="base_url",
    config=SourceConfigPolicy(facts=_facts, suggested_name=_suggested_name),
    normalize_address=confluence_address,
)
