"""Persist the omitted middle of oversized tool output (experimental).

Plan E2 middle-truncates every ToolMessage before it enters history: one huge
``read_file``/MCP result would otherwise be re-sent in full on every later
request. The cut middle used to be lost. With ``context.tool_output_offload``
set to ``"spill"`` the full output is first written under the session's
workspace (``.ginno-tool-out/``) and the marker names the file, so the model
pages it back with the ordinary ``read_file``. No new tool is introduced: the
tools array stays byte-stable for the prompt cache and the disclosure catalog.

The files are a recovery window, not an archive: count and size capped, oldest
deleted first. Any failure (unwritable base, oversize) degrades to the plain
middle-truncation marker — saving must never break a tool call.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

from .lang import t
from .truncation import truncate_middle

OFFLOAD_DIR = ".ginno-tool-out"
MAX_FILES = 20
MAX_FILE_BYTES = 5 * 1024 * 1024

OFFLOAD_MARKER = "[输出过长已落盘"
OFFLOAD_MARKER_EN = "[output saved to disk: "


def base_dir(workspace: str | None, primary_path: str | None = None) -> Path:
    """The directory file tools resolve relative paths against (same rule as builtin)."""
    base = Path(workspace).expanduser() if workspace else Path.cwd()
    if primary_path:
        candidate = Path(primary_path).expanduser()
        if candidate.is_dir():
            base = candidate
    return base


def _sweep(directory: Path, keep: Path) -> None:
    """Drop the oldest files once the directory holds more than MAX_FILES."""
    files: list[tuple[int, Path]] = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for path in entries:
        try:
            files.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    excess = len(files) - MAX_FILES
    if excess <= 0:
        return
    for _, path in sorted(files):
        if excess <= 0:
            break
        if path == keep:
            continue
        try:
            path.unlink()
            excess -= 1
        except OSError:
            continue


def save(content: str, base_dir: Path | None, label: str = "tool") -> str | None:
    """Write ``content`` under ``base_dir/OFFLOAD_DIR``; return the relative path.

    ``None`` means nothing was saved and the caller must fall back.
    """
    if base_dir is None or not content or len(content.encode("utf-8", errors="replace")) > MAX_FILE_BYTES:
        return None
    try:
        slug = re.sub(r"[^A-Za-z0-9]+", "-", label).strip("-")[:40] or "tool"
        directory = base_dir / OFFLOAD_DIR
        if directory.is_symlink():
            return None
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{slug}-{uuid.uuid4().hex[:8]}.txt"
        with path.open("x", encoding="utf-8", errors="replace") as handle:
            handle.write(content)
    except (OSError, ValueError):
        return None
    _sweep(directory, path)
    return f"{OFFLOAD_DIR}/{path.name}"


def _lines(text: str) -> int:
    return text.count("\n") + 1


def truncate(content: str, max_chars: int, *, base_dir: Path | None, label: str = "tool") -> str:
    """``truncate_middle`` with the omitted middle saved to disk when possible."""
    if max_chars <= 0 or len(content) <= max_chars:
        return content
    saved = save(content, base_dir, label)
    if saved is None:
        return truncate_middle(content, max_chars)
    n = len(content)
    head_budget = int(max_chars * 0.6)
    tail_budget = max_chars - head_budget
    head = content[:head_budget]
    tail = content[n - tail_budget:] if tail_budget > 0 else ""
    # 1-based line numbers of the omitted span, matching read_file's "lines a–b of N".
    first = _lines(head)
    kept = content[: n - tail_budget]
    last = max(kept.count("\n") if tail and kept.endswith("\n") else _lines(kept), first)
    marker = t(
        f"\n{OFFLOAD_MARKER_EN}original {n} chars; kept head {head_budget} + tail {tail_budget}; "
        f"omitted {n - head_budget - tail_budget} chars (lines {first}-{last} of {_lines(content)}). "
        f"The full output is saved at {saved} — read it with read_file (offset/limit) to retrieve any part.]\n",
        f"\n{OFFLOAD_MARKER}：原文 {n} 字符，保留头部 {head_budget} + 尾部 {tail_budget}，"
        f"省略中间 {n - head_budget - tail_budget} 字符（第 {first}–{last} 行，全文 {_lines(content)} 行）。"
        f"全文已保存到 {saved}，可用 read_file 按 offset/limit 翻页取回任意部分。]\n",
    )
    return head + marker + tail
