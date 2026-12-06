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
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path

from langchain_core.tools import BaseTool, tool

from ginno_runtime import jsonx as json

from .. import paths
from ..files.code_changes import encode_code_marker
from ..files.images import diff_images, encode_images_marker, snapshot_images
from ..lang import t
from ..mcp.session import is_scoped_trust_path
from .foreground_shell import collect_foreground
from .native_result import (
    BashReceipt,
    NativeBudgetExpired,
    NativeToolResult,
    check_native_budget,
    check_native_guard,
    native_execution,
    native_failure,
    native_tool,
)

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
        ".ginno-bash-out",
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

# ─── bash 工具的 rg 输入类报错提示 ──────────────────────────────────────────
# 管道场景（``rg … | head``）里 rg 的解析失败只落 stderr，退出码被尾命令吃成
# 0，模型当轮极难察觉（2026-10-19 会话 7a9bbb08：backreference 正则报错但
# [exit 0]，靠下一轮自愈）。Claude Code 对同一问题按 stderr 文本分类成
# RipgrepUsageError 整次拒绝；bash 场景无法拒绝整次调用，改为在输出尾部追加
# 显式 [hint]，让失败第一眼可见、且给出自愈方向。只提示，不改写退出码。
_RG_USAGE_ERROR_RE = re.compile(
    r"rg: (?:regex parse error|error parsing glob|unrecognized file type"
    r"|error parsing flag|compiled regex exceeds size limit)"
)
_RG_PCRE2_LIMIT_RE = re.compile(r"PCRE2: error matching: match limit exceeded")
_RG_NO_PCRE2_RE = re.compile(r"PCRE2 is not available in this build")


def _rg_usage_hint(stderr_text: str) -> str | None:
    """Classify captured stderr; return an actionable hint when it contains a
    known rg input-class failure, else None."""
    if _RG_USAGE_ERROR_RE.search(stderr_text):
        return t(
            "[hint] rg rejected the pattern (see stderr above). A pipeline's exit "
            "code is the LAST command's, so this failure was masked by exit 0. rg's "
            "default engine (Rust regex) has no backreferences or look-around — "
            "re-run with --pcre2, or rewrite the pattern.",
            "[hint] rg 拒绝了该输入（见上方 stderr）。管道退出码只取最后一个命令，"
            "这次失败被 exit 0 掩盖了。rg 默认引擎（Rust regex）不支持反向引用/"
            "环视——加 --pcre2 重试，或改写正则。",
        )
    if _RG_PCRE2_LIMIT_RE.search(stderr_text):
        return t(
            "[hint] PCRE2 match limit exceeded — the pattern backtracks "
            "catastrophically; simplify it (fewer nested/ambiguous quantifiers).",
            "[hint] 触发 PCRE2 回溯上限——正则存在灾难性回溯，请简化"
            "（减少嵌套/歧义量词）。",
        )
    if _RG_NO_PCRE2_RE.search(stderr_text):
        return t(
            "[hint] this rg build has no PCRE2 — rewrite the pattern without "
            "backreferences/look-around.",
            "[hint] 本机 rg 未编入 PCRE2——请改写正则，避免反向引用/环视。",
        )
    return None


def _fs_root_guard(search_root) -> str | None:
    """Refuse to walk the filesystem root outright — even within budget it is
    never what the caller wants; the model must name a real root."""
    try:
        import os as _os
        if _os.path.realpath(search_root) == "/":
            return (
                "[error] refusing to search from the filesystem root — pass an "
                "explicit root=<directory> (this session's working directory "
                f"is {search_root!s})"
            )
    except Exception:
        pass
    return None


def _always_deny_roots() -> list[str]:
    """Directories NO file/shell tool may ever touch, regardless of workspace
    (credentials — never a legitimate work location).

    Credential-bearing configuration stays denied
    even under a privileged session (a read-only mount of the runtime data
    home): always-deny is checked BEFORE mount exemptions in ``_DenyPolicy``,
    so masked reads stay the job of the config API / settings UI
    (runtime-data-access-design.md §3).
    """
    from ..exec_access import exec_root, runner_root

    roots = [os.path.expanduser("~/.ssh"), os.path.expanduser("~/Library/Keychains"),
             str(exec_root()), str(runner_root())]
    try:
        roots += [
            str(paths.settings_path()),
            str(paths.home() / "config.json"),
            str(paths.mcp_config_path()),
            str(paths.session_mcp_trust_path()),
            str(paths.session_mcp_credentials_dir()),
        ]
    except Exception:  # pragma: no cover - paths only fails on broken env
        pass
    return roots


