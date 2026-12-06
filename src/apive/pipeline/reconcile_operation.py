"""The operations a reconciliation decides for one extracted Memory candidate."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from apive.storage.memory_records.extraction import RawMemory

__all__ = ["ReconcileAction", "ReconcileOperation"]


class ReconcileAction(str, Enum):
    ADD = "ADD"
    UPDATE = "UPDATE"
    SUPERSEDE = "SUPERSEDE"
    DELETE = "DELETE"
    NOOP = "NOOP"


@dataclass
class ReconcileOperation:
    """A single reconciliation operation from the LLM."""

    action: ReconcileAction
    memory_id: str | None = None  # existing memory ID (for UPDATE/SUPERSEDE/DELETE/NOOP)
    memory: RawMemory | None = None  # new or updated memory (for ADD/UPDATE/SUPERSEDE)
    reason: str | None = None
    # Program-owned outcome of L3; never parsed from an LLM reconciliation action.
    support_revalidation_skipped: bool = False
