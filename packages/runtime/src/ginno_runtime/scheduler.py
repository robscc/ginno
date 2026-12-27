"""定时任务调度器（scheduled-tasks-design.md §3.7）。

单例 asyncio 调度循环：30s tick，随 lifespan 启动/取消（与 Goal driver /
``_connect_mcp_background`` 同契约）。职责：

* next_run 计算：四种计划（interval/daily/weekly/once），本地时区、DST 安全
  （本地日历语义：每日 09:30 在 DST 切换日仍是本地 09:30）；``next_run_at``
  持久化回 schedules.json。
* 触发：``now >= next_run_at`` 且延迟 ≤ GRACE(60s) 则触发；超过 GRACE 的每个
  错过计划点记一条 missed 后跳到未来；最近一个错过点若在补跑窗口内
  （catch_up_window_minutes，默认 12h）则真正补跑一次（§10 决议 1，2026-10-24 修订）。
* 双目标分流：prompt → 影子会话 + headless ``_run_stream``（协议抄
  ``_run_goal_turn``）；workflow → ``wf_store.create_run(origin="schedule")`` +
  ``_spawn_run_task(_run_workflow_bg(...))``（即 POST /api/workflow_runs 的
  headless 内联版），5s 步进轮询 run 终态回写执行记录。
* 同任务不重叠：上次仍在跑 → 记 skipped_overlap；任务间允许并行。
* 结果记账（schedule-integrity）：任务级 ``last_run``（任意触发）与
  ``last_scheduled``（仅 schedule/catch_up，manual 不写）分开落盘——成功/
  失败/跳过/错过是执行结果，与 ``enabled`` 开关互不推导；once 任务的生命
  周期结论（按计划完成/错过/失败）只读 ``last_scheduled``，老数据无该字段
  由前端按 ``last_run`` 回退兼容。
* 启动续跑（2026-10-17）：重启后发现窗口内（24h）被打断的孤儿 running 行，
  自动接回进程续跑——prompt 沿同一影子会话补一轮，workflow 从同一 checkpoint
  断点继续；超窗或任务已删/停用才记 error("interrupted")。
* LLM 摘要（§10 决议 6）：执行成功后一次 ≤160 字廉价调用，fire-and-forget
  不阻塞调度；失败回退纯截断；计入 usage（source="schedule"）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from . import models as models_mod
from . import providers as prov_mod
from . import schedule_store as store
from . import server_shared as shared
from . import usage as usage_mod
from . import usage_store
from . import workflows as wf_store
from .i18n import _
from .lang import t
from .schedule_store import MIN_INTERVAL_MIN

_log = logging.getLogger("ginno.schedule")

TICK_S = 30.0
# Nightly memory distillation: checked at most every 10 minutes (the tick runs
# every 30s; re-reading settings.json on every tick would be wasteful).
_DREAM_CHECK_EVERY_S = 600.0
_DREAM_CHECKED_AT = 0.0


# 同任务不重叠：task_id -> run_id（进行中的执行）。进程内真值；跨重启的孤儿
# 由 reconcile_interrupted 对账。
_RUNNING: dict[str, str] = {}
# 进行中的执行协程（run_id -> Task），强引用防 GC + 测试可 await。
_RUN_TASKS: dict[str, asyncio.Task] = {}

# 单例循环任务（lifespan 注册/停机）。
_LOOP_TASK: asyncio.Task | None = None

# 跨进程调度租约（flock）。多个 sidecar 可能同时活着(dev uvicorn、打包应用、
# 游离进程),它们共享 ~/.ginno/存储;若各自 tick,同一计划点会各记一笔
# missed/skipped_overlap(2026-10-06:单任务一天出 3 条 run 记录)。只有
# 持有租约的实例 tick/对账;holder 退出锁由 OS 自动释放,其余实例在
# 下一个 tick 尝试接管。
_LEASE_FD: int | None = None
# standby 起点（lease_status → /api/schedule → UI 防呆横幅的数据源）。
_STANDBY_SINCE: float | None = None


def _mark_standby() -> None:
    global _STANDBY_SINCE
    if _STANDBY_SINCE is None:
        _STANDBY_SINCE = time.time()


def _clear_standby() -> None:
    global _STANDBY_SINCE
    _STANDBY_SINCE = None


def lease_status() -> dict:
    """调度租约状态。standby = 本实例抢不到锁：正常是另一实例在跑；异常是
    残留进程（如 2026-10-20 的 dev sidecar 孤儿）持锁不走 tick——本应用定时
    任务全部静默不执行，UI 据此挂防呆横幅。holder_pid 读锁文件（持锁方
    acquire 时写入的 pid），锁文件为空（老版本持锁）则为 None。"""
    if _LEASE_FD is not None:
        return {"lease": "active", "standby_since": None, "holder_pid": os.getpid()}
    holder: int | None = None
    try:
        from . import paths

        raw = (paths.home() / "scheduler.lock").read_text().strip()
        holder = int(raw) if raw else None
    except (OSError, ValueError):
        pass
    return {"lease": "standby", "standby_since": _STANDBY_SINCE, "holder_pid": holder}


def _try_acquire_lease() -> bool:
    """尝试独占调度租约;已持有或获取成功返回 True。"""
    global _LEASE_FD
    if _LEASE_FD is not None:
        return True
    import fcntl

    from . import paths

    fd = None
    try:
        lock_path = paths.home() / "scheduler.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if fd is not None:
            os.close(fd)
        return False
    _LEASE_FD = fd
    # 把 pid 写进锁文件：standby 方（UI 防呆横幅）与人工排障能直接看到
    # 持锁者是谁。写失败不影响持锁。
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, str(os.getpid()).encode(), 0)
    except OSError:
        pass
    _log.info("scheduler_lease_acquired")
    return True



# --------------------------------------------------------------------------- #
# 拆出的子模块（re-export：本模块对外符号面保持不变）
# --------------------------------------------------------------------------- #
from .scheduler_dream import nightly_dream_run
from .scheduler_events import Listener, ScheduleEvents, schedule_events
from .scheduler_plan import (  # noqa: F401 — re-export
    GRACE_S,
    _advance_next,
    _consume_missed,
    _local_tz,
    _next_interval_point,
    _parse_hhmm,
    _skip_missed,
    _step_point,
    _wall_ts,
    compute_next,
    ensure_next_run,
    next_run_ts,
    planned_points,
    sch_kind,
)
from .scheduler_rows import (  # noqa: F401 — re-export
    _ERROR_KINDS,
    _last_run_meta,
    _record_missed,
    _run_row,
    classify_run_error,
    is_scheduled_trigger,
)
from .scheduler_targets import (  # noqa: F401 — re-export
    POLL_RUN_S,
    SUMMARY_MAX_CHARS,
    _SUMMARY_SYSTEM,
    _last_assistant_text,
    _llm_summary,
    _resume_workflow_target,
    _run_final_output,
    _run_workflow_target,
    _usage_tokens,
    resolve_workflow_target,
    workflow_target_input_errors,
)


# --------------------------------------------------------------------------- #
# 启动对账（§3.7）：孤儿 running 行 → 自动续跑（窗口内）或 error("interrupted")
# --------------------------------------------------------------------------- #
# 自动续跑窗口：执行启动之后 24h 内因重启被打断的 run 值得续跑；更老的视为
# 陈年孤儿（任务上下文可能早已失效），按 interrupted 记账。
RESUME_WINDOW_S = 24 * 3600.0

# 周期对账间隔（P0-3）：运行期兜底，捕捉同进程协程泄漏/漏记账产生的孤儿
# running 行。启动时 start() 已对账一次，这里按小时节流（tick 30s）。
RECONCILE_EVERY_S = 3600.0
_LAST_RECONCILE = 0.0


def _resumable(task: dict | None, row: dict, now: float) -> bool:
    """孤儿 running 行是否值得自动续跑：任务还在且启用、中断够新、且有续跑锚点
    （prompt → session_id；workflow → workflow_run_id）。任一不满足 → interrupted。"""
    if not task or not task.get("enabled"):
        return False
    started = float(row.get("started_at") or 0)
    if started <= 0 or now - started > RESUME_WINDOW_S:
        return False
    # 行里必须记录了执行体，否则无从续跑（如会话还没建就被杀）
    if (row.get("target_type") or "prompt") == "workflow":
        return bool(row.get("workflow_run_id"))
    return bool(row.get("session_id"))


def _record_interrupted_row(row: dict) -> None:
    """落 interrupted 终态行（启动对账与停机取消共用）。"""
    now = time.time()
    row2 = {
        **row, "status": "error", "error": "interrupted", "finished_at": now,
        # User-facing row copy rendered server-side (no request context
        # here — `_()` resolves the settings locale, i18n-design.md §5).
        "summary": _("schedule.run_interrupted"),
    }
    store.record_run(row2)
    schedule_events().emit("run_finished", {"run": row2})


def _spawn_resumes(pairs: list[tuple[dict, dict]]) -> int:
    """把可续跑的孤儿行接回进程：同 run_id 落一行 running（末行胜出，UI 从
    「运行中」原地继续），重占重叠槽，spawn 续跑协程。返回实际 spawn 数。

    无事件循环（同步单测直调对账）时退回 interrupted 记账——静默悬挂比
    记账失败更糟。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        for _task, row in pairs:
            _record_interrupted_row(row)
        return 0
    spawned = 0
    for task, row in pairs:
        tid = task.get("id") or ""
        if not tid:
            _record_interrupted_row(row)
            continue
        # 同进程执行协程仍在途（周期对账复用本函数时会走到这）：非孤儿，
        # 跳过——把活着的 run 记成 interrupted 会伪造终态（P0-3）。
        if tid in _RUNNING or row.get("run_id") in _RUN_TASKS:
            continue
        rid = row["run_id"]
        _RUNNING[tid] = rid
        row2 = {**row, "status": "running", "error": None, "finished_at": None,
                "summary": _("schedule.run_resuming")}
        store.record_run(row2)
        store.patch_task(tid, {
            "last_run": _last_run_meta(rid, "running", row.get("started_at"), None, row.get("trigger") or ""),
        })
        schedule_events().emit("run_started", {"run": row2})
        schedule_events().emit("task_updated", {"task": store.get_task(tid) or task})
        t = loop.create_task(_resume_run(task, row2))
        _RUN_TASKS[rid] = t

        def _done(_t: asyncio.Task, tid: str = tid, rid: str = rid) -> None:
            _RUN_TASKS.pop(rid, None)
            if _RUNNING.get(tid) == rid:
                _RUNNING.pop(tid, None)

        t.add_done_callback(_done)
        spawned += 1
    if spawned:
        _log.info("schedule_run_reconciliation resumed=%d", spawned)
    return spawned