def _skill_exempt_roots() -> list[Path]:
    """Skill trees the model is allowed to read and execute from.

    Global + every project's ``skills/`` dir. Walking ``projects/*/skills``
    (instead of taking a slug) keeps bash token checks working even when
    the session slug is unknown at tool-build time.
    """
    roots: list[Path] = [paths.global_skills_dir()]
    projects = paths.home() / "projects"
    if projects.is_dir():
        for child in projects.iterdir():
            if child.is_dir():
                roots.append(child / "skills")
    return roots


# User shell rc / profile files. GUI-launched sidecars don't inherit an
# interactive login env, so skills that need `export`s (Aliyun / Volc
# keys, PATH extras) source these. They live in $HOME, not ~/.ginno, so
# the home-deny does not cover them — but we still list them so bash
# token scans and an explicit `source ~/.zshrc` stay allowed, and so
# ~/.ssh / keychains remain the only always-deny roots.
_USER_RC_NAMES = (
    ".zshrc",
    ".zprofile",
    ".zshenv",
    ".bashrc",
    ".bash_profile",
    ".profile",
)


def _is_user_rc(p: Path) -> bool:
    """True for a user's own shell rc/profile file (not ~/.ssh, not ~/.ginno)."""
    try:
        real = Path(os.path.realpath(Path(p).expanduser()))
    except OSError:
        real = Path(p).expanduser()
    if real.name not in _USER_RC_NAMES:
        return False
    return real.parent == Path.home()


def _inside(child_real: str, parent_real: str) -> bool:
    return child_real == parent_real or child_real.startswith(parent_real + os.sep)


def _realpath_str(p) -> str:
    try:
        return os.path.realpath(p)
    except OSError:
        return str(p)


# Revalidation cadence for the one LIVE value in _DenyPolicy: a project
# skills/ dir can appear mid-session, so the exempt set cannot be frozen at
# tool-build time — but it also must not cost an iterdir per checked path.
_SKILL_ROOTS_TTL_S = 5.0


class _DenyPolicy:
    """Precomputed deny/exempt regions for one (base_dir, extra_roots) pair.

    The pre-2026-10 `_path_denied` recomputed its static inputs on EVERY
    call — `_skill_exempt_roots()` alone (iterdir of ~/.ginno/projects plus
    one is_dir per project) plus realpath(home) and one realpath per mount —
    ~74µs per call, paid per directory AND per file in the glob/grep walks:
    walking this repo's ~158k files spent 21s in the check against 1.5s of
    actual traversal, blowing GLOB_TIME_BUDGET_S by itself. Everything that
    does not depend on the checked path is computed once here and reused via
    `_deny_policy`'s cache; branch order is reordered so paths OUTSIDE the
    sidecar home (the common repo case) never touch the skill-tree lookup.
    """

    __slots__ = ("always_deny", "extra_real", "home_real", "base_real", "own_ws_real", "_skill_real", "_skill_at")

    def __init__(self, base_dir: Path | None, extra_roots: list[Path] | None,
                 own_ws: Path | None = None):
        self.always_deny: list[str] = [_realpath_str(r) for r in _always_deny_roots()]
        self.extra_real: list[str] = sorted({_realpath_str(r) for r in (extra_roots or [])})
        self.home_real = _realpath_str(paths.home())
        self.base_real = _realpath_str(base_dir) if base_dir is not None else None
        # 当前会话自己的 workspace（uploads/产物/memory 所在地）。挂了
        # primary 挂载后 base_dir 指向挂载目录，但会话自己的目录仍应
        # 可读写（2026-11-10 实录：ec0c5453 读自己的 uploads/ 被拒）。
        # 与 base_real 同样的「home 的真子目录」防线上限：workspace==home
        # 的 workflow 兜底 cwd 不给豁免。
        _own = _realpath_str(own_ws) if own_ws is not None else None
        self.own_ws_real: str | None = (
            _own
            if _own is not None
            and _own != self.home_real
            and _own.startswith(self.home_real + os.sep)
            else None
        )
        self._skill_real: list[str] | None = None
        self._skill_at = 0.0

    def _skill_roots(self) -> list[str]:
        now = time.monotonic()
        if self._skill_real is None or now - self._skill_at > _SKILL_ROOTS_TTL_S:
            self._skill_real = sorted({_realpath_str(r) for r in _skill_exempt_roots()})
            self._skill_at = now
        return self._skill_real

    def denied(self, p: Path) -> bool:
        real = _realpath_str(p)
        for root in self.always_deny:
            if _inside(real, root):
                return True
        if paths.is_code_mode_private_path(real, resolved_home=self.home_real) or is_scoped_trust_path(real):
            return True
        for root in self.extra_real:
            if _inside(real, root):
                return False  # explicitly mounted → reachable
        # Skill trees and session workspaces all live INSIDE the sidecar
        # home — a path outside it needs no further checks. This fast path is
        # what keeps repo-wide walks cheap.
        if not (real == self.home_real or real.startswith(self.home_real + os.sep)):
            return False
        if (
            self.base_real is not None
            # Exempt only a workspace that is a PROPER subdir of home (a real
            # session workspace). base_dir == home is the workflow cwd fallback
            # and must stay protected, else a cwd=home run reads all of ~/.ginno.
            and self.base_real != self.home_real
            and self.base_real.startswith(self.home_real + os.sep)
            and _inside(real, self.base_real)
        ):
            return False  # inside the active session workspace → allowed
        if (
            self.own_ws_real is not None
            and _inside(real, self.own_ws_real)
        ):
            return False  # inside the session's OWN workspace → allowed even
            # when base_dir was overridden by a primary mount
        for root in self._skill_roots():
            if _inside(real, root):
                return False  # skill trees are user content, not runtime secrets
        return True


