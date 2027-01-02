"""Bash tool execution, output capture and spill files."""

from __future__ import annotations

import os
import re
import subprocess
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path

from langchain_core.tools import BaseTool

from ..files.images import diff_images, encode_images_marker, snapshot_images
from ..lang import t
from .foreground_shell import OutputFile, collect_foreground
from .native_result import (
    BashReceipt,
    NativeToolResult,
    check_native_guard,
    native_execution,
    native_failure,
    native_tool,
)
from .path_policy import _deny_msg, _is_user_rc, _path_denied, mount_access
from .session_scope import SessionScope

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


def _build_shell_tool(
    base_dir: Path,
    mount_roots: list[Path],
    ws_root: Path,
    mounts: list[tuple[Path, str]],
    _observe: Callable[[Path], str],
    *,
    load_shell_env: Callable[[], dict[str, str]] | None = None,
    dispatch_guard: Callable | None = None,
    scope: SessionScope | None = None,
) -> BaseTool:
    # 会话授权版本（builtin.SessionScope）：每次调用取当前有效挂载集。
    def _live_mounts() -> list[tuple[Path, str]]:
        return scope.mounts() if scope is not None else mounts

    def _live_roots() -> list[Path]:
        return scope.mount_roots() if scope is not None else mount_roots

    @native_tool
    def bash(command: str, timeout: int = 30) -> NativeToolResult:
        """Run a shell command with the session working directory (the primary
        context folder when one is set) as cwd. Returns stdout+stderr, capped
        head+tail（超预算中间段省略计数；stdout 的被省略中间段会存入工作目录
        ``.ginno-bash-out/``，省略行附 read_file offset/limit 取回提示；超时
        保留已产出内容，且只停前台——``cmd &`` 起的后台任务继续运行；要长跑的
        服务用 ``cmd > log 2>&1 &`` 后台起并看日志）. Never raises.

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
        # Semantic fuse: refuse `rm` that would delete home / a disk root /
        # a top-level system directory, regardless of how the target is
        # written (literal, ~, $HOME, glob, sh -c, here-doc, .sh file).
        from .action_evidence import REJECTED
        from .danger_guard import check_command

        if blocked := check_command(command, cwd=base_dir):
            return NativeToolResult(None, blocked, error=blocked, evidence=REJECTED)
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
            if _path_denied(candidate, base_dir, _live_roots(), ws_root):
                return native_failure(_deny_msg(tok, ws_root))
            if scope is not None:
                try:
                    scope.check(candidate, write=True)
                except PermissionError as exc:
                    return native_failure(str(exc))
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
            from .shell_handoff import admissible, current

            handoff = current.get()
            # Structure decides whether the process is supervised; registration
            # (allowed) only decides whether it may be handed off.
            handoff = handoff if handoff and handoff.command == command and not sandbox_root() \
                and admissible(cwd, command) else None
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
        from ..hooks import prepare
        from ..code_mode.contract import fingerprint, path_identity

        def targets():
            return fingerprint(([path_identity(p) for p in observe_candidates], path_identity(child_cwd),
                                load_shell_env() if load_shell_env else {}))

        check_native_guard()
        try:
            if prepare.current() and (not cwd or mount_access(base_dir, _live_mounts()) == 'ro'):
                raise prepare.Veto('PREPARE_MOUNT_DENIED')
            check = prepare.local('bash', base_dir, guard=dispatch_guard, extra=targets)
            check_native_guard()
            check()
        except prepare.Veto as exc:
            from .action_evidence import REJECTED
            return NativeToolResult(None, str(exc), error=str(exc), evidence=REJECTED.with_reason(exc.code))
        execution = native_execution.get()
        started_at = time.monotonic()
        deadline = started_at + max(0, timeout)
        if execution is not None:
            deadline = min(deadline, execution.deadline)
        def open_stdout_spill():
            spill_dir = base_dir / BASH_SPILL_DIR
            if (
                cwd is None
                or mount_access(spill_dir, _live_mounts()) == "ro"
                or _path_denied(spill_dir, base_dir, _live_roots(), ws_root)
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

        # stdout/stderr 落文件而非管道（2026-12-22，foreground_shell.OutputFile）：
        # 后台任务继承写端，管道会在调用返回后让它 SIGPIPE，也会撑着调用不收尾。
        # 采集链路（head/tail/中间段落盘/脱敏）不变——只是由 pump 从文件喂数据。
        out_files: list[OutputFile] = []
        try:
            out_files.append(OutputFile(capture(stdout, log_masks[0]) if handoff else stdout.feed))
            out_files.append(OutputFile(capture(stderr, log_masks[1]) if handoff else stderr.feed))
        except OSError as exc:
            for f in out_files:
                f.close()
            stdout.finish()
            stderr.finish()
            return native_failure(f"[error] cannot prepare output capture: {type(exc).__name__}: {exc}")
        try:
            proc = subprocess.Popen(
                argv,
                cwd=child_cwd,
                env=child_env,
                stdout=out_files[0].write_fd,
                stderr=out_files[1].write_fd,
                stdin=subprocess.DEVNULL if handoff else None,
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            for f in out_files:
                f.close()
            stdout.finish()
            stderr.finish()
            return native_failure(f"[error] cannot execute: {type(exc).__name__}: {exc}")
        # 父进程的写端在 fork 后即可关闭：只剩子进程（及其后台任务）持有。
        for f in out_files:
            f.release_write_fd()

        def pump() -> None:
            for f in out_files:
                f.pump()

        if handoff:
            handoff.started(proc.pid, cwd)

        completion = None
        try:
            completion = collect_foreground(
                proc, pump, deadline,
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
            for f in out_files:
                try:
                    f.pump()
                    f.finish()
                finally:
                    f.close()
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
            out = (
                f"[timeout after {applied_timeout:g}s — foreground stopped; background "
                f"jobs started with & keep running; partial output kept]\n{out}"
            )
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
