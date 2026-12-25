"""Release hooks must work both in a checkout and with only the unpacked sdist."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]


def test_release_requires_complete_assets_but_the_api_can_build_without_node(tmp_path):
    project = tmp_path / "project"
    for name in (
        "pyproject.toml",
        "hatch_build.py",
        "README.md",
        "LICENSE",
        "src/apive/__init__.py",
        "src/apive/main.py",
        "src/apive/interactive_cli/index.mjs",
    ):
        target = project / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)

    def run(*args, require=True, success=True):
        env = dict(os.environ, APIVE_REQUIRE_WEB_ASSETS="1" if require else "0")
        result = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
        assert (result.returncode == 0) == success, (args, result.stdout, result.stderr)
        return result.stdout + result.stderr

    verify = (sys.executable, ROOT / "scripts/verify_release_artifacts.py")
    for target in ("--wheel", "--sdist"):
        build = ("uv", "build", target, project, "--out-dir", "api")
        assert "admin/dist/index.html" in run(*build, success=False)
        run(*build, require=False)
    run(*verify, "api")
    assert "web_assets/index.html" in run(*verify, "api", "--require-web-assets", success=False)

    dist = project / "admin/dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>Apive</html>")
    (dist / "assets/app.js").write_text("export {}")
    run("uv", "build", project, "--out-dir", "incomplete")
    assert "*.css" in run(*verify, "incomplete", "--require-web-assets", success=False)
    (dist / "assets/app.css").write_text("body {}")
    for target in ("--wheel", "--sdist"):
        run("uv", "build", target, project, "--out-dir", "release")
    run(*verify, "release", "--require-web-assets")
    with tarfile.open(next((tmp_path / "release").glob("*.tar.gz"))) as archive:
        archive.extractall(tmp_path / "extracted", filter="data")
    shutil.rmtree(project)
    run("uv", "build", "--wheel", next((tmp_path / "extracted").iterdir()), "--out-dir", "rebuilt")
    with zipfile.ZipFile(next((tmp_path / "rebuilt").glob("*.whl"))) as wheel:
        assert wheel.read("apive/web_assets/index.html") == b"<html>Apive</html>"
        assert wheel.read("apive/web_assets/assets/app.css") == b"body {}"
