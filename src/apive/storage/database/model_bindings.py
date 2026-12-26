"""Model bindings, their secrets and the translation of the legacy llm_config table."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from apive.config import LlmConfig

from apive.storage.database.rows import (
    _model_binding_from_row,
    _model_validation_columns,
    _now_iso,
)

logger = logging.getLogger(__name__)



class ModelBindingsMixin:
    """The ``Database`` methods of: model bindings, their secrets and the translation of the legacy llm_config table."""

    async def translate_llm_config(self, defaults: "LlmConfig") -> int:
        """Turn the settings of the llm_config table into active model bindings and drop the table.

        The table is the single row in which a database made before model
        bindings holds its model settings, API keys in plain text. Whoever
        opens such a database calls this before any model binding is read,
        with the model settings of the configuration the process runs with: a
        column the row leaves empty takes its value from ``defaults``. A
        database without the table is left as it is.

        Each kind the row configures becomes an active binding that has not
        been validated. A key the row holds is stored encrypted and the binding
        refers to it. Returns the number of bindings written. When a key cannot
        be encrypted the error is raised and the table is left as it is.
        """
        if not self._holds_llm_config:
            return 0
        async with self._write_lock:
            await self.db.execute("BEGIN IMMEDIATE")
            try:
                if not await self._table_exists_unlocked("llm_config"):
                    await self.db.rollback()
                    self._holds_llm_config = False
                    return 0
                translated = await self._write_llm_config_bindings_unlocked(defaults)
                # Dropping the table with secure delete on overwrites the pages
                # that held the keys instead of leaving them readable in the file.
                async with self.db.execute("PRAGMA secure_delete") as cursor:
                    secure_delete = ("OFF", "ON", "FAST")[int((await cursor.fetchone())[0])]
                await self.db.execute("PRAGMA secure_delete = ON")
                await self.db.execute("DROP TABLE llm_config")
                await self.db.execute(f"PRAGMA secure_delete = {secure_delete}")
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
            self._holds_llm_config = False
            # The write-ahead log still holds the pages the keys were written
            # to; emptying it removes the last copy.
            self._wal_holds_plaintext_keys = True
            erased = await self._truncate_wal_unlocked(wait_for_readers=True)
        logger.info("Translated stored model settings into %d active bindings", translated)
        if not erased:
            logger.warning(
                "Another connection is reading %s, so its write-ahead log still holds the "
                "model API keys that were stored in plain text. They are erased once it is done.",
                self.db_path,
            )
        return translated

    async def _write_llm_config_bindings_unlocked(self, defaults: "LlmConfig") -> int:
        from apive.llm.bindings import binding_record, translate_stored_settings

        async with self.db.execute("SELECT * FROM llm_config WHERE id = 1") as cursor:
            row = await cursor.fetchone()
        if row is None:
            return 0
        translated = 0
        for kind, column in (("generation", "enrichment"), ("embedding", "embedding")):
            translation = translate_stored_settings(
                kind,
                model=row[f"{column}_model"],
                base_url=row[f"{column}_base_url"],
                api_key=row[f"{column}_api_key"],
                defaults=defaults,
            )
            if translation is None:
                continue
            binding, secret = translation
            if secret is not None:
                await self._write_model_secret_unlocked(secret)
            await self._write_model_binding_unlocked(kind, "active", binding_record(binding))
            translated += 1
        return translated

    async def erase_plaintext_keys(self) -> bool:
        """Empty a write-ahead log that still holds plain-text model API keys.

        Returns whether none are left. A connection that is reading the
        database keeps the log from being emptied; the caller tries again
        later, and closing the database tries once more.
        """
        if not self._wal_holds_plaintext_keys:
            return True
        async with self._write_lock:
            return await self._truncate_wal_unlocked(wait_for_readers=False)


    async def get_model_binding(self, kind: str, slot: str) -> dict[str, Any] | None:
        """Return the stored binding of ``kind`` in ``slot`` ('active' or 'candidate')."""
        if self._holds_llm_config:
            raise RuntimeError(
                "The model settings of this database are still in its llm_config table. "
                "Call translate_llm_config with the model settings of the running "
                "configuration before reading a model binding."
            )
        async with self.db.execute(
            "SELECT * FROM model_bindings WHERE kind = ? AND slot = ?",
            (kind, slot),
        ) as cursor:
            row = await cursor.fetchone()
        return None if row is None else _model_binding_from_row(row)

    async def put_model_binding(
        self,
        kind: str,
        slot: str,
        record: Mapping[str, Any],
        *,
        secret: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Store ``record`` as the binding of ``kind`` in ``slot`` and return what is stored.

        ``secret`` is an encrypted API key the record refers to, stored with it.
        A stored key no binding refers to any more is deleted.
        """
        async with self._write_lock:
            if secret is not None:
                await self._write_model_secret_unlocked(secret)
            await self._write_model_binding_unlocked(kind, slot, record)
            await self._delete_unreferenced_model_secrets_unlocked()
            await self.db.commit()
        stored = await self.get_model_binding(kind, slot)
        assert stored is not None
        return stored

    async def delete_model_binding(self, kind: str, slot: str) -> None:
        async with self._write_lock:
            await self.db.execute(
                "DELETE FROM model_bindings WHERE kind = ? AND slot = ?",
                (kind, slot),
            )
            await self._delete_unreferenced_model_secrets_unlocked()
            await self.db.commit()

    async def record_model_binding_validation(
        self,
        kind: str,
        slot: str,
        *,
        updated_at: str,
        state: str,
        validation: Mapping[str, Any],
    ) -> bool:
        """Record the outcome of a capability check on the binding it ran against.

        ``updated_at`` names the stored binding the check ran against. Returns
        False, recording nothing, when that binding has been saved again since.
        """
        async with self._write_lock:
            cursor = await self.db.execute(
                """UPDATE model_bindings
                      SET state = ?, validated_at = ?, validation_digest = ?,
                          validation_facts_json = ?, validation_error_code = ?
                    WHERE kind = ? AND slot = ? AND updated_at = ?""",
                (state, *_model_validation_columns(validation), kind, slot, updated_at),
            )
            await self.db.commit()
            return cursor.rowcount == 1

    async def record_model_binding_native_schema(
        self,
        kind: str,
        slot: str,
        *,
        updated_at: str,
        native_schema: bool,
    ) -> bool:
        """Record the response schema support a listing declares for the binding saved at ``updated_at``.

        The binding keeps its state, its latest check and when it was saved.
        Returns False, recording nothing, when it has been saved again since.
        """
        async with self._write_lock:
            cursor = await self.db.execute(
                "UPDATE model_bindings SET native_schema = ? WHERE kind = ? AND slot = ? AND updated_at = ?",
                (int(native_schema), kind, slot, updated_at),
            )
            await self.db.commit()
            return cursor.rowcount == 1

    async def promote_model_candidate(
        self,
        kind: str,
        *,
        updated_at: str,
        state: str,
        validation: Mapping[str, Any],
        vector_index: Mapping[str, Any] | None = None,
    ) -> bool:
        """Make the candidate of ``kind`` its active binding, with its validation.

        ``updated_at`` names the candidate that passed its check. Returns False,
        changing nothing, when the candidate has been saved again since.

        ``vector_index`` is the first vector index of an installation that has
        none in use: it is recorded as the index in use in the same
        transaction, so an embedding candidate never becomes active without
        the index its vectors go to. When another index came into use
        meanwhile, nothing changes and False is returned. The same holds for
        an embedding candidate while the vector index is being rebuilt: the
        rebuild decides which embedding binding is in use when it ends.
        """
        async with self._write_lock:
            try:
                if kind == "embedding" and await self._vector_reindex_running_unlocked():
                    return False
                if not await self._promote_model_candidate_unlocked(
                    kind,
                    updated_at=updated_at,
                    state=state,
                    validation=validation,
                ):
                    await self.db.rollback()
                    return False
                if vector_index is not None and not await self._insert_active_vector_index_unlocked(vector_index):
                    await self.db.rollback()
                    return False
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
            if vector_index is not None:
                await self.commit_manifest()
            return True

    async def _promote_model_candidate_unlocked(
        self,
        kind: str,
        *,
        updated_at: str,
        state: str,
        validation: Mapping[str, Any],
    ) -> bool:
        async with self.db.execute(
            "SELECT 1 FROM model_bindings WHERE kind = ? AND slot = 'candidate' AND updated_at = ?",
            (kind, updated_at),
        ) as cursor:
            if await cursor.fetchone() is None:
                return False
        await self.db.execute(
            "DELETE FROM model_bindings WHERE kind = ? AND slot = 'active'",
            (kind,),
        )
        await self.db.execute(
            """UPDATE model_bindings
                  SET slot = 'active', state = ?, validated_at = ?, validation_digest = ?,
                      validation_facts_json = ?, validation_error_code = ?, updated_at = ?
                WHERE kind = ? AND slot = 'candidate'""",
            (state, *_model_validation_columns(validation), _now_iso(), kind),
        )
        await self._delete_unreferenced_model_secrets_unlocked()
        return True

    async def get_model_secret(self, secret_id: str) -> dict[str, Any] | None:
        async with self.db.execute(
            "SELECT id, ciphertext, origin, last4 FROM model_secrets WHERE id = ?",
            (secret_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return None if row is None else dict(row)

    async def _write_model_binding_unlocked(self, kind: str, slot: str, record: Mapping[str, Any]) -> None:
        validation = record.get("validation")
        await self.db.execute(
            """INSERT INTO model_bindings (
                   kind, slot, provider, endpoint, origin, auth_strategy, options_json,
                   secret_ref, model_id, route, parameters_json, token_limits_json,
                   native_schema, config_source, state, validated_at, validation_digest,
                   validation_facts_json, validation_error_code, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(kind, slot) DO UPDATE SET
                   provider = excluded.provider,
                   endpoint = excluded.endpoint,
                   origin = excluded.origin,
                   auth_strategy = excluded.auth_strategy,
                   options_json = excluded.options_json,
                   secret_ref = excluded.secret_ref,
                   model_id = excluded.model_id,
                   route = excluded.route,
                   parameters_json = excluded.parameters_json,
                   token_limits_json = excluded.token_limits_json,
                   native_schema = excluded.native_schema,
                   config_source = excluded.config_source,
                   state = excluded.state,
                   validated_at = excluded.validated_at,
                   validation_digest = excluded.validation_digest,
                   validation_facts_json = excluded.validation_facts_json,
                   validation_error_code = excluded.validation_error_code,
                   updated_at = excluded.updated_at""",
            (
                kind,
                slot,
                record["provider"],
                record.get("endpoint"),
                record["origin"],
                record["auth_strategy"],
                json.dumps(record.get("options") or {}, sort_keys=True),
                record.get("secret_ref"),
                record["model_id"],
                record["route"],
                json.dumps(record.get("parameters") or {}, sort_keys=True),
                json.dumps(record.get("token_limits") or {}, sort_keys=True),
                None if record.get("native_schema") is None else int(record["native_schema"]),
                record["config_source"],
                record["state"],
                *(_model_validation_columns(validation) if validation else (None, None, None, None)),
                _now_iso(),
            ),
        )

    async def _write_model_secret_unlocked(self, secret: Mapping[str, str]) -> None:
        await self.db.execute(
            """INSERT INTO model_secrets (id, ciphertext, origin, last4, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (secret["id"], secret["ciphertext"], secret["origin"], secret["last4"], _now_iso()),
        )

    async def _delete_unreferenced_model_secrets_unlocked(self) -> None:
        await self.db.execute(
            """DELETE FROM model_secrets
                WHERE 'secret:' || id NOT IN (
                    SELECT secret_ref FROM model_bindings WHERE secret_ref IS NOT NULL
                )"""
        )

