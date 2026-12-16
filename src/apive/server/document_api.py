"""Reading a stored document and its attachments, and the card a search row shows a Source Passage as."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from apive.config import AppConfig
from apive.retrieval.documents import (
    DEFAULT_DOCUMENT_PASSAGES,
    MAX_DOCUMENT_PASSAGES,
    document_window,
    named_attachments,
)
from apive.retrieval.hits import PassageCard
from apive.runtime import passage_store
from apive.server.principal import resolve_request_principal
from apive.server.provenance import DocumentArtifactStore, source_unit_content_url
from apive.server.references import (
    DOCUMENT,
    PASSAGE,
    SOURCE_ARTIFACT,
    Reference,
    document_reference,
    parse_reference,
    passage_reference,
    source_artifact_reference,
)
from apive.source_types import address_keys
from apive.source_types.addresses import provider_address
from apive.storage.adapters.context import AccessScope
from apive.storage.adapters.protocols import DocumentAttachment, PassageStore, StoredDocument

__all__ = [
    "ATTACHMENT_ID",
    "AttachmentDetail",
    "AttachmentReadRequest",
    "AttachmentReadResponse",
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
ATTACHMENT_ID = "the id names an attachment"


class AttachmentDetail(BaseModel):
    """An image or file stored with a document."""

    id: str = Field(description="Opens the attachment (POST /api/v1/attachments/read).")
    name: str = Field(description="The file name the document's text names it by.")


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
    attachments: list[AttachmentDetail] = Field(
        default_factory=list, description="The stored images and files the text names, each opened by its id."
    )


def attachment_details(attachments: Sequence[DocumentAttachment]) -> list[AttachmentDetail]:
    return [
        AttachmentDetail(id=source_artifact_reference(attachment.revision_id), name=attachment.name)
        for attachment in attachments
    ]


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
        attachments=attachment_details(card.attachments),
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
    """A window of a stored document."""

    id: str = Field(description="The document's reference, whichever reference or address opened it.")
    title: str
    url: str | None = None
    document_time: str | None = None
    source_id: str
    text: str | None = Field(default=None, description="The window's passages; null for a document without passages.")
    next_offset: int | None = Field(default=None, description="Where the document goes on; null at its end.")
    attachments: list[AttachmentDetail] = Field(
        default_factory=list,
        description=(
            "The stored images and files the window's text names, each opened by its id; "
            "every one the document holds when it has no passages."
        ),
    )
    resource_url: str | None = Field(default=None, description="Serves the document's stored content.")


class AttachmentReadRequest(BaseModel):
    """The attachment to open, by the id a passage card, a document or a Memory's Evidence listed it under."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)


class AttachmentReadResponse(BaseModel):
    """An image or file stored with a document, and where its bytes are served."""

    id: str
    name: str
    title: str = Field(description="The title of the document that holds it.")
    url: str | None = Field(default=None, description="The document's own address at its provider.")
    source_id: str
    resource_url: str = Field(description="Serves the stored bytes.")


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
    router = APIRouter(prefix="/api/v1", tags=["documents"])
    documents = APIRouter(prefix="/documents")
    attachments = APIRouter(prefix="/attachments")

    @documents.post("/read", response_model=DocumentReadResponse)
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
            document, around = found[0], None
        else:
            target = parse_reference(str(req.id))
            if target is not None and target.kind == SOURCE_ARTIFACT:
                raise HTTPException(status_code=400, detail=ATTACHMENT_ID)
            opened = await _referenced(store, scope, target) if store is not None and target is not None else None
            if opened is None:
                raise HTTPException(status_code=410, detail=DOCUMENT_CHANGED)
            document, around = opened
        answer = DocumentReadResponse(
            id=document_reference(document.source_unit_id),
            title=document.title,
            url=provider_address(document.source_url),
            document_time=document.modified_at,
            source_id=document.source_id,
        )
        answer.resource_url = source_unit_content_url(
            await db.get_source_unit_input(document.source_unit_id), config, artifact_store,
        )
        passages = await store.document_passages(document.source_unit_id, scope)
        if passages or answer.resource_url is None:
            window = document_window(
                document.source_type,
                document.title,
                passages,
                offset=req.offset,
                limit=req.limit,
                around=around,
            )
            answer.text, answer.next_offset = window.text, window.next_offset
        # A document without passages, such as a selected image file, is read from its stored
        # content by the client, and is its attachments.
        answer.attachments = attachment_details(
            named_attachments(answer.text or "", document.attachments, document_url=document.source_url)
            if passages
            else document.attachments
        )
        return document_read_response(answer)

    @attachments.post("/read", response_model=AttachmentReadResponse)
    async def read_attachment(
        req: AttachmentReadRequest,
        request: Request,
        db: Any = Depends(get_db),
        config: AppConfig = Depends(get_config),
    ):
        """Name where an attachment's bytes are served, by the id a document's text was listed with.

        An id that names no current attachment and one whose document the
        caller may not read both answer 410, so neither reveals what is stored.
        """
        store = passage_store(request.app.state.runtime_provider, db, config)
        scope = AccessScope(
            user_id=resolve_request_principal(request),
            include_private=True,
            active_project=None,
            scope_mode="project-first",
        )
        target = parse_reference(req.id)
        revision = (
            await db.get_source_artifact_revision(target.ids[0])
            if store is not None and target is not None and target.kind == SOURCE_ARTIFACT and len(target.ids) == 1
            else None
        )
        document = (
            (await store.documents([revision.source_unit_id], scope)).get(revision.source_unit_id)
            if revision is not None
            else None
        )
        if revision is None or document is None:
            raise HTTPException(status_code=410, detail=DOCUMENT_CHANGED)
        return AttachmentReadResponse(
            id=source_artifact_reference(revision.observation_revision_id),
            name=revision.filename,
            title=document.title,
            url=provider_address(document.source_url),
            source_id=document.source_id,
            resource_url=revision.resource_url,
        )

    router.include_router(documents)
    router.include_router(attachments)
    return router


async def _referenced(
    store: PassageStore, scope: AccessScope, target: Reference
) -> tuple[StoredDocument, str | None] | None:
    """The document a reference opens, and the passage to show it around."""

    unit_id: str | None = None
    around: str | None = None
    match target.kind, target.ids:
        case (kind, (passage_id,)) if kind == PASSAGE:
            record = (await store.get_many([passage_id], scope)).get(passage_id)
            if record is not None:
                unit_id, around = record.source_unit_id, passage_id
        case (kind, (source_unit_id,)) if kind == DOCUMENT:
            unit_id = source_unit_id
    document = (await store.documents([unit_id], scope)).get(unit_id) if unit_id is not None else None
    return (document, around) if document is not None else None
