"""What a term is in passage keyword search, for every store.

Passage keyword search ranks passages by BM25 over terms. A term is a token of
SQLite FTS5's ``porter unicode61`` tokenizer: text is folded to lower case,
split at every character that is not a letter, a digit, a private-use
character or a combining mark, diacritics are dropped, and each word is
reduced to its Porter stem. Porter stems bytes, so a stem can end inside a
multi-byte character; such a stem reads with a replacement character, the same
way wherever it is read.

The functions here ask that tokenizer itself, through an in-memory FTS5 table,
so a store that indexes passages with FTS5 and a store that keeps its own term
postings agree on every term by construction.

- ``passage_term_counts`` gives the terms a passage is indexed under, with how
  often each occurs across its title, heading path and body.
- ``query_terms`` gives a query's distinct terms, for a store that matches
  terms itself.
- ``query_words`` gives one word per distinct query term, unstemmed, for an
  index such as FTS5 that stems what it matches.

A query term counts once however many query words share its stem.
"""

from __future__ import annotations

import sqlite3
import threading
from collections import Counter
from collections.abc import Iterable

__all__ = ["PASSAGE_TOKENIZER", "passage_term_counts", "query_terms", "query_words"]

PASSAGE_TOKENIZER = "porter unicode61"
"""The FTS5 tokenizer whose tokens are passage terms."""

_WORD_TOKENIZER = "unicode61"
"""The same tokenizer without stemming: its tokens are the words the terms are stemmed from."""

_TERMS = "terms"
_WORDS = "words"
_local = threading.local()


def passage_term_counts(fields: Iterable[str]) -> dict[str, int]:
    """The terms of a passage's indexed fields, each with its number of occurrences.

    The fields are the Unit title, the heading path and the body; a passage's
    length is the sum of the counts.
    """

    counts: Counter[str] = Counter()
    for text in fields:
        counts.update(_tokens(_TERMS, text))
    return dict(counts)


def query_terms(query: str) -> list[str]:
    """The distinct terms of ``query``, in the order they first occur."""

    return list(dict.fromkeys(_tokens(_TERMS, query)))


def query_words(query: str) -> list[str]:
    """One word of ``query`` for each distinct term, unstemmed, in the order the terms first occur."""

    words = _tokens(_WORDS, query)
    terms = _tokens(_TERMS, query)
    first_word: dict[str, str] = {}
    for word, term in zip(words, terms, strict=True):
        first_word.setdefault(term, word)
    return list(first_word.values())


def _tokens(kind: str, text: str) -> list[str]:
    if not text:
        return []
    connection = _connection()
    connection.execute(f"DELETE FROM {kind}")
    # A lone surrogate cannot be stored as UTF-8; it reads as a replacement character.
    connection.execute(f"INSERT INTO {kind} (text) VALUES (?)", (text.encode("utf-8", "replace").decode("utf-8"),))
    return [
        bytes(row[0]).decode("utf-8", "replace")
        for row in connection.execute(f"SELECT CAST(term AS BLOB) FROM {kind}_tokens ORDER BY offset")
    ]


def _connection() -> sqlite3.Connection:
    """This thread's in-memory database holding one FTS5 table per tokenizer and its token view."""

    connection: sqlite3.Connection | None = getattr(_local, "connection", None)
    if connection is None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        for kind, tokenizer in ((_TERMS, PASSAGE_TOKENIZER), (_WORDS, _WORD_TOKENIZER)):
            connection.execute(f"CREATE VIRTUAL TABLE {kind} USING fts5(text, tokenize='{tokenizer}')")
            connection.execute(f"CREATE VIRTUAL TABLE {kind}_tokens USING fts5vocab({kind}, instance)")
        _local.connection = connection
    return connection
