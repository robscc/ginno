"""Cold restart with disposable records, no shell or actual PID probes."""

import json
import os
import signal
import time
from unittest.mock import Mock

import pytest

from ginno_runtime.tasks import store, swap
from ginno_runtime.tasks.registry import Task, TaskRegistry

pytestmark = pytest.mark.unit


@pytest.fixture
def reg(isolated_home, monkeypatch):
    registry = TaskRegistry()
    for name in ("kill", "killpg", "getpgid"):
        monkeypatch.setattr(os, name, Mock(return_value=42))
    monkeypatch.setattr(registry, "_popen", Mock(side_effect=AssertionError("replay")))
    monkeypatch.setattr(registry, "_emit_event", Mock())
    monkeypatch.setattr("ginno_runtime.lastwords.record_background_tasks", Mock())
    monkeypatch.setattr("ginno_runtime.mcp.background.resume_remote_tasks", Mock())
    return registry


def row(**fields):
    return dict(
        {
            "id": "t_one",
            "status": "running",
            "pid": 42,
            "detached": True,
            "started_at": time.time() - 60,
            "origin_kind": "unknown",
        },
        **fields,
    )


@pytest.mark.parametrize("pid", [-1, 0, 1, True, "42", 2**80, 42])
async def test_pid_alone_never_authorizes_control(reg, pid):
    store.write_index({"t_one": row(pid=pid)})
    reg.start()
    await reg.stop_all()
    os.kill.assert_not_called()
    os.killpg.assert_not_called()
    assert reg.lookup("t_one")["status"] == "interrupted"
    reg._popen.assert_not_called()


async def test_exit_evidence_survives_two_restarts(reg):
    store.write_index({"t_one": row()})
    store.append_log("t_one", "tail\n")
    store.exit_code_path("t_one").write_text("9")
    for _ in range(2):
        reg.start()
        await reg.stop_all()
        rec = reg.lookup("t_one")
        assert rec["status"] == "finished" and rec["exit_code"] == 9
        assert not rec.get("interrupted_note")
        assert store.read_log_tail("t_one", 1) == ["tail"]
    os.kill.assert_not_called()
    reg._emit_event.assert_not_called()


async def test_bad_rows_do_not_block_good_history(reg):
    store.write_index(
        {
            "t_one": row(detached=False),
            "t_bad": [],
            "t_other": row(),
            "t_time": row(id="t_time", started_at="broken"),
            "..": row(id="..", status="finished"),
        }
    )
    reg.start()
    await reg.stop_all()
    assert [r["id"] for r in reg.list()] == ["t_one"]
    assert reg.lookup("t_one")["status"] == "interrupted"


async def test_corrupt_index_recovers_valid_meta(reg):
    store.write_meta("t_one", row(status="finished", exit_code=7))
    store.write_meta("t_bad", row())
    store.index_path().write_text("{")
    reg.start()
    await reg.stop_all()
    assert list(store.read_index()) == ["t_one"]
    assert reg.lookup("t_one")["exit_code"] == 7
    reg._popen.assert_not_called()


