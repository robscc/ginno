"""Built-in tools: Read / Grep / Glob / Write / Edit / Bash.

The session workspace is BOUND into the tools at construction time
(``build_builtin_tools(workspace)`` — plan F1, unfrozen 2026-08 after the
skill-install incident: the model had no way to know the workspace, omitted
the param, and the tools fell back to the sidecar cwd ``/``). The model
never sees a ``workspace`` parameter: relative paths resolve against the
session workspace, absolute paths pass through unchanged.

Context folders (docs/context-folders-design.md, M0): a session may mount
additional directories (``context_dirs``). Effects:

* ``primary_path`` — one mounted dir may be the PRIMARY working dir: it
  becomes the base for relative paths and the bash cwd. Falls back to the
  session files dir when unset.
* ``ro`` mounts are a HARD write constraint (write_file / edit_file refuse),
  independent of ``bypass_permissions``. Reads/greps work everywhere mounted.
* Paths OUTSIDE the mounted set keep the pre-feature behaviour (M0 decision:
  status quo — the only fences are the hard-deny roots below).

Every tool returns an ``[error] ...`` string instead of raising, so a bad
path degrades to a tool result the agent can react to — never a dead turn
(the 2026-08 incident ended in ``OSError: [Errno 22]`` from a whole-disk
glob and killed the whole turn).
"""

from __future__ import annotations

import contextlib
import difflib
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import weakref
from collections.abc import Callable
from pathlib import Path

from langchain_core.tools import BaseTool, tool

from ginno_runtime import jsonx as json

from .. import paths
from ..files.code_changes import encode_code_marker
from ..lang import t
from ..mcp.session import is_scoped_trust_path
from .action_evidence import MISMATCH, REJECTED, UNKNOWN, UNVERIFIED, VERIFIED, ActionEvidence
from .native_result import (
    NativeBudgetExpired,
    NativeToolResult,
    check_native_budget,
    check_native_guard,
    native_execution,
    native_failure,
    native_tool,
)
from .path_policy import (
    _base,
    _deny_msg,
    _deny_policy,
    _fs_root_guard,
    _inside,
    _path_denied,
    _protected_search_root,
    _realpath_str,
    _ws,
    mount_access,
    resolve_mounts,
)
from .session_scope import SessionScope
from .shell_tool import BASH_SPILL_DIR, _build_shell_tool

# A runaway glob (e.g. ``**`` under a huge tree) used to stream the entire
# filesystem listing into the context; cap it like grep_files does.
GLOB_MAX_HITS = 500
# Wall-clock + traversal budgets for glob/grep walks (2026-09-25: a pattern
# matching NOTHING walks the entire root before giving up — with a bad cwd
# (e.g. "/") that was the whole filesystem). Matches are capped separately;
# these bound the WALK itself so a fruitless search returns partial+warning
# instead of burning the tool timeout.
GLOB_TIME_BUDGET_S = 10.0
GLOB_MAX_DIRS = 20000

# Dependency/build dirs pruned from glob/grep walks by default (pass
# include_ignored=True to search them). Mirrors api/code.py's HEAVY_DIRS:
# without this the walk budget is burned inside node_modules/target/… and the
# matches the model actually wants drown in generated files.
_WALK_IGNORE_DIRS = frozenset(
    {
        ".git",
        BASH_SPILL_DIR,
        "node_modules",
        ".next",
        "dist",
        "build",
        "out",
        "target",
        "coverage",
        "__pycache__",
        ".venv",
        "venv",
        ".turbo",
        ".pytest_cache",
        ".mypy_cache",
        ".gradle",
    }
)
# grep never reads a file larger than this (and passes the same value to rg as
# --max-filesize): one giant generated artifact must not eat the walk budget.
GREP_MAX_FILE_BYTES = 5 * 1024 * 1024
# read_file pagination guards. A file read without offset/limit longer than
# READ_MAX_LINES / READ_MAX_CHARS comes back truncated with a "pass offset=…"
# note — one huge read used to flood the context and bloat every later turn.
READ_MAX_LINES = 2000
READ_MAX_CHARS = 200_000
# Even an explicit limit= stays bounded by this (context protection).
READ_HARD_MAX_LINES = 5000

