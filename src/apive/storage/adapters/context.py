"""The per-request caller context consumed by the storage adapters."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Literal

# The implicit caller for the single local datastore. In a hosted deployment
# the verified principal replaces this; locally there is exactly one user.
LOCAL_DEV_USER_ID = "dev"


ScopeMode = Literal["project", "project-first", "workspace"]
_VALID_SCOPE_MODES: frozenset[str] = frozenset(("project", "project-first", "workspace"))


@dataclass(frozen=True)
class AccessScope:
    """The filter a caller is allowed to see, built once per request.

    Two concerns ride together, kept explicit:
      - ACCESS    : user_id and include_private gate what the caller may see
                    within the bound datastore.
      - RELEVANCE : active_project and scope_mode shape ranking. ``scope_mode``
                    is a three-valued switch: ``project-first`` (default)
                    weights cross-project hits with a penalty but keeps them
                    visible; ``workspace`` weights everything equally; and
                    ``project`` is the only mode that gates upstream, pruning
                    every key that is not the active project or SHARED at the
                    predicate (UNSORTED and other projects are excluded, not
                    just down-weighted).

    The store is bound to one datastore at construction; this object is the
    per-request caller context (who is asking, in which project), not a
    storage-location identity. Which Memory statuses a read shows is not
    access: a Memory read takes a ``MemoryScope``.
    """

    user_id: str
    include_private: bool
    active_project: str | None
    scope_mode: ScopeMode
    active_repo_identifier: str | None = None

    def __post_init__(self) -> None:
        # The Literal type alias is a static hint; this guard catches any
        # non-HTTP caller that bypasses the request layer with a stray string.
        if self.scope_mode not in _VALID_SCOPE_MODES:
            raise ValueError(
                f"AccessScope.scope_mode must be one of {sorted(_VALID_SCOPE_MODES)}, "
                f"got {self.scope_mode!r}"
            )


@dataclass(frozen=True, kw_only=True)
class MemoryScope(AccessScope):
    """The scope of a Memory read: the caller's access, and the Memory statuses the read shows.

    Statuses are Memory lifecycle, not access (OSS ADR 0062): a Source
    Passage read takes the plain ``AccessScope``, and a Memory read names the
    statuses it shows.
    """

    allowed_statuses: tuple[str, ...]


ACTIVE_ONLY: tuple[str, ...] = ("active",)


def allowed_search_statuses(include_superseded: bool = False) -> tuple[str, ...]:
    """Memory statuses that ranked retrieval and listing show."""
    return ("active", "superseded") if include_superseded else ACTIVE_ONLY


def memory_scope(scope: AccessScope, allowed_statuses: tuple[str, ...]) -> MemoryScope:
    """The Memory read scope of ``scope`` that shows ``allowed_statuses``.

    The statuses replace any that ``scope`` already names.
    """
    access = {field.name: getattr(scope, field.name) for field in fields(AccessScope)}
    return MemoryScope(**access, allowed_statuses=tuple(allowed_statuses))


def local_owner_scope() -> AccessScope:
    """The scope of the edition's fixed principal, for a read that names no caller.

    The local owner sees workspace rows and its own private ones; other
    users' private rows stay hidden (OSS ADR 0054).
    """
    return AccessScope(
        user_id=LOCAL_DEV_USER_ID,
        include_private=True,
        active_project=None,
        scope_mode="project-first",
    )
