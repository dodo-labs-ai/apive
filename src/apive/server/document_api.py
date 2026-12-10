"""Reading a stored document, and the card a search row shows a Source Passage as."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from apive.config import AppConfig
from apive.retrieval.documents import DEFAULT_DOCUMENT_PASSAGES, MAX_DOCUMENT_PASSAGES, document_window
from apive.retrieval.hits import PassageCard
from apive.runtime import passage_store
from apive.server.principal import resolve_request_principal
from apive.server.provenance import DocumentArtifactStore, source_unit_content_url, source_unit_resource_path
from apive.server.references import (
    ARTIFACT,
    DOCUMENT,
    PASSAGE,
    SOURCE_ARTIFACT,
    document_reference,
    parse_reference,
    passage_reference,
)
from apive.source_types import address_keys
from apive.source_types.addresses import provider_address
from apive.storage.adapters.context import AccessScope
from apive.storage.adapters.protocols import StoredDocument, PassageStore

__all__ = [
    "DOCUMENT_CHANGED",
    "DocumentReadRequest",
    "DocumentReadResponse",
    "PassageCardDetail",
    "build_document_read_router",
    "document_read_response",
    "passage_card_detail",
]

NOT_READABLE = "not indexed or not readable"
DOCUMENT_CHANGED = "the document changed"


class PassageCardDetail(BaseModel):
    """A Source Passage as a search result shows it."""

    id: str
    source_id: str
    reference: str = Field(description="Reads the passage's document around it (POST /api/v1/documents/read).")
    document_title: str = Field(description="The document's one-line title.")
    url: str | None = Field(default=None, description="The document's own address at its provider.")
    section: list[str] = Field(description="The headings a reader sees above the passage, outermost first.")
    title: str = Field(description="The Unit Title the passage is indexed under.")
    heading_path: list[str] = Field(description="The heading path the passage is indexed under.")
    text: str
    document_time: str | None = None


def passage_card_detail(card: PassageCard) -> PassageCardDetail:
    return PassageCardDetail(
        id=card.id,
        source_id=card.source_id,
        reference=passage_reference(card.id),
        document_title=card.document_title,
        url=card.url,
        section=list(card.section),
        title=card.title,
        heading_path=list(card.heading_path),
        text=card.text,
        document_time=card.document_time,
    )


class DocumentReadRequest(BaseModel):
    """What to read: a reference Apive issued, or the document's own address at its provider."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, min_length=1)
    url: str | None = Field(default=None, min_length=1)
    offset: int | None = Field(default=None, ge=0, description="First passage of the window.")
    limit: int = Field(default=DEFAULT_DOCUMENT_PASSAGES, ge=1, le=MAX_DOCUMENT_PASSAGES)

    @model_validator(mode="after")
    def _exactly_one_target(self) -> "DocumentReadRequest":
        if (self.id is None) == (self.url is None):
            raise ValueError("give exactly one of id and url")
        return self


class DocumentReadResponse(BaseModel):
    """A window of a stored document, or the stored object a reference names."""

    id: str = Field(description="The document's reference, whichever reference or address opened it.")
    title: str
    url: str | None = None
    document_time: str | None = None
    source_id: str
    text: str | None = Field(default=None, description="The window's passages; null for a stored object and for a document without passages.")
    next_offset: int | None = Field(default=None, description="Where the document goes on; null at its end.")
    resource_url: str | None = Field(
        default=None, description="Serves the stored bytes: the named object's, else the document's content."
    )


def document_read_response(answer: DocumentReadResponse) -> Response:
    """``answer`` with the hash a client verifies it by."""
    body = answer.model_dump_json().encode("utf-8")
    return Response(content=body, media_type="application/json", headers={
        "Cache-Control": "private, no-store",
        "X-Content-SHA256": hashlib.sha256(body).hexdigest(),
    })


def build_document_read_router(
    *,
    get_db: Callable[..., Any],
    get_config: Callable[..., AppConfig],
    get_document_store: Callable[..., DocumentArtifactStore],
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/documents", tags=["documents"])

    @router.post("/read", response_model=DocumentReadResponse)
    async def read_document(
        req: DocumentReadRequest,
        request: Request,
        db: Any = Depends(get_db),
        config: AppConfig = Depends(get_config),
        artifact_store: DocumentArtifactStore = Depends(get_document_store),
    ):
        """Read a window of a stored document by reference or by its provider address.

        The address is looked up among stored documents and never requested.
        When several Sources the caller may read hold it, the newest copy
        answers. An unknown address and one the caller may not read both
        answer 404, and a reference that opens nothing for the caller answers
        410, so neither reveals what is stored.
        """
        store = passage_store(request.app.state.runtime_provider, db, config)
        scope = AccessScope(
            user_id=resolve_request_principal(request),
            include_private=True,
            active_project=None,
            scope_mode="project-first",
        )
        if req.url is not None:
            found = await store.documents_by_address(address_keys(req.url), scope) if store is not None else []
            if store is None or not found:
                raise HTTPException(status_code=404, detail=NOT_READABLE)
            document, around, object_url = found[0], None, None
        else:
            target = await _referenced(store, db, scope, str(req.id)) if store is not None else None
            if store is None or target is None:
                raise HTTPException(status_code=410, detail=DOCUMENT_CHANGED)
            document, around, object_url = target
        answer = DocumentReadResponse(
            id=document_reference(document.source_unit_id),
            title=document.title,
            url=provider_address(document.source_url),
            document_time=document.modified_at,
            source_id=document.source_id,
        )
        if object_url is not None:
            answer.resource_url = object_url
            return document_read_response(answer)
        answer.resource_url = source_unit_content_url(
            await db.get_source_unit_input(document.source_unit_id), config, artifact_store,
        )
        passages = await store.document_passages(document.source_unit_id, scope)
        if not passages and answer.resource_url is not None:
            # Stored, but with nothing indexed to show: the client reads the stored content.
            return document_read_response(answer)
        window = document_window(
            document.source_type,
            document.title,
            passages,
            offset=req.offset,
            limit=req.limit,
            around=around,
        )
        answer.text, answer.next_offset = window.text, window.next_offset
        return document_read_response(answer)

    return router


async def _referenced(
    store: PassageStore, db: Any, scope: AccessScope, text: str
) -> tuple[StoredDocument, str | None, str | None] | None:
    """The document a reference opens, the passage to show it around, and the route of a stored object it names."""

    target = parse_reference(text)
    if target is None:
        return None
    unit_id: str | None = None
    around: str | None = None
    object_url: str | None = None
    match target.kind, target.ids:
        case (kind, (passage_id,)) if kind == PASSAGE:
            record = (await store.get_many([passage_id], scope)).get(passage_id)
            if record is not None:
                unit_id, around = record.source_unit_id, passage_id
        case (kind, (source_unit_id,)) if kind == DOCUMENT:
            unit_id = source_unit_id
        case (kind, (artifact, source_unit_id)) if kind == ARTIFACT:
            unit_id = source_unit_id
            object_url = f"{source_unit_resource_path(source_unit_id)}/artifacts/{quote(artifact, safe='')}"
        case (kind, (revision_id,)) if kind == SOURCE_ARTIFACT:
            revision = await db.get_source_artifact_revision(revision_id)
            if revision is not None:
                unit_id, object_url = revision.source_unit_id, revision.resource_url
    document = (await store.documents([unit_id], scope)).get(unit_id) if unit_id is not None else None
    return (document, around, object_url) if document is not None else None
