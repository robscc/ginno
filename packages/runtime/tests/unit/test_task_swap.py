"""Real shell/FIFO handoff across independent task registries."""

import asyncio
import os
import signal
import subprocess
import sys
import time

import pytest

from ginno_runtime.tasks import inject, store, swap
from ginno_runtime.tasks.registry import TaskRegistry

pytestmark = [pytest.mark.unit, pytest.mark.skipif(os.name != "posix", reason="POSIX shell")]


async def until(predicate):
    async with asyncio.timeout(8):
        while not predicate():
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("action", ["finish", "stop", "timeout", "gap"])
async def test_swap_rejoins_same_shell(isolated_home, monkeypatch, action):
    events = []
    monkeypatch.setattr(inject, "on_task_event", lambda rec, kind, **kw: events.append(kind))
    old, new = TaskRegistry(), TaskRegistry()
    old.start()
    marker = isolated_home / "dev-override" / "task-handoff.pid"
    marker.parent.mkdir(exist_ok=True)
    rec = old.spawn(
        command="echo START; while [ ! -f release ]; do sleep 0.05; done; echo END; exit 7",
        title="test",
        cwd=str(isolated_home),
        origin_session="s-test",
        origin_turn="turn",
        timeout_s=3 if action == "timeout" else 30,
    )
    tid = rec["id"]
    proc = old._get(tid).proc
    try:
        await until(lambda: "START" in store.read_log_tail(tid, 5))
        assert swap.owns_group(rec)
        assert not swap.owns_group({**rec, "swap_token": "ginno-bg-invalid"})
        marker.write_text(str(os.getpid()))
        await old.stop_all()
        marker.unlink()
        assert proc.poll() is None
        if action == "gap":
            (isolated_home / "release").touch()
            await until(lambda: store.exit_code_path(tid).exists())
        new.start()
        assert new.get(tid)["pid"] == proc.pid
        new.check_session_control(tid, "s-test")
        if action == "stop":
            new.stop(tid)
        if action == "finish":
            (isolated_home / "release").touch()
        await until(lambda: new.get(tid)["status"] != "running")
        status = {"stop": "stopped", "timeout": "timeout"}.get(action, "finished")
        assert events == [status]
        if status == "finished":
            assert new.get(tid)["exit_code"] == 7
            assert store.read_log_tail(tid, 10) == ["START", "END"]
        proc.wait(timeout=3)
    finally:
        marker.unlink(missing_ok=True)
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=3)
        for registry in (old, new):
            if registry.started:
                await registry.stop_all()


async def test_quit_without_matching_swap_stops_shell(isolated_home):
    marker = isolated_home / "dev-override" / "task-handoff.pid"
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(str(os.getpid() + 1))
    assert not swap.requested()
    marker.write_text(str(os.getpid()))
    os.utime(marker, (time.time() - 60,) * 2)
    assert not swap.requested()
    reg = TaskRegistry()
    reg.start()
    rec = reg.spawn(
        command="sleep 60", title="test", cwd=None, origin_session="s-test", origin_turn=None
    )
    await reg.stop_all()
    assert reg._get(rec["id"]).proc.poll() is not None
    assert not store.read_index()[rec["id"]].get("swap_pending")


@pytest.mark.parametrize("detached", [False, True])
async def test_previous_runtime_really_exits(isolated_home, monkeypatch, detached):
    # No Python objects or open pipe handles shared between the two runtimes.
    producer = r"""
import asyncio, os, pathlib, sys
from ginno_runtime.tasks import store
from ginno_runtime.tasks.registry import TaskRegistry

async def main():
    home = pathlib.Path(os.environ["GINNO_HOME"])
    marker = home / "dev-override" / "task-handoff.pid"
    marker.parent.mkdir(exist_ok=True)
    reg = TaskRegistry()
    reg.start()
    rec = reg.spawn(command="echo ready; while [ ! -f release ]; do sleep 0.05; done; echo resumed; exit 9",
                    title="survive", cwd=str(home), origin_session="s-cross", origin_turn=None,
                    detached=sys.argv[1] == "True")
    async with asyncio.timeout(6):
        while not store.read_log_tail(rec["id"], 1):
            await asyncio.sleep(0.05)
    marker.write_text(str(os.getpid()))
    await reg.stop_all()
    marker.unlink()

asyncio.run(main())
"""
    monkeypatch.setenv("SHELL", "/bin/sh")
    subprocess.run(
        [sys.executable, "-c", producer, str(detached)],
        check=True,
        timeout=40,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    (rec,) = store.read_index().values()
    tid = rec["id"]
    reg = TaskRegistry()
    events = []
    monkeypatch.setattr(inject, "on_task_event", lambda rec, kind, **kw: events.append(kind))
    try:
        await asyncio.sleep(1.2)
        assert swap.owns_group(rec)
        reg.start()
        assert reg.get(tid)["pid"] == rec["pid"]
        (isolated_home / "release").touch()
        await until(lambda: reg.get(tid)["status"] == "finished")
        assert reg.get(tid)["exit_code"] == 9
        assert store.read_log_tail(tid, 5) == ["ready", "resumed"]
        assert events == ["finished"]
    finally:
        if reg.started:
            await reg.stop_all()
        if swap.owns_group(rec):
            os.killpg(rec["pid"], signal.SIGKILL)


async def test_watch_and_backpressure_across_swap(isolated_home, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr("ginno_runtime.tasks.registry.WATCH_MIN_INTERVAL_S", 0)
    events = []
    monkeypatch.setattr(inject, "on_task_event", lambda rec, kind, **kw: events.append(kind))
    old, new = TaskRegistry(), TaskRegistry()
    old.start()
    rec = old.spawn(
        command=(
            "echo READY; printf PAR; while [ ! -f go ]; do sleep 0.05; done; "
            "echo TIAL; echo READY; yes line | head -n 50000; sleep 20"
        ),
        title="watch",
        cwd=str(isolated_home),
        origin_session="s-test",
        origin_turn=None,
        mode="server",
        healthy="READY",
        watch=[{"pattern": "PARTIAL"}],
    )
    tid = rec["id"]
    proc = old._get(tid).proc
    try:
        await until(lambda: events == ["healthy"])
        monkeypatch.setattr(swap, "requested", lambda: True)
        await old.stop_all()
        monkeypatch.setattr(swap, "requested", lambda: False)
        (isolated_home / "go").touch()
        await asyncio.sleep(0.2)
        new.start()
        await until(lambda: "watch" in events)
        await until(lambda: store.log_path(tid).stat().st_size >= 250020)
        assert events == ["healthy", "watch"]
        assert store.log_path(tid).read_bytes() == b"READY\nPARTIAL\nREADY\n" + b"line\n" * 50000
        await new.stop_all()
        proc.wait(timeout=4)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=3)
        for registry in (old, new):
            if registry.started:
                await registry.stop_all()


async def test_failed_handoff_watchdog_cleans_group(isolated_home, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(swap, "_WRAPPER", swap._WRAPPER.replace("left=90", "left=2"))
    reg = TaskRegistry()
    reg.start()
    rec = reg.spawn(
        command="echo READY; sleep 60",
        title="guard",
        cwd=None,
        origin_session="s",
        origin_turn=None,
    )
    proc = reg._get(rec["id"]).proc
    try:
        await until(lambda: store.read_log_tail(rec["id"], 1))
        monkeypatch.setattr(swap, "requested", lambda: True)
        await reg.stop_all()
        assert proc.poll() is None
        await until(lambda: proc.poll() is not None)
        assert proc.returncode != 0
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=3)
        if reg.started:
            await reg.stop_all()
