"""Package the same client code from the checkout and from a standalone sdist."""

from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root)
        source = root / "src/apive"
        if not source.is_dir():
            source = root.parent.parent / "src/apive"
        if not (source / "main.py").is_file():
            raise RuntimeError("Missing canonical src/apive sources")
        files = build_data["force_include"]
        prefix = "apive"
        if self.target_name == "sdist":
            prefix = "src/apive"
            for name in ("README.md", "hatch_build.py"):
                files[str(root / name)] = name
        for path in sorted(source.rglob("*")):
            relative = path.relative_to(source)
            if {"__pycache__", "web_assets"} & set(relative.parts) or path.suffix == ".pyc":
                continue
            if path.is_file():
                files[str(path)] = f"{prefix}/{relative.as_posix()}"