# 内置文件写操作的进程级串行锁。langgraph ToolNode 会并发执行同一条 AIMessage
# 里的所有 tool call（asyncio.gather / 线程池），而 edit_file 是 read-modify-write、
# write_file 是 truncate-write，均无版本校验 —— 2026-10-08 事故：模型一条消息里
# 对同一文件发了 4 个 edit_file，四线程互相踩踏，文件被写成"缝合怪"（一整段替换
# 丢失 + 错位插入 + size=0 撕裂窗口），且每个调用各自返回 ok，工具层毫无冲突信号。
# 锁必须覆盖 edit 的 read→match→replace→write 全程：分两段拿锁仍会丢更新
# （B 在 A 的 read 和 write 之间写入，A 再用旧快照写回）。bash 不持锁——命令
# 任意且可能长跑，持锁会串行死全部会话；跨进程并发本就不在此机制的守备范围。
# 锁粒度（2026-10-17）：原来是全局一把，A 会话的大文件写会让 B 会话的 edit
# 在锁上排队——线程池共享本该「隔壁零感知」，这里成了唯一反例。改为按规范
# 路径（realpath，归一化 ../ 别名与挂载视角）建读写锁：read_file 拿读锁
# （同路径并发读互不阻塞），write/edit 拿写锁（写独占；edit 的 read 被
# 写锁覆盖——见上，read→replace→write 必须全程持锁）。写优先（等待中的
# 写者挡住新读者）防读者饿死。注册表用 WeakValueDictionary：无持有者即
# 蒸发（长跑 sidecar 读过几万个路径也不会累积锁对象）。安全性：guard 的
# bound method 持锁的强引用直到 with 退出，使用中的锁不可能被回收、也不
# 可能出现「同路径两把活锁」的竞态。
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


def _grep_result(header: str, hits: list[str], partial_note: str = "") -> NativeToolResult:
    body = "\n".join([*hits, partial_note] if partial_note else hits)
    display = (header + "\n" if header else "") + (body or "(no matches)")
    if partial_note == "... (truncated)":
        body = "\n".join([*hits, "... (truncated — narrow the pattern or pass a smaller root=)"])
    return NativeToolResult(body, display, data_partial=bool(partial_note))


