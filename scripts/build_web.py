"""Reuse a Next.js export only when both inputs and exported files still match."""

import hashlib
import os
import shutil
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/web"


def digest(root, files):
    result = hashlib.sha256()
    for path in sorted(files):
        if path.is_file():
            result.update(path.relative_to(root).as_posix().encode() + b"\0")
            result.update(hashlib.sha256(path.read_bytes()).digest())
    return result.hexdigest()


def inputs():
    files = [
        ROOT / "pnpm-lock.yaml",
        ROOT / "pnpm-workspace.yaml",
        ROOT / "packages/runtime/src/ginno_runtime/codex_capabilities.json",
        WEB / "package.json",
        WEB / "tsconfig.json",
        Path(__file__).resolve(),
    ]
    for name in ("src", "messages", "public"):
        files.extend((WEB / name).rglob("*"))
    for name in ("next", "tailwind", "postcss"):
        files.extend(WEB.glob(f"{name}.config.*"))
    # A plain export and the bundled Chromium host require different tab registries.
    flags = (os.getenv("NEXT_PUBLIC_GINNO_EMBEDDED_BROWSER", "0"), os.getenv("NEXT_PUBLIC_GINNO_CEF_LAB", "0"))
    return hashlib.sha256(f"{digest(ROOT, files)}:{flags}".encode()).hexdigest()


def build_id():
    try:
        return (WEB / ".next/BUILD_ID").read_text().strip()
    except FileNotFoundError:
        return ""


def export_stamp(out, source, build):
    index = out / "index.html"
    html = index.read_bytes() if index.is_file() else b""
    if not build or build.encode() not in html:
        return None
    # Next's static export uses root-relative script URLs. An unrelated chunk
    # left by an earlier build must not make a partial export look complete.
    chunks = re.findall(
        rb"<script\b[^>]*\bsrc=[\"'](/_next/static/chunks/[^\"'?]+\.js)", html
    )
    if not chunks or not all((out / path[1:].decode()).is_file() for path in chunks):
        return None
    return f"{source} {build} {digest(out, out.rglob('*'))}"


def publish(stage, out):
    """Consume a verified export, leaving unchanged files and their mtimes intact."""
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise ValueError(f"Invalid export directory: {out}")
    out.mkdir(exist_ok=True)
    stale = {p.name: p for p in out.iterdir()}
    for src in stage.iterdir():
        dst = out / src.name
        previous = stale.pop(src.name, None)
        if previous is not None:
            if dst.is_symlink():
                dst.unlink()
            elif src.is_dir() and dst.is_dir():
                publish(src, dst)
                continue
            elif dst.is_dir():
                shutil.rmtree(dst)
            elif src.is_dir():
                dst.unlink()
            elif dst.is_file() and src.stat().st_size == dst.stat().st_size and src.read_bytes() == dst.read_bytes():
                continue
        src.replace(dst)
    for path in stale.values():
        if not path.is_symlink() and path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


def main(out, stamp, *, force=False):
    if out.absolute() != WEB / "out" or out.is_symlink():
        sys.exit("只允许同步 apps/web/out 目录。")
    source = inputs()
    previous = build_id()
    if stamp.is_file():
        cached = stamp.read_text().strip()
        if not force and cached.startswith(source + " ") and cached == export_stamp(
            out, source, previous
        ):
            print("⏭️  web 未变，跳过 next build")
            return
        stamp.unlink()

    # Next clears its export directory. Keep that work away from the live out/.
    with tempfile.TemporaryDirectory(prefix=".ginno-export-", dir=WEB) as tmp:
        stage = Path(tmp)
        subprocess.run(
            ["pnpm", "--filter", "@ginno/web", "--fail-if-no-match", "exec", "next", "build"],
            cwd=ROOT,
            env={**os.environ, "GINNO_NEXT_EXPORT_DIR": stage.name},
            check=True,
        )
        current = build_id()
        value = export_stamp(stage, source, current)
        if not value or current == previous:
            sys.exit("Next.js 未生成新的有效静态页面，停止打包。")
        if inputs() != source:
            sys.exit("前端构建期间输入文件发生变化，请重新构建。")
        publish(stage, out)
        if export_stamp(out, source, current) != value:
            sys.exit("静态页面同步校验失败，停止打包。")
    stamp.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=stamp.parent, delete=False) as tmp:
        tmp.write(value + "\n")
    Path(tmp.name).replace(stamp)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main(WEB / "out", ROOT / ".build-cache/web.stamp", force=True)
    else:
        main(Path(sys.argv[1]), Path(sys.argv[2]))
