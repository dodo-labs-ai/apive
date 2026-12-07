"""A generation model for the tests of a runtime provider whose derivation needs one.

The open-source sync derives nothing, so its runs start without a generation
model. A runtime provider whose derivation writes with one, as the Memory
module's does, says so (``sync_needs_generation_model``), and its runs start
only while one can be called and end when their runtime has no model client.
Nothing here ever sends a request to a provider.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from apive.runtime import DefaultRuntimeProvider

GENERATION_KEY = "test-generation-key"


class DerivingProvider(DefaultRuntimeProvider):
    """The default runtime provider, with a derivation that needs a generation model."""

    def sync_needs_generation_model(self) -> bool:
        return True


def runtime_with_model(**fields: Any) -> SimpleNamespace:
    """What a fake runtime provider builds for a run: a runtime with a generation model client."""
    return SimpleNamespace(structured_llm_client=object(), **fields)
