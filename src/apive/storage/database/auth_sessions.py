"""Stored authentication sessions of Sources."""

from __future__ import annotations

import logging


from apive.storage.database.rows import (
    _now_iso,
)

logger = logging.getLogger(__name__)



class AuthSessionsMixin:
    """The ``Database`` methods of: stored authentication sessions of Sources."""


    async def upsert_auth_session(
        self,
        *,
        provider: str,
        origin: str,
        secret_encrypted: str,
        principal_id: str | None,
        principal_name: str | None,
        principal_email: str | None,
        browser: str | None,
        status: str,
        captured_at: str,
        validated_at: str | None,
        last_error: str | None,
    ) -> None:
        async with self._write_lock:
            await self.db.execute(
                """INSERT INTO auth_sessions (
                    provider, origin, secret_encrypted, principal_id, principal_name,
                    principal_email, browser, status, captured_at, validated_at,
                    last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, origin) DO UPDATE SET
                    secret_encrypted=excluded.secret_encrypted,
                    principal_id=excluded.principal_id,
                    principal_name=excluded.principal_name,
                    principal_email=excluded.principal_email,
                    browser=excluded.browser,
                    status=excluded.status,
                    captured_at=excluded.captured_at,
                    validated_at=excluded.validated_at,
                    last_error=excluded.last_error,
                    updated_at=excluded.updated_at""",
                (
                    provider,
                    origin,
                    secret_encrypted,
                    principal_id,
                    principal_name,
                    principal_email,
                    browser,
                    status,
                    captured_at,
                    validated_at,
                    last_error,
                    _now_iso(),
                ),
            )
            await self.db.commit()

    async def upsert_auth_session_and_reset_sources(
        self,
        *,
        provider: str,
        origin: str,
        secret_encrypted: str,
        principal_id: str | None,
        principal_name: str | None,
        principal_email: str | None,
        browser: str | None,
        status: str,
        captured_at: str,
        validated_at: str | None,
        last_error: str | None,
        reset_source_ids: list[str],
    ) -> None:
        async with self._write_lock:
            await self.db.execute(
                """INSERT INTO auth_sessions (
                    provider, origin, secret_encrypted, principal_id, principal_name,
                    principal_email, browser, status, captured_at, validated_at,
                    last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, origin) DO UPDATE SET
                    secret_encrypted=excluded.secret_encrypted,
                    principal_id=excluded.principal_id,
                    principal_name=excluded.principal_name,
                    principal_email=excluded.principal_email,
                    browser=excluded.browser,
                    status=excluded.status,
                    captured_at=excluded.captured_at,
                    validated_at=excluded.validated_at,
                    last_error=excluded.last_error,
                    updated_at=excluded.updated_at""",
                (
                    provider,
                    origin,
                    secret_encrypted,
                    principal_id,
                    principal_name,
                    principal_email,
                    browser,
                    status,
                    captured_at,
                    validated_at,
                    last_error,
                    _now_iso(),
                ),
            )
            for source_id in reset_source_ids:
                await self.db.execute("DELETE FROM sync_state WHERE source = ?", (source_id,))
                await self.db.execute("DELETE FROM sync_history WHERE source = ?", (source_id,))
                await self.db.execute("UPDATE sources SET last_sync = NULL WHERE id = ?", (source_id,))
            await self.db.commit()

    async def get_auth_session(self, provider: str, origin: str) -> dict | None:
        async with self.db.execute(
            "SELECT * FROM auth_sessions WHERE provider = ? AND origin = ?",
            (provider, origin),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def list_auth_sessions(self, provider: str | None = None) -> list[dict]:
        query = "SELECT * FROM auth_sessions"
        params: list = []
        if provider:
            query += " WHERE provider = ?"
            params.append(provider)
        query += " ORDER BY origin"
        rows: list[dict] = []
        async with self.db.execute(query, params) as cursor:
            async for row in cursor:
                rows.append(dict(row))
        return rows

    async def mark_auth_session_status(
        self,
        *,
        provider: str,
        origin: str,
        status: str,
        last_error: str | None,
    ) -> None:
        async with self._write_lock:
            await self.db.execute(
                """UPDATE auth_sessions
                   SET status = ?, last_error = ?, updated_at = ?
                   WHERE provider = ? AND origin = ?""",
                (status, last_error, _now_iso(), provider, origin),
            )
            await self.db.commit()

    async def delete_auth_session(self, provider: str, origin: str) -> bool:
        """Delete a stored auth session. Returns True if a row was removed."""
        async with self._write_lock:
            cursor = await self.db.execute(
                "DELETE FROM auth_sessions WHERE provider = ? AND origin = ?",
                (provider, origin),
            )
            await self.db.commit()
            return cursor.rowcount > 0

