"""Types shared by the stages of Memory search: channels, fusion, ranking and rerank."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from memforge.retrieval.query_plan import LexicalQueryPlan
from memforge.storage.adapters.protocols import KeywordCandidate

__all__ = ["ChannelResults", "GraphContribution", "RankedCandidate"]


@dataclass
class RankedCandidate:
    """One Memory as it moves through fusion, ranking and rerank."""

    memory_id: str
    rrf_score: float = 0.0
    final_score: float = 0.0
    updated_at: datetime | None = None
    project_key: str | None = None
    repo_identifier: str | None = None
    retrieval_evidence: dict[str, Any] | None = None


@dataclass(frozen=True)
class GraphContribution:
    """The graph rank of one Memory, from the linked entity that ranked it best."""

    memory_id: str
    rank: int
    multiplier: float
    entity_id: int


@dataclass
class ChannelResults:
    """What each Memory channel returned for one query."""

    names: list[str]
    lexical_plan: LexicalQueryPlan
    vector_results: list[tuple[str, float]] = field(default_factory=list)
    content_results: list[tuple[str, float]] = field(default_factory=list)
    metadata_hits: list[KeywordCandidate] = field(default_factory=list)
    metadata_evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    graph_contributions: dict[str, GraphContribution] = field(default_factory=dict)
