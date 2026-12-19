"""The migration runner every module uses on every adapter (OSS ADR 0063).

A module owns tables in the workspace database and changes them only through
its own ordered migrations, which one ledger records under the module's name.
The runner owns the rules: the core migrates first, each migration commits
with its ledger entry in one transaction, a module whose ledger holds an entry
this release does not know is refused before anything is written, and a
database whose tables differ from the module's lock file is refused. A
:class:`Dialect` owns the database: the transaction and its lock, statements,
the ledger rows and the catalog.

``prepare`` applies what is pending; ``check_heads`` is what opening a
database does instead: it compares the ledger heads with the release's and
never issues DDL.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from apive.storage.recovery_points import UpgradeError
from apive.storage.schema.lock import compare, read_lock

logger = logging.getLogger(__name__)

__all__ = [
    "CONTRACT",
    "EXPAND",
    "Baseline",
    "Dialect",
    "Export",
    "Migration",
    "MigrationFailed",
    "SchemaBehindRelease",
    "SchemaBelowUpgradeStop",
    "SchemaMismatch",
    "SchemaModule",
    "SchemaNewerThanRelease",
    "check_heads",
    "pending",
    "prepare",
]

EXPAND = "expand"
"""Adds or relaxes; the previous release's code runs on the result."""
CONTRACT = "contract"
"""Removes or tightens; ships a release after the code stopped using what it removes."""

CORE = "core"


@dataclass(frozen=True)
class Export:
    """A step that writes data a contract migration is about to drop where an operator can restore it from."""

    run: Callable[[Any], None]
    covers: tuple[str, ...]
    """Retired object names preserved by this step, for the retirement check."""


Step = str | Callable[[Any], None] | Export
"""A SQL statement, or a bounded data fix run on the dialect's connection."""


@dataclass(frozen=True)
class Migration:
    """One change of a module's tables, applied once and never edited after it merges."""

    version: int
    name: str
    steps: Sequence[Step]
    kind: str = EXPAND
    requires_core: int | None = None
    """The core version a module migration needs applied first."""
    fulfils: Sequence[str] = ()
    """The retired entries a contract migration drops."""


@dataclass(frozen=True)
class Baseline:
    """A module's whole schema at one version: what a new database starts from."""

    version: int
    name: str
    steps: Sequence[Step]
    below: str
    """What to run first, for a database whose ledger is older than the baseline."""
    adopts: bool = False
    """Whether a database that holds the module's tables without ledger entries is adopted after verification."""
    adoptable: Callable[[Any], Sequence[str]] | None = None
    """Further checks of a database to adopt, returning what is wrong with it."""


@dataclass(frozen=True)
class SchemaModule:
    """A module's tables on one adapter: its baseline, its migrations and its committed files."""

    name: str
    baseline: Baseline
    migrations: Sequence[Migration]
    directory: Path
    """Holds ``<name>.lock.json``, ``<name>.sum`` and, for a module that adopts, ``<name>.baseline.lock.json``."""
    retired: Sequence[Any] = ()
    """The module's ``retired.Retired`` entries."""
    sources: Sequence[Path] = ()
    """The adapter code that must not name a retired object."""
    _versions: frozenset[int] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        versions = [self.baseline.version, *(migration.version for migration in self.migrations)]
        if versions != sorted(set(versions)):
            raise ValueError(f"The migrations of {self.name} must follow its baseline in increasing order.")
        object.__setattr__(self, "_versions", frozenset(versions))

    @property
    def head(self) -> int:
        return max(self._versions)

    @property
    def lock_path(self) -> Path:
        return self.directory / f"{self.name}.lock.json"

    @property
    def baseline_lock_path(self) -> Path:
        return self.directory / f"{self.name}.baseline.lock.json"

    @property
    def sum_path(self) -> Path:
        return self.directory / f"{self.name}.sum"

    def knows(self, version: int) -> bool:
        return version in self._versions


