"""documentation_website source projection ownership."""

from __future__ import annotations


def project_native(*, source_id, item, native, normalized):
    """One page is one Unit, keyed by its canonical URL, whose content is the page's Markdown."""
    from memforge.source_adapters.contracts import _NativeProjection, _ObservationInput, _unit_title
    from memforge.source_projection import ProjectionCoverage
    from memforge.source_time import SOURCE_UPDATED_AT_KEY

    body_time = normalized.source_semantics.get(SOURCE_UPDATED_AT_KEY)
    canonical_url = str(
        item.extra.get("canonical_url") or normalized.source_semantics.get("canonical_url") or item.source_url
    )
    semantic_value = native if isinstance(native, str) else normalized.markdown_body
    return _NativeProjection(
        unit_type="web_page",
        provider_key=canonical_url,
        observations=(
            _ObservationInput("page_content", "content", normalized.markdown_body, semantic_value, {}, body_time),
        ),
        relations=(),
        coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
        locator={"canonical_url": canonical_url, "title": item.title},
        title=_unit_title("Documentation page", ("Title", item.title), ("URL", canonical_url)),
    )
