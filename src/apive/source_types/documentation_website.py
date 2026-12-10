"""Documentation website: the pages of a site that opens without a sign-in, as its readers see them."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from apive.source_adapters import documentation_website as adapter
from apive.source_adapters.contracts import MARKDOWN_STRUCTURAL_PROFILE
from apive.source_types.addresses import page_address
from apive.source_types.config import SourceConfigPolicy
from apive.source_types.descriptor import SourceTypeDescriptor

# The fields each page scope reads; ``canonical_scope`` drops the others.
_SCOPE_FIELDS = {
    "whole_site": ("max_depth", "exclude_url_patterns"),
    "section": ("section_url", "max_depth", "exclude_url_patterns"),
    "selected_pages": ("page_urls",),
}


def _canonical_scope(scope: dict[str, object]) -> dict[str, object]:
    """Keep the fields the page scope reads, with its section and pages by the URLs that identify them.

    The section is its folder and each selected page its canonical URL, once
    and sorted, so ``https://Docs.example.test/guide`` and
    ``https://docs.example.test/guide/`` name one scope.
    """
    from apive.genes.documentation_site import canonical_page_url, canonical_site_url
    from apive.genes.toolkit.config import list_config

    page_scope = str(scope.get("page_scope") or "whole_site").strip().lower()
    scope["page_scope"] = page_scope
    kept = _SCOPE_FIELDS.get(page_scope, ())
    for key in ("section_url", "page_urls", "max_depth", "exclude_url_patterns"):
        if key not in kept:
            scope.pop(key, None)
    if "section_url" in scope:
        scope["section_url"] = canonical_site_url(str(scope["section_url"]))
    if "page_urls" in scope:
        scope["page_urls"] = sorted({canonical_page_url(url) for url in list_config(scope["page_urls"])})
    return {key: value for key, value in scope.items() if value not in ("", [])}


def _section_path(config: Mapping[str, Any]) -> str | None:
    """The section's path under the site's root, such as ``guides/deploy``, when the Source reads one section."""
    from urllib.parse import urlsplit

    if str(config.get("page_scope") or "").strip().lower() != "section":
        return None
    base_path = urlsplit(str(config.get("base_url") or "")).path
    section_path = urlsplit(str(config.get("section_url") or "").strip()).path
    if not section_path.startswith(base_path):
        return None
    return section_path[len(base_path) :].strip("/") or None


def _site_name(config: Mapping[str, Any]) -> str | None:
    """The Pages repository as ``owner/repo``, else the site's host."""
    from urllib.parse import urlsplit

    from apive.genes.documentation_site import pages_layout

    base_url = str(config.get("base_url") or "").strip()
    layout = pages_layout(base_url)
    if layout is not None and layout.repository:
        return layout.repository
    return urlsplit(base_url).hostname or None


def _suggested_name(config: Mapping[str, Any], submitted: Mapping[str, Any]) -> str | None:
    """The Pages repository's ``owner/repo``, else the site's host, followed by the section it reads."""

    site = _site_name(config)
    if site is None:
        return None
    section = _section_path(config)
    return f"{site}/{section}" if section else site


def _facts(config: Mapping[str, Any]) -> list[tuple[str, str]]:
    from apive.genes.toolkit.config import list_config

    base_url = str(config.get("base_url") or "").strip()
    if not base_url:
        return []
    facts = [("Site", base_url)]
    page_scope = str(config.get("page_scope") or "whole_site").strip().lower()
    if page_scope == "section" and str(config.get("section_url") or "").strip():
        facts.append(("Scope", f"Every page under {str(config['section_url']).strip()}"))
    elif page_scope == "selected_pages":
        pages = list_config(config.get("page_urls"))
        if pages:
            facts.append(("Scope", f"{len(pages)} selected {'page' if len(pages) == 1 else 'pages'}"))
    else:
        facts.append(("Scope", "The whole site"))
    return facts


# What the site check's answers mean for the URL a new server Source starts from.
_SITE_CHECK_REFUSALS = {
    "github_sign_in": "This site needs a GitHub sign-in. Apive reads it from its repository.",
    "sign_in": "This site needs a sign-in, which Apive cannot use for a website.",
}


def _scope_start(config: Mapping[str, Any]) -> tuple[str, str]:
    """The field and URL a run of the scope starts from: the section's root, the first selected page, or Site URL.

    Site URL is only the folder every page lies under; a site with no sitemap
    is rooted at its origin, which a public docs folder's host may keep
    behind a sign-in, so the root itself is checked only when the whole site
    is read.
    """
    from apive.genes.toolkit.config import list_config

    page_scope = str(config.get("page_scope") or "whole_site").strip().lower()
    section_url = str(config.get("section_url") or "").strip()
    if page_scope == "section" and section_url:
        return "section_url", section_url
    pages = list_config(config.get("page_urls")) if page_scope == "selected_pages" else []
    if pages:
        return "page_urls", pages[0]
    return "base_url", str(config.get("base_url") or "")


async def _site_opens(config: Mapping[str, Any]) -> None:
    """Refuse a site whose scope no longer opens for a reader without credentials, as the site check answers."""
    from apive.genes.documentation_site import check_site
    from apive.genes.toolkit.config import FieldIssue, SourceConfigInvalid

    field, url = _scope_start(config)
    result = await check_site(url)
    if result.outcome == "opens":
        return
    message = _SITE_CHECK_REFUSALS.get(result.outcome) or (
        f"The site answered HTTP {result.status}." if result.status is not None else "The site did not answer."
    )
    raise SourceConfigInvalid([FieldIssue(field, message)])


DESCRIPTOR = SourceTypeDescriptor(
    source_type="documentation_website",
    gene="apive.genes.documentation_website_gene:DocumentationWebsiteGene",
    unit_noun="page",
    # ``base_url`` is the site's root, which every scope URL lies under.
    namespace_fields=("base_url",),
    # ``sitemap_authoritative`` and ``max_pages`` only choose how the same
    # pages are listed, so they are not scope fields.
    scope_fields=("page_scope", "section_url", "page_urls", "max_depth", "exclude_url_patterns"),
    canonical_scope=_canonical_scope,
    project_native=adapter.project_native,
    evidence_profiles={"page_content": MARKDOWN_STRUCTURAL_PROFILE},
    acquisition_contract=1,
    config=SourceConfigPolicy(facts=_facts, suggested_name=_suggested_name, check_on_create=_site_opens),
    normalize_address=page_address,
)