def reconcile_interrupted() -> int:
    """孤儿 running 行（上次崩溃/被杀）→ 窗口内自动续跑，否则 error("interrupted")。

    扫描范围是**全部**日文件的 dedupe 末行（P0-3，2026-11-18 harness：实锤
    sr-da83c7f2 悬置 777h——行落在 32 天前的日文件里，旧实现只扫今天+前 3
    天，窗口外的老孤儿永远扫不到，而 API/UI 读的恰是全量 dedupe，于是 UI
    永久转圈）。日文件 append-only 且量小（RETENTION_DAYS 天 × 每天几 KB），
    全量 glob 一次的启动/周期成本可忽略。
    老窗口教训保留（2026-11-08 CI 00:01 三用例红）：UTC 00:1x 时刻孤儿行
    可能落「前天」文件——全量扫描天然覆盖。
    按去重后的末行判断，天然不碰已有终态的 run。
    返回值仍为改记 interrupted 的行数（续跑数单看日志 resumed=）。"""
    now = time.time()
    healed = 0
    seen: set[str] = set()
    resume_pairs: list[tuple[dict, dict]] = []
    cfg = store.load_config()
    tasks = {t.get("id"): t for t in cfg.get("tasks") or [] if t.get("id")}
    for e in store._all_runs_deduped():
        if e.get("status") != "running":
            continue
        rid = e.get("run_id") or ""
        if rid in seen:
            continue
        seen.add(rid)
        task = tasks.get(e.get("task_id") or "")
        # 同进程执行协程仍在途（周期对账会走到这）：非孤儿，直接跳过——
        # 既不续跑也不记账，更不能进 resume_pairs（那里的「未 spawn」
        # 语义是已记 interrupted）。
        if e.get("task_id") in _RUNNING or rid in _RUN_TASKS:
            continue
        if _resumable(task, e, now):
            resume_pairs.append((task, e))
            continue
        _record_interrupted_row(e)
        healed += 1
    if healed:
        _log.info("schedule_run_reconciliation interrupted=%d", healed)
    if resume_pairs:
        # spawn 失败退回 interrupted 记账的行计入 healed，返回值语义不变
        spawned = _spawn_resumes(resume_pairs)
        healed += len(resume_pairs) - spawned
    return healed