def _grep_via_rg(
    pattern: str, search_root: Path, max_hits: int, include_ignored: bool, context: int = 0
) -> tuple[list[str], str] | None:
    """Delegate grep_files' search to ripgrep when it is on PATH.

    Returns ``rel:line:text`` hit lines and a separate truncation notice,
    or ``None`` when rg is unavailable or failed — the
    caller then runs its Python walk, which re-reports a genuinely invalid
    pattern as ``[error] invalid regex`` itself.

    Flags pin rg to the Python fallback's semantics: ``--hidden`` (the walk
    visits dotfiles), ``--no-ignore`` (.gitignore is NOT honoured — the
    fallback can't honour it either), ``--max-filesize`` mirrors
    GREP_MAX_FILE_BYTES, and the ``_WALK_IGNORE_DIRS`` prune is expressed as
    ``-g '!dir/**'`` globs so both paths skip the same trees. rg never
    follows symlinks — matching the fallback, which skips them too.

    Output is read on a daemon thread pumping a queue, so a silent rg on a
    slow/huge tree still hits the GLOB_TIME_BUDGET_S wall instead of
    blocking the tool call forever.
    """
    # Search roots above a private ledger must use the directory walk, which
    # prunes each protected tree before opening its files.
    projects = Path(str(paths.home().resolve() / "projects").casefold())
    root = Path(_realpath_str(search_root).casefold())
    if projects.is_relative_to(root) or root.parent == projects:
        return None
    rg = shutil.which("rg")
    if not rg:
        return None
    cmd = [
        rg,
        "--json",
        "--hidden",
        "--no-ignore",
        "--max-filesize", f"{GREP_MAX_FILE_BYTES // (1024 * 1024)}M",
    ]
    if context > 0:
        cmd += ["-C", str(context)]
    if not include_ignored:
        for d in sorted(_WALK_IGNORE_DIRS):
            cmd += ["-g", f"!{d}/**"]
    cmd += ["-e", pattern, str(search_root)]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            # rg 的 -g glob 按相对 cwd 的路径匹配：cwd 不落在搜索根下时 rg
            # 走绝对路径，`!node_modules/**` 这类相对剪枝静默失效
            # （2026-10-20：test_grep_prunes_build_dirs_by_default 从别的
            # cwd 跑必漏 node_modules）。钉在搜索根上，glob/输出路径双稳。
            cwd=search_root,
        )
    except OSError:
        return None
    assert proc.stdout is not None
    lines: queue.Queue[str | None] = queue.Queue(maxsize=16)
    stop = threading.Event()
    pipe = proc.stdout

    def _enqueue(line: str | None) -> None:
        while not stop.is_set():
            try:
                lines.put(line, timeout=0.05)
                return
            except queue.Full:
                continue

    def _pump() -> None:
        with pipe:
            try:
                for raw in pipe:
                    _enqueue(raw)
                    if stop.is_set():
                        break
            finally:
                _enqueue(None)

    threading.Thread(target=_pump, daemon=True).start()
    hits: list[str] = []
    match_count = 0
    truncated = False
    t0 = time.monotonic()
    execution = native_execution.get()
    reached_eof = False
    try:
        while True:
            elapsed = time.monotonic() - t0
            remaining = GLOB_TIME_BUDGET_S - elapsed
            if remaining <= 0:
                return hits, (
                    f"... (search budget exhausted after {elapsed:.1f}s — "
                    "narrow the pattern or pass a smaller root=)"
                )
            if execution is not None:
                remaining = min(remaining, execution.remaining(), 0.05)
            try:
                raw = lines.get(timeout=remaining)
            except queue.Empty:
                continue
            if raw is None:
                reached_eof = True
                break
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            evtype = obj.get("type")
            if evtype not in ("match", "context"):
                continue
            data = obj.get("data") or {}
            ptext = (data.get("path") or {}).get("text")
            if ptext is None:
                continue  # non-UTF-8 path ({"bytes": …}) — skip like a binary
            if is_scoped_trust_path(_realpath_str(search_root / ptext)):
                continue
            lnum = data.get("line_number")
            ltext = ((data.get("lines") or {}).get("text") or "").rstrip("\r\n")
            try:
                rel = str(Path(ptext).relative_to(search_root))
            except ValueError:
                rel = ptext
            # context 行（rg -C）：行号后缀 "-" 与 match 区分（rg 文本风格）
            mark = "-" if evtype == "context" else ""
            hits.append(f"{rel}:{lnum}{mark}:{ltext}")
            # max_hits 只数 match——context 行是陪同不是命中，不占配额
            if evtype == "match":
                match_count += 1
                if match_count >= max_hits:
                    truncated = True
                    break
    finally:
        stop.set()
        if not reached_eof:
            proc.kill()
        try:
            proc.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if proc.returncode not in (0, 1) and not hits:
        # rc 2: rg-level error (unreadable root, or a Python-only regex
        # construct like lookahead that Rust's regex cannot compile) — let
        # the Python walk decide what the right error/result is.
        return None
    partial_note = "... (truncated)" if truncated else ""
    if not truncated and proc.returncode not in (0, 1):
        partial_note = "... (search interrupted — narrow the pattern or pass a smaller root=)"
    return hits, partial_note


