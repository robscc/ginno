"""Bounded foreground shell supervision, shared by both tool entry points.

超时/停止契约（2026-12-22，参考 oppi 的 Harness Leaderboard 观察）：只终结命令的
**前台**部分，shell 用 ``cmd &`` 起的后台任务继续活着。非交互 shell（job control
关闭）启动异步命令时会把 SIGINT/SIGQUIT 设为 ignore，且被忽略的信号跨 exec 保持；
前台命令保持默认处置。于是「先给进程组发 SIGINT」就能区分二者：前台立刻退出，
后台无感。宽限后仍存活且 **SIGINT 被忽略** 的进程视为后台任务保留，其余 SIGKILL，
最后补杀 shell 本身。

后台识别（后台任务 = SIGINT 被忽略）：
- Linux：``/proc/<pid>/status`` 的 ``SigIgn`` 掩码；
- macOS：没有 /proc，读 ``sysctl(KERN_PROC)`` 的 ``kinfo_proc.kp_proc.p_sigignore``
  （ps 自己就是这条路；布局按 pid 字段自检，自检失败按「未知=前台」保守处理）。
两个平台都不行 → ``ps`` 列进程组成员，全部按前台处理（退回旧行为：整组清理）。

输出不走管道：调用方把 stdout/stderr 重定向到文件，并传入 ``pump`` 周期性把文件
新增内容喂给采集器。原因：后台任务继承了管道写端，调用返回后我们关掉读端，
它下一次写就收到 SIGPIPE 被杀；且它会一直把「管道未关闭」撑着，让调用无法收尾。
"""

from __future__ import annotations

import codecs
import io
import os
import re
import signal
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event

_POLL_S = 0.05
_RECOVERY_S = 1.0
# SIGINT 宽限：前台命令收到 SIGINT 后退出（默认处置；Python 抛 KeyboardInterrupt；
# 多数服务做 graceful shutdown）。shell 一退出就提前结束等待，不白等。
_GRACE_S = 2.0
_SIGINT_BIT = 1 << (signal.SIGINT - 1)
_PROC = "/proc"
_SIGIGN_RE = re.compile(r"SigIgn:\s*([0-9a-f]+)", re.IGNORECASE)


@dataclass(frozen=True)
class ShellCompletion:
    exit_code: int | None
    timed_out: bool
    uncertain: bool
    cancelled: bool = False


