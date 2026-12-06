"""Router factories that add a module's routes to the admin app (OSS ADR 0062).

``create_admin_app`` builds the core routers and then calls each factory it is
given with the app's dependencies, and includes the routers it returns. The
request dependencies a route needs (database, configuration, runtime
provider, principal, workspace) are the admin API's ``Depends`` providers,
which a factory's module imports.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter

__all__ = ["AdminRouterDeps", "AdminRouterFactory"]


@dataclass(frozen=True)
class AdminRouterDeps:
    """What one admin app gives the routers a factory builds.

    ``get_search_engine(request, db, config)`` returns the app's search
    engine, built once and kept on the app's state.
    """

    get_search_engine: Callable[..., Awaitable[Any]]


AdminRouterFactory = Callable[[AdminRouterDeps], Sequence[APIRouter]]
"""Builds a module's routers for one admin app."""
