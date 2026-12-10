"""A stored document as a reader sees it: its passages in order, with their headings.

A document is a Source Unit. Its passages come from its Observations, in the
order its source type declares their kinds, then by source time: a Jira issue
reads as the issue, its comments, then its changes, and a conversation as its
messages. ``offset`` and ``limit`` of a window count passages.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from apive.source_types import source_type_descriptor
from apive.sources.time import parse_source_time
from apive.storage.adapters.protocols import DocumentPassage

__all__ = [
    "DEFAULT_DOCUMENT_PASSAGES",
    "MAX_DOCUMENT_PASSAGES",
    "DocumentWindow",
    "document_order",
    "document_window",
    "reader_headings",
]

DEFAULT_DOCUMENT_PASSAGES = 40
"""Passages in a window by default: most documents whole, at about 400 tokens a passage."""

MAX_DOCUMENT_PASSAGES = 200


@dataclass(frozen=True, slots=True)
class DocumentWindow:
    """Consecutive passages of one document as plain text.

    ``next_offset`` is where the document goes on, and ``None`` at its end.
    """

    text: str
    next_offset: int | None


def reader_headings(source_type: str, title: str, heading_path: Sequence[str]) -> tuple[str, ...]:
    """The headings of ``heading_path`` a reader sees above a passage, outermost first.

    A record's heading path starts with its framing fields, such as its ids
    and times, which are no headings: the document's title and time carry
    them. A conversation's sender is kept, as the name alone.
    """

    descriptor = source_type_descriptor(source_type)
    if descriptor is None or not descriptor.record_schemas:
        return tuple(heading_path)
    labels = {
        label
        for schema in descriptor.record_schemas.values()
        for label in (
            *(label for _pointer, label in schema.framing_fields),
            *(field.label for field in schema.fields if field.contextual and field.label),
        )
    }
    headings = list(heading_path)
    speakers: list[str] = []
    while headings:
        label, separator, value = headings[0].partition(": ")
        if separator and label in labels:
            if label == descriptor.speaker_label and value.strip():
                speakers.append(value.strip())
        elif " ".join(headings[0].split()) != title:
            break
        headings.pop(0)
    return (*speakers, *headings)


def document_order(source_type: str, passages: Sequence[DocumentPassage]) -> list[DocumentPassage]:
    """``passages`` of one document in reading order."""

    descriptor = source_type_descriptor(source_type)
    kinds = list(descriptor.evidence_profiles) if descriptor is not None else []

    def position(passage: DocumentPassage) -> tuple[int, float, str, str, int]:
        kind = passage.observation_type
        instant = parse_source_time(passage.record.document_time)
        return (
            kinds.index(kind) if kind in kinds else len(kinds),
            instant.timestamp() if instant is not None else 0.0,
            passage.provider_key,
            passage.record.observation_id,
            passage.record.ordinal,
        )

    return sorted(passages, key=position)


def document_window(
    source_type: str,
    title: str,
    passages: Sequence[DocumentPassage],
    *,
    offset: int | None = None,
    limit: int = DEFAULT_DOCUMENT_PASSAGES,
    around: str | None = None,
) -> DocumentWindow:
    """``limit`` passages of one document from ``offset``.

    Without an offset the window starts at the document's start, or, with
    ``around``, holds that passage in its middle as far as the document's ends
    allow.
    """

    ordered = document_order(source_type, passages)
    if offset is None:
        offset = 0
        if around is not None:
            index = next((i for i, passage in enumerate(ordered) if passage.record.id == around), 0)
            offset = max(0, min(index - limit // 2, len(ordered) - limit))
    end = offset + limit
    blocks: list[str] = []
    shown: tuple[str, ...] = ()
    for passage in ordered[offset:end]:
        headings = reader_headings(source_type, title, passage.record.heading_path)
        common = 0
        while common < min(len(shown), len(headings)) and shown[common] == headings[common]:
            common += 1
        blocks.extend(f"{'#' * min(level + 1, 6)} {headings[level]}" for level in range(common, len(headings)))
        blocks.append(passage.record.body.strip("\n"))
        shown = headings
    return DocumentWindow(text="\n\n".join(blocks), next_offset=end if end < len(ordered) else None)
