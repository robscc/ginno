"""startup/shutdown 任务体实现（从 startup_tasks.py 拆出，纯搬移）。

声明表 :data:`STARTUP_TASKS` / :data:`SHUTDOWN_TASKS` 与执行器留在
startup_tasks.py；本模块只放 ``_task_*`` 回调体，startup_tasks 继续
re-export 它们，外部调用方零改动。
"""

from __future__ import annotations

import asyncio
import os
import signal

from . import agents as agents_reg
from . import paths, usage_store
from . import server_shared as shared
from . import workflows as wf_store
from .hooks.dispatcher import HookDispatcher
from .mcp.registry import MCPRegistry
from .server_shared import _ensure_turn_log, _log
from .startup_tasks_core import LifespanHandles
from .todos import store as todo_store


async def _watch_shell_pid(poll_s: float = 2.0, fire=None) -> None:
    """壳 pid 看守（反孤儿化，2026-11-04）：壳硬死（崩溃/强退/kill -9）时
    sidecar 不随之消亡——孤儿 sidecar 占着 8787、后台命令全体陪跑（当日
    PID 60637 事故）。轮询 env GINNO_SHELL_PID（壳 spawn 时注入，prod/dev
    两分支都有；无 env = 人肉看管的裸 dev 服务，不启用），壳 pid 消失或本
    进程被过继（ppid 变化）即自请退出：给自己发 SIGTERM → uvicorn 优雅
    关闭（timeout_graceful_shutdown 兜底）→ lifespan finally 的 stop_all
    等一起收尾。``fire`` 参数仅测试注入。
    """
    raw = os.environ.get("GINNO_SHELL_PID", "")
    if not raw.isdigit() or int(raw) <= 1:
        return
    shell_pid = int(raw)
    ppid0 = os.getppid()
    while True:
        await asyncio.sleep(poll_s)
        gone = os.getppid() != ppid0  # 被过继 = 直接父（壳/uv wrapper）没了
        if not gone:
            try:
                os.kill(shell_pid, 0)
            except ProcessLookupError:
                gone = True
            except OSError:
                pass  # PermissionError 等：pid 复用为他户进程，保守视作活着
        if gone:
            _log.info("shell_gone_self_terminating shell_pid=%s", shell_pid)
            (fire or (lambda: os.kill(os.getpid(), signal.SIGTERM)))()
            return


async def _connect_mcp_background() -> None:
    try:
        await shared._mcp.connect_all()
    except Exception:
        _log.exception("background MCP connect_all failed")


async def _watch_workers(poll_s: float | None = None) -> None:
    """Worker 花名册定期检查（2026-12-20 注册表状态回收）。

    每 ``poll_s``（缺省 ``worker_bus.liveness.WORKER_SWEEP_S``）跑一遍
    ``sweep_workers``：活 worker 刷新心跳；登记在但执行器已退出的（turn
    任务没了 / 委托 CLI 子进程死了）回收登记并强制终态。没有它，一份泄漏
    登记会让花名册永久「working」——而 badge / 闸门 / ``/api/running`` 早
    就经 ``running_turn_alive`` 判死。单次失败只记日志，循环不退。
    """
    from .worker_bus import liveness as _wl

    interval = poll_s if poll_s is not None else _wl.WORKER_SWEEP_S
    while True:
        await asyncio.sleep(interval)
        try:
            await _wl.sweep_workers()
        except Exception:  # noqa: BLE001 — 看守循环绝不因单次失败退出
            _log.exception("worker_sweep_failed (continuing)")


# --------------------------------------------------------------------------- #
# startup 任务体（迁自 server.py lifespan 启动段；「原块 N」= 原平铺顺序）
# --------------------------------------------------------------------------- #

def _task_ensure_layout(handles: LifespanHandles) -> None:
    # 原块 1（无 try → abort）。
    paths.ensure_layout()
    from .exec_access import create_token

    try:
        create_token()
    except (OSError, AttributeError):
        _log.warning("local_exec_dispatch_token_unavailable", exc_info=True)


def _task_startup_maintenance(handles: LifespanHandles) -> None:
    # 原块 2。数据卫生（app-iter-harness 04_ginno_ux 工单批，
    # maintenance.py）：孤儿 artifact、失效 workspace、无 agent 的历史
    # 会话、陈旧 last_error、重复标题。幂等 + best-effort —— 任何一步
    # 失败都不阻止启动。
    from .maintenance import run_startup_maintenance

    run_startup_maintenance()


