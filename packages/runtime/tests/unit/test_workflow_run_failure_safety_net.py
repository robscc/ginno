"""工作流失败态的安全网（2026-12-12 日志体检第 2 项）。

现象：2026-12-09 06:02 启动的「Wiki 编译」运行立刻失败，状态却挂了 18 小时的
「运行中」，直到次日重启的对账才改成中断。

根因：run 任务的收尾回调（``_spawn_run_task`` 的 done-callback，即「绝不静默
挂在运行中」的兜底）为了截取 traceback 做了一次按需加载。安装包在应用运行期间
被替换后，按需加载抛 ``zlib.error``——回调在第一步就放弃，失败标记整段跳过。
失败落盘函数 ``_mark_run_failed`` 的首行是同一条按需加载，同样在故障状态下
抛错，从调用方的 except 块逃逸。

修复：
- traceback 只是附加信息：引擎的截取器取不到就用标准库格式化，绝不挡住失败
  落盘（``_failure_traceback``）；
- 收尾回调拆成「完整路径 + 最后手段」：完整路径任何一步出错，都退到
  ``_fail_run_last_resort``——不按需加载、不推送、各步互不依赖，状态写入带
  ``only_from`` 保护，绝不覆盖已到终态的运行，绝不抛。

覆盖：按需加载失败时的收尾回调与失败落盘、事件日志写不出时的最后手段、
终态不被覆盖、无终态事件的收尾回归、正常路径的 traceback 与引擎截取器逐字
一致。
"""

from __future__ import annotations

import asyncio
import builtins
import zlib

import pytest

from ginno_runtime.workflows import events as wf_events
from ginno_runtime.workflows import store

pytestmark = pytest.mark.unit


def _runs():
    # 宿主模块先完成初始化（workflows_runs 约定只能经它加载）。
    import ginno_runtime.api.workflows  # noqa: F401
    from ginno_runtime.api import workflows_runs

    return workflows_runs


def _absolute_import(name: str, globals_: dict | None, level: int) -> str:
    """相对导入传给 ``__import__`` 的 name 不带包前缀——按帧的 ``__package__``
    还原成绝对模块名，否则故障注入会静默落空（对照实验里已踩过）。"""
    if level == 0:
        return name
    parts = ((globals_ or {}).get("__package__") or "").split(".")
    if level > 1:
        parts = parts[: len(parts) - (level - 1)]
    return ".".join(parts + ([name] if name else []))


@pytest.fixture
def stale_bundle(monkeypatch):
    """应用运行期间安装包被替换后的进程：引擎模块一 import 就读到坏归档
    （真机 traceback：``pyimod01_archive.py extract`` → ``zlib.error``）。
    命中与否由 ``stale_bundle.hits`` 记录——用例必须断言它真的命中。"""
    real_import = builtins.__import__
    hits: list[str] = []

    def broken(name, globals=None, locals=None, fromlist=(), level=0):
        absolute = _absolute_import(name, globals, level)
        if absolute == "ginno_runtime.workflows.engine":
            hits.append(absolute)
            raise zlib.error("Error -3 while decompressing data: incorrect header check")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", broken)
    return hits


def _running_run() -> str:
    wf = store.create_def(
        {
            "name": "SafetyNet",
            "dsl": {
                "entry": "s1",
                "nodes": [{"id": "s1", "type": "llm", "prompt": "a"}],
                "edges": [],
            },
        }
    )
    run = store.create_run(wf)
    _patch(run["id"], status="running")
    return run["id"]


def _patch(run_id: str, **fields) -> None:
    run = store.get_run(run_id)
    run.update(fields)
    store._write_json(store._run_path(run_id), run)


async def _boom() -> None:
    raise RuntimeError("driver exploded")


async def _returns_silently() -> None:
    return None


async def _settle(task: asyncio.Task) -> None:
    """等任务结束并让 done-callback 跑完；不传播任务自己的异常。"""
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_done_callback_fails_the_run_when_lazy_imports_are_broken(stale_bundle, caplog):
    """2026-12-09 真机形态：任务异常结束 + 引擎模块加载不了 → 运行必须当场
    变成 failed，而不是挂到下次重启。完整路径自己扛住：traceback 用标准库
    回落，状态、事件、时间戳照常写入，不需要退到最后手段。"""
    runs = _runs()
    run_id = _running_run()
    task = runs._spawn_run_task(run_id, _boom())
    await _settle(task)

    assert stale_bundle, "故障注入必须真的命中引擎模块的按需加载"
    run = store.get_run(run_id)
    assert run["status"] == "failed", run
    assert "RuntimeError: driver exploded" in (run.get("error") or "")
    assert run.get("finished"), "终态必须落 finished 时间戳"
    assert "RuntimeError: driver exploded" in (
        (run.get("error_detail") or {}).get("traceback") or ""
    )
    errs = wf_events.read_events(run_id, kind="error")
    assert errs and "driver exploded" in (errs[-1].get("error") or "")
    assert run_id not in runs._base._WF_RUN_TASKS
    assert not any("workflow_run_guard_failed" in r.getMessage() for r in caplog.records)


