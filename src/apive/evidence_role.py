"""The role a revision-pinned source reference plays for one claim."""

from __future__ import annotations

from enum import Enum


class EvidenceRole(str, Enum):
    """How a revision-pinned source reference contributes to one claim."""

    PRIMARY = "primary"
    REQUIRED = "required"
    CONTEXT = "context"
