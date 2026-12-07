"""The core operations call the hooks of the modules the runtime provider lists (OSS ADR 0062)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apive.config import AppConfig
from apive.models import Memory, Visibility, content_hash
from apive.modules.hooks import module_hooks
from apive.runtime import DefaultRuntimeProvider
from apive.storage.database import Database


class RecordingHooks:
    def __init__(self, *, fail_project_move: bool = False, fail_source_removal: bool = False) -> None:
        self.fail_project_move = fail_project_move
        self.fail_source_removal = fail_source_removal
        self.calls: list[tuple] = []

    async def source_deleted(self, source_id, deletion) -> None:
        self.calls.append(("source_deleted", source_id, tuple(deletion.retired_memory_ids)))
        if self.fail_source_removal:
            raise RuntimeError("module projection unavailable")

    async def access_changed(self, item_id: str) -> None:
        self.calls.append(("access_changed", item_id))

    async def project_items_moving(self, item_ids, project_key: str) -> None:
        self.calls.append(("project_items_moving", tuple(item_ids), project_key))
        if self.fail_project_move:
            raise RuntimeError("module projection unavailable")


class ProviderWithHooks(DefaultRuntimeProvider):
    def __init__(self, hooks: RecordingHooks) -> None:
        self.hooks = hooks

    async def module_hooks(self, db, config):
        return (self.hooks,)


def _config(tmp_path: Path) -> AppConfig:
    config = AppConfig(base_dir=tmp_path / "apive")
    config.sync.worker_enabled = False
    return config


@pytest.fixture
def database(tmp_path):
    db = Database(str(tmp_path / "hooks.db"))
    asyncio.run(db.connect())
    yield db
    asyncio.run(db.close())


def _memory(memory_id: str, project_key: str) -> Memory:
    return Memory(
        id=memory_id,
        memory_type="fact",
        content=f"{memory_id} content",
        content_hash=content_hash(f"{memory_id} content"),
        visibility=Visibility.WORKSPACE.value,
        owner_user_id=None,
        project_key=project_key,
    )


def test_a_provider_without_modules_has_no_hooks(database) -> None:
    assert asyncio.run(module_hooks(object(), database, AppConfig())) == ()


@pytest.mark.parametrize("fail_source_removal", [False, True])
def test_a_source_removal_calls_each_hook_after_it_commits(tmp_path, database, fail_source_removal) -> None:
    from apive.server.admin_api import create_admin_app

    hooks = RecordingHooks(fail_source_removal=fail_source_removal)

    async def seed() -> None:
        await database.upsert_source(
            "src-hooks", "confluence", "Hooks", "{}", access_policy="workspace", owner_user_id="dev"
        )

    asyncio.run(seed())
    app = create_admin_app(db=database, config=_config(tmp_path), runtime_provider=ProviderWithHooks(hooks))
    with TestClient(app) as client:
        response = client.delete("/api/v1/sources/src-hooks")

    assert response.status_code == 200, response.text
    assert hooks.calls == [("source_deleted", "src-hooks", ())]
    source = asyncio.run(database.get_source("src-hooks"))
    assert source is not None and source["status"] == "retired"


def test_a_failing_hook_aborts_the_project_deletion(tmp_path, database) -> None:
    from apive.server.admin_api import create_admin_app

    hooks = RecordingHooks(fail_project_move=True)
    app = create_admin_app(db=database, config=_config(tmp_path), runtime_provider=ProviderWithHooks(hooks))
    with TestClient(app, raise_server_exceptions=False) as client:
        created = client.post("/api/v1/projects", json={"name": "Pay", "key": "PAY"})
        assert created.status_code == 201, created.text
        asyncio.run(database.insert_memory(_memory("m-pay", "PAY")))

        deleted = client.delete(f"/api/v1/projects/{created.json()['id']}")
        listed = client.get("/api/v1/projects")

    assert deleted.status_code == 500
    assert hooks.calls == [("project_items_moving", ("m-pay",), "UNSORTED")]
    assert "PAY" in {project["key"] for project in listed.json()["data"]}
    stored = asyncio.run(database.get_memory("m-pay"))
    assert stored is not None and stored.project_key == "PAY"