def _signal(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except OSError:
        pass


def _kill_group(proc: subprocess.Popen[bytes]) -> bool:
    """Hard stop: SIGKILL the whole process group (emergency path only)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
        return False
    return True


# ─── 后台任务识别 ───────────────────────────────────────────────────────────


def _sigign_linux(pid: int) -> int | None:
    try:
        with open(f"{_PROC}/{pid}/status", encoding="utf-8", errors="replace") as fh:
            status = fh.read()
    except OSError:
        return None
    match = _SIGIGN_RE.search(status)
    return int(match.group(1), 16) if match else None


# struct kinfo_proc（sys/sysctl.h）：pid 在 kp_proc.p_pid，忽略掩码在
# kp_proc.p_sigignore；两平台（arm64/x86_64）经 SDK 头 offsetof 核对一致。
# 内核 ABI 稳定（/bin/ps 同源）；若某版本布局变化，pid 自检会失败 → 返回 None。
_KINFO_PROC_SIZE = 648
_KINFO_PID_OFF = 40
_KINFO_SIGIGN_OFF = 232


def _sigign_darwin_table() -> dict[int, int] | None:
    """sysctl(KERN_PROC_ALL) → {pid: SigIgn}；失败或布局自检失败 → None。"""
    import ctypes

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.sysctl.argtypes = [
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        mib = (ctypes.c_int * 3)(1, 14, 0)  # CTL_KERN, KERN_PROC, KERN_PROC_ALL
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        got = ctypes.c_size_t(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(got), None, 0) != 0:
            return None
    except (OSError, ValueError, AttributeError):
        return None
    raw = buf.raw[: got.value]
    step = _KINFO_PROC_SIZE
    table: dict[int, int] = {}
    for off in range(0, len(raw) - step + 1, step):
        pid = struct.unpack_from("i", raw, off + _KINFO_PID_OFF)[0]
        table[pid] = struct.unpack_from("I", raw, off + _KINFO_SIGIGN_OFF)[0]
    # 布局自检：本进程必须出现在表里。步长/偏移与当前内核不符时解析出的是垃圾
    # pid，几乎不可能恰好含本进程 pid → 返回 None，调用方按「未知=前台」处理。
    if os.getpid() not in table:
        return None
    return table


def _sigign_darwin(pid: int) -> int | None:
    table = _sigign_darwin_table()
    return None if table is None else table.get(pid)


def sigint_ignored(pid: int) -> bool | None:
    """该进程是否忽略 SIGINT（True/False）；读不到 → None（未知）。"""
    if sys.platform.startswith("linux") and os.path.isdir(_PROC):
        mask = _sigign_linux(pid)
    elif sys.platform == "darwin":
        mask = _sigign_darwin(pid)
    else:
        return None
    return None if mask is None else bool(mask & _SIGINT_BIT)


def group_members(pgid: int) -> list[int]:
    """进程组 ``pgid`` 的成员 pid（Linux 走 /proc，其余走 ``ps``）。"""
    if sys.platform.startswith("linux") and os.path.isdir(_PROC):
        members: list[int] = []
        for entry in os.listdir(_PROC):
            if not entry.isdigit():
                continue
            try:
                with open(f"{_PROC}/{entry}/stat", encoding="utf-8", errors="replace") as fh:
                    stat = fh.read()
            except OSError:
                continue
            try:
                fields = stat[stat.rindex(")") + 2 :].split(" ")
                if int(fields[2]) == pgid:
                    members.append(int(entry))
            except (ValueError, IndexError):
                continue
        return members
    try:
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=,pgid="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    members = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == str(pgid) and parts[0].isdigit():
            members.append(int(parts[0]))
    return members


def _kill_foreground(proc: subprocess.Popen[bytes], pgid: int) -> bool:
    """Final sweep after the SIGINT grace period: SIGKILL every group member that is
    not a background job (SIGINT not ignored / unknown), then the shell itself.
    Background jobs stay alive. Returns True when the shell is confirmed gone."""
    for pid in group_members(pgid):
        if pid == proc.pid:
            continue
        if sigint_ignored(pid):
            continue
        _signal(pid, signal.SIGKILL)
    if proc.poll() is None:
        _signal(proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=_RECOVERY_S)
        return True
    except subprocess.TimeoutExpired:
        return False


class OutputFile:
    """One output stream (stdout or stderr) redirected to an unlinked temp file.

    The child writes through ``write_fd`` (inherited); the parent reads a growing
    snapshot through its own ``read_fd`` (separate open file description → separate
    offset). ``pump()`` feeds everything written so far to the sink; a background job
    may keep appending afterwards without blocking us or hitting SIGPIPE. The path is
    unlinked immediately: no residue whatever happens, space is reclaimed when the
    last holder closes.
    """

    def __init__(self, sink: Callable[[str], None]) -> None:
        fd, path = tempfile.mkstemp(prefix="ginno-bash-", suffix=".log")
        try:
            self.read_fd = os.open(path, os.O_RDONLY)
        except BaseException:
            os.close(fd)
            raise
        finally:
            os.unlink(path)
        self.write_fd = fd
        self._sink = sink
        self._decoder = io.IncrementalNewlineDecoder(
            codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True
        )

    def pump(self) -> None:
        while True:
            data = os.read(self.read_fd, 65536)
            if not data:
                break
            self._sink(self._decoder.decode(data))

    def finish(self) -> None:
        self._sink(self._decoder.decode(b"", final=True))

    def release_write_fd(self) -> None:
        """Parent drops its copy of the write end after the fork (the child keeps its own)."""
        try:
            os.close(self.write_fd)
        except OSError:
            pass
        self.write_fd = -1

    def close(self) -> None:
        for fd in (self.read_fd, self.write_fd):
            if fd < 0:
                continue
            try:
                os.close(fd)
            except OSError:
                pass
        self.read_fd = self.write_fd = -1


def collect_foreground(
    proc: subprocess.Popen[bytes],
    pump: Callable[[], None],
    deadline: float,
    cancelled: Event | None,
) -> ShellCompletion:
    """Wait for ``proc`` (session leader, pgid == pid) until exit, deadline or cancel,
    calling ``pump()`` each tick to move newly written output into the collector.

    On timeout/cancel: SIGINT the group, wait up to ``_GRACE_S`` for the shell to
    exit, then SIGKILL the non-background remainder (see module docstring).
    """
    pgid = proc.pid
    timed_out = interrupted = False
    grace_until: float | None = None
    try:
        while True:
            pump()
            now = time.monotonic()
            rc = proc.poll()
            if grace_until is None:
                if rc is not None:
                    pump()
                    return ShellCompletion(rc, False, False)
                stopping = cancelled is not None and cancelled.is_set()
                if stopping or now >= deadline:
                    timed_out = not stopping
                    interrupted = stopping
                    try:
                        os.killpg(pgid, signal.SIGINT)
                    except OSError:
                        pass
                    grace_until = now + _GRACE_S
                    remaining = _GRACE_S
                else:
                    remaining = deadline - now
            else:
                # The shell exited (foreground done) or the grace ran out → sweep.
                if rc is not None or now >= grace_until:
                    break
                remaining = grace_until - now
            time.sleep(min(_POLL_S, max(remaining, 0.001)))
    except BaseException:
        _kill_group(proc)
        try:
            proc.wait(timeout=_RECOVERY_S)
        except subprocess.TimeoutExpired:
            pass
        raise
    group_stopped = _kill_foreground(proc, pgid)
    pump()
    return ShellCompletion(proc.returncode, timed_out, not group_stopped, interrupted)
