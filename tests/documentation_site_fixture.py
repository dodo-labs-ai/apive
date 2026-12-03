"""Every documentation site opens: a stand-in for the site check a server Source's creation asks.

Creating a server ``documentation_website`` Source requests its Site URL
(:func:`memforge.genes.documentation_site.check_site`). A test that creates
one through the API without serving the site itself opens every site::

    def test_create(client, monkeypatch):
        open_every_site(monkeypatch)
        client.post("/api/v1/sources", json={"type": "documentation_website", ...})
"""

from __future__ import annotations

import pytest

from memforge.genes import documentation_site
from memforge.genes.documentation_site import SiteCheck, canonical_site_url


def open_every_site(monkeypatch: pytest.MonkeyPatch) -> None:
    async def opens(url: str, client=None) -> SiteCheck:
        return SiteCheck(outcome="opens", site_url=canonical_site_url(url), status=200)

    monkeypatch.setattr(documentation_site, "check_site", opens)
