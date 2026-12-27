"""Apive configuration."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import InitVar, dataclass, field
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

from apive.paths import resolve_paths

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

__all__ = ["AgentEvaluationConfig", "AppConfig", "SyncConfig", "load_config"]

logger = logging.getLogger(__name__)

# Variables that would set the output of single tasks. Every request asks for
# the route's output capacity, so they are read only to say they set nothing.
_RETIRED_OUTPUT_LIMIT_VARIABLES = ("APIVE_ENRICHMENT_MAX_TOKENS", "APIVE_MEMORY_EXTRACTION_MAX_TOKENS")
DEFAULT_SEARCH_LIMIT = 10
DEFAULT_RANK_WINDOW_SIZE = 50
DEFAULT_RRF_K = 20
METADATA_MODELS_VARIABLE = "APIVE_LLM_METADATA_MODELS"


@lru_cache(maxsize=4)
def parse_metadata_models(raw: str) -> Mapping[str, str]:
    """The route-to-LiteLLM-model mapping that ``APIVE_LLM_METADATA_MODELS`` holds.

    An empty value maps no route. Anything but a JSON object whose values are
    model names raises a ``ValueError`` naming the variable.
    """
    if not raw.strip():
        return MappingProxyType({})
    try:
        aliases = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{METADATA_MODELS_VARIABLE} must be a JSON object") from exc
    if not isinstance(aliases, dict) or not all(isinstance(target, str) and target for target in aliases.values()):
        raise ValueError(f"{METADATA_MODELS_VARIABLE} must map each route to a LiteLLM model name")
    return MappingProxyType(aliases)


# ---------------------------------------------------------------------------
# Config dataclasses
# ---------------------------------------------------------------------------

@dataclass
class StorageConfig:
    db_path: str = ""
    chroma_path: str = ""
    docs_path: str = ""

    def resolve(self, base_dir: Path, *, env: Mapping[str, str] | None = None) -> None:
        env = os.environ if env is None else env
        defaults = resolve_paths(base_dir, env=env)
        for name in ("db_path", "chroma_path", "docs_path"):
            value = getattr(self, name)
            if env.get(f"APIVE_STORAGE_{name.upper()}", "").strip() or not value:
                path = getattr(defaults, name)
            else:
                path = defaults.data_dir / Path(value).expanduser()
            setattr(self, name, str(path))


@dataclass
class LlmConfig:
    enrichment_model: str = "claude-sonnet-4-20250514"
    # Answers every Decision task registered in apive.llm.decision_model;
    # empty runs every task on ``enrichment_model``.
    decision_model: str = ""
    enrichment_base_url: str = "https://api.anthropic.com"
    enrichment_api_key: str = ""
    enrichment_max_concurrent: int = 3
    max_input_tokens: int | None = None
    context_window_tokens: int | None = None
    max_output_tokens: int | None = None
    input_budget_fraction: float = 0.8
    request_timeout_s: float = 300.0
    llm_calls_per_minute: int = 30
    embedding_model: str = "text-embedding-3-small"
    embedding_base_url: str = "https://api.openai.com/v1"
    embedding_api_key: str = ""


@dataclass
class MemoryConfig:
    dedup_cosine_threshold: float = 0.08
    decay_schedule: str = "weekly"


@dataclass
class RetrievalConfig:
    default_top_k: int = DEFAULT_SEARCH_LIMIT
    rank_window_size: int = DEFAULT_RANK_WINDOW_SIZE
    rrf_k: int = DEFAULT_RRF_K
    recency_half_life_days: int = 90
    embedding_cache_size: int = 256
    enable_reranking: bool = False
    # The runtime sets the rerank model to the main model.
    rerank_model: str = ""
    rerank_candidates: int = 30


DEFAULT_CORS_ORIGINS = "http://localhost:5174,http://127.0.0.1:5174"


@dataclass
class ServerConfig:
    admin_api_port: int = 8765
    jwt_secret: str = ""
    # Comma-separated browser origins the Admin API answers. The default is the
    # Admin UI dev server on loopback; "*" must be set explicitly.
    cors_origins: str = DEFAULT_CORS_ORIGINS
    llm_config_writable: bool = True


@dataclass
class SyncConfig:
    max_active_sources: int = 0
    max_extraction_workers: int = 0
    max_document_lifecycles: int = 0
    scheduler_enabled: bool = True
    worker_enabled: bool = True
    worker_poll_seconds: float = 5.0
    worker_retry_base_seconds: float = 60.0
    worker_retry_max_seconds: float = 900.0
    worker_max_attempts: int = 5


@dataclass
class AgentEvaluationConfig:
    runtime_event_retention_days: int = 90
    runtime_event_purge_batch_size: int = 1000
    worker_enabled: bool = True
    worker_poll_seconds: float = 5.0
    worker_lease_seconds: float = 120.0
    # The model that judges replayed cases against their rubric expectations: a
    # provider of the model registry and one of its generation models, with an
    # endpoint and key when the provider takes them. Its auth strategy is one
    # its provider accepts; unset, it is ``api_key`` with a key and otherwise
    # the provider's default, as in Settings. It is test configuration, apart
    # from the models Settings configures; without a model, runs record no
    # expectation decisions.
    judge_provider: str = ""
    judge_model: str = ""
    judge_endpoint: str = ""
    judge_api_key: str = ""
    judge_auth_strategy: str = ""


@dataclass
class ResourceGuardConfig:
    enabled: bool = True
    min_free_disk_mb: int = 512
    min_available_ram_mb: int = 256
    max_vectors: int = 250_000

    def apply_environment(self, env: Mapping[str, str] | None = None) -> None:
        env = os.environ if env is None else env
        enabled = env.get("APIVE_RESOURCE_GUARDS_ENABLED")
        if enabled is not None:
            self.enabled = enabled.lower() not in {"false", "no", "off", "0"}
        for name in ("min_free_disk_mb", "min_available_ram_mb", "max_vectors"):
            if value := env.get(f"APIVE_{name.upper()}"):
                setattr(self, name, int(value))
            if getattr(self, name) < 0:
                raise ValueError(f"{name} cannot be negative")


@dataclass
class AppConfig:
    base_dir: Path = field(default_factory=lambda: resolve_paths().data_dir)
    storage: StorageConfig = field(default_factory=StorageConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    agent_evaluation: AgentEvaluationConfig = field(default_factory=AgentEvaluationConfig)

    resource_guards: ResourceGuardConfig = field(default_factory=ResourceGuardConfig)
    config_path: Path | None = field(default=None, init=False)
    include_generation: InitVar[bool] = True
    env: InitVar[Mapping[str, str] | None] = None

    def __post_init__(self, include_generation: bool = True, env: Mapping[str, str] | None = None) -> None:
        paths = resolve_paths(env=env)
        env = os.environ if env is None else env
        self.resource_guards.apply_environment(env)
        if paths.source in {"APIVE_HOME", "APIVE_BASE_DIR"}:
            self.base_dir = paths.data_dir
        else:
            self.base_dir = Path(self.base_dir).expanduser().absolute()
        self.storage.resolve(self.base_dir, env=env)

        if include_generation:
            self._apply_generation_settings(env)
        self.llm.embedding_model = env.get(
            "APIVE_EMBEDDING_MODEL",
            self.llm.embedding_model,
        )
        self.llm.embedding_base_url = env.get(
            "APIVE_EMBEDDING_BASE_URL",
            self.llm.embedding_base_url,
        )
        self.llm.embedding_api_key = env.get(
            "APIVE_EMBEDDING_API_KEY",
            self.llm.embedding_api_key,
        )
        self.server.admin_api_port = int(
            env.get("APIVE_ADMIN_API_PORT")
            or self.server.admin_api_port
        )
        self.server.cors_origins = (
            env.get("APIVE_CORS_ORIGINS")
            or self.server.cors_origins
        )
        if env.get("APIVE_LLM_CONFIG_WRITABLE") is not None:
            self.server.llm_config_writable = (
                env["APIVE_LLM_CONFIG_WRITABLE"].strip().lower()
                in {"1", "true", "yes", "on"}
            )
        self.sync.max_active_sources = max(
            0,
            int(
                env.get("APIVE_SYNC_MAX_ACTIVE_SOURCES")
                or self.sync.max_active_sources
            ),
        )
        self.sync.max_extraction_workers = max(
            0,
            int(
                env.get("APIVE_SYNC_MAX_EXTRACTION_WORKERS")
                or self.sync.max_extraction_workers
            ),
        )
        self.sync.max_document_lifecycles = max(
            0,
            int(
                env.get("APIVE_SYNC_MAX_DOCUMENT_LIFECYCLES")
                or self.sync.max_document_lifecycles
            ),
        )
        if env.get("APIVE_SYNC_SCHEDULER_ENABLED") is not None:
            self.sync.scheduler_enabled = (
                env["APIVE_SYNC_SCHEDULER_ENABLED"].strip().lower()
                in {"1", "true", "yes", "on"}
            )
        if env.get("APIVE_SYNC_WORKER_ENABLED") is not None:
            self.sync.worker_enabled = (
                env["APIVE_SYNC_WORKER_ENABLED"].strip().lower()
                in {"1", "true", "yes", "on"}
            )
        self.sync.worker_poll_seconds = max(
            0.1,
            float(
                env.get("APIVE_SYNC_WORKER_POLL_SECONDS")
                or self.sync.worker_poll_seconds
            ),
        )
        self.sync.worker_retry_base_seconds = max(
            0.1,
            float(
                env.get("APIVE_SYNC_WORKER_RETRY_BASE_SECONDS")
                or self.sync.worker_retry_base_seconds
            ),
        )
        self.sync.worker_retry_max_seconds = max(
            self.sync.worker_retry_base_seconds,
            float(
                env.get("APIVE_SYNC_WORKER_RETRY_MAX_SECONDS")
                or self.sync.worker_retry_max_seconds
            ),
        )
        self.sync.worker_max_attempts = max(
            1,
            int(
                env.get("APIVE_SYNC_WORKER_MAX_ATTEMPTS")
                or self.sync.worker_max_attempts
            ),
        )
        self.agent_evaluation.runtime_event_retention_days = max(
            1,
            int(
                env.get("APIVE_AGENT_RUNTIME_EVENT_RETENTION_DAYS")
                or self.agent_evaluation.runtime_event_retention_days
            ),
        )
        self.agent_evaluation.runtime_event_purge_batch_size = min(
            10_000,
            max(
                1,
                int(
                    env.get("APIVE_AGENT_RUNTIME_EVENT_PURGE_BATCH_SIZE")
                    or self.agent_evaluation.runtime_event_purge_batch_size
                ),
            ),
        )
        if env.get("APIVE_AGENT_EVALUATION_WORKER_ENABLED") is not None:
            self.agent_evaluation.worker_enabled = (
                env["APIVE_AGENT_EVALUATION_WORKER_ENABLED"]
                .strip()
                .lower()
                in {"1", "true", "yes", "on"}
            )
        self.agent_evaluation.worker_poll_seconds = max(
            0.1,
            float(
                env.get("APIVE_AGENT_EVALUATION_WORKER_POLL_SECONDS")
                or self.agent_evaluation.worker_poll_seconds
            ),
        )
        self.agent_evaluation.worker_lease_seconds = max(
            1.0,
            float(
                env.get("APIVE_AGENT_EVALUATION_WORKER_LEASE_SECONDS")
                or self.agent_evaluation.worker_lease_seconds
            ),
        )
        for name in ("judge_provider", "judge_model", "judge_endpoint", "judge_api_key", "judge_auth_strategy"):
            setattr(self.agent_evaluation, name, env.get(
                f"APIVE_AGENT_EVALUATION_{name.upper()}", getattr(self.agent_evaluation, name),
            ).strip())
        self.server.jwt_secret = (
            env.get("APIVE_JWT_SECRET")
            or self.server.jwt_secret
            or "dev-secret-change-me"
        )

    def _apply_generation_settings(self, env: Mapping[str, str]) -> None:
        """Read and validate settings only a generation-capable runtime uses."""
        self.llm.enrichment_model = env.get(
            "APIVE_ENRICHMENT_MODEL",
            self.llm.enrichment_model,
        )
        self.llm.decision_model = env.get(
            "APIVE_DECISION_MODEL",
            self.llm.decision_model,
        )
        self.llm.enrichment_base_url = env.get(
            "APIVE_ENRICHMENT_BASE_URL",
            self.llm.enrichment_base_url,
        )
        self.llm.enrichment_api_key = env.get(
            "APIVE_ENRICHMENT_API_KEY",
            self.llm.enrichment_api_key,
        )
        for variable in _RETIRED_OUTPUT_LIMIT_VARIABLES:
            if env.get(variable):
                logger.warning(
                    "%s has no effect: every model request asks for the route's output capacity, "
                    "which APIVE_LLM_MAX_OUTPUT_TOKENS or the model's token limits bound",
                    variable,
                )
        for name in ("max_input_tokens", "context_window_tokens", "max_output_tokens"):
            raw_value = env.get(f"APIVE_LLM_{name.upper()}") or getattr(self.llm, name)
            value = int(raw_value) if raw_value is not None else None
            if value is not None and value < 1:
                raise ValueError(f"llm.{name} must be positive")
            setattr(self.llm, name, value)
        parse_metadata_models(env.get(METADATA_MODELS_VARIABLE, ""))
        self.llm.input_budget_fraction = float(env.get("APIVE_LLM_INPUT_BUDGET_FRACTION") or self.llm.input_budget_fraction)
        if not 0 < self.llm.input_budget_fraction <= 1:
            raise ValueError("llm.input_budget_fraction must be in (0, 1]")
        self.llm.request_timeout_s = float(
            env.get("APIVE_LLM_REQUEST_TIMEOUT_SECONDS")
            or self.llm.request_timeout_s
        )


# ---------------------------------------------------------------------------
# TOML loader
# ---------------------------------------------------------------------------

def _set_nested(obj: object, keys: list[str], value: object) -> None:
    """Set a nested attribute on a dataclass from dotted TOML keys."""
    for key in keys[:-1]:
        obj = getattr(obj, key, None)
        if obj is None:
            return
    field_name = keys[-1]
    if hasattr(obj, field_name):
        current = getattr(obj, field_name)
        # Coerce types
        if isinstance(current, Path):
            value = Path(str(value))
        elif isinstance(current, int) and isinstance(value, (int, float)):
            value = int(value)
        elif isinstance(current, float) and isinstance(value, (int, float)):
            value = float(value)
        setattr(obj, field_name, value)


def load_config(
    config_path: Path | None = None,
    base_dir: Path | None = None,
    *,
    include_generation: bool = True,
    env: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load configuration from TOML file with environment variable overrides.

    An explicit env replaces the process environment. An explicit config_path
    takes precedence over APIVE_CONFIG_PATH and the default config.toml.
    Priority: env vars > TOML file > defaults. Passage-only installations
    ignore generation settings, including obsolete or invalid limits.
    """
    paths = resolve_paths(env=env)
    if base_dir is not None and paths.source not in {"APIVE_HOME", "APIVE_BASE_DIR"}:
        paths = resolve_paths(base_dir, env=env)
    cfg = AppConfig(base_dir=paths.data_dir, include_generation=include_generation, env=env)
    source_env = os.environ if env is None else env
    if config_path is None and (override := source_env.get("APIVE_CONFIG_PATH", "").strip()):
        config_path = Path(override).expanduser().absolute()
    toml_path = config_path or paths.config_path
    if toml_path.exists():
        with open(toml_path, "rb") as f:
            data = tomllib.load(f)
        for section_name, section_data in data.items():
            if isinstance(section_data, dict):
                for key, value in section_data.items():
                    if section_name == "llm" and not include_generation:
                        # The sync worker count still defaults to enrichment_max_concurrent.
                        if not key.startswith("embedding_") and key != "enrichment_max_concurrent":
                            continue
                    _set_nested(cfg, [section_name, key], value)
            else:
                if hasattr(cfg, section_name):
                    setattr(cfg, section_name, section_data)

    cfg.config_path = config_path.expanduser().absolute() if config_path else None
    # Re-apply env var overrides (they take priority over TOML)
    cfg.__post_init__(include_generation, env)

    return cfg
