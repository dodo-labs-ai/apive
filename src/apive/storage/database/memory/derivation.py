"""Source derivation attempts, batches and derivation work of Memory extraction."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Mapping

from apive.evals.agent_evaluation import (
    AgentAssessment,
    AgentRuntimeEvent,
)
from apive.sources.projection import (
    source_projection_from_payload,
)
from apive.storage.memory_records.derivation_work import DerivationWork
from apive.storage.memory_records.extraction import MemoryExtractionResult
from apive.storage.memory_records.source_derivation import (
    SOURCE_DERIVATION_BATCH_COMPLETED,
    SOURCE_DERIVATION_BATCH_RETRYABLE_FAILURE,
    SOURCE_DERIVATION_COMPLETED,
    SOURCE_DERIVATION_PENDING,
    SOURCE_DERIVATION_RETRYABLE_FAILURE,
    SourceDerivationAttempt,
    SourceDerivationBatchRecord,
    SourceDerivationManifest,
    SourceDerivationStage,
    memory_extraction_output_payload,
    memory_extraction_result_from_output_payload,
    output_payload_hash,
    safe_derivation_error,
    source_unit_derivation_context_from_payload,
)


from apive.storage.database.rows import (
    _now_iso,
)

logger = logging.getLogger(__name__)



class MemoryDerivationMixin:
    """The ``Database`` methods of: source derivation attempts, batches and derivation work of Memory extraction."""


    async def stage_source_derivation(
        self,
        manifest: SourceDerivationManifest,
        *,
        runtime_events: tuple[AgentRuntimeEvent, ...] = (),
        agent_assessments: tuple[AgentAssessment, ...] = (),
    ) -> SourceDerivationStage:
        """Create one immutable derivation, or validate and return its exact replay."""

        projection_payload_json = json.dumps(
            manifest.projection_payload,
            sort_keys=True,
            separators=(",", ":"),
        )
        context_payload_json = json.dumps(
            manifest.context_payload,
            sort_keys=True,
            separators=(",", ":"),
        )
        authority_plan_identity_json = (
            json.dumps(
                manifest.authority_plan_identity,
                sort_keys=True,
                separators=(",", ":"),
            )
            if manifest.authority_plan_identity is not None
            else None
        )
        now = _now_iso()
        initial_status = SOURCE_DERIVATION_COMPLETED if not manifest.batches else SOURCE_DERIVATION_PENDING
        async with self._write_lock:
            try:
                async with self.db.execute(
                    """SELECT * FROM source_derivation_attempts
                       WHERE id = ?""",
                    (manifest.id,),
                ) as cursor:
                    existing = await cursor.fetchone()
                if existing is None:
                    await self.db.execute(
                        """INSERT INTO source_derivation_attempts (
                            id, source_id, source_unit_id,
                            base_unit_revision_id, target_unit_revision_id,
                            projection_payload_json, projection_payload_hash,
                            projection_identity_hash, context_payload_json,
                            context_payload_hash, context_identity_hash,
                            extraction_contract_version, status,
                            created_at, updated_at, completed_at, applied_at,
                            terminal_reason_code,
                            authority_plan_identity_json, release
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)""",
                        (
                            manifest.id,
                            manifest.source_id,
                            manifest.source_unit_id,
                            manifest.base_unit_revision_id,
                            manifest.target_unit_revision_id,
                            projection_payload_json,
                            manifest.projection_payload_hash,
                            manifest.projection_identity_hash,
                            context_payload_json,
                            manifest.context_payload_hash,
                            manifest.context_identity_hash,
                            manifest.extraction_contract_version,
                            initial_status,
                            now,
                            now,
                            now if initial_status == SOURCE_DERIVATION_COMPLETED else None,
                            manifest.terminal_reason_code,
                            authority_plan_identity_json,
                            manifest.release,
                        ),
                    )
                    for batch in manifest.batches:
                        await self.db.execute(
                            """INSERT INTO source_derivation_batches (
                                derivation_id, batch_id, input_payload_hash,
                                primary_observation_ids_json, status,
                                output_payload_json, output_payload_hash,
                                error_type, error_code, error_fields_json,
                                attempt_count, created_at, updated_at, completed_at
                            ) VALUES (?, ?, ?, ?, 'pending', NULL, NULL,
                                      NULL, NULL, '[]', 0, ?, ?, NULL)""",
                            (
                                manifest.id,
                                batch.batch_id,
                                batch.input_payload_hash,
                                json.dumps(
                                    list(batch.primary_observation_ids),
                                    separators=(",", ":"),
                                ),
                                now,
                                now,
                            ),
                        )
                    await self._insert_agent_runtime_events_unlocked(runtime_events)
                    await self._insert_agent_assessments_unlocked(agent_assessments)
                else:
                    immutable_values = {
                        "source_id": manifest.source_id,
                        "source_unit_id": manifest.source_unit_id,
                        "base_unit_revision_id": manifest.base_unit_revision_id,
                        "target_unit_revision_id": manifest.target_unit_revision_id,
                        "projection_identity_hash": (manifest.projection_identity_hash),
                        "context_identity_hash": (manifest.context_identity_hash),
                        "extraction_contract_version": (manifest.extraction_contract_version),
                        "terminal_reason_code": manifest.terminal_reason_code,
                        "authority_plan_identity_json": (
                            authority_plan_identity_json
                        ),
                        "release": manifest.release,
                    }
                    mismatched_columns = tuple(
                        column for column, value in immutable_values.items() if existing[column] != value
                    )
                    if mismatched_columns:
                        raise ValueError("Source derivation retry payload mismatch: " + ", ".join(mismatched_columns))
                    existing_id = str(existing["id"])
                    batch_rows = await self.db.execute_fetchall(
                        """SELECT batch_id, input_payload_hash,
                                  primary_observation_ids_json
                           FROM source_derivation_batches
                           WHERE derivation_id = ?
                           ORDER BY batch_id""",
                        (existing_id,),
                    )
                    expected_batches = sorted(
                        (
                            batch.batch_id,
                            batch.input_payload_hash,
                            json.dumps(
                                list(batch.primary_observation_ids),
                                separators=(",", ":"),
                            ),
                        )
                        for batch in manifest.batches
                    )
                    actual_batches = [
                        (
                            row["batch_id"],
                            row["input_payload_hash"],
                            row["primary_observation_ids_json"],
                        )
                        for row in batch_rows
                    ]
                    if actual_batches != expected_batches:
                        raise ValueError("Source derivation retry batch manifest mismatch")
                await self.db.commit()
                attempt = await self._source_derivation_attempt_unlocked(
                    str(existing["id"]) if existing is not None else manifest.id
                )
                return SourceDerivationStage(
                    attempt=attempt,
                    created=existing is None,
                )
            except Exception:
                await self.db.rollback()
                raise

    async def record_source_derivation_batch_result(
        self,
        *,
        derivation_id: str,
        batch_id: str,
        result: MemoryExtractionResult,
        runtime_events: tuple[AgentRuntimeEvent, ...] = (),
        agent_assessments: tuple[AgentAssessment, ...] = (),
    ) -> SourceDerivationAttempt:
        """Atomically persist one batch outcome and its runtime facts."""

        now = _now_iso()
        async with self._write_lock:
            try:
                async with self.db.execute(
                    """SELECT status, output_payload_hash
                       FROM source_derivation_batches
                       WHERE derivation_id = ? AND batch_id = ?""",
                    (derivation_id, batch_id),
                ) as cursor:
                    existing = await cursor.fetchone()
                if existing is None:
                    raise ValueError("unknown Source derivation batch")

                if result.error_type:
                    if existing["status"] != SOURCE_DERIVATION_BATCH_COMPLETED:
                        error_type, error_code, error_fields = safe_derivation_error(result)
                        await self.db.execute(
                            """UPDATE source_derivation_batches
                               SET status = ?, output_payload_json = NULL,
                                   output_payload_hash = NULL,
                                   error_type = ?, error_code = ?,
                                   error_fields_json = ?,
                                   attempt_count = attempt_count + 1,
                                   updated_at = ?, completed_at = NULL
                               WHERE derivation_id = ? AND batch_id = ?""",
                            (
                                SOURCE_DERIVATION_BATCH_RETRYABLE_FAILURE,
                                error_type,
                                error_code,
                                json.dumps(
                                    [{"location": location, "type": kind} for location, kind in error_fields],
                                    sort_keys=True,
                                    separators=(",", ":"),
                                ),
                                now,
                                derivation_id,
                                batch_id,
                            ),
                        )
                else:
                    output_payload = memory_extraction_output_payload(result)
                    output_payload_json = json.dumps(
                        output_payload,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    payload_hash = output_payload_hash(output_payload)
                    if existing["status"] == SOURCE_DERIVATION_BATCH_COMPLETED:
                        if existing["output_payload_hash"] != payload_hash:
                            raise ValueError("Source derivation completed batch output mismatch")
                    else:
                        await self.db.execute(
                            """UPDATE source_derivation_batches
                               SET status = ?, output_payload_json = ?,
                                   output_payload_hash = ?,
                                   error_type = NULL, error_code = NULL,
                                   error_fields_json = '[]',
                                   attempt_count = attempt_count + 1,
                                   updated_at = ?, completed_at = ?
                               WHERE derivation_id = ? AND batch_id = ?""",
                            (
                                SOURCE_DERIVATION_BATCH_COMPLETED,
                                output_payload_json,
                                payload_hash,
                                now,
                                now,
                                derivation_id,
                                batch_id,
                            ),
                        )

                counts = await self.db.execute_fetchall(
                    """SELECT status, COUNT(*) AS count
                       FROM source_derivation_batches
                       WHERE derivation_id = ?
                       GROUP BY status""",
                    (derivation_id,),
                )
                status_counts = {str(row["status"]): int(row["count"]) for row in counts}
                if status_counts.get(SOURCE_DERIVATION_BATCH_RETRYABLE_FAILURE, 0):
                    attempt_status = SOURCE_DERIVATION_RETRYABLE_FAILURE
                    completed_at = None
                elif status_counts.get(SOURCE_DERIVATION_PENDING, 0):
                    attempt_status = SOURCE_DERIVATION_PENDING
                    completed_at = None
                else:
                    attempt_status = SOURCE_DERIVATION_COMPLETED
                    completed_at = now
                await self.db.execute(
                    """UPDATE source_derivation_attempts
                       SET status = ?, updated_at = ?, completed_at = ?
                       WHERE id = ? AND status NOT IN ('applied', 'superseded')""",
                    (
                        attempt_status,
                        now,
                        completed_at,
                        derivation_id,
                    ),
                )
                await self._insert_agent_runtime_events_unlocked(runtime_events)
                await self._insert_agent_assessments_unlocked(agent_assessments)
                await self.db.commit()
                return await self._source_derivation_attempt_unlocked(derivation_id)
            except Exception:
                await self.db.rollback()
                raise

    async def list_source_derivation_attempts(
        self,
        *,
        source_id: str,
        statuses: tuple[str, ...] | None = None,
        source_unit_id: str | None = None,
    ) -> tuple[SourceDerivationAttempt, ...]:
        """Return staged derivations for one configured Source, or for one of its Source Units."""

        conditions = ["source_id = ?"]
        params: list[object] = [source_id]
        if statuses:
            conditions.append(f"status IN ({','.join('?' for _ in statuses)})")
            params.extend(statuses)
        if source_unit_id is not None:
            conditions.append("source_unit_id = ?")
            params.append(source_unit_id)
        rows = await self.db.execute_fetchall(
            f"""SELECT id FROM source_derivation_attempts
                WHERE {' AND '.join(conditions)}
                ORDER BY created_at, id""",
            tuple(params),
        )
        return tuple([await self._source_derivation_attempt_unlocked(str(row["id"])) for row in rows])

    async def supersede_source_derivation(
        self,
        derivation_id: str,
        *,
        reason_code: str | None = None,
    ) -> None:
        now = _now_iso()
        async with self._write_lock:
            await self.db.execute(
                """UPDATE source_derivation_attempts
                   SET status = 'superseded', terminal_reason_code = ?, updated_at = ?
                   WHERE id = ?
                     AND status IN (
                         'pending', 'retryable_failure', 'completed'
                     )""",
                (reason_code, now, derivation_id),
            )
            await self.db.commit()

    async def stage_derivation_work(self, *, derivation_id: str, work: DerivationWork) -> DerivationWork:
        return await self._persist_derivation_work(derivation_id, work, stage=True)

    async def record_derivation_work(self, *, derivation_id: str, work: DerivationWork) -> DerivationWork:
        return await self._persist_derivation_work(derivation_id, work, stage=False)

    async def list_source_derivation_work(self, derivation_id: str) -> tuple[DerivationWork, ...]:
        """Every work recorded under one derivation, verified, in work id order."""

        rows = await self.db.execute_fetchall(
            "SELECT payload_json FROM source_derivation_work WHERE derivation_id = ? ORDER BY work_id",
            (derivation_id,),
        )
        return tuple(DerivationWork.from_payload(json.loads(row["payload_json"])) for row in rows)

    async def _persist_derivation_work(self, derivation_id, work, *, stage):

        DerivationWork.from_payload(work.to_payload())
        async with self._write_lock:
            try:
                await self.db.execute("UPDATE source_derivation_attempts SET status = status WHERE id = ?", (derivation_id,))
                async with self.db.execute("SELECT status FROM source_derivation_attempts WHERE id = ?", (derivation_id,)) as cursor:
                    root = await cursor.fetchone()
                if root is None or root["status"] == "superseded":
                    raise ValueError("derivation work requires a live root")
                async with self.db.execute("SELECT payload_json FROM source_derivation_work WHERE derivation_id = ? AND work_id = ?", (derivation_id, work.id)) as cursor:
                    row = await cursor.fetchone()
                existing = DerivationWork.from_payload(json.loads(row["payload_json"])) if row else None
                if existing and (existing.manifest != work.manifest or existing.kind != work.kind):
                    raise ValueError("derivation work manifest changed")
                if existing and (stage or existing.status == "completed" or existing.permanent):
                    await self.db.commit()
                    return existing
                if not existing and not stage:
                    raise ValueError("derivation work was not staged")
                if root["status"] == "applied":
                    raise ValueError("cannot extend applied derivation")
                for dependency in work.manifest.get("dependencies", []):
                    async with self.db.execute("SELECT payload_json FROM source_derivation_work WHERE derivation_id = ? AND work_id = ?", (derivation_id, dependency[0])) as cursor:
                        parent = await cursor.fetchone()
                    if parent is None:
                        raise ValueError("derivation work dependency missing")
                    parent_work = DerivationWork.from_payload(json.loads(parent["payload_json"]))
                    if parent_work.status != "completed" or parent_work.result_hash != dependency[1]:
                        raise ValueError("derivation work dependency incomplete")
                await self.db.execute(
                    "INSERT INTO source_derivation_work (derivation_id, work_id, payload_json) VALUES (?, ?, ?) "
                    "ON CONFLICT(derivation_id, work_id) DO UPDATE SET payload_json = excluded.payload_json",
                    (derivation_id, work.id, json.dumps(work.to_payload(), ensure_ascii=False, sort_keys=True)),
                )
                await self.db.commit()
                return work
            except Exception:
                await self.db.rollback()
                raise

    async def get_completed_source_derivation_batch_results(
        self,
        *,
        derivation_id: str,
    ) -> Mapping[str, MemoryExtractionResult]:
        """Load validated completed outputs for idempotent derivation resume."""

        rows = await self.db.execute_fetchall(
            """SELECT batch_id, output_payload_json, output_payload_hash
               FROM source_derivation_batches
               WHERE derivation_id = ? AND status = 'completed'
               ORDER BY batch_id""",
            (derivation_id,),
        )
        results: dict[str, MemoryExtractionResult] = {}
        for row in rows:
            payload_json = row["output_payload_json"]
            if not isinstance(payload_json, str):
                raise ValueError("completed Source derivation batch lacks output payload")
            payload = json.loads(payload_json)
            if not isinstance(payload, Mapping):
                raise ValueError("Source derivation output payload is invalid")
            if output_payload_hash(payload) != row["output_payload_hash"]:
                raise ValueError("Source derivation output payload hash mismatch")
            result = memory_extraction_result_from_output_payload(payload)
            result.metadata = {
                **result.metadata,
                "structured_llm_calls": 0,
                "reused_derivation_batch_count": 1,
            }
            results[str(row["batch_id"])] = result
        return results

    async def _source_derivation_attempt_unlocked(
        self,
        derivation_id: str,
    ) -> SourceDerivationAttempt:
        async with self.db.execute(
            "SELECT * FROM source_derivation_attempts WHERE id = ?",
            (derivation_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise ValueError("unknown Source derivation")
        projection_payload = json.loads(row["projection_payload_json"])
        context_payload = json.loads(row["context_payload_json"])
        if (
            hashlib.sha256(
                json.dumps(
                    projection_payload,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            != row["projection_payload_hash"]
        ):
            raise ValueError("Source derivation projection payload hash mismatch")
        if (
            hashlib.sha256(
                json.dumps(
                    context_payload,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            != row["context_payload_hash"]
        ):
            raise ValueError("Source derivation context payload hash mismatch")
        batch_rows = await self.db.execute_fetchall(
            """SELECT * FROM source_derivation_batches
               WHERE derivation_id = ?
               ORDER BY batch_id""",
            (derivation_id,),
        )
        batches = []
        for batch in batch_rows:
            raw_fields = json.loads(batch["error_fields_json"] or "[]")
            batches.append(
                SourceDerivationBatchRecord(
                    batch_id=str(batch["batch_id"]),
                    input_payload_hash=str(batch["input_payload_hash"]),
                    primary_observation_ids=tuple(
                        str(value) for value in json.loads(batch["primary_observation_ids_json"])
                    ),
                    status=str(batch["status"]),
                    output_payload_hash=(
                        str(batch["output_payload_hash"]) if batch["output_payload_hash"] is not None else None
                    ),
                    error_type=(str(batch["error_type"]) if batch["error_type"] is not None else None),
                    error_code=(str(batch["error_code"]) if batch["error_code"] is not None else None),
                    error_fields=tuple(
                        (
                            str(value.get("location") or ""),
                            str(value.get("type") or ""),
                        )
                        for value in raw_fields
                        if isinstance(value, Mapping)
                    ),
                    attempt_count=int(batch["attempt_count"]),
                )
            )
        return SourceDerivationAttempt(
            id=str(row["id"]),
            source_id=str(row["source_id"]),
            source_unit_id=str(row["source_unit_id"]),
            base_unit_revision_id=(
                str(row["base_unit_revision_id"]) if row["base_unit_revision_id"] is not None else None
            ),
            target_unit_revision_id=str(row["target_unit_revision_id"]),
            projection=source_projection_from_payload(projection_payload),
            projection_payload_hash=str(row["projection_payload_hash"]),
            projection_identity_hash=str(row["projection_identity_hash"]),
            context=source_unit_derivation_context_from_payload(context_payload),
            context_payload_hash=str(row["context_payload_hash"]),
            context_identity_hash=str(row["context_identity_hash"]),
            extraction_contract_version=str(row["extraction_contract_version"]),
            status=str(row["status"]),
            terminal_reason_code=(
                str(row["terminal_reason_code"])
                if row["terminal_reason_code"] is not None
                else None
            ),
            authority_plan_identity=(
                json.loads(row["authority_plan_identity_json"])
                if row["authority_plan_identity_json"] is not None
                else None
            ),
            batches=tuple(batches),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            completed_at=(str(row["completed_at"]) if row["completed_at"] is not None else None),
            release=(str(row["release"]) if row["release"] is not None else None),
        )

