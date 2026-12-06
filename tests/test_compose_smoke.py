"""The compose smoke helper's offline checks: port bindings, waiting, the model plan and the MCP tools it expects."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import types
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "compose_smoke.py"
PLUGIN = ROOT / "integrations" / "claude-code" / "apive-memory"


def _load_script() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("compose_smoke", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


smoke = _load_script()


def _container(service: str, *bindings: tuple[str, str]) -> dict:
    return {
        "Config": {"Labels": {"com.docker.compose.service": service}},
        "NetworkSettings": {
            "Ports": {"8765/tcp": [{"HostIp": host_ip, "HostPort": port} for host_ip, port in bindings]}
        },
    }


def test_loopback_bindings_pass() -> None:
    inspected = [_container("api", ("127.0.0.1", "18765")), _container("admin-ui", ("127.0.0.1", "15174"))]

    detail = smoke.check_bindings(inspected, {"api": 18765, "admin-ui": 15174})

    assert detail == "admin-ui 127.0.0.1:15174; api 127.0.0.1:18765"


@pytest.mark.parametrize("host_ip", ["0.0.0.0", "", "::"])
def test_a_port_published_beyond_loopback_fails(host_ip: str) -> None:
    inspected = [_container("api", ("127.0.0.1", "18765"), (host_ip, "18765"))]

    with pytest.raises(smoke.CheckFailed, match="published beyond loopback"):
        smoke.check_bindings(inspected, {"api": 18765})


def test_a_service_without_its_port_fails() -> None:
    with pytest.raises(smoke.CheckFailed, match="not published: admin-ui 127.0.0.1:15174"):
        smoke.check_bindings([_container("api", ("127.0.0.1", "18765"))], {"api": 18765, "admin-ui": 15174})


def test_wait_until_gives_up_at_the_deadline() -> None:
    with pytest.raises(smoke.CheckFailed, match="the sync did not happen"):
        smoke.wait_until(lambda: None, timeout=0, interval=0, what="the sync")


def test_free_ports_are_distinct() -> None:
    ports = smoke.free_ports(2)

    assert len(set(ports)) == 2


def test_the_packaged_proxy_lists_the_expected_tools(tmp_path: Path) -> None:
    with smoke.McpSession(PLUGIN, "http://127.0.0.1:9", tmp_path / "home", timeout=30) as session:
        session.start()
        tools = {tool["name"] for tool in session.call("tools/list")["tools"]}

    assert smoke.EXPECTED_MCP_TOOLS <= tools


def test_a_revision_sync_waits_past_the_run_that_finished_before(tmp_path: Path, monkeypatch) -> None:
    runs = iter(["run-1", "run-1", "run-2"])
    monkeypatch.setattr(smoke.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(smoke, "_source", lambda _api, _source_id: {
        "sync": {"run_id": next(runs, "run-2"), "status": "success"}, "doc_count": 6,
    })
    state = smoke.State(tmp_path / "state.json")
    state.set(source_id="src-smoke", sync_run_id="run-1")

    smoke.wait_for_sync("http://api", state, timeout=5, new_run=True)

    assert state.get("sync_run_id") == "run-2"
    with pytest.raises(smoke.CheckFailed, match="no earlier sync run"):
        smoke.wait_for_sync("http://api", smoke.State(tmp_path / "fresh.json"), timeout=5, new_run=True)


def test_model_usage_totals_the_tokens_of_each_logged_call_per_model() -> None:
    def call(operation: str, model: str, prompt: int | None, completion: int | None) -> str:
        payload = {"event": "structured_llm_call", "operation": operation, "model": model}
        if prompt is not None:
            payload |= {"prompt_tokens": prompt, "completion_tokens": completion}
        return f"api-1  | 2026-10-30 INFO apive.llm.structured structured_llm_call {json.dumps(payload)}"

    haiku, luna = "openrouter/anthropic/claude-haiku-5.5", "openai/gpt-6-luna"
    lines = [
        call("derive", haiku, 1200, 300), "api-1  | unrelated", call("derive", haiku, 800, 200),
        call("support", haiku, None, None), call("expectation_judgment", luna, 500, 50),
    ]

    assert smoke.model_usage(lines) == (
        f"3 calls to {haiku}, 2000 input and 500 output tokens, 1 without reported usage (derive 2, support 1); "
        f"1 call to {luna}, 500 input and 50 output tokens (expectation_judgment 1)"
    )
    with pytest.raises(smoke.CheckFailed, match="no model call"):
        smoke.model_usage(["api-1  | unrelated"])


# -- Model plan --------------------------------------------------------------------------------

NAMED_OPTIONS = [
    "--embedding-provider", "openai_compatible",
    "--embedding-endpoint", "https://llm.example.com/v1",
    "--embedding-model", "luna-embed",
    "--embedding-key-env", "TEAM_LLM_KEY",
]


def _plan(*options: str, **environ: str):
    return smoke.plan_models(smoke.parse_args(["model-plan", *options]), environ)


def test_the_open_source_edition_plans_the_embedding_model_alone() -> None:
    assert smoke.MODEL_KINDS == ("embedding",)
    assert all(set(models) == {"embedding"} for models in smoke.DEFAULT_MODELS.values())


def test_without_model_options_the_plan_is_openrouter_with_its_key_or_none() -> None:
    assert _plan() is None
    assert _plan(OPENROUTER_API_KEY="  ") is None

    plan = _plan(OPENROUTER_API_KEY="sk-or")

    assert plan.kinds == {"embedding": smoke.KindPlan("openrouter", "openai/text-embedding-3-small", None)}
    assert _plan("--embedding-model", "openai/text-embedding-3-large", OPENROUTER_API_KEY="sk-or").kinds[
        "embedding"
    ] == smoke.KindPlan("openrouter", "openai/text-embedding-3-large", None)


def test_ollama_serves_the_model_at_the_ollama_url_even_with_an_openrouter_key() -> None:
    plan = _plan("--ollama", OPENROUTER_API_KEY="sk-or")

    assert {kind: (item.provider, item.model, item.endpoint) for kind, item in plan.kinds.items()} == {
        "embedding": ("ollama", "nomic-embed-text", smoke.DEFAULT_OLLAMA_URL),
    }
    moved = _plan("--ollama", "--ollama-url", "http://gpu-box:11434/")
    assert {item.endpoint for item in moved.kinds.values()} == {"http://gpu-box:11434"}


def test_a_named_provider_wins_over_the_default() -> None:
    plan = _plan(*NAMED_OPTIONS, TEAM_LLM_KEY="sk-team", OPENROUTER_API_KEY="sk-or")

    assert plan.kinds == {
        "embedding": smoke.KindPlan("openai_compatible", "luna-embed", "https://llm.example.com/v1", "TEAM_LLM_KEY"),
    }
    assert plan.label == "embedding openai_compatible: luna-embed"
    assert smoke.provider_key_variable(_plan("--embedding-provider", "openai").kinds["embedding"].provider) == (
        "OPENAI_API_KEY"
    )


@pytest.mark.parametrize(
    ("options", "environ", "message"),
    [
        (
            ["--embedding-provider", "openai_compatible"],
            {"OPENROUTER_API_KEY": "sk-or"},
            "--embedding-model is required",
        ),
        (NAMED_OPTIONS, {}, "TEAM_LLM_KEY, named by --embedding-key-env, is not set"),
        (
            [*NAMED_OPTIONS[:6], "--embedding-key-env", "sk-or-v1-0123"],
            {},
            "--embedding-key-env takes the name of an environment variable, not a key",
        ),
    ],
)
def test_an_incomplete_plan_is_refused(options: list[str], environ: dict[str, str], message: str) -> None:
    with pytest.raises(smoke.PlanError, match=re.escape(message)) as refused:
        _plan(*options, **environ)

    assert "sk-or" not in str(refused.value)


def test_a_refused_plan_exits_2_and_prints_its_reason_to_stderr(capsys) -> None:
    assert smoke.main(["model-plan", "--embedding-provider", "openai_compatible"]) == 2

    printed = capsys.readouterr()
    assert printed.out == ""
    assert "--embedding-model is required" in printed.err


def test_the_plan_names_the_ollama_server() -> None:
    plan = _plan("--embedding-provider", "ollama")
    assert smoke.shell_plan(plan).splitlines()[-1] == f"ollama_endpoints={smoke.DEFAULT_OLLAMA_URL}"

    moved = _plan("--ollama", "--embedding-endpoint", "http://gpu-box:11434")
    assert smoke.shell_plan(moved).splitlines()[-1] == "ollama_endpoints=http://gpu-box:11434"


def test_the_shell_reads_the_plan_without_any_key(tmp_path: Path) -> None:
    environ = {"TEAM_LLM_KEY": "sk-team-secret", "OPENROUTER_API_KEY": "sk-or-secret", "PATH": "/usr/bin:/bin"}
    printed = subprocess.run(
        [sys.executable, str(SCRIPT), "model-plan", *NAMED_OPTIONS[:6], "--embedding-model", "it's-a-model"],
        env=environ, capture_output=True, text=True, check=True,
    ).stdout
    shell = subprocess.run(
        ["bash", "-c", 'eval "$1"; printf "%s|%s" "$models_label" "$ollama_endpoints"']
        + ["_", printed],
        capture_output=True, text=True, check=True,
    ).stdout

    assert "secret" not in printed and "llm.example.com" not in printed
    assert shell == "embedding openai_compatible: it's-a-model|"


def test_the_shell_script_passes_every_model_option_the_helper_takes() -> None:
    script = (ROOT / "scripts" / "compose_smoke.sh").read_text()
    options = script.split("case $1 in", 1)[1].split("esac", 1)[0]
    passed = set(re.findall(r"(--(?:generation|embedding|judge)-[a-z-]+|--ollama(?:-url)?)[ )]", options))
    helper_help = subprocess.run(
        [sys.executable, str(SCRIPT), "model-plan", "--help"], capture_output=True, text=True, check=True
    ).stdout

    assert passed == set(re.findall(r"--[a-z-]+", helper_help)) - {"--help"}


def _provider_descriptors() -> list[dict]:
    """The descriptors ``GET /api/v1/model-settings/providers`` lists."""
    from apive.llm.providers import PROVIDER_DESCRIPTORS
    from apive.server.model_settings_api import _descriptor_response

    return [_descriptor_response(descriptor).model_dump(mode="json") for descriptor in PROVIDER_DESCRIPTORS]


class FakeSettingsApi:
    """The Settings API calls ``configure_models`` makes, answering as a validated model does."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.candidates: dict[str, dict] = {}

    def __call__(self, api: str, method: str, path: str, payload=None, *, expect=(200,)):
        self.calls.append((method, path, payload))
        kind = path.split("/")[4] if path.count("/") > 4 else None
        if path == "/api/v1/model-settings/providers":
            return {"providers": _provider_descriptors()}
        if path.endswith("/discover-models"):
            models = [{"id": "luna-embed"}, {"id": "openai/text-embedding-3-small"}]
            return {"ok": True, "models": models}
        if method == "PUT":
            self.candidates[kind] = payload
            return {}
        if path.endswith("/candidate/validate"):
            return {"passed": True, "promoted": True, "validation": {"facts": {"latency_ms": 42}}}
        if path == "/api/v1/model-settings":
            return {
                kind: {"active": {"provider": body["provider"], "model_id": body["model_id"], "state": "ready"}}
                for kind, body in self.candidates.items()
            }
        raise AssertionError(f"unexpected {method} {path}")


