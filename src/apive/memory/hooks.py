"""The Memory module's part in the core operations that change Memory rows.

Core storage changes the Memory rows inside each operation's transaction; these
hooks keep the Memory vectors in line with them (:mod:`apive.module_hooks`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from apive.memory.store import MemoryStore
from apive.storage.memory_records.audit import AuditContext, MemoryAuditLogger

if TYPE_CHECKING:
    from apive.config import AppConfig
    from apive.models import SourceDeletionResult


class MemoryHooks:
    """Memory vector upkeep around Source removal, access change and project deletion."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    async def source_deleted(self, source_id: str, deletion: SourceDeletionResult) -> None:
        await self.store.finish_source_deletion(source_id, deletion)

    async def access_changed(self, item_id: str) -> None:
        await self.store.reindex_memory_access(item_id)

    async def project_items_moving(self, item_ids: Sequence[str], project_key: str) -> None:
        await self.store.rebucket_project_memories(item_ids, project_key)


async def build_memory_store(
    db: Any,
    config: AppConfig,
    provider: Any,
    *,
    audit_context: AuditContext | None = None,
) -> MemoryStore:
    """A request-scoped Memory store that embeds with the active embedding model."""

    from apive.runtime import build_active_embedding_runtime

    audit_logger = MemoryAuditLogger(db, default_context=audit_context or AuditContext(actor_type="admin"))
    adapters = provider.build_adapters(db, config, audit_logger=audit_logger)
    return MemoryStore(
        relational=adapters.relational,
        keyword=adapters.keyword,
        vector=adapters.vector,
        embedding=await build_active_embedding_runtime(db, config, provider),
        audit_logger=audit_logger,
    )


async def memory_hooks(db: Any, config: AppConfig, provider: Any) -> Sequence[MemoryHooks]:
    """The Memory hooks over the adapters ``provider`` builds for ``db``."""

    return (MemoryHooks(await build_memory_store(db, config, provider)),)
