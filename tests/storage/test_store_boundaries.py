from __future__ import annotations
from datetime import datetime, timezone
import pytest
from apive.genes.jira_gene import JiraGene
from apive.models import ChangelogEntry
from apive.storage.database import Database
from tests.support.gene_fixture import (
    FakeGene,
)
SINCE = datetime(2026, 10, 1, 8, 0, tzinfo=timezone.utc)
@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "store.db"))
    await database.connect()
    yield database
    await database.close()


async def test_a_changelog_entry_is_written_through_the_store(db: Database) -> None:
    detected_at = datetime(2026, 10, 22, 9, 30, tzinfo=timezone.utc)
    await db.upsert_source("src-wiki", "confluence", "Wiki", "{}", access_policy="workspace", owner_user_id="dev")
    await db.db.execute(
        """INSERT INTO documents
           (doc_id, source, source_url, title, space_or_project, last_modified, version, content_hash, last_synced)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        ("page-1", "src-wiki", "https://wiki.example/page-1", "Payroll", "PAY",
         detected_at.isoformat(), "2", "hash-2", detected_at.isoformat()),
    )
    await db.db.commit()
    await db.insert_changelog(
        ChangelogEntry(
            id=None,
            doc_id="page-1",
            change_type="updated",
            previous_version="1",
            current_version="2",
            content_diff="- old\n+ new",
            ai_change_summary=None,
            detected_at=detected_at,
            title="Payroll",
            source="src-wiki",
        )
    )

    async with db.db.execute(
        "SELECT doc_id, change_type, previous_version, current_version, detected_at, source FROM changelog"
    ) as cursor:
        rows = [tuple(row) async for row in cursor]
    assert rows == [("page-1", "updated", "1", "2", detected_at.isoformat(), "src-wiki")]


def test_the_filter_summary_names_the_discovery_window() -> None:
    gene = FakeGene()

    assert gene.filter_summary(None) is None
    assert gene.filter_summary(SINCE) == f"updated >= {SINCE.isoformat()}"


def test_jira_adds_its_jql_filter_to_the_summary() -> None:
    gene = JiraGene({"base_url": "https://jira.example", "jql_filter": " status != Done "}, "src-jira")

    assert gene.filter_summary(SINCE) == f"status != Done AND updated >= {SINCE.isoformat()}"
    assert gene.filter_summary(None) == "status != Done"
    assert JiraGene({"base_url": "https://jira.example"}, "src-jira").filter_summary(None) is None


class _RefusingChangelogStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def insert_changelog(self, entry: ChangelogEntry) -> None:
        raise RuntimeError("changelog unavailable")