class Dialect(Protocol):
    """What the runner needs of one database."""

    connection: Any
    """Passed to a data-fix step."""

    def transaction(self) -> AbstractContextManager[None]:
        """Hold the ledger exclusively for one transaction, which commits when the block ends and rolls back when it raises."""

    def execute(self, sql: str) -> None: ...

    def applied(self) -> Mapping[str, set[int]]:
        """The ledger's versions per module; empty when the database has no ledger."""

    def record(self, module: str, version: int, name: str, *, applied_by: str) -> None: ...

    def tables(self) -> set[str]:
        """The names of the tables the database holds."""

    def catalog(self, tables: Collection[str]) -> dict[str, Any]:
        """The structure of ``tables`` in the lock file's form; a missing table is left out."""


class MigrationFailed(UpgradeError):
    """A pending migration failed and was rolled back."""


class SchemaNewerThanRelease(UpgradeError):
    """The database records a migration this release does not know."""


class SchemaBelowUpgradeStop(UpgradeError):
    """The database is older than a module's baseline, which this release cannot migrate from."""


class SchemaBehindRelease(UpgradeError):
    """The database has migrations pending, and opening it does not apply them."""


class SchemaMismatch(UpgradeError):
    """A module's tables differ from its lock file."""


def pending(applied: Mapping[str, Collection[int]], modules: Sequence[SchemaModule]) -> dict[str, list[int]]:
    """The versions each module has yet to apply, the baseline included for a module without entries."""
    result = {}
    for module in modules:
        done = set(applied.get(module.name, ()))
        versions = [] if done else [module.baseline.version]
        versions += [m.version for m in module.migrations if m.version not in done]
        if versions:
            result[module.name] = versions
    return result


def refuse_unknown(applied: Mapping[str, Collection[int]], modules: Sequence[SchemaModule]) -> None:
    """Refuse a module whose ledger is ahead of the release or below its baseline. Other modules' entries are not read."""
    for module in modules:
        versions = set(applied.get(module.name, ()))
        # Entries below the baseline are history a squash folded into it.
        unknown = sorted(v for v in versions if v > module.baseline.version and not module.knows(v))
        if unknown:
            raise SchemaNewerThanRelease(
                f"The database records {module.name} migration {max(unknown)}, which this release does not know: "
                f"a newer or another release wrote it. This release migrates {module.name} up to {module.head} "
                "and has not changed the database. Run the release that wrote it again."
            )
        if versions and module.baseline.version not in versions:
            raise SchemaBelowUpgradeStop(
                f"The database records {module.name} schema {max(versions)}, below the baseline "
                f"{module.baseline.version} this release starts from, and has not been changed. {module.baseline.below}"
            )


def check_heads(applied: Mapping[str, Collection[int]], modules: Sequence[SchemaModule]) -> None:
    """Refuse a database whose ledger heads differ from the release's: what opening does instead of migrating."""
    refuse_unknown(applied, modules)
    behind = pending(applied, modules)
    if behind:
        listed = ", ".join(f"{name} {', '.join(map(str, versions))}" for name, versions in behind.items())
        raise SchemaBehindRelease(
            f"The database has migrations pending ({listed}). Prepare it with this release before opening it."
        )


def prepare(dialect: Dialect, modules: Sequence[SchemaModule], *, release: str) -> list[tuple[str, int]]:
    """Bring each module's tables to its head, the core first, and return what was applied.

    Each migration, and a baseline or an adoption, commits with its ledger
    entry. The ledger is read again inside each transaction, so a database
    another process prepared meanwhile is left as it is. The last
    transaction of a module also compares its tables with the lock file,
    so a migration that does not produce them rolls back.
    """
    if any(module.name == CORE for module in modules[1:]):
        raise ValueError("The core migrates first.")
    with dialect.transaction():
        refuse_unknown(dialect.applied(), modules)
    done: list[tuple[str, int]] = []
    for module in modules:
        steps = _steps(module, pending(dialect.applied(), [module]).get(module.name, []))
        for index, (version, run) in enumerate(steps):
            last = index == len(steps) - 1
            with dialect.transaction():
                applied = dialect.applied()
                if version in applied.get(module.name, set()):
                    continue
                run(dialect, applied, release)
                if last:
                    _verify(dialect, module, module.lock_path)
            done.append((module.name, version))
            logger.info("Applied %s migration %d", module.name, version)
    return done


