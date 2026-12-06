"""A document Source removes a Unit only when its scope listing proves the provider no longer has it."""
from __future__ import annotations
import asyncio
import json
from datetime import datetime, timezone
from apive.models import AbsenceAnswer, ContentItem, ScopeListing, ScopeListingKind
from apive.source_item_failures import FailedItemRetry
from apive.storage.database import Database
from tests.test_sync_bookkeeping import (
    BlockingFetchGene,
    ProjectionFragmentRecordingExtractor,
)
SCHEDULED = FailedItemRetry.RETRYABLE
SOURCE_ID = "src-document-absence"
FIRST_ISSUE_ID = 100000
JIRA_CONFIG = {"query_mode": "advanced", "jql": "project in (PAY, OPS)"}
def _issue_number(item: ContentItem) -> int:
    return int(item.extra["issue_id"]) - FIRST_ISSUE_ID


class JiraProject(BlockingFetchGene):
    """Issues as Jira holds them, the ones the configured query matches, and the ones changed since the last sync."""

    listing_kinds = frozenset({ScopeListingKind.EXISTENCE, ScopeListingKind.QUERY})

    def __init__(
        self,
        *,
        existing: set[int],
        in_query: set[int] | None = None,
        listing_kind: ScopeListingKind = ScopeListingKind.QUERY,
    ) -> None:
        release = asyncio.Event()
        release.set()
        super().__init__(item_count=0, release=release)
        self.existing = set(existing)
        self.in_query = set(existing if in_query is None else in_query)
        self.changed: set[int] = set()
        self.listing_kind = listing_kind
        self.listing_error: Exception | None = None
        self.confirm_error: Exception | None = None
        self.discovery_error: Exception | None = None
        self.seen_since: list[datetime | None] = []
        self.fetched: list[str] = []
        self.confirmed: list[str] = []
        self.listings = 0
        # The step at which an issue's processing fails, and the error it raises.
        self.broken: dict[int, tuple[str, Exception]] = {}
        # The Document each issue was renamed from, reported by the next discovery only.
        self.renamed: dict[int, str] = {}
        # Issues whose summary was edited, so processing them derives Memories again.
        self.edited: set[int] = set()

    def _item(self, number: int) -> ContentItem:
        return ContentItem(
            item_id=f"jira-{number}",
            title=f"Jira {number}" + (" (edited)" if number in self.edited else ""),
            source_url=f"https://jira.example/browse/{number}",
            last_modified=datetime.now(timezone.utc),
            content_type="application/json",
            space_or_project="PAY",
            version=str(number),
            extra={"issue_id": str(FIRST_ISSUE_ID + number), "issue_key": f"PAY-{number}"},
        )

    async def discover(self, since=None):
        self.seen_since.append(since)
        if self.discovery_error is not None:
            raise self.discovery_error
        renamed, self.renamed = self.renamed, {}
        for number in sorted(self.in_query):
            if since is None or number in self.changed:
                item = self._item(number)
                item.renamed_from = renamed.get(number)
                yield item

    async def rediscover(self, item):
        number = _issue_number(item)
        return self._item(number) if number in self.in_query else None

    def _break(self, stage: str, item: ContentItem) -> None:
        broken = self.broken.get(_issue_number(item))
        if broken is not None and broken[0] == stage:
            raise broken[1]

    async def fetch(self, item):
        self.fetched.append(item.item_id)
        self._break("fetch", item)
        return await super().fetch(item)

    async def normalize(self, raw):
        self._break("normalize", raw.item)
        return await super().normalize(raw)

    async def list_scope(self):
        self.listings += 1
        if self.listing_error is not None:
            raise self.listing_error
        return ScopeListing(kind=self.listing_kind, doc_ids=frozenset(f"jira-{number}" for number in self.in_query))

    async def confirm_absent(self, items):
        if self.confirm_error is not None:
            raise self.confirm_error
        self.confirmed.extend(item.item_id for item in items)
        return {
            item.item_id: AbsenceAnswer.EXISTS if _issue_number(item) in self.existing else AbsenceAnswer.ABSENT
            for item in items
        }

    def move_on(self, *, existing: set[int], in_query: set[int] | None = None, changed: set[int] = frozenset()) -> None:
        self.existing = set(existing)
        self.in_query = set(existing if in_query is None else in_query)
        self.changed = set(changed)
        self.fetched.clear()
        self.confirmed.clear()


class UnlistedJiraProject(JiraProject):
    """A configuration that cannot list its scope, so its listing is never asked for."""

    @classmethod
    def lists_scope(cls, config) -> bool:
        return False

    async def list_scope(self):
        raise AssertionError("a configuration that cannot list is never listed")


async def _rows(db: Database, sql: str, *params: object) -> list[tuple]:
    async with db.db.execute(sql, params) as cursor:
        return [tuple(row) for row in await cursor.fetchall()]


class RaisingExtractor(ProjectionFragmentRecordingExtractor):
    async def extract_projection_fragment_memories(self, catalog, **kwargs):
        raise ValueError("extraction raised")


def test_an_item_payload_names_its_predecessor_only_when_it_has_one():
    item = ContentItem(
        item_id="github-new",
        title="Design",
        source_url="https://github.example/acme/pay/new/design.md",
        last_modified=datetime(2026, 10, 1, tzinfo=timezone.utc),
        extra={"relative_path": "new/design.md"},
    )
    payload = item.to_payload()

    assert "renamed_from" not in payload
    assert json.dumps(payload, sort_keys=True) == json.dumps(
        {
            "item_id": "github-new",
            "title": "Design",
            "source_url": "https://github.example/acme/pay/new/design.md",
            "last_modified": "2026-10-01T00:00:00+00:00",
            "content_type": "text/html",
            "space_or_project": "",
            "version": "",
            "author": None,
            "labels": [],
            "extra": {"relative_path": "new/design.md"},
        },
        sort_keys=True,
    )
    assert ContentItem.from_payload(payload) == item

    item.renamed_from = "acme/pay:old/design.md"
    assert item.to_payload()["renamed_from"] == "acme/pay:old/design.md"
    assert ContentItem.from_payload(item.to_payload()) == item


