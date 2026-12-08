"""Regenerate the lock and sum files of SQLite schema modules.

``python -m apive.storage.schema package.module:MODULE ...`` names the
modules a database holds, the core first. Each is prepared in turn on a
scratch database; a module's lock file holds the tables its migrations
added, and a module that adopts existing tables also gets the lock file of
its baseline. The sum file gains a line for each new migration and refuses
one whose merged migration changed.
"""

from __future__ import annotations

import importlib
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing

from apive.storage.schema.lock import read_sums, sums, write_lock, write_sums
from apive.storage.schema.runner import SchemaModule, _run
from apive.storage.schema.sqlite import SqliteDialect, catalog


def load(spec: str) -> SchemaModule:
    path, _, attribute = spec.partition(":")
    return getattr(importlib.import_module(path), attribute)


def update(modules: Sequence[SchemaModule]) -> list[str]:
    """Rewrite each module's lock files and append its new sums; return the edited migrations it refused."""
    return [line for index in range(len(modules)) for line in write_files(modules[: index + 1])]


def write_files(modules: Sequence[SchemaModule]) -> list[str]:
    """Rewrite the lock files of the last of ``modules``, which a database holds after the others, and append its new sums."""
    module = modules[-1]
    write_lock(module.lock_path, _built(modules, baseline_only=False))
    if module.baseline.adopts:
        write_lock(module.baseline_lock_path, _built(modules, baseline_only=True))
    recorded, computed = read_sums(module.sum_path), sums(module)
    changed = [version for version, digest in recorded.items() if computed.get(version, digest) != digest]
    write_sums(module.sum_path, {**computed, **{version: recorded[version] for version in changed}})
    return [f"{module.name} migration {version} changed after it merged; write a new migration" for version in changed]


def _built(modules: Sequence[SchemaModule], *, baseline_only: bool) -> dict:
    """The tables of the last of ``modules`` in a scratch database that every one of them prepared."""
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as connection:
        dialect = SqliteDialect(connection)
        for module in modules:
            before = dialect.tables()
            last = module is modules[-1]
            for steps in [
                module.baseline.steps,
                *([] if last and baseline_only else [m.steps for m in module.migrations]),
            ]:
                with dialect.transaction():
                    _run(dialect, steps)
        return catalog(connection, dialect.tables() - before)


def main(argv: Sequence[str]) -> int:
    refused = update([load(spec) for spec in argv])
    for line in refused:
        print(line, file=sys.stderr)
    return 1 if refused else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