def _task_search_index_build(handles: LifespanHandles) -> None:
    # 原块 3。P0-1 消息索引：后台增量构建，搜索在它完成前只匹配标题。
    import threading as _threading

    from . import search_index as _search_index

    _threading.Thread(
        target=_search_index.build_index, name="search-index", daemon=True
    ).start()


def _task_startup_check(handles: LifespanHandles) -> None:
    # 原块 4。P4-2 启动自检：轻量（不读 checkpoint、不发 HTTP），结果经
    # /api/health 暴露。
    from . import diagnostics

    diagnostics.startup_check()


def _task_delegation_reconcile(handles: LifespanHandles) -> None:
    # 原块 5（外层 try/except pass 整块原样保留——reconcile 失败会短路
    # 后三个 backfill，拆分会改语义）。
    # 委托子会话启动对账：上个进程的后台委托随重启消亡，running 态存量
    # 一律改判 error，避免侧栏出现永远转圈的委托行（2026-10-05）。
    try:
        from .delegation_sessions import reconcile_running_delegations

        reconcile_running_delegations()
        # type 主动标注的一次性迁移（2026-10-29）：历史 main 会话 type 缺省
        # 补写 "main"——worker 协议的可派活白名单不再靠缺省反推。幂等，
        # 收敛后每次启动零写入。
        try:
            from .session_meta import backfill_session_types

            n = backfill_session_types()
            if n:
                _log.info("session_type_backfill stamped=%d", n)
        except Exception:
            _log.exception("session_type_backfill_failed (continuing)")
        # 手动挂载 → 订阅 一次性迁移（2026-12-04 面板改纯订阅）：存量
        # linked_user 转成 digest 订阅、linked_hidden 作废。必须先于订阅对账,
        # 迁移出的订阅才能进 _WATCHED / 补发。幂等，收敛后零写入。
        try:
            from .worker_bus.watch import migrate_mounted_links

            n = migrate_mounted_links()
            if n:
                _log.info("linked_mounted_migrated=%d", n)
        except Exception:
            _log.exception("linked_mounted_migrate_failed (continuing)")
        # Worker 协议订阅对账（worker-protocol-design §6.2）：崩溃在终态
        # 翻转与回传之间错过的订阅，启动时补发 + 重建 _WATCHED 快查表。
        try:
            from .worker_bus import reconcile_subscriptions

            reconcile_subscriptions()
        except Exception:
            _log.exception("worker_reconcile_failed (continuing)")
        # Worker ask_user 中断透传对账（relay-question 设计）：恢复
        # pending_relay 登记表 + 墓碑（qid 幂等跨重启），并对已问未答的
        # 订阅者重注入编排指令（模板标注提醒）。
        try:
            from .worker_bus import reconcile_relay

            reconcile_relay()
        except Exception:
            _log.exception("relay_reconcile_failed (continuing)")
        # 关联会话戳对账（topbar-unification §3.2）：历史 watch 订阅在订阅方
        # 没有 linked_auto 截（戳只在新动作落）——补上,旧订阅才能进面板。
        try:
            from .session_links import backfill_linked_stamps

            n = backfill_linked_stamps()
            if n:
                _log.info("linked_stamps_backfilled=%d", n)
        except Exception:
            _log.exception("linked_stamps_backfill_failed (continuing)")
    except Exception:  # noqa: BLE001 — 启动绝不因对账失败而中断
        pass


def _task_plan_watcher_recovery(handles: LifespanHandles) -> None:
    # 原块 6。清单 watcher 恢复（subagent-plan-orchestration-design.md §6）：
    # 扫全部 open 清单——active 的会话起 watcher 接着跑（running 条目靠
    # tick 对账自动校准）；pending_confirm 等用户，不起。会话已删除的跳过。
    # plan_resume_on_restart=False（§6 开关）时改为取消恢复的 active 清单
    # ——不无人值守地续跑。
    from .plans import store as _plan_store
    from .plans import watcher as _plan_watcher
    from .session_meta import _find_meta
    from .world_state import plan_resume_on_restart

    _resume = plan_resume_on_restart()
    for _slug, _sid, _plan in _plan_store.all_active_plans():
        _meta, _ = _find_meta(_sid) or ({}, None)
        if not _meta or _plan.get("status") != _plan_store.PLAN_ACTIVE:
            continue
        if _resume:
            _plan_watcher.ensure_watcher(_sid)
        else:
            _plan_store.cancel_plan(_slug, _sid, _plan["plan_id"])
            _log.info(
                "plan_resume_disabled_cancelled session=%s plan=%s",
                _sid, _plan["plan_id"],
            )


