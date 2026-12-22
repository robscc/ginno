"""bash 超时不应连带杀掉 ``cmd &`` 后台任务（2026-12-22）。

Harness Leaderboard 轨迹（oppi 项目分析）：服务类任务里模型用 ``python server.py &``
起服务再跑前台探活；前台探活超时后旧实现对整个进程组 SIGKILL，后台服务一起死，
服务类任务通过率 0–6%。契约：超时/停止只终结**前台**部分，后台任务继续活着。
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from threading import Event

import pytest

from ginno_runtime.tools.builtin import build_builtin_tools
from ginno_runtime.tools.foreground_shell import group_members, sigint_ignored

pytestmark = pytest.mark.unit


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return not r.stdout.strip().startswith("Z")


def _reap(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


@pytest.fixture
def tools(tmp_path: Path):
    return {t.name: t for t in build_builtin_tools(str(tmp_path))}


def test_timeout_keeps_background_jobs(tools, tmp_path: Path):
    # 相对路径落 cwd（= base_dir）：绝对 /var/folders 路径会被路径守卫拒绝
    bg_pid_file = tmp_path / "bg.pid"
    fg_pid_file = tmp_path / "fg.pid"
    command = (
        "sleep 100 & echo $! > bg.pid; "
        "echo before-timeout; "
        "sh -c 'echo $$ > fg.pid; exec sleep 100'"
    )
    out = tools["bash"].invoke({"command": command, "timeout": 1})
    assert "[timeout after" in out
    assert "before-timeout" in out  # 输出快照可读
    bg_pid = int(bg_pid_file.read_text().strip())
    fg_pid = int(fg_pid_file.read_text().strip())
    try:
        assert _alive(bg_pid), f"background sleep {bg_pid} was killed on timeout:\n{out}"
        assert not _alive(fg_pid), f"foreground sleep {fg_pid} still running after timeout"
    finally:
        _reap(bg_pid)
        _reap(fg_pid)
    assert bg_pid != fg_pid


def test_background_job_output_after_call_does_not_break(tools, tmp_path: Path):
    """后台任务持续写 stdout（继承 fd）：调用方拿到快照即返回，不被其拖住。"""
    bg_pid_file = tmp_path / "bg.pid"
    command = (
        "sh -c 'while :; do echo tick; sleep 0.05; done' & echo $! > bg.pid; "
        "echo started; sleep 100"
    )
    t0 = time.monotonic()
    out = tools["bash"].invoke({"command": command, "timeout": 1})
    elapsed = time.monotonic() - t0
    bg_pid = int(bg_pid_file.read_text().strip())
    try:
        assert "[timeout after" in out
        assert "started" in out
        assert elapsed < 10, f"call blocked on background job output: {elapsed:.1f}s"
        assert _alive(bg_pid), "chatty background job was killed on timeout"
    finally:
        _reap(bg_pid)


# ---- 识别原语 ──────────────────────────────────────────────────────────────


def _spawn(cmd: str) -> subprocess.Popen:
    return subprocess.Popen(
        ["/bin/sh", "-c", cmd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def test_sigint_ignored_distinguishes_background_from_foreground():
    proc = _spawn("sleep 30 & sleep 30")
    try:
        time.sleep(0.5)
        members = group_members(proc.pid)
        assert proc.pid in members and len(members) == 3, members
        flags = {pid: sigint_ignored(pid) for pid in members if pid != proc.pid}
        # 本机（macOS sysctl / Linux /proc）必须能识别；识别不出来=None 会让修复
        # 退化为整组清理，正是本 PR 要消灭的行为，所以这里不允许 None。
        assert all(v is not None for v in flags.values()), flags
        assert sorted(flags.values()) == [False, True], flags
        assert sigint_ignored(proc.pid) is False  # 非交互 shell 本身不忽略 SIGINT
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def test_group_members_unknown_pgid_is_empty():
    assert group_members(99999999) == []


# ---- 停止路径细节 ─────────────────────────────────────────────────────────


def test_foreground_that_traps_sigint_is_killed_after_grace(tools, tmp_path, monkeypatch):
    """前台进程自己捕获 SIGINT 不退出：宽限后必须被 SIGKILL（不能被误判为后台）。"""
    from ginno_runtime.tools import foreground_shell

    monkeypatch.setattr(foreground_shell, "_GRACE_S", 0.5)
    ws = tmp_path  # build_builtin_tools(str(tmp_path)) 的 cwd
    out = tools["bash"].invoke(
        {
            "command": (
                "python3 -c 'import signal,time,os; signal.signal(signal.SIGINT, lambda *a: None); "
                'open("fg.pid","w").write(str(os.getpid())); time.sleep(100)\''
            ),
            "timeout": 1,
        }
    )
    assert "[timeout after" in out
    fg_pid = int((ws / "fg.pid").read_text())
    try:
        assert not _alive(fg_pid), "SIGINT-trapping foreground process survived the timeout"
    finally:
        _reap(fg_pid)


def test_cancel_keeps_background_jobs(tools, tmp_path: Path):
    """用户 stop（cancel 事件）与超时同路径：前台停、后台留。"""
    from ginno_runtime.tools import foreground_shell

    proc = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 100 & echo $! > bg.pid; sleep 100"],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    stop = Event()
    timer = threading.Timer(0.5, stop.set)
    timer.start()
    completion = foreground_shell.collect_foreground(
        proc, lambda: None, time.monotonic() + 60, stop
    )
    timer.cancel()
    bg_pid = int((tmp_path / "bg.pid").read_text())
    try:
        assert completion.cancelled and not completion.timed_out
        assert completion.exit_code is not None
        assert _alive(bg_pid), "background job killed on cancel"
    finally:
        _reap(bg_pid)


def test_output_file_pump_reads_incrementally():
    from ginno_runtime.tools.foreground_shell import OutputFile

    chunks: list[str] = []
    f = OutputFile(chunks.append)
    try:
        f.pump()
        assert chunks == []
        os.write(f.write_fd, b"hello\r\nworld\n")
        f.pump()
        assert "".join(chunks) == "hello\nworld\n"
        os.write(f.write_fd, "中文✓".encode())
        f.pump()
        assert "".join(chunks) == "hello\nworld\n中文✓"
        # 一个 UTF-8 多字节序列被拆在两次 read 之间也不会解坏
        os.write(f.write_fd, "é".encode())
        f.pump()
        assert "".join(chunks).endswith("é")
    finally:
        f.close()
