"""Compile the Source Passages of one Source Observation Revision.

A passage is a retrieval unit read from the revision's structure alone: the
Evidence Fragments and the Reading index that extraction also reads, with no
model call. Compilation runs in three steps.

1. Units. A unit is a structural Reading Group: one Fragment, or one outermost
   list with its lead-in. A table read row by row is one unit, its header
   and then its rows. Heading Fragments are not units: they name their
   section in its heading path. A canonical record field with an empty value
   (``""``, ``[]``, ``{}`` or ``null``) is no unit. A unit over ``CEILING``
   tokens is cut at line boundaries, and a single line too long for one piece
   is cut at token boundaries; each piece of a cut Markdown table repeats the
   table's header and separator lines.
2. Sections. Units that share a section key form one section, and a passage
   never crosses a section. In a headed document the key is the deepest
   heading scope, and a document without headings is one section. A canonical
   record declares its sections in its schema
   (:class:`~apive.source_adapters.contracts.RecordSection`); the key is the
   declared section with any heading scope inside the field. A record's
   sections come in declared order, a document's in document order.
3. Parts. A section of ``total`` tokens is cut, only between units, into
   ``ceil(total / BUDGET)`` consecutive parts of close to equal size, and no
   part grows past ``CEILING``. Each part is one passage.

A record passage is headed by the record's framing fields and the section
name. Its body shows each field's own framing and context once per array
element, then the value, as ``Label: value`` in a section of several fields.

Tokens are counted by one fixed offline measure (:func:`count_tokens`), which
keeps passage boundaries independent of the Embedding Profile and of any
tokenizer download.
"""

from __future__ import annotations

import json
import math
import re
import string
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Mapping, Sequence

from apive.source_structure.evidence_fragments import EvidenceFragment, EvidenceFragmentKind, build_revision_fragment_index
from apive.source_structure.revision_reading import ReadingGroup, RevisionReadingIndex, build_revision_reading_index
from apive.source_adapters.contracts import CanonicalRecordSchema
from apive.sources.projection import SourceAnchor, SourceObservationRevision
from apive.sources.representation import representation_contract_for_profile

BUDGET = 400
"""Target passage size in tokens; a section larger than this is cut into balanced parts."""

CEILING = 2048
"""Largest passage in tokens, a guard against embedding-model input limits; a larger unit is cut."""

PASSAGE_COMPILER_VERSION = 1
"""Raised whenever the compiler's output for an unchanged revision can change.

Passage ids are ``(revision, ordinal, version)``, so a change to the token
measure, ``BUDGET``, ``CEILING``, the section rules or a schema's declared
sections raises it.
"""

# Heading Fragment types: Markdown headings and RST titles, HTML h1 to h6, and both inside canonical records.
_HEADING_TYPE = re.compile(r"(?:^|-)(?:heading|h[1-6])$")
_QUOTE_MARKERS = re.compile(r"^(?:>[ \t]?)+")
_ATX_OPENING = re.compile(r"^#{1,6}(?:\s+|$)")
_ATX_CLOSING = re.compile(r"\s+#+$")
_EMPTY_VALUES = frozenset({"", "[]", "{}", "null"})

# The offline token measure: one token per ASCII letter run of up to 8, digit
# run of up to 3, and any other character, such as an accented, CJK, Cyrillic or
# Greek letter or a symbol. Against cl100k_base it reads a median 1.23 times
# (p10 1.04, p1 0.93) on prose, Markdown and records, 1.0 on Chinese and Greek,
# 2.0 on Russian and 0.74 on German compounds. Counting accented letters into
# runs reads German and French lower still, since cl100k splits them more.
_PIECE = re.compile(r"[A-Za-z]{1,8}|\d{1,3}|\S")
_RUN = re.compile(r"\S+")
# A run without spaces this long, such as base64 or a hash, counts at least one token per two characters.
_LONG_RUN = 32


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


@dataclass(frozen=True, slots=True)
class _Unit:
    range_start: int
    range_end: int
    text: str
    tokens: int
    section: tuple[object, ...]
    heading_path: tuple[str, ...]
    # A record field's own framing and context lines, shown once per element above its values.
    prefix: tuple[str, ...] = ()
    # The context Fragments that identify the field's record element; ``None`` outside records.
    element: tuple[SourceAnchor, ...] | None = None
    # Whether ``text`` is one ``Label: value`` line of a section of several fields.
    labelled: bool = False
    is_table: bool = False


@dataclass(frozen=True, slots=True)
class _HeadingScope:
    anchor: SourceAnchor
    range_start: int
    range_end: int
    name: str


@dataclass(frozen=True, slots=True)
class _Structure:
    """The structure that places a unit in its section."""

    scopes: tuple[_HeadingScope, ...]
    # The context fields a canonical record shows with each Fragment of a field.
    field_context: Mapping[SourceAnchor, tuple[EvidenceFragment, ...]]
    schema: CanonicalRecordSchema | None


