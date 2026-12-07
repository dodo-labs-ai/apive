"""Record a Source's Unit for a Document, or its removal, as a sync records them, without running one."""

from __future__ import annotations

from datetime import datetime, timezone

from apive.models import ContentItem, NormalizedContent, RawContent, SourceUnitInput
from apive.pipeline.source_projection_adapters import project_source_item, project_source_unit_tombstone
from apive.storage.database import Database
from tests.sources.test_sync_bookkeeping import _confluence_raw_content, _jira_raw_content, _stored_input


async def unit_input(db: Database, source_id: str, doc_id: str) -> SourceUnitInput | None:
    """The stored input of the Source's current Unit for the Document."""

    unit = await db.find_source_unit_by_document_id(source_id, doc_id, current_only=True)
    return await db.get_source_unit_input(unit.id) if unit is not None else None


async def hold_document(
    db: Database,
    *,
    source_id: str,
    source_type: str,
    doc_id: str,
    title: str,
    markdown: str,
    version: str,
    source_url: str,
    space_or_project: str,
    raw_content_uri: str | None = None,
    raw_content_type: str | None = None,
    normalized_content_uri: str | None = None,
    pdf_content_uri: str | None = None,
    item_extra: dict | None = None,
    run_id: str | None = None,
) -> SourceUnitInput:
    """Record the Source's Unit for a Document, with the stored input a sync records."""

    now = datetime.now(timezone.utc)
    item = ContentItem(
        item_id=doc_id,
        title=title,
        source_url=source_url,
        last_modified=now,
        content_type="application/json" if source_type == "jira" else "text/markdown",
        space_or_project=space_or_project,
        version=version,
        extra=dict(item_extra or {}),
    )
    raw = (
        _jira_raw_content(item)
        if source_type == "jira"
        else _confluence_raw_content(item, markdown)
        if source_type == "confluence"
        else RawContent(item=item, body=markdown.encode("utf-8"), content_type="text/markdown")
    )
    projection = project_source_item(
        source_id=source_id,
        source_type=source_type,
        run_id=run_id or f"projection-fixture:{source_id}:{doc_id}",
        item=item,
        raw=raw,
        normalized=NormalizedContent(item=item, markdown_body=markdown),
        access_context={"access_policy": "workspace", "owner_user_id": "dev"},
    )
    unit_input = _stored_input(
        projection,
        item,
        markdown=markdown,
        raw_content_type=raw_content_type or raw.content_type,
        raw_content_uri=raw_content_uri,
        normalized_content_uri=normalized_content_uri,
        pdf_content_uri=pdf_content_uri,
    )
    await db.record_source_projection(projection, unit_input=unit_input)
    return unit_input


async def release_document(db: Database, *, source_id: str, source_type: str, doc_id: str) -> None:
    """Record the tombstone a sync records when the Source stops listing the Document."""

    unit = await db.find_source_unit_by_document_id(source_id, doc_id, current_only=True)
    assert unit is not None
    prior_observation_revisions = await db.get_current_source_observation_revisions(unit.id)
    await db.record_source_projection(
        project_source_unit_tombstone(
            source_type=source_type,
            run_id=f"projection-fixture-removal:{source_id}:{doc_id}",
            source_unit=unit,
            prior_unit_revision=await db.get_current_source_unit_revision(unit.id),
            prior_observation_revisions=prior_observation_revisions,
            reason="not_returned_by_authoritative_snapshot",
        )
    )