Run = Callable[[Dialect, Mapping[str, set[int]], str], None]


def _steps(module: SchemaModule, versions: Sequence[int]) -> list[tuple[int, Run]]:
    by_version = {migration.version: migration for migration in module.migrations}
    steps: list[tuple[int, Run]] = []
    for version in versions:
        if version == module.baseline.version:
            steps.append((version, lambda dialect, applied, release: _baseline(dialect, module, applied, release)))
        else:
            migration = by_version[version]
            steps.append(
                (version, lambda dialect, applied, release, m=migration: _apply(dialect, module, m, applied, release))
            )
    return steps


def _baseline(dialect: Dialect, module: SchemaModule, applied: Mapping[str, set[int]], release: str) -> None:
    baseline = module.baseline
    if applied.get(module.name):
        return
    held = read_lock(module.lock_path).keys() | (
        read_lock(module.baseline_lock_path).keys() if baseline.adopts else set()
    )
    existing = dialect.tables() & held
    if existing and not baseline.adopts:
        raise SchemaBelowUpgradeStop(
            f"The database holds {module.name} tables ({', '.join(sorted(existing))}) but no {module.name} "
            f"migration, and has not been changed. {baseline.below}"
        )
    if existing:
        expected = read_lock(module.baseline_lock_path)
        problems = list(compare(dialect.catalog(expected), expected))
        if baseline.adoptable is not None:
            problems += baseline.adoptable(dialect.connection)
        if problems:
            raise SchemaMismatch(
                f"The {module.name} tables of this database are not those of its baseline "
                f"{baseline.version}, so it cannot adopt them; nothing was changed: " + "; ".join(problems) + "."
            )
    else:
        try:
            _run(dialect, baseline.steps)
        except Exception as exc:
            raise MigrationFailed(
                f"The {module.name} baseline {baseline.version} failed and was rolled back; the database holds "
                f"no {module.name} tables. {type(exc).__name__}: {exc}."
            ) from exc
    dialect.record(module.name, baseline.version, baseline.name, applied_by=release)


def _apply(
    dialect: Dialect, module: SchemaModule, migration: Migration, applied: Mapping[str, set[int]], release: str
) -> None:
    if migration.requires_core is not None and migration.requires_core not in applied.get(CORE, set()):
        raise MigrationFailed(
            f"{module.name} migration {migration.version} ({migration.name}) needs core migration "
            f"{migration.requires_core}, which the database does not record; nothing was changed."
        )
    head = max(applied.get(module.name, {0}))
    try:
        _run(dialect, migration.steps)
    except Exception as exc:
        raise MigrationFailed(
            f"{module.name} migration {migration.version} ({migration.name}) failed and was rolled back; "
            f"the database stays at {module.name} schema {head}. {type(exc).__name__}: {exc}."
        ) from exc
    dialect.record(module.name, migration.version, migration.name, applied_by=release)


def _run(dialect: Dialect, steps: Sequence[Step]) -> None:
    for step in steps:
        if isinstance(step, str):
            dialect.execute(step)
        elif isinstance(step, Export):
            step.run(dialect.connection)
        else:
            step(dialect.connection)


def _verify(dialect: Dialect, module: SchemaModule, path: Path) -> None:
    expected = read_lock(path)
    problems = list(compare(dialect.catalog(expected), expected))
    if problems:
        raise SchemaMismatch(
            f"After its last migration the {module.name} tables differ from {path.name}, so that migration was "
            f"rolled back and the database stays at the {module.name} migration before it; it fails the same way "
            "until a release that corrects it: " + "; ".join(problems) + "."
        )