def test_the_embedding_model_is_saved_through_its_provider(tmp_path: Path, monkeypatch) -> None:
    environ = {"TEAM_LLM_KEY": "sk-team-secret", "OPENROUTER_API_KEY": "sk-or-secret"}
    fake = FakeSettingsApi()
    monkeypatch.setattr(smoke, "api_json", fake)
    state = smoke.State(tmp_path / "state.json")

    detail = smoke.configure_models("http://api", _plan(*NAMED_OPTIONS, **environ), environ, state, timeout=5)

    assert fake.candidates == {
        "embedding": {
            "provider": "openai_compatible",
            "model_id": "luna-embed",
            "endpoint": "https://llm.example.com/v1",
            "auth_strategy": "api_key",
            "api_key": "sk-team-secret",
        }
    }
    discovered = [payload for method, path, payload in fake.calls if path.endswith("/discover-models")]
    assert [body["api_key"] for body in discovered] == ["sk-team-secret"]
    assert detail == "embedding openai_compatible: luna-embed validated in 42 ms"
    assert "secret" not in detail and "secret" not in state.path.read_text()
    assert state.get("models") == {"embedding": {"provider": "openai_compatible", "model": "luna-embed"}}


def test_a_model_the_provider_does_not_list_is_refused(tmp_path: Path, monkeypatch) -> None:
    environ = {"OPENROUTER_API_KEY": "sk-or-secret"}
    monkeypatch.setattr(smoke, "api_json", FakeSettingsApi())
    plan = _plan("--embedding-model", "openai/unlisted-embed", **environ)

    with pytest.raises(smoke.CheckFailed, match="does not list the embedding model openai/unlisted-embed"):
        smoke.configure_models("http://api", plan, environ, smoke.State(tmp_path / "state.json"), timeout=5)


