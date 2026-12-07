"""Cross-project affinity penalty and scope-mode behavior in ranking."""
from __future__ import annotations
import pytest
from apive.models import SHARED_PROJECT_KEY, UNSORTED_PROJECT_KEY
from apive.storage.adapters.context import MemoryScope
def _scope(*, mode: str = "project-first", active: str | None = "PAY") -> MemoryScope:
    return MemoryScope(
        user_id="dev",
        include_private=False,
        allowed_statuses=("active",),
        active_project=active,
        scope_mode=mode,
    )


@pytest.mark.asyncio
async def test_project_mode_upstream_prunes_other_projects(tmp_path):
    """`scope_mode == "project"` must prune at the predicate layer:
    only memories whose project_key is the active_project or SHARED
    survive the SQL/predicate filter. UNSORTED and other projects are
    NOT visible (a hard exclusion, not a penalty).
    """
    from apive.models import (
        Memory,
        Visibility,
        content_hash,
    )
    from apive.storage.adapters.sqlite import build_sqlite_adapters
    from apive.storage.database import Database

    db = Database(str(tmp_path / "p4mode.db"))
    await db.connect()
    try:
        for mid, key in (
            ("m-pay", "PAY"),
            ("m-risk", "RISK"),
            ("m-shared", SHARED_PROJECT_KEY),
            ("m-unsorted", UNSORTED_PROJECT_KEY),
        ):
            await db.insert_memory(
                Memory(
                    id=mid,
                    memory_type="fact",
                    content=mid,
                    content_hash=content_hash(mid),
                    visibility=Visibility.WORKSPACE.value,
                    owner_user_id=None,
                    project_key=key,
                )
            )
        adapters = build_sqlite_adapters(db, memory_collection=None)
        scope = _scope(mode="project", active="PAY")
        ids = ["m-pay", "m-risk", "m-shared", "m-unsorted"]
        visible = await adapters.relational.filter_visible_ids(ids, scope)
        # active_project + SHARED in; RISK and UNSORTED out.
        assert visible == {"m-pay", "m-shared"}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_project_first_mode_keeps_all_projects_visible(tmp_path):
    """`scope_mode == "project-first"` (the default) leaves the predicate
    open: cross-project candidates remain visible and are weighted, not
    pruned."""
    from apive.models import (
        Memory,
        Visibility,
        content_hash,
    )
    from apive.storage.adapters.sqlite import build_sqlite_adapters
    from apive.storage.database import Database

    db = Database(str(tmp_path / "p4mode_first.db"))
    await db.connect()
    try:
        for mid, key in (
            ("m-pay", "PAY"),
            ("m-risk", "RISK"),
            ("m-shared", SHARED_PROJECT_KEY),
            ("m-unsorted", UNSORTED_PROJECT_KEY),
        ):
            await db.insert_memory(
                Memory(
                    id=mid,
                    memory_type="fact",
                    content=mid,
                    content_hash=content_hash(mid),
                    visibility=Visibility.WORKSPACE.value,
                    owner_user_id=None,
                    project_key=key,
                )
            )
        adapters = build_sqlite_adapters(db, memory_collection=None)
        scope = _scope(mode="project-first", active="PAY")
        ids = ["m-pay", "m-risk", "m-shared", "m-unsorted"]
        visible = await adapters.relational.filter_visible_ids(ids, scope)
        assert visible == {"m-pay", "m-risk", "m-shared", "m-unsorted"}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_fetch_ranking_metadata_returns_updated_at_and_project_key(tmp_path):
    """The ranking-metadata fetch returns both columns in a single mapping
    so the ranker can compute recency and the affinity penalty without a
    second roundtrip."""
    from apive.models import Memory, Visibility, content_hash
    from apive.storage.adapters.sqlite import build_sqlite_adapters
    from apive.storage.database import Database

    db = Database(str(tmp_path / "p4meta.db"))
    await db.connect()
    try:
        await db.insert_memory(
            Memory(
                id="m1",
                memory_type="fact",
                content="x",
                content_hash=content_hash("x"),
                visibility=Visibility.WORKSPACE.value,
                owner_user_id=None,
                project_key="PAY",
            )
        )
        adapters = build_sqlite_adapters(db, memory_collection=None)
        meta = await adapters.relational.fetch_ranking_metadata(["m1", "missing"])
        assert "m1" in meta
        assert meta["m1"]["project_key"] == "PAY"
        assert meta["m1"]["updated_at"] is not None
        assert "missing" not in meta
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_project_first_visibility_survives_real_cross_project_rows(tmp_path):
    """`project-first` mode must keep cross-project candidates visible
    even when those projects have real rows in the `projects` table.

    With PAY and RISK both registered as projects, a `project-first`
    search active on PAY still sees RISK candidates so the ranker can
    apply the affinity penalty.
    """
    from apive.models import (
        Memory,
        Visibility,
        content_hash,
    )
    from apive.storage.adapters.sqlite import build_sqlite_adapters
    from apive.storage.database import Database

    db = Database(str(tmp_path / "p4mode_visibility.db"))
    await db.connect()
    try:
        await db.create_project(key="PAY", name="Pay")
        await db.create_project(key="RISK", name="Risk")
        for mid, key in (("m-pay", "PAY"), ("m-risk", "RISK")):
            await db.insert_memory(
                Memory(
                    id=mid,
                    memory_type="fact",
                    content=mid,
                    content_hash=content_hash(mid),
                    visibility=Visibility.WORKSPACE.value,
                    owner_user_id=None,
                    project_key=key,
                )
            )
        adapters = build_sqlite_adapters(db, memory_collection=None)
        # In project-first mode the workspace branch admits every workspace
        # row regardless of project_key; the ranker applies the affinity
        # penalty for cross-project hits later.
        scope = MemoryScope(
            user_id="dev",
            include_private=False,
            allowed_statuses=("active",),
            active_project="PAY",
            scope_mode="project-first",
        )
        visible = await adapters.relational.filter_visible_ids(
            ["m-pay", "m-risk"],
            scope,
        )
        assert visible == {"m-pay", "m-risk"}
    finally:
        await db.close()


