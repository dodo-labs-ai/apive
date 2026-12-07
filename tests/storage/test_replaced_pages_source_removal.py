"""Removing the Sources of the type the documentation website replaced (migration 135).

An installation upgraded from a release with the GitHub Pages type holds
Sources of it, in whichever mode they read their site: with a token, one
page, a subtree, or a list of pages. The upgrade takes its recovery point and
deletes each such Source as Source deletion does: it ends the Source's open
sync runs and local agent jobs, retires the Memories only that Source
supports and queues their vector removal. The log names each Source and its
site, so its owner can add the site again. The step runs once.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from apive.storage.database import Database, latest_schema_version
from apive.storage.database.migrations import _REPLACED_PAGES_SOURCE_TYPE
from apive.storage.recovery_points import PRE_UPGRADE, RecoveryPoints
from tests.storage.test_agent_session_capture_removal import OBSERVED, OWNER, _document, _memory, _support

REMOVAL = 135
WIKI_SOURCE = "src-wiki"
SITE = "https://pages.github.example.test/acme/handbook"
# Each stored mode of the replaced type: (Source id, name, stored config, the site the log names).
REPLACED = (
    (
        "src-pages-token",
        "Handbook (token)",
        {
            "auth_mode": "token",
            "pat": "enc:stored",
            "sync_mode": "subtree",
            "base_url": f"{SITE}/",
            "root_url": f"{SITE}/guides/",
        },
        f"{SITE}/",
    ),
    (
        "src-pages-page",
        "One page",
        {"auth_mode": "none", "sync_mode": "single_page", "page_url": f"{SITE}/faq/"},
        f"{SITE}/faq/",
    ),
    (
        "src-pages-subtree",
        "Subtree",
        {"auth_mode": "none", "sync_mode": "subtree", "root_url": f"{SITE}/ops/"},
        f"{SITE}/ops/",
    ),
    (
        "src-pages-list",
        "Page list",
        {"auth_mode": "none", "sync_mode": "explicit_list", "pages": [f"{SITE}/a/", f"{SITE}/b/"]},
        f"{SITE}/a/",
    ),
)
PAGES_SOURCE = REPLACED[0][0]
PAGES_DOC = "pages-doc"
WIKI_DOC = "wiki-doc"
ONLY_PAGES_MEMORY = "mem-only-pages"
SHARED_MEMORY = "mem-shared"


async def _seed(path: Path) -> None:
    db = Database(str(path))
    await db.connect()
    try:
        for source_id, name, config, _site in REPLACED:
            # Stored as an ordinary Source, then given the replaced type as the earlier release stored it.
            await db.upsert_source(
                id=source_id,
                type="confluence",
                name=name,
                config_json=json.dumps(config),
                access_policy="private",
                owner_user_id=OWNER,
                created_by_user_id=OWNER,
            )
        await db.upsert_source(
            id=WIKI_SOURCE,
            type="confluence",
            name="Wiki",
            config_json="{}",
            access_policy="private",
            owner_user_id=OWNER,
            created_by_user_id=OWNER,
        )
        await _document(db, doc_id=PAGES_DOC, source_id=PAGES_SOURCE, url=f"{SITE}/guides/deploy/")
        await _document(db, doc_id=WIKI_DOC, source_id=WIKI_SOURCE, url=f"https://wiki.example.test/{WIKI_DOC}")
        only_pages = _memory(ONLY_PAGES_MEMORY, "Deploys run on Tuesday.")
        shared = _memory(SHARED_MEMORY, "Every deploy records its smoke evidence.")
        for memory in (only_pages, shared):
            await db.insert_memory(memory)
        await _support(
            db,
            memory=only_pages,
            unit_id="eu-pages",
            source_id=PAGES_SOURCE,
            doc_id=PAGES_DOC,
            content=only_pages.content,
        )
        await _support(
            db,
            memory=shared,
            unit_id="eu-shared-pages",
            source_id=PAGES_SOURCE,
            doc_id=PAGES_DOC,
            content=shared.content,
        )
        await _support(
            db, memory=shared, unit_id="eu-shared-wiki", source_id=WIKI_SOURCE, doc_id=WIKI_DOC, content=shared.content
        )
        now = OBSERVED.isoformat()
        for source_id, *_rest in REPLACED:
            await db.db.execute("UPDATE sources SET type = ? WHERE id = ?", (_REPLACED_PAGES_SOURCE_TYPE, source_id))
            await db.db.execute(
                "UPDATE evidence_units SET source_type = ? WHERE source_id = ?",
                (_REPLACED_PAGES_SOURCE_TYPE, source_id),
            )
            await db.db.execute(
                "UPDATE memory_sources SET source_type = ? WHERE source_id = ?",
                (_REPLACED_PAGES_SOURCE_TYPE, source_id),
            )
        page_source = REPLACED[1][0]
        await db.db.execute(
            """INSERT INTO source_sync_runs (run_id, workspace_id, source_id, trigger, status, created_at, updated_at,
                                             lease_owner, lease_expires_at)
               VALUES ('run-open', 'default', ?, 'scheduled', 'running', ?, ?, 'worker-1', ?)""",
            (page_source, now, now, now),
        )
        await db.db.execute(
            """INSERT INTO local_agent_jobs (job_id, source_id, source_type, operation, status, created_by_user_id,
                                             execution_owner_user_id, created_at, updated_at)
               VALUES ('job-open', ?, ?, 'sync', 'queued', ?, ?, ?, ?)""",
            (page_source, _REPLACED_PAGES_SOURCE_TYPE, OWNER, OWNER, now, now),
        )
        await db.db.commit()
    finally:
        await db.close()


def _rewind(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("DELETE FROM schema_migrations WHERE version >= ?", (REMOVAL,))
        connection.commit()


def _rows(path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(sql, params).fetchall()


def _keyword_matches(path: Path, word: str) -> list[str]:
    """The Memories keyword search finds for ``word``."""

    return sorted(
        row[0] for row in _rows(path, "SELECT memory_id FROM memories_fts WHERE memories_fts MATCH ?", (word,))
    )


def _metadata_sources(path: Path) -> list[str]:
    """The Sources whose Documents name a Memory in the source-metadata search index."""

    return sorted({row[0] for row in _rows(path, "SELECT source_id FROM memory_search_metadata_fts")})


@pytest.fixture
def db_path(tmp_path) -> Path:
    path = tmp_path / "mem" / "db" / "apive.db"
    path.parent.mkdir(parents=True)
    return path


@pytest.fixture
def points(tmp_path, db_path) -> RecoveryPoints:
    base_dir = tmp_path / "mem"
    return RecoveryPoints(base_dir / "backups", db_path=db_path, chroma_path=base_dir / "vectors" / "chroma")


async def _open(db_path: Path, points: RecoveryPoints) -> None:
    db = Database(str(db_path), recovery_points=points)
    await db.connect()
    await db.close()


async def test_the_upgrade_deletes_every_source_of_the_replaced_type_after_its_recovery_point(
    db_path, points, caplog
) -> None:
    await _seed(db_path)
    _rewind(db_path)
    assert _keyword_matches(db_path, "Tuesday") == [ONLY_PAGES_MEMORY]
    assert _keyword_matches(db_path, "smoke") == [SHARED_MEMORY]
    assert _metadata_sources(db_path) == sorted([PAGES_SOURCE, WIKI_SOURCE])

    with caplog.at_level(logging.WARNING, logger="apive.storage.database"):
        await _open(db_path, points)

    [point] = points.list()
    assert point.reason == PRE_UPGRADE
    assert point.schema_version == REMOVAL - 1
    assert _rows(db_path, "SELECT MAX(version) FROM schema_migrations") == [(latest_schema_version(),)]
    assert _rows(db_path, "SELECT id, status FROM sources ORDER BY id") == sorted(
        [(source_id, "retired") for source_id, *_rest in REPLACED] + [(WIKI_SOURCE, "active")]
    )
    # A Memory only the removed Source supported is retired, and its vector removal queued.
    assert _rows(
        db_path,
        "SELECT id, status, retirement_reason FROM memories WHERE id IN (?, ?) ORDER BY id",
        (ONLY_PAGES_MEMORY, SHARED_MEMORY),
    ) == [(ONLY_PAGES_MEMORY, "retired", "source_deleted"), (SHARED_MEMORY, "active", None)]
    assert _rows(db_path, "SELECT source_id, memory_id, status FROM source_deletion_vector_outbox") == [
        (PAGES_SOURCE, ONLY_PAGES_MEMORY, "pending")
    ]
    # Keyword search no longer finds the retired Memory, and no search index names the removed Source's Documents;
    # the Memory another Source supports stays searchable.
    assert _keyword_matches(db_path, "Tuesday") == []
    assert _keyword_matches(db_path, "smoke") == [SHARED_MEMORY]
    assert _metadata_sources(db_path) == [WIKI_SOURCE]
    # Work no release can run any more is ended.
    assert _rows(db_path, "SELECT status, lease_owner FROM source_sync_runs WHERE run_id = 'run-open'") == [
        ("failed", None)
    ]
    assert _rows(db_path, "SELECT status, lease_owner_user_id FROM local_agent_jobs WHERE job_id = 'job-open'") == [
        ("failed", None)
    ]
    # The log names each Source and its site, so its owner can add the site again.
    removed = [
        record.getMessage() for record in caplog.records if "Removed the GitHub Pages Source" in record.getMessage()
    ]
    assert len(removed) == len(REPLACED)
    for (source_id, name, _config, site), message in zip(sorted(REPLACED), removed, strict=True):
        assert source_id in message and name in message and site in message
    assert "enc:stored" not in caplog.text


async def test_the_removal_runs_once(db_path, points, caplog) -> None:
    await _seed(db_path)
    _rewind(db_path)
    await _open(db_path, points)
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("UPDATE sources SET status = 'active' WHERE id = ?", (REPLACED[1][0],))
        connection.commit()
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger="apive.storage.database"):
        await _open(db_path, points)

    assert _rows(db_path, "SELECT status FROM sources WHERE id = ?", (REPLACED[1][0],)) == [("active",)]
    assert "Removed the GitHub Pages Source" not in caplog.text
