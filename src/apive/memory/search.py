"""Memory search: the Memory module as a ranked corpus.

Vector, content BM25/FTS, metadata lexical, and entity-graph channels run in
parallel over Memories, then fuse through intent-specific weighted RRF before
the source-of-truth re-checks, the final ranking, the optional rerank, and
ordering by Memory Relations. The search engine pages the window this module
ranks and asks it for the cards of the page.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
import logging
import math
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

from apive.config import RetrievalConfig
from apive.evidence_role import EvidenceRole
from apive.memory.memory_relation_reader import (
    RelationGraph,
    is_outdated,
    load_relation_graph,
    order_by_relations,
    relation_contexts,
    relation_notice,
)
from apive.memory.recent_listing import (
    decode_recent_listing_cursor,
    encode_recent_listing_cursor,
    recent_listing_fingerprint,
)
from apive.memory.search_rerank import MemoryReranker
from apive.memory.search_types import ChannelResults, GraphContribution, RankedCandidate
from apive.models import Memory, MemoryRelationContext, SHARED_PROJECT_KEY, SearchResult
from apive.retrieval.contracts import MemoryQuery, RetrievalQuery
from apive.storage.filters import MemorySourceFilter, MemoryTimeRange, MemoryTimeRangeType
from apive.retrieval.intents import (
    RankedRetrievalIntent,
    fusion_weights,
    resolve_retrieval_intent,
    validate_requested_intent,
)
from apive.retrieval.query_analyzer import QueryAnalysis
from apive.retrieval.query_plan import (
    LexicalQueryPlan,
    MetadataLexicalQueryPlan,
    build_lexical_query_plan,
    sanitize_fts_query,
)
from apive.retrieval.rank_fusion import (
    RankedChannelItem,
    weighted_reciprocal_rank_fusion,
)
from apive.storage.adapters.context import ACTIVE_ONLY, AccessScope, MemoryScope, local_owner_scope, memory_scope
from apive.storage.adapters.protocols import (
    EntityLinkCandidate,
    KeywordCandidate,
    KeywordSearch,
    RangeRef,
    RecentMemoryItem,
    RecentMemoryPage,
    RelationalStore,
    VectorStore,
)

logger = logging.getLogger(__name__)

__all__ = [
    "CROSS_PROJECT_PENALTY",
    "MemoryRankingResult",
    "MemorySearch",
    "W_RECENCY_DEFAULT",
    "W_RRF_DEFAULT",
]

# Ranking weights for the final score. Queries lean on fused recall with a
# small recency contribution.
W_RRF_DEFAULT = 0.85
W_RECENCY_DEFAULT = 0.15

# Cross-project affinity penalty subtracted in `project-first` mode for any
# candidate that is neither the active project nor SHARED. Applied after RRF
# normalization and clamped at zero so a penalized candidate cannot go negative.
CROSS_PROJECT_PENALTY = 0.20
REPO_AFFINITY_BOOST = 0.05
_METADATA_SUBCHANNEL_WEIGHTS = {
    "bm25_metadata_tokens": 0.60,
    "metadata_alias": 0.30,
    "metadata_trigram": 0.10,
}
_METADATA_IDENTIFIER_CHANNELS = {"bm25_metadata_tokens", "metadata_alias"}

_QUOTED_IDENTITY_RE = re.compile(r'"([^"\n]+)"|“([^”\n]+)”')
_MAX_QUOTED_IDENTITY_LENGTH = 256


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _affinity_penalty(project_key: str | None, scope: AccessScope) -> float:
    """Cross-project penalty applied after RRF normalization.

    Returns 0.0 when:
      - scope_mode is "workspace" (no project narrowing)
      - the caller did not declare an active_project (legacy callers and
        the per-id readers have no frame of reference, so every project
        is treated equally and existing flat ranking is preserved)
      - project_key is SHARED (the team-wide bucket)
      - project_key equals scope.active_project (the caller's frame)

    Returns CROSS_PROJECT_PENALTY for every other key including UNSORTED,
    so unmapped knowledge degrades like any cross-project hit.
    """
    if scope.scope_mode == "workspace":
        return 0.0
    if scope.active_project is None:
        return 0.0
    if project_key == SHARED_PROJECT_KEY or project_key == scope.active_project:
        return 0.0
    return CROSS_PROJECT_PENALTY


def _age_days(dt: datetime | None) -> float:
    """Return age in fractional days from now (UTC).  Defaults to 0 if None."""
    if dt is None:
        return 0.0
    now = datetime.now(timezone.utc)
    # Ensure timezone-aware comparison
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = now - dt
    return max(delta.total_seconds() / 86400.0, 0.0)


def _recency_score(age_days: float, half_life: float = 90.0) -> float:
    """Exponential decay: exp(-0.693 * age_days / half_life)."""
    return math.exp(-0.693 * age_days / half_life)


def _has_strong_metadata_identity(
    query: str,
    metadata_hits: list[KeywordCandidate],
) -> bool:
    """Require an exact metadata field, without language-specific query parsing."""

    normalized_query = _normalize_identity_text(query)
    if not normalized_query:
        return False
    return any(
        normalized_query == _normalize_identity_text(field)
        for hit in metadata_hits
        if hit.channel in _METADATA_IDENTIFIER_CHANNELS
        for matched_text in hit.matched_text
        for field in matched_text.split("|")
    )


def _normalize_identity_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(
        "".join(character if character.isalnum() else " " for character in normalized).split()
    )


def _metadata_lexical_channel(
    metadata_hits: list[KeywordCandidate],
    *,
    k: int,
) -> list[tuple[str, float]]:
    scores: dict[str, float] = {}
    best_rank: dict[str, int] = {}
    for channel, weight in _METADATA_SUBCHANNEL_WEIGHTS.items():
        channel_hits = [
            hit for hit in metadata_hits
            if hit.channel == channel
        ]
        channel_hits.sort(key=lambda hit: hit.score, reverse=True)
        for rank_0, hit in enumerate(channel_hits):
            rank = rank_0 + 1
            scores[hit.memory_id] = scores.get(hit.memory_id, 0.0) + weight / (k + rank)
            best_rank[hit.memory_id] = min(best_rank.get(hit.memory_id, rank), rank)
    return sorted(
        scores.items(),
        key=lambda item: (-item[1], best_rank.get(item[0], 10**9), item[0]),
    )


def _weighted_rrf_fusion(
    *,
    vector_results: list[tuple[str, float]],
    content_results: list[tuple[str, float]],
    metadata_results: list[tuple[str, float]],
    graph_contributions: dict[str, GraphContribution],
    intent: RankedRetrievalIntent,
    k: int,
) -> list[RankedCandidate]:
    weights = fusion_weights(intent)
    fused = weighted_reciprocal_rank_fusion(
        channels={
            "vector": tuple(
                RankedChannelItem(memory_id, score)
                for memory_id, score in vector_results
            ),
            "bm25_content": tuple(
                RankedChannelItem(memory_id, score)
                for memory_id, score in content_results
            ),
            "metadata_lexical": tuple(
                RankedChannelItem(memory_id, score)
                for memory_id, score in metadata_results
            ),
            "graph": tuple(
                RankedChannelItem(
                    memory_id,
                    score=0.0,
                    rank=contribution.rank,
                    multiplier=contribution.multiplier,
                )
                for memory_id, contribution in graph_contributions.items()
            ),
        },
        weights=weights,
        k=k,
    )
    return [
        RankedCandidate(
            memory_id=item.item_id,
            rrf_score=item.score,
            retrieval_evidence={
                "rank_fusion": {
                    "intent": intent,
                    "rrf_score": item.score,
                    "contributions": [
                        asdict(contribution)
                        for contribution in item.contributions
                    ],
                }
            },
        )
        for item in fused
    ]


def _quoted_identity_query(query: str) -> str | None:
    """Return the first bounded identity that the caller explicitly quoted."""

    for match in _QUOTED_IDENTITY_RE.finditer(query):
        identity = " ".join(next(group for group in match.groups() if group).split())
        if identity and len(identity) <= _MAX_QUOTED_IDENTITY_LENGTH:
            return identity
    return None


def _entity_link_candidate_payload(candidate: EntityLinkCandidate) -> dict[str, Any]:
    return {
        "entity_id": candidate.entity_id,
        "canonical_name": candidate.canonical_name,
        "matched_alias": candidate.matched_alias,
        "channel": candidate.channel,
        "contributing_channels": list(candidate.contributing_channels),
        "score": candidate.score,
        "matched_text": candidate.matched_text,
        "activates_graph": candidate.activates_graph,
        "visible_memory_count": candidate.visible_memory_count,
        "visible_source_count": candidate.visible_source_count,
        "specificity": candidate.specificity,
    }


@dataclass
class MemoryRankingResult:
    """The ordered Memory window of one query, with what its cards need."""

    candidates: list[RankedCandidate]
    relation_graph: RelationGraph
    total_candidates: int
    diagnostics: Mapping[str, Any]
    memory_ids: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        self.memory_ids = tuple(candidate.memory_id for candidate in self.candidates)



# ---------------------------------------------------------------------------
# MemorySearch
# ---------------------------------------------------------------------------


class MemorySearch:
    """The Memory corpus of search: ranks Memories and builds their cards.

    Bound to the storage adapters, never to a database connection or a Chroma
    collection directly. Every read runs under the ``AccessScope`` the caller
    passes; the instance carries no caller identity.

    Parameters
    ----------
    relational : RelationalStore
        Source-of-truth rows plus the scoped graph, source/date, and ranking
        reads.
    keyword : KeywordSearch
        The BM25/FTS5 channel.
    vector : VectorStore
        The embedding channel; owns the distance-to-score conversion.
    config : RetrievalConfig
        Tuning knobs (``rrf_k``, ``recency_half_life_days``, etc.).
    structured_llm_client : Any | None
        The LLM client of the config-gated rerank.
    """

    def __init__(
        self,
        relational: RelationalStore,
        keyword: KeywordSearch,
        vector: VectorStore,
        config: RetrievalConfig,
        structured_llm_client: Any | None = None,
    ) -> None:
        self._relational = relational
        self._keyword = keyword
        self._vector = vector
        self._config = config
        self._reranker = MemoryReranker(relational, config, structured_llm_client)

    # ==================================================================
    # Listing
    # ==================================================================

    async def list_recent_memories(
        self,
        *,
        source_filter: MemorySourceFilter | None,
        time_range: MemoryTimeRange,
        memory_types: list[str] | None = None,
        page_size: int = 50,
        cursor: str | None = None,
        scope: AccessScope | None = None,
    ) -> dict[str, Any]:
        """List current Memories by exact predicates and a request-bound keyset.

        The cursor preserves a fixed UTC upper watermark and the last ordered
        key. It is not a database MVCC snapshot: concurrent or late-arriving
        source changes are intentionally observed by a new listing.
        """
        resolved_window = _validate_recent_listing(time_range, page_size)
        scope = memory_scope(scope or local_owner_scope(), ACTIVE_ONLY)
        normalized_filter = source_filter or MemorySourceFilter()
        normalized_types = tuple(dict.fromkeys(memory_types or ()))
        fingerprint = recent_listing_fingerprint(
            source_filter=normalized_filter,
            time_range=time_range,
            memory_types=normalized_types,
            scope=scope,
        )
        if cursor is None:
            listing_watermark = datetime.now(timezone.utc)
            after = None
        else:
            listing_watermark, after = decode_recent_listing_cursor(cursor, fingerprint=fingerprint)
        page = await self._relational.list_recent_memory_ids(
            normalized_filter,
            time_range,
            scope,
            memory_types=normalized_types,
            listing_watermark=listing_watermark,
            after=after,
            limit=page_size,
        )
        results = await self._recent_listing_cards(page.items, page_size, scope)
        return _recent_listing_response(
            page,
            results,
            time_field=time_range.date_type,
            resolved_window=resolved_window,
            page_size=page_size,
            listing_watermark=listing_watermark,
            fingerprint=fingerprint,
        )

    async def _recent_listing_cards(
        self,
        items: Sequence[RecentMemoryItem],
        page_size: int,
        scope: AccessScope,
    ) -> list[dict[str, Any]]:
        """The cards of a listing page, in listing order, each with when it matched."""
        ranked = [
            RankedCandidate(
                memory_id=item.memory_id,
                final_score=float(page_size - index),
                updated_at=item.sort_at,
            )
            for index, item in enumerate(items)
        ]
        enriched_results = await self._enrich_results([item.memory_id for item in items], ranked, scope=scope)
        matched_at_by_memory_id = {
            item.memory_id: item.sort_at.astimezone(timezone.utc).isoformat() for item in items
        }
        results: list[dict[str, Any]] = []
        for result in enriched_results:
            payload = asdict(result)
            payload.pop("relevance_score", None)
            payload["matched_at"] = matched_at_by_memory_id[result.memory_id]
            results.append(payload)
        return results

    async def list_by_source_and_time(
        self,
        *,
        source_filter: MemorySourceFilter | None,
        time_range: MemoryTimeRange | None,
        scope: AccessScope,
        options: MemoryQuery,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """List Memories by exact Source and time predicates, without relevance ranking."""
        if options.intent is not None:
            validate_requested_intent(options.intent)
            raise ValueError("retrieval intent requires a ranked query")
        if (source_filter is None or source_filter.is_empty()) and (
            time_range is None or time_range.is_empty()
        ):
            raise ValueError("queryless search requires source_filter or time_range")
        scope = memory_scope(scope, options.allowed_statuses)
        ids, total_candidates = await self._relational.list_ids_by_source_and_time(
            source_filter,
            time_range,
            scope,
            limit=limit,
            offset=offset,
            memory_types=options.memory_types,
        )
        ranked = [
            RankedCandidate(memory_id=memory_id, rrf_score=float(limit - index), final_score=float(limit - index))
            for index, memory_id in enumerate(ids)
        ]
        results = await self._enrich_results(ids, ranked, scope=scope)
        return {
            "query_analysis": {
                "detected_entities": [],
                "entity_linking": [],
                "entity_linking_channels": [],
                "unmatched_explicit_entities": [],
                "strategies_used": ["source_time_listing"],
            },
            "results": results,
            "total_candidates": total_candidates,
            "total_count": total_candidates,
            "candidate_count_kind": "exact",
            "ranking_window_size": len(ids),
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(results) < total_candidates,
        }

    # ==================================================================
    # Ranking a query
    # ==================================================================

    async def rank(
        self,
        query: RetrievalQuery,
        scope: AccessScope,
        options: MemoryQuery,
    ) -> MemoryRankingResult:
        """Rank the Memories the caller may see for ``query``, best first.

        The ranking shows the Memory statuses ``options.allowed_statuses`` names.

        The result is the whole window, ordered by Memory Relations after the
        final ranking; the caller pages it.
        """
        requested_intent = validate_requested_intent(options.intent)
        scope = memory_scope(scope, options.allowed_statuses)
        analysis, graph_candidates = await self._link_entities(query, scope, options)
        channels = await self._run_channels(query, scope, options, requested_intent, analysis, graph_candidates)

        intent_resolution = resolve_retrieval_intent(
            requested_intent,
            identity=channels.lexical_plan.identity,
            has_strong_metadata_identity=_has_strong_metadata_identity(query.text, channels.metadata_hits),
            has_traversable_entity=bool(graph_candidates),
        )
        rrf_k = self._config.rrf_k
        fused = _weighted_rrf_fusion(
            vector_results=channels.vector_results,
            content_results=channels.content_results,
            metadata_results=_metadata_lexical_channel(channels.metadata_hits, k=rrf_k),
            graph_contributions=channels.graph_contributions,
            intent=intent_resolution.resolved_intent,
            k=rrf_k,
        )
        self._attach_retrieval_evidence(fused, channels.metadata_evidence)
        fused = await self._filter_candidates_by_status(fused, scope)
        if (query.source_filter is not None and not query.source_filter.is_empty()) or (
            query.time_range is not None and not query.time_range.is_empty()
        ):
            supported = await self._relational.filter_ids_by_source_and_time(
                [c.memory_id for c in fused],
                query.source_filter,
                query.time_range,
            )
            fused = [c for c in fused if c.memory_id in supported]
        total_candidates = len(fused)

        ranked = await self._apply_ranking(fused, scope=scope)
        ranked = await self._reranker.rerank(query.text, ranked)

        relation_graph = await load_relation_graph(
            self._relational,
            [c.memory_id for c in ranked],
            scope,
        )
        candidate_by_id = {c.memory_id: c for c in ranked}
        ranked = [
            candidate_by_id[memory_id]
            for memory_id in order_by_relations([c.memory_id for c in ranked], relation_graph)
        ]
        return MemoryRankingResult(
            candidates=ranked,
            relation_graph=relation_graph,
            total_candidates=total_candidates,
            diagnostics={
                "query_analysis": {
                    "detected_entities": analysis.detected_entities,
                    "entity_linking": [
                        _entity_link_candidate_payload(candidate) for candidate in analysis.entity_linking
                    ],
                    "entity_linking_channels": list(analysis.entity_linking_channels),
                    "unmatched_explicit_entities": list(analysis.unmatched_explicit_entities),
                    "strategies_used": channels.names,
                },
                "retrieval_intent": intent_resolution.to_dict(),
            },
        )

    async def references(self, ranking: MemoryRankingResult) -> dict[str, list[RangeRef]]:
        """Where each ranked Memory's Evidence starts: its Primary, then its Required references, in stored order."""
        evidence = await self._relational.get_active_memory_support_evidence_many(list(ranking.memory_ids))
        references: dict[str, list[RangeRef]] = {}
        for memory_id, supports in evidence.items():
            ordered = sorted(supports, key=lambda support: support.role != EvidenceRole.PRIMARY)
            refs: list[RangeRef] = []
            for support in ordered:
                ref = RangeRef(support.anchor.observation_revision_id, support.anchor.range_start)
                if ref not in refs:
                    refs.append(ref)
            references[memory_id] = refs
        return references

    async def cards(
        self,
        ranking: MemoryRankingResult,
        memory_ids: Sequence[str],
        scope: AccessScope,
    ) -> list[SearchResult]:
        """The search cards of ``memory_ids``, a page of ``ranking``."""
        return await self._enrich_results(
            list(memory_ids),
            ranking.candidates,
            scope=scope,
            relation_graph=ranking.relation_graph,
        )

    async def _link_entities(
        self,
        query: RetrievalQuery,
        scope: MemoryScope,
        options: MemoryQuery,
    ) -> tuple[QueryAnalysis, list[EntityLinkCandidate]]:
        """Link query entities through the scoped relational channel."""
        analysis = QueryAnalysis()
        link_result = await self._relational.link_query_entities(
            query.text,
            scope=scope,
            explicit_entities=options.entities,
            source_filter=query.source_filter,
            time_range=query.time_range,
            memory_types=list(options.memory_types) or None,
        )
        analysis.entity_linking = list(link_result.candidates)
        analysis.entity_linking_channels = tuple(
            dict.fromkeys(
                channel
                for candidate in link_result.candidates
                for channel in candidate.contributing_channels
            )
        )
        analysis.unmatched_explicit_entities = link_result.unmatched_explicit_entities
        graph_candidates = [
            candidate for candidate in link_result.candidates if candidate.activates_graph
        ]
        analysis.detected_entities = [candidate.canonical_name for candidate in graph_candidates]
        analysis.detected_entity_ids = [candidate.entity_id for candidate in graph_candidates]
        analysis.use_graph = bool(graph_candidates)
        return analysis, graph_candidates

    async def _run_channels(
        self,
        query: RetrievalQuery,
        scope: MemoryScope,
        options: MemoryQuery,
        requested_intent: RankedRetrievalIntent | None,
        analysis: QueryAnalysis,
        graph_candidates: list[EntityLinkCandidate],
    ) -> ChannelResults:
        """Run the active channels in parallel and collect what each returned."""
        memory_types = list(options.memory_types) or None
        lexical_plan = build_lexical_query_plan(query.text)
        limit = query.window
        tasks: list[asyncio.Future] = [
            asyncio.ensure_future(self._vector_search(query, memory_types, scope, limit)),
            asyncio.ensure_future(self._bm25_search(query.text, analysis, memory_types, scope, limit)),
            asyncio.ensure_future(
                self._metadata_searches(
                    lexical_plan,
                    requested_intent,
                    memory_types,
                    scope,
                    limit,
                    source_filter=query.source_filter,
                    time_range=query.time_range,
                )
            ),
        ]
        names = ["vector", "bm25_content", "bm25_metadata_tokens"]
        # Graph traversal: one bounded request per linked entity, so each
        # Memory's graph rank can be tied to the specificity of the entity that
        # actually contributed it.
        if graph_candidates:
            tasks.append(asyncio.ensure_future(
                asyncio.gather(
                    *[
                        self._graph_search(
                            [candidate.entity_id],
                            memory_types,
                            scope,
                            limit,
                            source_filter=query.source_filter,
                            time_range=query.time_range,
                        )
                        for candidate in graph_candidates
                    ],
                    return_exceptions=True,
                )
            ))
            names.append("graph")

        collected = ChannelResults(names=names, lexical_plan=lexical_plan)
        for name, result in zip(names, await asyncio.gather(*tasks, return_exceptions=True)):
            if isinstance(result, BaseException):
                logger.error("Channel %s failed: %s", name, result, exc_info=result)
            elif name == "vector":
                collected.vector_results = list(result)
            elif name == "bm25_content":
                collected.content_results = list(result)
            elif name == "bm25_metadata_tokens":
                hits, query_paths = result
                collected.metadata_hits = list(hits)
                collected.metadata_evidence.update(_best_metadata_evidence(collected.metadata_hits))
                for memory_id, paths in query_paths.items():
                    evidence = collected.metadata_evidence.get(memory_id)
                    if evidence is not None:
                        evidence["query_paths"] = list(paths)
            else:
                collected.graph_contributions = self._graph_contributions(graph_candidates, list(result))
        return collected

    # ==================================================================
    # Channel implementations
    # ==================================================================

    async def _vector_search(
        self,
        query: RetrievalQuery,
        memory_types: list[str] | None,
        scope: MemoryScope,
        limit: int,
    ) -> list[tuple[str, float]]:
        """Query the vector channel with the query's embedding.

        Source filtering is authoritative on the fused candidate set because a
        memory can have many source rows and vector stores cannot express that
        provenance predicate.
        """
        embedding = await query.embedding()
        if embedding is None:
            return []
        return await self._vector.query(embedding, scope, memory_types, limit)

    async def _bm25_search(
        self,
        query: str,
        analysis: QueryAnalysis,
        memory_types: list[str] | None,
        scope: MemoryScope,
        limit: int,
    ) -> list[tuple[str, float]]:
        """Query the keyword channel with optional alias expansion.

        Source filtering is applied once on the fused set (Step 8), not per
        channel.
        """
        sanitized_query = sanitize_fts_query(query)
        if not sanitized_query:
            return []
        alias_clause = await self._build_alias_clause(analysis.detected_entity_ids, query)
        # When aliases contribute new terms, broaden recall by ORing them
        # against the user's phrase list. The user side is wrapped in parens
        # so its implicit AND binds tighter than the top-level OR; without
        # the parens FTS5 would attach OR only to the last user phrase.
        fts_query = sanitized_query if not alias_clause else f"({sanitized_query}) OR {alias_clause}"
        return await self._keyword.search(fts_query, scope, memory_types, limit)

    async def _bm25_metadata_search(
        self,
        query_plan: MetadataLexicalQueryPlan,
        memory_types: list[str] | None,
        scope: MemoryScope,
        limit: int,
        *,
        source_filter: MemorySourceFilter | None,
        time_range: MemoryTimeRange | None,
    ) -> list[KeywordCandidate]:
        """Query the source-metadata keyword channel."""
        if not query_plan.ordinary_terms and not query_plan.exact_anchors:
            return []
        return await self._keyword.search_metadata(
            query_plan,
            scope,
            memory_types,
            limit,
            source_filter=source_filter,
            time_range=time_range,
            include_subchannel_hits=True,
        )

    async def _metadata_searches(
        self,
        lexical_plan: LexicalQueryPlan,
        requested_intent: RankedRetrievalIntent | None,
        memory_types: list[str] | None,
        scope: MemoryScope,
        limit: int,
        *,
        source_filter: MemorySourceFilter | None,
        time_range: MemoryTimeRange | None,
    ) -> tuple[list[KeywordCandidate], dict[str, tuple[str, ...]]]:
        """Run the full metadata query plus one explicitly quoted identity."""

        query = lexical_plan.raw_query
        queries = [("full_query", lexical_plan.metadata)]
        quoted_identity = _quoted_identity_query(query) if requested_intent == "known_item" else None
        if quoted_identity is not None and quoted_identity != query.strip():
            queries.append(("quoted_identity", build_lexical_query_plan(quoted_identity).metadata))

        result_sets = await asyncio.gather(
            *(
                self._bm25_metadata_search(
                    metadata_plan,
                    memory_types,
                    scope,
                    limit,
                    source_filter=source_filter,
                    time_range=time_range,
                )
                for _, metadata_plan in queries
            )
        )
        best_hits: dict[tuple[str, str], KeywordCandidate] = {}
        best_hit_paths: dict[tuple[str, str], list[str]] = {}
        for (query_path, _), hits in zip(queries, result_sets):
            for hit in hits:
                key = (hit.memory_id, hit.channel)
                previous = best_hits.get(key)
                if previous is None or hit.score > previous.score:
                    best_hits[key] = hit
                    best_hit_paths[key] = [query_path]
                elif hit.score == previous.score:
                    paths = best_hit_paths[key]
                    if query_path not in paths:
                        paths.append(query_path)
        query_paths: dict[str, list[str]] = {}
        for (memory_id, channel), paths in best_hit_paths.items():
            if (memory_id, channel) not in best_hits:
                continue
            combined = query_paths.setdefault(memory_id, [])
            for query_path in paths:
                if query_path not in combined:
                    combined.append(query_path)
        return list(best_hits.values()), {
            memory_id: tuple(paths)
            for memory_id, paths in query_paths.items()
        }

    async def _graph_search(
        self,
        entity_ids: list[int],
        memory_types: list[str] | None,
        scope: MemoryScope,
        limit: int,
        *,
        source_filter: MemorySourceFilter | None = None,
        time_range: MemoryTimeRange | None = None,
    ) -> list[tuple[str, float]]:
        """Entity-graph traversal via the relational channel."""
        return await self._relational.graph_search(
            entity_ids,
            scope,
            memory_types,
            limit,
            source_filter=source_filter,
            time_range=time_range,
        )

    # ==================================================================
    # Fusion
    # ==================================================================

    @staticmethod
    def _graph_contributions(
        graph_candidates: list[EntityLinkCandidate],
        per_entity_results: list[Any],
    ) -> dict[str, GraphContribution]:
        contributions: dict[str, GraphContribution] = {}
        for candidate, result in zip(graph_candidates, per_entity_results):
            if isinstance(result, BaseException):
                logger.error("Graph channel failed for entity %s: %s", candidate.entity_id, result, exc_info=result)
                continue
            multiplier = max(0.0, min(1.0, float(candidate.specificity or 0.0)))
            sorted_results = sorted(list(result), key=lambda item: item[1], reverse=True)
            for rank_0, (memory_id, _score) in enumerate(sorted_results):
                rank = rank_0 + 1
                existing = contributions.get(memory_id)
                if existing is None or (
                    multiplier,
                    -rank,
                    -candidate.entity_id,
                ) > (
                    existing.multiplier,
                    -existing.rank,
                    -existing.entity_id,
                ):
                    contributions[memory_id] = GraphContribution(
                        memory_id=memory_id,
                        rank=rank,
                        multiplier=multiplier,
                        entity_id=candidate.entity_id,
                    )
        return contributions

    @staticmethod
    def _attach_retrieval_evidence(
        candidates: list[RankedCandidate],
        metadata_evidence: dict[str, dict[str, Any]],
    ) -> None:
        for candidate in candidates:
            evidence = metadata_evidence.get(candidate.memory_id)
            if evidence:
                candidate.retrieval_evidence = {
                    **(candidate.retrieval_evidence or {}),
                    "metadata_lexical": evidence,
                }

    async def _filter_candidates_by_status(
        self,
        candidates: list[RankedCandidate],
        scope: MemoryScope,
    ) -> list[RankedCandidate]:
        """Apply the source-of-truth visibility re-check after channel fusion."""
        if not candidates:
            return []
        visible = await self._relational.filter_visible_ids(
            [c.memory_id for c in candidates], scope
        )
        return [c for c in candidates if c.memory_id in visible]

    # ==================================================================
    # Ranking
    # ==================================================================

    async def _apply_ranking(
        self,
        candidates: list[RankedCandidate],
        *,
        scope: AccessScope,
    ) -> list[RankedCandidate]:
        """Apply recency-weighted final ranking with the cross-project penalty.

        ``final_score = max(0, w_rrf * rrf_normalized + w_recency * recency - penalty)``

        ``W_RRF_DEFAULT`` and ``W_RECENCY_DEFAULT`` are constant regardless of
        whether an explicit date filter was used; date filters only narrow the
        candidate set.
        """
        if not candidates:
            return candidates

        # Single relational read fetches both ranking inputs (updated_at and
        # project_key) so the per-channel ranker never needs a second roundtrip.
        id_to_meta = await self._relational.fetch_ranking_metadata(
            [c.memory_id for c in candidates]
        )

        # Normalize RRF scores to [0, 1]
        max_rrf = max(c.rrf_score for c in candidates) if candidates else 1.0
        if max_rrf == 0:
            max_rrf = 1.0

        half_life = float(self._config.recency_half_life_days)
        w_rrf = W_RRF_DEFAULT
        w_rec = W_RECENCY_DEFAULT

        for c in candidates:
            meta = id_to_meta.get(c.memory_id, {})
            c.updated_at = meta.get("updated_at")
            c.project_key = meta.get("project_key")
            c.repo_identifier = meta.get("repo_identifier")
            rrf_norm = c.rrf_score / max_rrf
            age = _age_days(c.updated_at)
            recency = _recency_score(age, half_life)
            penalty = _affinity_penalty(c.project_key, scope)
            repo_boost = (
                REPO_AFFINITY_BOOST
                if scope.active_repo_identifier
                and c.repo_identifier == scope.active_repo_identifier
                else 0.0
            )
            c.final_score = max(
                0.0,
                w_rrf * rrf_norm + w_rec * recency - penalty + repo_boost,
            )

        candidates.sort(key=lambda c: c.final_score, reverse=True)
        return candidates

    # ==================================================================
    # Result enrichment
    # ==================================================================

    async def _enrich_results(
        self,
        memory_ids: list[str],
        ranked: list[RankedCandidate],
        *,
        scope: AccessScope,
        relation_graph: RelationGraph | None = None,
    ) -> list[SearchResult]:
        """Fetch full Memory objects for each result and attach its relations."""
        if not memory_ids:
            return []

        # Build a lookup of candidate scores
        score_map = {c.memory_id: c for c in ranked}
        if relation_graph is None:
            relation_graph = await load_relation_graph(self._relational, memory_ids, scope)
        relations_by_memory = await relation_contexts(
            self._relational,
            relation_graph,
            memory_ids,
            scope,
        )

        results: list[SearchResult] = []
        for mid in memory_ids:
            candidate = score_map.get(mid)
            if candidate is None:
                continue

            # Fetch memory
            try:
                memory = await self._relational.get_memory(mid)
            except Exception:
                logger.exception("Failed to fetch memory %s", mid)
                continue
            if memory is None:
                continue

            try:
                mem_sources = await self._relational.get_memory_sources(mid)
                has_source = bool(mem_sources)
            except Exception:
                logger.exception("Failed to fetch sources for memory %s", mid)
                has_source = False

            relations = relations_by_memory.get(mid, ())

            results.append(
                SearchResult(
                    memory_id=memory.id,
                    memory_type=memory.memory_type,
                    summary=memory.content,
                    relevance_score=round(candidate.final_score, 4),
                    corroborated_by=memory.corroboration_count,
                    last_observed_at=(memory.updated_at.isoformat() if memory.updated_at else None),
                    freshness=_compute_freshness(memory, has_source, relations),
                    relation_notice=relation_notice(relations),
                    relations=relations,
                    status=memory.status,
                    repo_identifier=candidate.repo_identifier or memory.repo_identifier,
                    retrieval_evidence=candidate.retrieval_evidence,
                )
            )

        return results

    # ==================================================================
    # Query expansion
    # ==================================================================

    async def _build_alias_clause(
        self,
        entity_ids: list[int],
        user_query: str,
    ) -> str:
        """Build an FTS5-valid alias OR group for the detected entities.

        Returns a string of the form
        ``("alias1" OR "alias2" OR "canonical")`` ready to be appended next
        to a separately-sanitized user query, or ``""`` when no aliases
        contribute new terms. Aliases that already appear in ``user_query``
        (case-insensitive substring) are skipped, since they would only
        restate what the user typed.

        The returned fragment is already FTS5-valid: parens, the ``OR``
        operator, and double-quoted phrases are intentional and load-bearing.
        It MUST NOT be passed through :func:`sanitize_fts_query`, which is
        structure-blind and would demote ``OR`` to a literal token and strip
        the grouping parens.
        """
        if not entity_ids:
            return ""

        alias_terms: list[str] = []
        for eid in entity_ids:
            try:
                aliases = await self._relational.get_aliases_for_entity(eid)
                for a in aliases:
                    norm = a.alias_normalized.strip()
                    if norm and norm.lower() not in user_query.lower():
                        alias_terms.append(norm)
            except Exception:
                logger.exception("Failed to fetch aliases for entity %d", eid)

        if not alias_terms:
            return ""

        # De-duplicate while preserving order
        seen: set[str] = set()
        unique: list[str] = []
        for t in alias_terms:
            low = t.lower()
            if low not in seen:
                seen.add(low)
                unique.append(t)

        or_clause = " OR ".join(f'"{t}"' for t in unique)
        return f"({or_clause})"


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _metadata_keyword_evidence(hit: KeywordCandidate) -> dict[str, Any]:
    return {
        "channel": hit.channel,
        "matched_fields": list(hit.matched_fields),
        "matched_text": list(hit.matched_text),
        "matched_terms": list(hit.matched_terms),
        "term_coverage": hit.term_coverage,
        "term_weights": dict(hit.term_weights),
        "source_refs": [
            {
                "source_id": ref.source_id,
                "doc_id": ref.doc_id,
                "source_type": ref.source_type,
            }
            for ref in hit.source_refs
        ],
    }


def _best_metadata_evidence(hits: list[KeywordCandidate]) -> dict[str, dict[str, Any]]:
    priority = {
        "bm25_metadata_tokens": 3,
        "metadata_alias": 2,
        "metadata_trigram": 1,
    }
    best: dict[str, KeywordCandidate] = {}
    for hit in hits:
        previous = best.get(hit.memory_id)
        if previous is None or (
            priority.get(hit.channel, 0),
            hit.score,
        ) > (
            priority.get(previous.channel, 0),
            previous.score,
        ):
            best[hit.memory_id] = hit
    return {
        memory_id: _metadata_keyword_evidence(hit)
        for memory_id, hit in best.items()
    }


def _validate_recent_listing(time_range: MemoryTimeRange, page_size: int) -> dict[str, str]:
    """The listing's resolved UTC window, once its window and page size are valid."""
    after, before = time_range.after, time_range.before
    if after is None or before is None:
        raise ValueError("recent-memory listing requires start_at and end_at")
    if after >= before:
        raise ValueError("recent-memory listing requires start_at before end_at")
    if page_size < 1 or page_size > 50:
        raise ValueError("page_size must be from 1 to 50")
    return {
        "start_at": after.astimezone(timezone.utc).isoformat(),
        "end_at": before.astimezone(timezone.utc).isoformat(),
    }


def _recent_listing_response(
    page: RecentMemoryPage,
    results: list[dict[str, Any]],
    *,
    time_field: MemoryTimeRangeType,
    resolved_window: dict[str, str],
    page_size: int,
    listing_watermark: datetime,
    fingerprint: str,
) -> dict[str, Any]:
    """The listing response of one page, with the keyset cursor of the next."""
    next_cursor = None
    if page.has_more and page.items:
        next_cursor = encode_recent_listing_cursor(
            fingerprint=fingerprint,
            listing_watermark=listing_watermark,
            after=page.items[-1],
        )
    return {
        "results": results,
        "result_kind": "current_memories",
        "is_changelog": False,
        "time_field": time_field,
        "resolved_window": resolved_window,
        "listing_watermark": listing_watermark.isoformat(),
        "cursor_kind": "keyset",
        "consistency": "request_bound_watermark_not_mvcc_snapshot",
        "total_candidates": page.total_count,
        "candidate_count_kind": "exact",
        "count_scope": "current_page_read",
        "limit": page_size,
        "has_more": page.has_more,
        "next_cursor": next_cursor,
    }


def _compute_freshness(
    memory: Memory,
    has_source: bool,
    relations: Sequence[MemoryRelationContext],
) -> str:
    """Determine the freshness label for a memory.

    - ``outdated``  : a newer Memory the caller sees updates this one; its
                      ``relation_notice`` names that Memory.
    - ``unverified``: the Memory has no source.
    - ``stale``     : the Memory was superseded or retired, or its validity ended.
    - ``current``   : none of the above.
    """
    if is_outdated(relations):
        return "outdated"

    if not has_source:
        return "unverified"

    if memory.status in ("superseded", "retired", "decayed"):
        return "stale"

    if memory.valid_until:
        if datetime.now(timezone.utc).date() > memory.valid_until:
            return "stale"

    return "current"
