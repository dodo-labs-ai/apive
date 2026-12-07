"""The default-deny access predicate the core's retrieval channels share.

A row is visible iff it is on the workspace branch (visibility='workspace',
which covers every workspace-visible row in the bound datastore) OR, only when
scope.include_private is set, the caller's own private branch
(visibility='private' AND owner_user_id = caller). A Source Passage is
readable only from a Source the caller may read (``visible_passage_sql``).

`scope_mode` decides whether project_key narrows the workspace branch. In
``project-first`` (the default) and ``workspace`` modes the workspace branch
keeps every project_key untouched and the ranker handles affinity weighting.
In ``project`` mode the workspace branch narrows upstream to the active project
plus SHARED: UNSORTED and other projects are pruned at the predicate, never
returned.

The branches are public, so a module's own predicate over its rows (such as
Memory's, which adds lifecycle statuses and Source support) builds on them.
"""

from __future__ import annotations

from typing import Any, Mapping

from apive.models import (
    SHARED_PROJECT_KEY,
    Visibility,
)
from apive.storage.adapters.context import AccessScope

__all__ = [
    "private_chroma_branch",
    "project_mode_keys",
    "readable_source_sql",
    "visibility_chroma_where",
    "visibility_sql",
    "visible_passage_chroma_where",
    "visible_passage_sql",
]


def project_mode_keys(scope: AccessScope) -> tuple[str, ...]:
    """Return the project keys that satisfy the workspace branch in
    ``project`` mode. Only the active project plus SHARED qualify;
    UNSORTED and every other project are pruned.
    """
    keys: set[str] = {SHARED_PROJECT_KEY}
    if scope.active_project:
        keys.add(scope.active_project)
    return tuple(sorted(keys))


def visible_passage_sql(scope: AccessScope, alias: str) -> tuple[str, list[Any]]:
    """Return (sql_fragment, params) admitting a Source Passage row the caller may read.

    A passage has the access of its Source: the workspace and private branches
    of a Memory read, project narrowing included, and a Source the caller may
    read. Passages have no lifecycle status.
    """
    visibility, params = visibility_sql(scope, alias)
    readable_source, readable_source_params = readable_source_sql(scope, "passage_source")
    return (
        f"""({visibility} AND EXISTS (
            SELECT 1
            FROM sources passage_source
            WHERE passage_source.id = {alias}.source_id
              AND {readable_source}
        ))""",
        [*params, *readable_source_params],
    )


def visibility_sql(scope: AccessScope, alias: str) -> tuple[str, list[Any]]:
    """The workspace branch, narrowed in ``project`` mode, OR the caller's private branch when allowed."""
    params: list[Any] = []
    if scope.scope_mode == "project":
        # Hard narrowing in project mode: the workspace branch admits a
        # candidate only when its project_key is the active project or
        # SHARED. Other rows (UNSORTED, RISK, dangling keys) are pruned
        # at the predicate.
        narrow_keys = list(project_mode_keys(scope))
        project_placeholders = ",".join("?" for _ in narrow_keys)
        workspace_branch = (
            f"({alias}.visibility = ? AND "
            f"{alias}.project_key IN ({project_placeholders}))"
        )
        params.append(Visibility.WORKSPACE.value)
        params.extend(narrow_keys)
    else:
        # Project-first and workspace modes weight cross-project hits via
        # the ranker. The predicate keeps every workspace row visible
        # regardless of project_key, so adding a real `projects` row for
        # a project never silently drops candidates from results.
        workspace_branch = f"({alias}.visibility = ?)"
        params.append(Visibility.WORKSPACE.value)

    branches = [workspace_branch]

    if scope.include_private:
        branches.append(
            f"({alias}.visibility = ? AND {alias}.owner_user_id = ?)"
        )
        params.append(Visibility.PRIVATE.value)
        params.append(scope.user_id)

    return "(" + " OR ".join(branches) + ")", params


def readable_source_sql(scope: AccessScope, alias: str) -> tuple[str, list[Any]]:
    """Return (sql_fragment, params) that admits a configured Source row the caller may read.

    The caller must not have unsubscribed from it, and it must be workspace
    readable or the caller's own; a Source changing access is readable only by
    its owner, and an orphaned private Source by nobody.
    """
    return (
        f"""(
            NOT EXISTS (
                SELECT 1
                FROM source_subscriptions {alias}_subscription
                WHERE {alias}_subscription.source_id = {alias}.id
                  AND {alias}_subscription.user_id = ?
                  AND {alias}_subscription.enabled = 0
            )
            AND {alias}.access_state <> 'orphaned_private'
            AND (
                (
                    {alias}.access_state = 'active'
                    AND ({alias}.access_policy = 'workspace' OR {alias}.owner_user_id = ?)
                )
                OR ({alias}.access_state = 'changing' AND {alias}.owner_user_id = ?)
            )
        )""",
        [scope.user_id, scope.user_id, scope.user_id],
    )


def visible_passage_chroma_where(scope: AccessScope) -> Mapping[str, Any]:
    """Return a Chroma where dict for passage vectors: visibility, narrowed to the projects of ``project`` mode.

    Source readability lives only in relational storage, so the vector
    channel re-checks every candidate it returns with ``visible_passage_sql``.
    """
    if scope.scope_mode != "project":
        return visibility_chroma_where(scope)
    workspace: Mapping[str, Any] = {
        "$and": [
            {"visibility": Visibility.WORKSPACE.value},
            {"project_key": {"$in": list(project_mode_keys(scope))}},
        ]
    }
    if not scope.include_private:
        return workspace
    return {"$or": [workspace, private_chroma_branch(scope)]}


def visibility_chroma_where(scope: AccessScope) -> Mapping[str, Any]:
    workspace_branch: Mapping[str, Any] = {"visibility": Visibility.WORKSPACE.value}
    if not scope.include_private:
        return workspace_branch
    return {"$or": [workspace_branch, private_chroma_branch(scope)]}


def private_chroma_branch(scope: AccessScope) -> Mapping[str, Any]:
    """The caller's own private rows."""
    return {"$and": [{"visibility": Visibility.PRIVATE.value}, {"owner_user_id": scope.user_id}]}