# --------------------------------------------------------------------------- #
# 触发执行
# --------------------------------------------------------------------------- #
def trigger_task(
    task: dict, *, trigger: str = "schedule", scheduled_at: float | None = None
) -> str:
    """触发一次执行（调度到点与「立即执行」共用入口）。同任务进行中 → 记
    skipped_overlap 不排队（§3.7）。返回本次 run_id。"""
    tid = task.get("id") or ""
    now = time.time()
    scheduled_at = float(scheduled_at if scheduled_at is not None else now)
    if tid in _RUNNING:
        row = _run_row(task, store.new_run_id(), trigger, scheduled_at, now)
        row["status"] = "skipped_overlap"
        row["finished_at"] = now
        store.record_run(row)
        # 「跳过」也是按计划生命周期的一个结果（schedule-integrity）：重叠被
        # 跳过的计划点要在任务上留痕，且 manual 触发的跳过不混入。
        if is_scheduled_trigger(trigger):
            store.patch_task(tid, {
                "last_scheduled": _last_run_meta(row["run_id"], "skipped_overlap", scheduled_at, now, trigger),
            })
        schedule_events().emit("run_finished", {"run": row})
        return row["run_id"]

    run_id = store.new_run_id()
    row = _run_row(task, run_id, trigger, scheduled_at, now)
    store.record_run(row)
    _RUNNING[tid] = run_id
    schedule_events().emit("run_started", {"run": row})
    # 任务级 last_run 冗余展示字段 + next_run_at 推进（fire-and-forget 之前落盘）。
    # last_scheduled 只记按计划触发（schedule/catch_up）；manual 成功不冒充
    # 按计划完成（schedule-integrity）。
    patch: dict[str, Any] = {"last_run": _last_run_meta(run_id, "running", now, None, trigger)}
    if is_scheduled_trigger(trigger):
        patch["last_scheduled"] = _last_run_meta(run_id, "running", now, None, trigger)
    store.patch_task(tid, patch)
    if trigger == "schedule":
        _advance_next(task, scheduled_at)
    schedule_events().emit("task_updated", {"task": store.get_task(tid) or task})
    t = asyncio.create_task(_execute_run(task, row))
    _RUN_TASKS[run_id] = t

    def _done(_t: asyncio.Task) -> None:
        _RUN_TASKS.pop(run_id, None)
        # 兜底：任务在首步执行前即被取消时协程体（含 _execute_run 的 finally）
        # 不会运行，重叠槽在此确保释放
        if _RUNNING.get(tid) == run_id:
            _RUNNING.pop(tid, None)

    t.add_done_callback(_done)
    return run_id


