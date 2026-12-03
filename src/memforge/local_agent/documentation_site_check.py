"""The ``documentation_site_check`` setup job: a documentation site's site check, run on the user's computer.

A My computer Source reads its site from the computer it runs on, so its setup
checks the site from there (:func:`memforge.genes.documentation_site.check_site`),
in the daemon's setup lane. The job's payload is ``{"url": ...}``, the URL the
person pasted; its result is a
:class:`~memforge.local_agent.setup_results.DocumentationSiteCheckResult`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from memforge.genes.documentation_site import check_site
from memforge.local_agent.setup_results import DocumentationSiteCheckResult

__all__ = ["DOCUMENTATION_SITE_CHECK_OPERATION", "run_documentation_site_check"]

DOCUMENTATION_SITE_CHECK_OPERATION = "documentation_site_check"


def run_documentation_site_check(job: Mapping[str, Any]) -> dict[str, Any]:
    """Check the URL the job's payload names, and answer the job's result."""

    payload = job.get("payload") if isinstance(job.get("payload"), Mapping) else {}
    url = str(payload.get("url") or "")
    try:
        result = asyncio.run(check_site(url))
    except ValueError as exc:
        return DocumentationSiteCheckResult(operation=DOCUMENTATION_SITE_CHECK_OPERATION, error=str(exc)).model_dump()
    return DocumentationSiteCheckResult(operation=DOCUMENTATION_SITE_CHECK_OPERATION, **asdict(result)).model_dump()
