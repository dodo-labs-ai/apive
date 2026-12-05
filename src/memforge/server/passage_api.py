"""The Source Passage routes: read one passage the caller may read, and the card a search row shows it as."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from memforge.config import AppConfig
from memforge.retrieval.hits import PassageCard, passage_card
from memforge.runtime import passage_store
from memforge.server.principal import resolve_request_principal
from memforge.source_structure.source_passages import passage_id as compiled_passage_id
from memforge.storage.adapters.context import AccessScope, allowed_search_statuses

__all__ = ["PassageCardDetail", "build_passage_router", "passage_card_detail"]


class PassageCardDetail(BaseModel):
    """A Source Passage as a search result shows it."""

    id: str
    source_id: str
    title: str
    heading_path: list[str]
    text: str
    document_time: str | None = None
    resource_url: str = Field(description="Reads this passage with links to the passages before and after it.")


def passage_resource_url(passage_id: str) -> str:
    return f"/api/v1/passages/{quote(passage_id, safe='')}/resource"


def passage_card_detail(card: PassageCard) -> PassageCardDetail:
    return PassageCardDetail(
        id=card.id,
        source_id=card.source_id,
        title=card.title,
        heading_path=list(card.heading_path),
        text=card.text,
        document_time=card.document_time,
        resource_url=passage_resource_url(card.id),
    )


def build_passage_router(*, get_db: Callable[..., Any], get_config: Callable[..., AppConfig]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/passages", tags=["passages"])

    @router.get("/{passage_id}/resource")
    async def get_passage_resource(
        passage_id: str,
        request: Request,
        db: Any = Depends(get_db),
        config: AppConfig = Depends(get_config),
    ):
        """Read one Source Passage the caller may read, with links to the passages before and after it.

        The neighbours are the passages next to it in its Observation revision.
        A revision still stored by an older passage compiler has no neighbours
        to link until it is compiled again. A passage the caller cannot read,
        or a datastore that keeps no passages, is indistinguishable from a
        missing passage.
        """
        store = passage_store(request.app.state.runtime_provider, db, config)
        # The caller's own access; passages have no lifecycle status to filter.
        scope = AccessScope(
            user_id=resolve_request_principal(request),
            include_private=True,
            allowed_statuses=allowed_search_statuses(),
            active_project=None,
            scope_mode="project-first",
        )
        record = (await store.get_many([passage_id], scope)).get(passage_id) if store is not None else None
        if store is None or record is None:
            raise HTTPException(status_code=404, detail="Passage not found")
        before, after = (
            compiled_passage_id(record.observation_revision_id, record.ordinal + step) for step in (-1, 1)
        )
        neighbours = await store.get_many([before, after] if record.ordinal > 0 else [after], scope)
        payload = {
            "passage": passage_card_detail(passage_card(record)).model_dump(),
            "previous_url": passage_resource_url(before) if before in neighbours else None,
            "next_url": passage_resource_url(after) if after in neighbours else None,
        }
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return Response(content=body, media_type="application/json", headers={
            "Cache-Control": "private, no-store",
            "X-Content-SHA256": hashlib.sha256(body).hexdigest(),
            # A stored passage id is a hex digest, so the name needs no escaping.
            "Content-Disposition": f'inline; filename="passage-{record.id}.json"',
        })

    return router
