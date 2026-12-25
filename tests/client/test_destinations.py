"""Destination reports only show configuration that can be shared safely."""

import io
import json
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest
from click.testing import CliRunner

from apive import main
from apive.client import destinations, plugin_config
from apive.client import plugin_mcp_proxy as proxy
from apive.client.api_target import Edition, TargetConfigurationError, build_target
from apive.paths import resolve_paths

CLOUD = "https://apive.example"
LOCAL = "http://127.0.0.1:8765"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("APIVE_HOME", str(tmp_path))
    monkeypatch.setenv("APIVE_CODEX_CONFIG", str(tmp_path / "config-agent.toml"))
    monkeypatch.setattr(plugin_config, "_CONFIG_CACHE", None)
    plugin_config._target_for_configuration.cache_clear()
    for key in ("APIVE_API_URL", "APIVE_EDITION", "APIVE_API_TOKEN", "APIVE_DAEMON_SERVICE_CONFIG", "APIVE_CLI_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(destinations, "_service_status", lambda manager: {"state": "inactive"})
    monkeypatch.setattr(destinations, "_health", lambda origin, path: 200)
    monkeypatch.setattr(
        destinations,
        "discover_target",
        lambda origin, **kw: build_target(
            origin=origin,
            edition=Edition.CLOUD if origin == CLOUD else Edition.OSS,
        ),
    )


def test_each_surface_and_daemon_are_reported_without_configured_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("APIVE_API_URL", LOCAL)
    monkeypatch.setenv("APIVE_API_TOKEN", "shell-secret")
    main._write_cli_config({"active": "remote", "targets": {"remote": {"api_url": CLOUD}}})
    (tmp_path / "config-agent.toml").write_text(f'[apive]\nAPIVE_API_URL = "{CLOUD}"\nAPIVE_EDITION = "cloud"')
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text(
        json.dumps(
            {
                "env": {
                    "APIVE_API_URL": CLOUD,
                    "APIVE_API_TOKEN": "claude-secret",
                    "UNRELATED": "another-secret",
                }
            }
        )
    )
    (tmp_path / ".cursor").mkdir()
    (tmp_path / ".cursor/mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "apive": {
                        "env": {
                            "APIVE_API_URL": "https://user:password@example.com",
                            "APIVE_API_TOKEN": "cursor-secret",
                        },
                    }
                }
            }
        )
    )
    paths = resolve_paths()
    paths.device_path.write_text(json.dumps({"version": 1, "name": "Workstation", "device_id": "dev-1"}))
    paths.daemon_service_config_path.write_text(
        json.dumps(
            {
                "version": 1,
                "api_url": CLOUD,
                "edition": "cloud",
                "keyring_account": "local-account",
            }
        )
    )
    monkeypatch.setattr(
        destinations.DaemonCredentialStore, "environment", lambda self: {"APIVE_API_TOKEN": "keyring-secret"}
    )
    result = CliRunner().invoke(main.cli, ["destinations", "--json"])
    assert result.exit_code == 0, result.output
    assert not any(value in result.output for value in ("secret", "password", "local-account"))
    report = json.loads(result.output)
    assert report["local"]["origin"] == LOCAL and report["local"]["health"] == 200
    assert report["daemon"]["auth"] == "keyring" and report["daemon"]["device_name"] == "Workstation"
    assert report["cli"]["active"] == "remote" and report["cli"]["targets"] == ["remote"]
    assert report["agents"]["claude"]["token_configured"]
    assert report["agents"]["cursor"]["origin"] is None
    assert len(report["notices"]) == 3


@pytest.mark.parametrize("source", ["environment", "codex_config", "local_default"])
def test_mcp_resolves_the_same_configuration_as_the_plugin(source, tmp_path, monkeypatch):
    if source != "local_default":
        (tmp_path / "config-agent.toml").write_text(
            f'[apive]\nAPIVE_API_URL = "{CLOUD}"\nAPIVE_EDITION = "cloud"\nAPIVE_API_TOKEN = "agent-secret"'
        )
    if source == "environment":
        monkeypatch.setenv("APIVE_API_URL", LOCAL)
        monkeypatch.setenv("APIVE_EDITION", "oss")
    result = CliRunner().invoke(main.cli, ["mcp", "status", "--json"])
    assert result.exit_code == 0 and "agent-secret" not in result.output
    report = json.loads(result.output)
    assert report["source"] == source
    assert report["origin"] == plugin_config.configured_target().origin
    assert report["token_configured"] is (source == "codex_config")
    assert report["capability"] == "ok" and report["health"] == 200
    assert report["listChanged"] is False and "new agent session" in report["session"]
    assert report["expected_tools"] == ("cloud (core + memory)" if source == "codex_config" else "core (5 tools)")


@pytest.mark.parametrize("origin,action", [(LOCAL, "apive web start"), (CLOUD, "APIVE_API_TOKEN")])
def test_unreachable_discovery_names_the_configured_target(monkeypatch, origin, action):
    monkeypatch.setenv("APIVE_API_URL", origin)

    def unavailable(url, **kwargs):
        raise TargetConfigurationError("apive_capability_unavailable")

    monkeypatch.setattr(plugin_config, "discover_target", unavailable)
    assert proxy._listed_tools() == proxy.TOOLS
    failure = proxy._call_tool("list_workspaces", {})
    assert origin in failure["error"] and action in failure["next_step"]
    error = proxy.unavailable_error(URLError("refused"), origin=origin)
    assert action in error.next_step


@pytest.mark.parametrize("code", ["resource_guard_blocked", "safe_mode_active"])
def test_diagnostic_503_message_is_preserved(code):
    body = json.dumps({"detail": {"code": code, "message": "Use read-only mode."}}).encode()
    response = HTTPError(LOCAL, 503, "unavailable", hdrs=None, fp=io.BytesIO(body))
    assert proxy.http_tool_error(response).payload() == {"error": "Use read-only mode."}


def test_setup_discloses_independent_running_server(monkeypatch, capsys):
    import click

    monkeypatch.setattr(destinations, "running_web_origin", lambda config: LOCAL)
    monkeypatch.setattr(click, "confirm", lambda *args, **kwargs: True)
    main._confirm_setup_target(
        origin=CLOUD, daemon_origin=None, active_name="", saved_name="cloud", targets={}, config=main.load_config()
    )
    message = capsys.readouterr().err
    assert LOCAL in message and "MCP settings untouched" in message
