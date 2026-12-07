"""Tests for the lean memory lifecycle state machine."""
from __future__ import annotations
from tests.support import store_access
from datetime import datetime, timedelta, timezone
import pytest
from apive.models import Memory, content_hash
from apive.storage.database import Database
from apive.storage.document_store import LocalDocumentStore
@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "lifecycle.db"), document_store=LocalDocumentStore(str(tmp_path / "documents")))
    await database.connect()
    yield database
    await database.close()


def _make_memory(mem_id: str, content: str, *, status: str = "active", corroboration_count: int = 1) -> Memory:
    now = datetime.now(timezone.utc)
    return Memory(
        id=mem_id,
        memory_type="fact",
        content=content,
        content_hash=content_hash(content),
        corroboration_count=corroboration_count,
        created_at=now,
        updated_at=now,
        status=status,
    )


async def _insert_doc(db: Database, doc_id: str, source: str = "src-1") -> None:
    if await db.get_source(source) is None:
        await db.upsert_source(
            id=source,
            type="confluence",
            name=source,
            config_json="{}",
            access_policy="workspace",
            owner_user_id="owner-1",
        )
    now = datetime.now(timezone.utc).isoformat()
    await db.db.execute(
        """INSERT INTO documents
           (doc_id, source, source_url, title, space_or_project, last_modified, version, content_hash, last_synced)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (doc_id, source, f"http://test/{doc_id}", doc_id, "TEST", now, "1", f"hash-{doc_id}", now),
    )
    await db.db.commit()


class TestStatusNormalization:
    @pytest.mark.asyncio
    async def test_decayed_input_is_stored_as_retired_with_reason(self, db):
        mem = _make_memory("mem-decay001", "This fact should be hidden")
        await db.insert_memory(mem)

        await db.update_memory_status(mem.id, "decayed", reason="admin_hidden")

        stored = await db.get_memory(mem.id)
        assert stored.status == "retired"
        assert stored.retirement_reason == "admin_hidden"
        assert stored.retired_at is not None


class TestSupersessionMetadata:
    @pytest.mark.asyncio
    async def test_supersede_sets_valid_until_and_supersession_metadata(self, db):
        old = _make_memory("mem-old0001", "PostgreSQL version is 14")
        new = _make_memory("mem-new0001", "PostgreSQL version is 16")
        await db.insert_memory(old)

        await store_access.supersede_memory(db,
            old.id,
            new,
            replacement_reason="same_source_replacement",
            replacement_kind="supersession",
        )

        stored_old = await db.get_memory(old.id)
        stored_new = await db.get_memory(new.id)
        assert stored_old.status == "superseded"
        assert stored_old.superseded_by == new.id
        assert stored_old.valid_until is not None
        assert stored_old.superseded_at is not None
        assert stored_old.replacement_reason == "same_source_replacement"
        assert stored_old.replacement_kind == "supersession"
        assert stored_new.status == "active"

    @pytest.mark.asyncio
    async def test_supersede_preserves_source_provenance_on_old_memory(self, db):
        old = _make_memory("mem-oldsrc1", "PostgreSQL version is 14")
        new = _make_memory("mem-newsrc1", "PostgreSQL version is 16")
        await _insert_doc(db, "doc-postgres-14", source="confluence")
        await db.insert_memory(old)
        await db.corroborate_memory(
            old.id,
            "doc-postgres-14",
            "confluence",
            "PostgreSQL version is 14",
            support_kind="extracted",
            source_updated_at=None,
        )

        await store_access.supersede_memory(db,
            old.id,
            new,
            replacement_reason="same_source_replacement",
            replacement_kind="supersession",
        )

        sources = await db.get_memory_sources(old.id)
        assert [(source.doc_id, source.source_type, source.support_kind, source.excerpt) for source in sources] == [
            ("doc-postgres-14", "confluence", "extracted", "PostgreSQL version is 14")
        ]

    @pytest.mark.asyncio
    async def test_resolve_current_memory_id_walks_supersession_chain(self, db):
        first = _make_memory("mem-chain-1", "First version")
        second = _make_memory("mem-chain-2", "Second version")
        third = _make_memory("mem-chain-3", "Third version")
        await db.insert_memory(first)

        await store_access.supersede_memory(db, first.id, second, replacement_reason="revision", replacement_kind="revision")
        await store_access.supersede_memory(db, second.id, third, replacement_reason="revision", replacement_kind="revision")

        assert await store_access.resolve_current_memory_id(db, first.id) == third.id
        assert await store_access.resolve_current_memory_id(db, second.id) == third.id
        assert await store_access.resolve_current_memory_id(db, third.id) == third.id
        assert await store_access.resolve_current_memory_id(db, "missing-memory") is None

    @pytest.mark.asyncio
    async def test_resolve_current_memory_id_rejects_cycles(self, db):
        first = _make_memory("mem-cycle-1", "First version")
        second = _make_memory("mem-cycle-2", "Second version")
        await db.insert_memory(first)
        await db.insert_memory(second)
        await db.db.execute(
            "UPDATE memories SET status = 'superseded', superseded_by = ? WHERE id = ?",
            (second.id, first.id),
        )
        await db.db.execute(
            "UPDATE memories SET status = 'superseded', superseded_by = ? WHERE id = ?",
            (first.id, second.id),
        )
        await db.db.commit()

        with pytest.raises(RuntimeError, match="cycle"):
            await store_access.resolve_current_memory_id(db, first.id)

    @pytest.mark.asyncio
    async def test_supersede_rejects_invalid_replacement_kind(self, db):
        old = _make_memory("mem-old-bad-kind", "Old fact")
        new = _make_memory("mem-new-bad-kind", "New fact")
        await db.insert_memory(old)

        with pytest.raises(ValueError, match="replacement kind"):
            await store_access.supersede_memory(db,
                old.id,
                new,
                replacement_reason="typo",
                replacement_kind="revison",  # type: ignore[arg-type],
            )


class TestExpiryRetirement:
    @pytest.mark.asyncio
    async def test_expired_memory_moves_to_retired_with_reason(self, db):
        expired = _make_memory("mem-expired1", "Temporary rollout flag is enabled")
        expired.valid_until = datetime.now(timezone.utc) - timedelta(days=1)
        await db.insert_memory(expired)

        retired_count = await db.retire_expired_memories()

        stored = await db.get_memory(expired.id)
        assert retired_count == 1
        assert stored.status == "retired"
        assert stored.retirement_reason == "expired"
        assert stored.retired_at is not None


class TestHardPurge:
    @pytest.mark.asyncio
    async def test_hard_purge_removes_memory_content_indexes_and_sensitive_links(self, db):
        await _insert_doc(db, "doc-a")
        entity_id = await db.upsert_entity("postgresql", display_name="PostgreSQL")
        memory = _make_memory("mem-purge01", "Private credential detail")
        dependent = _make_memory("mem-dependent", "This memory used to replace the purged one")
        await db.insert_memory(memory)
        await db.insert_memory(dependent)
        await db.add_memory_source(
            memory.id, "doc-a", "confluence", excerpt="sensitive excerpt", source_updated_at=None
        )
        await db.db.execute(
            "INSERT INTO memory_entities (memory_id, entity_id) VALUES (?, ?)",
            (memory.id, entity_id),
        )
        await db.db.execute(
            """UPDATE memories SET
                status = 'superseded',
                superseded_by = ?,
                superseded_at = '2026-07-19T00:00:00+00:00',
                replacement_reason = 'explicit replacement',
                replacement_kind = 'supersession'
               WHERE id = ?""",
            (memory.id, dependent.id),
        )
        await db.db.commit()

        purged = await db.purge_memory(memory.id)

        assert purged is True
        assert await db.get_memory(memory.id) is None
        assert await db.get_memory_sources(memory.id) == []
        async with db.db.execute("SELECT COUNT(*) FROM memories_fts WHERE memory_id = ?", (memory.id,)) as cursor:
            assert (await cursor.fetchone())[0] == 0
        async with db.db.execute("SELECT COUNT(*) FROM memory_entities WHERE memory_id = ?", (memory.id,)) as cursor:
            assert (await cursor.fetchone())[0] == 0

        stored_dependent = await db.get_memory(dependent.id)
        assert stored_dependent.status == "retired"
        assert stored_dependent.superseded_by is None
        assert stored_dependent.superseded_at is None
        assert stored_dependent.replacement_reason is None
        assert stored_dependent.replacement_kind is None
        assert stored_dependent.retirement_reason == "privacy_removed"


