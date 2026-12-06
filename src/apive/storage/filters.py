"""Structured search filters shared by API, retrieval, and storage adapters."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal


SearchTimeRangeType = Literal["source_updated_at", "memory_updated_at"]


@dataclass(frozen=True)
class SourceFilter:
    """Exact Source facets for search: the Sources and repositories a result comes from.

    A passage has no repository, so a repository facet admits no passage.

    Empty tuples mean "no narrowing" for that facet. Values are validated at
    the request boundary; storage implementations only apply exact matches.
    """

    source_ids: tuple[str, ...] = ()
    repo_identifiers: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return not (self.source_ids or self.repo_identifiers)


@dataclass(frozen=True)
class SearchTimeRange:
    """Exact date-window filter for search.

    ``after`` and ``before`` are internal UTC instants converted from the
    public date-only request shape. ``source_updated_at`` means the source item
    a result comes from was observed/updated in the requested window; a Memory
    without a provenance row does not match that mode. ``memory_updated_at``
    means the Memory row itself changed in the requested window; no passage
    matches that mode.
    """

    after: datetime | None = None
    before: datetime | None = None
    date_type: SearchTimeRangeType = "source_updated_at"

    def is_empty(self) -> bool:
        return self.after is None and self.before is None