async def _finish_run(task: dict, row: dict, final: dict) -> None:
    """终态回写 + 任务 last_run + 事件 + 摘要（正常执行与续跑共用尾）。"""
    run_id = row["run_id"]
    now = time.time()
    ok = bool(final.get("ok"))
    text = str(final.get("text") or "")
    status_text = (
        _("schedule.run_succeeded")
        if ok
        else _("schedule.run_failed", error=final.get("error") or "unknown error")
    )
    err_kind, err_hint = (None, None) if ok else classify_run_error(final.get("error") or "")
    row2 = {
        **row,
        "status": "ok" if ok else "error",
        "error": None if ok else (final.get("error") or "failed"),
        "error_kind": err_kind,
        "error_hint": err_hint,
        "finished_at": now,
        # 摘要永远不缺席：先落纯截断兜底，LLM 摘要成功后以同 run_id 末行替位（§10 决议 6）
        "summary": (text[:SUMMARY_MAX_CHARS] if text else status_text)[:SUMMARY_MAX_CHARS],
        "input_tokens": final.get("input_tokens"),
        "output_tokens": final.get("output_tokens"),
    }
    store.record_run(row2)
    patch: dict[str, Any] = {
        "last_run": _last_run_meta(
            run_id, row2["status"], row["started_at"], now, row.get("trigger") or "",
        ),
    }
    # 结果记账与启用开关分离（schedule-integrity）：按计划生命周期的最近结果
    # 单独落在 last_scheduled——manual 触发只更新 last_run，绝不冒充按计划完成；
    # once 任务「Done / 已错过 / 按计划失败」的判定全部读它，不再从 enabled 推导。
    if is_scheduled_trigger(row.get("trigger") or ""):
        patch["last_scheduled"] = _last_run_meta(
            run_id, row2["status"], row["started_at"], now, row.get("trigger") or "",
        )
    if ok:
        # P0-1: "上次成功" is what the user cares about — last_run flips to a
        # failure and hides the last good day otherwise.
        patch["last_success"] = {"run_id": run_id, "finished": now}
    store.patch_task(task["id"], patch)
    schedule_events().emit("run_finished", {"run": row2})
    schedule_events().emit("task_updated", {"task": store.get_task(task["id"])})

    if ok and text:
        # LLM 摘要：fire-and-forget，不阻塞 next_run_at 推进（§3.7）
        shared.spawn_bg(_llm_summary(task, row2, text))


async def _execute_run(task: dict, row: dict) -> None:
    """单次执行的完整生命周期：分流 → 终态回写 → 摘要（fire-and-forget）。

    重叠槽 ``_RUNNING`` 在 finally 里无条件释放（含取消路径），否则停机取消后
    该任务后续触发会被永久记 skipped_overlap。"""
    run_id = row["run_id"]
    tid = task.get("id") or ""
    try:
        try:
            ttype = (task.get("target") or {}).get("type")
            if ttype == "workflow":
                final = await _run_workflow_target(task, row)
            elif ttype == "team":
                final = await _run_team_target(task, row)
            else:
                final = await _run_prompt_target(task, row)
        except asyncio.CancelledError:
            # 停机取消在途执行：落 interrupted 终态行（与启动对账同语义），
            # 不走摘要。startup reconcile 以「running 存在」为准，不会重复记账。
            _record_interrupted_row(row)
            raise
        except Exception as exc:  # noqa: BLE001 — 执行器崩溃也要落终态行
            _log.exception("schedule_run_failed run=%s task=%s", run_id, task.get("id"))
            final = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "text": ""}

        await _finish_run(task, row, final)
    finally:
        _RUNNING.pop(tid, None)