_POLICY_CACHE: dict[tuple[str, ...], _DenyPolicy] = {}


def _deny_policy(base_dir: Path | None, extra_roots: list[Path] | None,
                 own_ws: Path | None = None) -> _DenyPolicy:
    """Per-(workspace, mounts) `_DenyPolicy`, built once and reused.

    api/code.py's tree/search fences call `_path_denied` with the same
    (workspace, mount_roots) pair, so they hit this cache too and get the
    same speedup for free. ``own_ws``（会话自己的 workspace，primary 挂载
    场景下与 base_dir 不同）也参与缓存键。
    """
    key = (
        str(base_dir) if base_dir is not None else "",
        *sorted(str(p) for p in (extra_roots or [])),
        str(own_ws) if own_ws is not None else "",
    )
    pol = _POLICY_CACHE.get(key)
    if pol is None:
        pol = _POLICY_CACHE[key] = _DenyPolicy(base_dir, extra_roots, own_ws)
    return pol


def _path_denied(p: Path, base_dir: Path | None, extra_roots: list[Path] | None = None,
                 own_ws: Path | None = None) -> bool:
    """True when ``p`` sits in a protected region (master-plan §2.3 baseline).

    Layers (semantics identical to the original inline version — see
    ``_DenyPolicy`` for why the static inputs are precomputed now):
    * ``_always_deny_roots`` (ssh / keychains) are denied unconditionally.
    * EXEMPT: the active session workspace ``base_dir`` AND any mounted
      context dir (``extra_roots``) — user-chosen work locations win over the
      blanket home-dir deny below.
    * the sidecar home (``paths.home()``, e.g. ~/.ginno) is denied otherwise:
      session workspaces live *inside* the home dir
      (``projects/<slug>/sessions/<id>/``), so without the exemption a
      blanket deny would break legitimate file tools, while checkpoints,
      settings and memory stay protected.
    * EXEMPT: skill trees (``~/.ginno/skills`` and
      ``~/.ginno/projects/<slug>/skills``). Skills are user-authored
      playbooks + companion scripts; the model must be able to read
      SKILL.md and ``python3`` them. Settings / sessions / mcp / keys
      stay behind the home deny.
    """
    return _deny_policy(base_dir, extra_roots, own_ws).denied(p)


def _deny_msg(p: str) -> str:
    return t(
        f"[error] path {p!r} is in a denied region (runtime data/credential "
        "directories are protected)",
        f"[error] 路径 {p!r} 在拒绝访问区域内（运行时数据/凭据目录受保护）")


def _base(workspace: str | None) -> Path:
    return Path(workspace).expanduser() if workspace else Path.cwd()


def _ws(base: Path, p: str) -> Path:
    return (base / p).resolve() if not Path(p).is_absolute() else Path(p)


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


# bash 输出采集预算（2026-10-17）：capture_output=True 全量进内存——cat 2GB
# 日志先吞 2GB 再被 E2 截断（默认 20k/工具），OOM 发生在截断之前。改读线程
# 流式 head+tail 采集：head 攒满后只滚动保留 tail，中间段丢弃并计数，内存
# O(预算)。超时也不再丢弃已产出内容（旧行为超时只回一行字）。
BASH_OUT_HEAD = 20_000
BASH_OUT_TAIL = 10_000
BASH_ERR_HEAD = 10_000
BASH_ERR_TAIL = 5_000

