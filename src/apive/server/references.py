"""The opaque references ``read_document`` accepts for what the core stores.

A reference is a kind and the ids of what it names. An agent passes back the
string it was given and never builds or reads one. The ids are percent-encoded,
so ``:`` only ever separates them.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote, unquote

__all__ = [
    "Reference",
    "artifact_reference",
    "document_reference",
    "parse_reference",
    "passage_reference",
    "reference",
    "source_artifact_reference",
]

PASSAGE = "psg"
DOCUMENT = "doc"
ARTIFACT = "art"
SOURCE_ARTIFACT = "rev"


@dataclass(frozen=True, slots=True)
class Reference:
    kind: str
    ids: tuple[str, ...]


def reference(kind: str, *ids: str) -> str:
    return f"{kind}_" + ":".join(quote(value, safe="") for value in ids)


def passage_reference(passage_id: str) -> str:
    """A Source Passage: its document, as a window around it."""
    return reference(PASSAGE, passage_id)


def document_reference(source_unit_id: str) -> str:
    """A stored document, as the Source of this Unit stored it."""
    return reference(DOCUMENT, source_unit_id)


def artifact_reference(source_unit_id: str, kind: str) -> str:
    """A stored object of a document, such as its ``pdf``."""
    return reference(ARTIFACT, kind, source_unit_id)


def source_artifact_reference(observation_revision_id: str) -> str:
    """One revision of a binary Artifact, such as an attached image."""
    return reference(SOURCE_ARTIFACT, observation_revision_id)


def parse_reference(text: str) -> Reference | None:
    """The reference ``text`` spells, or ``None`` when it has no such form."""
    kind, separator, rest = text.strip().partition("_")
    ids = tuple(unquote(value) for value in rest.split(":"))
    return Reference(kind, ids) if separator and kind and all(ids) else None