async def _resume_run(task: dict, row: dict) -> None:
    """续跑已被上次进程中断的执行（启动对账 spawn）。生命周期与 ``_execute_run``
    同构：再次停机取消同样落 interrupted 行，终态/摘要走共用尾。"""
    run_id = row["run_id"]
    tid = task.get("id") or ""
    try:
        try:
            ttype = (task.get("target") or {}).get("type")
            if ttype == "workflow":
                final = await _resume_workflow_target(task, row)
            else:
                final = await _resume_prompt_target(task, row)
        except asyncio.CancelledError:
            _record_interrupted_row(row)
            raise
        except Exception as exc:  # noqa: BLE001
            _log.exception("schedule_resume_failed run=%s task=%s", run_id, task.get("id"))
            final = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "text": ""}
        await _finish_run(task, row, final)
    finally:
        _RUNNING.pop(tid, None)


async def _run_prompt_target(task: dict, row: dict) -> dict:
    """prompt 目标：新建影子会话 + headless 跑一轮 _run_stream（协议抄 _run_goal_turn）。"""
    from .api import sessions as _sessions_api
    from .api import stream as _stream_api
    from .api.sessions import _turn_last_error
    from .model_tags import resolve_model_effort
    from .tools.ask_tools import reset_interactive as _reset_interactive_turn
    from .tools.ask_tools import set_interactive as _set_interactive_turn

    target = task.get("target") or {}
    slug = target.get("project_slug") or "default"
    # 任务级模型覆盖（仅 prompt 目标）：传给 CreateSessionRequest 走既有解析链
    # （provider 被禁用/删除时 _resolve_provider_model 优雅回退默认）；
    # session meta 持久化 provider/model，摘要调用 _llm_summary 自动同模型。
    model = task.get("model") if isinstance(task.get("model"), dict) else None
    req = _sessions_api.CreateSessionRequest(
        project_slug=slug,
        workspace="",  # create_session 以每会话目录为准（忽略该字段）
        agent_id=target.get("agent_id"),
        # 同一定时任务每天都建会话：标题带日期，侧栏才分得清「今天」和
        # 「上周三」的那一次（UX-02；历史存量由 maintenance 迁移补日期）。
        title=f"⏰ {task.get('name') or _('schedule.default_task_title')} · {time.strftime('%m-%d')}",
        type="scheduled",
        provider=(model or {}).get("provider") or None,
        model=(model or {}).get("model") or None,
        # 任务级思考档位覆盖(thinking-effort-design §9 P1):auto/缺省走
        # _resolve_thinking_effort 的 agent 默认链。
        thinking_effort=str(task.get("thinking_effort") or "") or None,
    )
    # 归档角色不再自动执行（P04-05）：启用中的任务本就阻塞归档；这里兜住
    # 「归档后任务才被重新启用」的窗口，记一次失败运行而不是抛 409 进 runner。
    _tgt_agent = str((task.get("target") or {}).get("agent_id") or "")
    if _tgt_agent and _sessions_api.archived_session_agent(None, _tgt_agent):
        return {
            "ok": False,
            "code": "AGENT_ARCHIVED",
            "error": t(f"agent '{_tgt_agent}' is archived", f"角色「{_tgt_agent}」已归档"),
            "text": "",
        }
    if req.thinking_effort is not None:
        provider, model_name, _agent_id = _sessions_api._resolve_provider_model(req)
        cfg = prov_mod.load_providers().get(provider)
        req.thinking_effort = resolve_model_effort(cfg, model_name, req.thinking_effort) or "auto"
    meta = await _sessions_api.create_session(req)
    if meta.get("ok") is False or not meta.get("id"):
        return {
            "ok": False,
            "error": str(meta.get("error") or t("session creation failed", "会话创建失败")),
            "text": "",
        }
    session_id = meta["id"]
    row["session_id"] = session_id
    # 运行中即可回放：把 session_id 回填进 running 行（jsonl 末行胜出），并广播
    # 让前端刷新拿到可点行。
    store.record_run(row)
    schedule_events().emit("run_started", {"run": row})
    # meta 标 schedule_run_id（§4.3）；type 已由 CreateSessionRequest.type 落盘
    from .session_meta import _session_meta_patch

    _session_meta_patch(slug, session_id, {"schedule_run_id": row["run_id"]})

    session = shared._SESSIONS.get(session_id)
    if not session:
        return {"ok": False, "error": t("session not ready yet", "会话未就绪"), "text": ""}
    agent_id = session.get("agent_id")
    turn_id = uuid.uuid4().hex  # headless 一轮 = 一 turn
    text = str(target.get("prompt") or "")
    config = {
        "configurable": {
            "thread_id": session_id,
            "project_slug": slug,
            "agent_id": agent_id,
            "turn_id": turn_id,
            "user_text": text,
            # usage 打标 source="schedule"（§4.4；manual 与摘要调用同 source）
            "usage_source": "schedule",
        }
    }
    _log.info(
        "schedule_run_start run=%s task=%s session=%s type=prompt",
        row["run_id"], task.get("id"), session_id,
    )
    # 早置 running 标志 + headless ask_user 关闭——与 _run_goal_turn 同协议
    shared._RUNNING_TURNS[session_id] = turn_id
    ask_tok = _set_interactive_turn(False)
    try:
        await _stream_api._run_stream(None, session["graph"], config, text, session, agent_id, origin="schedule")
    finally:
        _reset_interactive_turn(ask_tok)
        from .server_shared import _PENDING_RESUME, _RUNNING_TURNS

        if _RUNNING_TURNS.get(session_id) == turn_id and session_id not in _PENDING_RESUME:
            _RUNNING_TURNS.pop(session_id, None)

    err = _turn_last_error(session_id, turn_id)
    if err:
        return {"ok": False, "error": err, "text": ""}
    inp, out = _usage_tokens(session_id=session_id, since=row["started_at"])
    last = await _last_assistant_text(session_id, slug)
    return {"ok": True, "error": None, "text": last, "input_tokens": inp, "output_tokens": out}