def build_builtin_tools(
    workspace: str | None = None,
    context_dirs: list[dict] | None = None,
    primary_path: str | None = None,
    observe_path: Callable[[Path], str | None] | None = None,
    session_id: str | None = None,
    load_shell_env: Callable[[], dict[str, str]] | None = None,
) -> list:
    """Build the six file/shell tools with ``workspace`` (and optionally the
    session's mounted context dirs) bound in.

    ``session_id`` (when given) keys the code-panel live-diff baselines
    (files/baselines.py): write_file / edit_file snapshot the pre-write content
    on a file's FIRST agent write of the session.

    Called per session (create_session / _ensure_session / mount changes) so
    each session's graph carries tools scoped to its own dirs. Callers
    without a workspace (workflow engine, unit tests) get the process cwd
    fallback — the pre-F1 behaviour.

    ``context_dirs`` items are the serializable dicts from
    ``context_folders.resolve_session_dirs`` (path/access/missing); entries
    marked ``missing`` are ignored. ``primary_path`` (a mounted dir's path)
    switches the relative-path base + bash cwd to that dir.

    ``load_shell_env`` reads validated session variables for each bash launch.

    ``observe_path`` is the project-discovery hook (see ``projects.py``): every
    absolute path these tools touch is offered to it, and a non-empty return is
    appended to the tool result. This is how a repo the agent only ever reached
    by absolute path — never mounted — becomes visible in the SAME turn.
    """
    ws_root = _base(workspace)

    def _observe(p) -> str:
        """Never let discovery break a tool call."""
        if observe_path is None:
            return ""
        try:
            return observe_path(Path(p)) or ""
        except Exception:
            return ""

    # Mounts → [(resolved_path, access)] — most-specific match wins for
    # nested mounts (an rw dir inside an ro mount keeps its own tier).
    mounts: list[tuple[Path, str]] = resolve_mounts(context_dirs)

    base_dir = ws_root
    if primary_path:
        cand = Path(primary_path).expanduser()
        if cand.is_dir() and not paths.is_code_mode_private_path(_realpath_str(cand)):
            base_dir = cand

    # Mounts only for _path_denied extra_roots — the session workspace is
    # exempted separately (and ONLY when it is a proper subdir of ~/.ginno).
    # Putting ws_root into extra_roots would punch a hole through the home
    # deny whenever workspace == home (workflow cwd fallback).
    mount_roots: list[Path] = [p for p, _ in mounts]

    from ..exec_access import DENIED, MOUNT_KEY, mount_is_current

    mount = next((d[MOUNT_KEY] for d in (context_dirs or []) if MOUNT_KEY in d), None)

    def check_dispatch_path(path: Path, *, write: bool = False) -> None:
        if mount is None:
            return
        if not mount_is_current(mount):
            raise PermissionError(f"{DENIED} Local directory authorization changed.")
        if write and mount["access"] != "rw":
            raise PermissionError(f"{DENIED} The working directory is read-only.")
        if not path.resolve().is_relative_to(mount["path"]):
            raise PermissionError(f"{DENIED} The path is outside the authorized directory.")

    # 会话级授权版本（session_scope.py）：会话的工具在每次调用时按最新授权
    # 收紧——撤销的目录在在途回合的旧闭包里也立即不可达。
    scope = SessionScope(session_id, context_dirs)

    def guard(path: Path, *, write: bool = False) -> None:
        if mount is not None:
            check_dispatch_path(path, write=write)
        scope.check(path, write=write)
        if session_id:
            from ..subagent_scheduler.exchange import check_access

            check_access(session_id, path.resolve(), ws_root.resolve(), scope.mount_roots(), write)

    dispatch_guard = guard if (mount is not None or scope.active) else None
    read_file, write_file, edit_file = _build_file_tools(
        base_dir, mount_roots, ws_root, mounts, session_id, _observe, dispatch_guard=dispatch_guard, scope=scope,
    )
    glob_files, grep_files = _build_search_tools(base_dir, mount_roots, ws_root, dispatch_guard=dispatch_guard,
                                                 scope=scope)
    bash = _build_shell_tool(base_dir, mount_roots, ws_root, mounts, _observe,
                             load_shell_env=load_shell_env, dispatch_guard=dispatch_guard, scope=scope)
    return [read_file, write_file, glob_files, grep_files, edit_file, bash]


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


