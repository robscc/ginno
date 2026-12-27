"""Declarative startup/shutdown task table powering ``server.lifespan``.

server.py 的 lifespan 启动段原是约 330 行平铺块：十几个 ``try/except
(continuing)`` + 5 个 ``create_task``，任务间依赖靠隐含顺序假设。本模块
把它表化：

* :data:`STARTUP_TASKS` / :data:`SHUTDOWN_TASKS` — 声明表，每任务一个
  :class:`PhaseTask`（name / phase / run 回调 / fail_policy / depends_on /
  timeout_s）。**表序即执行序**（拓扑序退化为列表序，不重排——与原
  lifespan 平铺顺序逐块一一对应，见各任务体的 ``原块 N`` 注释）。
* :func:`execute_phase` — 通用执行器：按表序执行，``fail_policy``
  分流（``abort`` 失败立即 re-raise 中断本阶段；``continue`` 失败记
  exception 日志后继续），``timeout_s`` 非空时用
  :func:`asyncio.wait_for` 包裹（超时取消该任务体并按 fail_policy
  分流）。P1-2 起启动表逐任务加闸（档位与白名单见 STARTUP_TASKS
  前注释），关闭表整体不加闸（优雅关闭窗口本身只有 ~3s，外层
  uvicorn 强杀是真正的兜底）。注意闸只对**返回 awaitable** 的任务体
  可真实触发：同步任务体直接在 event loop 里跑（不进 wait_for），
  其 timeout_s 是声明性耗时预算——任务体日后 async 化即自动生效。

fail_policy 归类（保守，对应原代码形态）：

* 原块自带 ``try/except ... (continuing)`` 外壳 → ``continue``（外壳
  移交执行器统一承担；原块内**嵌套的** try/except 有独立语义与日志
  tag，逐字保留在任务体内不动）。
* 原块无 try 包裹（``paths.ensure_layout`` / ``set_main_loop`` /
  agents/workflows seed / MCP registry 等）→ ``abort``（失败原样向上
  传播；启动段 abort 时 lifespan 尚未进入 ``try:``，yield 后的
  shutdown 段不会执行——与原平铺语义一致）。

任务体迁自 server.py lifespan，逻辑逐字保留（仅有的适配：局部任务
句柄改挂 :class:`LifespanHandles`、facade 私有名改为从真源延迟
import）。``_watch_shell_pid`` / ``_connect_mcp_background`` 两个纯
lifespan 辅助随迁本模块，server.py 底部 facade 照旧 re-export。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import signal
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, Callable

from . import agents as agents_reg
from . import paths, settings_gate, settings_store, usage_store
from . import server_shared as shared
from . import workflows as wf_store
from .hooks.dispatcher import HookDispatcher
from .mcp.registry import MCPRegistry
from .server_shared import _ensure_turn_log, _log
from .todos import store as todo_store

# --------------------------------------------------------------------------- #
# 拆出的子模块（re-export：本模块对外符号面保持不变）
# --------------------------------------------------------------------------- #
from .startup_tasks_bodies import (  # noqa: F401 — re-export
    _task_agents_registry_seed,
    _task_anyio_thread_limiter,
    _task_apply_system_proxy,
    _task_asyncio_default_executor,
    _task_browser_connector_setup,
    _task_browser_profile_shutdown,
    _task_cancel_background_tasks,
    _task_connector_seed,
    _task_delegated_chat_start,
    _task_delegated_chat_stop,
    _task_delegation_reconcile,
    _task_devswap_watch,
    _task_ensure_layout,
    _task_ensure_turn_log,
    _task_hooks_init,
    _task_i18n_health_check,
    _task_lastwords_mark_shutdown,
    _task_lastwords_write_signal,
    _task_mcp_background_connect,
    _task_mcp_registry_init,
    _task_memory_sweep,
    _task_mods_classic_hooks,
    _task_plan_watcher_recovery,
    _task_refresh_session_metas,
    _task_requeue_pending_titles,
    _task_run_reconciliation,
    _task_run_tasks_shutdown,
    _task_scheduler_start,
    _task_scheduler_stop,
    _task_search_index_build,
    _task_session_files_migration,
    _task_set_main_loop,
    _task_shell_watch,
    _task_startup_check,
    _task_startup_maintenance,
    _task_subagent_reconcile,
    _task_subagent_type_seed,
    _task_synth_tasks_shutdown,
    _task_tasks_registry_start,
    _task_tasks_registry_stop,
    _task_team_recovery,
    _task_todo_seed,
    _task_usage_cleanup,
    _task_web_permissions_migration,
    _task_worker_registry_reconcile,
    _task_worker_watch,
    _task_workflows_seed,
    _connect_mcp_background,
    _watch_shell_pid,
    _watch_workers,
)
from .startup_tasks_core import (  # noqa: F401 — re-export
    _FAIL_LOG_FMT,
    FAIL_ABORT,
    FAIL_CONTINUE,
    PHASE_SHUTDOWN,
    PHASE_STARTUP,
    LifespanHandles,
    PhaseTask,
    execute_phase,
    shutdown_step,
)


# --------------------------------------------------------------------------- #
# 纯 lifespan 辅助（自 server.py 迁入，server.py 底部 facade re-export）
# --------------------------------------------------------------------------- #

async def _lastwords_recover_task() -> None:
    await asyncio.sleep(2.0)
    try:
        from .lastwords import recover_lastwords

        await recover_lastwords()
    except Exception:  # noqa: BLE001
        _log.exception("lastwords recovery failed (continuing)")

def _task_lastwords_recover(handles: LifespanHandles) -> None:
    # 原块 36（无 try → abort）。遗言恢复（docs/lastwords-design.md §1）：
    # 上个进程留下的 lastwords/ 快照按 mode 注入回原 session（notify 折叠带
    # / auto headless 续跑）。后台 task + 全 try 包裹——恢复失败绝不炸启动；
    # 延时 2s 让 MCP/会话装配先行（注入要 _ensure_session 就绪）。
    handles.lastwords_recover_task = asyncio.create_task(_lastwords_recover_task())


#: 启动任务表。**表序即执行序**，与 server.py 原 lifespan 平铺块 1-36
#: 一一对应（见各任务体「原块 N」注释；2026-12-20 追加的 27b/37 两块
#: 注册表状态回收任务按同样纪律登记）；任何插入/删除/重排都必须同步
#: tests/unit/test_startup_tasks.py 的快照断言。
#:
#: 损坏降级跳过名单（``skip_when_settings_corrupt=True``，settings-integrity
#: 2026-11-22 复核补强；守卫快照见 test_settings_gate.py）：settings.json
#: 损坏时**不启动执行/恢复/外部进程型**后台任务——
#:
#: * ``plan_watcher_recovery`` — 恢复 active 清单 watcher = 续跑执行；
#: * ``team_recovery`` — 恢复型结构变更（建 leader 会话/删孤儿会话）；
#: * ``requeue_pending_titles`` — 后台 LLM 标题生成；
#: * ``connector_seed`` — 渠道注册（配置在损坏文件里，注册即照错误配置营业）；
#: * ``mcp_background_connect`` — 连外部 MCP 进程；
#: * ``scheduler_start`` — 定时执行 + 孤儿 running 行**自动续跑**（最重的
#:   执行面）；
#: * ``tasks_registry_start`` — 后台任务恢复设施（detached 认领 + reaper）；
#: * ``lastwords_recover`` — auto 模式 headless 续跑恢复；
#: * ``worker_watch`` — 花名册定期检查会强制终态并经完成闸门回传父级
#:   （可能开 wake turn），属执行面，降级时不巡。
#:
#: **不跳过**的对账收尾类（delegation/subagent/run_reconciliation/
#: worker_registry_reconcile）：它们把幽灵 running 态翻成终态/stale——是防
#: 卡死，不是执行工作；跳过反而留下一堆永远 running 的幽灵行。
#: worker_registry_reconcile 只写 meta（不开 turn），与同类一致。
#: devswap/shell watch 是 watchdog（本职是活着），
#: browser_connector_setup 半安装态误杀排障成本高（与不加闸白名单同理）。
#: 健康文件零影响：判定只在 startup 做一次；运行期损坏由 settings_gate
#: 的 ASGI 闸门动态兜底；修复后需重启补启（health/repair 提示）。
#:
#: timeout 档位（P1-2 逐任务加闸，值 = 预算声明 + async 任务体的真实闸）：
#:
#: * 60s — 纯内存/确定性瞬时（构造对象、mkdir、读单个配置/seed、
#:   create_task 型）与轻文件系统扫描（读少量 meta、目录 glob 清理）。
#:   实测均在亚秒级，60s ≥ 实测×5 且远高于冷盘/杀毒扫描抖动。
#: * 120s — 重文件系统扫描：全量会话/checkpoint 级遍历或大批量文件
#:   迁移（search_index_build 任务体只起线程、闸为预算声明；
#:   memory_sweep / session_files_migration / requeue_pending_titles
#:   幂等可断点续跑，超时取消安全）。
#: * 300s — refresh_session_metas：abort 任务 + 扫全部会话 meta，宽闸
#:   防误杀（触发即启动失败，语义从「无限卡住」变「明确报错」）。
#:
#: 不加闸白名单（startup 4 项 + shutdown 全表，守卫测试钉死）：
#:
#: * browser_connector_setup — 写扩展/native host manifest 到用户目录，
#:   涉及外部可见状态（chrome://extensions 加载路径），误杀在半安装态
#:   的排障成本高；best-effort 语义下慢一点也不阻塞后续。
#: * mcp_background_connect — 慢 MCP server 连接有 per-server timeout
#:   自身语义，且任务体只是 create_task（瞬时），闸既无意义又易误读。
#: * devswap_watch / shell_watch / worker_watch — watchdog 型长驻任务
#:   （watcher 的本职就是活着），任务体同样只是 create_task；闸只会误杀。
#: * lastwords_recover 同为 create_task 型但无外部依赖，给了 60s 预算闸。
#: * shutdown 全表 — uvicorn timeout_graceful_shutdown=3s 才是真正的
#:   关闭预算；执行器层加闸要么永不触发（>3s）要么抢跑 uvicorn 的
#:   优雅收尾（<3s，误杀正常收尾），故整体不加。

STARTUP_TASKS: tuple[PhaseTask, ...] = (
    PhaseTask(
        name="ensure_layout",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_ensure_layout,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="startup_maintenance",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_startup_maintenance,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="search_index_build",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_search_index_build,
        timeout_s=120.0,
    ),
    PhaseTask(
        name="startup_check",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_startup_check,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="delegation_reconcile",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_delegation_reconcile,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="plan_watcher_recovery",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_plan_watcher_recovery,
        timeout_s=60.0,
        skip_when_settings_corrupt=True,
    ),
    PhaseTask(
        name="team_recovery",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_team_recovery,
        timeout_s=60.0,
        skip_when_settings_corrupt=True,
    ),
    PhaseTask(
        name="i18n_health_check",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_i18n_health_check,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="set_main_loop",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_set_main_loop,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="anyio_thread_limiter",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_anyio_thread_limiter,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="asyncio_default_executor",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_asyncio_default_executor,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="requeue_pending_titles",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        depends_on=("set_main_loop",),
        run=_task_requeue_pending_titles,
        timeout_s=120.0,
        skip_when_settings_corrupt=True,
    ),
    PhaseTask(
        name="apply_system_proxy",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_apply_system_proxy,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="ensure_turn_log",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_ensure_turn_log,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="usage_cleanup",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_usage_cleanup,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="memory_sweep",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_memory_sweep,
        timeout_s=120.0,
    ),
    PhaseTask(
        name="session_files_migration",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_session_files_migration,
        timeout_s=120.0,
    ),
    PhaseTask(
        name="hooks_init",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_hooks_init,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="mods_classic_hooks",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        depends_on=("hooks_init",),
        run=_task_mods_classic_hooks,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="todo_seed",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_todo_seed,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="connector_seed",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_connector_seed,
        timeout_s=60.0,
        skip_when_settings_corrupt=True,
    ),
    PhaseTask(
        name="browser_connector_setup",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_browser_connector_setup,
    ),
    PhaseTask(
        name="agents_registry_seed",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_agents_registry_seed,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="web_permissions_migration",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_web_permissions_migration,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="workflows_seed",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_workflows_seed,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="subagent_type_seed",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_subagent_type_seed,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="subagent_reconcile",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_subagent_reconcile,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="worker_registry_reconcile",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        depends_on=("subagent_reconcile",),
        run=_task_worker_registry_reconcile,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="run_reconciliation",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_run_reconciliation,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="refresh_session_metas",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_refresh_session_metas,
        timeout_s=300.0,
    ),
    PhaseTask(
        name="mcp_registry_init",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_mcp_registry_init,
        timeout_s=60.0,
    ),
    PhaseTask(
        name="mcp_background_connect",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        depends_on=("mcp_registry_init",),
        run=_task_mcp_background_connect,
        skip_when_settings_corrupt=True,
    ),
    PhaseTask(
        name="scheduler_start",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_scheduler_start,
        timeout_s=60.0,
        skip_when_settings_corrupt=True,
    ),
    PhaseTask(
        name="tasks_registry_start",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_CONTINUE,
        run=_task_tasks_registry_start,
        timeout_s=60.0,
        skip_when_settings_corrupt=True,
    ),
    PhaseTask(
        name="devswap_watch",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_devswap_watch,
    ),
    PhaseTask(
        name="shell_watch",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_shell_watch,
    ),
    PhaseTask(
        name="worker_watch",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_worker_watch,
        skip_when_settings_corrupt=True,
    ),
    PhaseTask(
        name="lastwords_recover",
        phase=PHASE_STARTUP,
        fail_policy=FAIL_ABORT,
        run=_task_lastwords_recover,
        timeout_s=60.0,
        skip_when_settings_corrupt=True,
    ),
    PhaseTask(
        name="delegated_chat_start",
        phase=PHASE_STARTUP,
        depends_on=("refresh_session_metas",),
        run=_task_delegated_chat_start,
        timeout_s=15.0,
        skip_when_settings_corrupt=True,
    ),
)



# One budget across both pools. Leave room for Mods and the shell's 6s deadline.
_MCP_CLOSE_SECONDS = 2.0


def _observe_close(task: asyncio.Task) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        _log.warning("shutdown_mcp failure group=%s error=%s", task.get_name(), type(error).__name__)


async def _task_mcp_close_all(handles: LifespanHandles) -> None:
    from .mcp.session import close_all_scopes

    tasks = [asyncio.create_task(close_all_scopes(), name="session")]
    if shared._mcp:
        tasks.append(asyncio.create_task(shared._mcp.close_all(), name="global"))
    for task in tasks:
        task.add_done_callback(_observe_close)
    try:
        _, pending = await asyncio.wait(tasks, timeout=_MCP_CLOSE_SECONDS)
        if pending:
            _log.warning("shutdown_mcp timeout budget_s=%s groups=%s", _MCP_CLOSE_SECONDS,
                         sorted(t.get_name() for t in pending))
    finally:
        # wait_for/gather can wait indefinitely for cancellation-resistant SDKs.
        for task in tasks:
            if not task.done():
                task.cancel()


async def _task_mods_channel_shutdown(handles: LifespanHandles) -> None:
    # 原块 S-10。Mods bus teardown (§5.2): stop the channel and any
    # dev-spawned broker child. Best-effort; never masks the shutdowns
    # above.
    from .mods.channel import shutdown_channel

    await shutdown_channel()

#: 关闭任务表。**表序即执行序**，与 server.py 原 lifespan finally 段平铺
#: 块 S-1..S-10 一一对应（见各任务体「原块 S-N」注释）。
SHUTDOWN_TASKS: tuple[PhaseTask, ...] = (
    PhaseTask(
        name="delegated_chat_stop",
        phase=PHASE_SHUTDOWN,
        run=_task_delegated_chat_stop,
    ),
    PhaseTask(
        name="lastwords_mark_shutdown",
        phase=PHASE_SHUTDOWN,
        fail_policy=FAIL_CONTINUE,
        run=_task_lastwords_mark_shutdown,
    ),
    PhaseTask(
        name="cancel_background_tasks",
        phase=PHASE_SHUTDOWN,
        fail_policy=FAIL_ABORT,
        run=_task_cancel_background_tasks,
    ),
    PhaseTask(
        name="lastwords_write_signal",
        phase=PHASE_SHUTDOWN,
        fail_policy=FAIL_CONTINUE,
        run=_task_lastwords_write_signal,
    ),
    PhaseTask(
        name="scheduler_stop",
        phase=PHASE_SHUTDOWN,
        fail_policy=FAIL_CONTINUE,
        depends_on=("cancel_background_tasks",),
        run=_task_scheduler_stop,
    ),
    PhaseTask(
        name="run_tasks_shutdown",
        phase=PHASE_SHUTDOWN,
        fail_policy=FAIL_CONTINUE,
        run=_task_run_tasks_shutdown,
    ),
    PhaseTask(
        name="synth_tasks_shutdown",
        phase=PHASE_SHUTDOWN,
        fail_policy=FAIL_CONTINUE,
        run=_task_synth_tasks_shutdown,
    ),
    PhaseTask(
        name="tasks_registry_stop",
        phase=PHASE_SHUTDOWN,
        fail_policy=FAIL_CONTINUE,
        depends_on=("cancel_background_tasks",),
        run=_task_tasks_registry_stop,
    ),
    PhaseTask(
        name="browser_profile_shutdown",
        phase=PHASE_SHUTDOWN,
        fail_policy=FAIL_CONTINUE,
        run=_task_browser_profile_shutdown,
    ),
    PhaseTask(
        name="mcp_close_all",
        phase=PHASE_SHUTDOWN,
        fail_policy=FAIL_ABORT,
        run=_task_mcp_close_all,
    ),
    PhaseTask(
        name="mods_channel_shutdown",
        phase=PHASE_SHUTDOWN,
        fail_policy=FAIL_CONTINUE,
        run=_task_mods_channel_shutdown,
    ),
)