async def _run_team_target(task: dict, row: dict) -> dict:
    """team 目标（backlog P2-1）：把消息投给团队成员并等它跑完。

    与 prompt 目标的本质区别：prompt 走**影子会话 headless**，绕过团队路由；
    team 目标走 ``teams.deliver``，因此状态回流 / 回帖 / 并发闸 / 排队全部
    复用团队既有机制（依赖 P1-2 生命周期钩子已补齐）。

    目标成员：``target.instance_id`` 指定；缺省投领队；无领队则投第一个成员。
    等待用 ``teams.wait`` 原语（默认 timeout 由任务配置，缺省 30 分钟）。
    """
    from .teams import deliver as _team_deliver
    from .teams import store as _team_store
    from .teams import wait as _team_wait

    target = task.get("target") or {}
    team_id = str(target.get("team_id") or "")
    text = str(target.get("prompt") or "").strip()
    team = _team_store.get_team(team_id)
    if team is None:
        return {"ok": False, "error": t("Unknown team", "未知团队"), "text": ""}
    members = team.get("members") or []
    if not members:
        return {"ok": False, "error": t("Team has no members", "团队没有成员"), "text": ""}

    iid = str(target.get("instance_id") or "")
    if not iid:
        leader = str(team.get("leader_instance_id") or "")
        iid = leader or next(
            (str(m["instance_id"]) for m in members if m.get("role") == "leader"),
            str(members[0].get("instance_id") or ""),
        )
    member = _team_store.get_member(team_id, iid)
    if member is None:
        return {"ok": False, "error": t("Unknown member instance", "未知成员实例"), "text": ""}

    receipt = await _team_deliver.deliver(team_id, iid, text)
    if not receipt.get("ok") and receipt.get("receipt") == "failed":
        return {
            "ok": False,
            "error": str(receipt.get("error") or receipt.get("reason") or "delivery failed"),
            "text": "",
        }

    # 等成员安定（blocked/unknown/error/done/idle 都算终态）。超时不算失败
    # ——投递已发生（纪律 2：stalled ≠ 未发送），如实记为部分完成。
    timeout_s = int(target.get("timeout_s") or 1800)
    sid = str(member.get("session_id") or "")
    waited = await _team_wait.wait_for_members(
        sid, team_id, ids=[iid], timeout_s=timeout_s,
    )
    partial = '"partial": true' in waited or '"partial":true' in waited
    slug = str(team.get("project_slug") or "default")
    last = await _last_assistant_text(sid, slug)
    inp, out = _usage_tokens(session_id=sid, since=row["started_at"])
    if partial:
        return {
            "ok": True, "error": None,
            "text": last or t("(member still running at timeout)", "（超时时成员仍在运行）"),
            "input_tokens": inp, "output_tokens": out,
        }
    return {"ok": True, "error": None, "text": last, "input_tokens": inp, "output_tokens": out}



