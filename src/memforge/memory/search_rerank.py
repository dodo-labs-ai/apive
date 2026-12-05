"""The config-gated LLM rerank of the top of a Memory ranking."""

from __future__ import annotations

import logging
from typing import Any

from memforge.config import RetrievalConfig
from memforge.llm.batch_runner import ItemFailure, LlmBatchRunner, LlmRequest
from memforge.llm.structured import RerankResponse
from memforge.memory.search_types import RankedCandidate
from memforge.storage.adapters.protocols import RelationalStore

logger = logging.getLogger(__name__)

__all__ = ["MemoryReranker"]


class MemoryReranker:
    """Reorders the top ranked Memories by an LLM's judgement of their relevance.

    The LLM sees each (query, Memory) pair with its metadata evidence, so the
    order reflects relevance rather than how many channels found a Memory.
    It runs only when ``retrieval.enable_reranking`` is on, reranks the first
    ``retrieval.rerank_candidates`` candidates with ``retrieval.rerank_model``,
    and keeps the fused order whenever it cannot produce a ranking.
    """

    def __init__(
        self,
        relational: RelationalStore,
        config: RetrievalConfig,
        client: Any | None,
    ) -> None:
        self._relational = relational
        self._config = config
        self._client = client

    async def rerank(
        self,
        query: str,
        candidates: list[RankedCandidate],
    ) -> list[RankedCandidate]:
        """``candidates`` with the reranked top first and the rest unchanged after it."""
        if not self._config.enable_reranking:
            return candidates

        rerank_n = min(len(candidates), self._config.rerank_candidates)
        to_rerank = candidates[:rerank_n]
        remainder = candidates[rerank_n:]
        prompt, idx_to_id = await self._prompt(query, to_rerank)
        if prompt is None or self._client is None:
            return candidates
        try:
            # The ranking is one indivisible request; any failure keeps the fused order.
            response = await LlmBatchRunner(self._client, model=self._config.rerank_model).run_one(
                LlmRequest(prompt, RerankResponse),
                call=self._client.rerank_memories,
            )
            if isinstance(response, ItemFailure):
                logger.warning(
                    "LLM reranking failed (%s), falling back to RRF ranking", response.error_code,
                    exc_info=response.error,
                )
                return candidates
            return _reordered(response.ranking, idx_to_id, to_rerank) + remainder
        except Exception:
            logger.warning("LLM reranking failed, falling back to RRF ranking", exc_info=True)
            return candidates

    async def _prompt(
        self,
        query: str,
        to_rerank: list[RankedCandidate],
    ) -> tuple[str | None, dict[int, str]]:
        """The rerank prompt over the candidates whose content loads, and its numbering."""
        id_to_content: dict[str, str] = {}
        for c in to_rerank:
            try:
                mem = await self._relational.get_memory(c.memory_id)
                if mem:
                    id_to_content[c.memory_id] = mem.content
            except Exception:
                pass

        numbered = []
        idx_to_id: dict[int, str] = {}
        for i, c in enumerate(to_rerank):
            content = id_to_content.get(c.memory_id, "")
            if content:
                numbered.append(_rerank_memory_card(i, content, c.retrieval_evidence))
                idx_to_id[i] = c.memory_id

        if not numbered:
            return None, idx_to_id
        prompt = (
            f"Rank these memories by relevance to the query. "
            f"Return ONLY a JSON object with a ranking array of memory numbers in order, most relevant first.\n\n"
            f"Query: {query}\n\n"
            f"Memories:\n" + "\n".join(numbered) + "\n\n"
            'Return format: {"ranking": [3, 0, 7, 1]}'
        )
        return prompt, idx_to_id


def _reordered(
    ranking: list[Any],
    idx_to_id: dict[int, str],
    to_rerank: list[RankedCandidate],
) -> list[RankedCandidate]:
    """``to_rerank`` in the LLM's order, then the candidates it did not rank."""
    id_to_candidate = {c.memory_id: c for c in to_rerank}
    reranked: list[RankedCandidate] = []
    seen: set[str] = set()

    for idx in ranking:
        if isinstance(idx, int) and idx in idx_to_id:
            mid = idx_to_id[idx]
            if mid in id_to_candidate and mid not in seen:
                c = id_to_candidate[mid]
                c.final_score = 1.0 - (len(reranked) * 0.01)  # preserve order
                reranked.append(c)
                seen.add(mid)

    for c in to_rerank:
        if c.memory_id not in seen:
            reranked.append(c)
    return reranked


def _rerank_memory_card(
    index: int,
    content: str,
    retrieval_evidence: dict[str, Any] | None,
) -> str:
    card = f"{index}. Memory: {content}"
    metadata_evidence = (retrieval_evidence or {}).get("metadata_lexical")
    if not metadata_evidence:
        return card
    evidence_lines = []
    matched_texts = metadata_evidence.get("matched_text") or []
    if matched_texts:
        evidence_lines.append("metadata: " + " || ".join(str(text) for text in matched_texts[:3]))
    source_refs = metadata_evidence.get("source_refs") or []
    if source_refs:
        refs = [
            f"{ref.get('source_type')}:{ref.get('doc_id')}"
            for ref in source_refs[:3]
            if isinstance(ref, dict)
        ]
        if refs:
            evidence_lines.append("source_refs: " + ", ".join(refs))
    if evidence_lines:
        return card + "\n   Retrieval evidence: " + " ; ".join(evidence_lines)
    return card
