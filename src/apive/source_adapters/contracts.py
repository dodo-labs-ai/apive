"""Source-neutral declarations consumed by the representation compiler."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Callable, Mapping

from apive.sources.projection import (
    EvidenceCoordinateSpace,
    EvidenceRepresentationProfile,
    ProjectionCoverage,
    SourceRelationType,
    UnitTitle,
)
from apive.sources.time import reported_source_time


@dataclass(frozen=True, slots=True)
class DeclaredTextOrigin:
    """Source-owned meaning added to a selection from outside its core range."""

    start: int
    end: int
    content_value: str


@dataclass(frozen=True, slots=True)
class DeclaredTextFragment:
    """One complete native selection in decoded-field Unicode coordinates.

    ``content_value`` is the format-owned comparison value, never model text.
    The compiler independently binds the range to the immutable record.
    """

    start: int
    end: int
    kind: str
    presentation: str
    content_value: str
    interpretation_origins: tuple[DeclaredTextOrigin, ...] = ()


@dataclass(frozen=True, slots=True)
class DeclaredTextGroup:
    start: int
    end: int
    context_ranges: tuple[tuple[int, int], ...] = ()
    together: bool = False


@dataclass(frozen=True, slots=True)
class ParsedDeclaredText:
    fragments: tuple[DeclaredTextFragment, ...]
    groups: tuple[DeclaredTextGroup, ...] = ()


@dataclass(frozen=True, slots=True)
class DeclaredTextFormat:
    """An adapter-owned format; invalid or unsupported source raises ValueError."""

    name: str
    version: int
    parse: Callable[[str], ParsedDeclaredText]

    def __post_init__(self) -> None:
        if not self.name or self.version <= 0:
            raise ValueError("declared text format requires a versioned name")


@dataclass(frozen=True, slots=True)
class CanonicalRecordField:
    """One field of a canonical record and how a reader is shown it.

    A field is selectable: its value is a claim a Memory can cite as Primary
    Evidence. A ``contextual`` field is shown with the selectable fields of its
    record but is never cited as Primary, such as a comment's author or time.

    ``governs_interpretation`` says whether a contextual field can change which
    claim its record's selectable text supports: who said it, what it refers to,
    its scope, or which field it belongs to. It holds by default. Declare
    ``False`` only for a field a reader is shown but that never changes what the
    text means, such as the time a comment was last edited; a change to that
    field alone is then no change in what the record says. It decides only what
    counts as changed between two revisions: the field is still shown, framed
    and bound to the Evidence that displays it.
    """

    json_pointer: str
    nested_profile: str | None = None
    # The version of a nested ``markdown-structural`` reading; 2 reads inside tables and block quotes.
    nested_profile_version: int = 1
    comparison_keys: tuple[str, ...] = ()
    contextual: bool = False
    text_format: DeclaredTextFormat | None = None
    label: str | None = None
    framing_fields: tuple[tuple[str, str], ...] = ()
    comparison_pointer: str | None = None
    presentation_keys: tuple[str, ...] = ()
    governs_interpretation: bool = True

    def __post_init__(self) -> None:
        if self.nested_profile not in {None, "markdown-structural", "plain-text"}:
            raise ValueError("unsupported nested canonical-record text profile")
        if self.nested_profile_version not in {1, 2} or (
            self.nested_profile_version != 1 and self.nested_profile != "markdown-structural"
        ):
            raise ValueError("unsupported nested canonical-record text profile version")
        if self.text_format is not None and self.nested_profile is not None:
            raise ValueError("canonical text field must declare exactly one format")
        if self.label is not None and not self.label.strip():
            raise ValueError("canonical field label must not be blank")
        if not self.governs_interpretation and not self.contextual:
            raise ValueError("only a contextual field can be shown without governing interpretation")

    @property
    def reads_inner_blocks(self) -> bool:
        """Whether this field's nested Markdown reads inside tables and block quotes (version 2)."""

        return self.nested_profile == "markdown-structural" and self.nested_profile_version >= 2

    def names(self, pointer: str) -> bool:
        """Whether ``pointer`` is this field: its declared pointer or one occurrence of it.

        A ``*`` segment of the declared pointer stands for any array index, so
        ``/comments/*/body`` names ``/comments/3/body`` and itself.
        """

        declared, actual = self.json_pointer.split("/"), pointer.split("/")
        return len(declared) == len(actual) and all(
            expected == value or (expected == "*" and value.isdecimal())
            for expected, value in zip(declared, actual, strict=True)
        )