@pytest.mark.parametrize(
    ("kind", "plan", "message"),
    [
        ("embedding", smoke.KindPlan("openai_compatible", "m", None), "pass --embedding-endpoint"),
        ("embedding", smoke.KindPlan("anthropic", "m", None), "Anthropic serves no embedding models"),
        ("embedding", smoke.KindPlan("openrouter", "m", None), "set OPENROUTER_API_KEY"),
        ("embedding", smoke.KindPlan("bedrock", "m", None), "bedrock is not a provider Settings offers"),
    ],
)
def test_a_model_settings_would_refuse_is_refused_before_it_is_saved(kind: str, plan, message: str) -> None:
    descriptors = {descriptor["id"]: descriptor for descriptor in _provider_descriptors()}

    with pytest.raises(smoke.CheckFailed, match=re.escape(message)):
        smoke._binding(kind, plan, descriptors, {})


def test_a_local_ollama_is_sent_a_key_only_when_one_is_named() -> None:
    descriptors = {descriptor["id"]: descriptor for descriptor in _provider_descriptors()}
    environ = {"OLLAMA_API_KEY": "ollama-cloud-secret", "GPU_BOX_KEY": "gpu-secret"}
    plan = _plan("--ollama", **environ).kinds["embedding"]

    binding = smoke._binding("embedding", plan, descriptors, environ)

    assert (binding.auth_strategy, binding.api_key) == ("none", None)
    assert "api_key" not in smoke._candidate(binding)
    named = smoke._binding("embedding", replace(plan, key_variable="GPU_BOX_KEY"), descriptors, environ)
    assert (named.auth_strategy, named.api_key) == ("api_key", "gpu-secret")


