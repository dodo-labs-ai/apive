"""SqliteRelationalStore: source-of-truth row reads and writes."""

from __future__ import annotations
from datetime import datetime, timezone
import pytest
from apive.models import (
    DocumentRecord,
    Memory,
    Visibility,
    content_hash,
)
from apive.storage.database import Database
from apive.storage.adapters.context import (
    LOCAL_DEV_USER_ID,
)
from apive.storage.adapters.protocols import RelationalStore
from apive.storage.adapters.sqlite.relational import SqliteRelationalStore


def _memory(
    mem_id: str,
    status: str = "active",
    *,
    memory_type: str = "fact",
    visibility: str = Visibility.WORKSPACE.value,
    owner_user_id: str | None = None,
) -> Memory:
    now = datetime.now(timezone.utc)
    return Memory(
        id=mem_id,
        memory_type=memory_type,
        content=f"content for {mem_id}",
        content_hash=content_hash(f"content for {mem_id}"),
        visibility=visibility,
        owner_user_id=owner_user_id,
        created_at=now,
        updated_at=now,
        status=status,
    )


async def _document(db: Database, doc_id: str, *, source: str = "src-confluence") -> None:
    now = datetime.now(timezone.utc)
    await db.upsert_document(
        DocumentRecord(
            doc_id=doc_id,
            source=source,
            source_url=f"https://example/{doc_id}",
            title="Doc",
            space_or_project="PAY",
            author="A",
            last_modified=now,
            labels=[],
            version="1",
            content_hash=f"hash-{doc_id}",
            token_count=10,
            last_synced=now,
        )
    )


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "relational.db"))
    await database.connect()
    for source_id in (
        "src-confluence",
        "src-target",
        "src-other",
        "src-enabled",
        "src-disabled",
        "src-payroll",
        "src-exact",
        "src-backfill",
        "wiki",
        "jira",
    ):
        await database.upsert_source(
            source_id,
            "test",
            source_id,
            "{}",
            "workspace",
            LOCAL_DEV_USER_ID,
            created_by_user_id=LOCAL_DEV_USER_ID,
        )
    yield database
    await database.close()


@pytest.mark.asyncio
async def test_satisfies_relational_store_protocol(db):
    assert isinstance(SqliteRelationalStore(db), RelationalStore)