async def _task_team_recovery(handles: LifespanHandles) -> None:
    # 原块 7。AgentTeam 恢复（2026-10-14）：存量领队回填 + 孤儿团队会话清理。
    from .api.teams import recover_teams

    await recover_teams()


def _task_i18n_health_check(handles: LifespanHandles) -> None:
    # 原块 8。i18n bundle check (i18n-design.md §10.5): both catalogs
    # loadable + key/placeholder parity. A frozen-app packaging gap (the
    # JSONs missing from the bundle) must surface HERE, not on first use —
    # same lesson as the zlib TOC incident. Log-only: degraded copy beats
    # a startup crash.
    from .i18n import i18n_health_check

    _i18n_problems = i18n_health_check()
    if _i18n_problems:
        _log.error("i18n_bundle invalid: %s", "; ".join(_i18n_problems))


def _task_set_main_loop(handles: LifespanHandles) -> None:
    # 原块 9（无 try → abort）。Record the main loop so sync (threadpool)
    # REST handlers can schedule WS broadcasts via run_coroutine_threadsafe
    # (spawn_bg) instead of failing with "no running event loop".
    shared.set_main_loop(asyncio.get_running_loop())


def _task_anyio_thread_limiter(handles: LifespanHandles) -> None:
    # 原块 10。2026-11-15 内存基线治理：线程池右 sizing。anyio worker 池
    # 默认上限 40（sync 端点 + 静态 FileResponse 走 run_in_threadpool，空闲
    # 不自退）+ asyncio 默认 executor min(32, cpu+4)=12 → 实测 43 线程。
    # 收敛到 12+8，栈虚拟内存减半、调度/诊断噪声下降；sync 端点并发上限
    # 显式化。
    #
    # ⚠️ 2026-11-15 修复：原写法 `anyio.current_default_thread_limiter()` 在
    # anyio 4.x 下**顶层不存在该属性**（实测 4.14.2：顶层 False、
    # anyio.to_thread 下 True），每次启动都抛 AttributeError 被 except 吞掉，
    # 只留一行 "right-sizing failed (continuing)"。后果不止 limiter 没改：
    # **同一个 try 块里后一行的 set_default_executor 也一起没执行**，两项
    # 优化全部落空，且不挡启动所以一直没被发现。故①改用正确路径
    # anyio.to_thread；②两项拆成独立 try（现为独立任务），一项失败不连带
    # 另一项。
    import anyio.to_thread

    anyio.to_thread.current_default_thread_limiter().total_tokens = 12


def _task_asyncio_default_executor(handles: LifespanHandles) -> None:
    # 原块 11（与原块 10 拆分独立，见上）。
    from concurrent.futures import ThreadPoolExecutor

    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=8, thread_name_prefix="ginno-io")
    )


async def _task_requeue_pending_titles(handles: LifespanHandles) -> None:
    # 原块 12。UX-03：标题生成是后台任务，进程重启会丢掉失败的 job——
    # 启动时把「待生成且超过 24h」的会话重新入队（assistant 文本从
    # checkpoint 回填）。放在 set_main_loop（原块 9）之后：生成任务经
    # spawn_bg 调度。
    from .maintenance import requeue_pending_titles

    await requeue_pending_titles()


def _task_apply_system_proxy(handles: LifespanHandles) -> None:
    # 原块 13。Apply the user's system-proxy switch (Settings → 模型 API)
    # before any LLM client exists: verify / sessions / probes all ride
    # httpx, whose clients freeze their proxy map at init. Default honours
    # OS proxies.
    from . import providers as _prov

    _prov.apply_system_proxy(_prov.use_system_proxy())


def _task_ensure_turn_log(handles: LifespanHandles) -> None:
    # 原块 14（无 try → abort）。Attach the trace-file handler up front so
    # pre-turn lifecycle lines (session_create / ws_open / ws_close) land
    # in the log, not just turn lines.
    _ensure_turn_log()


def _task_usage_cleanup(handles: LifespanHandles) -> None:
    # 原块 15。Drop usage logs past the retention window
    # (usage-stats-design.md §4.3). Best-effort and cheap (a directory
    # glob); never blocks startup on failure.
    usage_store.cleanup()


