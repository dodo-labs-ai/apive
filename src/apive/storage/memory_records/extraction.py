"""The records of a Memory extraction that a staged Source derivation stores.

The extraction contract version is recorded on every Source derivation and
hashed into its batch identities; storage refuses to commit a completed
derivation of another version. A new extraction prompt takes a new version
in the Memory module's extraction contract.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from apive.storage.memory_records.evidence import ResolvedEvidenceSelection

__all__ = [
    "PROJECTION_EXTRACTION_CONTRACT_VERSION",
    "FragmentSelectionErrorCode",
    "MemoryExtractionResult",
    "RawMemory",
]

# Stored derivations with any other value are superseded, never resumed.
PROJECTION_EXTRACTION_CONTRACT_VERSION = "projection-extraction-v24"


class FragmentSelectionErrorCode(str, Enum):
    CATALOG_UNUSABLE = "catalog_unusable"
    UNKNOWN_REF = "unknown_ref"
    DUPLICATE_REF = "duplicate_ref"
    INELIGIBLE_ROLE = "ineligible_role"
    INVALID_SELECTION = "invalid_selection"


@dataclass
class RawMemory:
    """A memory candidate extracted by the LLM, before dedup/insertion."""

    content: str
    memory_type: str
    entity_refs: list[str] = field(default_factory=list)
    valid_from: str | None = None
    valid_until: str | None = None
    evidence_quote: str | None = None
    # Current-revision coordinates of the Primary part of the resolved
    # Evidence selection, kept in the derivation output payload.
    evidence_range_start: int | None = None
    evidence_range_end: int | None = None
    evidence_anchor: str | None = None
    source_observation_id: str | None = None
    required_source_observation_ids: list[str] = field(default_factory=list)
    # Only exact application-resolved parts are stored. Catalog-local refs never
    # survive the model call or enter derivation/lifecycle identity.
    resolved_evidence_selection: ResolvedEvidenceSelection | None = None
    support_validation: dict[str, object] = field(default_factory=dict)


@dataclass
class MemoryExtractionResult:
    """Output of Call 2 (memory extraction)."""

    memories: list[RawMemory] = field(default_factory=list)
    protected_source_observation_ids: tuple[str, ...] = ()
    derivation_id: str | None = None
    error_type: str | None = None
    error: str | None = None
    metadata: dict = field(default_factory=dict)
