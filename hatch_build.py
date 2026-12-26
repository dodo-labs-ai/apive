"""Ship the built Admin UI in both release archives."""

import os
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root)
        dist = root / "admin" / "dist"
        files = build_data["force_include"]
        if self.target_name == "sdist":
            files[str(root / "hatch_build.py")] = "hatch_build.py"
        if (dist / "index.html").is_file():
            files[str(dist)] = "admin/dist" if self.target_name == "sdist" else "apive/web_assets"
        elif os.getenv("APIVE_REQUIRE_WEB_ASSETS") == "1":
            raise RuntimeError(
                "admin/dist/index.html is missing; run 'cd admin && npm ci && npm run build' "
                "before building release distributions."
            )