def _task_memory_sweep(handles: LifespanHandles) -> None:
    # 原块 16。Memory pipeline hygiene (docs/dream-mode-design.md §4.5):
    # fold the legacy single-slot draft into the queue, expire drafts
    # nobody reviewed, and trim the run log. A stalled draft used to block
    # every later distillation forever (2026-10-01 → 10-25); the TTL makes
    # that impossible.
    from .memory import expire_stale_drafts, migrate_legacy_draft, trim_runs

    migrate_legacy_draft()
    expire_stale_drafts()
    trim_runs()


def _task_session_files_migration(handles: LifespanHandles) -> None:
    # 原块 17。Best-effort, idempotent move of legacy session files into
    # their per-session dirs. Runs before `yield`, so nothing
    # (uploads/previews/watchers) can race it. Must never block startup on
    # failure.
    from . import migration as _migration

    _migration.migrate_session_files()


def _task_hooks_init(handles: LifespanHandles) -> None:
    # 原块 18（无 try → abort）。
    shared._hooks = HookDispatcher.from_settings()


def _task_mods_classic_hooks(handles: LifespanHandles) -> None:
    # 原块 19。Mods classic hooks bridging (claude-code-mods-design.md §10):
    # register every installed mod's classic-shape hooks.json into the
    # dispatcher (the JS "modules" shape rides the broker instead).
    # Best-effort.（依赖原块 18 建好的 shared._hooks。）
    from .mods.bridge_utils import register_classic_plugin_hooks

    register_classic_plugin_hooks(shared._hooks)


def _task_todo_seed(handles: LifespanHandles) -> None:
    # 原块 20（无 try → abort）。
    todo_store.ensure_seeded()


def _task_connector_seed(handles: LifespanHandles) -> None:
    # 原块 21。Connector registry (connector-module-design.md): seed the
    # built-in connectors so /api/connectors answers from the very first
    # request.
    from .connectors import ensure_builtin_connectors as _seed_connectors

    _seed_connectors()


def _task_browser_connector_setup(handles: LifespanHandles) -> None:
    # 原块 22。Browser connector setup (browser-companion design §7.3):
    # materialize the companion extension into ~/.ginno/browser-extension
    # (the folder the user loads via chrome://extensions), install the
    # native-messaging host manifests, and publish the relay port for the
    # host script. Best-effort.
    from .browser.native_host import (
        install_host,
        materialize_extension,
        write_port_file,
    )

    materialize_extension()
    install_host()
    write_port_file(int(os.environ.get("GINNO_RUNTIME_PORT", "8787")))


def _task_agents_registry_seed(handles: LifespanHandles) -> None:
    # 原块 23（无 try → abort）。
    agents_reg.ensure_todo_tools()
    agents_reg.ensure_research_discipline()
    agents_reg.ensure_goal_tools()
    agents_reg.ensure_web_tools()
    agents_reg.ensure_memory_tools()
    agents_reg.ensure_workflow_dev_tools()
    agents_reg.ensure_workflow_dev()
    agents_reg.ensure_workflow_dev_discipline()


def _task_web_permissions_migration(handles: LifespanHandles) -> None:
    # 原块 24。Upgraded installs never got the web tools in
    # permissions.allow (defaults seed only fresh homes) — migrate so they
    # don't fall through to `ask`.
    from .permission.policy import (
        ensure_browser_permissions,
        ensure_memory_permissions,
        ensure_relay_permissions,
        ensure_web_permissions,
    )

    ensure_web_permissions()
    ensure_memory_permissions()
    ensure_browser_permissions()
    ensure_relay_permissions()


def _task_workflows_seed(handles: LifespanHandles) -> None:
    # 原块 25（无 try → abort）。
    wf_store.ensure_seeded()


def _task_subagent_type_seed(handles: LifespanHandles) -> None:
    # 原块 26。Subagent type registry seed (P3): an empty registry is
    # "no types defined", not a load failure — ship the default set so
    # agent_type works out of the box (same convention as the agents
    # registry seeds).
    from . import subagent_types

    subagent_types.ensure_seeded()


def _task_subagent_reconcile(handles: LifespanHandles) -> None:
    # 原块 27。Reconcile subagent metas left live (running/waiting) by the
    # previous process (subagent-design.md §5.7): their turn/wake/settle
    # tasks all died with it, and a ghost "running" meta would consume a
    # concurrency slot forever. Best-effort; never blocks startup.
    from .subagent_scheduler import reconcile_orphan_subagents

    reconcile_orphan_subagents()