def test_a_keyless_openai_compatible_server_and_a_litellm_route_with_a_named_key() -> None:
    descriptors = {descriptor["id"]: descriptor for descriptor in _provider_descriptors()}
    local = smoke.KindPlan("openai_compatible", "local-model", "http://host.docker.internal:8000/v1")
    route = smoke.KindPlan("litellm", "voyage/voyage-3", None, "VOYAGE_API_KEY")

    assert smoke._binding("embedding", local, descriptors, {}).auth_strategy == "none"
    assert smoke._binding("embedding", route, descriptors, {"VOYAGE_API_KEY": "pa-1"}).api_key == "pa-1"


def test_a_model_the_endpoint_does_not_list_is_entered_by_hand(monkeypatch) -> None:
    plan = smoke.KindPlan("openai_compatible", "local-model", "http://host.docker.internal:8000/v1")
    binding = smoke.Binding("embedding", plan, "none")
    monkeypatch.setattr(
        smoke, "api_json", lambda *args, **kwargs: {"ok": True, "models_supported": False, "models": []}
    )

    assert smoke._check_listed("http://api", binding) is None
    assert smoke._candidate(binding)["model_id"] == "local-model"


def test_the_restart_check_compares_the_model_with_its_provider(tmp_path: Path, monkeypatch) -> None:
    active = {
        "embedding": {"provider": "openrouter", "model_id": "openai/text-embedding-3-small", "state": "ready"},
    }
    answers = {
        "/api/v1/health": {"status": "ok", "database": {"status": "ok"}, "vector_store": {"status": "ok"}},
        "/api/v1/model-settings": {kind: {"active": binding} for kind, binding in active.items()},
    }
    monkeypatch.setattr(smoke, "api_json", lambda api, method, path: answers[path])
    state = smoke.State(tmp_path / "state.json")
    state.set(models={"embedding": {"provider": "openrouter", "model": "openai/text-embedding-3-small"}})

    assert smoke.check_persisted("http://api", state) == (
        "models kept (openrouter: openai/text-embedding-3-small); vector store ok"
    )
    active["embedding"]["provider"] = "openai"
    with pytest.raises(smoke.CheckFailed, match="embedding model in use changed to openai"):
        smoke.check_persisted("http://api", state)


