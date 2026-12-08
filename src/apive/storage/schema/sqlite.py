"""The SQLite dialect of the migration runner.

The ledger is ``schema_migrations``, a core table. A transaction starts with
``BEGIN IMMEDIATE``, which takes the database's write lock, so two processes
preparing the same file apply each migration once. SQLite runs DDL inside a
transaction, so a migration rolls back whole.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

__all__ = ["SqliteDialect"]


class SqliteDialect:
    """The runner's view of one SQLite connection opened with ``isolation_level=None``."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        if connection.isolation_level is not None:
            raise ValueError("The runner manages the transactions of an autocommit connection.")
        self.connection = connection
        self._records_applied_by: bool | None = None

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise
        self.connection.execute("COMMIT")

    def execute(self, sql: str) -> None:
        self.connection.execute(sql)

    def applied(self) -> Mapping[str, set[int]]:
        if "schema_migrations" not in self.tables():
            return {}
        result: dict[str, set[int]] = {}
        for module, version in self.connection.execute("SELECT module, version FROM schema_migrations"):
            result.setdefault(str(module), set()).add(int(version))
        return result

    def record(self, module: str, version: int, name: str, *, applied_by: str) -> None:
        # The baseline's ledger has no applied_by; the core migration after it adds the column.
        columns = {str(row[1]) for row in self.connection.execute("PRAGMA table_info(schema_migrations)")}
        if "applied_by" in columns:
            self.connection.execute(
                "INSERT INTO schema_migrations (module, version, description, applied_by, applied_at) "
                "VALUES (?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
                (module, version, name, applied_by),
            )
        else:
            self.connection.execute(
                "INSERT INTO schema_migrations (module, version, description, applied_at) "
                "VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
                (module, version, name),
            )

    def tables(self) -> set[str]:
        return {
            str(name)
            for schema, name, kind, *_rest in self.connection.execute("PRAGMA table_list")
            if schema == "main" and kind in ("table", "virtual") and not str(name).startswith("sqlite_")
        }

    def catalog(self, tables: Collection[str]) -> dict[str, Any]:
        return catalog(self.connection, tables)


def catalog(connection: sqlite3.Connection, tables: Collection[str] | None = None) -> dict[str, Any]:
    """The structure of ``tables`` (all, when ``None``) in the lock file's form; FTS shadow tables are left out."""
    result: dict[str, Any] = {}
    for schema, name, kind, *_rest in connection.execute("PRAGMA table_list"):
        name = str(name)
        if schema != "main" or kind not in ("table", "virtual") or name.startswith("sqlite_"):
            continue
        if tables is not None and name not in tables:
            continue
        columns = [
            {"name": row[1], "type": str(row[2]).upper(), "notnull": bool(row[3]), "default": row[4], "pk": row[5]}
            for row in connection.execute(f"PRAGMA table_xinfo('{name}')")
            if row[6] in (0, 2, 3)  # leave out the hidden columns of a virtual table
        ]
        indexes = []
        for _seq, index, unique, origin, partial in connection.execute(f"PRAGMA index_list('{name}')"):
            indexes.append(
                {
                    # An index a constraint creates has a generated name.
                    "name": index if origin == "c" else None,
                    "origin": origin,
                    "unique": bool(unique),
                    "partial": bool(partial),
                    "columns": [row[2] for row in connection.execute(f"PRAGMA index_info('{index}')")],
                }
            )
        triggers = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ? ORDER BY name", (name,)
            )
        ]
        result[name] = {
            "type": kind,
            "columns": sorted(columns, key=lambda column: column["name"]),
            "indexes": sorted(indexes, key=lambda index: (index["name"] or "", index["origin"], index["columns"])),
            "triggers": triggers,
        }
    return result


def statements(script: str) -> list[str]:
    """Split an SQL script into its statements, a trigger body staying whole."""
    result, pending = [], ""
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            statement = "\n".join(
                part for part in pending.strip().rstrip(";").strip().splitlines() if not part.strip().startswith("--")
            ).strip()
            if statement:
                result.append(statement)
            pending = ""
    if pending.strip() and any(not part.strip().startswith("--") for part in pending.strip().splitlines()):
        raise ValueError(f"Incomplete statement at the end of the script: {pending.strip()[:80]}")
    return result