# --------------------------------------------------------------------------- #
# 续跑目标（启动对账 spawn）：prompt 沿同一影子会话再跑一轮；workflow 沿同一
# run 的 checkpoint 从断点继续（completed 前缀不重跑）。
# --------------------------------------------------------------------------- #
async def _resume_prompt_target(task: dict, row: dict) -> dict:
    """prompt 目标续跑：``_ensure_session`` 懒重建上次中断的影子会话，再以
    「续跑指令 + 原 prompt」headless 补一轮。会话历史里已有中断前的部分进度，
    续跑指令明确要求接着做而不是重做；若中断发生在首 checkpoint 之前（历史为
    空），指令自带完整原 prompt，等价于重跑。"""
    from .api import stream as _stream_api
    from .api.sessions import _ensure_session, _turn_last_error
    from .tools.ask_tools import reset_interactive as _reset_interactive_turn
    from .tools.ask_tools import set_interactive as _set_interactive_turn

    session_id = row.get("session_id")
    session = _ensure_session(session_id) if session_id else None
    if not session:
        return {"ok": False, "error": "session_missing", "text": ""}
    agent_id = session.get("agent_id")
    slug = session["project_slug"]
    turn_id = uuid.uuid4().hex  # 续跑一轮 = 新 turn
    prompt = str((task.get("target") or {}).get("prompt") or "")
    text = _("schedule.run_resume_prompt", prompt=prompt)
    config = {
        "configurable": {
            "thread_id": session_id,
            "project_slug": slug,
            "agent_id": agent_id,
            "turn_id": turn_id,
            "user_text": text,
            "usage_source": "schedule",
        }
    }
    _log.info(
        "schedule_run_resume run=%s task=%s session=%s type=prompt",
        row["run_id"], task.get("id"), session_id,
    )
    shared._RUNNING_TURNS[session_id] = turn_id
    ask_tok = _set_interactive_turn(False)
    try:
        await _stream_api._run_stream(None, session["graph"], config, text, session, agent_id, origin="schedule")
    finally:
        _reset_interactive_turn(ask_tok)
        from .server_shared import _PENDING_RESUME, _RUNNING_TURNS

        if _RUNNING_TURNS.get(session_id) == turn_id and session_id not in _PENDING_RESUME:
            _RUNNING_TURNS.pop(session_id, None)

    err = _turn_last_error(session_id, turn_id)
    if err:
        return {"ok": False, "error": err, "text": ""}
    inp, out = _usage_tokens(session_id=session_id, since=row["started_at"])
    last = await _last_assistant_text(session_id, slug)
    return {"ok": True, "error": None, "text": last, "input_tokens": inp, "output_tokens": out}


# --------------------------------------------------------------------------- #
# 调度循环
# --------------------------------------------------------------------------- #
async def _maybe_nightly_dream() -> None:
    """Run the nightly memory distillation once per day (design §4.4).

    Built-in rather than a user schedule: driven by the knowledge config, never
    written to schedules.json, and single-flight via the scheduler loop's lease
    (only the tick that holds the lease calls this). Never raises — a broken
    config or memory dir must not stop scheduled tasks.
    """
    global _DREAM_CHECKED_AT
    now = time.time()
    if now - _DREAM_CHECKED_AT < _DREAM_CHECK_EVERY_S:
        return
    _DREAM_CHECKED_AT = now
    await nightly_dream_run(now)


async def _tick() -> None:
    # Built-in nightly memory distillation (docs/dream-mode-design.md §4.4).
    # Deliberately not a user schedule: it never appears in schedules.json and
    # keeps working when scheduled tasks as a whole are switched off.
    await _maybe_nightly_dream()
    # 记忆 P1 自动触发（docs/memory-p1/contract.md §2.3）：归档会话提炼、空闲提炼、
    # 条目保管。与 dream 同为内置动作，内部自带 60s 节流；失败不影响用户任务。
    try:
        from .memory.p1_auto import scheduler_tick

        await scheduler_tick()
    except Exception:  # noqa: BLE001 — 单个内置动作失败不终止 tick
        _log.exception("memory_p1_auto_tick_failed")
    # 日志保留期清理(maintenance.cleanup_old_logs):内部每日自限流,startup
    # 之外长驻进程也按天清一次。放 dream 旁边同为内置动作,不占用户任务表。
    try:
        from .maintenance import maybe_cleanup_logs_daily

        maybe_cleanup_logs_daily()
    except Exception:  # noqa: BLE001 — 清理失败不影响调度
        _log.exception("log_cleanup_tick_failed")
    cfg = store.load_config()
    if not cfg.get("enabled", True):
        return
    now = time.time()
    for task in list(cfg.get("tasks") or []):
        if not task.get("enabled"):
            continue
        tid = task.get("id")
        nxt = task.get("next_run_at")
        if not nxt:
            nxt = ensure_next_run(task)
            if nxt is None:
                continue
        nxt = float(nxt)
        # weekly 落点校验(2026-10-17):旧版本二进制把 next_run_at 写到非计划
        # 星期(实测落在周日,Mon-Fri 任务静默跳过整个周五且无 missed 记账——
        # 落点非法意味着它从来不是一个真实计划点,_skip_missed 链从它出发也
        # 救不回更早的错过)。落点不在集合内 → 视为脏数据,从 now 重算。
        if sch_kind(task) == "weekly":
            targets = store.weekly_py_weekdays(task.get("schedule") or {})
            if datetime.fromtimestamp(nxt).weekday() not in targets:
                _log.warning(
                    "schedule_next_run_invalid_weekday task=%s next=%s targets=%s — recomputing",
                    tid, nxt, sorted(targets),
                )
                nxt = compute_next(task, now)
                if nxt is None:
                    store.patch_task(tid, {"next_run_at": None})
                    continue
                store.patch_task(tid, {"next_run_at": nxt})
        delta = now - nxt
        if delta < 0:
            continue  # 还没到点
        if delta > GRACE_S:
            # 错过链：更早的每个点记 missed；最近一个（窗口内）改为补跑一次
            future, catch = _consume_missed(task, nxt)
            patch: dict[str, Any] = {"next_run_at": future}
            if sch_kind(task) == "once":
                patch["enabled"] = False  # once 错过即完成生命周期
            store.patch_task(tid, patch)
            if catch is not None:
                _log.info(
                    "schedule_catch_up task=%s missed_at=%s delay=%.0fs",
                    tid, int(catch), now - catch,
                )
                trigger_task(task, trigger="catch_up", scheduled_at=catch)
            schedule_events().emit("task_updated", {"task": store.get_task(tid)})
            continue
        # 到点（延迟 ≤ GRACE）：触发；调度器协程内串行触发即可，执行本身并行
        await asyncio.sleep(0)
        trigger_task(task, trigger="schedule", scheduled_at=nxt)


