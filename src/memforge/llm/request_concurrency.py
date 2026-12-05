"""How many requests a process keeps in flight to one model endpoint, learned from its answers.

A provider's rate limit is not known in advance and differs between
installations, so the limit is found the way TCP finds a path's capacity:
additive increase, multiplicative decrease. Every answered request raises the
limit by ``1/limit``, about one more request per round of ``limit`` requests;
a throttling answer (429, or 503 for an overloaded server) halves it, at most
once for the requests that were already in flight when it came, and never
below one. A ``Retry-After`` on a throttling answer also holds every new
request to the endpoint until it has passed.

The limit is kept per event loop and per endpoint, model and credential, so
every runtime a process builds for one model shares what was learned, and
two credentials with their own rate limits do not slow each other down.
"""

from __future__ import annotations

import asyncio
import time
import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from memforge.llm.providers import ResolvedInvocation

INITIAL_LIMIT = 1
"""The requests in flight before the endpoint has answered any; the limit then grows from it."""

_THROTTLING_STATUSES = frozenset({429, 503})


@dataclass(frozen=True)
class RequestSlot:
    """One request's permission to be in flight, and the limit generation it was granted under."""

    generation: int


class AdaptiveConcurrency:
    """The in-flight limit of one endpoint, raised by answers and halved by throttling."""

    def __init__(self, *, ceiling: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._ceiling = max(1, ceiling)
        self._limit = float(min(INITIAL_LIMIT, self._ceiling))
        self._in_flight = 0
        self._generation = 0
        self._resume_at = 0.0
        self._clock = clock
        self._changed = asyncio.Condition()

    @property
    def limit(self) -> int:
        """How many requests may be in flight now."""
        return int(self._limit)

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[RequestSlot]:
        """Wait for room under the limit and for any requested pause to pass, then hold one slot."""
        async with self._changed:
            while True:
                wait_s = self._resume_at - self._clock()
                if wait_s <= 0 and self._in_flight < self.limit:
                    break
                try:
                    await asyncio.wait_for(self._changed.wait(), timeout=wait_s if wait_s > 0 else None)
                except TimeoutError:
                    pass
            self._in_flight += 1
            granted = RequestSlot(self._generation)
        try:
            yield granted
        finally:
            async with self._changed:
                self._in_flight -= 1
                self._changed.notify_all()

    def answered(self) -> None:
        """Record that the endpoint answered a request: one more request per round of ``limit``."""
        self._limit = min(float(self._ceiling), self._limit + 1.0 / self._limit)

    def throttled(self, slot: RequestSlot, *, retry_after_s: float | None) -> None:
        """Record a throttling answer to the request holding ``slot``.

        The limit halves once per generation: the other requests already in
        flight under the old limit were sent before the endpoint said so, and
        their throttling answers carry no news.
        """
        if slot.generation == self._generation:
            self._limit = max(1.0, self._limit / 2.0)
            self._generation += 1
        if retry_after_s:
            self._resume_at = max(self._resume_at, self._clock() + retry_after_s)


def is_throttling_status(status_code: int | None) -> bool:
    """Whether a provider answer says the endpoint is taking more requests than it can."""
    return status_code in _THROTTLING_STATUSES


_LIMITS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str | None, str | None], AdaptiveConcurrency]]
_LIMITS = weakref.WeakKeyDictionary()


def concurrency_for(invocation: ResolvedInvocation, *, ceiling: int) -> AdaptiveConcurrency:
    """The in-flight limit this event loop keeps for the endpoint, model and credential of ``invocation``."""
    per_loop = _LIMITS.setdefault(asyncio.get_running_loop(), {})
    key = (invocation.route, invocation.api_base, invocation.api_key)
    limit = per_loop.get(key)
    if limit is None:
        limit = per_loop[key] = AdaptiveConcurrency(ceiling=ceiling)
    return limit
