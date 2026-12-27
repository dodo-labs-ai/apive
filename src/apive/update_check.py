"""Release discovery shared by the CLI, collector and local admin server."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import httpx
from packaging.version import Version

from apive.local_agent.upgrade import InstallEnvironment
from apive.paths import resolve_paths
from apive.private_file import atomic_write
from apive.release import UNINSTALLED_VERSION

UPDATE_CHECK_DISABLE_ENV = "APIVE_NO_UPDATE_CHECK"
UPDATE_CHECK_TTL_SECONDS = 86_400
UPDATE_CHECK_RETRY_BACKOFF_SECONDS = 3_600
PASSIVE_TIMEOUT = httpx.Timeout(3.0, connect=1.5)
EXPLICIT_TIMEOUT = httpx.Timeout(10.0, connect=3.0)
PYPI_JSON_URL = "https://pypi.org/pypi/{package}/json"
RELEASE_NOTES_URL_TEMPLATE = "https://github.com/dodo-labs-ai/apive/releases/tag/apive-v{version}"
_PACKAGES = ("apive", "apive-collector")


def update_check_disabled() -> bool:
    return os.getenv(UPDATE_CHECK_DISABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class ReleaseCache:
    package: str
    checked_at: str
    latest_stable: str | None
    latest_prerelease: str | None
    schema_version: int = 1

    def fresh(self) -> bool:
        age = time.time() - datetime.fromisoformat(self.checked_at).timestamp()
        return 0 <= age < UPDATE_CHECK_TTL_SECONDS


@dataclass(frozen=True, slots=True)
class UpdateAvailability:
    package: str
    current_version: str
    latest_version: str | None
    latest_stable: str | None
    latest_prerelease: str | None
    channel: Literal["stable", "prerelease"]
    update_available: bool
    checked_at: str | None
    release_notes_url: str | None


def _cache_path(package: str) -> Path:
    if package not in _PACKAGES:
        raise ValueError("Unknown package")
    return resolve_paths().cache_dir / f"update-check-{package}.json"


def read_cache(package: str) -> ReleaseCache | None:
    try:
        data = json.loads(_cache_path(package).read_text(encoding="utf-8"))
        if type(data["schema_version"]) is not int or data["schema_version"] != 1 or data["package"] != package:
            return None
        cache = ReleaseCache(**data)
        if datetime.fromisoformat(cache.checked_at).tzinfo is None:
            return None
        for value in (cache.latest_stable, cache.latest_prerelease):
            if value is not None and (
                not isinstance(value, str) or str(Version(value)) != value or Version(value).is_devrelease
            ):
                return None
        if cache.latest_stable and Version(cache.latest_stable).is_prerelease:
            return None
        return cache
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None


def resolve_pypi_releases(data: dict) -> set[Version]:
    """Retain all installable versions for exact pins as well as channel maxima."""
    if not isinstance(data, dict) or not isinstance(data.get("releases"), dict):
        raise ValueError("Invalid release response from PyPI.")
    versions = set()
    for key, artifacts in data["releases"].items():
        try:
            version = Version(key)
        except (TypeError, ValueError):
            continue
        if (
            not version.is_devrelease
            and isinstance(artifacts, list)
            and any(isinstance(file, dict) and file.get("yanked") is not True for file in artifacts)
        ):
            versions.add(version)
    return versions


def fetch_releases(package: str, *, timeout: httpx.Timeout = EXPLICIT_TIMEOUT) -> tuple[ReleaseCache, set[Version]]:
    path = _cache_path(package)
    response = httpx.get(PYPI_JSON_URL.format(package=package), timeout=timeout)
    response.raise_for_status()
    versions = resolve_pypi_releases(response.json())
    if not versions:
        raise ValueError(f"No installable releases found for {package}.")
    stable = max((v for v in versions if not v.is_prerelease), default=None)
    cache = ReleaseCache(
        package, datetime.now(timezone.utc).isoformat(), str(stable) if stable else None, str(max(versions))
    )
    try:
        atomic_write(path, json.dumps(asdict(cache)).encode())
    except OSError:
        pass  # A read-only cache must not prevent an explicit update.
    return cache, versions


def evaluate_update_availability(package: str, current_version: str, cache: ReleaseCache | None) -> UpdateAvailability:
    try:
        current = Version(current_version)
    except ValueError:
        current = None
    stable = cache.latest_stable if cache else None
    newest = cache.latest_prerelease if cache else None
    target = newest if current and current.is_prerelease else stable
    return UpdateAvailability(
        package,
        current_version,
        target,
        stable,
        newest,
        "prerelease" if target and Version(target).is_prerelease else "stable",
        bool(current and current_version != UNINSTALLED_VERSION and target and Version(target) > current),
        cache.checked_at if cache else None,
        RELEASE_NOTES_URL_TEMPLATE.format(version=target) if target else None,
    )


def docker_update_command(version: str | None = None) -> str:
    tag = str(Version(version)) if version is not None else "<VERSION>"
    return f"git fetch origin --tags && git checkout apive-v{tag} && docker compose up -d"


def recommended_update_command(env: InstallEnvironment, avail: UpdateAvailability) -> str | None:
    if not avail.update_available or not avail.latest_version:
        return None
    if env.kind in ("uv_tool", "pipx"):
        return "apive update --pre" if avail.channel == "prerelease" else "apive update"
    if env.kind == "docker":
        return docker_update_command(avail.latest_version)
    return None


def _reserve_attempt(package: str) -> str | None:
    stamp = _cache_path(package).with_name(f".update-check-{package}.attempt")
    try:
        age = time.time() - stamp.stat().st_mtime
        if 0 <= age < UPDATE_CHECK_RETRY_BACKOFF_SECONDS:
            return None
    except FileNotFoundError:
        pass
    ticket = str(time.time_ns())
    atomic_write(stamp, ticket.encode())
    return ticket


def refresh_if_stale(package: str, *, reserved: bool = False) -> int:
    """Return the delay until the server should check again."""
    if update_check_disabled():
        return UPDATE_CHECK_TTL_SECONDS
    try:
        cache = read_cache(package)
        if cache and cache.fresh():
            return max(
                1, int(datetime.fromisoformat(cache.checked_at).timestamp() + UPDATE_CHECK_TTL_SECONDS - time.time())
            )
        if not reserved and not _reserve_attempt(package):
            return UPDATE_CHECK_RETRY_BACKOFF_SECONDS
        fetch_releases(package, timeout=PASSIVE_TIMEOUT)
    except (OSError, httpx.HTTPError, httpx.InvalidURL, ValueError):
        return UPDATE_CHECK_RETRY_BACKOFF_SECONDS
    return UPDATE_CHECK_TTL_SECONDS


def spawn_refresh(package: str) -> None:
    if update_check_disabled():
        return
    try:
        if not _reserve_attempt(package):
            return
        options = (
            {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
            if sys.platform == "win32"
            else {"start_new_session": True}
        )
        subprocess.Popen(
            [sys.executable, "-I", "-m", "apive.update_check", "--refresh", "--package", package],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "_APIVE_REFRESH_RESERVED": "1"},
            **options,
        )
    except OSError:
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", required=True)
    parser.add_argument("--package", choices=_PACKAGES, required=True)
    refresh_if_stale(parser.parse_args().package, reserved=os.getenv("_APIVE_REFRESH_RESERVED") == "1")
