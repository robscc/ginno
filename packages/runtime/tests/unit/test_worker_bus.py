"""Worker 协议单测（docs/worker-protocol-design.md §10 六幕的机制层）。

覆盖：
* 状态投影（subagent/delegation/main 各型 + 活跃信号）
* 花名册（过滤 + 跨项目 + 歧义解析）
* assign 三态回执：忙 steer（origin=worker 保留待遇）/ 闲 wake（出口码
  映射 absorbed/queued/refused）/ 拒绝（终态、非 assignable、空 goal）
* watch 注册：meta subscribers、幂等刷新、终态短路、上限
* notify_settled：血缘去重、一次性移除、digest 保留
* digest 节流 + on_turn_settled_hook 快查表
* reconcile_subscriptions 启动补发
* steer_keep_channel 的 worker 保留

重管道（_wake_parent_turn / _inject_result / WS push）monkeypatch——
协议层逻辑真实。
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths, server_shared
from ginno_runtime import subagent_scheduler as sched
from ginno_runtime.session_meta import _find_meta, _session_meta_list, _session_meta_patch, _session_meta_upsert
from ginno_runtime import worker_bus
from ginno_runtime.worker_bus import deliver as wd
from ginno_runtime.worker_bus import watch as ww
from ginno_runtime.worker_bus.tools import build_worker_tools

pytestmark = pytest.mark.unit

SLUG = "default"


@pytest.fixture(autouse=True)
def _clean_state():
    regs = (
        server_shared._SESSIONS,
        server_shared._STEER_STASH,
        server_shared._RUNNING_TURNS,
        server_shared._MANAGED_TURNS,
        server_shared._PENDING_RESUME,
        server_shared._TURN_STOP,
        server_shared._TURN_TASKS,
        sched._PENDING_INJECTIONS,
        sched._INJECTION_WAKING,
        ww._WATCHED,
    )
    for r in regs:
        r.clear()
    yield
    for r in regs:
        r.clear()


def _put_meta(slug: str, meta: dict) -> None:
    paths.project_sessions_dir(slug).mkdir(parents=True, exist_ok=True)
    _session_meta_upsert(slug, meta)


def _worker_meta(
    sid: str,
    status: str = "running",
    goal: str = "分析构建日志",
    title: str | None = None,
    parent: str | None = None,
    subscribers: list | None = None,
) -> dict:
    m: dict = {
        "id": sid,
        "title": title or f"t-{sid}",
        "type": "subagent",
        "parent_session_id": parent,
        "depth": 0 if parent else 1,
        "created": time.time(),
        "updated": time.time(),
        "subagent": {
            "goal": goal,
            "status": status,
            "result_summary": "结论：三条失败均为同一根因" if status == "done" else "",
        },
    }
    if subscribers is not None:
        m["subscribers"] = subscribers
    return m


def _main_meta(sid: str, title: str | None = None, *, legacy: bool = False) -> dict:
    """2026-10-29 起创建即写 type="main"（主动标注）；legacy=True 还原
    迁移前的 null-type 形状（_mtype 兜底路径的覆盖对象）。"""
    m = {
        "id": sid,
        "title": title or f"main-{sid}",
        "created": time.time(),
        "updated": time.time(),
    }
    if not legacy:
        m["type"] = "main"
    return m


# ----------------------------- 状态投影 ------------------------------------- #


def test_project_status_subagent_lifecycle():
    _put_meta(SLUG, _worker_meta("W1", status="done"))
    _put_meta(SLUG, _worker_meta("W2", status="running"))
    assert worker_bus.project_status("W1") == "done"
    # meta running + 无活跃信号 → unknown（进程内没这个会话）
    assert worker_bus.project_status("W2") == "unknown"
    # 活跃信号覆盖：RUNNING_TURNS → working；PENDING_RESUME → waiting
    server_shared._RUNNING_TURNS["W2"] = "turn-1"
    assert worker_bus.project_status("W2") == "working"
    del server_shared._RUNNING_TURNS["W2"]
    server_shared._PENDING_RESUME.add("W2")
    assert worker_bus.project_status("W2") == "waiting"
    server_shared._PENDING_RESUME.discard("W2")
    server_shared._SESSIONS["W2"] = {"session_id": "W2"}
    assert worker_bus.project_status("W2") == "idle"
    assert worker_bus.project_status("nope") == "missing"


def test_project_status_delegation_and_main():
    _put_meta(SLUG, {
        "id": "D1", "title": "d1", "type": "delegation",
        "stop_reason": "success", "created": 1, "updated": 2,
    })
    _put_meta(SLUG, {
        "id": "D2", "title": "d2", "type": "delegation",
        "stop_reason": "error", "created": 1, "updated": 2,
    })
    _put_meta(SLUG, _main_meta("M1"))
    assert worker_bus.project_status("D1") == "done"
    assert worker_bus.project_status("D2") == "failed"
    # main 会话已放开可派活（2026-10-29）：resolve 通过；channel 仍拒
    _, meta, err = worker_bus.resolve_target("M1")
    assert not err and meta is not None
    _put_meta(SLUG, {"id": "C1", "title": "c1", "type": "channel",
                     "created": 1, "updated": 2})
    _, _, err = worker_bus.resolve_target("C1")
    assert err and "not assignable" in err


def test_watch_main_digest_only():
    """main 无终态：terminal 订阅拒绝并引导 digest；digest 正常注册。"""
    _put_meta(SLUG, _main_meta("M1", title="AMS 迁移"))
    r = asyncio.run(worker_bus.watch_worker("S1", "M1", "terminal"))
    assert not r.get("ok") and "digest" in r.get("error", "")
    r = asyncio.run(worker_bus.watch_worker("S1", "M1", "digest"))
    assert r.get("ok") and r.get("want") == "digest"
    subs = (_find_meta("M1")[0].get("subscribers")) or []
    assert [s["want"] for s in subs] == ["digest"]


def test_main_explicit_type_and_legacy_null_both_assignable():
    """主动标注（type="main"）与迁移前旧形状（type 缺省）都是合法 worker；
    归一后花名册 type 列统一显示 main。"""
    _put_meta(SLUG, _main_meta("M2", title="新标注"))
    _put_meta(SLUG, _main_meta("M3", title="旧形状", legacy=True))
    for sid in ("M2", "M3"):
        _, meta, err = worker_bus.resolve_target(sid)
        assert not err and meta is not None
    rows = {r["session_id"]: r for r in worker_bus.list_worker_rows(SLUG)}
    assert rows["M2"]["type"] == "main" and rows["M3"]["type"] == "main"


def test_backfill_session_types():
    """启动迁移：null type 补写 "main"，特殊类型不动，幂等零写入。"""
    from ginno_runtime.session_meta import backfill_session_types

    _put_meta(SLUG, _main_meta("M4", legacy=True))
    _put_meta(SLUG, _worker_meta("W5"))  # subagent 不动
    n = backfill_session_types()
    assert n >= 1
    got = {m["id"]: m for m in _session_meta_list(SLUG)}
    assert got["M4"]["type"] == "main"
    assert got["W5"]["type"] == "subagent"
    # 幂等：收敛后再跑补写数为 0
    assert backfill_session_types() == 0


def test_worker_flag_optout_is_main_only():
    """「接活」开关（扇形菜单标注，meta.worker）：main 缺省接活、False 退出
    花名册与派活；task-typed 不受开关控制（天生 worker）。"""
    _put_meta(SLUG, _main_meta("M5", title="接活中"))
    _put_meta(SLUG, {**_main_meta("M6", title="已退休"), "worker": False})
    _put_meta(SLUG, {**_worker_meta("W6", status="running"), "worker": False})
    rows = {r["session_id"] for r in worker_bus.list_worker_rows(SLUG)}
    assert "M5" in rows and "M6" not in rows
    assert "W6" in rows  # task-typed 开关无效
    _, _, err = worker_bus.resolve_target("M6")
    assert err and "not accepting" in err
    sid, _, err = worker_bus.resolve_target("W6")
    assert sid == "W6" and not err


# ----------------------------- 花名册 --------------------------------------- #


def test_list_worker_rows_filters_and_cross_project():
    _put_meta(SLUG, _worker_meta("W1", status="done", title="日志分析"))
    _put_meta(SLUG, _worker_meta("W2", status="running", title="编译修复"))
    _put_meta("other", _worker_meta("X1", status="idle", title="跨项目工人"))
    _put_meta(SLUG, _main_meta("M9", title="AMS 迁移"))
    _put_meta(SLUG, {"id": "C1", "title": "企微", "type": "channel",
                     "created": 1, "updated": 3})
    # 默认全局（项目概念弱化：寻址跨项目，花名册同口径，行内标注 project）；
    # main 进花名册（type 归一）；channel 不进（实时对话面不可派活）
    rows = worker_bus.list_worker_rows(SLUG)
    assert {r["session_id"] for r in rows} == {"W1", "W2", "X1", "M9"}
    proj = {r["session_id"]: r["project"] for r in rows}
    assert proj["X1"] == "other" and proj["W1"] == SLUG
    assert next(r for r in rows if r["session_id"] == "M9")["type"] == "main"
    done_row = next(r for r in rows if r["session_id"] == "W1")
    assert done_row["result_summary"].startswith("结论")  # done 才带摘要
    assert all(not r["result_summary"] for r in rows if r["session_id"] == "W2")
    assert {r["session_id"] for r in worker_bus.list_worker_rows(SLUG, status_filter="done")} == {"W1"}
    assert {r["session_id"] for r in worker_bus.list_worker_rows(SLUG, query="编译")} == {"W2"}
    # 收窄回单项目
    assert {r["session_id"] for r in worker_bus.list_worker_rows(SLUG, all_projects=False)} == {"W1", "W2", "M9"}


def test_resolve_target_id_title_ambiguous():
    _put_meta(SLUG, _worker_meta("W1", title="日志分析"))
    _put_meta(SLUG, _worker_meta("W2", title="日志分析二"))
    sid, meta, err = worker_bus.resolve_target("W1")
    assert sid == "W1" and not err
    sid, meta, err = worker_bus.resolve_target("日志分析二")
    assert sid == "W2" and not err
    # 两个都含「日志分析」→ 歧义，列出候选
    sid, meta, err = worker_bus.resolve_target("日志分析")
    assert sid == "" and "ambiguous" in err and "W1" in err and "W2" in err
    sid, _, err = worker_bus.resolve_target("不存在的")
    assert sid == "" and "no worker" in err


# ----------------------------- assign 三态 ---------------------------------- #


async def test_assign_busy_targets_steer_queue():
    _put_meta(SLUG, _worker_meta("W1", status="running"))
    server_shared._RUNNING_TURNS["W1"] = "turn-1"
    r = await worker_bus.assign_to_worker("SENDER", "W1", "继续修复测试", constraints="只读")
    assert r["receipt"] == "queued"
    (entry,) = server_shared._STEER_STASH["W1"]
    assert entry["origin"] == "worker"
    assert entry["steer_id"].startswith("worker-")
    assert "ginno_worker_msg" in entry["extra_kwargs"]
    assert entry["extra_kwargs"]["ginno_worker_msg"]["from"] == "SENDER"
    assert "<ginno_worker_assign" in entry["text"]
    assert "<goal>继续修复测试</goal>" in entry["text"]
    assert "<constraints>只读</constraints>" in entry["text"]


async def test_assign_idle_maps_wake_outcomes(monkeypatch):
    _put_meta(SLUG, _worker_meta("W1", status="waiting"))
    seen: dict = {}

    async def fake_wake(tid, text, extra_kwargs, steer_origin=""):
        seen.update(tid=tid, text=text, origin=steer_origin)
        return seen.pop("outcome", "ran")

    monkeypatch.setattr(wd, "_wake_parent_turn", fake_wake)
    r = await worker_bus.assign_to_worker("SENDER", "W1", "收尾并汇报")
    assert r["receipt"] == "absorbed" and seen["origin"] == "worker"
    seen["outcome"] = "steered"
    r = await worker_bus.assign_to_worker("SENDER", "W1", "再试")
    assert r["receipt"] == "queued"
    seen["outcome"] = "refused:nonlive"
    r = await worker_bus.assign_to_worker("SENDER", "W1", "再试")
    assert r["receipt"] == "refused" and r["reason"] == "refused:nonlive"


async def test_assign_refuses_terminal_and_empty_goal():
    _put_meta(SLUG, _worker_meta("WD", status="done"))
    r = await worker_bus.assign_to_worker("SENDER", "WD", "task")
    assert r["receipt"] == "refused" and r["reason"] == "terminal"
    r = await worker_bus.assign_to_worker("SENDER", "WD", "  ")
    assert r["receipt"] == "refused" and r["reason"] == "goal-empty"


# ----------------------------- watch 注册 ----------------------------------- #


async def test_watch_registers_and_shortcircuits_terminal():
    _put_meta(SLUG, _worker_meta("W1", status="running"))
    r = await worker_bus.watch_worker("SUB", "W1")
    # meta running + 进程内无活跃信号 → unknown（设计语义：重启后未唤醒）
    assert r["ok"] and r["watched"] and r["status"] == "unknown"
    meta = next(m for m in _session_meta_list(SLUG) if m["id"] == "W1")
    (sub,) = meta["subscribers"]
    assert sub["session_id"] == "SUB" and sub["want"] == "terminal"
    assert "W1" in ww._WATCHED
    # 终态目标：短路返回摘要，不注册
    _put_meta(SLUG, _worker_meta("WD", status="done"))
    r = await worker_bus.watch_worker("SUB", "WD")
    assert r["already_settled"] and r["status"] == "done"
    assert r["result_summary"].startswith("结论")
    meta = next(m for m in _session_meta_list(SLUG) if m["id"] == "WD")
    assert not meta.get("subscribers")


async def test_watch_idempotent_and_cap():
    _put_meta(SLUG, _worker_meta("W1", status="running"))
    await worker_bus.watch_worker("SUB", "W1")
    await worker_bus.watch_worker("SUB", "W1")  # 刷新不重复
    for i in range(worker_bus.SUBSCRIBER_CAP - 1):
        await worker_bus.watch_worker(f"S{i}", "W1")
    meta = next(m for m in _session_meta_list(SLUG) if m["id"] == "W1")
    assert len(meta["subscribers"]) == worker_bus.SUBSCRIBER_CAP
    r = await worker_bus.watch_worker("OVER", "W1")
    assert not r["ok"] and "cap" in r["error"]


# ----------------------------- notify_settled ------------------------------- #


@pytest.fixture
def inject_calls(monkeypatch):
    calls: list = []

    async def fake_inject(sub_id, text, child_id, extra_kwargs=None):
        calls.append({"sub": sub_id, "text": text, "child": child_id,
                      "extra": extra_kwargs or {}})

    monkeypatch.setattr(ww, "_inject_result", fake_inject)
    return calls


async def test_notify_settled_fires_once_and_skips_ancestors(inject_calls):
    _put_meta(SLUG, _worker_meta("W1", status="done", parent="P1"))
    _put_meta(SLUG, _subagent_parent("P1", parent="GP1"))
    _put_meta(SLUG, _subagent_parent("GP1"))
    _put_meta(SLUG, _main_meta("SUB"))
    subs = [
        {"session_id": "P1", "want": "terminal", "since": 1},   # 父：血缘已覆盖
        {"session_id": "GP1", "want": "terminal", "since": 1},  # 祖父：同上
        {"session_id": "SUB", "want": "terminal", "since": 1},  # 树外订阅者 → 触发
        {"session_id": "DG", "want": "digest", "since": 1},     # digest 不消耗
    ]
    _session_meta_patch(SLUG, "W1", {"subscribers": subs})
    ww._WATCHED.add("W1")
    await worker_bus.notify_settled("W1")
    assert len(inject_calls) == 1 and inject_calls[0]["sub"] == "SUB"
    assert "<ginno_worker_result" in inject_calls[0]["text"]
    assert 'status="done"' in inject_calls[0]["text"]
    assert 'msg_id="result-' in inject_calls[0]["text"]
    assert inject_calls[0]["child"] == "W1"
    assert inject_calls[0]["extra"]["ginno_worker_msg"]["from"] == "W1"
    meta = next(m for m in _session_meta_list(SLUG) if m["id"] == "W1")
    # 终态订阅（含血缘）被移除，digest 保留
    assert [s["session_id"] for s in meta["subscribers"]] == ["DG"]
    # 幂等：再来一次无订阅可触
    await worker_bus.notify_settled("W1")
    assert len(inject_calls) == 1


def _subagent_parent(sid: str, parent: str | None = None) -> dict:
    m = _worker_meta(sid, status="running")
    m["parent_session_id"] = parent
    m["depth"] = 0
    return m


async def test_notify_settled_failed_and_stopped(inject_calls, pushed_events):
    failed = _worker_meta("WF", status="failed", subscribers=[
        {"session_id": "SUB", "want": "terminal", "since": 1}])
    failed["last_error"] = {"turn_id": "t1", "message": "ValueError: invalid worker output"}
    _put_meta(SLUG, failed)
    _put_meta(SLUG, _worker_meta("WS", status="stopped", subscribers=[
        {"session_id": "SUB", "want": "terminal", "since": 1}]))
    await worker_bus.notify_settled("WF")
    await worker_bus.notify_settled("WS")
    assert {c["sub"] for c in inject_calls} == {"SUB"}
    failure, stopped = [c["text"] for c in inject_calls]
    assert 'status="failed"' in failure and "ValueError: invalid worker output" in failure
    assert 'status="stopped"' in stopped
    assert pushed_events[0]["payload"]["error"] == "ValueError: invalid worker output"
    assert f'msg_id="{pushed_events[0]["payload"]["msg_id"]}"' in failure


# ----------------------------- digest 节流 ---------------------------------- #


async def test_digest_hook_pushes_every_summarized_content(monkeypatch, inject_calls):
    """推送门 = 内容而非时间（2026-11-06 用户定规「只要有 summarize 的
    内容都要推」）：短窗口内连续两轮有内容 → 两条 digest 全推（旧 300s
    时间窗会把第二条整个吞掉——用户实录）；空内容 settle 仍静默。"""
    _put_meta(SLUG, _worker_meta("W1", status="running", subscribers=[
        {"session_id": "SUB", "want": "digest", "since": 1, "last_digest": 0}]))
    ww._WATCHED.add("W1")

    excerpts = iter(["第一轮结论：A", "第二轮结论：B"])

    async def fake_excerpt(slug, sid, limit=300):
        return next(excerpts)

    monkeypatch.setattr(ww, "_last_assistant_excerpt", fake_excerpt)
    await worker_bus.on_turn_settled_hook("W1")
    assert len(inject_calls) == 1
    assert 'kind="digest"' in inject_calls[0]["text"]
    assert "第一轮结论：A" in inject_calls[0]["text"]
    # 紧接着的第二轮（远小于任何节流窗）：内容在 → 必推，不吞
    await worker_bus.on_turn_settled_hook("W1")
    assert len(inject_calls) == 2
    assert "第二轮结论：B" in inject_calls[1]["text"]
    # 空内容 settle：静默（防无意义重复），不推
    async def empty_excerpt(slug, sid, limit=300):
        return ""

    monkeypatch.setattr(ww, "_last_assistant_excerpt", empty_excerpt)
    await worker_bus.on_turn_settled_hook("W1")
    assert len(inject_calls) == 2
    # 未订阅的会话：零成本直接返回（不抛、不投）
    await worker_bus.on_turn_settled_hook("NOT-WATCHED")
    assert len(inject_calls) == 2


async def test_digest_failure_matches_turn_and_dedupes_each_attempt(monkeypatch, inject_calls, pushed_events):
    _put_meta(SLUG, _main_meta("worker"))
    _put_meta(SLUG, _main_meta("subscriber"))
    await worker_bus.watch_worker("subscriber", "worker", "digest")
    secret = "sk-" + "a" * 25
    error = {"turn_id": "t1", "at": 100, "message": f"Rejected key {secret}"}
    _session_meta_patch(SLUG, "worker", {"last_error": error})
    excerpt = AsyncMock(return_value="New progress")
    monkeypatch.setattr(ww, "_last_assistant_excerpt", excerpt)
    await worker_bus.on_turn_settled_hook("worker", "t1")
    # Refreshing the watch must preserve which failure attempt was sent.
    await worker_bus.watch_worker("subscriber", "worker", "digest")
    await worker_bus.on_turn_settled_hook("worker", "t1")
    excerpt.assert_not_awaited()
    sent, = inject_calls
    assert "Rejected key [REDACTED]" in sent["text"] and secret not in sent["text"]

    # Manual retry can fail again with the same UI turn id.
    _session_meta_patch(SLUG, "worker", {"last_error": {**error, "at": 101, "message": "Retry rejected"}})
    await worker_bus.on_turn_settled_hook("worker", "t1")
    assert "Retry rejected" in inject_calls[-1]["text"]
    await worker_bus.on_turn_settled_hook("worker", "t2")
    assert "New progress" in inject_calls[-1]["text"]
    assert len(inject_calls) == 3
    updates = [event["payload"] for event in pushed_events if event["event"] == "worker.progress"]
    assert [update.get("status") for update in updates] == ["failed", "failed", None]
    subs = _find_meta("worker")[0]["subscribers"]
    assert [s["want"] for s in subs] == ["digest"]


# ----------------------------- 启动对账 ------------------------------------- #


async def test_reconcile_fires_missed_notifications(monkeypatch, inject_calls):
    # 崩溃错过回传：终态 + 订阅仍在 → 启动补发
    _put_meta(SLUG, _worker_meta("W1", status="done", subscribers=[
        {"session_id": "SUB", "want": "terminal", "since": 1}]))
    _put_meta(SLUG, _worker_meta("W2", status="running", subscribers=[
        {"session_id": "SUB", "want": "terminal", "since": 1}]))
    worker_bus.reconcile_subscriptions()
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(inject_calls) == 1 and inject_calls[0]["child"] == "W1"
    # W1 已补发（订阅清空 → 出快查表）；W2 未终态留在表里等它的 settle
    assert "W1" not in ww._WATCHED and "W2" in ww._WATCHED
    meta = next(m for m in _session_meta_list(SLUG) if m["id"] == "W1")
    assert not meta.get("subscribers")  # 已补发的移除


# ----------------------------- steer 保留 ----------------------------------- #


def test_steer_keep_channel_retains_worker_origin():
    server_shared.steer_enqueue("T1", {"steer_id": "w-1", "text": "task",
                                       "origin": "worker", "injected_at": 1})
    server_shared.steer_enqueue("T1", {"steer_id": "u-1", "text": "user msg",
                                       "injected_at": 1})
    server_shared.steer_keep_channel("T1")
    ids = [e["steer_id"] for e in server_shared._STEER_STASH["T1"]]
    assert ids == ["w-1"]  # worker 保留，无 origin 的被清


# ----------------------------- 工具面 --------------------------------------- #


def test_build_worker_tools_presence():
    assert build_worker_tools(None) == []
    names = [t.name for t in build_worker_tools("S1", SLUG)]
    assert names == ["list_workers", "assign_worker", "watch_worker", "worker_status"]


async def test_wake_outcome_strings_from_real_function():
    """出口码契约：真 _wake_parent_turn 对 terminal 目标返回 refused:terminal。"""
    _put_meta(SLUG, _worker_meta("WT", status="done"))
    out = await sched._wake_parent_turn("WT", "x", None)
    assert out == "refused:terminal"


async def test_inject_result_extra_kwargs_rides_steer():
    _put_meta(SLUG, _main_meta("P1"))
    server_shared._RUNNING_TURNS["P1"] = "turn-1"
    await sched._inject_result(
        "P1", "text", "C1", extra_kwargs={"ginno_worker_msg": {"from": "C1"}}
    )
    (entry,) = server_shared._STEER_STASH["P1"]
    assert entry["extra_kwargs"] == {
        "ginno_subagent_result": "C1",
        "ginno_worker_msg": {"from": "C1"},
    }


@pytest.mark.asyncio
async def test_assign_worker_auto_subscribes(monkeypatch) -> None:
    """2026-11-06 实案（session 81bc86b）：assign 成功但 agent 没调
    watch_worker → worker 完成时 digest 被 watched_absent 跳过，结论丢失。
    修复后 assign_worker 成功投递即自动建 terminal 订阅；拒收（refused）
    时不建。"""
    import ginno_runtime.worker_bus.tools as T

    woke = {}
    watched = []

    async def fake_assign(sender, target, goal, constraints="", acceptance="", async_delivery=False):
        woke["target"] = target
        return {"ok": True, "receipt": "absorbed", "msg_id": "m1"}

    async def fake_watch(sid, target, want):
        watched.append((sid, target, want))
        return {"ok": True}

    async def fake_watch_settled(sid, target, want):
        watched.append(("settled", target, want))
        return {"ok": True, "already_settled": True}

    monkeypatch.setattr(T, "assign_to_worker", fake_assign)

    async def fake_watch_impl(sid, target, want):
        return await fake_watch(sid, target, want)

    monkeypatch.setattr(T, "_watch_impl", fake_watch_impl)
    tools = {t.name: t for t in T.build_worker_tools("sess-a")}
    out = await tools["assign_worker"].ainvoke({"target": "w1", "goal": "g"})
    assert watched == [("sess-a", "w1", "terminal")], watched
    assert '"watching": true' in out

    # already_settled（worker 已终态）→ 不算订阅成功，但也不报错
    monkeypatch.setattr(T, "_watch_impl", fake_watch_settled)
    watched.clear()
    out2 = await tools["assign_worker"].ainvoke({"target": "w1", "goal": "g"})
    assert watched == [("settled", "w1", "terminal")]
    assert '"watching": false' in out2


# --------------------- 等待可见化三态事件（2026-11-08）---------------------- #


@pytest.fixture
def pushed_events(monkeypatch):
    evs: list = []

    async def fake_push(sid, event, payload, text="", turn_id=None):
        evs.append({"sid": sid, "event": event, "payload": payload})

    monkeypatch.setattr(ww, "_push_session_event", fake_push)
    return evs


async def test_watch_emits_worker_waiting_with_title(pushed_events):
    """订阅建立 → worker.waiting（等待窗口起点），payload 带目标标题。"""
    _put_meta(SLUG, _worker_meta("W2", status="running", title="数据清洗中"))
    _put_meta(SLUG, _main_meta("SUB2"))
    r = await worker_bus.watch_worker("SUB2", "W2", "terminal")
    assert r["ok"]
    hits = [e for e in pushed_events if e["event"] == "worker.waiting"]
    assert len(hits) == 1 and hits[0]["sid"] == "SUB2"
    assert hits[0]["payload"]["target"] == "W2"
    assert hits[0]["payload"]["target_title"] == "数据清洗中"


async def test_settled_emits_worker_resumed_not_progress(
    inject_calls, pushed_events
):
    """终态注入 → worker.resumed（带 status），绝不再发 digest 的 progress。"""
    _put_meta(SLUG, _worker_meta("W3", status="done", title="报表生成", subscribers=[
        {"session_id": "SUB3", "want": "terminal", "since": 1}]))
    ww._WATCHED.add("W3")
    await worker_bus.notify_settled("W3")
    assert len(inject_calls) == 1 and inject_calls[0]["sub"] == "SUB3"
    hits = [e for e in pushed_events if e["sid"] == "SUB3"]
    assert len(hits) == 1 and hits[0]["event"] == "worker.resumed"
    assert hits[0]["payload"]["status"] == "done"
    assert hits[0]["payload"]["target_title"] == "报表生成"


async def test_digest_emits_worker_progress_not_resumed(
    monkeypatch, inject_calls, pushed_events
):
    """digest 到达 = 有新进展（worker.progress），语义上不是完成——
    2026-11-08 修正：此前 digest 复用 worker.resumed 弹「已完成」误导。"""
    _put_meta(SLUG, _worker_meta("W4", status="running", title="长任务",
                                 subscribers=[
        {"session_id": "SUB4", "want": "digest", "since": 1, "last_digest": 0}]))
    ww._WATCHED.add("W4")

    async def fake_excerpt(slug, sid, limit=300):
        return "中途进展：已处理 60%"

    monkeypatch.setattr(ww, "_last_assistant_excerpt", fake_excerpt)
    await worker_bus.on_turn_settled_hook("W4")
    assert len(inject_calls) == 1 and inject_calls[0]["sub"] == "SUB4"
    hits = [e for e in pushed_events if e["sid"] == "SUB4"]
    assert len(hits) == 1 and hits[0]["event"] == "worker.progress"
    assert hits[0]["payload"]["target_title"] == "长任务"


# --------------------------------------------------------------------------- #
# P2-2：team-member 进入可派活白名单（agent→agent 协作的现成底座）
# --------------------------------------------------------------------------- #

def test_team_member_is_assignable_and_task_typed():
    """团队成员实例可被派活/订阅，且有终态语义（watch terminal 合法）。

    此前 ASSIGNABLE_TYPES 不含 team-member → agent→agent 协作要另建邮箱；
    放开后派活/订阅/回执管道直接复用（backlog P2-2，成本 L→M）。
    """
    from ginno_runtime.worker_bus import registry

    assert "team-member" in registry.ASSIGNABLE_TYPES
    assert "team-member" in registry.TASK_TYPES
    meta = {"id": "TM1", "type": "team-member", "title": "dev 实例"}
    assert registry._assignable(meta) is True
    # task-typed 不受 main 的「接活」开关影响
    assert registry._assignable({**meta, "worker": False}) is True


def test_team_member_resolves_and_lists():
    """花名册与目标解析都认 team-member。"""
    _put_meta(SLUG, {
        "id": "TM2", "type": "team-member", "title": "writer 实例",
        "created": time.time(), "updated": time.time(),
    })
    _, meta, err = worker_bus.resolve_target("TM2")
    assert not err and meta is not None
    rows = {r["session_id"]: r for r in worker_bus.list_worker_rows(SLUG)}
    assert "TM2" in rows
    assert rows["TM2"]["type"] == "team-member"


def test_channel_still_refused():
    """放开 team-member 不得顺带放开 channel（IM 实时对话面，派活语义不通）。"""
    from ginno_runtime.worker_bus import registry

    assert "channel" not in registry.ASSIGNABLE_TYPES
    assert registry._assignable({"id": "C1", "type": "channel"}) is False


def test_worker_bus_does_not_import_teams():
    """独立性纪律：放开白名单只认类型字符串，源码不得 import teams/*。"""
    import re
    from pathlib import Path

    import ginno_runtime.worker_bus as wb

    root = Path(wb.__file__).parent
    offenders = []
    for f in root.glob("*.py"):
        src = f.read_text(encoding="utf-8")
        # 只看真实 import 语句，注释/文档里提到 teams 不算
        for line in src.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if re.match(r"^(from|import)\s+.*\bteams\b", stripped):
                offenders.append(f"{f.name}: {stripped}")
    assert not offenders, f"worker_bus 不应 import teams/*：{offenders}"


# ----------------------------- digest 文件传递（2026-11-16）----------------- #


async def test_digest_over_cap_writes_file_and_marks_via_file(monkeypatch, inject_calls, tmp_path):
    """超 DIGEST_CAP：全文落盘共享 tmp/ginno-digests/ + 信封 via_file/file
    属性 + 正文含完整内容（不截断）。"""
    import re
    import tempfile
    from pathlib import Path

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    _put_meta(SLUG, _worker_meta("W1", status="running", subscribers=[
        {"session_id": "SUB", "want": "digest", "since": 1, "last_digest": 0}]))
    ww._WATCHED.add("W1")
    long_text = "长" * (ww.DIGEST_CAP + 50)

    async def fake_excerpt(slug, sid, limit=300):
        return long_text if limit is None else long_text[:limit]

    monkeypatch.setattr(ww, "_last_assistant_excerpt", fake_excerpt)
    await worker_bus.on_turn_settled_hook("W1")
    assert len(inject_calls) == 1
    text = inject_calls[0]["text"]
    assert 'via_file="1"' in text
    assert long_text in text  # 完整内容随正文展示，不截断
    m = re.search(r' file="([^"]+)"', text)
    assert m, text
    fp = Path(m.group(1))
    assert fp.exists()
    assert fp.read_text(encoding="utf-8") == long_text
    assert fp.parent.name == "ginno-digests"
    assert fp.parent.parent == tmp_path  # 共享 tmp，跨会话可读


async def test_digest_under_cap_inline_no_file(monkeypatch, inject_calls):
    """未超 cap：inline 节选，无 via_file/file 属性，不落盘。"""
    _put_meta(SLUG, _worker_meta("W2", status="running", subscribers=[
        {"session_id": "SUB", "want": "digest", "since": 1, "last_digest": 0}]))
    ww._WATCHED.add("W2")
    short_text = "短结论：一切正常"

    async def fake_excerpt(slug, sid, limit=300):
        return short_text if limit is None else short_text[:limit]

    monkeypatch.setattr(ww, "_last_assistant_excerpt", fake_excerpt)
    await worker_bus.on_turn_settled_hook("W2")
    assert len(inject_calls) == 1
    text = inject_calls[0]["text"]
    assert "via_file" not in text
    assert 'file="' not in text
    assert short_text in text


async def test_digest_file_write_failure_degrades_inline(monkeypatch, inject_calls):
    """落盘失败不阻断 digest：降级 inline 全文（仍不截断、无 via_file）。"""
    _put_meta(SLUG, _worker_meta("W3", status="running", subscribers=[
        {"session_id": "SUB", "want": "digest", "since": 1, "last_digest": 0}]))
    ww._WATCHED.add("W3")
    long_text = "x" * (ww.DIGEST_CAP + 10)

    async def fake_excerpt(slug, sid, limit=300):
        return long_text if limit is None else long_text[:limit]

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ww, "_last_assistant_excerpt", fake_excerpt)
    monkeypatch.setattr(ww, "_digest_file_path", boom)
    await worker_bus.on_turn_settled_hook("W3")
    assert len(inject_calls) == 1
    text = inject_calls[0]["text"]
    assert long_text in text  # 仍全文
    assert "via_file" not in text  # 降级无文件标记


def test_worker_result_text_via_file_attrs():
    meta = {"title": "W"}
    t = ww._worker_result_text(
        "W1", meta, "running", digest="body", msg_id="m1",
        via_file=True, file_path="/x/digests/d.md",
    )
    assert 'via_file="1"' in t
    assert 'file="/x/digests/d.md"' in t
    assert 'kind="digest"' in t
    t2 = ww._worker_result_text("W1", meta, "running", digest="body")
    assert "via_file" not in t2
    assert 'file="' not in t2


async def test_cancel_subscription_removes_only_this_pair(client, monkeypatch, inject_calls):
    from ginno_runtime.session_links import linked_report, stamp_link

    for sid in ("caller", "other", "target", "unrelated"):
        _put_meta(SLUG, _main_meta(sid))
    await ww.watch_worker("caller", "target", "digest")
    await ww.watch_worker("other", "target", "digest")
    await ww.watch_worker("caller", "unrelated", "digest")
    stamp_link("caller", "target", "assigned")
    for origin, kind in [("target", "digest"), ("target", "assign"), ("unrelated", "digest")]:
        tag = {"ginno_worker_msg": {"from": origin, "kind": kind}}
        sched._PENDING_INJECTIONS.setdefault("caller", []).append({"extra": tag})
        server_shared.steer_enqueue("caller", {"steer_id": f"{origin}-{kind}", "extra_kwargs": tag})

    url = "/api/sessions/caller/subscriptions/target"
    response = client.delete(url)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "watched": False, "target": "target", "removed": 1}
    assert client.delete(url).json()["removed"] == 0
    assert {entry["id"] for entry in linked_report("target")["incoming"]} == {"other"}
    assert {entry["id"]: entry["rel"] for entry in linked_report("caller")["members"]} == {
        "target": "assigned", "unrelated": "watching",
    }
    assert [e["steer_id"] for e in server_shared._STEER_STASH["caller"]] == ["target-assign", "unrelated-digest"]
    assert [e["extra"]["ginno_worker_msg"]["kind"] for e in sched._PENDING_INJECTIONS["caller"]] == ["assign", "digest"]
    ww._WATCHED.clear()
    ww.reconcile_subscriptions()
    monkeypatch.setattr(ww, "_last_assistant_excerpt", AsyncMock(return_value="new update"))
    await ww.on_turn_settled_hook("target")
    assert [item["sub"] for item in inject_calls] == ["other"]
    assert client.delete("/api/sessions/caller/subscriptions/does-not-exist").status_code == 404


async def test_cancel_during_excerpt_cannot_resurrect_watch(monkeypatch, inject_calls):
    for sid in ("caller", "target"):
        _put_meta(SLUG, _main_meta(sid))
    await ww.watch_worker("caller", "target", "digest")
    started, release = asyncio.Event(), asyncio.Event()

    async def excerpt(*args, **kwargs):
        started.set()
        await release.wait()
        return "outdated update"

    monkeypatch.setattr(ww, "_last_assistant_excerpt", excerpt)
    digest = asyncio.create_task(ww.on_turn_settled_hook("target"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        tool = next(t for t in build_worker_tools("caller", SLUG) if t.name == "watch_worker")
        result = json.loads(await tool.ainvoke({"target": "main-target", "want": "cancel"}))
        assert result["removed"] == 1 and not result["watched"]
        assert "target" not in ww._WATCHED
        assert not (_find_meta("caller")[0].get("linked_auto") or [])
        # Re-subscribing in the same second must not revive a previously prepared digest.
        await ww.watch_worker("caller", "target", "digest")
    finally:
        release.set()
        await asyncio.wait_for(digest, 2)
    assert not inject_calls
    await ww.on_turn_settled_hook("target")
    assert [item["sub"] for item in inject_calls] == ["caller"]


async def test_failed_digest_respects_cancel_and_resubscribe(inject_calls, pushed_events):
    for sid in ("caller", "other", "target"):
        _put_meta(SLUG, _main_meta(sid))
    for subscriber in ("caller", "other"):
        await ww.watch_worker(subscriber, "target", "digest")
    error = {"turn_id": "failed-turn", "at": 100, "message": "First failure"}
    _session_meta_patch(SLUG, "target", {"last_error": error})
    async def settle(prepared):
        prepared.set()
        await ww.on_turn_settled_hook("target", "failed-turn")

    # Let the failure snapshot see the old subscriptions. The queued cancel
    # and re-register run before the snapshot can claim the delivery lock.
    prepared = asyncio.Event()
    async with ww._delivery_lock("target"):
        cancel = asyncio.create_task(ww.cancel_subscription("caller", "target"))
        rewatch = asyncio.create_task(ww.watch_worker("caller", "target", "digest"))
        digest = asyncio.create_task(settle(prepared))
        await asyncio.wait_for(prepared.wait(), 2)
        assert not digest.done()
    removed, registered, _ = await asyncio.wait_for(asyncio.gather(cancel, rewatch, digest), 2)
    assert removed["removed"] == 1 and registered["watched"]
    receipt, = inject_calls
    assert receipt["sub"] == "other" and "First failure" in receipt["text"]

    # The new watch receives future failures, and concurrent calls for one
    # attempt can each claim a given subscriber only once.
    _session_meta_patch(SLUG, "target", {"last_error": {**error, "at": 101, "message": "Retry failure"}})
    pending = [asyncio.Event(), asyncio.Event()]
    async with ww._delivery_lock("target"):
        retry = [asyncio.create_task(settle(event)) for event in pending]
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in pending)), 2)
        assert all(not task.done() for task in retry)
    await asyncio.wait_for(asyncio.gather(*retry), 2)
    assert sorted(item["sub"] for item in inject_calls[1:]) == ["caller", "other"]
    assert all("Retry failure" in item["text"] for item in inject_calls[1:])
    progress = [event for event in pushed_events if event["event"] == "worker.progress"]
    assert [event["payload"]["error"] for event in progress] == ["First failure", "Retry failure", "Retry failure"]
