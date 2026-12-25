"""Read a fixed projection of surviving local tables after an interrupted upgrade."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Self

from apive.config import AppConfig
from apive.storage.database.core import Database
from apive.storage.recovery_points import RecoveryPoints

_COLUMNS = {
    "sources": ("id", "type", "name", "status", "config"),
    "documents": ("doc_id", "source", "title", "author", "version", "last_modified", "last_synced"),
    "source_passages": ("id", "source_id", "source_unit_id", "ordinal", "body", "document_time"),
    "source_unit_inputs": ("document_id", "source_unit_id", "normalized_content_uri"),
}


class DiagnosticDatabase(Database):
    """Read only columns known to the bounded diagnostic export."""

    diagnostic_tables = tuple(_COLUMNS)

    @classmethod
    async def open(cls, config: AppConfig) -> Self:
        """Open the local installation for inspection without running the server startup sequence."""
        installation = cls(config.storage.db_path, recovery_points=RecoveryPoints.for_config(config))
        await installation.connect_diagnostic()
        return installation

    async def quick_check(self) -> list[str]:
        return [row[0] for row in await self.db.execute_fetchall("PRAGMA quick_check")]

    async def diagnostic_rows(self, table: str) -> AsyncIterator[dict[str, Any]]:
        allowed = _COLUMNS[table]
        if not await self._table_exists_unlocked(table):
            return
        columns = {row[1] for row in await self.db.execute_fetchall(f"PRAGMA table_info({table})")}
        selected = [name for name in allowed if name in columns]
        if selected:
            async with self.db.execute(f"SELECT {', '.join(selected)} FROM {table}") as cursor:
                async for row in cursor:
                    yield dict(row)

    async def inspect_legacy_embedding(self) -> tuple[str | None, str | None, bool] | None:
        """Describe the old embedding settings without reading or encrypting the stored credential."""
        if not await self._table_exists_unlocked("llm_config"):
            return None
        async with self.db.execute(
            "SELECT embedding_model, embedding_base_url, length(trim(embedding_api_key)) > 0 FROM llm_config WHERE id=1"
        ) as cursor:
            row = await cursor.fetchone()
        return (row[0], row[1], bool(row[2])) if row else None
