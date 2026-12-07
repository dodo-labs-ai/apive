"""Tests for user-facing memory lifecycle actions exposed to MCP/API clients."""
from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
import pytest
from fastapi.testclient import TestClient
from apive.config import AppConfig
from apive.storage.memory_records.evidence import (
    MemoryUnitSupportAssertion,
    memory_unit_support_assertion_id,
)
from apive.models import (
    Memory,
    Visibility,
    content_hash,
)
from apive.server.source_admin_service import can_manage_source
from apive.storage.database import Database
class RecordingCollection:
    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.deleted: list[str] = []

    def upsert(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        for index, record_id in enumerate(ids):
            self.records[record_id] = {
                "embedding": embeddings[index] if embeddings else None,
                "metadata": metadatas[index] if metadatas else {},
                "document": documents[index] if documents else None,
            }

    def delete(self, *, ids) -> None:
        for record_id in ids:
            self.deleted.append(record_id)
            self.records.pop(record_id, None)

    def query(self, **_params):
        return {"ids": [[]], "distances": [[]]}

    def get(self, *, ids=None, include=None):
        selected = [record_id for record_id in (ids or self.records) if record_id in self.records]
        include = include or []
        result: dict[str, Any] = {"ids": selected}
        if "metadatas" in include:
            result["metadatas"] = [self.records[record_id]["metadata"] for record_id in selected]
        if "embeddings" in include:
            result["embeddings"] = [self.records[record_id]["embedding"] for record_id in selected]
        if "documents" in include:
            result["documents"] = [self.records[record_id]["document"] for record_id in selected]
        return result


class _TestCorrectionAuthority:
    def __init__(self, actor_user_id: str, workspace_role: str) -> None:
        self.actor_user_id = actor_user_id
        self.workspace_role = workspace_role

    def can_manage_source(self, source) -> bool:
        return can_manage_source(
            dict(source),
            viewer_id=self.actor_user_id,
            viewer_role=self.workspace_role,
        )

    def can_manage_workspace_memory(self) -> bool:
        return self.workspace_role in {"owner", "workspace_admin"}


def _authority(actor_user_id: str, workspace_role: str) -> _TestCorrectionAuthority:
    return _TestCorrectionAuthority(actor_user_id, workspace_role)


def _api_config(tmp_path) -> AppConfig:
    config = AppConfig(base_dir=tmp_path / "apive")
    config.sync.worker_enabled = False
    return config


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "lifecycle.db"))
    await database.connect()
    yield database
    await database.close()


def _memory(mem_id: str, content: str) -> Memory:
    now = datetime.now(timezone.utc)
    return Memory(
        id=mem_id,
        memory_type="fact",
        content=content,
        content_hash=content_hash(content),
        created_at=now,
        updated_at=now,
    )


async def _move_source_support(db: Database, *, from_memory: Memory, to_memory: Memory) -> None:
    sources = await db.get_memory_sources(from_memory.id)
    for source in sources:
        await db.add_memory_source(
            to_memory.id,
            source.doc_id,
            source.source_type,
            source.excerpt,
            support_kind=source.support_kind,
            source_updated_at=source.source_updated_at,
        )
    supports = await db.db.execute_fetchall(
        """SELECT evidence_unit_id, source_id, access_context_hash
             FROM memory_unit_support_assertions
            WHERE memory_id = ? AND active = 1""",
        (from_memory.id,),
    )
    for support in supports:
        await db.upsert_memory_unit_support_assertion(
            MemoryUnitSupportAssertion(
                id=memory_unit_support_assertion_id(
                    memory_id=to_memory.id,
                    evidence_unit_id=support["evidence_unit_id"],
                    source_id=support["source_id"],
                    access_context_hash=support["access_context_hash"],
                ),
                memory_id=to_memory.id,
                evidence_unit_id=support["evidence_unit_id"],
                source_id=support["source_id"],
                access_context_hash=support["access_context_hash"],
            )
        )
    await db.purge_memory(from_memory.id)


def _private_memory(mem_id: str, content: str, *, owner_user_id: str) -> Memory:
    return replace(
        _memory(mem_id, content),
        visibility=Visibility.PRIVATE.value,
        owner_user_id=owner_user_id,
    )


def _member_app(db: Database, tmp_path, *, user_id: str, workspace_role: str = "member"):
    from apive.server.admin_api import create_admin_app

    return create_admin_app(
        db=db,
        config=_api_config(tmp_path),
        principal_resolver=lambda _request: user_id,
        workspace_role_resolver=lambda _request: workspace_role,
    )


@pytest.mark.asyncio
async def test_retire_memory_route_hides_another_users_private_memory(db: Database, tmp_path):
    memory = _private_memory("mem-retire-private", "Alice's private fact", owner_user_id="alice@example.test")
    await db.insert_memory(memory)
    app = _member_app(db, tmp_path, user_id="bob@example.test", workspace_role="workspace_admin")

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/memories/{memory.id}/retire",
            json={"reason": "Not mine", "expected_content_hash": memory.content_hash},
        )

    assert response.status_code == 404
    stored = await db.get_memory(memory.id)
    assert stored is not None and stored.status == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_role", ["member", "workspace_admin"])
async def test_purge_memory_route_hides_another_users_private_memory(
    db: Database,
    tmp_path,
    workspace_role: str,
):
    memory = _private_memory("mem-purge-private", "Alice's private fact", owner_user_id="alice@example.test")
    await db.insert_memory(memory)
    app = _member_app(db, tmp_path, user_id="bob@example.test", workspace_role=workspace_role)

    with TestClient(app) as client:
        response = client.delete(f"/api/v1/memories/{memory.id}/purge")

    assert response.status_code == 404
    assert await db.get_memory(memory.id) is not None


