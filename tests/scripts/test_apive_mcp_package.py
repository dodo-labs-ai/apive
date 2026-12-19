"""The apive-mcp distribution serves the plugins' memory tools on Python alone, and server.json lists it."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from apive.client import plugin_mcp_proxy
ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "packages" / "apive-mcp"


def _rpc(lines: list[dict], binary: str | None) -> list[dict]:
    # -S keeps site-packages out of reach, so the server cannot lean on the apive package.
    completed = subprocess.run(
        [binary] if binary else [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import apive_mcp; sys.exit(apive_mcp.main())",
            str(PACKAGE / "src"),
        ],
        input="".join(json.dumps(line) + "\n" for line in lines),
        capture_output=True,
        text=True,
        env={**os.environ, "APIVE_API_URL": "http://127.0.0.1:9"},
        timeout=60,
        check=True,
    )
    return [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]


# Packaging CI supplies the entry point from an isolated minimum-version environment.
_INSTALLED = os.environ.get("APIVE_TEST_MCP_BIN")


@pytest.mark.parametrize("binary", [pytest.param(None, id="source")] + (
    [pytest.param(_INSTALLED, id="installed")] if _INSTALLED else []
))
def test_apive_mcp_serves_the_plugin_tools_without_the_apive_package(binary):
    responses = _rpc(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ],
        binary,
    )

    by_id = {response["id"]: response for response in responses}
    assert by_id[1]["result"]["serverInfo"]["name"] == plugin_mcp_proxy.SERVER_NAME
    assert [tool["name"] for tool in by_id[2]["result"]["tools"]] == [
        tool["name"] for tool in plugin_mcp_proxy.TOOLS
    ]


def test_apive_mcp_has_no_dependencies_and_shares_the_apive_version():
    apive = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    mcp = tomllib.loads((PACKAGE / "pyproject.toml").read_text())["project"]

    assert mcp["dependencies"] == []
    assert mcp["version"] == apive["version"]
    assert mcp["scripts"] == {"apive-mcp": "apive_mcp:main"}


def test_server_json_names_the_apive_mcp_release():
    server = json.loads((ROOT / "server.json").read_text())
    mcp = tomllib.loads((PACKAGE / "pyproject.toml").read_text())["project"]
    readme = (PACKAGE / "README.md").read_text()

    (package,) = server["packages"]
    assert package["registryType"] == "pypi"
    assert package["identifier"] == mcp["name"]
    assert server["version"] == package["version"] == mcp["version"]
    assert "packageArguments" not in package
    assert re.search(rf"mcp-name: {re.escape(server['name'])}(?=\s|-->|$)", readme)
    assert len(server["description"]) <= 100

    configuration = (ROOT / "src" / "apive" / "client" / "plugin_config.py").read_text()
    for variable in package["environmentVariables"]:
        assert f'"{variable["name"]}"' in configuration
