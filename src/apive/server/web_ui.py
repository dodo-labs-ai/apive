"""Serve the packaged admin application on the local API origin."""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import FastAPI


class WebAssetsUnavailableError(RuntimeError):
    """No local admin build is available."""


def resolve_web_assets_dir(override: Path | None = None) -> Path:
    candidates = (
        override,
        Path(str(resources.files("apive").joinpath("web_assets"))),
        Path(__file__).resolve().parents[3] / "admin" / "dist",
    )
    for directory in candidates:
        if directory is None:
            continue
        root = directory.resolve()
        index = (root / "index.html").resolve()
        if index.is_relative_to(root) and index.is_file():
            return root
    raise WebAssetsUnavailableError(
        "The admin UI is unavailable. Run `cd admin && npm ci && npm run build` or start the API with `apive api`."
    )


def mount_admin_ui(app: FastAPI, assets_dir: Path) -> None:
    """Register last, leaving every API and discovery URL to the server."""
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    root = assets_dir.resolve()

    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    def serve_admin(full_path: str):
        if (
            full_path.partition("/")[0] in {"api", ".well-known"}
            or ".." in full_path.split("/")
            or "\\" in full_path
            or "\0" in full_path
        ):
            raise HTTPException(404)
        try:
            candidate = (root / full_path).resolve()
            if not candidate.is_relative_to(root):
                raise HTTPException(404)
            if not candidate.is_file():
                candidate = (root / "index.html").resolve()
                if not candidate.is_relative_to(root) or not candidate.is_file():
                    raise HTTPException(404)
        except (OSError, RuntimeError, ValueError):
            raise HTTPException(404) from None
        immutable = candidate.is_relative_to(root / "assets")
        return FileResponse(
            candidate,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "public, max-age=31536000, immutable" if immutable else "no-cache",
            },
        )
