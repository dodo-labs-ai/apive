"""How the Memory ranking reads a query: as the name of one item, or as an open question."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from apive.retrieval.query_plan import IdentifierKind, QueryIdentity

RankedRetrievalIntent = Literal["general_hybrid", "known_item"]
IntentSource = Literal["deterministic", "default"]

_FUSION_WEIGHTS: dict[RankedRetrievalIntent, dict[str, float]] = {
    "general_hybrid": {
        "vector": 0.45,
        "bm25_content": 0.30,
        "metadata_lexical": 0.15,
        "graph": 0.10,
    },
    "known_item": {
        "vector": 0.15,
        "bm25_content": 0.25,
        "metadata_lexical": 0.50,
        "graph": 0.10,
    },
}


# Identifier kinds that name one item wherever they appear in a query.  A
# camel-case word, a quoted phrase, or a slash or dotted term may equally be a
# product name, prose or a phrase inside a question ("LangChain", "and/or",
# "Node.js"), so those name an item only when the query is nothing else.
_SELF_IDENTIFYING_KINDS: frozenset[IdentifierKind] = frozenset(
    {"url", "uuid", "path", "external_id", "dotted_name", "snake_case"}
)


@dataclass(frozen=True)
class RetrievalIntentResolution:
    """The intent a query was ranked with, and whether the query's form chose it."""

    resolved_intent: RankedRetrievalIntent
    intent_source: IntentSource

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def names_one_item(identity: QueryIdentity) -> bool:
    """Whether the query's identifier syntax alone names one item.

    True for a self-identifying identifier anywhere in the query, or for a
    query made only of identifiers.
    """

    if identity.kinds & _SELF_IDENTIFYING_KINDS:
        return True
    return bool(identity.identifiers) and not identity.has_free_text


def resolve_retrieval_intent(
    *,
    identity: QueryIdentity,
    has_strong_metadata_identity: bool,
) -> RetrievalIntentResolution:
    """Resolve intent without language detection, translation, or an LLM call.

    The intent is ``known_item`` when the query's identifiers name one item or
    a metadata field equals the whole query, and ``general_hybrid`` otherwise.
    """

    if names_one_item(identity) or has_strong_metadata_identity:
        return RetrievalIntentResolution(resolved_intent="known_item", intent_source="deterministic")
    return RetrievalIntentResolution(resolved_intent="general_hybrid", intent_source="default")


def fusion_weights(intent: RankedRetrievalIntent) -> dict[str, float]:
    """Return the fixed weighted-RRF policy for one resolved intent."""

    return dict(_FUSION_WEIGHTS[intent])


__all__ = [
    "RankedRetrievalIntent",
    "RetrievalIntentResolution",
    "fusion_weights",
    "names_one_item",
    "resolve_retrieval_intent",
]
