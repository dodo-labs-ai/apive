"""The failure ledger owns the retry of each failed Document, once per release."""
from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import pytest
from apive.config import AppConfig, SyncConfig
from apive.models import ScopeListing, ScopeListingKind
from apive.release import current_release
from apive.runtime import SyncService
from apive.source_item_failures import FailedItemRetry, RunItemFailure, SourceItemFailure, with_inherited_rename
from apive.source_runs import SourceRuns
from tests.test_stored_input_currency import (
    SOURCE_ID,
    SPRINT_HISTORY,
    SYNCED_AT,
    JiraProvider,
    authored,
    doc_id,
)
from tests.test_sync_bookkeeping import (
    ProjectionFragmentRecordingExtractor,
)
from tests.generation_model_fixture import (
    assume_generation_model,
)
@pytest.fixture(autouse=True)
def _generation_model(monkeypatch):
    """The syncs of these tests start as they would with a generation model set up."""
    assume_generation_model(monkeypatch)


SCHEDULED = FailedItemRetry.RETRYABLE
class BreakableProvider(JiraProvider):
    """A Jira provider whose issues can fail in a chosen step, and whose incremental discovery returns changed issues.

    ``changed`` holds the issues an incremental discovery returns; a full
    discovery returns every issue. ``broken`` maps an issue to the error its
    fetch or normalization raises. ``modified`` holds each changed issue's
    change time, which its discovered item carries.
    """

    def __init__(self) -> None:
        super().__init__()
        self.changed: set[str] = set()
        self.broken: dict[str, tuple[str, type[Exception]]] = {}
        self.fetches: list[str] = []
        self.modified: dict[str, datetime] = {}

    def _item(self, issue_key: str):
        item = super()._item(issue_key)
        item.last_modified = self.modified.get(issue_key, item.last_modified)
        return item

    async def discover(self, since=None):
        async for item in super().discover(since):
            if since is None or item.extra["issue_key"] in self.changed:
                yield item

    def _break(self, step: str, issue_key: str) -> None:
        if self.broken.get(issue_key, (None,))[0] == step:
            raise self.broken[issue_key][1](f"{step} of {issue_key} failed")

    async def fetch(self, item):
        issue_key = item.extra["issue_key"]
        self.fetches.append(issue_key)
        self._break("fetch", issue_key)
        return await super().fetch(item)

    async def normalize(self, raw):
        self._break("normalize", raw.item.extra["issue_key"])
        return await super().normalize(raw)


class RaisingExtractor(ProjectionFragmentRecordingExtractor):
    async def extract_projection_fragment_memories(self, catalog, **kwargs):
        raise ValueError("extraction raised")


def _change(harness, issue_key: str) -> str:
    """A new changelog entry on the issue, which an incremental discovery returns; returns the entry's id."""
    histories = harness.provider.histories[issue_key]
    entry_id = str(9100 + len(histories))
    histories.append(authored({**SPRINT_HISTORY, "id": entry_id}, "Ann"))
    harness.provider.changed.add(issue_key)
    harness.provider.modified[issue_key] = SYNCED_AT + timedelta(minutes=len(histories))
    return entry_id


def _source_runs(harness) -> SourceRuns:
    """What starts the runs of the harness's workspace, as the server's startup builds it."""
    return SourceRuns(
        SyncService(harness.db, AppConfig(sync=SyncConfig(max_extraction_workers=1))),
        jobs=harness.db,
        document_store=harness.store,
    )


class RevisingProvider(BreakableProvider):
    """A provider whose ``fetch`` extends an item's version with what it read, as a Markdown file's images do."""

    async def fetch(self, item):
        item.version = f"{item.version}+images"
        return await super().fetch(item)


class ConnectingProvider(BreakableProvider):
    """A provider read only through the connection ``authenticate`` opens, as a real Gene's client is."""

    def __init__(self) -> None:
        super().__init__()
        self.connected = False

    async def authenticate(self) -> None:
        self.connected = True

    async def rediscover(self, item):
        if not self.connected:
            raise RuntimeError("provider is not connected: call authenticate() first")
        return await super().rediscover(item)

    async def fetch(self, item):
        if not self.connected:
            raise RuntimeError("provider is not connected: call authenticate() first")
        return await super().fetch(item)


def connecting_provider(source_type: str) -> ConnectingProvider:
    """A :class:`ConnectingProvider` named as the Gene of ``source_type`` is, so it runs a Source of that type."""

    class Provider(ConnectingProvider):
        @classmethod
        def metadata(cls):
            return replace(super().metadata(), name=source_type)

    return Provider()


class ExistenceListedProvider(BreakableProvider):
    """A provider whose listing is an existence listing: an item it leaves out is gone."""

    listing_kinds = frozenset({ScopeListingKind.EXISTENCE})

    async def list_scope(self):
        listing = await super().list_scope()
        return ScopeListing(kind=ScopeListingKind.EXISTENCE, doc_ids=listing.doc_ids)


def test_a_ledger_row_keeps_the_rename_an_earlier_item_attested():
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    renamed = JiraProvider()._item("PAY-1")
    renamed.renamed_from = "PAY:old-unit"
    fresh = JiraProvider()._item("PAY-1")
    first = SourceItemFailure.recorded(
        None,
        RunItemFailure(
            document_id=doc_id("PAY-1"), stage="fetch", error_class="builtins.ValueError", message="failed",
            retryable=False, item=renamed,
        ),
        source_id=SOURCE_ID, release=current_release(), failed_at=now,
    )

    again = SourceItemFailure.recorded(
        first,
        RunItemFailure(
            document_id=doc_id("PAY-1"), stage="fetch", error_class="builtins.ValueError", message="failed",
            retryable=False, item=fresh,
        ),
        source_id=SOURCE_ID, release=current_release(), failed_at=now,
    )

    assert again.item is not None and again.item.renamed_from == "PAY:old-unit"
    assert fresh.renamed_from is None
    assert with_inherited_rename(fresh, first).renamed_from == "PAY:old-unit"
    assert with_inherited_rename(fresh, None) is fresh


