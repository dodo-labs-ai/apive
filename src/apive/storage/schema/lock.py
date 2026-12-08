"""A module's lock file, which states the structure its migrations produce, and its sum file, which pins them.

The lock file is generated from a database built by the module's baseline
and migrations, and committed: a migration's pull request changes it. It
never drives a change; a database is compared with it when existing tables
are adopted, at the end of a prepare that applied something, in CI and on
demand. Each table maps to its type, its columns (sorted by name, so a
column a migration added compares equal to one a baseline created), its
indexes and its triggers, in the form the adapter's catalog reader returns.

The sum file holds one hash per migration. A merged migration is never
edited, so regenerating it only appends: it refuses a hash that changed.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from apive.storage.schema.runner import SchemaModule

__all__ = ["compare", "read_lock", "read_sums", "sums", "write_lock"]


def read_lock(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_lock(path: Path, catalog: Mapping[str, Any]) -> None:
    """Write ``catalog`` with one line per column, index and trigger, so a migration's diff shows what it changed."""
    tables = []
    for table, parts in sorted(catalog.items()):
        lines = []
        for part, value in sorted(parts.items()):
            if isinstance(value, list) and value:
                entries = ",\n".join(f"      {json.dumps(entry, sort_keys=True)}" for entry in value)
                lines.append(f'    "{part}": [\n{entries}\n    ]')
            else:
                lines.append(f'    "{part}": {json.dumps(value, sort_keys=True)}')
        tables.append(f"  {json.dumps(table)}: {{\n" + ",\n".join(lines) + "\n  }")
    path.write_text("{\n" + ",\n".join(tables) + "\n}\n", encoding="utf-8")


def compare(actual: Mapping[str, Any], expected: Mapping[str, Any]) -> Iterator[str]:
    """Describe each way the ``actual`` tables differ from the ``expected`` ones; tables only ``actual`` holds are not read."""
    for table, want in sorted(expected.items()):
        have = actual.get(table)
        if have is None:
            yield f"{table} is missing"
            continue
        for part in sorted(want.keys() | have.keys()):
            wanted, had = want.get(part), have.get(part)
            if wanted == had:
                continue
            if isinstance(wanted, list) and isinstance(had, list):
                missing = [entry for entry in wanted if entry not in had]
                extra = [entry for entry in had if entry not in wanted]
                yield f"{table} {part}: missing {_short(missing)}, unexpected {_short(extra)}"
            else:
                yield f"{table} {part}: expected {wanted!r}, found {had!r}"


def _short(entries: list[Any]) -> str:
    return json.dumps(entries, sort_keys=True) if entries else "none"


def sums(module: SchemaModule) -> dict[int, str]:
    """The hash of the baseline and of each migration of ``module``, by version."""
    result = {module.baseline.version: _digest(("baseline", module.baseline.name, _steps(module.baseline.steps)))}
    for migration in module.migrations:
        result[migration.version] = _digest(
            (
                migration.name,
                migration.kind,
                migration.requires_core,
                list(migration.fulfils),
                _steps(migration.steps),
            )
        )
    return result


def read_sums(path: Path) -> dict[int, str]:
    if not path.exists():
        return {}
    entries = (line.split() for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    return {int(version): digest for version, digest in entries}


def write_sums(path: Path, values: Mapping[int, str]) -> None:
    path.write_text("".join(f"{version} {digest}\n" for version, digest in sorted(values.items())), encoding="utf-8")


def _steps(steps: Any) -> list[str]:
    from apive.storage.schema.runner import Export

    texts = []
    for step in steps:
        if isinstance(step, str):
            texts.append(" ".join(step.split()))
        else:
            function = step.run if isinstance(step, Export) else step
            kind = "export" if isinstance(step, Export) else "step"
            texts.append(f"{kind}:{inspect.getsource(function)}")
    return texts


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()