def _task_worker_registry_reconcile(handles: LifespanHandles) -> None:
    # 原块 27b（2026-12-20 注册表状态回收）。Worker 花名册重启扫描：排在
    # subagent / delegation 对账之后——它们的残留兜底翻终态；无终态语义的
    # scheduled / team-member 凭持久化心跳（last_hb > last_finished）判定
    # 「退出时仍在跑」→ 持久化 stale 标记；终态行上的旧标记清掉。只写
    # meta，不开 turn。Best-effort；never blocks startup.
    from .worker_bus import reconcile_worker_registry

    reconcile_worker_registry()


def _task_run_reconciliation(handles: LifespanHandles) -> None:
    # 原块 28。Reconcile workflow runs left "running" by a previous
    # crash/quit: at this point no background task can be alive, so every
    # "running" run is an orphan that would otherwise stay stuck forever.
    # Best-effort; never blocks startup.
    from .api.workflows import _reconcile_orphan_runs

    _reconcile_orphan_runs()


def _task_refresh_session_metas(handles: LifespanHandles) -> None:
    # 原块 29（无 try → abort）。Heal session metas frozen with a
    # provider/model by older builds (or a config edited outside the UI) so
    # topbar + rebuilt graphs use current config.
    from .api.config import _refresh_session_metas

    _refresh_session_metas()


def _task_mcp_registry_init(handles: LifespanHandles) -> None:
    # 原块 30（无 try → abort）。
    shared._mcp = MCPRegistry()
    shared._mcp.load()


def _task_mcp_background_connect(handles: LifespanHandles) -> None:
    # 原块 31（无 try → abort）。Do NOT block port bind on MCP connections.
    # A slow/hung MCP server can take up to its per-server timeout, and the
    # HTTP/WS server (and thus the UI) must come up regardless. Connect in
    # the background; a session created before connections finish simply
    # starts without those tools (the /api/mcp/reload endpoint or a new
    # session picks them up once ready).
    handles.mcp_connect_task = asyncio.create_task(_connect_mcp_background())


def _task_scheduler_start(handles: LifespanHandles) -> None:
    # 原块 32（内层 cleanup try 有独立日志 tag，原样保留）。定时任务调度器
    # （scheduled-tasks-design.md §3.7）：启动对账（孤儿 running 行 →
    # error("interrupted")）+ 单例 30s tick 循环，随 lifespan cancel。
    from . import schedule_store as _sched_store
    from . import scheduler as _scheduler

    try:
        _sched_store.cleanup()
    except Exception:
        _log.exception("schedule cleanup failed (continuing)")
    handles.scheduler_task = _scheduler.start()


def _task_tasks_registry_start(handles: LifespanHandles) -> None:
    # 原块 33。后台任务注册表（background-tasks-design.md §7）：重启对账
    # （running → interrupted / detached 认领）+ 保留策略清理 + reaper 循环。
    from .tasks import get_registry as _get_tasks_registry
    from .tasks import store as _task_store

    _task_store.cleanup_expired(_task_store.read_index())
    _get_tasks_registry().start()
    handles.tasks_registry_started = True


def _task_devswap_watch(handles: LifespanHandles) -> None:
    # 原块 34（无 try → abort）。dev-swap 壳收尾终态 watcher（api/devswap.py）：
    # 重启后的新进程盯 dev-override/state.json 的 pending → verified/
    # rolled_back 跳变，补报 finish 终态（旧进程已被换掉，报不了这一笔）。
    from .api import devswap as _devswap_api

    handles.devswap_watch_task = asyncio.create_task(_devswap_api.watch_swap_finish())


def _task_shell_watch(handles: LifespanHandles) -> None:
    # 原块 35（无 try → abort）。壳 pid 看守（反孤儿化，见
    # _watch_shell_pid docstring）：壳硬死时自退。
    handles.shell_watch_task = asyncio.create_task(_watch_shell_pid())



def _task_worker_watch(handles: LifespanHandles) -> None:
    # 原块 37（2026-12-20 注册表状态回收，无 try → abort）。Worker 花名册
    # 定期检查看守（见 _watch_workers）：任务体只是 create_task；首巡在
    # 一个 poll 间隔之后，不与启动段争 IO。
    handles.worker_watch_task = asyncio.create_task(_watch_workers())


async def _task_delegated_chat_start(handles: LifespanHandles) -> None:
    from .delegated_chat.runtime import start

    await start()


async def _task_delegated_chat_stop(handles: LifespanHandles) -> None:
    from .delegated_chat.runtime import stop

    await stop()


