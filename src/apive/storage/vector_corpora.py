"""The corpora a vector index can hold one collection for (OSS ADR 0061, 0062).

One index, built with one Embedding Profile, holds a collection of Source
Passage vectors and, where the edition registers a Memory corpus, a collection
of Memory vectors, since one query embedding serves both.
"""

MEMORY_CORPUS = "memory"
PASSAGE_CORPUS = "passage"

_COLLECTION_PREFIXES = {MEMORY_CORPUS: "memories-", PASSAGE_CORPUS: "passages-"}
# Collection names are limited in length; this much of a fingerprint is unique.
_FINGERPRINT_NAME_LENGTH = 32


# The collections of an adopted index: the Memory vectors stored before any
# index was recorded stay where they are, and its passage collection is named
# to match. Neither name is one a new index takes, so a rebuild for the
# adopted index's own model builds beside it.
_ADOPTED_COLLECTION_NAMES = {MEMORY_CORPUS: "memories", PASSAGE_CORPUS: "passages"}


def adopted_collection_name(corpus: str) -> str:
    """The name of the ``corpus`` collection of an adopted index."""
    return _ADOPTED_COLLECTION_NAMES[corpus]


def collection_name_for(corpus: str, fingerprint: str, *, adopted: bool = False) -> str:
    """The name of the ``corpus`` collection of an index built with ``fingerprint``, or of an adopted index."""
    if adopted:
        return adopted_collection_name(corpus)
    return f"{_COLLECTION_PREFIXES[corpus]}{fingerprint[:_FINGERPRINT_NAME_LENGTH]}"
