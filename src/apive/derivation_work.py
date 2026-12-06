"""Recoverable inference stages belonging to an existing Source derivation."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, Mapping, Protocol, Sequence

from pydantic import BaseModel

from apive.release import current_release
from apive.storage.memory_records.derivation_work import DerivationWork, WorkKind, payload_hash

if TYPE_CHECKING:
    from apive.llm.batch_runner import ItemFailure, LlmRequest


class DerivationWorkStore(Protocol):
    async def stage_derivation_work(self, *, derivation_id: str, work: DerivationWork) -> DerivationWork: ...

    async def record_derivation_work(self, *, derivation_id: str, work: DerivationWork) -> DerivationWork: ...

    def is_transient_error(self, error: BaseException) -> bool:
        """Whether one of this store's own driver errors may succeed when the work runs again."""
        ...


class DerivationWorkJournal:
    """Persist each batch-runner request as one resumable DerivationWork.

    A request is identified by its rendered prompt and schema under one task
    scope, capacity policy, model, output limit and release. The prompt already
    names the items, their carried state and their position, so a retried sync
    of the same release reuses every request that completed and resends only
    the rest; another release, whose decoding or post-processing may differ,
    sends every request again. Stored results are the raw validated responses;
    the runner decodes them again on reuse.
    """

    def __init__(
        self, *, store: DerivationWorkStore, derivation_id: str, kind: WorkKind,
        scope: Mapping[str, Any], budget_identity: str, model: str,
    ) -> None:
        self._store = store
        self._derivation_id = derivation_id
        self._kind = kind
        self._scope = scope
        self._budget_identity = budget_identity
        self._model = model
        self._staged: dict[str, DerivationWork] = {}
        self._items: dict[str, tuple[str, ...]] = {}
        self.works: list[DerivationWork] = []

    def works_for(self, item_id: str) -> tuple[DerivationWork, ...]:
        """Completed works whose request carried this item."""

        return tuple(work for work in self.works if item_id in self._items[work.id])

    async def stage(self, request: LlmRequest, item_ids: Sequence[str]) -> tuple[str, BaseModel | None]:
        work = DerivationWork.create(self._kind, {
            "scope": self._scope,
            "prompt_hash": payload_hash(request.prompt),
            "schema": payload_hash(request.response_format.model_json_schema()),
            "budget": self._budget_identity,
            "model": self._model,
            "release": current_release(),
        })
        work = await self._store.stage_derivation_work(derivation_id=self._derivation_id, work=work)
        self._items[work.id] = tuple(item_ids)
        if work.status == "completed":
            self.works.append(work)
            return work.id, request.response_format.model_validate(work.result)
        self._staged[work.id] = work
        return work.id, None

    async def record(self, work_id: str, outcome: BaseModel | ItemFailure) -> None:
        work = self._staged[work_id]
        if isinstance(outcome, BaseModel):
            result = outcome.model_dump(mode="json")
            work = replace(work, status="completed", result=result, result_hash=payload_hash(result), error_code=None)
        else:
            work = replace(work, status="retryable_failure", error_code=outcome.error_code)
        work = await self._store.record_derivation_work(derivation_id=self._derivation_id, work=work)
        if work.status == "completed":
            self.works.append(work)