# --------------------------------------------------------------------------- #
# shutdown 任务体（迁自 server.py lifespan 的 finally 段；「原块 S-N」=
# 原平铺顺序，语义零改动）
# --------------------------------------------------------------------------- #

def _task_lastwords_mark_shutdown(handles: LifespanHandles) -> None:
    # 原块 S-1。遗言保护（lastwords.py SIGTERM 诊断 1a）：置位关闭旗——
    # 此后 asyncio loop teardown 取消残余 turn 协程触发的 note_turn_end
    # 不得删掉 write_lastwords(signal) 刚落盘的遗言。
    from . import lastwords as _lastwords

    _lastwords.mark_shutdown()


def _task_cancel_background_tasks(handles: LifespanHandles) -> None:
    # 原块 S-2（无 try → abort，与原 finally 行为一致）。
    # None 防御（settings-integrity）：损坏降级启动会跳过
    # mcp_background_connect / lastwords_recover（句柄保持 None）——
    # 没起来的任务没有要收的东西，与「abort 后不进 shutdown」的旧语义
    # 对齐（那些路径下句柄同样可能是 None）。
    if handles.mcp_connect_task is not None and not handles.mcp_connect_task.done():
        handles.mcp_connect_task.cancel()
    if handles.devswap_watch_task is not None:
        handles.devswap_watch_task.cancel()
    if handles.shell_watch_task is not None:
        handles.shell_watch_task.cancel()
    if handles.worker_watch_task is not None:
        handles.worker_watch_task.cancel()
    if handles.lastwords_recover_task is not None:
        handles.lastwords_recover_task.cancel()


def _task_lastwords_write_signal(handles: LifespanHandles) -> None:
    # 原块 S-3。遗言落盘（docs/lastwords-design.md §1 SIGTERM 兜底）：
    # prepare API 漏调（人肉 kill / 壳直接重启）时这里是最后一道。同步
    # 快速 IO——遍历活跃 turn 读 checkpoint + 落盘，预算 <2s（uvicorn 优雅
    # 关闭窗口 timeout_graceful_shutdown=3s）；复杂逻辑一律放 prepare API。
    from . import lastwords as _lastwords

    _lastwords.write_lastwords(_lastwords.REASON_SIGNAL)


async def _task_scheduler_stop(handles: LifespanHandles) -> None:
    # 原块 S-4（内层 try 有独立日志 tag，原样保留）。取消调度循环 + 在途
    # 执行协程（契约同 Goal driver / _connect_mcp_background）。
    if handles.scheduler_task is not None:
        try:
            from . import scheduler as _scheduler

            await _scheduler.stop()
        except Exception:
            _log.exception("scheduler_shutdown_failed")


async def _task_run_tasks_shutdown(handles: LifespanHandles) -> None:
    # 原块 S-5。Cancel live workflow-run tasks and mark any still-running
    # run interrupted so a clean quit never strands a "running" run. A hard
    # kill -9 skips this; startup reconciliation is the backstop.
    from .api.workflows import _shutdown_run_tasks

    await _shutdown_run_tasks()


async def _task_synth_tasks_shutdown(handles: LifespanHandles) -> None:
    # 原块 S-6。Cancel live synthesis tasks (their cases stay without
    # output.json and render 未完成 after the restart — intentional, no
    # reconciliation).
    from .api.workflows import _shutdown_synth_tasks

    await _shutdown_synth_tasks()


async def _task_tasks_registry_stop(handles: LifespanHandles) -> None:
    # 原块 S-7（内层 try 有独立日志 tag，原样保留）。后台任务收尾（D4）：
    # 子进程随 sidecar 退出——SIGTERM 全体、宽限后 SIGKILL，重启对账负责
    # 把它们标成 interrupted。
    if handles.tasks_registry_started:
        try:
            from .tasks import get_registry as _get_tasks_registry

            await _get_tasks_registry().stop_all()
        except Exception:
            _log.exception("tasks registry shutdown failed")


async def _task_browser_profile_shutdown(handles: LifespanHandles) -> None:
    # 原块 S-8。B-track profile Chrome 随 sidecar 退（2026-11-03 进程泄露
    # 盘点）：此前 shutdown() 只挂在连接器页的「停止」按钮上，sidecar 退出
    # （无论优雅与否）都不收——桌面退出改 SIGTERM-first 后这条路径真正
    # 可达了。单例构造不 spawn；从未启动过时 conn/proc 均为 None，安全
    # no-op。
    from .browser.executor import get_profile_backend as _gpb

    await _gpb().shutdown()
