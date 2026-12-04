"""Source Passage records: the retrieval units of one Source Observation Revision."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CompiledPassage:
    """One passage as the compiler produces it from a pinned revision.

    ``ordinal`` numbers the passages of one Observation Revision from 0 in
    section order. ``ranges`` are the character ranges of the revision content
    the passage reads, in document order. Ranges of different units never
    overlap. The passages holding the pieces of one unit cut at the ceiling
    share that unit's range, and a position in it maps to the passage with the
    first piece, the lowest such ordinal. ``heading_path`` names the section
    the passage belongs to, outermost first, and ``body`` is its text.
    ``token_count`` counts the body's tokens under the compiler's fixed offline
    token measure.
    """

    ordinal: int
    ranges: tuple[tuple[int, int], ...]
    heading_path: tuple[str, ...]
    body: str
    token_count: int

