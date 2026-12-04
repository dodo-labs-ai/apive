"""Compile the Source Passages of one Source Observation Revision.

A passage is a retrieval unit read from the revision's structure alone: the
Evidence Fragments and the Reading index that extraction also reads, with no
model call. Compilation runs in three steps.

1. Units. A unit is a structural Reading Group: one Fragment, or one outermost
   list with its lead-in. Heading Fragments are not units: they name their
   section in its heading path. A unit over ``CEILING`` tokens is cut at line
   boundaries, and a single line too long for one piece is cut at token
   boundaries; each piece of a cut Markdown table repeats the table's header
   and separator lines.
2. Sections. Consecutive units that share a section key form one section, and
   a passage never crosses a section. In a headed document the key is the
   deepest heading scope; in a canonical record it is the field with its
   context fields and any heading scope inside the field; a document without
   headings is one section.
3. Parts. A section of ``total`` tokens is cut, only between units, into
   ``ceil(total / BUDGET)`` consecutive parts of close to equal size, and no
   part grows past ``CEILING``. Each part is one passage.

Tokens are counted with the ``cl100k_base`` encoding, one fixed measure that
keeps passage boundaries independent of the Embedding Profile.
"""

from __future__ import annotations

import json
import math
import re
import string
from dataclasses import dataclass, replace
from functools import cache
from hashlib import sha256
from typing import Mapping, Sequence

import tiktoken

from memforge.pipeline.evidence_fragments import EvidenceFragment, EvidenceFragmentKind, build_revision_fragment_index
from memforge.pipeline.revision_reading import ReadingGroup, RevisionReadingIndex, build_revision_reading_index
from memforge.source_projection import SourceAnchor, SourceObservationRevision
from memforge.storage.passages import CompiledPassage

BUDGET = 400
"""Target passage size in tokens; a section larger than this is cut into balanced parts."""

CEILING = 2048
"""Largest passage in tokens, a guard against embedding-model input limits; a larger unit is cut."""

PASSAGE_COMPILER_VERSION = 1
"""Raised whenever the compiler's output for an unchanged revision can change."""

# Heading Fragment types: Markdown headings and RST titles, HTML h1 to h6, and both inside canonical records.
_HEADING_TYPE = re.compile(r"(?:^|-)(?:heading|h[1-6])$")
_ATX_OPENING = re.compile(r"^#{1,6}(?:\s+|$)")
_ATX_CLOSING = re.compile(r"\s+#+$")


@dataclass(frozen=True, slots=True)
class _Unit:
    range_start: int
    range_end: int
    text: str
    tokens: int
    section: tuple[object, ...]
    heading_path: tuple[str, ...]
    is_table: bool = False


@dataclass(frozen=True, slots=True)
class _HeadingScope:
    anchor: SourceAnchor
    range_start: int
    range_end: int
    name: str


@dataclass(frozen=True, slots=True)
class _Structure:
    """The Reading index structure that places a unit in its section."""

    scopes: tuple[_HeadingScope, ...]
    # The context fields a canonical record shows with each Fragment of a field.
    field_context: Mapping[SourceAnchor, tuple[EvidenceFragment, ...]]


def compile_source_passages(revision: SourceObservationRevision) -> tuple[CompiledPassage, ...]:
    """The passages of one revision in document order, numbered from 0.

    A revision with no readable text, such as a binary Artifact or a revision
    its profile cannot compile, has no passages.
    """

    fragments = build_revision_fragment_index(revision).fragments
    units = _reading_units(build_revision_reading_index(revision, fragments))
    passages: list[CompiledPassage] = []
    for section in _sections(units):
        pieces = [piece for unit in section for piece in _cut_at_ceiling(unit)]
        for start, end in _balanced_parts([piece.tokens for piece in pieces], BUDGET, cap=CEILING):
            passages.append(_passage(len(passages), pieces[start:end]))
    return tuple(passages)


def passage_id(observation_revision_id: str, ordinal: int) -> str:
    """The stable id of one passage: an unchanged revision keeps its passage ids."""

    material = json.dumps([observation_revision_id, ordinal, PASSAGE_COMPILER_VERSION], separators=(",", ":"))
    return sha256(material.encode()).hexdigest()[:32]


