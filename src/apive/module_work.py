"""Background work a module adds to the source-sync worker (OSS ADR 0062).

The worker runs bounded slices of maintenance while it has no Source to sync.
The core's own slices compile Source Passages and deliver their vectors. A
module adds its slices through a :class:`ModuleWorker`; the runtime provider
lists them, so the composition root decides which exist.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from apive.config import AppConfig
    from apive.runtime import SyncRuntime

__all__ = ["ModuleWorker", "ModuleWorkerProvider", "SliceResult", "module_workers"]


@dataclass(frozen=True)
class SliceResult:
    """What one slice did.

    ``attempted`` says that the slice took work. ``runtime_stale`` asks for a
    runtime built again: the runtime's embedding model is no longer the one
    the vector index holds, as after another process rebuilt the index.
    """

    attempted: bool
    runtime_stale: bool = False


class ModuleWorker(Protocol):
    """One kind of a module's background work, run a bounded slice at a time."""

    @property
    def name(self) -> str:
        """A short name for logs, such as ``relation discovery``."""

    async def has_ready_work(self, db: Any) -> bool:
        """Whether work is ready, read from ``db`` without building a runtime."""

    async def process_slice(self, runtime: SyncRuntime, *, worker_id: str) -> SliceResult:
        """Process one bounded slice with the runtime of the models in use."""


@runtime_checkable
class ModuleWorkerProvider(Protocol):
    """A runtime provider whose modules add background work to the source-sync worker."""

    def module_workers(self, db: Any, config: AppConfig) -> Sequence[ModuleWorker]: ...


def module_workers(provider: object, db: Any, config: AppConfig) -> Sequence[ModuleWorker]:
    """The background work ``provider``'s modules add for ``db``; none for a provider without modules."""

    if isinstance(provider, ModuleWorkerProvider):
        return provider.module_workers(db, config)
    return ()
