"""A module's part in the core storage transactions that change rows it derives from (OSS ADR 0062).

A module that keeps its own tables in the workspace database, as Memory
does, derives its rows from core rows: Documents, Sources and projects. When
a core transaction changes those, the module's rows must change in the same
transaction, or the two disagree after a failure. A :class:`StorageParticipant`
is how the module takes part: the core calls it on the connection and inside
the transaction it holds, before it commits, and the participant writes its
own tables and never commits or rolls back. A failure raised by a participant
rolls the whole transaction back.

The core also asks its participants when it decides something from rows they
may hold: whether a Document is still named, which Sources still hold it, and
whether a stored object is still referenced. A database without participants
runs every operation as a core-only transaction.

This is the SQLite form of the seam: participants are coroutines on the
``Database`` connection. An adapter whose connection is synchronous declares
its own form with the same operations.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

__all__ = ["DocumentHold", "StorageParticipant", "NO_HOLD"]


@dataclass(frozen=True)
class DocumentHold:
    """What a module's rows say about one Document a Source is removing."""

    by_removing_source: bool = False
    """A row of the module still names the Document as the removing Source's."""
    named: bool = False
    """A row of the module still names the Document, under any Source."""
    source_ids: frozenset[str] = frozenset()
    """The Sources the module's rows name the Document under."""


NO_HOLD = DocumentHold()


class StorageParticipant(Protocol):
    """What one module does inside the core storage transactions that change the rows it derives from."""

    async def document_written(self, doc_id: str) -> None:
        """Follow a Document row the transaction inserted or updated."""

    async def document_hold(self, doc_id: str, *, source_id: str) -> DocumentHold:
        """Say whether the module still names a Document that ``source_id`` is removing."""

    async def document_deleted(self, doc_id: str) -> None:
        """Remove what the module keeps for a Document row the transaction deleted."""

    async def source_written(self, source_id: str, *, name: str) -> None:
        """Follow a Source row the transaction inserted or updated, ``name`` being its name now."""

    async def source_retiring(self, source_id: str, *, now: str) -> Sequence[str]:
        """Release what the module derived from a Source being retired; return the items it retired."""

    async def artifact_referenced(self, artifact_uri: str, *, source_id: str) -> bool:
        """Whether a row of the module still names a stored object of ``source_id``."""

    async def access_transition_size(self, source_id: str) -> int:
        """How many of the module's items an access change of ``source_id`` reconciles."""

    async def project_deleting(self, project_key: str, *, moved_to: str, item_ids: Sequence[str]) -> None:
        """Move the module's ``item_ids`` of a project being deleted to ``moved_to``."""

    async def vector_corpus_size(self, corpus: str) -> int | None:
        """How many vectors the module's ``corpus`` holds, or ``None`` for a corpus it does not own."""
