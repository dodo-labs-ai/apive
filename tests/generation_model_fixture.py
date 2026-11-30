"""A generation model that lets a test's sync start, and a fake runtime that carries one.

A sync starts only while a generation model can be called, and the worker
ends a run whose runtime has no model client. A test that is about something
else gives its sync one of these. Neither ever sends a request to a provider.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from memforge.config import AppConfig
from memforge.runtime import SyncService

GENERATION_KEY = "test-generation-key"


def with_generation_model(config: AppConfig) -> AppConfig:
    """``config``, naming the environment's generation model with a key, so a run can start."""
    config.llm.enrichment_api_key = GENERATION_KEY
    return config


def runtime_with_model(**fields: Any) -> SimpleNamespace:
    """What a fake runtime provider builds for a run: a runtime with a generation model client."""
    return SimpleNamespace(structured_llm_client=object(), **fields)


def assume_generation_model(monkeypatch: Any) -> None:
    """Let every ``SyncService`` of the test start runs as if a generation model could be called."""

    async def available(self: SyncService) -> bool:
        return True

    monkeypatch.setattr(SyncService, "generation_model_available", available)
