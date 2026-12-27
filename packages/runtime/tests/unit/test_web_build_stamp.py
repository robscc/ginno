"""Exercise the real web target against a small, isolated fake Next export."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def web(tmp_path):
    if not shutil.which("make") or not shutil.which("bash"):
        pytest.skip("the desktop build requires make and bash")
    root = Path(__file__).resolve().parents[4]
    shutil.copy(root / "Makefile", tmp_path)
    (tmp_path / "scripts").mkdir()
    shutil.copy(root / "scripts/build_web.py", tmp_path / "scripts")
    app = tmp_path / "apps/web"
    for folder in ("src", "messages", "public"):
        (app / folder).mkdir(parents=True)
    for name in ("package.json", "next.config.mjs", "tailwind.config.ts", "tsconfig.json"):
        (app / name).touch()
    (tmp_path / "pnpm-lock.yaml").touch()
    config = tmp_path / "packages/runtime/src/ginno_runtime/codex_capabilities.json"
    config.parent.mkdir(parents=True)
    config.touch()
    (app / "src/page.tsx").write_text("v1")
    pnpm = tmp_path / "pnpm"
    pnpm.write_text("""#!/bin/bash
set -eu
cd "$TEST_WEB"
echo build >> calls
id="build-$(wc -l < calls | tr -d ' ')"
if [[ "$MODE" == no_op ]]; then exit 0; fi
mkdir -p .next "$GINNO_NEXT_EXPORT_DIR"/_next/static/chunks
echo "$id" > .next/BUILD_ID
if [[ "$MODE" == stale ]]; then exit 0; fi
echo "<html>$id<script src='/_next/static/chunks/app.js'></script></html>" > "$GINNO_NEXT_EXPORT_DIR"/index.html
if [[ "$MODE" == fail ]]; then exit 1; fi
if [[ "$MODE" == incomplete ]]; then
  echo unrelated > "$GINNO_NEXT_EXPORT_DIR"/_next/static/chunks/other.js
  echo old > "$GINNO_NEXT_EXPORT_DIR"/_next/static/chunks/app.js
  mv "$GINNO_NEXT_EXPORT_DIR"/_next/static/chunks/app.js "$GINNO_NEXT_EXPORT_DIR"/_next/static/chunks/old.js
  exit 0
fi
if [[ "$MODE" == changed ]]; then touch src/late.ts; fi
cat src/page.tsx > "$GINNO_NEXT_EXPORT_DIR"/_next/static/chunks/app.js
cp -R public/. "$GINNO_NEXT_EXPORT_DIR/"
""")
    pnpm.chmod(0o755)

    def build(mode="ok"):
        env = {
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "TEST_WEB": str(app),
            "MODE": mode,
        }
        result = subprocess.run(
            ["make", "-o", "pnpm-deps", "web"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert (result.returncode == 0) == (mode == "ok"), result.stdout + result.stderr
        return len((app / "calls").read_text().splitlines())

    return app, build


def test_cache_binds_input_paths_to_the_complete_export(web):
    app, build = web
    assert build() == build() == 1
    (app / "src/page.tsx").write_text("v2")
    assert build() == 2
    chunk = app / "out/_next/static/chunks/app.js"
    chunk.write_text("v1")
    assert build() == 3
    assert chunk.read_text() == "v2"
    (app / "out/index.html").unlink()
    assert build() == 4
    (app / "src/page.tsx").rename(app / "src/renamed page.tsx")
    (app / "src/page.tsx").touch()
    assert build() == 5


@pytest.mark.parametrize("mode", ["no_op", "stale", "fail", "incomplete", "changed"])
def test_stale_or_failed_build_cannot_be_packaged(web, mode):
    app, build = web
    assert build() == 1
    (app / "src/page.tsx").write_text("v2")
    old = (app / "out/index.html").read_bytes()
    assert build(mode) == 2
    assert (app / "out/index.html").read_bytes() == old
    assert not list(app.glob(".ginno-export-*"))
    assert not (app.parents[1] / ".build-cache/web.stamp").exists()
    assert build() == 3
    assert (app / "out/_next/static/chunks/app.js").read_text() == "v2"


def test_rebuild_preserves_unchanged_assets_and_removes_obsolete_files(web):
    app, build = web
    (app / "public/icon.png").write_bytes(b"duck")
    (app / "public/old.svg").write_bytes(b"old")
    assert build() == 1
    icon = app / "out/icon.png"
    os.utime(icon, (1234567890, 1234567890))
    before = icon.stat()
    (app / "src/page.tsx").write_text("v2")
    (app / "public/old.svg").unlink()
    assert build() == 2
    assert not (app / "out/old.svg").exists()
    assert icon.stat().st_ino == before.st_ino
    assert icon.stat().st_mtime_ns == before.st_mtime_ns
    (app / "public/icon.png").write_bytes(b"DUCK")
    assert build() == 3
    assert icon.read_bytes() == b"DUCK"
    assert build() == 3
