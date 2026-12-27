"""单实例守卫（server.ensure_sole_runtime，2026-11-19 启动序修复）。

背景（三次实锤 07:58×2/08:12×1）：本地 e2e 误启第二 runtime 实例时，
uvicorn 的 lifespan（含 reconcile_orphan_subagents 孤儿收编）先于绑定
失败执行——第二实例看不到主实例内存运行态，把磁盘 meta 里 running 的
子代理误判孤儿 settle 成 stopped，Errno 48 退出前已污染共享状态
（「修复前红灯」由既有 test_subagent_p3.
test_reconcile_orphan_subagents_settles_live_metas 存档：收编确实会把
活 meta 打成 stopped）。守卫把探测提到 main() 最早、uvicorn/app 构造
之前 = 任何共享状态操作之前。
"""

import asyncio
import json
import os
import socket
import sys

import pytest

from ginno_runtime import paths, server
from ginno_runtime.server import ensure_sole_runtime, main


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Occupied:
    """占住一个端口（真实监听）。"""

    def __init__(self) -> None:
        self.s = socket.socket()
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.s.bind(("127.0.0.1", 0))
        self.s.listen(1)
        self.port = self.s.getsockname()[1]

    def close(self) -> None:
        self.s.close()


def test_guard_exits_when_port_occupied(capsys):
    occ = _Occupied()
    try:
        with pytest.raises(SystemExit) as ei:
            ensure_sole_runtime(occ.port, timeout=0.5)
        assert ei.value.code == 3
        err = capsys.readouterr().err
        assert "已被另一个 Ginno runtime 占用" in err
        assert "不触碰任何会话状态" in err
    finally:
        occ.close()


def test_guard_passes_when_port_free():
    # 空闲端口：原样放行（无异常、无输出）
    assert ensure_sole_runtime(_free_port(), timeout=0.5) is None


def test_main_exits_before_uvicorn_when_occupied(monkeypatch, capsys):
    """顺序红线：端口被占时 main() 必须在 uvicorn.run 之前退出——
    uvicorn.run 不被调用 = app/lifespan（孤儿收编等状态操作）从未构造，
    第二实例对运行中会话零接触。"""
    occ = _Occupied()
    try:
        monkeypatch.setenv("GINNO_RUNTIME_PORT", str(occ.port))
        import uvicorn

        called = []

        def _fail_if_reached(*a, **kw):  # pragma: no cover - 红线即失败
            called.append(1)
            raise AssertionError("uvicorn.run 被调用：守卫没拦住！")

        monkeypatch.setattr(uvicorn, "run", _fail_if_reached)
        with pytest.raises(SystemExit) as ei:
            main()
        assert ei.value.code == 3
        assert called == []
        assert "已被另一个 Ginno runtime 占用" in capsys.readouterr().err
    finally:
        occ.close()


def test_main_proceeds_when_port_free(monkeypatch):
    """正常路径不回归：端口空闲 → 守卫放行 → uvicorn.run 正常接管。"""
    port = _free_port()
    monkeypatch.setenv("GINNO_RUNTIME_PORT", str(port))
    import uvicorn

    seen = {}

    def _fake_run(app, **kw):
        seen["port"] = kw.get("port")
        seen["app"] = app is not None

    monkeypatch.setattr(uvicorn, "run", _fake_run)
    main()
    assert seen == {"port": port, "app": True}


def test_claim_writes_owner_and_lock_error_names_holder(monkeypatch):
    """持锁者把 pid/ppid/shell_pid/started_at/argv0 写到锁旁 owner 文件；
    第二个实例的 "already in use" 报错必须带出这些信息（幽灵 runtime 溯源）。"""
    monkeypatch.setenv("GINNO_SHELL_PID", "4242")
    with server._claim_runtime_home():
        owner = json.loads((paths.home() / "runtime.lock.owner").read_text(encoding="utf-8"))
        assert owner["pid"] == os.getpid()
        assert owner["ppid"] == os.getppid()
        assert owner["shell_pid"] == "4242"
        assert owner["started_at"]
        assert "argv0" in owner
        with pytest.raises(RuntimeError) as ei:
            with server._claim_runtime_home():
                pytest.fail("second runtime entered the same data directory")
        msg = str(ei.value)
        assert "already in use" in msg
        assert f"pid={os.getpid()}" in msg
        assert "shell_pid=4242" in msg
        assert "started_at=" in msg


def test_lock_error_without_owner_file_says_unknown():
    """owner 文件缺失（老版本持锁 / 写失败）时不能把锁错误本身搞挂。"""
    import fcntl

    home = paths.home()
    home.mkdir(parents=True, exist_ok=True)
    fd = os.open(home / "runtime.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="owner unknown"):
            with server._claim_runtime_home():
                pytest.fail("lock should be held by the raw fd")
    finally:
        os.close(fd)


def test_main_logs_runtime_start_identity(monkeypatch):
    """runtime 启动首行把 pid/ppid/argv0 写进 sidecar.log（幽灵溯源用）。"""
    port = _free_port()
    monkeypatch.setenv("GINNO_RUNTIME_PORT", str(port))
    monkeypatch.setenv("GINNO_SHELL_PID", "777")
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: None)
    main()
    log = (paths.home() / "logs" / "sidecar.log").read_text(encoding="utf-8")
    lines = [ln for ln in log.splitlines() if "runtime_start" in ln]
    assert len(lines) == 1
    line = lines[0]
    assert f"pid={os.getpid()}" in line
    assert f"ppid={os.getppid()}" in line
    assert "argv0=" in line
    assert "shell_pid=777" in line


@pytest.mark.asyncio
async def test_lifespan_holds_data_directory_until_shutdown_finishes(monkeypatch):
    entered = asyncio.Event()
    stopping = asyncio.Event()
    shutdown_started = asyncio.Event()
    release = asyncio.Event()
    phases = []

    async def execute_phase(_tasks, phase, _handles):
        phases.append(phase)
        if phase == server.startup_tasks.PHASE_SHUTDOWN and not shutdown_started.is_set():
            shutdown_started.set()
            await release.wait()

    monkeypatch.setattr(server.startup_tasks, "execute_phase", execute_phase)

    async def serve():
        async with server.lifespan(server.app):
            entered.set()
            await stopping.wait()

    first = asyncio.create_task(serve())
    try:
        await entered.wait()
        stopping.set()
        await shutdown_started.wait()
        with pytest.raises(RuntimeError, match="already in use"):
            async with server.lifespan(server.app):
                pytest.fail("a second runtime entered the same data directory during shutdown")
        assert phases == [server.startup_tasks.PHASE_STARTUP, server.startup_tasks.PHASE_SHUTDOWN]
    finally:
        release.set()
        await first
    async with server.lifespan(server.app):
        assert phases[-1] == server.startup_tasks.PHASE_STARTUP