# 中间段落盘（2026-11-07）：超预算被丢弃的 stdout 中间段流式写入 base_dir
# 下 ``.ginno-bash-out/``，省略行给出 read_file 分页取回提示——「中间省略」
# 从死路变成可翻页。仅 stdout 落盘（stderr 预算 10k+5k 小、翻页价值低，
# 决策记录：P0 只做 stdout）。文件是恢复窗口不是归档：目录内文件数与单文件
# 大小双重封顶，超限即删（最老先删）。
BASH_SPILL_DIR = ".ginno-bash-out"
BASH_SPILL_MAX_FILES = 20
BASH_SPILL_MAX_FILE_BYTES = 5 * 1024 * 1024


def _sweep_spill_dir(d: Path, keep: Path) -> None:
    """目录内文件数 > BASH_SPILL_MAX_FILES 时按 mtime 删最老（keep 刚创建不删）。

    best-effort：任何 OSError 静默跳过——清理失败绝不能砸掉正在执行的命令。
    """
    files: list[tuple[int, Path]] = []
    try:
        for p in d.iterdir():
            try:
                files.append((p.stat().st_mtime_ns, p))
            except OSError:
                continue
    except OSError:
        return
    if len(files) <= BASH_SPILL_MAX_FILES:
        return
    files.sort()
    excess = len(files) - BASH_SPILL_MAX_FILES
    for _, p in files:
        if excess <= 0:
            break
        if p == keep:
            continue
        try:
            p.unlink()
            excess -= 1
        except OSError:
            continue


def _open_spill(base_dir: Path) -> tuple | None:
    """懒创建一个新的中间段文件，返回 ``(fh, rel_path_text, abs_path)``。

    仅在读线程首次丢弃 chunk 时被调用一次（短命令不触发 → 零残留）。
    mkdir/open/清理任一失败 → None，调用方降级为纯省略行（goal：落盘失败
    绝不砸命令）。返回相对路径文本（相对 base_dir）供省略行与 read_file 直用。
    """
    try:
        d = base_dir / BASH_SPILL_DIR
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"bash-{uuid.uuid4().hex[:8]}.log"
        if d.is_symlink():
            return None
        fh = p.open("x", encoding="utf-8", errors="replace")
    except OSError:
        return None
    _sweep_spill_dir(d, p)
    return fh, f"{BASH_SPILL_DIR}/{p.name}", p


def _abandon_spill(fh, abs_path: Path | None, state: dict) -> None:
    """写失败/超大小上限：关闭并删除半成品，state 退回纯省略行。"""
    try:
        fh.close()
    except OSError:
        pass
    if abs_path is not None:
        try:
            abs_path.unlink()
        except OSError:
            pass
    state["spill_path"] = None


class _OutputMasker:
    """Mask injected session values before capture, including split chunks."""

    def __init__(self, values: tuple[str, ...]) -> None:
        self.pattern = re.compile("|".join(re.escape(value) for value in values)) if values else None
        self.overlap = len(values[0]) - 1 if values else 0
        self.pending = ""

    def feed(self, chunk: str) -> str:
        if self.pattern is None:
            return chunk
        text = self.pending + chunk
        cutoff = max(0, len(text) - self.overlap)
        parts = []
        end = 0
        for match in self.pattern.finditer(text):
            if match.start() >= cutoff:
                break
            parts.extend((text[end:match.start()], "[redacted]"))
            end = match.end()
        boundary = max(end, cutoff)
        parts.append(text[end:boundary])
        self.pending = text[boundary:]
        return "".join(parts)

    def finish(self) -> str:
        pending = self.pending
        self.pending = ""
        return self.pattern.sub("[redacted]", pending) if self.pattern is not None else pending


def _output_chunks(stream, private_values: tuple[str, ...]) -> Iterator[str]:
    masker = _OutputMasker(private_values)
    while chunk := stream.read(8192):
        yield masker.feed(chunk)
    if remaining := masker.finish():
        yield remaining


