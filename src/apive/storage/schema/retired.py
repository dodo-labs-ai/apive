"""Retired tables and columns: a removal declared one release and dropped the next (OSS ADR 0063, decision 8).

Each module lists what its code stopped using beside its migrations. The
contract migration that drops an entry names it in ``fulfils``. One test per
repository expects :func:`problems` to return nothing, so a use left behind,
a drop that is due, a drop shipped early and a drop of data that cannot be
derived again without an export each fail the suite. :func:`hide` drops the
retired objects from a test database after it is migrated, so a use the text
scan missed fails as a missing table or column. Nothing at run time, in the
ledger or in the database knows about retirement.
"""

from __future__ import annotations

import ast
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from apive.storage.schema.runner import CONTRACT, Export

if TYPE_CHECKING:
    from apive.storage.schema.runner import SchemaModule

__all__ = ["Retired", "hide", "problems"]


@dataclass(frozen=True)
class Retired:
    """A table (``TABLE``) or column (``TABLE.COLUMN``) the module's code no longer uses."""

    name: str
    retired_in: str
    """The release, or for an unnumbered release the date, whose code stopped using it."""
    drop_from: str
    """The first release, or date, whose contract migration may drop it, and must."""
    derivable: bool
    """Whether its data can be derived again; one that cannot is exported before the drop."""

    @property
    def table(self) -> str:
        return self.name.split(".")[0]

    @property
    def column(self) -> str | None:
        return self.name.split(".")[1] if "." in self.name else None


def problems(module: SchemaModule, *, release: str) -> list[str]:
    """What is wrong with ``module``'s retired list at ``release``, a version or an ISO date."""
    found = [
        f"{entry.name} is dropped from {entry.drop_from}, not after {entry.retired_in}: drop it a release later"
        for entry in module.retired
        if _key(entry.drop_from) <= _key(entry.retired_in)
    ]
    entries = {entry.name: entry for entry in module.retired}
    fulfilled: dict[str, Any] = {}
    for migration in module.migrations:
        if migration.kind == CONTRACT and not migration.fulfils:
            found.append(
                f"{module.name} contract migration {migration.version} fulfils no retired entry: declare what it drops first"
            )
        # SQL and callable steps can both remove data. Require exports first.
        exported: set[str] = set()
        for step in migration.steps:
            if not isinstance(step, Export):
                break
            exported.update(step.covers)
        for name in migration.fulfils:
            entry = entries.get(name)
            if entry is None:
                found.append(
                    f"{module.name} migration {migration.version} fulfils {name}, which is not retired: declare it first"
                )
                continue
            fulfilled[name] = migration
            if _key(release) < _key(entry.drop_from):
                found.append(
                    f"{name} is dropped before {entry.drop_from}: ship the drop a release after its code stopped using it"
                )
            if not entry.derivable and name not in exported:
                found.append(
                    f"{name} cannot be derived again: add an export step before migration {migration.version} drops it"
                )
    for entry in module.retired:
        if entry.name not in fulfilled and _key(release) >= _key(entry.drop_from):
            found.append(f"{entry.name} is due: write a {module.name} contract migration that fulfils it")
        if entry.name not in fulfilled:
            found += [
                f"{entry.name} is retired but {path} still names it: remove the use, or remove the entry"
                for path in _uses(module, entry)
            ]
    return found


# A literal that creates objects is a baseline or a migration, which names
# what it later retires; adapter SQL that reads or writes a table does not.
_DDL = re.compile(r"\bCREATE\s+(?:UNIQUE\s+|VIRTUAL\s+)?(?:TABLE|INDEX|TRIGGER)\b", re.IGNORECASE)


def _uses(module: SchemaModule, entry: Retired) -> list[str]:
    """The source files with a string literal that names the table, and the column for a column entry."""
    table = re.compile(rf"\b{re.escape(entry.table)}\b", re.IGNORECASE)
    column = re.compile(rf"\b{re.escape(entry.column)}\b", re.IGNORECASE) if entry.column else None
    used = []
    for root in module.sources:
        for path in sorted(root.rglob("*.py")) if root.is_dir() else [root]:
            for literal in _literals(path):
                if _DDL.search(literal) or not table.search(literal):
                    continue
                if column is None or column.search(literal):
                    used.append(str(path))
                    break
    return used


def _literals(path: Path) -> list[str]:
    return [
        node.value
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def _key(release: str) -> Any:
    try:
        return date.fromisoformat(release)
    except ValueError:
        from packaging.version import Version

        return Version(release)


def hide(connection: sqlite3.Connection, modules: Sequence[SchemaModule]) -> None:
    """Drop every retired object the modules have not dropped yet from a migrated test database."""
    for module in modules:
        dropped = {name for migration in module.migrations for name in migration.fulfils}
        for entry in module.retired:
            if entry.name in dropped:
                continue
            if entry.column is None:
                connection.execute(f'DROP TABLE IF EXISTS "{entry.table}"')
            else:
                connection.execute(f'ALTER TABLE "{entry.table}" DROP COLUMN "{entry.column}"')
    connection.commit()