def _reading_units(index: RevisionReadingIndex) -> list[_Unit]:
    """The structural Reading Groups of one revision in document order."""

    by_anchor = {fragment.anchor: fragment for fragment in index.fragments}
    structure = _Structure(
        scopes=_heading_scopes(index.groups, by_anchor),
        field_context={
            anchor: tuple(by_anchor[context] for context in group.governing_anchors if context in by_anchor)
            for group in index.groups
            if group.kind == "canonical-field-context"
            for anchor in group.trigger_anchors
        },
    )
    claimed = {scope.anchor for scope in structure.scopes}
    groups: list[tuple[EvidenceFragment, ...]] = []
    for listing in index.lists:
        members = tuple(
            by_anchor[anchor]
            for anchor in (*listing.governing_anchors, *listing.trigger_anchors)
            if anchor in by_anchor and _is_readable(by_anchor[anchor])
        )
        if members:
            groups.append(members)
            claimed.update(member.anchor for member in members)
    groups.extend(
        (fragment,)
        for fragment in index.fragments
        if fragment.anchor not in claimed and _is_readable(fragment)
    )
    units = [_unit(members, structure) for members in groups]
    return sorted((unit for unit in units if unit.text.strip()), key=lambda unit: (unit.range_start, unit.range_end))


def _heading_scopes(
    groups: Sequence[ReadingGroup], by_anchor: Mapping[SourceAnchor, EvidenceFragment],
) -> tuple[_HeadingScope, ...]:
    """Every heading scope of the Reading index, outermost first, named by its governing heading."""

    scopes: dict[SourceAnchor, _HeadingScope] = {}
    for group in groups:
        if group.is_list or len(group.governing_anchors) != 1:
            continue
        heading = by_anchor.get(group.governing_anchors[0])
        if (
            heading is None
            or not _HEADING_TYPE.search(heading.fragment_type)
            or heading.anchor.range_start != group.range_start
        ):
            continue
        scopes.setdefault(heading.anchor, _HeadingScope(
            anchor=heading.anchor,
            range_start=group.range_start,
            range_end=group.range_end,
            name=_heading_name(heading.reading.core),
        ))
    return tuple(sorted(scopes.values(), key=lambda scope: (scope.range_start, -scope.range_end)))


def _heading_name(text: str) -> str:
    """A heading's text without Markdown markers or reStructuredText underlines."""

    lines = (_ATX_CLOSING.sub("", _ATX_OPENING.sub("", line.strip())) for line in text.splitlines())
    return " ".join(
        line for line in lines if line and not all(character in string.punctuation for character in line)
    )


def _unit(members: tuple[EvidenceFragment, ...], structure: _Structure) -> _Unit:
    start = min(_range(member)[0] for member in members)
    end = max(_range(member)[1] for member in members)
    enclosing = tuple(
        scope for scope in structure.scopes if scope.range_start <= start and end <= scope.range_end
    )
    field_path = _field_path(members[0], structure.field_context.get(members[0].anchor, ()))
    text = "\n".join(member.reading.core.strip("\n") for member in members)
    return _Unit(
        range_start=start,
        range_end=end,
        text=text,
        tokens=_tokens(text),
        section=(members[0].reading.field, field_path, enclosing[-1].anchor if enclosing else None),
        heading_path=(*field_path, *(scope.name for scope in enclosing if scope.name)),
        is_table=len(members) == 1 and members[0].fragment_type.endswith("markdown-table"),
    )


def _field_path(fragment: EvidenceFragment, context: Sequence[EvidenceFragment]) -> tuple[str, ...]:
    """How a canonical record names a field: its framing, its other context fields, then its label.

    Text outside a canonical record has none of these, so its path is empty.
    """

    reading = fragment.reading
    framed = {pointer for pointer, _label, _value in reading.framing}
    return (
        *(f"{label}: {value}" for _pointer, label, value in reading.framing),
        *(
            f"{item.reading.label}: {item.reading.core}" if item.reading.label else item.reading.core
            for item in context
            if item.reading.field not in framed and item.reading.core
        ),
        *((reading.label,) if reading.label else ()),
    )


def _is_readable(fragment: EvidenceFragment) -> bool:
    """Whether a Fragment is passage text: selectable source text, not record context or an Artifact."""

    return fragment.kind is EvidenceFragmentKind.TEXT and fragment.reading.role == "selectable"


