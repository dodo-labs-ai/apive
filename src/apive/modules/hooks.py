"""A module's part in the core operations that change its rows (OSS ADR 0062).

Removing a Source, changing a Source's access and deleting a project change
rows a module derives from. While the module's tables stay in core storage,
the core transaction changes those rows itself, so each operation stays one
transaction. What the transaction cannot reach is the module's own
projection of them, such as its vectors; a :class:`ModuleHooks` brings that
in line. The runtime provider lists the hooks, so the composition root decides
which exist, and an operation without hooks is the core transaction alone.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from apive.config import AppConfig
    from apive.models import SourceDeletionResult

__all__ = ["ModuleHooks", "ModuleHooksProvider", "module_hooks"]


class ModuleHooks(Protocol):
    """What one module does around the core operations that change its rows."""

    async def source_deleted(self, source_id: str, deletion: SourceDeletionResult) -> None:
        """Follow a committed Source removal; a failure is logged and the removal stays committed."""

    async def access_changed(self, item_id: str) -> None:
        """Follow the access change storage applied to one of the module's rows."""

    async def project_items_moving(self, item_ids: Sequence[str], project_key: str) -> None:
        """Prepare the move of these rows to ``project_key`` before the project deletion commits.

        Raising aborts the deletion, so the hook leaves its projection as it
        found it when it fails.
        """


@runtime_checkable
class ModuleHooksProvider(Protocol):
    """A runtime provider whose modules take part in core operations; ``module_hooks`` is a coroutine."""

    async def module_hooks(self, db: Any, config: AppConfig) -> Sequence[ModuleHooks]: ...


async def module_hooks(provider: object, db: Any, config: AppConfig) -> Sequence[ModuleHooks]:
    """The hooks ``provider``'s modules add for ``db``; none for a provider without modules."""

    if isinstance(provider, ModuleHooksProvider):
        return await provider.module_hooks(db, config)
    return ()
