"""The installable collector runs a device job without the server dependency graph."""

import os
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "packages/apive-collector"


def test_collector_dependency_boundary():
    project = tomllib.loads((PACKAGE / "pyproject.toml").read_text())["project"]
    server = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["version"] == server["version"]
    assert project["optional-dependencies"]["browser"] == server["optional-dependencies"]["browser"]
    excluded = {
        "chromadb",
        "apscheduler",
        "aiosqlite",
        "fastapi",
        "uvicorn",
        "litellm",
        "anthropic",
        "playwright",
        "browser_cookie3",
        "tiktoken",
    }
    assert not any(dep.startswith(tuple(excluded)) for dep in project["dependencies"])
    assert set(project["dependencies"]) <= set(server["dependencies"])


def test_isolated_collector_wheel_and_sdist(tmp_path):
    env = {
        key: value for key, value in os.environ.items() if not key.startswith(("APIVE_", "PYTHONPATH", "VIRTUAL_ENV"))
    }
    env.update(APIVE_SERVICE_NAMESPACE="collector-test", APIVE_HOME=str(tmp_path / "home"), HOME=str(tmp_path))

    def run(*args, expected=0):
        result = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=180)
        assert result.returncode == expected, (args, result.stdout, result.stderr)
        return result.stdout + result.stderr

    run("uv", "build", "--wheel", PACKAGE, "--out-dir", "direct")
    run("uv", "build", "--sdist", PACKAGE, "--out-dir", "dist")
    with tarfile.open(next((tmp_path / "dist").glob("*.tar.gz"))) as archive:
        archive.extractall(tmp_path / "unpacked", filter="data")
    run("uv", "build", "--wheel", next((tmp_path / "unpacked").iterdir()), "--out-dir", "rebuilt")
    wheel = next((tmp_path / "rebuilt").glob("*.whl"))
    with zipfile.ZipFile(wheel) as archive, zipfile.ZipFile(next((tmp_path / "direct").glob("*.whl"))) as direct:
        assert set(archive.namelist()) == set(direct.namelist())
        assert "apive/main.py" in archive.namelist()
        for name in archive.namelist():
            assert not any(part in name for part in ("web_assets", "__pycache__", ".pyc"))
            if name.startswith("apive/"):
                assert archive.read(name) == direct.read(name)
    run("uv", "venv", "--python", sys.executable, "venv")
    binary = tmp_path / "venv" / ("Scripts" if os.name == "nt" else "bin")
    python = binary / ("python.exe" if os.name == "nt" else "python")
    run("uv", "pip", "install", "--python", python, wheel)
    run(binary / ("apive-collector.exe" if os.name == "nt" else "apive-collector"), "--help")
    cli = binary / ("apive.exe" if os.name == "nt" else "apive")
    for command in ("--help", "paths --json", "target list", "adapter list", "config show", "uninstall --yes"):
        output = run(cli, *command.split())
        if command == "config show":
            assert "not applicable (slim apive-collector installation)" in output
    for command in (
        "init",
        "web",
        "web install",
        "api",
        "sync",
        "maintenance reindex",
        "backup list",
        "backup create",
        "backup export",
        "restore",
        "reindex",
        "eval online-report",
        "eval purge-runtime-events",
        "doctor",
    ):
        output = run(cli, *command.split(), expected=1)
        assert "full `apive` server package" in output and "Traceback" not in output
    run(python, "-I", "-c", ACQUISITION)


ACQUISITION = """
import asyncio
from datetime import datetime, timezone
from importlib import metadata, util
import httpx
from apive.local_agent.acquisition_daemon import acquire_document_source
from apive.local_agent.document_acquisition import AcquisitionError, AcquisitionRequests
from apive.models import ContentItem, RawContent
from apive.release import installed_version

assert installed_version() == metadata.version("apive-collector")
assert not any(util.find_spec(name) for name in ("litellm", "chromadb", "fastapi", "playwright", "aiosqlite"))

class Gene:
    def __init__(self, error):
        self.error = error

    async def authenticate(self): pass
    async def close(self): pass
    @classmethod
    def lists_scope(cls, config): return False

    async def discover(self, since):
        yield ContentItem("doc", "Test", "https://example.org", datetime.now(timezone.utc))

    async def fetch(self, item):
        if self.error:
            raise self.error
        return RawContent(item, b"test", "text/plain")

class Transport:
    async def submit_manifest(self, manifest): return AcquisitionRequests()
    async def stored_extras(self, item_ids): return {}
    async def held_bodies(self, bodies): return []
    async def upload_input(self, package, body):
        self.failure = package.failure
        assert body == (None if package.failure else b"test")

async def check(exc, transient):
    transport = Transport()
    result = await acquire_document_source({}, open_gene=lambda config: Gene(exc), transport=transport,
                                           sleep=lambda delay: asyncio.sleep(0))
    assert result.uploaded == result.discovered == 1 and result.failed == int(exc is not None)
    if exc:
        assert transport.failure == AcquisitionError.from_exception(exc)
        assert transport.failure.transient is transient

asyncio.run(check(None, None))
asyncio.run(check(httpx.TimeoutException("t"), True))
for status in (401, 503):
    request = httpx.Request("GET", "https://example.org")
    asyncio.run(check(httpx.HTTPStatusError("error", request=request, response=httpx.Response(status)), status == 503))
"""