class _CappedOutput:
    """Keep the output windows and optionally persist the omitted middle."""

    def __init__(
        self, cap_head: int, cap_tail: int, state: dict, spill_opener=None, *, private_values: tuple[str, ...] = (),
    ) -> None:
        self.cap_head = cap_head
        self.cap_tail = cap_tail
        self.state = state
        self.spill_opener = spill_opener
        self.masker = _OutputMasker(private_values)
        self.spill = None
        self.spill_abs: Path | None = None
        self.spill_bytes = 0
        self.pending = ""

    def feed(self, text: str) -> None:
        # Retain the legacy 8192-character capture window regardless of how
        # many bytes the pipe made available on this particular wake-up.
        self._buffer(self.masker.feed(text))

    def _buffer(self, text: str) -> None:
        text = self.pending + text
        while len(text) >= 8192:
            self._add_chunk(text[:8192])
            text = text[8192:]
        self.pending = text

    def _add_chunk(self, chunk: str) -> None:
        state = self.state
        state["total"] += len(chunk)
        if state["head_len"] < self.cap_head:
            state["head"].append(chunk)
            state["head_len"] += len(chunk)
            return
        tail = state["tail"]
        tail.append(chunk)
        state["tail_len"] += len(chunk)
        while tail and state["tail_len"] > self.cap_tail:
            dropped = tail.popleft()
            state["tail_len"] -= len(dropped)
            self._spill(dropped)

    def _spill(self, dropped: str) -> None:
        if self.spill_opener is not None:
            opened = self.spill_opener()
            self.spill_opener = None
            if opened is not None:
                self.spill, self.state["spill_path"], self.spill_abs = opened
        if self.spill is None:
            return
        try:
            self.spill_bytes += len(dropped.encode("utf-8"))
            if self.spill_bytes <= BASH_SPILL_MAX_FILE_BYTES:
                self.spill.write(dropped)
                return
        except OSError:
            pass
        _abandon_spill(self.spill, self.spill_abs, self.state)
        self.spill = None

    def finish(self) -> None:
        self._buffer(self.masker.finish())
        if self.pending:
            self._add_chunk(self.pending)
            self.pending = ""
        if self.spill is not None:
            try:
                self.spill.close()
            except OSError:
                _abandon_spill(self.spill, self.spill_abs, self.state)
            self.spill = None


def _drain_pipe(
    stream, cap_head: int, cap_tail: int, state: dict, spill_opener=None, *,
    private_values: tuple[str, ...] = (),
) -> None:
    """Collect a blocking text stream with the same windows as the shell pipes."""
    capture = _CappedOutput(cap_head, cap_tail, state, spill_opener)
    try:
        for chunk in _output_chunks(stream, private_values):
            capture.feed(chunk)
    finally:
        capture.finish()


def _output_truncated(state: dict) -> bool:
    return state["total"] > state["head_len"] + state["tail_len"]


def _retained_output(state: dict) -> str:
    return "".join(state["head"]) + "".join(state["tail"])


def _compose_capped(state: dict, label: str) -> str:
    head_len = state["head_len"]
    if not _output_truncated(state):
        return _retained_output(state)
    dropped = state["total"] - head_len - state["tail_len"]
    omit = f"[{label}: 中间省略 {dropped} chars"
    spill_rel = state.get("spill_path")
    if spill_rel:
        # 建议 limit 用 head 的实际行数（同规模窗口）；chunk 边界与行边界无关，
        # 精确行号以 read_file 返回的 "lines a–b of N" 为准。
        head_lines = len("".join(state["head"]).splitlines()) or 1
        omit += (
            f" → 全量已存 {spill_rel}，read_file offset=1 limit={head_lines} 可取回"
        )
    return f"{''.join(state['head'])}\n{omit}]\n{''.join(state['tail'])}"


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


def resolve_mounts(context_dirs: list[dict] | None) -> list[tuple[Path, str]]:
    """Turn serializable context-dir dicts into ``[(resolved_path, access)]``.

    ``missing`` entries and blank paths are skipped; the tier is ``rw`` only
    when explicitly requested, so an unknown value degrades to the safe ``ro``.
    Module-level (not a closure) so the code panel resolves the exact same
    mount set as the tools do — one implementation, no drift.
    """
    mounts: list[tuple[Path, str]] = []
    for d in context_dirs or []:
        if not isinstance(d, dict) or d.get("missing"):
            continue
        raw = (d.get("path") or "").strip()
        if not raw:
            continue
        try:
            rp = Path(raw).expanduser().resolve()
        except OSError:
            continue
        mounts.append((rp, "rw" if d.get("access") == "rw" else "ro"))
    return mounts


def mount_access(p: Path, mounts: list[tuple[Path, str]]) -> str | None:
    """Access tier of the MOST SPECIFIC mount containing ``p`` (or None).

    Nested mounts keep their own tier: an ``rw`` dir inside an ``ro`` mount
    wins for paths under it because the longest matching prefix is chosen.
    """
    try:
        real = os.path.realpath(p)
    except OSError:
        return None
    best: str | None = None
    best_len = -1
    for mp, acc in mounts:
        r = str(mp)
        if _inside(real, r) and len(r) > best_len:
            best, best_len = acc, len(r)
    return best