@dataclass(frozen=True, slots=True)
class RecordSection:
    """Selectable fields of a record that a reader reads together.

    A record's sections are its reading structure, as headings are a
    document's: a Source Passage never crosses a section, and a long section is
    cut into balanced passages. ``fields`` names declared selectable fields by
    their declared pointers; a pointer with a ``*`` segment covers every array
    element, so one section holds all of them. ``name``, when given, heads the
    section's passages; a section that holds the record's whole text needs none.
    """

    fields: tuple[str, ...]
    name: str | None = None

    def __post_init__(self) -> None:
        if not self.fields:
            raise ValueError("a record section must name at least one field")
        if self.name is not None and not self.name.strip():
            raise ValueError("a record section name must not be blank")


@dataclass(frozen=True, slots=True)
class CanonicalRecordSchema:
    """A versioned record shape: its fields, how a reader is shown them, and its sections.

    ``sections`` partition the selectable fields: every selectable field is in
    exactly one section, and a section names only selectable fields. Every
    framing pointer, of the schema or of a field, names a declared field. A
    schema that breaks either rule cannot be built.
    """

    name: str
    version: int
    fields: tuple[CanonicalRecordField, ...]
    sections: tuple[RecordSection, ...]
    tombstone_pointer: str | None = None
    model_interpretation: str | None = None
    framing_fields: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        selectable = [field.json_pointer for field in self.fields if not field.contextual]
        sectioned = [pointer for section in self.sections for pointer in section.fields]
        if sorted(sectioned) != sorted(selectable):
            raise ValueError(
                f"{self.qualified_name} sections must name each selectable field exactly once: "
                f"selectable {sorted(selectable)}, sectioned {sorted(sectioned)}"
            )
        framing = [pointer for pointer, _label in self.framing_fields] + [
            pointer for field in self.fields for pointer, _label in field.framing_fields
        ]
        undeclared = sorted({pointer for pointer in framing if self.field_of(pointer) is None})
        if undeclared:
            raise ValueError(f"{self.qualified_name} frames with undeclared fields: {undeclared}")

    @property
    def qualified_name(self) -> str:
        """The schema as records and manifests name it: ``name:version``."""

        return f"{self.name}:{self.version}"

    def field_of(self, pointer: str) -> CanonicalRecordField | None:
        """The declared field ``pointer`` names, as itself or one array occurrence of it."""

        return next((field for field in self.fields if field.names(pointer)), None)

    def section_of(self, pointer: str) -> int | None:
        """The index of the section holding the field ``pointer`` names, or ``None`` for a contextual field."""

        field = self.field_of(pointer)
        if field is None:
            return None
        return next((index for index, section in enumerate(self.sections) if field.json_pointer in section.fields), None)


@dataclass(frozen=True, slots=True)
class EvidenceRepresentationContract:
    profile: EvidenceRepresentationProfile
    canonical_schema: CanonicalRecordSchema | None = None

    def __post_init__(self) -> None:
        if (self.profile.name == "canonical-record") != (self.canonical_schema is not None):
            raise ValueError("canonical schema ownership must match the representation profile")


@dataclass(frozen=True, slots=True)
class _ObservationInput:
    """One Observation as the provider payload gives it.

    ``observed_at`` is the source's own time for this content (design 0.9):
    when the provider last changed it, or ``None`` when the provider records
    no usable time. It is never a discovery, fetch, submission or sync time.

    ``record_schema`` names the canonical record schema (``name:version``) a
    stored record was collected under, such as a conversation member's. The
    record is read under that schema rather than the one the adapter declares
    today. A record the current adapter maps from the provider's response names
    none.

    ``evidence_profile`` is the profile this Observation is read under when the
    adapter chooses one of its contract's alternatives; ``None`` reads it under
    the profile the contract declares.
    """

    observation_type: str
    provider_key: str
    content: str
    semantic_value: object
    locator: Mapping[str, object]
    observed_at: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    semantic_hash: str | None = None
    record_schema: str | None = None
    evidence_profile: EvidenceRepresentationProfile | None = None

    def __post_init__(self) -> None:
        # One UTC form for every provider's time, whatever format it reported.
        object.__setattr__(self, "observed_at", reported_source_time(self.observed_at))


