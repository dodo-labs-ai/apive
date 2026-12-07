#!/usr/bin/env python3
"""Write the Admin API OpenAPI document that the admin UI generates its types from.

The document is the open-source app's routes joined with the Memory module's
part, ``admin/openapi/memory.json``: the paths and schemas of the routes a
Cloud server adds (OSS ADR 0062). The admin UI serves both kinds of server, so
its types cover both. This repository cannot generate that part: Apive Cloud
writes it from the routers it serves, and its tests fail while the part of the
commit it pins differs from them, so a change to a Memory route lands here as
a new ``memory.json`` before Cloud pins it.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from apive.config import AppConfig
from apive.server.admin_api import create_admin_app


MEMORY_PART = Path(__file__).resolve().parents[1] / "admin" / "openapi" / "memory.json"

# Routes that serve GET and HEAD share one operation id in FastAPI's document.
# HEAD carries no body the admin UI reads, so it is left out.
OMITTED_METHODS = frozenset({"head"})


def export_openapi() -> str:
    """Return the Admin API OpenAPI document as stable, sorted JSON."""
    app = create_admin_app(config=AppConfig())
    document = app.openapi()
    _join(document, json.loads(MEMORY_PART.read_text()))
    for operations in document["paths"].values():
        for method in OMITTED_METHODS & operations.keys():
            del operations[method]
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


def _join(document: dict, part: dict) -> None:
    """Add ``part``'s paths and schemas to ``document``; a name both define is an error."""
    for section, entries in (("paths", part["paths"]), ("schemas", part["components"]["schemas"])):
        target = document["paths"] if section == "paths" else document["components"]["schemas"]
        shared = sorted(set(target) & set(entries))
        if shared:
            raise ValueError(f"the Memory part redefines core {section}: {', '.join(shared)}")
        target.update(entries)
    schemas = document["components"]["schemas"]
    dangling = sorted(
        {ref for ref in _refs(part) if ref.removeprefix("#/components/schemas/") not in schemas}
    )
    if dangling:
        raise ValueError(f"the Memory part refers to schemas the document lacks: {', '.join(dangling)}")


def _refs(node: object) -> list[str]:
    if isinstance(node, dict):
        found = [node["$ref"]] if isinstance(node.get("$ref"), str) else []
        return found + [ref for value in node.values() for ref in _refs(value)]
    if isinstance(node, list):
        return [ref for value in node for ref in _refs(value)]
    return []


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Path of the JSON file to write.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Fail instead of writing when the file differs from the current document.",
    )
    args = parser.parse_args(argv)

    document = export_openapi()
    if args.check:
        current = args.output.read_text() if args.output.exists() else ""
        if current != document:
            print(f"{args.output} is stale; run `npm run gen:api` in admin/.", file=sys.stderr)
            return 1
        return 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(document)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