def _protected_search_root(path: Path) -> bool:
    real = _realpath_str(path)
    return paths.is_code_mode_private_path(real) or is_scoped_trust_path(real)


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

    guard = check_dispatch_path if mount is not None else None
    read_file, write_file, edit_file = _build_file_tools(
        base_dir, mount_roots, ws_root, mounts, session_id, _observe, dispatch_guard=guard,
    )
    glob_files, grep_files = _build_search_tools(base_dir, mount_roots, ws_root, dispatch_guard=guard)
    bash = _build_shell_tool(base_dir, mount_roots, ws_root, mounts, _observe,
                             load_shell_env=load_shell_env, dispatch_guard=guard)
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
            if _path_denied(p, base_dir, mount_roots, ws_root):
                return native_failure(_deny_msg(path))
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
            if _path_denied(p, base_dir, mount_roots, ws_root):
                return native_failure(_deny_msg(path))
            if mount_access(p, mounts) == "ro":
                return native_failure(_ro_write_msg(path))
            bytes_written = len(content.encode("utf-8"))
        except (OSError, RuntimeError, ValueError) as e:
            return native_failure(f"[error] cannot write {path}: {type(e).__name__}: {e}")
        with _path_rw_lock(p).write_guard():
            check_native_guard()
            diff = _native_write_diff(p, path, content) if native_execution.get() is not None else None
            try:
                _baseline_snapshot(p, session_id)
                check_native_guard()
                p.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_text(p, content)
            except OSError as e:
                return native_failure(f"[error] cannot write {p}: {type(e).__name__}: {e}")
            marker = _code_marker(p, "write")
        # Effects consume the marker, while Python receives only the write receipt.
        display = f"wrote {len(content)} bytes to {p}" + marker + _observe(p)
        return NativeToolResult({"path": path, "bytes_written": bytes_written}, display, diff=diff)

    @tool
    def edit_file(path: str, old: str, new: str) -> str:
        """Replace a unique occurrence of `old` with `new` in a file."""
        p = _ws(base_dir, path)
        if dispatch_guard is not None:
            try:
                p = p.resolve()
                dispatch_guard(p, write=True)
            except (OSError, RuntimeError, ValueError) as exc:
                return f"[error] {exc}"
        if _path_denied(p, base_dir, mount_roots, ws_root):
            return _deny_msg(path)
        if mount_access(p, mounts) == "ro":
            return _ro_write_msg(path)
        with _path_rw_lock(p).write_guard():
            try:
                text = p.read_text(encoding="utf-8")
            except FileNotFoundError:
                return f"[error] file not found: {path}"
            except OSError as e:
                return f"[error] cannot read {path}: {type(e).__name__}: {e}"
            # find instead of count×2: one scan locates the match and checks
            # for a second one (huge files paid two full passes per edit).
            idx = text.find(old)
            if idx < 0:
                return "[error] not found"
            if text.find(old, idx + len(old)) != -1:
                return "[error] multiple matches"
            try:
                _baseline_snapshot(p, session_id)
                _atomic_write_text(p, text[:idx] + new + text[idx + len(old):])
            except OSError as e:
                return f"[error] cannot write {path}: {type(e).__name__}: {e}"
        # Same ``<!--ginno-code:-->`` trailer as write_file, with op="edit" so
        # the panel can tell an in-place edit from a full overwrite.
        return "ok" + _code_marker(p, "edit") + _observe(p)

    return read_file, write_file, edit_file


def _build_search_tools(
    base_dir: Path,
    mount_roots: list[Path],
    ws_root: Path,
    *, dispatch_guard: Callable | None = None,
) -> tuple[BaseTool, BaseTool]:
    # Explicit roots may resolve within the workspace or any mounted directory.
    search_roots = [ws_root, *mount_roots]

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
        for rr in search_roots:
            try:
                rr_real = os.path.realpath(rr)
            except OSError:
                continue
            if _inside(real, rr_real):
                return rp
        avail = ", ".join(str(rr) for rr in search_roots)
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
                return native_failure(_deny_msg(str(search_root)))
            policy = _deny_policy(base_dir, mount_roots, ws_root)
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
                return native_failure(_deny_msg(str(search_root)))
            header = f"(root: {search_root})" if str(search_root) != str(base_dir) else ""
            ctx_n = max(0, min(10, int(context or 0)))
            rg_hits = _grep_via_rg(pattern, search_root, max_hits, include_ignored, ctx_n)
            if rg_hits is not None:
                hits, partial_note = rg_hits
                return _grep_result(header, hits, partial_note)
            # --- Python fallback (no rg on PATH, or rg failed) ---
            policy = _deny_policy(base_dir, mount_roots, ws_root)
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


