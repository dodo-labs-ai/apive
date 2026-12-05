"""Lean lifecycle helpers for memory state transitions."""

from __future__ import annotations

from memforge.models import MemoryStatus

RETIRED_REASONS = {
    "source_deleted",
    "expired",
    "admin_hidden",
    "rejected",
    "privacy_removed",
    "no_support",
}


def normalize_memory_status(status: str | MemoryStatus) -> str:
    """Return the canonical stored status.

    ``decayed`` remains accepted as a compatibility alias, but new writes store
    ``retired`` because the status means hidden/retired, not ranking decay.
    """
    raw = status.value if isinstance(status, MemoryStatus) else str(status)
    return "retired" if raw == "decayed" else raw


