"""Canonical payload builders for derived memory and document indexes."""

from __future__ import annotations

from memforge.models import Memory

__all__ = ["memory_embedding_text"]


def memory_embedding_text(memory: Memory, entity_names: list[str] | None = None) -> str:
    """Build the canonical text embedded for a memory vector."""
    prefix = {
        "fact": "Fact",
        "decision": "Decision",
        "convention": "Convention",
        "procedure": "Procedure",
    }.get(memory.memory_type, "Knowledge")
    names = entity_names if entity_names is not None else memory.entity_refs
    entities = ", ".join(names) if names else ""
    return f"{prefix}: {memory.content}\nEntities: {entities}"