def compile_source_passages(revision: SourceObservationRevision) -> tuple[CompiledPassage, ...]:
    """The passages of one revision, numbered from 0.

    A revision with no readable text, such as a binary Artifact or a revision
    its profile cannot compile, has no passages.
    """

    contract = representation_contract_for_profile(revision.evidence_profile)
    fragments = build_revision_fragment_index(revision).fragments
    index = build_revision_reading_index(revision, fragments)
    units = _reading_units(index, contract.canonical_schema if contract else None)
    passages: list[CompiledPassage] = []
    for section in _sections(units):
        pieces = [piece for unit in section for piece in _cut_at_ceiling(unit)]
        for start, end in _balanced_parts([piece.tokens for piece in pieces], BUDGET, cap=CEILING):
            passages.append(_passage(len(passages), pieces[start:end], revision.content))
    return tuple(passages)


def passage_id(observation_revision_id: str, ordinal: int) -> str:
    """The stable id of one passage: an unchanged revision keeps its passage ids."""

    material = json.dumps([observation_revision_id, ordinal, PASSAGE_COMPILER_VERSION], separators=(",", ":"))
    return sha256(material.encode()).hexdigest()[:32]


def count_tokens(text: str) -> int:
    """The compiler's fixed token measure of ``text``."""

    return len(_token_ends(text))


def _reading_units(index: RevisionReadingIndex, schema: CanonicalRecordSchema | None) -> list[_Unit]:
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
        schema=schema,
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
    for members in _tables(index, by_anchor):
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
    """A heading's text without block quote or heading markers or reStructuredText underlines."""

    lines = (
        _ATX_CLOSING.sub("", _ATX_OPENING.sub("", _QUOTE_MARKERS.sub("", line.strip()).strip()))
        for line in text.splitlines()
    )
    return " ".join(
        line for line in lines if line and not all(character in string.punctuation for character in line)
    )


def _unit(members: tuple[EvidenceFragment, ...], structure: _Structure) -> _Unit:
    start = min(_range(member)[0] for member in members)
    end = max(_range(member)[1] for member in members)
    enclosing = tuple(
        scope for scope in structure.scopes if scope.range_start <= start and end <= scope.range_end
    )
    scope_anchor = enclosing[-1].anchor if enclosing else None
    headings = tuple(scope.name for scope in enclosing if scope.name)
    text = "\n".join(member.reading.core.strip("\n") for member in members)
    # A whole table, or a table read row by row: its header, then its rows.
    first = members[0].fragment_type
    is_table = first.endswith("markdown-table-header") or (len(members) == 1 and first.endswith("markdown-table"))
    reading = members[0].reading
    if reading.field is None:
        return _Unit(
            range_start=start, range_end=end, text=text, tokens=count_tokens(text),
            section=(None, scope_anchor), heading_path=headings, is_table=is_table,
        )
    schema = structure.schema
    if schema is None:
        raise ValueError(f"record field {reading.field} has no canonical record schema")
    section_index = schema.section_of(reading.field)
    if section_index is None:
        raise ValueError(f"{schema.qualified_name} declares no section for {reading.field}")
    section = schema.sections[section_index]
    if reading.core.strip() in _EMPTY_VALUES:
        text = ""
    context = structure.field_context.get(members[0].anchor, ())
    framed = {pointer for pointer, _label, _value in reading.framing}
    shown = (
        *((pointer, f"{label}: {value}") for pointer, label, value in reading.framing),
        *(
            (item.reading.field, f"{item.reading.label}: {item.reading.core}" if item.reading.label else item.reading.core)
            for item in context
            if item.reading.field not in framed and item.reading.core
        ),
    )
    labelled = len(section.fields) > 1 and reading.label is not None
    if labelled and text:
        text = f"{reading.label}: {text}"
    prefix = tuple(line for pointer, line in shown if _per_element(schema, pointer))
    return _Unit(
        range_start=start,
        range_end=end,
        text=text,
        tokens=count_tokens("\n".join((*prefix, text))),
        section=(section_index, scope_anchor),
        heading_path=(
            *(line for pointer, line in shown if not _per_element(schema, pointer)),
            *((section.name,) if section.name else ()),
            *headings,
        ),
        prefix=prefix,
        element=tuple(item.anchor for item in context),
        labelled=labelled,
        is_table=is_table,
    )


def _per_element(schema: CanonicalRecordSchema, pointer: str | None) -> bool:
    """Whether a framing or context field varies by array element: its declared pointer has a ``*`` segment."""

    field = schema.field_of(pointer) if pointer is not None else None
    return field is not None and "*" in field.json_pointer.split("/")


def _tables(
    index: RevisionReadingIndex, by_anchor: Mapping[SourceAnchor, EvidenceFragment],
) -> list[tuple[EvidenceFragment, ...]]:
    """Each table read row by row, as its header Fragment followed by the rows the header governs."""

    rows: dict[SourceAnchor, list[SourceAnchor]] = {}
    for group in index.groups:
        if not group.kind.endswith("markdown-table"):
            continue
        for anchor in group.governing_anchors:
            if anchor in by_anchor and by_anchor[anchor].fragment_type.endswith("markdown-table-header"):
                rows.setdefault(anchor, []).extend(group.trigger_anchors)
    return [
        tuple(by_anchor[anchor] for anchor in (header, *members) if _is_readable(by_anchor[anchor]))
        for header, members in rows.items()
    ]


