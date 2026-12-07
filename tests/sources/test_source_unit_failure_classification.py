"""A Source Unit derivation, lifecycle or sync run failure is retryable only when its cause proves it transient."""
from __future__ import annotations
import sqlite3
from datetime import datetime, timezone
import httpx
from apive.llm.structured import failure_retryable
from apive.sources.item_failures import RunItemFailure, SourceItemFailure
from apive.storage.database import Database
from tests.storage.test_projected_lifecycle_integration import (
    db as db,
)
from tests.genes.test_stored_input_currency import (
    JiraProvider,
    SOURCE_ID,
)
def _lock_error(path) -> sqlite3.OperationalError:
    """The error SQLite raises for a write while another connection holds the write lock."""
    holder = sqlite3.connect(path)
    holder.execute("CREATE TABLE probe (id INTEGER)")
    holder.execute("BEGIN IMMEDIATE")
    waiter = sqlite3.connect(path, timeout=0)
    try:
        waiter.execute("INSERT INTO probe (id) VALUES (1)")
    except sqlite3.OperationalError as error:
        return error
    finally:
        waiter.close()
        holder.rollback()
        holder.close()
    raise AssertionError("a write under another connection's write lock succeeded")


def _driver_error(path, statement: str) -> sqlite3.Error:
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS probe (id INTEGER PRIMARY KEY)")
        connection.execute(statement)
    except sqlite3.Error as error:
        return error
    finally:
        connection.close()
    raise AssertionError(f"{statement} succeeded")


def _http_answer(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://jira.example.test/rest/api/2/issue/PAY-1")
    return httpx.HTTPStatusError(
        f"status {status_code}", request=request, response=httpx.Response(status_code, request=request),
    )


class _ProviderAnswer(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"provider answered {status_code}")
        self.status_code = status_code


def _raised_from(error: BaseException, cause: BaseException) -> BaseException:
    error.__cause__ = cause
    return error


def _raised_while_handling(error: BaseException, handled: BaseException) -> BaseException:
    error.__context__ = handled
    return error


async def test_a_storage_error_is_retryable_only_when_its_store_classifies_it_transient(tmp_path) -> None:
    database = Database(str(tmp_path / "classify.db"))
    locked = _lock_error(tmp_path / "locked.db")

    assert failure_retryable(locked) is False
    assert failure_retryable(locked, store=database) is True
    assert failure_retryable(KeyError("obs"), store=database) is False
    # A store that names no transient errors classifies none.
    assert failure_retryable(locked, store=object()) is False


def test_sqlite_classifies_only_a_busy_or_locked_database_as_transient(tmp_path) -> None:
    database = Database(str(tmp_path / "classify.db"))
    locked = _lock_error(tmp_path / "locked.db")
    missing_table = _driver_error(tmp_path / "missing.db", "SELECT * FROM missing")
    duplicate_key = _driver_error(tmp_path / "duplicate.db", "INSERT INTO probe (id) VALUES (1), (1)")

    assert locked.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
    assert database.is_transient_error(locked) is True
    # An error constructed without a result code is classified by its message.
    assert database.is_transient_error(sqlite3.OperationalError("database table is locked")) is True
    assert isinstance(missing_table, sqlite3.OperationalError)
    assert database.is_transient_error(missing_table) is False
    assert isinstance(duplicate_key, sqlite3.IntegrityError)
    assert database.is_transient_error(duplicate_key) is False
    assert database.is_transient_error(TimeoutError()) is False


def _failure(stage: str, error_class: str) -> RunItemFailure:
    return RunItemFailure(
        document_id="jira-PAY-1", stage=stage, error_class=error_class, message="failed", retryable=True,
    )


def test_the_ledger_counts_a_failure_only_while_it_repeats_in_one_release() -> None:
    at = datetime(2026, 10, 17, tzinfo=timezone.utc)

    def record(previous, stage="plan_construction", error_class="builtins.KeyError", release="1.0.0"):
        return SourceItemFailure.recorded(
            previous, _failure(stage, error_class), source_id=SOURCE_ID, release=release, failed_at=at,
        )

    first = record(None)
    second = record(first)
    third = record(second)

    assert [(failure.failures_in_release, failure.budget_exhausted) for failure in (first, second, third)] == [
        (1, False), (2, False), (3, True),
    ]
    assert record(second, stage="lifecycle_commit").failures_in_release == 1
    assert record(second, error_class="builtins.ValueError").failures_in_release == 1
    assert record(third, release="1.0.1").failures_in_release == 1


async def test_a_database_before_the_ledger_gains_it_and_the_release_of_each_derivation(tmp_path) -> None:
    path = tmp_path / "upgrade.db"
    legacy = Database(str(path))
    await legacy.connect()
    try:
        await legacy.db.execute("DROP TABLE source_item_failures")
        await legacy.db.execute("ALTER TABLE source_derivation_attempts DROP COLUMN release")
        await legacy.db.execute("DELETE FROM schema_migrations WHERE version = 116")
        await legacy.db.commit()
    finally:
        await legacy.close()

    upgraded = Database(str(path))
    await upgraded.connect()
    try:
        columns = {
            str(row[1]) for row in await upgraded.db.execute_fetchall("PRAGMA table_info(source_derivation_attempts)")
        }
        assert "release" in columns
        assert await upgraded.list_source_item_failures() == ()
    finally:
        await upgraded.close()


class _UnreachableProvider(JiraProvider):
    """A provider whose issue PAY-1 cannot be fetched while ``failure`` is set."""

    def __init__(self, failure: BaseException) -> None:
        super().__init__()
        self.failure: BaseException | None = failure
        self.unreachable: set[str] = set()
        self.fetches: list[str] = []

    async def discover(self, since=None):
        async for item in super().discover(since):
            if since is None:
                yield item

    async def fetch(self, item):
        issue_key = item.extra["issue_key"]
        self.fetches.append(issue_key)
        if issue_key in self.unreachable and self.failure is not None:
            raise self.failure
        return await super().fetch(item)


