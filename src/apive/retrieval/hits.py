"""What a ranked search returns: one hit per item, best first.

An item is a Source Passage with the Memories whose Evidence it holds, or a
Memory alone. ``score`` is the item-fusion score that sets the order; a
Memory card's own ``relevance_score`` keeps meaning the Memory's ranking.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from apive.models import SearchResult
from apive.retrieval.documents import named_attachments, reader_headings
from apive.retrieval.rank_fusion import RankContribution
from apive.source_types.addresses import provider_address
from apive.storage.adapters.protocols import DocumentAttachment, PassageRecord, StoredDocument

__all__ = ["MemoryHit", "PassageCard", "PassageHit", "SearchHit", "memories_in_item_order", "passage_card"]


@dataclass(frozen=True, slots=True)
class PassageCard:
    """A Source Passage as a search result shows it."""

    id: str
    source_id: str
    document_title: str
    url: str | None
    section: tuple[str, ...]
    title: str
    heading_path: tuple[str, ...]
    text: str
    document_time: str | None
    attachments: tuple[DocumentAttachment, ...] = ()


def passage_card(record: PassageRecord, document: StoredDocument) -> PassageCard:
    """The card of a stored passage of ``document``.

    ``title`` and ``heading_path`` are what the index holds; ``document_title``
    and ``section`` are what a reader sees of them, and ``url`` is the
    document's own address at its provider, when it has one. ``attachments``
    are the document's stored files that the passage's text names.
    """
    return PassageCard(
        id=record.id,
        source_id=record.source_id,
        document_title=document.title,
        url=provider_address(document.source_url),
        section=reader_headings(document.source_type, document.title, record.heading_path),
        title=record.title,
        heading_path=record.heading_path,
        text=record.body,
        document_time=record.document_time,
        attachments=named_attachments(record.body, document.attachments, document_url=document.source_url),
    )


@dataclass(frozen=True, slots=True)
class PassageHit:
    """A passage, with the Memories whose Evidence it holds, best ranked first."""

    passage: PassageCard
    memories: tuple[SearchResult, ...]
    score: float
    contributions: tuple[RankContribution, ...] = ()


@dataclass(frozen=True, slots=True)
class MemoryHit:
    """A Memory that is an item of its own: no passage the caller can read and the query admits holds its Evidence."""

    memory: SearchResult
    score: float
    contributions: tuple[RankContribution, ...] = ()


SearchHit = PassageHit | MemoryHit


def memories_in_item_order(hits: Iterable[SearchHit]) -> list[SearchResult]:
    """Every Memory of ``hits``: a Memory hit's Memory and a passage hit's Memories, in item order."""
    memories: list[SearchResult] = []
    for hit in hits:
        memories.extend(hit.memories if isinstance(hit, PassageHit) else (hit.memory,))
    return memories
