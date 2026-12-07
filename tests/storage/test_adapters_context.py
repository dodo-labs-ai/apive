"""AccessScope and MemoryScope: the per-request caller context."""

from __future__ import annotations

import dataclasses

import pytest

from apive.storage.adapters.context import AccessScope, LOCAL_DEV_USER_ID, MemoryScope, memory_scope


def test_local_dev_user_id_is_the_single_local_caller():
    assert LOCAL_DEV_USER_ID == "dev"


def test_access_scope_is_frozen():
    scope = AccessScope(
        user_id=LOCAL_DEV_USER_ID,
        include_private=False,
        active_project=None,
        scope_mode="project-first",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        scope.user_id = "someone-else"  # type: ignore[misc]


def test_access_scope_carries_access_and_relevance_but_no_memory_status():
    assert "allowed_statuses" not in {field.name for field in dataclasses.fields(AccessScope)}


def test_a_memory_scope_is_the_callers_access_with_the_memory_statuses_a_read_shows():
    access = AccessScope(
        user_id="alice",
        include_private=True,
        active_project="PAY",
        scope_mode="workspace",
        active_repo_identifier="github.example.com/acme/payroll",
    )

    scope = memory_scope(access, ("active", "superseded"))

    assert scope == MemoryScope(
        user_id="alice",
        include_private=True,
        active_project="PAY",
        scope_mode="workspace",
        active_repo_identifier="github.example.com/acme/payroll",
        allowed_statuses=("active", "superseded"),
    )
    assert isinstance(scope, AccessScope)