def _range(fragment: EvidenceFragment) -> tuple[int, int]:
    start, end = fragment.anchor.range_start, fragment.anchor.range_end
    assert start is not None and end is not None, "a text Fragment has a revision range"
    return start, end


def _sections(units: Sequence[_Unit]) -> list[list[_Unit]]:
    sections: list[list[_Unit]] = []
    for unit in units:
        if sections and sections[-1][-1].section == unit.section:
            sections[-1].append(unit)
        else:
            sections.append([unit])
    return sections


def _cut_at_ceiling(unit: _Unit) -> list[_Unit]:
    """Cut a unit over the ceiling at line boundaries; every piece keeps the unit's range.

    A Fragment is the smallest range anything cites, so pieces of one unit
    share its range. A line that alone exceeds the piece budget, such as an
    inline base64 image or minified JSON, is cut at token boundaries, so no
    piece outgrows the embedding input the ceiling guards.
    """

    if unit.tokens <= CEILING:
        return [unit]
    lines = unit.text.splitlines(keepends=True)
    header = "".join(lines[:2]) if unit.is_table and len(lines) > 2 else ""
    budget = max(CEILING - _tokens(header), CEILING // 2)
    body = [segment for line in (lines[2:] if header else lines) for segment in _token_segments(line, budget)]
    pieces = []
    for start, end in _balanced_parts([_tokens(segment) for segment in body], budget, cap=budget):
        text = (header + "".join(body[start:end])).strip("\n")
        pieces.append(replace(unit, text=text, tokens=_tokens(text)))
    return pieces


def _token_segments(line: str, budget: int) -> list[str]:
    """A line over ``budget`` tokens cut at token boundaries into balanced segments, else the line itself."""

    tokens = _encoding().encode(line, disallowed_special=())
    if len(tokens) <= budget:
        return [line]
    # Offsets are character positions, so every segment is an exact slice of the line.
    _text, offsets = _encoding().decode_with_offsets(tokens)
    count = math.ceil(len(tokens) / budget)
    bounds = [0, *(offsets[len(tokens) * k // count] for k in range(1, count)), len(line)]
    return [line[start:end] for start, end in zip(bounds, bounds[1:]) if start < end]


def _balanced_parts(sizes: Sequence[int], budget: int, *, cap: int) -> list[tuple[int, int]]:
    """Cut items into ``ceil(total / budget)`` consecutive parts of close to equal size.

    One linear scan closes a part at the item boundary nearest the running
    target ``k * total / n``. After an item larger than a part, the target
    moves to the first multiple past the running total. A part is closed there
    only when it and what remains after it each hold at least half a part, so
    an item far larger than the others gets no tiny part beside it. A part is
    always closed before an item that would take it past ``cap``, so no part
    exceeds ``cap`` unless one item alone does. Returns ``(start, end)`` index
    ranges.
    """

    total = sum(sizes)
    if total <= budget:
        return [(0, len(sizes))] if sizes else []
    step = total / math.ceil(total / budget)
    parts: list[tuple[int, int]] = []
    part_start, part_tokens, running, k = 0, 0, 0, 1
    for index, size in enumerate(sizes):
        target = k * step
        at_target = (
            part_tokens >= step / 2
            and total - running >= step / 2
            and running + size > target
            and target - running <= running + size - target
        )
        if at_target or (index > part_start and part_tokens + size > cap):
            parts.append((part_start, index))
            part_start, part_tokens = index, 0
            k = max(k + 1, math.floor(running / step) + 1)
        running += size
        part_tokens += size
    parts.append((part_start, len(sizes)))
    return parts


def _passage(ordinal: int, units: Sequence[_Unit]) -> CompiledPassage:
    body = "\n\n".join(unit.text for unit in units)
    return CompiledPassage(
        ordinal=ordinal,
        range_start=min(unit.range_start for unit in units),
        range_end=max(unit.range_end for unit in units),
        heading_path=units[0].heading_path,
        body=body,
        token_count=_tokens(body),
    )


@cache
def _encoding() -> tiktoken.Encoding:
    return tiktoken.get_encoding("cl100k_base")


def _tokens(text: str) -> int:
    # Source text may contain special-token literals such as "<|endoftext|>"; they count as plain text.
    return len(_encoding().encode(text, disallowed_special=()))