def _is_readable(fragment: EvidenceFragment) -> bool:
    """Whether a Fragment is passage text: selectable source text, not record context or an Artifact."""

    return fragment.kind is EvidenceFragmentKind.TEXT and fragment.reading.role == "selectable"


def _range(fragment: EvidenceFragment) -> tuple[int, int]:
    start, end = fragment.anchor.range_start, fragment.anchor.range_end
    assert start is not None and end is not None, "a text Fragment has a revision range"
    return start, end


def _sections(units: Sequence[_Unit]) -> list[list[_Unit]]:
    """Units grouped by section key: a record's sections in declared order, a document's in document order."""

    sections: dict[tuple[object, ...], list[_Unit]] = {}
    for unit in units:
        sections.setdefault(unit.section, []).append(unit)
    return sorted(sections.values(), key=_declared_order)


def _declared_order(members: Sequence[_Unit]) -> int:
    section_index = members[0].section[0]
    return -1 if section_index is None else int(section_index)


def _cut_at_ceiling(unit: _Unit) -> list[_Unit]:
    """Cut a unit over the ceiling at line boundaries; every piece keeps the unit's range and prefix.

    A Fragment is the smallest range anything cites, so pieces of one unit
    share its range. A line that alone exceeds the piece budget, such as an
    inline base64 image or minified JSON, is cut at token boundaries, so no
    piece outgrows the embedding input the ceiling guards.
    """

    if unit.tokens <= CEILING:
        return [unit]
    lines = unit.text.splitlines(keepends=True)
    header = "".join(lines[:2]) if unit.is_table and len(lines) > 2 else ""
    fixed = count_tokens("\n".join((*unit.prefix, header)))
    budget = max(CEILING - fixed, CEILING // 2)
    body = [segment for line in (lines[2:] if header else lines) for segment in _token_segments(line, budget)]
    pieces = []
    for start, end in _balanced_parts([count_tokens(segment) for segment in body], budget, cap=budget):
        text = (header + "".join(body[start:end])).strip("\n")
        pieces.append(replace(unit, text=text, tokens=count_tokens("\n".join((*unit.prefix, text)))))
    return pieces


def _token_segments(line: str, budget: int) -> list[str]:
    """A line over ``budget`` tokens cut at token boundaries into balanced segments, else the line itself."""

    ends = _token_ends(line)
    if len(ends) <= budget:
        return [line]
    count = math.ceil(len(ends) / budget)
    bounds = [0, *(ends[len(ends) * k // count - 1] for k in range(1, count)), len(line)]
    return [line[start:end] for start, end in zip(bounds, bounds[1:]) if start < end]


def _token_ends(text: str) -> list[int]:
    """The end offset of each token of ``text`` under the offline measure."""

    ends: list[int] = []
    for run in _RUN.finditer(text):
        start, end = run.span()
        pieces = [start + piece.end() for piece in _PIECE.finditer(run.group())]
        if end - start > _LONG_RUN and len(pieces) < math.ceil((end - start) / 2):
            ends.extend(range(start + 2, end, 2))
            ends.append(end)
        else:
            ends.extend(pieces)
    return ends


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


def _passage(ordinal: int, units: Sequence[_Unit], content: str) -> CompiledPassage:
    body = _body(units)
    return CompiledPassage(
        ordinal=ordinal,
        ranges=_ranges(units, content),
        heading_path=units[0].heading_path,
        body=body,
        token_count=count_tokens(body),
    )


def _ranges(units: Sequence[_Unit], content: str) -> tuple[tuple[int, int], ...]:
    """The units' revision ranges in document order, joined across whitespace and block quote markers.

    Units are disjoint Fragments or lists of them, so ranges of different
    units never overlap. A Fragment is the smallest range anything cites, so
    the pieces of one unit cut at the ceiling all keep its range, and the
    passages holding them share it.
    """

    ranges: list[tuple[int, int]] = []
    for start, end in sorted({(unit.range_start, unit.range_end) for unit in units}):
        gap = content[ranges[-1][1] : start] if ranges else ""
        if ranges and all(not _QUOTE_MARKERS.sub("", line.strip()).strip() for line in gap.splitlines()):
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
        else:
            ranges.append((start, end))
    return tuple(ranges)


def _body(units: Sequence[_Unit]) -> str:
    """The passage text: blocks apart by a blank line, and one element's labelled fields under one prefix."""

    blocks: list[str] = []
    previous: _Unit | None = None
    for unit in units:
        if previous is not None and unit.labelled and previous.labelled and unit.element == previous.element:
            blocks[-1] += "\n" + unit.text
        else:
            blocks.append("\n".join((*unit.prefix, unit.text)))
        previous = unit
    return "\n\n".join(blocks)