def _unit_title(kind: str, *fields: tuple[str, object]) -> UnitTitle:
    """Name a Unit by the values present in its provider payload; absent values are omitted, never guessed."""
    return UnitTitle(
        kind=kind,
        fields=tuple(
            (name, " ".join(str(value).split()))
            for name, value in fields
            if value is not None and str(value).strip()
        ),
    )


@dataclass(frozen=True, slots=True)
class _UnitEndpoint:
    """An adapter-declared relation target outside the projected Unit."""

    unit_type: str
    provider_key: str


@dataclass(frozen=True, slots=True)
class _NativeProjection:
    """One provider payload as a Source Unit, its Observations and its Unit Title."""

    unit_type: str
    provider_key: str
    observations: tuple[_ObservationInput, ...]
    relations: tuple[
        tuple[SourceRelationType, str | _UnitEndpoint, str | _UnitEndpoint, str | None, Mapping[str, object]], ...
    ]
    coverage: ProjectionCoverage
    locator: Mapping[str, object]
    # None only when the payload tombstones the whole Unit.
    title: UnitTitle | None


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


# Version 2 reads inside tables and block quotes: each table row is a Fragment
# under the table's header, and each block of a quote one under the quote's first block.
MARKDOWN_STRUCTURAL_PROFILE = EvidenceRepresentationProfile(
    name="markdown-structural",
    version=2,
    coordinate_space=EvidenceCoordinateSpace.UNICODE_SCALAR,
)
# Markdown that also reads a reStructuredText section title (an underlined line) as a heading.
MARKDOWN_RST_TITLES_PROFILE = EvidenceRepresentationProfile(
    name="markdown-rst-titles",
    version=2,
    coordinate_space=EvidenceCoordinateSpace.UNICODE_SCALAR,
)
# Version 1 read a whole table or block quote as one Fragment; revisions stored under it stay readable.
LEGACY_MARKDOWN_PROFILES = frozenset(
    replace(profile, version=1) for profile in (MARKDOWN_STRUCTURAL_PROFILE, MARKDOWN_RST_TITLES_PROFILE)
)
BINARY_ARTIFACT_PROFILE = EvidenceRepresentationProfile(
    name="binary-artifact",
    version=1,
    coordinate_space=EvidenceCoordinateSpace.WHOLE_ARTIFACT,
)
PLAIN_TEXT_PROFILE = EvidenceRepresentationProfile(
    name="plain-text",
    version=1,
    coordinate_space=EvidenceCoordinateSpace.UNICODE_SCALAR,
)
# A Unit Title stored as the Unit's first Observation. No adapter projects it:
# the projection carries the Unit Title, and every reading shows it.
UNIT_TITLE_OBSERVATION_PROFILE = EvidenceRepresentationProfile(
    name="unit-identity",
    version=1,
    coordinate_space=EvidenceCoordinateSpace.UNICODE_SCALAR,
)


# Text files not declared Markdown are often reStructuredText: Sphinx projects
# write it as .rst or .txt, and mark section titles by underlining them.
_RST_TITLED_FILE_SUFFIXES = frozenset({".rst", ".txt"})
# The alternative profiles a file adapter may choose by a file's extension.
FILE_ALTERNATIVE_EVIDENCE_PROFILES = frozenset({MARKDOWN_RST_TITLES_PROFILE})


def file_evidence_profile(path: str) -> EvidenceRepresentationProfile | None:
    """The alternative profile a file's text is read under, chosen by its extension; None keeps the declared one."""

    return MARKDOWN_RST_TITLES_PROFILE if PurePosixPath(path).suffix.lower() in _RST_TITLED_FILE_SUFFIXES else None


def canonical_record_profile(schema_name: str, schema_version: int = 1) -> EvidenceRepresentationProfile:
    """The profile of an Observation stored as one canonical record of a schema."""

    return EvidenceRepresentationProfile(
        name="canonical-record",
        version=1,
        coordinate_space=EvidenceCoordinateSpace.UNICODE_SCALAR,
        schema_name=schema_name,
        schema_version=schema_version,
    )
