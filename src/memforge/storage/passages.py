"""Source Passage records: the retrieval units of one Source Observation Revision."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CompiledPassage:
    """One passage as the compiler produces it from a pinned revision.

    ``ordinal`` numbers the passages of one Observation Revision from 0 in
    document order. ``range_start`` and ``range_end`` are the character range
    the passage reads in the revision content. ``heading_path`` names the
    section the passage belongs to, outermost first, and ``body`` is its text.
    ``token_count`` counts the body's tokens under the compiler's fixed
    tokenizer.
    """

    ordinal: int
    range_start: int
    range_end: int
    heading_path: tuple[str, ...]
    body: str
    token_count: int
