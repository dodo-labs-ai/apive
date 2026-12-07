"""Shared fixtures, factory protocol, and builders for the contract suite.

Every concrete adapter family points the suite at one factory that hands
back a freshly bound ``ContractAdapters`` bundle plus a teardown coroutine.
The suite itself never imports a concrete adapter; the only adapter-specific
code lives in the factory the consumer registers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable

from apive.models import DocumentRecord
from apive.storage.adapters.protocols import (
    RelationalStore,
    VectorStore,
)


@dataclass(frozen=True)
class ContractAdapters:
    """The adapter handles a contract suite reads against."""

    relational: RelationalStore
    vector: VectorStore
    # Errors the relational adapter's own driver raised for a condition that
    # passes, such as a lock or busy timeout, a deadlock rollback or a lost
    # connection. The adapter must classify each one as transient.
    transient_errors: tuple[BaseException, ...] = ()


@dataclass(frozen=True)
class FactoryResult:
    """A bundle a factory hands the suite, plus the teardown that releases
    every resource it took (db handles, temp dirs, in-memory collections).
    Awaiting the teardown must leave behind no state the next test could
    observe.
    """

    adapters: ContractAdapters
    teardown: Callable[[], Awaitable[None]]


AdaptersFactory = Callable[[], Awaitable[FactoryResult]]


# ---------------------------------------------------------------------------
# Builders: every test in the suite uses these so adapters never see unrelated
# field drift across helpers.
# ---------------------------------------------------------------------------


def make_document(
    doc_id: str,
    *,
    source: str = "src-contract",
    title: str | None = None,
    labels: list[str] | None = None,
) -> DocumentRecord:
    now = datetime.now(timezone.utc)
    return DocumentRecord(
        doc_id=doc_id,
        source=source,
        source_url=f"https://example.test/{doc_id}",
        title=title or f"Document {doc_id}",
        space_or_project="CONTRACT",
        author="contract",
        last_modified=now,
        labels=labels or [],
        version="1",
        content_hash=f"hash-{doc_id}",
        token_count=1,
        last_synced=now,
    )


# A small dummy embedding the contract suite uses for vector upserts. The
# vector contract never asserts on ranking quality, only on round-trip, so a
# fixed-length vector is enough.
DEFAULT_EMBEDDING: tuple[float, ...] = (0.1, 0.2, 0.3)


__all__ = [
    "AdaptersFactory",
    "ContractAdapters",
    "DEFAULT_EMBEDDING",
    "FactoryResult",
    "make_document",
]
