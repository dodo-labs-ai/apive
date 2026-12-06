"""Storage-layer batched lookup of each memory's source triples, used to pick the
leading source glyph in the admin UI without an N+1 query."""
from datetime import datetime, timezone
import pytest
from apive.models import Memory, content_hash
from apive.storage.database import Database
@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "origin-source.db"))
    await database.connect()
    yield database
    await database.close()


def _memory(mem_id: str) -> Memory:
    now = datetime.now(timezone.utc)
    return Memory(
        id=mem_id,
        memory_type="fact",
        content=f"content for {mem_id}",
        content_hash=content_hash(mem_id),
        project_key="PAY",
        created_at=now,
        updated_at=now,
        status="active",
    )


async def _insert_doc(db: Database, doc_id: str, client: str | None = None) -> None:
    now = datetime.now(timezone.utc).isoformat()
    await db.db.execute(
        """INSERT INTO documents
           (doc_id, source, source_url, title, space_or_project, last_modified, version, content_hash, last_synced, client)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (doc_id, "src", f"http://test/{doc_id}", doc_id, "PAY", now, "1", f"hash-{doc_id}", now, client),
    )
    await db.db.commit()


async def _add_source(
    db: Database,
    memory_id: str,
    doc_id: str,
    source_type: str,
    support_kind: str,
    added_at: str,
    client: str | None = None,
) -> None:
    await _insert_doc(db, doc_id, client=client)
    await db.add_memory_source(
        memory_id, doc_id, source_type, "excerpt", support_kind=support_kind, source_updated_at=None
    )
    # add_memory_source stamps added_at to now(); override it so ordering is testable.
    await db.db.execute(
        "UPDATE memory_sources SET added_at = ? WHERE memory_id = ? AND doc_id = ?",
        (added_at, memory_id, doc_id),
    )
    await db.db.commit()


async def test_empty_input_returns_empty_map(db: Database):
    assert await db.get_origin_source_pairs([]) == {}


