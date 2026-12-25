"""Every installed client makes the same storage decision before any files exist."""

import json
import runpy
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from apive import main
from apive.client.workspace_bindings import workspace_bindings_path
from apive.config import load_config
from apive.llm.failure_trace import local_failure_trace_sink_from_env
from apive.local_agent.service import DaemonServicePaths
from apive.paths import resolve_paths

ROOT = Path(__file__).resolve().parents[1]
COPIES = (
    ROOT / "packages/apive-mcp/src/apive_workspace_bindings.py",
    ROOT / "integrations/codex/apive-memory/scripts/apive_workspace_bindings.py",
    ROOT / "integrations/claude-code/apive-memory/scripts/apive_workspace_bindings.py",
)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    for key in (
        "APIVE_HOME",
        "APIVE_BASE_DIR",
        "APIVE_WORKSPACE_BINDINGS_FILE",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_RUNTIME_DIR",
        "XDG_STATE_HOME",
        "APIVE_STORAGE_DB_PATH",
        "APIVE_STORAGE_CHROMA_PATH",
        "APIVE_STORAGE_DOCS_PATH",
        "APIVE_LLM_FAILURE_TRACE_DIR",
        "APIVE_DAEMON_SERVICE_CONFIG",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize(
    "platform,folder",
    [
        ("darwin", "Library/Application Support/Apive"),
        ("linux", ".config/apive"),
        ("win32", "AppData/Local/Apive/config"),
    ],
)
@pytest.mark.parametrize("source", ["platform_default", "legacy_home", "APIVE_BASE_DIR", "APIVE_HOME", "override"])
def test_binding_parity_in_all_distributions(monkeypatch, tmp_path, platform, folder, source):
    readers = [workspace_bindings_path, *(runpy.run_path(str(p))["workspace_bindings_path"] for p in COPIES)]
    monkeypatch.setattr(sys, "platform", platform)
    expected = tmp_path / folder / "workspace-bindings.json"
    if source != "platform_default":
        (tmp_path / ".apive").mkdir()
        expected = tmp_path / ".apive/workspace-bindings.json"
    if source in {"APIVE_BASE_DIR", "APIVE_HOME", "override"}:
        monkeypatch.setenv("APIVE_BASE_DIR", str(tmp_path / "base"))
        expected = tmp_path / "base/workspace-bindings.json"
    if source in {"APIVE_HOME", "override"}:
        monkeypatch.setenv("APIVE_HOME", str(tmp_path / "portable"))
        expected = tmp_path / "portable/workspace-bindings.json"
    if source == "override":
        expected = tmp_path / "other.json"
        monkeypatch.setenv("APIVE_WORKSPACE_BINDINGS_FILE", str(expected))
    paths = resolve_paths()
    assert paths.source == ("APIVE_HOME" if source == "override" else source)
    assert paths.workspace_bindings_path == expected
    assert all(reader() == expected for reader in readers)
    assert not expected.exists()


def test_linux_roles_and_reading_native_config_without_legacy_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    for role in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{role}_HOME", str(tmp_path / role))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    assert resolve_paths().runtime_dir == tmp_path / "STATE/apive"
    (tmp_path / "run").mkdir()
    paths = resolve_paths()
    assert paths.runtime_dir == tmp_path / "run/apive"
    assert paths.cache_dir == tmp_path / "CACHE/apive"
    assert paths.data_dir == tmp_path / "DATA/apive"
    assert paths.config_dir == tmp_path / "CONFIG/apive"
    assert paths.logs_dir == tmp_path / "STATE/apive/logs"
    assert paths.workspace_bindings_path == workspace_bindings_path()
    assert DaemonServicePaths.for_home(tmp_path).config == paths.daemon_service_config_path
    paths.config_dir.mkdir(parents=True)
    paths.config_path.write_text('[storage]\ndb_path = "custom/apive.db"\n')
    assert load_config().storage.db_path == str(paths.data_dir / "custom/apive.db")
    monkeypatch.setenv("APIVE_LLM_FAILURE_CAPTURE_ENABLED", "1")
    sink = local_failure_trace_sink_from_env()
    assert Path(sink.write("test", b"{}")).parent == paths.logs_dir / "llm-failure-traces"
    main._write_cli_config({"targets": {}})
    assert paths.cli_config_path.exists()
    assert not (tmp_path / ".apive").exists()


def test_per_file_overrides_are_reported_and_applied(tmp_path, monkeypatch):
    variables = {
        "APIVE_STORAGE_DB_PATH": "db_path",
        "APIVE_STORAGE_CHROMA_PATH": "chroma_path",
        "APIVE_STORAGE_DOCS_PATH": "docs_path",
        "APIVE_CLI_CONFIG": "cli_config_path",
        "APIVE_DAEMON_SERVICE_CONFIG": "daemon_service_config_path",
        "APIVE_LOCAL_AGENT_STATE": "local_agent_state_path",
        "APIVE_LOCAL_AGENT_LOCK": "local_agent_lock_path",
        "APIVE_SECRET_KEY_FILE": "secret_key_path",
        "APIVE_WORKSPACE_BINDINGS_FILE": "workspace_bindings_path",
        "APIVE_LLM_FAILURE_TRACE_DIR": "llm_failure_trace_dir",
    }
    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "portable"))
    for variable, field in variables.items():
        monkeypatch.setenv(variable, str(tmp_path / field))
    result = CliRunner().invoke(main.cli, ["paths", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["source"] == "APIVE_HOME"
    for field in variables.values():
        assert report[field] == {"path": str(tmp_path / field), "exists": False}
    assert main._local_agent_state_path() == tmp_path / "local_agent_state_path"
    assert main._local_agent_lock_path() == tmp_path / "local_agent_lock_path"
    assert main._cli_config_path() == tmp_path / "cli_config_path"
    assert not (tmp_path / "portable").exists()


def test_storage_overrides_are_relative_to_data_root(tmp_path, monkeypatch):
    monkeypatch.setenv("APIVE_HOME", str(tmp_path))
    monkeypatch.setenv("APIVE_STORAGE_DB_PATH", "override.db")
    (tmp_path / "config.toml").write_text('[storage]\ndb_path = "other.db"')
    assert Path(load_config().storage.db_path) == resolve_paths().db_path == tmp_path / "override.db"


def test_explicit_config_path_and_toml_storage_are_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("APIVE_HOME", str(tmp_path / "data"))
    config = tmp_path / "external.toml"
    config.write_text('[storage]\ndocs_path = "raw"\n')
    result = CliRunner().invoke(main.cli, ["--config", str(config), "paths", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["config_path"] == {"path": str(config), "exists": True}
    assert report["docs_path"] == {"path": str(tmp_path / "data/raw"), "exists": False}
