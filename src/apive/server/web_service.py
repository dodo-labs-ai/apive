"""Manage the local loopback web service independently of device collection."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, TYPE_CHECKING

import httpx

from apive.paths import resolve_paths
from apive.private_file import atomic_write
from apive.server.web_ui import resolve_web_assets_dir
from apive.service.user_service import (
    UserLaunchSpec,
    UserServiceAdapter,
    UserServiceDefinition,
    UserServiceError as WebServiceError,
    native_adapter,
)

if TYPE_CHECKING:
    from apive.config import AppConfig
    from apive.storage.recovery_points import DataRootLock

HOST = "127.0.0.1"


def _wait_for_health(
    port: int,
    lock: DataRootLock,
    timeout: float = 20,
    *,
    expected_release: str | None = None,
    require_database_ok: bool = False,
) -> dict[str, Any] | None:
    observed = None
    deadline = time.monotonic() + timeout
    with httpx.Client(trust_env=False) as client:
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                response = client.get(f"http://{HOST}:{port}/api/v1/health", timeout=min(remaining, 1))
                if response.status_code == 200:
                    probe = lock.probe()
                    owner = probe.owner or {}
                    if owner.get("release") and owner["release"] != expected_release:
                        observed = owner["release"]
                    if (
                        probe.locked_exclusively
                        and owner.get("role") == "web"
                        and owner.get("url") == f"http://{HOST}:{port}"
                    ):
                        payload = response.json() if require_database_ok else None
                        if (expected_release is None or owner.get("release") == expected_release) and (
                            not require_database_ok or payload.get("database", {}).get("status") == "ok"
                        ):
                            return payload
            except (httpx.HTTPError, ValueError, AttributeError):
                pass
            time.sleep(min(remaining, 0.25))
    detail = f" Expected release {expected_release}, observed {observed}." if expected_release and observed else ""
    raise WebServiceError(f"Apive did not become healthy on port {port}.{detail} Run `apive web logs`.")


class WebServiceManager:
    """Manage a local web registration, retaining its settings after unregister."""

    def __init__(self, *, adapter: UserServiceAdapter, path: Path) -> None:
        self.adapter = adapter
        self.path = path

    @classmethod
    def current(cls) -> WebServiceManager:
        paths = resolve_paths()
        definition = UserServiceDefinition.named(
            "web", "Apive local web server", paths.logs_dir / "web.stdout.log", paths.logs_dir / "web.stderr.log"
        )
        return cls(adapter=native_adapter(definition), path=paths.web_service_config_path)

    def installed(self) -> bool:
        return self.adapter.unit_path.exists()

    def install(self, *, executable: str, config: AppConfig, port: int, key_storage: str = "auto") -> dict[str, Any]:
        from apive.sources.secrets import web_key_storage
        from apive.storage.recovery_points import RecoveryPoints

        resolve_web_assets_dir()
        if not 1 <= port <= 65535:
            raise WebServiceError("Use a port from 1 to 65535.")
        lock = RecoveryPoints.for_config(config).lock()
        probe = lock.probe()
        if probe.locked_shared or probe.locked_exclusively:
            status = self.adapter.status()
            owner = probe.owner or {}
            if (
                not status["running"]
                or owner.get("role") != "web"
                or (status.get("pid") and status["pid"] != owner.get("pid"))
            ):
                raise WebServiceError("Stop the process using this data root before installing the web service.")
        launch = UserLaunchSpec.for_executable(executable, arguments=("web", "--host", HOST, "--port", str(port)))
        launch.overrides["APIVE_SECRET_KEY_STORAGE"] = web_key_storage(key_storage, for_service=True)
        previous = self.path.read_bytes() if self.path.exists() else None
        snapshot = self.adapter.snapshot()
        settings = {"version": 1, "host": HOST, "port": port, "data_root": str(config.base_dir)}
        atomic_write(self.path, (json.dumps(settings, indent=2) + "\n").encode())
        try:
            self.adapter.apply(launch)
            _wait_for_health(port, lock)
            return self.status()
        except BaseException as failure:
            try:
                if previous is None:
                    self.path.unlink(missing_ok=True)
                else:
                    atomic_write(self.path, previous)
                self.adapter.restore(snapshot)
            except Exception as rollback:
                raise WebServiceError(
                    f"Web installation failed ({failure}). Rollback failed ({rollback})."
                ) from rollback
            raise

    def unregister(self) -> dict[str, Any]:
        self.adapter.uninstall()
        return {**self.adapter.status(), "configured": self.path.exists()}

    def uninstall(self) -> dict[str, Any]:
        self.adapter.uninstall()
        self.path.unlink(missing_ok=True)
        return self.status()

    def status(self) -> dict[str, Any]:
        payload = self.adapter.status()
        payload["configured"] = self.path.exists()
        if payload["configured"]:
            try:
                settings = json.loads(self.path.read_text(encoding="utf-8"))
                if (
                    not isinstance(settings, dict)
                    or settings.get("version") != 1
                    or settings.get("host") != HOST
                    or type(settings.get("port")) is not int
                    or not 1 <= settings["port"] <= 65535
                ):
                    raise ValueError
                payload.update(host=HOST, port=settings["port"], data_root=settings["data_root"])
            except (KeyError, ValueError, OSError) as exc:
                raise WebServiceError(f"Invalid web service settings at {self.path}. Run `apive web install`.") from exc
        return payload

    def start(self) -> dict[str, Any]:
        self.adapter.start()
        return self.status()

    def stop(self) -> dict[str, Any]:
        self.adapter.stop()
        return self.status()

    def restart(self) -> dict[str, Any]:
        self.adapter.restart()
        return self.status()

    def logs(self, *, lines: int, follow: bool) -> int:
        return self.adapter.logs(lines=lines, follow=follow)
