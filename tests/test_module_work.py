"""The source-sync worker runs the background work the runtime provider's modules add (OSS ADR 0062)."""

from __future__ import annotations

import logging

import pytest

from apive.config import AppConfig
from apive.memory.workers import memory_workers
from apive.module_work import SliceResult, module_workers
from apive.runtime import DefaultRuntimeProvider, SourceSyncWorker


class Work:
    def __init__(self, name: str, *, ready: bool = True, result: SliceResult | None = None, fails: bool = False):
        self.name = name
        self.ready = ready
        self.result = result or SliceResult(attempted=True)
        self.fails = fails
        self.runtimes: list[object] = []

    async def has_ready_work(self, db) -> bool:
        return self.ready

    async def process_slice(self, runtime, *, worker_id: str) -> SliceResult:
        self.runtimes.append(runtime)
        if self.fails:
            raise RuntimeError(f"{self.name} broke")
        return self.result


class Provider:
    def __init__(self, *workers: Work) -> None:
        self.workers = workers
        self.builds = 0

    def module_workers(self, db, config):
        return self.workers

    async def build_sync_runtime(self, db, config, **kwargs):
        self.builds += 1
        return f"runtime-{self.builds}"


def test_a_provider_without_modules_adds_no_work() -> None:
    assert module_workers(object(), db=None, config=AppConfig()) == ()


def test_the_default_provider_adds_the_memory_work() -> None:
    names = [worker.name for worker in module_workers(DefaultRuntimeProvider(), db=None, config=AppConfig())]

    assert names == [worker.name for worker in memory_workers()]


@pytest.mark.asyncio
async def test_no_runtime_is_built_while_no_module_has_work_ready() -> None:
    provider = Provider(Work("a", ready=False), Work("b", ready=False))
    worker = SourceSyncWorker(object(), AppConfig(), runtime_provider=provider)

    assert await worker.process_module_work_once() is False
    assert provider.builds == 0


@pytest.mark.asyncio
async def test_modules_share_one_runtime_until_a_slice_reports_it_stale() -> None:
    first = Work("first", result=SliceResult(attempted=True, runtime_stale=True))
    second = Work("second")
    provider = Provider(first, second)
    worker = SourceSyncWorker(object(), AppConfig(), runtime_provider=provider)

    assert await worker.process_module_work_once() is True
    first.result = SliceResult(attempted=False)
    assert await worker.process_module_work_once() is True

    assert first.runtimes == ["runtime-1", "runtime-2"]
    assert second.runtimes == ["runtime-2", "runtime-2"]


@pytest.mark.asyncio
async def test_a_failed_slice_leaves_the_next_modules_slice_to_run(caplog) -> None:
    broken = Work("broken", fails=True)
    after = Work("after")
    worker = SourceSyncWorker(object(), AppConfig(), runtime_provider=Provider(broken, after))

    with caplog.at_level(logging.ERROR, logger="apive.runtime"):
        assert await worker.process_module_work_once() is True

    assert after.runtimes == ["runtime-1"]
    assert "broken worker slice failed" in caplog.text


class Delivery:
    attempted_tasks = 0
    delivered_tasks = 0
    failed_tasks = 0
    pending = True

    def __init__(self, *error_types: str) -> None:
        self.error_types = error_types


class Store:
    def __init__(self, delivery: Delivery) -> None:
        self.delivery = delivery

    async def attempt_lifecycle_vector_delivery(self):
        return self.delivery

    async def attempt_review_vector_delivery(self):
        return self.delivery


@pytest.mark.asyncio
@pytest.mark.parametrize("error_types", [(), ("EmbeddingIndexMismatch",)])
async def test_a_memory_delivery_asks_for_a_new_runtime_once_the_index_holds_another_model(error_types) -> None:
    from types import SimpleNamespace

    from apive.memory.workers import LifecycleVectorDeliveryWorker, ReviewVectorDeliveryWorker

    runtime = SimpleNamespace(memory_store=Store(Delivery(*error_types)))
    for worker in (LifecycleVectorDeliveryWorker(), ReviewVectorDeliveryWorker()):
        result = await worker.process_slice(runtime, worker_id="w")
        assert result == SliceResult(attempted=False, runtime_stale=bool(error_types))
