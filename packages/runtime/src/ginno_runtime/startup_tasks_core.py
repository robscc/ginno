"""startup/shutdown 任务表的类型与通用执行器（从 startup_tasks.py 拆出，纯搬移）。

startup_tasks 继续 re-export 全部符号（PHASE_* / FAIL_* / LifespanHandles /
PhaseTask / shutdown_step / execute_phase），外部调用方零改动。
"""

from __future__ import annotations

import asyncio
import inspect
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, Callable

from . import settings_gate, settings_store
from .server_shared import _log

PHASE_STARTUP = "startup"
PHASE_SHUTDOWN = "shutdown"

FAIL_CONTINUE = "continue"
FAIL_ABORT = "abort"

#: 执行器对 continue 任务失败时的统一日志格式。原平铺块各自的日志 tag
#: （如 ``startup_maintenance_failed (continuing)``）由任务 name 派生，
#: 文案有最小漂移（词间加空格），无任何测试/解析依赖该文案。
_FAIL_LOG_FMT = "%s failed (continuing)"


@dataclass
class LifespanHandles:
    """跨 startup/shutdown 两阶段传递的任务句柄（原 lifespan 局部变量）。

    shutdown 段只在 startup 全部走完后（yield 之后）才执行，届时各
    句柄必已赋值——与原局部变量生命周期一致。
    """

    mcp_connect_task: asyncio.Task | None = None
    scheduler_task: asyncio.Task | None = None
    tasks_registry_started: bool = False
    devswap_watch_task: asyncio.Task | None = None
    shell_watch_task: asyncio.Task | None = None
    lastwords_recover_task: asyncio.Task | None = None
    worker_watch_task: asyncio.Task | None = None


@dataclass(frozen=True)
class PhaseTask:
    """一条声明式启动/关闭任务。

    :param name: 任务名（snake_case）；守卫测试钉死全表 name 序。
    :param phase: ``startup`` / ``shutdown``，须与所在表匹配（执行器校验）。
    :param run: 回调，签名 ``(handles) -> Awaitable | None``。同步任务
        返回 None（执行器跳过 await），异步任务返回 awaitable。
    :param fail_policy: ``continue``（失败记日志后继续）/ ``abort``
        （失败 re-raise 中断本阶段）。
    :param depends_on: 声明性依赖（仅守卫校验，不参与排序——表序即执行序）。
    :param timeout_s: 可选超时；非空时任务体被 :func:`asyncio.wait_for`
        包裹，超时即取消并按 fail_policy 分流。
    :param skip_when_settings_corrupt: 损坏降级硬线（settings-integrity）：
        startup 检测到 settings.json 损坏时跳过本任务。只给**执行/恢复/
        外部进程型**任务打标——对账收尾类（delegation/subagent/run
        reconcile）不标：它们把幽灵 running 态翻成 error，是防卡死而非
        执行工作。跳过的任务仍计入 completed（depends_on 守卫与 shutdown
        对账不炸），运行期入口由 settings_gate 的 ASGI 闸门兜底。
    """

    name: str
    phase: str
    run: Callable[[LifespanHandles], Any]
    fail_policy: str = FAIL_CONTINUE
    depends_on: tuple[str, ...] = ()
    timeout_s: float | None = None
    skip_when_settings_corrupt: bool = False


@contextmanager
def shutdown_step(name: str):
    start = time.monotonic()
    _log.info("shutdown_step begin task=%s", name)
    result = "ok"
    try:
        yield
    except BaseException as exc:
        result = type(exc).__name__
        raise
    finally:
        _log.info("shutdown_step end task=%s result=%s elapsed_ms=%.1f",
                  name, result, (time.monotonic() - start) * 1000)


async def execute_phase(
    tasks: tuple[PhaseTask, ...], phase: str, handles: LifespanHandles
) -> list[str]:
    """按表序执行一个阶段的全部任务，返回完成 name 列表（表序）。

    :param phase: 本阶段期望值（startup / shutdown）；表内任何任务的
        ``phase`` 与之不符即 ``RuntimeError``（表 bug，两阶段同罪）。

    * 表序即执行序——不拓扑排序、不重排（等价性契约，守卫测试钉住）。
    * ``depends_on`` 仅作声明守卫：依赖未在更早的表位完成即
      ``RuntimeError``（表 bug，属于编程错误，两阶段同罪）。
    * ``abort`` 失败原样 re-raise（startup 段 = lifespan 向上抛、
      不进 yield/finally；shutdown 段 = finally 内抛出，替换在途
      异常——均与原平铺语义一致）。

    损坏降级硬线（settings-integrity，2026-11-22 复核补强）：startup
    阶段开始时读一次 settings.json 三态，损坏则跳过所有
    ``skip_when_settings_corrupt`` 任务（记 warning、仍计 completed），
    并置 settings_gate 的 startup 降级标记（修复后 health/repair 响应
    会提示重启补启这些组件）。健康文件零影响——判定只在 startup 做一次，
    运行期损坏由 settings_gate ASGI 闸门动态兜底。shutdown 阶段无此逻辑。
    """
    settings_corrupt = (
        phase == PHASE_STARTUP and settings_store.load_doc().corrupt
    )
    settings_gate.reset_startup_degraded()
    if settings_corrupt:
        settings_gate.note_startup_degraded()
        _log.warning(
            "startup_degraded_settings_corrupt: execution/recovery tasks "
            "will be skipped until restart (see settings_gate)"
        )
    completed: list[str] = []
    done: set[str] = set()
    for task in tasks:
        if task.phase != phase:
            raise RuntimeError(
                f"phase task {task.name!r} declares phase {task.phase!r} "
                f"in a {phase!r} execution"
            )
        missing = [dep for dep in task.depends_on if dep not in done]
        if missing:
            raise RuntimeError(
                f"phase task {task.name!r} depends_on {missing} not yet "
                "completed — list order IS the execution order; fix the "
                "table, do not reorder it."
            )
        if settings_corrupt and task.skip_when_settings_corrupt:
            # 跳过仍计 completed：depends_on 守卫与「表序=执行序」语义
            # 不被降级态破坏（被跳任务当前无人依赖；见字段 docstring）。
            _log.warning(
                "startup_task_skipped_settings_corrupt task=%s", task.name
            )
            completed.append(task.name)
            done.add(task.name)
            continue
        try:
            with shutdown_step(task.name) if phase == PHASE_SHUTDOWN else nullcontext():
                outcome = task.run(handles)
                if inspect.isawaitable(outcome):
                    if task.timeout_s is not None:
                        await asyncio.wait_for(outcome, task.timeout_s)
                    else:
                        await outcome
        except Exception:
            if task.fail_policy == FAIL_ABORT:
                raise
            _log.exception(_FAIL_LOG_FMT, task.name)
        completed.append(task.name)
        done.add(task.name)
    return completed
