"""Release selection, passive refresh and local cache isolation."""

import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from apive import update_check as checks
from apive.local_agent.upgrade import InstallEnvironment
from apive.paths import resolve_paths
from apive.private_file import atomic_write


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("APIVE_NO_UPDATE_CHECK", raising=False)
    return resolve_paths().cache_dir


@pytest.fixture
def cache():
    return checks.ReleaseCache("apive", datetime.now(timezone.utc).isoformat(), "0.6.1", "0.7.0b2")


def test_release_selection_and_private_cache(monkeypatch, home):
    releases = {
        "bad": [{}],
        "1.0": [],
        "1.1": [{"yanked": True}],
        "1.2.dev3": [{}],
        "0.6.1": [{"yanked": True}, {"yanked": False}],
        "0.7.0b2": [{}],
    }

    def get(url, timeout):
        assert timeout == checks.EXPLICIT_TIMEOUT and url == "https://pypi.org/pypi/apive/json"
        return httpx.Response(200, json={"releases": releases}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    cache, releases_seen = checks.fetch_releases("apive")
    assert {str(v) for v in releases_seen} == {"0.6.1", "0.7.0b2"}
    assert (cache.latest_stable, cache.latest_prerelease) == ("0.6.1", "0.7.0b2")
    assert checks.read_cache("apive") == cache
    assert checks.read_cache("apive-collector") is None
    assert (home / "update-check-apive.json").stat().st_mode & 0o777 == 0o600
    releases["0.7.0"] = [{}]
    newer, _ = checks.fetch_releases("apive")
    assert newer.latest_stable == newer.latest_prerelease == "0.7.0"


@pytest.mark.parametrize(
    "current, expected, available",
    [
        ("0.6.0", "0.6.1", True),
        ("0.6.1", "0.6.1", False),
        ("0.7.0b1", "0.7.0b2", True),
        ("0.7.0b2", "0.7.0b2", False),
        ("0.0.0", "0.6.1", False),
        ("broken", "0.6.1", False),
    ],
)
def test_channels_and_commands(cache, current, expected, available):
    status = checks.evaluate_update_availability("apive", current, cache)
    assert (status.latest_version, status.update_available) == (expected, available)
    assert status.channel == ("prerelease" if "b" in expected else "stable")
    for kind in ("uv_tool", "pipx", "docker", "editable_checkout", "uvx_cache", "unknown"):
        command = checks.recommended_update_command(InstallEnvironment(kind, "apive"), status)
        if not available or kind in ("editable_checkout", "uvx_cache", "unknown"):
            assert command is None
        elif kind == "docker":
            assert command == f"git fetch origin --tags && git checkout apive-v{expected} && docker compose up -d"
        else:
            assert command == ("apive update --pre" if "b" in expected else "apive update")
    promoted = checks.evaluate_update_availability("apive", "0.7.0b1", replace(cache, latest_prerelease="0.7.0"))
    assert promoted.update_available and promoted.channel == "stable"
    with pytest.raises(ValueError):
        checks.docker_update_command("0.7.0 && echo injected")


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {"schema_version": 2},
        {"checked_at": "bad"},
        {"latest_stable": []},
        {"latest_prerelease": "invalid"},
        {"package": "apive-collector"},
    ],
)
def test_corrupt_cache_ignored(home, cache, bad):
    atomic_write(home / "update-check-apive.json", b"{" if bad is None else json.dumps(asdict(cache) | bad).encode())
    assert checks.read_cache("apive") is None


def test_passive_ttl_and_offline_backoff(home, cache, monkeypatch):
    calls = []

    def offline(url, timeout):
        calls.append(timeout)
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "get", offline)
    path = home / "update-check-apive.json"
    atomic_write(path, json.dumps(asdict(cache)).encode())
    checks.refresh_if_stale("apive")
    assert not calls
    stale = replace(cache, checked_at=(datetime.now(timezone.utc) - timedelta(hours=24)).isoformat())
    atomic_write(path, json.dumps(asdict(stale)).encode())
    for value in ("1", "TRUE", "yes", "On"):
        monkeypatch.setenv("APIVE_NO_UPDATE_CHECK", value)
        checks.refresh_if_stale("apive")
        checks.spawn_refresh("apive")
    stamp = home / ".update-check-apive.attempt"
    assert not calls and not stamp.exists()
    monkeypatch.delenv("APIVE_NO_UPDATE_CHECK")
    for _ in range(2):
        assert checks.refresh_if_stale("apive") == 3600
    assert calls == [checks.PASSIVE_TIMEOUT]
    assert stamp.exists() and checks.read_cache("apive") == stale
    os.utime(stamp, (0, 0))
    checks.refresh_if_stale("apive")
    assert calls == [checks.PASSIVE_TIMEOUT] * 2


def test_isolated_refresh_never_imports_a_package_from_cwd(tmp_path, home, cache):
    shadow = tmp_path / "apive"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("from pathlib import Path\nPath('executed').touch()\n")
    atomic_write(home / "update-check-apive.json", json.dumps(asdict(cache)).encode())
    result = subprocess.run(
        [sys.executable, "-I", "-m", "apive.update_check", "--refresh", "--package", "apive"],
        cwd=tmp_path,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0 and not result.stdout and not result.stderr
    assert not (tmp_path / "executed").exists()
