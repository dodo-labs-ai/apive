"""Confluence-owned immutable page representation declarations."""

from __future__ import annotations

from collections.abc import Mapping

from apive.models import ContentItem
from apive.source_adapters.contracts import (
    CanonicalRecordField,
    CanonicalRecordSchema,
    RecordSection,
    canonical_record_profile,
)
from apive.source_adapters.confluence_markdown import confluence_markdown
from apive.source_adapters.confluence_storage import STORAGE_FORMAT
from apive.sources.attachment_coverage import missing_attachments
from apive.sources.projection import EvidenceCoordinateSpace, EvidenceRepresentationProfile


# The item's extra field that holds the names its fetch looked up.
MENTION_NAMES_KEY = "mention_names"

# Storage format read by the native parser; readable until every page is reprocessed.
_STORAGE_PAGE_SCHEMA = CanonicalRecordSchema(
    name="confluence-page-storage", version=1,
    fields=(
        CanonicalRecordField("/title", contextual=True),
        CanonicalRecordField("/body", text_format=STORAGE_FORMAT),
    ),
    sections=(RecordSection(("/body",)),),
)
# The body is canonical Markdown, read inside tables and block quotes.
PAGE_SCHEMA = CanonicalRecordSchema(
    name="confluence-page", version=2,
    fields=(
        CanonicalRecordField("/title", contextual=True),
        CanonicalRecordField("/body", nested_profile="markdown-structural", nested_profile_version=2),
    ),
    sections=(RecordSection(("/body",)),),
)
CANONICAL_RECORD_SCHEMAS = {
    (schema.name, schema.version): schema for schema in (_STORAGE_PAGE_SCHEMA, PAGE_SCHEMA)
}
CURRENT_OBSERVATION_PROFILES = {"page_body": canonical_record_profile(PAGE_SCHEMA.name, PAGE_SCHEMA.version)}
# The pre-profile writer persisted normalized Markdown; NULL-profile backfill
# may attest only that historical contract.
LEGACY_OBSERVATION_PROFILES = {
    "page_body": EvidenceRepresentationProfile(
        "markdown-structural", 1, EvidenceCoordinateSpace.UNICODE_SCALAR,
    ),
}


def mention_names(item: ContentItem) -> dict[str, str]:
    """The display name of each person the fetched page mentions, by id, as its fetch recorded them."""
    return dict(item.extra.get(MENTION_NAMES_KEY) or {})


def page_record(title: str, storage: object, names: Mapping[str, str] | None = None) -> dict[str, str]:
    """The page's fetched storage value, converted to canonical Markdown with the ``names`` of the people it mentions."""
    if not isinstance(storage, str):
        raise ValueError("Confluence page projection requires its fetched storage value")
    return {
        "title": title, "body": confluence_markdown(storage, names),
        "representation": f"{PAGE_SCHEMA.name}:{PAGE_SCHEMA.version}",
    }

def project_native(*, source_id, item, native, normalized):
    """Build provider identity, immutable Observations, relations and coverage."""
    from apive.sources.projection import ProjectionCoverage, SourceRelationType
    from apive.sources.time import SOURCE_UPDATED_AT_KEY
    from apive.source_adapters.contracts import _ObservationInput, _NativeProjection, _UnitEndpoint, _unit_title, _canonical_json

    body_time = normalized.source_semantics.get(SOURCE_UPDATED_AT_KEY)
    page_id = str(item.extra.get("page_id") or item.item_id.removeprefix("confluence-"))
    parent_id = str(item.extra.get("parent_page_id") or "")
    relations = ()
    if parent_id:
        relations = (
            (
                SourceRelationType.CONTAINED_BY,
                "$unit",
                _UnitEndpoint("confluence_page", parent_id),
                f"{page_id}:parent",
                {},
            ),
        )

    semantic_value = page_record(item.title, native, mention_names(item))
    # The declared schema is part of immutable content identity, so a new
    # schema revises every page once even where its text reads the same.
    semantic_content = _canonical_json(semantic_value)
    return _NativeProjection(
        unit_type="confluence_page",
        provider_key=page_id,
        observations=(
            _ObservationInput(
                "page_body",
                f"{page_id}:body",
                semantic_content,
                semantic_value,
                {},
                body_time,
            ),
        ),
        relations=relations,
        coverage=(
            ProjectionCoverage.PARTIAL_PROJECTION if missing_attachments(item) else ProjectionCoverage.COMPLETE_SNAPSHOT
        ),
        locator={
            "page_id": page_id,
            "space_key": item.extra.get("space_key") or item.space_or_project,
            "parent_page_id": parent_id or None,
            "url": item.source_url,
        },
        title=_unit_title(
            "Confluence page",
            ("Space", item.extra.get("space_key") or item.space_or_project),
            ("Title", item.title),
        ),
    )
