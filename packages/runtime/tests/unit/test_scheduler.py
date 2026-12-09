"""Unit tests for the scheduler (scheduled-tasks-design.md §3.7).

验收 §14：next_run 四种计划（含 DST 模拟）、missed 对账、双目标触发分流（fake 缝隙）、
间隔下限与孤儿 running 对账。
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ginno_runtime import paths, scheduler
from ginno_runtime import schedule_store as store

pytestmark = pytest.mark.unit

NY = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def _clean_scheduler_state():
    scheduler._RUNNING.clear()
    scheduler._RUN_TASKS.clear()
    store.reset_cache()
    yield
    scheduler._RUNNING.clear()
    scheduler._RUN_TASKS.clear()
    store.reset_cache()


def _task(**kw):
    t = {
        "id": "st-t1",
        "name": "T",
        "target": {"type": "prompt", "prompt": "p", "agent_id": "dev", "project_slug": "default"},
        "schedule": {"kind": "daily", "at": "09:30"},
        "enabled": True,
        "created": time.time(),
        "updated": time.time(),
    }
    t.update(kw)
    return t


def _wall(ts: float, tz=NY) -> tuple:
    d = datetime.fromtimestamp(ts, tz)
    return (d.year, d.month, d.day, d.hour, d.minute)


# ---- next_run：四种计划 ------------------------------------------------------
def test_next_run_daily(isolated_home):
    now = datetime(2026, 10, 2, 8, 0, tzinfo=NY).timestamp()
    nxt = scheduler.next_run_ts({"kind": "daily", "at": "09:30"}, now=now, tz=NY)
    assert _wall(nxt) == (2026, 10, 2, 9, 30)
    # 已过当日时刻 → 明天
    now2 = datetime(2026, 10, 2, 10, 0, tzinfo=NY).timestamp()
    nxt2 = scheduler.next_run_ts({"kind": "daily", "at": "09:30"}, now=now2, tz=NY)
    assert _wall(nxt2) == (2026, 10, 3, 9, 30)


def test_next_run_daily_dst_spring_forward(isolated_home):
    """每日 09:30 在 DST 切换日（2026-03-08，纽约 02:00→03:00）仍是本地 09:30。"""
    now = datetime(2026, 3, 7, 12, 0, tzinfo=NY).timestamp()
    nxt = scheduler.next_run_ts({"kind": "daily", "at": "09:30"}, now=now, tz=NY)
    assert _wall(nxt) == (2026, 3, 8, 9, 30)
    # 前一天语义不变（该日墙钟 23 小时，日历语义而非固定 24h 间隔）
    prev = scheduler.next_run_ts({"kind": "daily", "at": "09:30"},
                                 now=datetime(2026, 3, 6, 12, 0, tzinfo=NY).timestamp(), tz=NY)
    assert _wall(prev) == (2026, 3, 7, 9, 30)


def test_next_run_daily_nonexistent_time_skips_forward(isolated_home):
    """DST 春季前拨日 02:30 不存在 → 顺延到存在的本地时间（03:30）。"""
    now = datetime(2026, 3, 7, 12, 0, tzinfo=NY).timestamp()
    nxt = scheduler.next_run_ts({"kind": "daily", "at": "02:30"}, now=now, tz=NY)
    d = datetime.fromtimestamp(nxt, NY)
    assert (d.year, d.month, d.day) == (2026, 3, 8)
    assert d.hour == 3 and d.minute == 30


def test_next_run_weekly_sunday_is_zero(isolated_home):
    """契约：weekday 0=周日（§4.1）。2026-10-02 是周五。"""
    now = datetime(2026, 10, 2, 8, 0, tzinfo=NY).timestamp()  # Friday
    # 周日（0）18:00 → 2026-10-04
    nxt = scheduler.next_run_ts({"kind": "weekly", "weekday": 0, "at": "18:00"}, now=now, tz=NY)
    assert _wall(nxt) == (2026, 10, 4, 18, 0)
    # 周五（5）18:00 → 当天
    nxt2 = scheduler.next_run_ts({"kind": "weekly", "weekday": 5, "at": "18:00"}, now=now, tz=NY)
    assert _wall(nxt2) == (2026, 10, 2, 18, 0)
    # 周五 18:00 已过 → 下周五
    now2 = datetime(2026, 10, 2, 19, 0, tzinfo=NY).timestamp()
    nxt3 = scheduler.next_run_ts({"kind": "weekly", "weekday": 5, "at": "18:00"}, now=now2, tz=NY)
    assert _wall(nxt3) == (2026, 10, 9, 18, 0)


def test_next_run_weekly_multi_day(isolated_home):
    """weekdays 多选（0=周日）。2026-10-02 是周五：早 8 点选 [周日,周五]
    → 当天 18:00；晚 19 点 → 跳到周日；与旧单值 weekday 语义等价。"""
    now = datetime(2026, 10, 2, 8, 0, tzinfo=NY).timestamp()
    nxt = scheduler.next_run_ts({"kind": "weekly", "weekdays": [0, 5], "at": "18:00"}, now=now, tz=NY)
    assert _wall(nxt) == (2026, 10, 2, 18, 0)
    now2 = datetime(2026, 10, 2, 19, 0, tzinfo=NY).timestamp()
    nxt2 = scheduler.next_run_ts({"kind": "weekly", "weekdays": [0, 5], "at": "18:00"}, now=now2, tz=NY)
    assert _wall(nxt2) == (2026, 10, 4, 18, 0)
    assert nxt2 == scheduler.next_run_ts({"kind": "weekly", "weekday": 0, "at": "18:00"}, now=now2, tz=NY)
    # 工作日组合：周五 19 点选 [周一,周三] → 下周一
    nxt3 = scheduler.next_run_ts({"kind": "weekly", "weekdays": [1, 3], "at": "18:00"}, now=now2, tz=NY)
    assert _wall(nxt3) == (2026, 10, 5, 18, 0)


def test_step_point_weekly_multi(isolated_home):
    """多选 weekly 的 missed 链按所选天步进：周五点 → 下一个所选天（周一）。"""
    wk = _task(schedule={"kind": "weekly", "weekdays": [1, 4], "at": "18:00"})  # 周一、周四
    pt = datetime(2026, 10, 2, 18, 0).astimezone().timestamp()  # 周五
    d1 = datetime.fromtimestamp(scheduler._step_point(wk, time.time(), pt))
    assert (d1.year, d1.month, d1.day, d1.hour, d1.minute) == (2026, 10, 5, 18, 0)
    d2 = datetime.fromtimestamp(scheduler._step_point(wk, time.time(), d1.timestamp()))
    assert (d2.year, d2.month, d2.day, d2.hour, d2.minute) == (2026, 10, 8, 18, 0)


def test_planned_points_weekly_multi(isolated_home):
    """时间条计划点：只在所选天出点，其他天为空。"""
    task = _task(schedule={"kind": "weekly", "weekdays": [0, 5], "at": "18:00"})
    now = datetime(2026, 10, 2, 8, 0).astimezone().timestamp()  # 周五
    pts = scheduler.planned_points(task, "2026-10-02", now=now)
    assert [datetime.fromtimestamp(p).strftime("%Y-%m-%d %H:%M") for p in pts] == ["2026-10-02 18:00"]
    assert scheduler.planned_points(task, "2026-10-03", now=now) == []


def test_next_run_once(isolated_home):
    now = datetime(2026, 10, 2, 8, 0, tzinfo=NY).timestamp()
    nxt = scheduler.next_run_ts({"kind": "once", "at": "2026-10-05T18:00:00"}, now=now, tz=NY)
    assert _wall(nxt) == (2026, 10, 5, 18, 0)
    past = scheduler.next_run_ts({"kind": "once", "at": "2026-10-01T18:00:00"}, now=now, tz=NY)
    assert past is None


def test_interval_grid_anchor(isolated_home):
    sch = {"kind": "interval", "minutes": 5}  # 300s 网格
    now = 1000.0
    # 从上一计划点锚定网格（不做 now 之上的跨步；追赶由 missed 链逐点记账）
    assert scheduler.compute_next(_task(schedule=sch), now, from_point=900.0) == 1200.0
    # 直接计算的下一个点 = now + 间隔
    assert scheduler.compute_next(_task(schedule=sch), now) == now + 300


# ---- missed 对账 ------------------------------------------------------------
def test_step_point_daily_steps_from_point(isolated_home):
    """日历类的 missed 链从上一个计划点步进（而非从 now 重算）：多日停机时
    每个错过的计划点各记一条 missed（§3.7），而不是只记一条。
    compute_next 走系统本地时区（与 _tick 一致），这里用本地墙上时间构造。"""
    task = _task()
    pt = datetime(2026, 10, 1, 9, 30).astimezone().timestamp()
    d = datetime.fromtimestamp(scheduler._step_point(task, time.time(), pt))
    assert (d.year, d.month, d.day, d.hour, d.minute) == (2026, 10, 2, 9, 30)
    # 步进链严格递增，跨周的 weekly 同理（2026-09-25 与 10-02 都是周五）
    wk = _task(schedule={"kind": "weekly", "weekday": 5, "at": "18:00"})
    pt2 = datetime(2026, 9, 25, 18, 0).astimezone().timestamp()
    d1 = datetime.fromtimestamp(scheduler._step_point(wk, time.time(), pt2))
    assert (d1.year, d1.month, d1.day, d1.hour, d1.minute) == (2026, 10, 2, 18, 0)
    d2 = datetime.fromtimestamp(scheduler._step_point(wk, time.time(), d1.timestamp()))
    assert (d2.year, d2.month, d2.day, d2.hour, d2.minute) == (2026, 10, 9, 18, 0)


async def test_tick_records_missed_and_catches_up_the_newest(isolated_home, monkeypatch):
    """2026-10-24 修订（SCHED-01）：错过链里更早的点各记一条 missed，最近的
    一个（补跑窗口内）真正补跑一次；``catch_up_enabled:false`` 恢复旧语义。"""
    fired = []
    monkeypatch.setattr(
        scheduler, "trigger_task", lambda task, **k: fired.append((task["id"], k))
    )
    now = time.time()
    store.save_config({"enabled": True, "keep_awake": False, "tasks": [
        _task(schedule={"kind": "interval", "minutes": 30}, next_run_at=now - 3600),
    ]})
    await scheduler._tick()
    # Rows are filed under the day of their own timestamp — near midnight the
    # oldest missed point lands in yesterday's file, so scan them all.
    day_rows = [
        r
        for p in paths.schedule_runs_dir().glob("runs-*.jsonl")
        for r in store.load_day(p.name[len("runs-"):-len(".jsonl")])
    ]
    missed = [r for r in day_rows if r["status"] == "missed"]
    caught = [r for r in day_rows if r["status"] == "caught_up"]
    # 1 小时前的 30 分钟网格：-60min 记 missed，-30min（窗口内）记 caught_up 并补跑
    assert len(missed) == 1
    assert len(caught) == 1
    assert caught[0]["trigger"] == "schedule"
    assert len(fired) == 1 and fired[0][0] == "st-t1"
    assert fired[0][1]["trigger"] == "catch_up"
    task = store.get_task("st-t1")
    assert abs(task["next_run_at"] - now) < 2


async def test_tick_catch_up_can_be_disabled(isolated_home, monkeypatch):
    fired = []
    monkeypatch.setattr(scheduler, "trigger_task", lambda task, **k: fired.append(task["id"]))
    now = time.time()
    store.save_config({"enabled": True, "keep_awake": False, "catch_up_enabled": False,
                       "tasks": [
        _task(schedule={"kind": "interval", "minutes": 30}, next_run_at=now - 3600),
    ]})
    await scheduler._tick()
    day_rows = [
        r
        for p in paths.schedule_runs_dir().glob("runs-*.jsonl")
        for r in store.load_day(p.name[len("runs-"):-len(".jsonl")])
    ]
    assert len([r for r in day_rows if r["status"] == "missed"]) == 2
    assert fired == []


async def test_tick_triggers_within_grace(isolated_home, monkeypatch):
    fired = []
    monkeypatch.setattr(scheduler, "trigger_task", lambda task, **k: fired.append((task["id"], k)))
    now = time.time()
    store.save_config({"enabled": True, "keep_awake": False, "tasks": [
        _task(next_run_at=now - 10),  # 延迟 10s ≤ GRACE
    ]})
    await scheduler._tick()
    assert len(fired) == 1 and fired[0][0] == "st-t1"
    assert fired[0][1]["trigger"] == "schedule"
    assert abs(fired[0][1]["scheduled_at"] - (now - 10)) < 1


async def test_tick_disabled_and_global_off(isolated_home, monkeypatch):
    fired = []
    monkeypatch.setattr(scheduler, "trigger_task", lambda task, **k: fired.append(task["id"]))
    now = time.time()
    store.save_config({"enabled": False, "keep_awake": False, "tasks": [
        _task(next_run_at=now - 10),
    ]})
    await scheduler._tick()
    assert fired == []
    store.save_config({"enabled": True, "keep_awake": False, "tasks": [
        _task(next_run_at=now - 10, enabled=False),
    ]})
    await scheduler._tick()
    assert fired == []


async def test_missed_once_task_disables(isolated_home, monkeypatch):
    monkeypatch.setattr(scheduler, "trigger_task", lambda task, **k: None)
    now = time.time()
    yesterday = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 86400))
    store.save_config({"enabled": True, "keep_awake": False, "tasks": [
        _task(schedule={"kind": "once", "at": yesterday}, next_run_at=now - 86400),
    ]})
    await scheduler._tick()
    task = store.get_task("st-t1")
    assert task["enabled"] is False
    assert not task["next_run_at"]


# ---- 启动对账：孤儿 running → error("interrupted") ----------------------------
def test_reconcile_interrupted(isolated_home):
    store.record_run({"run_id": "sr-a", "task_id": "st-1", "task_name": "T",
                      "status": "running", "scheduled_at": time.time(), "started_at": time.time()})
    store.record_run({"run_id": "sr-b", "task_id": "st-1", "task_name": "T",
                      "status": "ok", "scheduled_at": time.time(), "started_at": time.time(),
                      "finished_at": time.time()})
    healed = scheduler.reconcile_interrupted()
    assert healed == 1
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(store._today()))}
    assert rows["sr-a"]["status"] == "error"
    assert rows["sr-a"]["error"] == "interrupted"
    assert rows["sr-b"]["status"] == "ok"  # 终态行不动


def test_reconcile_interrupted_yesterday_file(isolated_home):
    """跨午夜存活（昨天启动、之后被杀）的孤儿 running 行也要对账（§3.7）。"""
    ts = time.time() - 86400
    store.record_run({"run_id": "sr-old", "task_id": "st-1", "task_name": "T",
                      "status": "running", "scheduled_at": ts, "started_at": ts})
    assert scheduler.reconcile_interrupted() == 1
    day = time.strftime("%Y-%m-%d", time.localtime(ts))
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(day))}
    assert rows["sr-old"]["status"] == "error"
    assert rows["sr-old"]["error"] == "interrupted"


# ---- 执行取消：重叠槽释放 + interrupted 终态 -----------------------------------
async def test_cancelled_run_releases_slot_and_records_interrupted(isolated_home, monkeypatch):
    """停机取消在途执行：_RUNNING 槽必须释放（否则后续触发永远 skipped_overlap），
    并落 error("interrupted") 终态行（与启动对账同语义）。"""
    from ginno_runtime import schedule_store as store

    async def hang(task, row):
        await asyncio.sleep(3600)

    monkeypatch.setattr(scheduler, "_run_prompt_target", hang)
    task = _task()
    rid = scheduler.trigger_task(task, trigger="manual")
    t = scheduler._RUN_TASKS[rid]
    assert scheduler._RUNNING.get(task["id"]) == rid
    await asyncio.sleep(0.01)  # 让执行协程跑到挂起点（真实停机场景：在途执行）
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert scheduler._RUNNING.get(task["id"]) is None
    rows = store.dedupe_runs(store.load_day(store._today()))
    assert rows[0]["run_id"] == rid
    assert rows[0]["status"] == "error" and rows[0]["error"] == "interrupted"


# ---- 同任务不重叠 ------------------------------------------------------------
async def test_overlap_records_skipped(isolated_home, monkeypatch):
    executed = []

    async def fake_execute(task, row):
        executed.append(row["run_id"])

    monkeypatch.setattr(scheduler, "_execute_run", fake_execute)
    task = _task()
    scheduler._RUNNING[task["id"]] = "sr-live"
    rid = scheduler.trigger_task(task, trigger="manual")
    rows = store.dedupe_runs(store.load_day(store._today()))
    assert rows[0]["status"] == "skipped_overlap"
    assert rows[0]["run_id"] == rid
    assert executed == []  # 没有新执行


# ---- 双目标分流（fake 缝隙）---------------------------------------------------
async def test_prompt_target_dispatch(isolated_home, monkeypatch):
    """prompt 目标：走影子会话 + headless _run_stream，usage_source=schedule。"""
    from ginno_runtime import server_shared as shared
    from ginno_runtime.session_meta import _session_meta_list

    captured = {}
    sid = "shadow123"

    async def fake_create_session(req):
        assert req.type == "scheduled"
        shared._SESSIONS[sid] = {
            "session_id": sid, "project_slug": req.project_slug,
            "graph": object(), "agent_id": "dev",
        }
        from ginno_runtime.session_meta import _session_meta_upsert

        _session_meta_upsert(req.project_slug, {"id": sid, "type": req.type, "title": req.title})
        return {"id": sid, "ok": True, "type": req.type}

    async def fake_run_stream(ws, graph, config, text, session, agent_id, origin="interactive"):
        captured["config"] = config
        captured["text"] = text
        captured["origin"] = origin

    monkeypatch.setattr("ginno_runtime.api.sessions.create_session", fake_create_session)
    monkeypatch.setattr("ginno_runtime.api.stream._run_stream", fake_run_stream)
    monkeypatch.setattr("ginno_runtime.api.sessions._turn_last_error", lambda s, t: None)

    async def fake_last_text(session_id, slug):
        return "巡检完成：无新增错误。"

    monkeypatch.setattr(scheduler, "_last_assistant_text", fake_last_text)

    task = _task()
    rid = scheduler.trigger_task(task, trigger="manual")
    await scheduler._RUN_TASKS[rid]

    # 影子会话 meta：type=scheduled + schedule_run_id（§4.3）
    metas = _session_meta_list("default")
    meta = next(m for m in metas if m["id"] == sid)
    assert meta["type"] == "scheduled"
    assert meta["schedule_run_id"] == rid
    # headless 协议：usage_source=schedule、user_text=任务提示词、origin 标记
    # （前端据此跳过 schedule turn 的 reply 通知——防双弹，见 origin 机制）
    assert captured["origin"] == "schedule"
    assert captured["config"]["configurable"]["usage_source"] == "schedule"
    assert captured["text"] == "p"
    # 执行记录：running → ok 两行，末行胜出带 summary
    rows = store.dedupe_runs(store.load_day(store._today()))
    assert len(rows) == 1 and rows[0]["status"] == "ok"
    assert rows[0]["run_id"] == rid
    assert rows[0]["session_id"] == sid
    assert rows[0]["summary"] and "巡检" in rows[0]["summary"]
    assert scheduler._RUNNING.get(task["id"]) is None  # 释放重叠槽


async def test_prompt_target_model_passthrough(isolated_home, monkeypatch):
    """任务级模型覆盖：CreateSessionRequest 带上 provider/model（走既有解析链，
    provider 被禁用时 _resolve_provider_model 兜底）；未配置则不传。"""
    from ginno_runtime import server_shared as shared

    captured = {}
    sid = "shadow789"

    async def fake_create_session(req):
        captured["req"] = req
        shared._SESSIONS[sid] = {
            "session_id": sid, "project_slug": req.project_slug,
            "graph": object(), "agent_id": "dev",
        }
        from ginno_runtime.session_meta import _session_meta_upsert

        _session_meta_upsert(req.project_slug, {"id": sid, "type": req.type, "title": req.title})
        return {"id": sid, "ok": True, "type": req.type}

    async def fake_run_stream(ws, graph, config, text, session, agent_id, origin="interactive"):
        pass

    async def fake_last_text(session_id, slug):
        return ""  # 空 text → 不触发 LLM 摘要后台任务

    monkeypatch.setattr("ginno_runtime.api.sessions.create_session", fake_create_session)
    monkeypatch.setattr("ginno_runtime.api.stream._run_stream", fake_run_stream)
    monkeypatch.setattr("ginno_runtime.api.sessions._turn_last_error", lambda s, t: None)
    monkeypatch.setattr(scheduler, "_last_assistant_text", fake_last_text)

    rid = scheduler.trigger_task(_task(model={"provider": "prov-a", "model": "big-model"}), trigger="manual")
    await scheduler._RUN_TASKS[rid]
    assert captured["req"].provider == "prov-a"
    assert captured["req"].model == "big-model"

    captured.clear()
    rid2 = scheduler.trigger_task(_task(), trigger="manual")
    await scheduler._RUN_TASKS[rid2]
    assert captured["req"].provider is None and captured["req"].model is None


async def test_prompt_running_row_has_session_id(isolated_home, monkeypatch):
    """运行中即可回放：影子会话创建后 session_id 立即回填 running 行（末行胜出）。"""
    from ginno_runtime import server_shared as shared
    from ginno_runtime.session_meta import _session_meta_upsert

    sid = "shadow456"
    seen = {}

    async def fake_create_session(req):
        shared._SESSIONS[sid] = {
            "session_id": sid, "project_slug": req.project_slug,
            "graph": object(), "agent_id": "dev",
        }
        _session_meta_upsert(req.project_slug, {"id": sid, "type": req.type, "title": req.title})
        return {"id": sid, "ok": True, "type": req.type}

    async def fake_run_stream(ws, graph, config, text, session, agent_id, origin="interactive"):
        # 执行仍在跑：此刻落盘的末行应已带 session_id 且 status=running
        rows = store.dedupe_runs(store.load_day(store._today()))
        seen["row"] = next(r for r in rows if r.get("session_id") == sid)

    monkeypatch.setattr("ginno_runtime.api.sessions.create_session", fake_create_session)
    monkeypatch.setattr("ginno_runtime.api.stream._run_stream", fake_run_stream)
    monkeypatch.setattr("ginno_runtime.api.sessions._turn_last_error", lambda s, t: None)

    async def fake_last_text(session_id, slug):
        return "done"

    monkeypatch.setattr(scheduler, "_last_assistant_text", fake_last_text)
    rid = scheduler.trigger_task(_task(), trigger="manual")
    await scheduler._RUN_TASKS[rid]
    assert seen["row"]["status"] == "running"
    assert seen["row"]["session_id"] == sid


async def test_workflow_missing_records_error(isolated_home):
    task = _task(target={"type": "workflow", "workflow_id": "gone-wf"})
    rid = scheduler.trigger_task(task, trigger="manual")
    await scheduler._RUN_TASKS[rid]
    rows = store.dedupe_runs(store.load_day(store._today()))
    assert rows[0]["status"] == "error"
    assert rows[0]["error"] == "workflow_missing"


@pytest.mark.parametrize(
    "target_fields,error",
    [({}, "missing_input: repo"),
     ({"workflow_version": 1, "context_override": {"repo": 1}}, "invalid_input: repo: expected string")],
    ids=["legacy-missing-input", "fixed-invalid-input"],
)
async def test_workflow_input_error_creates_no_workflow_run(isolated_home, target_fields, error):
    from ginno_runtime.workflows import store as wf_store

    wf = wf_store.create_def({
        "name": "NeedsInput",
        "dsl": {
            "entry": "s1",
            "context": {
                "schema": {
                    "type": "object",
                    "properties": {"repo": {"type": "string"}},
                    "required": ["repo"],
                },
                "initial": {"repo": ""},
            },
            "nodes": [{"id": "s1", "type": "step", "agent": "dev", "goal": "g"}],
            "edges": [],
        },
    })
    task = _task(target={"type": "workflow", "workflow_id": wf["id"], **target_fields})
    rid = scheduler.trigger_task(task, trigger="manual")
    await scheduler._RUN_TASKS[rid]
    rows = store.dedupe_runs(store.load_day(store._today()))
    assert rows[0]["status"] == "error"
    assert rows[0]["error"].startswith(error)
    assert not rows[0].get("workflow_run_id")
    assert wf_store.list_runs(workflow_id=wf["id"]) == []


# ---- 触发后 next_run_at 必须越过已触发点（三个 run 根因回归钉）----------------
async def test_trigger_advances_past_fired_point(isolated_home, monkeypatch):
    """2026-10-07/08/09「同一计划点出 3 条 run」的根因：_advance_next 曾把
    next_run_at 原样写回刚触发的点（GRACE 内 _skip_missed 不跳它），随后
    tick 再触发 → skipped_overlap / 重复真跑，GRACE 过后还补一条幽灵 missed。
    修后：触发即推进到严格未来；后续 tick（含 GRACE 内外）零产出。"""

    async def fake_execute(task, row):
        await asyncio.sleep(3600)  # 模拟长跑（> GRACE），停在 running

    monkeypatch.setattr(scheduler, "_execute_run", fake_execute)
    now = time.time()
    store.save_config({"enabled": True, "keep_awake": False, "tasks": [
        _task(next_run_at=now - 2),  # 刚到点（延迟 2s ≤ GRACE）
    ]})
    await scheduler._tick()
    rid = next(iter(scheduler._RUNNING.values()))
    assert rid  # 触发了

    # next_run_at 必须严格越过刚触发的点（now-2），且是锚点对齐的下一个
    # 日历点。不能断言 "> now+3600"：daily 锚 09:30 在 08:30–09:30 之间跑
    # 本测试时，正确的下一锚点（今天 09:30）距 now 不足 1h —— 时段依赖
    # 的假失败（2026-10-31 09:07 实挂复核，实现行为正确）。
    t = store.get_task("st-t1")
    assert t["next_run_at"] is not None
    assert t["next_run_at"] > now
    expected_next = scheduler.compute_next(t, now - 2 + 1e-6)
    assert t["next_run_at"] == expected_next

    # 后续 tick（模拟 +30s 的 skipped_overlap 时点与 +61s/+120s 的 missed
    # 时点）：不再触发、不再记账。fake clock 只替换 scheduler 模块内的
    # time 引用，不动全局。
    from types import SimpleNamespace

    real_time = scheduler.time
    for delta in (30, 61, 120):
        monkeypatch.setattr(
            scheduler, "time", SimpleNamespace(time=lambda d=delta: now - 2 + d)
        )
        await scheduler._tick()
    monkeypatch.setattr(scheduler, "time", real_time)
    for t in list(scheduler._RUN_TASKS.values()):
        t.cancel()
    rows = store.dedupe_runs(store.load_day(store._today()))
    assert len(rows) == 1
    assert rows[0]["run_id"] == rid and rows[0]["status"] == "running"
    # 任务也不会被 once 语义误停用
    assert store.get_task("st-t1")["enabled"] is True


async def test_tick_recomputes_invalid_weekly_next_run(isolated_home, monkeypatch):
    """weekly next_run_at 落在非计划星期(脏数据,2026-10-17 实测:旧二进制把
    Mon-Fri 任务的 next_run_at 写到周日,周五整点被静默跳过且无 missed 记账)
    → tick 丢弃该落点、从 now 重算,不触发也不记 missed。"""
    fired = []
    monkeypatch.setattr(scheduler, "trigger_task", lambda task, **k: fired.append(task["id"]))
    now = time.time()
    # 找一个“now 之后最近的周日 06:00”——周日不在 Mon-Fri 集合内。
    # 先构造今天的 06:00 再按天步进找周日：固定 +86400s 步长永远落在同一
    # wall-clock hour，若从 now 直接起步且 now 在 0:00-6:59，hour<7 永真，
    # 循环会一路加到 year 10000 溢出（2026-10-29 凌晨实测）。
    d = datetime.fromtimestamp(now).replace(hour=6, minute=0, second=0, microsecond=0)
    sunday = d.timestamp()
    while datetime.fromtimestamp(sunday).weekday() != 6 or sunday <= now:
        sunday += 86400
    store.save_config({"enabled": True, "keep_awake": False, "tasks": [
        _task(schedule={"kind": "weekly", "weekdays": [1, 2, 3, 4, 5], "at": "06:00"},
              next_run_at=sunday),
    ]})
    await scheduler._tick()
    assert fired == []
    day_rows = store.load_day(time.strftime("%Y-%m-%d", time.localtime(now)))
    assert [r for r in day_rows if r["status"] == "missed"] == []
    task = store.get_task("st-t1")
    nxt = task["next_run_at"]
    assert nxt > now
    assert datetime.fromtimestamp(nxt).weekday() in {0, 1, 2, 3, 4}  # 落回 Mon-Fri


# ---- 启动对账自动续跑（2026-10-17）--------------------------------------------
def _save_task(**kw):
    t = _task(**kw)
    store.upsert_task(t)
    return t


async def test_reconcile_resumes_recent_prompt_run(isolated_home, monkeypatch):
    """窗口内的孤儿 running 行（有 session_id、任务仍启用）→ 同 run_id 落回
    running、重占重叠槽、spawn 续跑协程，终态/last_run 正常回写。"""
    _save_task()
    row = {"run_id": "sr-r", "task_id": "st-t1", "task_name": "T", "target_type": "prompt",
           "status": "running", "scheduled_at": time.time(), "started_at": time.time(),
           "finished_at": None, "session_id": "sess-1", "summary": None, "error": None}
    store.record_run(row)
    calls = []

    async def fake_resume(task, r):
        calls.append((task["id"], r["run_id"], r["session_id"]))
        return {"ok": True, "error": None, "text": "resumed!", "input_tokens": 1, "output_tokens": 2}

    monkeypatch.setattr(scheduler, "_resume_prompt_target", fake_resume)
    healed = scheduler.reconcile_interrupted()
    assert healed == 0
    assert scheduler._RUNNING.get("st-t1") == "sr-r"
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(store._today()))}
    assert rows["sr-r"]["status"] == "running"  # 续跑行（末行胜出）
    assert calls == []
    await scheduler._RUN_TASKS["sr-r"]  # 续跑协程收尾
    assert calls == [("st-t1", "sr-r", "sess-1")]
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(store._today()))}
    assert rows["sr-r"]["status"] == "ok"
    assert rows["sr-r"]["summary"] == "resumed!"
    task = store.get_task("st-t1")
    assert task["last_run"]["status"] == "ok"
    assert scheduler._RUNNING.get("st-t1") is None  # 槽已释放


async def test_reconcile_resume_workflow_target(isolated_home, monkeypatch):
    """workflow 目标续跑分流：走 _resume_workflow_target（以行内 workflow_run_id 为锚）。"""
    _save_task(target={"type": "workflow", "workflow_id": "wf-1"})
    row = {"run_id": "sr-w", "task_id": "st-t1", "task_name": "T", "target_type": "workflow",
           "status": "running", "scheduled_at": time.time(), "started_at": time.time(),
           "finished_at": None, "workflow_id": "wf-1", "workflow_run_id": "wfr-1",
           "summary": None, "error": None}
    store.record_run(row)
    calls = []

    async def fake_resume(task, r):
        calls.append(r["workflow_run_id"])
        return {"ok": True, "error": None, "text": "wf resumed", "input_tokens": 0, "output_tokens": 0}

    monkeypatch.setattr(scheduler, "_resume_workflow_target", fake_resume)
    scheduler.reconcile_interrupted()
    await scheduler._RUN_TASKS["sr-w"]
    assert calls == ["wfr-1"]
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(store._today()))}
    assert rows["sr-w"]["status"] == "ok"


def test_reconcile_stale_run_marks_interrupted(isolated_home):
    """超窗（>24h）孤儿行不续跑，照旧记 interrupted。"""
    _save_task()
    ts = time.time() - scheduler.RESUME_WINDOW_S - 60
    store.record_run({"run_id": "sr-old", "task_id": "st-t1", "task_name": "T",
                      "target_type": "prompt", "status": "running", "scheduled_at": ts,
                      "started_at": ts, "finished_at": None, "session_id": "sess-1",
                      "summary": None, "error": None})
    assert scheduler.reconcile_interrupted() == 1
    day = time.strftime("%Y-%m-%d", time.localtime(ts))
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(day))}
    assert rows["sr-old"]["status"] == "error"
    assert rows["sr-old"]["error"] == "interrupted"
    assert scheduler._RUNNING.get("st-t1") is None


def test_reconcile_utc_midnight_window(monkeypatch, isolated_home):
    """冻结 UTC 00:01 复现 CI 翻车时刻（2026-11-08 CI runtime-tests 三用例红）。

    旧实现只扫今天+昨天两个日文件：UTC 午夜刚过的 61 秒窗口内
    ``now - RESUME_WINDOW_S - 60`` 落「前天」文件 → 扫不到 →
    ``reconcile_interrupted() == 0``。修复后按 RESUME_WINDOW_S 动态展开
    扫描天数，任何时区任何时刻不再依赖运气。进程 TZ 切 UTC 决定
    ``_date_str/localtime`` 的文件归属（CI runner 同款语义）。"""
    _save_task()
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    fake_now = datetime(2026, 11, 8, 0, 1, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    monkeypatch.setattr(time, "time", lambda: fake_now)
    ts = fake_now - scheduler.RESUME_WINDOW_S - 60
    store.record_run({"run_id": "sr-utc-mid", "task_id": "st-t1", "task_name": "T",
                      "target_type": "prompt", "status": "running", "scheduled_at": ts,
                      "started_at": ts, "finished_at": None, "session_id": "sess-1",
                      "summary": None, "error": None})
    assert scheduler.reconcile_interrupted() == 1
    day = store._date_str(ts)
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(day))}
    assert rows["sr-utc-mid"]["status"] == "error"
    assert rows["sr-utc-mid"]["error"] == "interrupted"


def test_reconcile_old_orphan_across_midnight_window(isolated_home):
    """跨午夜窗口回归（2026-11-08 CI 00:01 UTC 三用例红的根因）。

    reconcile 旧实现只扫今天+昨天两个日文件；UTC 00:0x 时刻
    ``now - RESUME_WINDOW_S - 60`` 落在「前天」文件里 → 扫不到 →
    0 == 1 断言挂。修复后按 RESUME_WINDOW_S 动态展开扫描天数，
    48h 前的老孤儿（任何时区任何时刻）也收编记 interrupted。"""
    _save_task()
    for rid, delta in (("sr-d1-old", 48 * 3600), ("sr-d2-edge", scheduler.RESUME_WINDOW_S + 60)):
        ts = time.time() - delta
        store.record_run({"run_id": rid, "task_id": "st-t1", "task_name": "T",
                          "target_type": "prompt", "status": "running", "scheduled_at": ts,
                          "started_at": ts, "finished_at": None, "session_id": "sess-1",
                          "summary": None, "error": None})
    assert scheduler.reconcile_interrupted() == 2
    for rid, delta in (("sr-d1-old", 48 * 3600), ("sr-d2-edge", scheduler.RESUME_WINDOW_S + 60)):
        day = time.strftime("%Y-%m-%d", time.localtime(time.time() - delta))
        rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(day))}
        assert rows[rid]["status"] == "error", (rid, rows[rid])
        assert rows[rid]["error"] == "interrupted"


def test_reconcile_task_deleted_or_disabled_marks_interrupted(isolated_home):
    """任务已删除 / 已停用 → 不续跑，记 interrupted。"""
    _save_task(enabled=False)
    ts = time.time()
    store.record_run({"run_id": "sr-d1", "task_id": "st-t1", "task_name": "T",
                      "target_type": "prompt", "status": "running", "scheduled_at": ts,
                      "started_at": ts, "finished_at": None, "session_id": "sess-1",
                      "summary": None, "error": None})
    # 任务已删除：行指向不存在的 st-gone
    store.record_run({"run_id": "sr-d2", "task_id": "st-gone", "task_name": "G",
                      "target_type": "prompt", "status": "running", "scheduled_at": ts,
                      "started_at": ts, "finished_at": None, "session_id": "sess-2",
                      "summary": None, "error": None})
    assert scheduler.reconcile_interrupted() == 2
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(store._today()))}
    for rid in ("sr-d1", "sr-d2"):
        assert rows[rid]["status"] == "error" and rows[rid]["error"] == "interrupted"


def test_reconcile_no_anchor_marks_interrupted(isolated_home):
    """无续跑锚点（会话还没建就被杀，session_id 为空）→ interrupted。"""
    _save_task()
    ts = time.time()
    store.record_run({"run_id": "sr-na", "task_id": "st-t1", "task_name": "T",
                      "target_type": "prompt", "status": "running", "scheduled_at": ts,
                      "started_at": ts, "finished_at": None, "session_id": None,
                      "summary": None, "error": None})
    assert scheduler.reconcile_interrupted() == 1


def test_reconcile_resume_without_loop_falls_back_to_interrupted(isolated_home):
    """无事件循环（同步直调）时不静默悬挂：可续跑行退回 interrupted 记账。"""
    _save_task()
    ts = time.time()
    store.record_run({"run_id": "sr-nl", "task_id": "st-t1", "task_name": "T",
                      "target_type": "prompt", "status": "running", "scheduled_at": ts,
                      "started_at": ts, "finished_at": None, "session_id": "sess-1",
                      "summary": None, "error": None})
    assert scheduler.reconcile_interrupted() == 1
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(store._today()))}
    assert rows["sr-nl"]["status"] == "error"


async def test_resume_cancelled_records_interrupted(isolated_home, monkeypatch):
    """续跑被停机取消（再次打断）：落 interrupted 行并释放重叠槽。"""
    _save_task()
    ts = time.time()
    row = {"run_id": "sr-c", "task_id": "st-t1", "task_name": "T", "target_type": "prompt",
           "status": "running", "scheduled_at": ts, "started_at": ts,
           "finished_at": None, "session_id": "sess-1", "summary": None, "error": None}
    store.record_run(row)

    async def hang(task, r):
        await asyncio.sleep(3600)

    monkeypatch.setattr(scheduler, "_resume_prompt_target", hang)
    scheduler.reconcile_interrupted()
    t = scheduler._RUN_TASKS["sr-c"]
    await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert scheduler._RUNNING.get("st-t1") is None
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(store._today()))}
    assert rows["sr-c"]["status"] == "error" and rows["sr-c"]["error"] == "interrupted"


# ---- 调度租约（scheduler-standby 防呆，2026-10-20 排障产出）-------------------
def _release_lease() -> None:
    """归还全局租约状态——用例自行清理，避免 flock 泄漏影响后续用例。"""
    import os

    if scheduler._LEASE_FD is not None:
        os.close(scheduler._LEASE_FD)
        scheduler._LEASE_FD = None
    scheduler._clear_standby()


def test_lease_acquire_writes_pid_and_status_active(isolated_home):
    import os

    from ginno_runtime import paths

    try:
        assert scheduler._try_acquire_lease() is True
        # 锁文件写 pid：standby 方与人工排障据此看到持锁者。
        assert (paths.home() / "scheduler.lock").read_text().strip() == str(os.getpid())
        st = scheduler.lease_status()
        assert st == {"lease": "active", "standby_since": None, "holder_pid": os.getpid()}
    finally:
        _release_lease()


def test_lease_standby_reports_holder_pid(isolated_home):
    import os

    try:
        assert scheduler._try_acquire_lease() is True
        held_fd = scheduler._LEASE_FD
        # fd 仍持 flock 但全局句柄抹掉 = 模拟「锁被别的进程持有」。
        scheduler._LEASE_FD = None
        assert scheduler._try_acquire_lease() is False
        scheduler._mark_standby()
        st = scheduler.lease_status()
        assert st["lease"] == "standby"
        assert st["holder_pid"] == os.getpid()  # 读自锁文件
        assert st["standby_since"] is not None
        # 幂等：重复 mark 不推移起点。
        since = st["standby_since"]
        scheduler._mark_standby()
        assert scheduler._STANDBY_SINCE == since
    finally:
        # held_fd 不在 scheduler._LEASE_FD 上（已抹掉模拟外部持有），手动关。
        import os

        os.close(held_fd)
        scheduler._clear_standby()


def test_run_error_classification():
    """P0-1: failures carry a kind + human hint so the UI can explain them."""
    cases = {
        "Error -3 while decompressing data: incorrect header check": "runtime_stale",
        "AuthenticationError: Error code: 401 - Invalid API-key": "auth",
        "Error code: 429 rate limit": "rate_limit",
        'BadRequestError: data_inspection_failed': "content_policy",
        "RuntimeError: model/stream stall: no chunk for 180s": "stall",
        "interrupted": "interrupted",
        "ConnectError: [Errno 61] Connection refused": "network",
        "something else": "unknown",
    }
    for msg, kind in cases.items():
        got, hint = scheduler.classify_run_error(msg)
        assert got == kind, (msg, got)
        assert hint


# ---- P0-3（2026-11-18 harness）：窗口外老孤儿 + 活协程误记 ----------------------
def test_reconcile_interrupted_old_file_far_out_of_window(isolated_home):
    """实锤回归：sr-da83c7f2 悬置 777h——行落在 32 天前的日文件里，旧实现
    只扫今天+前 3 天永远收编不到，而 API/UI 读全量 dedupe → UI 永久转圈。
    全量对账必须把任意历史文件里的孤儿 running 行改判 interrupted。"""
    ts = time.time() - 32 * 86400
    store.record_run({"run_id": "sr-ancient", "task_id": "st-gone", "task_name": "每日总结",
                      "status": "running", "scheduled_at": ts, "started_at": ts})
    assert scheduler.reconcile_interrupted() == 1
    day = store._date_str(ts)
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(day))}
    assert rows["sr-ancient"]["status"] == "error"
    assert rows["sr-ancient"]["error"] == "interrupted"
    # 收编行带用户可读文案（UI 时间线直读 summary）
    assert rows["sr-ancient"].get("summary")


def test_reconcile_skips_live_run_in_flight(isolated_home):
    """周期对账复用 _spawn_resumes 时，同进程协程仍在途（_RUNNING 占位）的
    新鲜 running 行必须跳过——把它记成 interrupted 等于伪造终态。"""
    ts = time.time() - 60  # 新鲜：若无占位会进 resume_pairs
    store.record_run({"run_id": "sr-live", "task_id": "st-1", "task_name": "T",
                      "status": "running", "scheduled_at": ts, "started_at": ts,
                      "session_id": "sess-1"})
    store.save_config({"tasks": [_task(id="st-1", enabled=True)]})
    scheduler._RUNNING["st-1"] = "sr-live"
    try:
        assert scheduler.reconcile_interrupted() == 0  # 既不续跑也不记账
    finally:
        scheduler._RUNNING.clear()
    rows = {r["run_id"]: r for r in store.dedupe_runs(store.load_day(store._today()))}
    assert rows["sr-live"]["status"] == "running"  # 原行不动


# ---- 结果记账（schedule-integrity）：last_scheduled 与 enabled/manual 分离 ----
async def _drive_run(task: dict, trigger: str, monkeypatch, *, ok: bool = True) -> None:
    """落盘任务 → 触发 → 等执行协程收尾。目标层 mock 成立即成功/失败。"""
    store.save_config({"enabled": True, "keep_awake": False, "tasks": [task]})

    async def fake_target(task, row):
        return {"ok": ok, "error": None if ok else "boom", "text": "done" if ok else ""}

    async def fake_summary(task, row, text):
        return None

    monkeypatch.setattr(scheduler, "_run_prompt_target", fake_target)
    monkeypatch.setattr(scheduler, "_llm_summary", fake_summary)
    rid = scheduler.trigger_task(task, trigger=trigger)
    await scheduler._RUN_TASKS[rid]


async def test_last_scheduled_written_for_scheduled_trigger(isolated_home, monkeypatch):
    """schedule 触发：last_scheduled 随生命周期 running → ok，与 last_run 同步。"""
    task = _task()
    await _drive_run(task, "schedule", monkeypatch)
    got = store.get_task("st-t1")
    assert got["last_scheduled"]["status"] == "ok"
    assert got["last_scheduled"]["trigger"] == "schedule"
    assert got["last_scheduled"]["run_id"] == got["last_run"]["run_id"]
    assert got["last_run"]["trigger"] == "schedule"
    assert got["last_success"]["run_id"] == got["last_run"]["run_id"]


async def test_manual_run_never_touches_last_scheduled(isolated_home, monkeypatch):
    """manual（立即执行）成功：last_run/last_success 更新，last_scheduled 不写
    ——手动成功不冒充按计划完成（once Done 判定只读 last_scheduled）。"""
    task = _task()
    await _drive_run(task, "manual", monkeypatch)
    got = store.get_task("st-t1")
    assert got["last_run"]["status"] == "ok"
    assert got["last_run"]["trigger"] == "manual"
    assert "last_scheduled" not in got  # 键完全不落（老任务兼容：无字段≠null）


async def test_scheduled_failure_recorded_in_last_scheduled(isolated_home, monkeypatch):
    """schedule 触发失败：last_scheduled.status=error（结果与 enabled 分开记账，
    once「按计划失败」态的依据）。"""
    task = _task()
    await _drive_run(task, "schedule", monkeypatch, ok=False)
    got = store.get_task("st-t1")
    assert got["last_scheduled"]["status"] == "error"
    assert got["last_run"]["status"] == "error"


def test_scheduled_overlap_records_last_scheduled(isolated_home):
    """按计划到点但上次仍在跑（skipped_overlap）：跳过也记 last_scheduled；
    manual 触发的重叠跳过不写。行为（记行、不排队、返回 run_id）不变。"""
    task = _task()
    store.save_config({"enabled": True, "keep_awake": False, "tasks": [task]})
    scheduler._RUNNING[task["id"]] = "sr-live"
    try:
        rid = scheduler.trigger_task(task, trigger="schedule")
        assert rid.startswith("sr-")
        rows = store.dedupe_runs(store.load_day(store._today()))
        assert rows[0]["status"] == "skipped_overlap"  # 既有行为保持
        got = store.get_task("st-t1")
        assert got["last_scheduled"]["status"] == "skipped_overlap"
        assert got["last_scheduled"]["trigger"] == "schedule"
    finally:
        scheduler._RUNNING.clear()
    # manual 重叠跳过不写 last_scheduled（不冒充按计划事件）
    scheduler._RUNNING[task["id"]] = "sr-live2"
    try:
        scheduler.trigger_task(task, trigger="manual")
        got = store.get_task("st-t1")
        assert got["last_scheduled"]["status"] == "skipped_overlap"  # 仍是 schedule 那条
        assert got["last_scheduled"]["trigger"] == "schedule"
    finally:
        scheduler._RUNNING.clear()


def test_missed_point_recorded_in_last_scheduled(isolated_home):
    """错过记账（_record_missed）：missed/caught_up 也是按计划生命周期事件，
    once 错过被自动停用后 UI 靠它显示「计划点已错过」而非「已完成」。"""
    task = _task()
    store.save_config({"enabled": True, "keep_awake": False, "tasks": [task]})
    point = time.time() - 3600
    scheduler._record_missed(task, point)
    got = store.get_task("st-t1")
    assert got["last_scheduled"]["status"] == "missed"
    assert got["last_scheduled"]["trigger"] == "schedule"


async def test_missed_once_task_marks_last_scheduled_missed(isolated_home, monkeypatch):
    """once 错过自动停用：enabled=False 之外必须留 last_scheduled.missed——
    「暂停未执行」与「错过停用」两种 !enabled 由元数据区分。"""
    monkeypatch.setattr(scheduler, "trigger_task", lambda task, **k: None)
    now = time.time()
    yesterday = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 86400))
    store.save_config({"enabled": True, "keep_awake": False, "tasks": [
        _task(schedule={"kind": "once", "at": yesterday}, next_run_at=now - 86400),
    ]})
    await scheduler._tick()
    task = store.get_task("st-t1")
    assert task["enabled"] is False
    assert task["last_scheduled"]["status"] == "missed"