async def scheduler_loop() -> None:
    """单例调度循环。随 lifespan cancel；CancelledError = 正常停机。"""
    _log.info("scheduler_loop_started tick=%ss grace=%ss", TICK_S, GRACE_S)
    have_lease = _try_acquire_lease()
    if not have_lease:
        _mark_standby()
        _log.info(
            "scheduler_lease_held_elsewhere; standby (takes over after holder exits)"
        )
    try:
        while True:
            try:
                if have_lease or _try_acquire_lease():
                    have_lease = True
                    _clear_standby()
                    await _tick()
                    # 周期对账（P0-3）：同进程执行协程泄漏/漏记账的运行期兜底。
                    # reconcile 幂等（终态不碰、活协程跳过），全量扫成本可忽略。
                    global _LAST_RECONCILE
                    now = time.time()
                    if now - _LAST_RECONCILE >= RECONCILE_EVERY_S:
                        _LAST_RECONCILE = now
                        reconcile_interrupted()
                else:
                    _mark_standby()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — 单 tick 崩溃不终止循环
                _log.exception("scheduler_tick_failed")
            await asyncio.sleep(TICK_S)
    except asyncio.CancelledError:
        pass
    finally:
        global _LOOP_TASK
        if _LOOP_TASK is asyncio.current_task():
            _LOOP_TASK = None
        _log.info("scheduler_loop_stopped")


def start() -> asyncio.Task:
    """lifespan 启动入口（幂等）。"""
    global _LOOP_TASK
    if _LOOP_TASK is not None and not _LOOP_TASK.done():
        return _LOOP_TASK
    if _try_acquire_lease():
        try:
            reconcile_interrupted()
        except Exception:  # noqa: BLE001
            _log.exception("schedule_reconciliation_failed")
    _LOOP_TASK = asyncio.get_running_loop().create_task(scheduler_loop())
    return _LOOP_TASK


async def stop() -> None:
    """lifespan 停机入口：cancel 循环 + 等待在途执行协程收尾。"""
    global _LOOP_TASK
    if _LOOP_TASK is not None and not _LOOP_TASK.done():
        _LOOP_TASK.cancel()
        try:
            await asyncio.wait_for(_LOOP_TASK, timeout=3.0)
        except (TimeoutError, asyncio.CancelledError):
            pass
    _LOOP_TASK = None
    # 归还调度租约：fd 关闭 + standby 清零。生产上进程退出 OS 也会回收，
    # 但 lifespan 停机而进程仍活（dev reload、测试同进程复用 app）时必须
    # 显式还——否则锁被本进程的僵尸 fd 永久占住，下一个实例永远 standby
    # （2026-10-20：test_fork_run_endpoint_guards 泄漏租约击穿同进程后续
    # 用例，正是这一缺口的可见症状）。
    global _LEASE_FD
    if _LEASE_FD is not None:
        try:
            os.close(_LEASE_FD)
        except OSError:
            pass
        _LEASE_FD = None
    _clear_standby()
    pending = [t for t in list(_RUN_TASKS.values()) if not t.done()]
    for t in pending:
        t.cancel()
    if pending:
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=3.0)
        except (TimeoutError, asyncio.CancelledError):
            pass
