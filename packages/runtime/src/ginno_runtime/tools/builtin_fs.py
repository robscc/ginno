"""Filesystem helpers for the built-in tools (split out of tools/builtin.py).

Per-path read/write locks, atomic writes + readback verification, the code
marker trailer, the code-panel baseline snapshot, the write diff and the
edit receipt. Every name is re-exported from :mod:`tools.builtin`, so existing
imports and test monkeypatch surfaces (``builtin._atomic_write_text`` …) keep
working unchanged.
"""

from __future__ import annotations

import contextlib
import difflib
import os
import threading
import weakref
from collections.abc import Callable
from pathlib import Path

from ..files.code_changes import encode_code_marker
from .action_evidence import MISMATCH, UNVERIFIED, VERIFIED, ActionEvidence
from .path_policy import _realpath_str

class _RWLock:
    """单进程读写锁：读共享、写独占、写优先。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    def acquire_read(self) -> None:
        with self._cond:
            while self._writer or self._waiting_writers:
                self._cond.wait()
            self._readers += 1

    def release_read(self) -> None:
        with self._cond:
            self._readers -= 1
            if self._readers == 0:
                self._cond.notify_all()

    def acquire_write(self) -> None:
        with self._cond:
            self._waiting_writers += 1
            while self._readers or self._writer:
                self._cond.wait()
            self._waiting_writers -= 1
            self._writer = True

    def release_write(self) -> None:
        with self._cond:
            self._writer = False
            self._cond.notify_all()

    def read_guard(self) -> "contextlib.AbstractContextManager[None]":
        return _guard(self.acquire_read, self.release_read)

    def write_guard(self) -> "contextlib.AbstractContextManager[None]":
        return _guard(self.acquire_write, self.release_write)


@contextlib.contextmanager
def _guard(acquire: Callable[[], None], release: Callable[[], None]):
    acquire()
    try:
        yield
    finally:
        release()


_PATH_RW_LOCKS: "weakref.WeakValueDictionary[str, _RWLock]" = weakref.WeakValueDictionary()
_PATH_RW_LOCKS_GUARD = threading.Lock()


def _path_rw_lock(p: Path) -> _RWLock:
    key = _realpath_str(p)
    with _PATH_RW_LOCKS_GUARD:
        lk = _PATH_RW_LOCKS.get(key)
        if lk is None:
            lk = _PATH_RW_LOCKS[key] = _RWLock()
        return lk


def _atomic_write_text(p: Path, text: str) -> None:
    """tempfile → os.replace 原子写。外部观察者（code panel / bash）因此不会
    读到 write_text 的截断窗口（事故里 edit 结果的 version 标记出现过
    ``0:<mtime>`` 的 stat 快照，即他线程刚 truncate 未写入的瞬间）。"""
    tmp = p.with_name(p.name + ".ginno-tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def _verify_write(p: Path, expected: str) -> ActionEvidence:
    """Compare bytes under the writer lock, bounding extra memory even for large files."""
    try:
        with p.open("rb") as stream:
            for offset in range(0, len(expected), 65536):
                chunk = expected[offset:offset + 65536].encode("utf-8")
                if stream.read(len(chunk)) != chunk:
                    return MISMATCH
            return MISMATCH if stream.read(1) else VERIFIED
    except OSError:
        return UNVERIFIED


def _code_marker(p: Path, op: str) -> str:
    """``<!--ginno-code:[...]-->`` trailer for a file this tool just wrote.

    Code-panel S3 (design §4.2-3): the marker is the transport for
    ``code.changed`` — the WS layer parses it, everyone else strips it (agent
    node, tool bubbles). ``op`` distinguishes ``write_file`` from ``edit_file``.

    ``version`` is re-``stat``-ed HERE, after the write, as
    ``f"{size}:{st_mtime_ns}"`` — byte-identical to what ``api/code.py``'s
    ``read``/``write`` return, which is what lets the panel reuse its conflict
    bar for a pushed change (brief §0). ``""`` when the stat fails (the tree
    mark is still worth emitting; the panel is merely conservative).
    """
    try:
        st = p.stat()
        version = f"{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        version = ""
    return "\n" + encode_code_marker([{"path": str(p), "op": op, "version": version}])


def _baseline_snapshot(p: Path, session_id: str | None) -> None:
    """Code-panel live-diff baseline (docs/code-panel-diff-design.md §6.1).

    Snapshot the pre-write content of ``p`` on this session's FIRST write to it
    (files/baselines.py keeps the first-write-wins rule). Decoration only:
    never break a tool call over the snapshot.
    """
    if not session_id:
        return
    try:
        from ..files.baselines import snapshot_before_write

        snapshot_before_write(session_id, p)
    except Exception:  # noqa: BLE001 — best-effort decoration
        pass


def _native_write_diff(p: Path, path: str, content: str) -> dict | None:
    from ..editdiff import MAX_BYTES, make_edit_diff

    before = None
    before_partial = False
    try:
        if p.is_file():
            with p.open("rb") as source:
                previous = source.read(MAX_BYTES + 1)
            if b"\0" in previous:
                return None
            before_partial = len(previous) > MAX_BYTES
            before = previous[:MAX_BYTES].decode("utf-8", errors="replace")
    except OSError:
        return None
    after = content.encode("utf-8")
    diff = make_edit_diff("add" if before is None else "overwrite", path, before,
                          after[:MAX_BYTES].decode("utf-8", errors="replace"))
    if diff and (before_partial or len(after) > MAX_BYTES):
        diff["truncated"] = True
    return diff


# edit_file 成功回执里 diff 的字符上限（对齐 oppi 的 EDIT_SNIPPET_CHARS）：只给模型
# 确认「改对地方了」的上下文，超出即截断并提示 read_file，避免大段 new 回灌占窗口。
EDIT_DIFF_MAX_CHARS = 3000


def _edit_receipt(p: Path, before: str, after: str, note: str = "") -> str:
    """``edited <path> (1 replacement). Changed lines (- old, + new):`` + 带行号的
    unified diff（- / + 行）。只返回 "ok" 时模型会重新 read_file 确认（Harness
    Leaderboard 实测重读率 15–27%，回传变更行后降到 9–12%）。diff 超
    EDIT_DIFF_MAX_CHARS 截断并提示 read_file。"""
    # lineterm="" + 逐行拼接：文件末尾无换行时 - / + 行也不会粘连在一起。
    lines = difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        fromfile=str(p),
        tofile=str(p),
        n=1,
        lineterm="",
    )
    diff = "\n".join(lines) + "\n"
    if len(diff) > EDIT_DIFF_MAX_CHARS:
        diff = diff[:EDIT_DIFF_MAX_CHARS] + "\n[... diff cut; read_file the file to see the rest]\n"
    return f"edited {p} (1 replacement){note}. Changed lines (- old, + new):\n{diff}"