async def test_mark_run_failed_persists_when_lazy_imports_are_broken(stale_bundle):
    """失败落盘不再以 traceback 截取为前提：状态与事件照常写入，traceback 用
    标准库格式回落。"""
    runs = _runs()
    run_id = _running_run()
    await runs._mark_run_failed(run_id, RuntimeError("provider down"))
    assert stale_bundle, "故障注入必须真的命中引擎模块的按需加载"

    run = store.get_run(run_id)
    assert run["status"] == "failed"
    assert run["error"] == "RuntimeError: provider down"
    assert "RuntimeError: provider down" in ((run.get("error_detail") or {}).get("traceback") or "")
    errs = wf_events.read_events(run_id, kind="error")
    assert errs and "provider down" in (errs[-1].get("error") or "")


async def test_last_resort_marks_the_run_failed_when_the_event_log_is_unwritable(
    monkeypatch, caplog
):
    """完整路径在写事件日志时出错 → 最后手段仍把状态落成 failed，并留下
    两条可追的日志：哪一步坏了、最后手段写了什么。"""

    def _disk_full(*a, **k):
        raise OSError(28, "No space left on device")

    runs = _runs()
    monkeypatch.setattr(runs._base.wf_events, "append_event", _disk_full)
    run_id = _running_run()
    task = runs._spawn_run_task(run_id, _boom())
    await _settle(task)

    run = store.get_run(run_id)
    assert run["status"] == "failed", run
    assert "driver exploded" in (run.get("error") or "")
    assert run.get("finished")
    messages = [r.getMessage() for r in caplog.records]
    assert any("workflow_run_guard_failed" in m and run_id in m for m in messages)
    assert any("workflow_run_last_resort run=" in m and run_id in m for m in messages)
    assert any("workflow_run_last_resort_partial" in m and "part=event" in m for m in messages)


async def test_last_resort_reports_when_even_the_status_write_fails(monkeypatch, caplog):
    """连状态都写不进去时不抛、不静默：留一条带 run id 的错误日志。"""
    runs = _runs()
    run_id = _running_run()

    def _no_write(*a, **k):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(runs, "_set_run_status", _no_write)
    runs._fail_run_last_resort(run_id, RuntimeError("x"))
    assert any(
        "workflow_run_last_resort_failed" in r.getMessage() and run_id in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize("terminal", ["done", "paused"])
async def test_last_resort_never_overwrites_a_terminal_run(stale_bundle, terminal):
    """已到终态的运行不被收尾回调改写：done 不变 failed；paused 仍可续跑。"""
    runs = _runs()
    run_id = _running_run()
    _patch(run_id, status=terminal, error=None)
    task = runs._spawn_run_task(run_id, _boom())
    await _settle(task)
    # 运行已到终态：回调在读到状态后直接返回，根本不会去取 traceback
    assert stale_bundle == []

    run = store.get_run(run_id)
    assert run["status"] == terminal, run
    assert not run.get("error")


async def test_done_callback_fails_a_run_that_never_emitted_a_terminal_event():
    """既有兜底回归：任务正常返回但运行仍是 running（某条路径忘了写终态）。"""
    runs = _runs()
    run_id = _running_run()
    task = runs._spawn_run_task(run_id, _returns_silently())
    await _settle(task)

    run = store.get_run(run_id)
    assert run["status"] == "failed"
    assert run["error"] == "run task ended without emitting a terminal event"


async def test_failure_traceback_matches_the_engine_trimmer_on_the_normal_path():
    """无故障时 traceback 仍由引擎的截取器产出（逐字一致），回落分支不参与。"""
    from ginno_runtime.workflows.engine import _trimmed_traceback

    runs = _runs()
    try:
        raise ValueError("normal path")
    except ValueError as exc:
        assert runs._failure_traceback(exc) == _trimmed_traceback(exc)
