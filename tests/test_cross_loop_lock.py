"""A process-wide request limiter serves coroutines on several threads, each with its own event loop.

The daemon runs its setup lane, its sync lane and its token checker at once,
each on a thread of its own with its own event loop (ADR 0059), and they
share one limiter per Atlassian origin or provider credential.
"""

from __future__ import annotations

import asyncio
import threading
import time

import httpx
import pytest

from memforge.genes.atlassian_auth import AtlassianRequestLimiter
from memforge.genes.toolkit.pacing import CrossLoopLock, RateLimiter

WAIT_SECONDS = 5.0


def _wait_until(condition, what: str) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out waiting until {what}")
        time.sleep(0.005)


def _waiting(lock) -> int:
    """How many coroutines wait for ``lock``; it reads ``asyncio.Lock`` too, so the test shows what that lock did."""
    return len(lock._waiters or ())


@pytest.mark.parametrize(
    "make_limiter",
    [lambda: AtlassianRequestLimiter(min_interval_seconds=0.0), lambda: RateLimiter(60_000)],
    ids=["atlassian", "rate"],
)
def test_two_threads_with_their_own_loops_take_one_limiter_in_turn(make_limiter) -> None:
    limiter = make_limiter()
    first_started = threading.Event()
    first_may_end = threading.Event()
    running = 0
    most_running = 0
    order: list[str] = []
    errors: list[BaseException] = []
    counter = threading.Lock()

    def request(name: str, hold: threading.Event | None):
        async def operation() -> httpx.Response:
            nonlocal running, most_running
            with counter:
                running += 1
                most_running = max(most_running, running)
                order.append(name)
            if hold is not None:
                first_started.set()
                await asyncio.to_thread(hold.wait, WAIT_SECONDS)
            with counter:
                running -= 1
            return httpx.Response(200)

        return operation

    def lane(name: str, hold: threading.Event | None) -> None:
        try:
            asyncio.run(limiter.run(request(name, hold)))
        except BaseException as exc:  # noqa: BLE001 - the test reports what each lane raised
            errors.append(exc)

    setup = threading.Thread(target=lane, args=("setup", first_may_end), daemon=True)
    setup.start()
    assert first_started.wait(WAIT_SECONDS)
    sync = threading.Thread(target=lane, args=("sync", None), daemon=True)
    sync.start()
    _wait_until(lambda: _waiting(limiter._lock) == 1, "the sync lane waits for the limiter")
    first_may_end.set()
    setup.join(WAIT_SECONDS)
    sync.join(WAIT_SECONDS)

    assert not setup.is_alive() and not sync.is_alive()
    assert errors == []
    assert order == ["setup", "sync"]
    assert most_running == 1


def test_a_waiter_whose_loop_gives_up_leaves_the_lock_to_the_next() -> None:
    lock = CrossLoopLock()
    holder_has_it = threading.Event()
    holder_may_release = threading.Event()
    results: dict[str, str] = {}

    async def hold() -> None:
        async with lock:
            holder_has_it.set()
            await asyncio.to_thread(holder_may_release.wait, WAIT_SECONDS)

    async def give_up() -> None:
        try:
            await asyncio.wait_for(lock.acquire(), timeout=0.05)
        except TimeoutError:
            results["gave_up"] = "timed out"

    async def take() -> None:
        async with lock:
            results["take"] = "took it"

    holder = threading.Thread(target=asyncio.run, args=(hold(),), daemon=True)
    holder.start()
    assert holder_has_it.wait(WAIT_SECONDS)
    # Its loop ends after the wait times out, while the lock is still held.
    quitter = threading.Thread(target=asyncio.run, args=(give_up(),), daemon=True)
    quitter.start()
    quitter.join(WAIT_SECONDS)
    assert _waiting(lock) == 0
    taker = threading.Thread(target=asyncio.run, args=(take(),), daemon=True)
    taker.start()
    _wait_until(lambda: _waiting(lock) == 1, "the next waiter queues")
    holder_may_release.set()
    holder.join(WAIT_SECONDS)
    taker.join(WAIT_SECONDS)

    assert results == {"gave_up": "timed out", "take": "took it"}
    assert not lock.locked()


async def _cancel_first_of_two_waiters(cancel_then_release: bool, settle: bool) -> None:
    """Hold the lock with two waiters queued, cancel the first around the release, and check the second gets it."""
    lock = CrossLoopLock()
    await lock.acquire()
    cancelled = asyncio.create_task(lock.acquire())
    following = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    assert _waiting(lock) == 2

    if cancel_then_release:
        cancelled.cancel()
        lock.release()
    else:
        lock.release()
        if settle:
            await asyncio.sleep(0)
        cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    await asyncio.wait_for(following, WAIT_SECONDS)

    assert lock.locked()
    lock.release()
    assert not lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cancel_then_release", "settle"),
    [(False, False), (True, False), (False, True)],
    ids=["cancelled-before-it-takes-the-lock", "cancelled-as-the-lock-is-sent", "cancelled-after-it-took-the-lock"],
)
async def test_a_waiter_cancelled_around_the_release_passes_the_lock_on(
    cancel_then_release: bool, settle: bool
) -> None:
    await _cancel_first_of_two_waiters(cancel_then_release, settle)


@pytest.mark.asyncio
async def test_releasing_a_lock_on_its_way_to_a_waiter_is_refused() -> None:
    lock = CrossLoopLock()
    await lock.acquire()
    waiter = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    lock.release()

    with pytest.raises(RuntimeError):
        lock.release()
    await asyncio.wait_for(waiter, WAIT_SECONDS)
    lock.release()


@pytest.mark.asyncio
async def test_waiters_on_one_loop_take_the_lock_first_come_first_served() -> None:
    lock = CrossLoopLock()
    order: list[int] = []

    async def take(index: int) -> None:
        async with lock:
            order.append(index)
            await asyncio.sleep(0)

    await asyncio.gather(*(take(index) for index in range(5)))

    assert order == [0, 1, 2, 3, 4]
    with pytest.raises(RuntimeError):
        lock.release()
