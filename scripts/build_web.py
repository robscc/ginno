"""Reuse a Next.js export only when both inputs and exported files still match."""

import hashlib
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
    return digest(ROOT, files)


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


def main(out, stamp):
    source = inputs()
    previous = build_id()
    if stamp.is_file():
        cached = stamp.read_text().strip()
        if cached.startswith(source + " ") and cached == export_stamp(
            out, source, previous
        ):
            print("⏭️  web 未变，跳过 next build")
            return
        stamp.unlink()

    subprocess.run(
        ["pnpm", "--filter", "@ginno/web", "--fail-if-no-match", "build"],
        cwd=ROOT,
        check=True,
    )
    current = build_id()
    value = export_stamp(out, source, current)
    if not value or current == previous:
        sys.exit(
            "Next.js 未生成新的有效静态页面，停止打包。请检查 apps/web/out 和 .next/BUILD_ID。"
        )
    if inputs() != source:
        sys.exit("前端构建期间输入文件发生变化，请重新构建。")
    stamp.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=stamp.parent, delete=False) as tmp:
        tmp.write(value + "\n")
    Path(tmp.name).replace(stamp)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
