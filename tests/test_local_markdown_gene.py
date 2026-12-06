"""A local Markdown Source reads a folder on its execution device (ADR 0058, design §10.3).

Each run walks the folder once: the walk lists every file the configuration
includes, by its path relative to the folder, and that listing serves both
the run's discovery and its existence listing. The owner's daemon runs the
walk and uploads only the bodies the server does not hold; the server
extracts only what changed. A folder the walk cannot read fails the run and
removes nothing; a file it lists but cannot read fails only its own
Document, which stays as it was.
"""
from __future__ import annotations
import asyncio
import os
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import pytest
from apive.genes import local_markdown_gene
from apive.genes.local_markdown_gene import LocalMarkdownGene
from apive.local_agent.document_identity import build_local_markdown_doc_id
from tests.generation_model_fixture import (
    assume_generation_model,
)
SOURCE_ID = "src-notes"
VAULT_ID = "notes"
NOTES = {
    "ideas.md": "# Ideas\n\nShip smaller releases.\n",
    "team/plans.md": "# Plans\n\nMove the queue on Friday.\n",
    "team/standup.md": "# Standup\n\nAda reviews the release notes.\n",
}
_NO_PROVIDER = SimpleNamespace(
    _Provider=lambda listing: SimpleNamespace(http=SimpleNamespace(serving=lambda module: nullcontext()))
)
@pytest.fixture(autouse=True)
def _generation_model(monkeypatch):
    """The syncs of these tests start as they would with a generation model set up."""
    assume_generation_model(monkeypatch)


def _doc_id(relative_path: str) -> str:
    return build_local_markdown_doc_id(source_id=SOURCE_ID, vault_id=VAULT_ID, relative_path=relative_path)


@pytest.fixture
def folder(tmp_path) -> Path:
    root = (tmp_path / "notes").resolve()
    for relative_path, text in NOTES.items():
        (root / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (root / relative_path).write_text(text)
    return root


@pytest.fixture
def uploaded_bodies(monkeypatch) -> list[str]:
    """The relative path of each file whose body the daemon uploaded, in upload order."""

    from apive.tool_client import ToolClient

    uploaded: list[str] = []
    upload = ToolClient.upload_acquired_input

    def recorded(self, *, package, body, **kwargs):
        if body is not None:
            uploaded.append(package["item"]["extra"]["relative_path"])
        return upload(self, package=package, body=body, **kwargs)

    monkeypatch.setattr(ToolClient, "upload_acquired_input", recorded)
    return uploaded


def test_one_walk_serves_the_runs_discovery_and_its_listing(folder, monkeypatch):
    walks = []
    walk = local_markdown_gene._walk_folder

    def counted(*args):
        walks.append(args[0])
        return walk(*args)

    monkeypatch.setattr(local_markdown_gene, "_walk_folder", counted)
    gene = LocalMarkdownGene(config={"root": str(folder), "vault_id": VAULT_ID}, source_id=SOURCE_ID)

    async def run():
        discovered = [item async for item in gene.discover(since=None)]
        return discovered, await gene.list_scope()

    discovered, listing = asyncio.run(run())

    assert walks == [folder]
    assert sorted(item.extra["relative_path"] for item in discovered) == sorted(NOTES)
    assert listing.doc_ids == frozenset(_doc_id(path) for path in NOTES)


def test_the_listing_names_each_file_by_its_path_and_reads_no_file(folder, monkeypatch):
    def unread(self, relative_path):
        raise AssertionError(f"the listing read {relative_path}")

    monkeypatch.setattr(LocalMarkdownGene, "_read_file", unread)
    gene = LocalMarkdownGene(config={"root": str(folder), "vault_id": VAULT_ID}, source_id=SOURCE_ID)

    listing = asyncio.run(gene.list_scope())

    assert listing.doc_ids == frozenset(_doc_id(path) for path in NOTES)


@pytest.mark.skipif(os.geteuid() == 0, reason="the superuser reads any directory")
def test_a_folder_exclude_leaves_out_is_never_read(folder):
    (folder / ".obsidian" / "plugins").mkdir(parents=True)
    (folder / ".obsidian" / "plugins" / "manifest.json").write_text("{}")
    (folder / ".obsidian" / "plugins").chmod(0)
    gene = LocalMarkdownGene(config={"root": str(folder), "vault_id": VAULT_ID}, source_id=SOURCE_ID)

    try:
        listing = asyncio.run(gene.list_scope())
    finally:
        (folder / ".obsidian" / "plugins").chmod(0o755)

    assert listing.doc_ids == frozenset(_doc_id(path) for path in NOTES)


