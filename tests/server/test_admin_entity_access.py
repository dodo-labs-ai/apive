"""Entity admin routes follow Memory visibility and workspace curation authority.

An Entity is discoverable only through a Memory the caller may query, so its
listing, detail, alias list, linked Memory count, and aggregate count never
reveal names learned from another user's private Memory. Manual aliases and
merges rewrite the workspace-wide entity graph and require workspace
administration.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from apive.config import AppConfig
from apive.models import Memory, Visibility, content_hash
from apive.storage.database import Database

OWNER = "alice"
OTHER = "bob"
USER_HEADER = "x-test-user"
ROLE_HEADER = "x-test-workspace-role"


def _config(tmp_path: Path) -> AppConfig:
    cfg = AppConfig(base_dir=tmp_path / "apive")
    cfg.server.jwt_secret = "test-secret"
    cfg.llm.enrichment_api_key = ""
    cfg.llm.embedding_api_key = ""
    cfg.sync.worker_enabled = False
    return cfg


def _principal(request: Request) -> str:
    return request.headers.get(USER_HEADER, OWNER)


def _workspace_role(request: Request) -> str:
    return request.headers.get(ROLE_HEADER, "member")


def _memory(memory_id: str, *, owner: str | None = None) -> Memory:
    content = f"{memory_id} content"
    now = datetime.now(timezone.utc)
    return Memory(
        id=memory_id,
        memory_type="fact",
        content=content,
        content_hash=content_hash(content),
        visibility=Visibility.PRIVATE.value if owner else Visibility.WORKSPACE.value,
        owner_user_id=owner,
        created_at=now,
        updated_at=now,
    )


@dataclass(frozen=True)
class _Graph:
    shared: int
    private: int
    mixed: int
    orphan: int


async def _seed(database: Database) -> _Graph:
    """Seed one Entity per visibility shape.

    ``shared`` is linked to a workspace Memory, ``private`` only to Alice's
    private Memory, ``mixed`` to one workspace and one private Memory, and
    ``orphan`` to no Memory at all.
    """

    await database.insert_memory(_memory("mem-shared"))
    await database.insert_memory(_memory("mem-private", owner=OWNER))
    shared = await database.upsert_entity("payroll area", "Payroll Area")
    private = await database.upsert_entity("secret launch", "Secret Launch")
    mixed = await database.upsert_entity("cutoff calendar", "Cutoff Calendar")
    orphan = await database.upsert_entity("stale name", "Stale Name")
    await database.link_memory_entity("mem-shared", shared)
    await database.link_memory_entity("mem-private", private)
    await database.link_memory_entity("mem-shared", mixed)
    await database.link_memory_entity("mem-private", mixed)
    return _Graph(shared=shared, private=private, mixed=mixed, orphan=orphan)


@pytest.fixture
def seeded(tmp_path: Path):
    from apive.server.admin_api import create_admin_app

    database = Database(str(tmp_path / "entities.db"))
    asyncio.run(database.connect())
    graph = asyncio.run(_seed(database))
    app = create_admin_app(
        db=database,
        config=_config(tmp_path),
        principal_resolver=_principal,
        workspace_role_resolver=_workspace_role,
    )
    try:
        with TestClient(app) as client:
            yield client, database, graph
    finally:
        asyncio.run(database.close())


