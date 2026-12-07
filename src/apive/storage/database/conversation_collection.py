"""Conversation collection requests, manifests and bodies."""

from __future__ import annotations

import hashlib
import logging
from typing import Sequence



logger = logging.getLogger(__name__)



class ConversationCollectionMixin:
    """The ``Database`` methods of: conversation collection requests, manifests and bodies."""

    async def record_conversation_collection_request(
        self,
        *,
        workspace_id: str,
        source_id: str,
        collection_attempt_id: str,
        request_json: str,
        issued_at: str,
    ) -> str:
        """Keep the request issued to one collection attempt and return the attempt's request.

        An attempt keeps the first request issued to it, so asking again
        returns the same request.
        """

        async with self._write_transaction():
            await self.db.execute(
                """INSERT OR IGNORE INTO conversation_collection_requests (
                       workspace_id, source_id, collection_attempt_id, request_json, issued_at
                   ) VALUES (?, ?, ?, ?, ?)""",
                (workspace_id, source_id, collection_attempt_id, request_json, issued_at),
            )
            async with self.db.execute(
                """SELECT request_json FROM conversation_collection_requests
                   WHERE workspace_id = ? AND source_id = ? AND collection_attempt_id = ?""",
                (workspace_id, source_id, collection_attempt_id),
            ) as cursor:
                row = await cursor.fetchone()
            await self.db.commit()
        if row is None:
            raise RuntimeError(f"collection attempt {collection_attempt_id} kept no request")
        return str(row["request_json"])

    async def get_conversation_collection_request(
        self,
        *,
        workspace_id: str,
        source_id: str,
        collection_attempt_id: str,
    ) -> str | None:
        """The request JSON issued to one collection attempt, if one was issued."""

        async with self.db.execute(
            """SELECT request_json FROM conversation_collection_requests
               WHERE workspace_id = ? AND source_id = ? AND collection_attempt_id = ?""",
            (workspace_id, source_id, collection_attempt_id),
        ) as cursor:
            row = await cursor.fetchone()
        return str(row["request_json"]) if row is not None else None

    async def prune_conversation_collections(
        self,
        *,
        workspace_id: str,
        source_id: str,
        processed_attempt_id: str,
    ) -> None:
        """Drop what the processing of one collection attempt leaves unneeded.

        The bodies of that attempt and of every attempt received before it,
        the requests issued until its receipt, and every manifest received
        before it go. Its own manifest stays: the next request continues from
        it. An attempt received later keeps everything.
        """

        async with self._write_transaction():
            async with self.db.execute(
                """SELECT received_at FROM conversation_collection_manifests
                   WHERE workspace_id = ? AND source_id = ? AND collection_attempt_id = ?""",
                (workspace_id, source_id, processed_attempt_id),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return
            received_at = str(row["received_at"])
            await self.db.execute(
                """DELETE FROM conversation_collection_bodies
                   WHERE workspace_id = ? AND source_id = ?
                     AND collection_attempt_id NOT IN (
                         SELECT collection_attempt_id FROM conversation_collection_manifests
                         WHERE workspace_id = ? AND source_id = ? AND received_at > ?
                     )""",
                (workspace_id, source_id, workspace_id, source_id, received_at),
            )
            await self.db.execute(
                """DELETE FROM conversation_collection_requests
                   WHERE workspace_id = ? AND source_id = ? AND issued_at <= ?""",
                (workspace_id, source_id, received_at),
            )
            await self.db.execute(
                """DELETE FROM conversation_collection_manifests
                   WHERE workspace_id = ? AND source_id = ? AND received_at < ?""",
                (workspace_id, source_id, received_at),
            )
            await self.db.commit()

    async def record_conversation_collection_manifest(
        self,
        *,
        workspace_id: str,
        source_id: str,
        collection_attempt_id: str,
        manifest_json: str,
        received_at: str,
    ) -> None:
        """Keep one collection attempt's Collection Manifest; recording the same manifest again changes nothing.

        A different manifest for an attempt that already has one is refused:
        the manifest of an attempt is immutable.
        """

        manifest_sha256 = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()
        async with self._write_transaction():
            await self.db.execute(
                """INSERT OR IGNORE INTO conversation_collection_manifests (
                       workspace_id, source_id, collection_attempt_id,
                       manifest_json, manifest_sha256, received_at
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (workspace_id, source_id, collection_attempt_id, manifest_json, manifest_sha256, received_at),
            )
            async with self.db.execute(
                """SELECT manifest_sha256 FROM conversation_collection_manifests
                   WHERE workspace_id = ? AND source_id = ? AND collection_attempt_id = ?""",
                (workspace_id, source_id, collection_attempt_id),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None or str(row["manifest_sha256"]) != manifest_sha256:
                raise ValueError(f"collection attempt {collection_attempt_id} already has another manifest")
            await self.db.commit()

    async def get_conversation_collection_manifest(
        self,
        *,
        workspace_id: str,
        source_id: str,
        collection_attempt_id: str,
    ) -> str | None:
        """The manifest JSON of one collection attempt, if it recorded one."""

        async with self.db.execute(
            """SELECT manifest_json FROM conversation_collection_manifests
               WHERE workspace_id = ? AND source_id = ? AND collection_attempt_id = ?""",
            (workspace_id, source_id, collection_attempt_id),
        ) as cursor:
            row = await cursor.fetchone()
        return str(row["manifest_json"]) if row is not None else None

    async def get_latest_conversation_collection_manifest(
        self,
        *,
        workspace_id: str,
        source_id: str,
    ) -> str | None:
        """The manifest JSON the Source received last, if any."""

        async with self.db.execute(
            """SELECT manifest_json FROM conversation_collection_manifests
               WHERE workspace_id = ? AND source_id = ?
               ORDER BY received_at DESC, collection_attempt_id DESC
               LIMIT 1""",
            (workspace_id, source_id),
        ) as cursor:
            row = await cursor.fetchone()
        return str(row["manifest_json"]) if row is not None else None

    async def record_conversation_collection_bodies(
        self,
        *,
        workspace_id: str,
        source_id: str,
        collection_attempt_id: str,
        bodies: Sequence[tuple[str, str, str, str, str]],
    ) -> None:
        """Keep message bodies of one collection attempt.

        Each body is ``(conversation, message, revision, record JSON,
        artifacts JSON)``, the artifacts naming the inputs that hold the
        message's binaries. Recording a body again unchanged changes nothing;
        another body for the same message in the same attempt is refused.
        """

        async with self._write_transaction():
            for conversation_id, message_id, revision, record_json, artifacts_json in bodies:
                await self.db.execute(
                    """INSERT OR IGNORE INTO conversation_collection_bodies (
                           workspace_id, source_id, collection_attempt_id,
                           conversation_id, message_id, revision, record_json, artifacts_json
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (workspace_id, source_id, collection_attempt_id, conversation_id, message_id, revision,
                     record_json, artifacts_json),
                )
                async with self.db.execute(
                    """SELECT revision, artifacts_json FROM conversation_collection_bodies
                       WHERE workspace_id = ? AND source_id = ? AND collection_attempt_id = ?
                         AND conversation_id = ? AND message_id = ?""",
                    (workspace_id, source_id, collection_attempt_id, conversation_id, message_id),
                ) as cursor:
                    row = await cursor.fetchone()
                if row is None or (str(row["revision"]), str(row["artifacts_json"])) != (revision, artifacts_json):
                    raise ValueError(
                        f"collection attempt {collection_attempt_id} already holds another body "
                        f"for message {message_id}"
                    )
            await self.db.commit()

    async def list_conversation_collection_bodies(
        self,
        *,
        workspace_id: str,
        source_id: str,
        collection_attempt_id: str,
    ) -> list[tuple[str, str, str, str, str]]:
        """Every body one collection attempt holds, as ``(conversation, message, revision, record JSON, artifacts JSON)``."""

        rows = await self.db.execute_fetchall(
            """SELECT conversation_id, message_id, revision, record_json, artifacts_json
               FROM conversation_collection_bodies
               WHERE workspace_id = ? AND source_id = ? AND collection_attempt_id = ?
               ORDER BY conversation_id, message_id""",
            (workspace_id, source_id, collection_attempt_id),
        )
        return [
            (
                str(row["conversation_id"]),
                str(row["message_id"]),
                str(row["revision"]),
                str(row["record_json"]),
                str(row["artifacts_json"]),
            )
            for row in rows
        ]