def _build_shell_tool(
    base_dir: Path,
    mount_roots: list[Path],
    ws_root: Path,
    mounts: list[tuple[Path, str]],
    _observe: Callable[[Path], str],
    *,
    load_shell_env: Callable[[], dict[str, str]] | None = None,
    dispatch_guard: Callable | None = None,
) -> BaseTool:
    @native_tool
    def bash(command: str, timeout: int = 30) -> NativeToolResult:
        """Run a shell command with the session working directory (the primary
        context folder when one is set) as cwd. Returns stdout+stderr, capped
        head+tail（超预算中间段省略计数；stdout 的被省略中间段会存入工作目录
        ``.ginno-bash-out/``，省略行附 read_file offset/limit 取回提示；超时
        保留已产出内容）. Never raises.

        Prefer built-in directory args (`git -C <path> …`, `rg <pattern>
        <path>`, `pytest <path>`) over `cd <path> && …` — simpler commands
        keep output handling consistent.

        Shell gotchas worth knowing: a pipeline's exit code is the LAST
        command's — an rg failure behind ``| head`` shows up only in the
        stderr section (known rg input errors get a trailing [hint]);
        rg's default engine (Rust regex) has no backreferences or
        look-around, add ``--pcre2`` when a pattern needs them; run ad-hoc
        node scripts from inside the repo (ESM resolves imports from the
        script's own directory, so /tmp scripts cannot see the repo's
        node_modules)."""
        # Weak hard-deny guard (master-plan §2.3 decision-6 interim): scan the
        # command's path-like tokens through the same _path_denied check
        # (which exempts the workspace + mounted dirs). Not a sandbox —
        # dynamically built paths bypass this; full bash policy is TBD.
        from pathlib import Path as _P

        if dispatch_guard is not None:
            try:
                dispatch_guard(base_dir, write=True)
            except PermissionError as exc:
                return native_failure(str(exc))
        observe_candidates: list[Path] = []
        for tok in command.split():
            tok = tok.strip("'\"`;|&")
            if not tok or not (tok.startswith("/") or tok.startswith("~")):
                continue
            candidate = _P(tok).expanduser()
            # `source ~/.zshrc` (and friends) must be allowed — GUI sidecars
            # don't inherit an interactive login env, so skills load user
            # exports this way. ~/.ssh / ~/.ginno stay denied.
            if _is_user_rc(candidate):
                continue
            if _path_denied(candidate, base_dir, mount_roots, ws_root):
                return native_failure(_deny_msg(tok))
            # Project discovery: a repo reached only by absolute path in a bash
            # command is exactly the 2026-09-17 case (git clone into a repo the
            # agent had scaffolded) — it must become visible in this same turn.
            observe_candidates.append(candidate)
        cwd = str(base_dir) if base_dir.is_dir() else None
        # Snapshot workspace images so we can detect pictures the command
        # generates (e.g. matplotlib savefig) and surface them inline in the
        # chat. Detection is workspace-scoped and display-only — the marker
        # is stripped from the model's view by the agent node.
        img_before = snapshot_images(base_dir) if cwd else {}
        try:
            # Prefer the user's login shell so PATH / exports from zshrc
            # (or bashrc) are present even when Ginno was launched from
            # Finder and the sidecar inherited a bare GUI environment.
            # Fall back to /bin/sh -lc if $SHELL is missing.
            user_shell = os.environ.get("SHELL") or "/bin/sh"
            # rtk 集成（tools/rtk_bridge.py）：白名单简单命令且本机装有 rtk 时
            # 改写为 `rtk <命令>` 压缩输出；未命中/无 rtk/开关关闭时原样执行。
            # 输出仍走下方 head+tail 采集链路，行为对模型透明。
            from .rtk_bridge import rewrite as _rtk_rewrite

            effective_command = _rtk_rewrite(command) or command
            # 环境变量注入（tools/env_inject.py）：settings.json 的 "env"
            # 键合并进子进程 env（GUI 启动不继承代理等场景）；无需注入时
            # 返回 None = 沿用继承语义，行为零变化。
            from .env_inject import build_child_env

            # 入站 A2A 沙箱（tools/sandbox.py）：guard 的 exec_root 边界对
            # shell 不生效（命令串只在 readonly 下查白名单），故远端派活的
            # bash 必须走 OS 级隔离。**只影响入站上下文**，桌面用户自己的
            # bash 原样执行。要求沙箱但不可用 → fail-closed 拒绝，绝不静默降级。
            from .sandbox import SandboxUnavailable, sandbox_cwd, sandbox_root, wrap_argv
            from .shell_handoff import allowed, current

            handoff = current.get()
            if handoff and (handoff.command != command or sandbox_root() or not allowed(cwd, command)):
                handoff = None
            argv = wrap_argv([user_shell, "-lc", effective_command], cwd)
            child_cwd = sandbox_cwd(cwd)
            # Use one launch-time snapshot for the process and its output redaction.
            shell_env = load_shell_env() if load_shell_env else {}
            child_env = build_child_env(shell_env) if shell_env else build_child_env()
            if handoff:
                argv, child_env = handoff.launch_args(argv, child_env)
        except SandboxUnavailable as exc:
            return native_failure(f"[error] sandbox required but unavailable: {exc}")
        except (OSError, ValueError) as exc:
            return native_failure(f"[error] cannot prepare command: {type(exc).__name__}: {exc}")
        check_native_guard()
        execution = native_execution.get()
        started_at = time.monotonic()
        deadline = started_at + max(0, timeout)
        if execution is not None:
            deadline = min(deadline, execution.deadline)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=child_cwd,
                env=child_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL if handoff else None,
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            return native_failure(f"[error] cannot execute: {type(exc).__name__}: {exc}")

        if handoff:
            handoff.started(proc.pid, cwd)

        def open_stdout_spill():
            spill_dir = base_dir / BASH_SPILL_DIR
            if (
                cwd is None
                or mount_access(spill_dir, mounts) == "ro"
                or _path_denied(spill_dir, base_dir, mount_roots, ws_root)
            ):
                return None
            return _open_spill(base_dir)

        so = {"head": [], "tail": deque(), "head_len": 0, "tail_len": 0, "total": 0}
        se = {"head": [], "tail": deque(), "head_len": 0, "tail_len": 0, "total": 0}
        private_values = tuple(sorted({value for value in shell_env.values() if value}, key=len, reverse=True))
        stdout = _CappedOutput(BASH_OUT_HEAD, BASH_OUT_TAIL, so, open_stdout_spill, private_values=private_values)
        stderr = _CappedOutput(BASH_ERR_HEAD, BASH_ERR_TAIL, se, private_values=private_values)
        log_masks = (_OutputMasker(private_values), _OutputMasker(private_values)) if handoff else ()

        def capture(stream, mask):
            def feed(text):
                stream.feed(text)
                handoff.capture(mask.feed(text))
            return feed

        completion = None
        try:
            completion = collect_foreground(
                proc, capture(stdout, log_masks[0]) if handoff else stdout.feed,
                capture(stderr, log_masks[1]) if handoff else stderr.feed, deadline,
                handoff.stop if handoff else execution.cancelled if execution is not None else None,
            )
        except OSError as exc:
            return native_failure(
                f"[error] cannot collect shell result: {type(exc).__name__}: {exc}", uncertain=True,
            )
        finally:
            if handoff:
                handoff.complete(completion)
                for mask in log_masks:
                    handoff.capture(mask.finish())
            stdout.finish()
            stderr.finish()
        if execution is not None and execution.cancelled.is_set():
            return native_failure("[error] foreground command cancelled", uncertain=completion.uncertain)
        timed_out = completion.timed_out
        rc = completion.exit_code
        out = (
            f"[exit {rc}]\n{_compose_capped(so, 'stdout')}"
            f"\n--- stderr ---\n{_compose_capped(se, 'stderr')}"
        )
        # stderr head+tail 重组后过 rg 输入类报错分类（见 _RG_USAGE_ERROR_RE
        # 注释）：管道把失败掩成 exit 0 时，靠这段 [hint] 显式暴露。
        hint = _rg_usage_hint("".join(se["head"]) + "".join(se["tail"]))
        if hint:
            out += f"\n{hint}"
        if timed_out:
            applied_timeout = timeout if execution is None else min(timeout, deadline - started_at)
            out = f"[timeout after {applied_timeout:g}s — partial output kept]\n{out}"
        if cwd:
            new_imgs = diff_images(img_before, snapshot_images(base_dir))
            if new_imgs:
                out += "\n" + encode_images_marker(new_imgs)
        result: BashReceipt = {
            "exit_code": rc,
            "stdout": _retained_output(so),
            "stderr": _retained_output(se),
            "timed_out": timed_out,
            "stdout_truncated": _output_truncated(so) or completion.uncertain,
            "stderr_truncated": _output_truncated(se) or completion.uncertain,
        }
        if spill_ref := so.get("spill_path"):
            result["stdout_ref"] = spill_ref
        error = None
        if completion.uncertain:
            error = "[error] foreground command completion could not be confirmed"
            out = f"{error}\n{out}"
        notes = dict.fromkeys(_observe(candidate) for candidate in observe_candidates)
        return NativeToolResult(
            result, out + "".join(notes), error=error, uncertain=completion.uncertain,
            data_partial=timed_out or result["stdout_truncated"] or result["stderr_truncated"],
        )

    return bash