async def test_verified_fifo_rejoin_and_stop(reg, monkeypatch):
    record = row(swap_token="ginno-bg-" + "a" * 32)
    store.write_index({"t_one": record})
    root = store.task_dir("t_one")
    root.mkdir()
    pipe = root / "stream"
    os.mkfifo(pipe, 0o600)
    leader = Mock(returncode=0, stdout=record["swap_token"].encode())
    monkeypatch.setattr(swap.subprocess, "run", Mock(return_value=leader))
    writer = os.open(pipe, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(writer, b"before\n")
        reg.start()
        t = reg._get("t_one")
        assert t.adopted and t.record["ended_at"] is None
        assert (root / "owner").read_text().strip() == str(os.getpid())
        os.write(writer, b"after\n")
        leader.stdout = b"other process"
        reg._signal(t, signal.SIGTERM)
        os.killpg.assert_not_called()
        leader.stdout = record["swap_token"].encode()
        reg._signal(t, signal.SIGTERM)
        os.killpg.assert_called_once_with(42, signal.SIGTERM)
        store.exit_code_path("t_one").write_text("0")
    finally:
        os.close(writer)
    reg._reap_once()
    await reg.stop_all()
    reg._emit_event.assert_called_once_with(t, "finished")
    assert store.read_log_tail("t_one", 2) == ["before", "after"]
    assert not pipe.exists()


def local(reg, **fields):
    task = Task(row(detached=False, **fields))
    task.proc = Mock(pid=42)
    reg._tasks["t_one"] = task
    return task


def test_natural_exit_beats_late_timeout_and_stop(reg, monkeypatch):
    task = local(reg, timeout_s=1)
    task.proc.poll.return_value = 0
    monkeypatch.setattr(reg, "_signal_stop", Mock())
    reg.stop("t_one")
    reg._reap_once()
    reg._signal_stop.assert_not_called()
    reg._emit_event.assert_called_once_with(task, "finished")


def test_timeout_not_overwritten_by_stop(reg, monkeypatch):
    task = local(reg, timeout_s=1)
    task.proc.poll.return_value = None
    monkeypatch.setattr(reg, "_signal_stop", Mock())
    reg._reap_once()
    reg.stop("t_one")
    task.proc.poll.return_value = -15
    reg._reap_once()
    reg._emit_event.assert_called_once_with(task, "timeout")


def test_duplicate_completion_does_not_rewrite_or_reinject(reg):
    task = local(reg)
    reg._finalize(task, "finished", 7)
    reg._finalize(task, "stopped", None)
    reg._emit_event.assert_called_once_with(task, "finished")
    assert (
        json.loads(store.meta_path("t_one").read_text())
        == store.read_index()["t_one"]
        == task.record
    )


def test_index_failure_can_retry(reg, monkeypatch):
    task = local(reg)
    with monkeypatch.context() as patch:
        patch.setattr(store, "write_index", Mock(side_effect=OSError))
        with pytest.raises(OSError):
            reg._finalize(task, "finished", 0)
    assert task.record["status"] == "running"
    reg._finalize(task, "finished", 0)
    reg._emit_event.assert_called_once_with(task, "finished")


async def test_restart_during_adoption_preserves_pending_state(reg, monkeypatch):
    record = row(swap_token="ginno-bg-" + "b" * 32, swap_pending=True, detached=False)
    store.write_index({"t_one": record})
    monkeypatch.setattr(swap, "attach", Mock(side_effect=RuntimeError("simulated crash")))
    with pytest.raises(RuntimeError):
        reg.start()
    assert store.read_index()["t_one"] == record
    monkeypatch.setattr(swap, "attach", Mock(return_value=None))
    store.append_log("t_one", "last\n")
    store.exit_code_path("t_one").write_text("0")
    reg.start()
    await reg.stop_all()
    assert reg.lookup("t_one")["status"] == "finished"


async def test_restart_after_log_cap(reg, monkeypatch):
    monkeypatch.setattr(store, "config", lambda: {"log_cap_mb": 1})
    rec = row(detached=False, log_bytes=0, truncated=False)
    store.write_index({"t_one": rec})
    store.append_log("t_one", b"x" * 1100000 + b"\nlast\n")
    assert store.shrink_log_if_needed("t_one", rec)
    reg.start()
    await reg.stop_all()
    saved = store.read_index()["t_one"]
    assert saved["truncated"] and saved["log_bytes"] == store.log_path("t_one").stat().st_size
    assert store.read_log_tail("t_one", 1) == ["last"]


async def test_two_unconsumed_notifications_rescued_once(reg, monkeypatch):
    import asyncio
    from ginno_runtime.tasks import inject

    stash = []
    monkeypatch.setattr(inject.shared, "_STEER_STASH", {"s": stash})
    monkeypatch.setattr(inject.shared, "steer_enqueue", lambda sid, e: stash.append(e))
    monkeypatch.setattr(inject, "_STEER_WATCHERS", {})
    monkeypatch.setattr(inject, "_session_live", lambda sid: False)
    queued = []
    monkeypatch.setattr(inject, "_queue_injection", lambda sid, text, payload: queued.append(text))
    for tid in ("first", "second"):
        inject._steer_inject("s", tid, {"task": tid})
    await asyncio.gather(*inject._STEER_WATCHERS.values())
    assert queued == ["first", "second"]
    assert not inject.shared._STEER_STASH


def test_unrepresentable_pid_never_probed(reg):
    assert not swap.owns_group(row(pid=2**80, swap_token="ginno-bg-" + "a" * 32))
    os.getpgid.assert_not_called()


def test_removed_task_cannot_be_republished(reg):
    task = local(reg)
    task.proc.poll.return_value = 0
    store.write_index({"t_one": task.record})
    task.record["status"] = "finished"
    reg.remove("t_one")
    reg._finalize(task, "finished", 0)
    assert not store.read_index() and not store.task_dir("t_one").exists()
    reg._emit_event.assert_not_called()


def test_external_commit_retry_does_not_duplicate_result(reg, monkeypatch):
    tid = reg.register_external({"tool_use_id": "one"})["id"]
    with monkeypatch.context() as patch:
        patch.setattr(store, "write_index", Mock(side_effect=OSError))
        with pytest.raises(OSError):
            reg.finish_external(tid, "finished", "done")
    reg.finish_external(tid, "finished", "done")
    reg.finish_external(tid, "stopped", "late")
    assert store.read_log_tail(tid, 10) == ["done"]
    reg._emit_event.assert_called_once_with(reg._get(tid), "finished")


def test_unverified_local_group_never_signalled(reg):
    task = local(reg)
    task.proc.poll.return_value = None
    os.getpgid.return_value = 41
    reg._signal(task, signal.SIGTERM)
    os.killpg.assert_not_called()
    os.getpgid.return_value = 42
    task.proc.pid = 43
    reg._signal(task, signal.SIGTERM)
    os.killpg.assert_not_called()
    task.proc.pid = 42
    reg._signal(task, signal.SIGTERM)
    os.killpg.assert_called_once_with(42, signal.SIGTERM)


def test_empty_index_does_not_resurrect_removed_history(reg):
    store.write_meta("t_one", row(status="finished"))
    store.write_index({})
    assert reg.lookup("t_one") is None


def test_concurrent_terminal_callbacks_commit_once(reg):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    task = local(reg)
    gate = Barrier(2, timeout=3)

    def finish(status):
        gate.wait()
        reg._finalize(task, status, 0 if status == "finished" else None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(finish, ["finished", "stopped"]))
    assert (
        task.record
        == store.read_index()["t_one"]
        == json.loads(store.meta_path("t_one").read_text())
    )
    reg._emit_event.assert_called_once_with(task, task.record["status"])


async def test_bg_logs_after_restart_is_owner_only(reg, monkeypatch):
    from ginno_runtime.tools import tasks

    store.write_index({"t_one": row(status="finished", origin_session="owner", exit_code=0)})
    store.append_log("t_one", "retained-output\n")
    reg.start()
    await reg.stop_all()
    assert reg.try_get("t_one") is None
    monkeypatch.setattr(tasks, "get_registry", lambda: reg)
    owner = tasks.build_task_tools(session_id="owner")[2]
    other = tasks.build_task_tools(session_id="other")[2]
    for opts in ({}, {"full": True}, {"snapshot": True}):
        payload = {"task_id": "t_one", **opts}
        assert "retained-output" in owner.invoke(payload)
        assert other.invoke(payload) == tasks.LOGS_NOT_OWNER
    assert "unknown task" in owner.invoke({"task_id": "t_missing"})
    assert reg.try_get("t_one") is None
