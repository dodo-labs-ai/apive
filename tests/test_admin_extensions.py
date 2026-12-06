"""The admin app includes the routers its extensions build (OSS ADR 0062)."""

from __future__ import annotations

from fastapi import APIRouter

from apive.config import AppConfig
from apive.server.admin_api import create_admin_app
from apive.server.extensions import AdminRouterDeps
from apive.server.memory_api import build_memory_routers

MEMORY_PREFIXES = ("/api/v1/memory-reviews", "/api/v1/entities", "/api/v1/relation-discovery")


async def _no_search_engine(request, db, config):
    raise AssertionError("no request is served")


def _paths(app) -> set[str]:
    return {route.path for route in app.routes}


def test_an_app_without_extensions_serves_search_and_no_memory_routes() -> None:
    paths = _paths(create_admin_app(config=AppConfig(), extensions=()))

    assert "/api/v1/memories/search" in paths
    assert {path for path in paths if path.startswith("/api/v1/memories")} == {"/api/v1/memories/search"}
    assert not any(path.startswith(MEMORY_PREFIXES) for path in paths)
    assert "/api/v1/passages/{passage_id}/resource" in paths
    # The online overview reads the events every agent publishes; the offline
    # evaluation replays Memory derivation and comes with the Memory routers.
    evaluation = {path for path in paths if path.startswith("/api/v1/agent-evaluations")}
    assert evaluation == {"/api/v1/agent-evaluations/online-overview"}


def test_the_default_app_includes_the_memory_routers() -> None:
    default = _paths(create_admin_app(config=AppConfig()))
    explicit = _paths(create_admin_app(config=AppConfig(), extensions=(build_memory_routers,)))
    memory = {route.path for router in build_memory_routers(AdminRouterDeps(get_search_engine=_no_search_engine)) for route in router.routes}

    assert default == explicit
    assert memory <= default
    assert "/api/v1/memories/{memory_id}" in memory
    assert {"/api/v1/agent-evaluations/runs", "/api/v1/agent-evaluations/derivation-cases/seed"} <= memory


def test_a_factory_is_called_with_the_apps_search_engine() -> None:
    seen: list[AdminRouterDeps] = []

    def build(deps: AdminRouterDeps) -> list[APIRouter]:
        seen.append(deps)
        router = APIRouter(prefix="/api/v1/extra")

        @router.get("/ping")
        async def ping() -> dict[str, str]:
            return {"ok": "yes"}

        return [router]

    app = create_admin_app(config=AppConfig(), extensions=(build,))

    assert "/api/v1/extra/ping" in _paths(app)
    [deps] = seen
    assert callable(deps.get_search_engine)