def _build_file_tools(
    base_dir: Path,
    mount_roots: list[Path],
    ws_root: Path,
    mounts: list[tuple[Path, str]],
    session_id: str | None,
    _observe: Callable[[Path], str],
    *, dispatch_guard: Callable | None = None,
    scope: SessionScope,
) -> tuple[BaseTool, BaseTool, BaseTool]:
    def _ro_write_msg(p: str) -> str:
        return t(
            f"[error] path {p!r} is inside a read-only mounted directory and "
            "cannot be written. Read-only dirs are for read_file / grep_files / "
            "glob_files reference only; to modify files there, ask the user to "
            "remount it as read-write.",
            f"[error] 路径 {p!r} 位于只读挂载目录内，不可写入。"
            "只读目录仅供 read_file / grep_files / glob_files 参考；"
            "如需修改请让用户将其改为读写挂载。")

    @native_tool
    def read_file(path: str, offset: int = 1, limit: int = 0) -> NativeToolResult:
        """Read a UTF-8 text file. Relative paths resolve against the session
        working directory. ``offset`` (1-based line number) and ``limit`` (max
        line count) paginate long files; without them a file longer than 2000
        lines / 200k chars returns only its head plus a ``pass offset=… to
        continue`` note, so one huge read cannot flood the context. Returns
        contents or an ``[error]`` string.

        流式读取（2026-10-17）：按行窗口扫描，不再整文件 read_text 进内存
        （200MB 日志从「白吞 200MB 再截断」变 O(窗口) 内存）；行计数器零保留
        走完全程，「lines a–b of N」提示与旧行为逐字节一致。读期间持路径
        读锁（与 write/edit 的写锁互斥，读者之间共享）。"""
        try:
            p = _ws(base_dir, path)
            if dispatch_guard is not None:
                p = p.resolve()
                dispatch_guard(p)
            if _path_denied(p, base_dir, scope.mount_roots(), ws_root):
                return native_failure(_deny_msg(path, ws_root))
        except (OSError, RuntimeError, ValueError) as exc:
            return native_failure(f"[error] cannot resolve {path}: {type(exc).__name__}: {exc}")
        start = max(int(offset), 1) - 1
        cap = READ_HARD_MAX_LINES if limit else READ_MAX_LINES
        requested = max(int(limit), 1) if limit else READ_MAX_LINES
        take = min(requested, cap)
        # Keep only the requested window but count the rest for the pagination note.
        lines: list[str] = []
        chars = 0
        ends_nl = False
        window_done = False
        last_i = -1
        with _path_rw_lock(p).read_guard():
            check_native_guard()
            try:
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    for last_i, raw in enumerate(fh):
                        if last_i % 128 == 0:
                            check_native_budget()
                        if last_i < start or window_done:
                            continue
                        if lines and chars + len(raw) > READ_MAX_CHARS:
                            window_done = True
                            continue
                        ends_nl = raw.endswith("\n")
                        lines.append(raw[:-1] if ends_nl else raw)
                        chars += len(raw)
                        if len(lines) >= take:
                            window_done = True
            except FileNotFoundError:
                return native_failure(f"[error] file not found: {path}")
            except (OSError, ValueError) as exc:
                return native_failure(f"[error] cannot read {path}: {type(exc).__name__}: {exc}")
        total = last_i + 1
        body = "\n".join(lines)
        original_text = body + ("\n" if lines and ends_nl else "")
        # Preserve the legacy fast path, including a final newline and empty files.
        if offset <= 1 and not limit and len(lines) == total and chars <= READ_MAX_CHARS:
            return NativeToolResult(original_text, original_text + _observe(p))
        if start >= total:
            return native_failure(f"[error] offset {offset} is beyond the end of the file ({total} lines)")
        next_offset = start + len(lines) + 1 if start + len(lines) < total else None
        note = (
            f"\n... (lines {start + 1}-{start + len(lines)} of {total} — "
            f"pass offset={next_offset} to continue)"
            if next_offset is not None else ""
        )
        partial = next_offset is not None and (not limit or len(lines) < requested)
        value = original_text
        if len(value) > READ_MAX_CHARS:
            # The ordinary tool has always shown one full line, even if oversized.
            value = value[:READ_MAX_CHARS] + "\n... (line exceeds character limit)"
            partial = True
        if partial and note:
            value = value.rstrip("\n") + note
        return NativeToolResult(value, body + note + _observe(p), data_partial=partial, next_offset=next_offset)

    from ..hooks import prepare

    def write_failure(message: str, evidence: ActionEvidence = REJECTED) -> NativeToolResult:
        return NativeToolResult(None, message, error=message, uncertain=evidence is UNKNOWN, evidence=evidence)

    @native_tool
    def write_file(path: str, content: str) -> NativeToolResult:
        """Write text content to a file (overwrite). Relative paths resolve
        against the session working directory.

        Never raises into the graph: an unwritable path (e.g. the knowledge raw dir
        resolving outside the workspace, a read-only mount, or a read-only
        parent) returns an ``[error]`` tool result so the agent can react,
        instead of crashing the whole turn.
        """
        try:
            p = _ws(base_dir, path)
            if dispatch_guard is not None:
                p = p.resolve()
                dispatch_guard(p, write=True)
            if _path_denied(p, base_dir, scope.mount_roots(), ws_root):
                return write_failure(_deny_msg(path, ws_root))
            if mount_access(p, scope.mounts()) == "ro":
                return write_failure(_ro_write_msg(path))
            bytes_written = len(content.encode("utf-8"))
        except (OSError, RuntimeError, ValueError) as e:
            return write_failure(f"[error] cannot write {path}: {type(e).__name__}: {e}")
        with _path_rw_lock(p).write_guard():
            check_native_guard()
            diff = _native_write_diff(p, path, content) if native_execution.get() is not None else None
            try:
                check = prepare.local('write_file', base_dir, path, target=p, guard=dispatch_guard)
            except prepare.Veto as exc:
                return write_failure(str(exc), REJECTED.with_reason(exc.code))
            if prepare.current() is not None:
                check_native_guard()
            try:
                _baseline_snapshot(p, session_id)
                check_native_guard()
                check()
                p.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_text(p, content)
            except prepare.Veto as exc:
                return write_failure(str(exc), REJECTED.with_reason(exc.code))
            except OSError as e:
                return write_failure(f"[error] cannot write {p}: {type(e).__name__}: {e}", UNKNOWN)
            evidence = _verify_write(p, content)
            marker = _code_marker(p, "write")
        # Effects consume the marker, while Python receives only the write receipt.
        display = f"wrote {len(content)} bytes to {p}" + marker + _observe(p)
        if evidence is MISMATCH:
            return write_failure(f"[error] write verification failed: {p}" + marker, evidence)
        if evidence is UNVERIFIED:
            display += " (readback unavailable)"
        return NativeToolResult({"path": path, "bytes_written": bytes_written}, display, diff=diff, evidence=evidence)

    @tool(response_format="content_and_artifact")
    def edit_file(path: str, old: str, new: str) -> tuple[str, ActionEvidence]:
        """Replace a unique occurrence of `old` with `new` in a file."""
        try:
            p = _ws(base_dir, path)
            if dispatch_guard is not None:
                p = p.resolve()
                dispatch_guard(p, write=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return f"[error] {exc}", REJECTED
        if _path_denied(p, base_dir, scope.mount_roots(), ws_root):
            return _deny_msg(path, ws_root), REJECTED
        if mount_access(p, scope.mounts()) == "ro":
            return _ro_write_msg(path), REJECTED
        with _path_rw_lock(p).write_guard():
            try:
                text = p.read_text(encoding="utf-8")
            except FileNotFoundError:
                return f"[error] file not found: {path}", REJECTED
            except (OSError, UnicodeError) as e:
                return f"[error] cannot read {path}: {type(e).__name__}: {e}", REJECTED
            # find instead of count×2: one scan locates the match and checks
            # for a second one (huge files paid two full passes per edit).
            idx = text.find(old)
            if idx < 0:
                return (
                    "[error] not found: `old` does not match the current file. "
                    "Use read_file to check the exact text and whitespace before retrying.", REJECTED
                )
            if text.find(old, idx + len(old)) != -1:
                return (
                    "[error] multiple matches: include surrounding lines in both `old` and `new` "
                    "to identify a unique occurrence.", REJECTED
                )
            try:
                check = prepare.local('edit_file', base_dir, path, target=p, guard=dispatch_guard)
                _baseline_snapshot(p, session_id)
                updated = text[:idx] + new + text[idx + len(old):]
                check()
                _atomic_write_text(p, updated)
            except prepare.Veto as exc:
                return str(exc), REJECTED.with_reason(exc.code)
            except (OSError, UnicodeError) as e:
                return f"[error] cannot write {path}: {type(e).__name__}: {e}", UNKNOWN
            evidence = _verify_write(p, updated)
            marker = _code_marker(p, "edit")
        if evidence is MISMATCH:
            return f"[error] edit verification failed: {p}" + marker, evidence
        note = " (readback unavailable)" if evidence is UNVERIFIED else ""
        return _edit_receipt(p, text, updated, note) + marker + _observe(p), evidence

    return read_file, write_file, edit_file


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


def _build_search_tools(
    base_dir: Path,
    mount_roots: list[Path],
    ws_root: Path,
    *, dispatch_guard: Callable | None = None,
    scope: SessionScope,
) -> tuple[BaseTool, BaseTool]:
    # Explicit roots may resolve within the workspace or any mounted directory
    # (live: computed per call so a revoked mount stops being a valid root).

    def _resolve_search_root(root: str) -> Path | str:
        """Validate an explicit glob/grep root: it must sit inside the session
        workspace or a mounted dir. Returns the resolved Path or an error."""
        rp = _ws(base_dir, (root or "").strip())
        if not rp.is_dir():
            return t(f"[error] root is not a directory: {root}",
                     f"[error] root 不是目录: {root}")
        try:
            real = os.path.realpath(rp)
        except OSError:
            real = str(rp)
        for rr in scope.search_roots(ws_root):
            try:
                rr_real = os.path.realpath(rr)
            except OSError:
                continue
            if _inside(real, rr_real):
                return rp
        avail = ", ".join(str(rr) for rr in scope.search_roots(ws_root))
        return t(
            f"[error] root {root!r} is outside this session's reachable "
            f"directories (working dir/mounted dirs: {avail})",
            f"[error] root {root!r} 不在本会话的可达目录内（工作目录/挂载目录：{avail}）")

    @native_tool
    def glob_files(pattern: str, root: str = "", include_ignored: bool = False) -> NativeToolResult:
        """Glob files under the session working directory (recursive), or
        under an explicit ``root`` (must be the workspace or a mounted
        context dir — use ``root`` to search a mounted folder). Returns a
        newline-joined list of paths relative to the searched root, capped at
        500 matches. Dependency/build dirs (``.git``, ``node_modules``,
        ``target``, ``dist``, ``__pycache__``, …) are skipped unless
        ``include_ignored`` is true. Never raises — a bad base dir or pattern
        yields an ``[error]`` string. Hard-denied dirs (runtime data /
        credentials) are pruned and never scanned (master-plan §2.3).
        Prefer this over `bash ls/find` when locating files: scoped root,
        match caps, dependency dirs already pruned."""
        import fnmatch

        check_native_guard()
        try:
            if dispatch_guard is not None:
                dispatch_guard(_ws(base_dir, (root or "").strip()))
            search_root = base_dir
            if (root or "").strip():
                resolved = _resolve_search_root(root)
                if isinstance(resolved, str):
                    return native_failure(resolved)
                search_root = resolved
            if not search_root.is_dir():
                return native_failure(f"[error] workspace is not a directory: {search_root}")
            guarded = _fs_root_guard(search_root)
            if guarded:
                return native_failure(guarded)
            if _protected_search_root(search_root):
                return native_failure(_deny_msg(str(search_root), ws_root))
            policy = _deny_policy(base_dir, scope.mount_roots(), ws_root)
            hits: list[str] = []
            truncated = False
            budget_note = ""
            _t0 = time.monotonic()
            _dirs_seen = 0
            try:
                for r, dirs, files in os.walk(search_root):
                    check_native_budget()
                    _dirs_seen += 1
                    if _dirs_seen > GLOB_MAX_DIRS or time.monotonic() - _t0 > GLOB_TIME_BUDGET_S:
                        truncated = True
                        budget_note = (
                            f"... (search budget exhausted after {_dirs_seen} dirs / "
                            f"{time.monotonic() - _t0:.1f}s — narrow the pattern or pass a "
                            "smaller root=)"
                        )
                        break
                    # Prune hard-denied directories (never traversed) and —
                    # unless the caller opted in — dependency/build dirs.
                    dirs[:] = [
                        d
                        for d in dirs
                        if (include_ignored or d not in _WALK_IGNORE_DIRS)
                        and not policy.denied(Path(r) / d)
                    ]
                    for name in files:
                        fp = Path(r) / name
                        # Check links and individually protected trust files.
                        if (name.casefold() == paths.SESSION_MCP_TRUST_FILE or fp.is_symlink()) and policy.denied(fp):
                            continue
                        rel = str(fp.relative_to(search_root))
                        try:
                            if (
                                not fnmatch.fnmatch(rel, pattern)
                                and not fnmatch.fnmatch(name, pattern)
                            ):
                                continue
                        except Exception:
                            continue
                        hits.append(rel)
                        if len(hits) >= GLOB_MAX_HITS:
                            truncated = True
                            break
                    if truncated:
                        break
            except (OSError, ValueError) as e:
                if not hits:
                    return native_failure(f"[error] glob failed: {type(e).__name__}: {e}")
                budget_note = f"... (search interrupted: {type(e).__name__})"
            hits.sort()
            header = f"(root: {search_root})\n" if str(search_root) != str(base_dir) else ""
            out = header + "\n".join(hits)
            if truncated:
                out += f"\n... (truncated at {GLOB_MAX_HITS} matches)"
            if budget_note:
                out += f"\n{budget_note}"
            value = "\n".join(hits)
            if truncated or budget_note:
                notice = budget_note or f"... (truncated at {GLOB_MAX_HITS} matches — narrow the pattern or root=)"
                value = "\n".join(filter(None, (value, notice)))
            return NativeToolResult(value, out or "(no matches)", data_partial=truncated or bool(budget_note))
        except NativeBudgetExpired:
            raise
        except Exception as e:  # noqa: BLE001 — last-resort guard: never raise
            return native_failure(f"[error] glob failed: {type(e).__name__}: {e}")

    @native_tool
    def grep_files(
        pattern: str,
        max_hits: int = 50,
        root: str = "",
        include_ignored: bool = False,
        context: int = 0,
    ) -> NativeToolResult:
        """Grep (regex) files under the session working directory (recursive),
        or under an explicit ``root`` (must be the workspace or a mounted
        context dir — use ``root`` to search a mounted folder). Returns
        ``file:line:match`` lines, capped at ``max_hits``. Dependency/build
        dirs (``.git``, ``node_modules``, ``target``, …) are skipped unless
        ``include_ignored`` is true; binary files, files over 5 MB and
        symlinked files are never read. When ripgrep (``rg``) is installed
        the search is delegated to it. Never raises — a bad pattern or base
        dir yields an ``[error]`` string.
        Prefer this over `bash grep` when scanning the workspace: scoped
        root, hit caps, no shell-quoting pitfalls, output already compact.
        ``context=N`` (0–10) includes N surrounding lines per hit (like
        ``rg -C`` / ``grep -C``), marked ``file:line-:text`` — read code
        around a hit directly here instead of a follow-up bash call."""
        check_native_guard()
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return native_failure(f"[error] invalid regex {pattern!r}: {e}")
        try:
            if dispatch_guard is not None:
                dispatch_guard(_ws(base_dir, (root or "").strip()))
            search_root = base_dir
            if (root or "").strip():
                resolved = _resolve_search_root(root)
                if isinstance(resolved, str):
                    return native_failure(resolved)
                search_root = resolved
            if not search_root.is_dir():
                return native_failure(f"[error] workspace is not a directory: {search_root}")
            guarded = _fs_root_guard(search_root)
            if guarded:
                return native_failure(guarded)
            if _protected_search_root(search_root):
                return native_failure(_deny_msg(str(search_root), ws_root))
            header = f"(root: {search_root})" if str(search_root) != str(base_dir) else ""
            ctx_n = max(0, min(10, int(context or 0)))
            rg_hits = _grep_via_rg(pattern, search_root, max_hits, include_ignored, ctx_n)
            if rg_hits is not None:
                hits, partial_note = rg_hits
                return _grep_result(header, hits, partial_note)
            # --- Python fallback (no rg on PATH, or rg failed) ---
            policy = _deny_policy(base_dir, scope.mount_roots(), ws_root)
            out: list[str] = []
            _t0 = time.monotonic()
            _dirs_seen = 0
            match_count = 0
            for r, dirs, files in os.walk(search_root):
                check_native_budget()
                _dirs_seen += 1
                if _dirs_seen > GLOB_MAX_DIRS or time.monotonic() - _t0 > GLOB_TIME_BUDGET_S:
                    return _grep_result(
                        header, out,
                        f"... (search budget exhausted after {_dirs_seen} dirs / "
                        f"{time.monotonic() - _t0:.1f}s — narrow the pattern or pass a smaller root=)",
                    )
                # Prune hard-denied directories (master-plan §2.3) and —
                # unless the caller opted in — dependency/build dirs.
                dirs[:] = [
                    d
                    for d in dirs
                    if (include_ignored or d not in _WALK_IGNORE_DIRS)
                    and not policy.denied(Path(r) / d)
                ]
                for name in files:
                    check_native_budget()
                    f = Path(r) / name
                    # Symlinks can point outside the root (rg never follows
                    # them either); regular files inherit the directory's
                    # deny verdict — their realpath cannot leave its parent.
                    if f.is_symlink() or (
                        name.casefold() == paths.SESSION_MCP_TRUST_FILE and policy.denied(f)
                    ):
                        continue
                    try:
                        if f.stat().st_size > GREP_MAX_FILE_BYTES:
                            continue
                        data = f.read_bytes()
                    except OSError:
                        continue
                    if b"\x00" in data:
                        continue  # binary — never searched
                    text = data.decode("utf-8", errors="ignore")
                    all_lines = text.splitlines()
                    emitted: set[int] = set()
                    for i, line in enumerate(all_lines, 1):
                        if not rx.search(line):
                            continue
                        match_count += 1
                        # context 窗口（rg -C 语义）：前后各 ctx_n 行，
                        # 行号带 "-" 与 match 区分；连续命中的窗口自然合并
                        lo = max(1, i - ctx_n)
                        hi = min(len(all_lines), i + ctx_n)
                        for j in range(lo, hi + 1):
                            if j in emitted:
                                continue
                            emitted.add(j)
                            mark = "" if j == i else "-"
                            out.append(f"{f.relative_to(search_root)}:{j}{mark}:{all_lines[j - 1]}")
                        if match_count >= max_hits:
                            return _grep_result(header, out, "... (truncated)")
            return _grep_result(header, out)
        except NativeBudgetExpired:
            raise
        except Exception as e:  # noqa: BLE001 — last-resort guard: never raise
            return native_failure(f"[error] grep failed: {type(e).__name__}: {e}")

    return glob_files, grep_files
