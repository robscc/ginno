"""API tests for /api/badge — Dock 徽标三源聚合（会话未读 + 定时任务未读 run
+ 团队 needs）与会话已读上报。

服务端会话未读的收件箱语义（last_finished > seen、排除集、touch=False 不
bump updated）一并在此覆盖。
"""

from __future__ import annotations

import time

import pytest

from ginno_runtime import schedule_store
from ginno_runtime.session_meta import _session_meta_list, _session_meta_upsert

pytestmark = pytest.mark.api


@pytest.fixture(autouse=True)
def _clean_state():
    schedule_store.reset_cache()
    yield
    schedule_store.reset_cache()


def _seed_session(sid: str, *, type: str = "", **kw) -> None:
    meta = {"id": sid, "title": sid, "type": type, "created": time.time(), "updated": time.time()}
    meta.update(kw)
    _session_meta_upsert("default", meta)


def _seed_run(rid: str, status: str = "ok") -> None:
    schedule_store.record_run({
        "run_id": rid, "task_id": "st-1", "task_name": "t", "target_type": "prompt",
        "trigger": "schedule", "status": status,
        "scheduled_at": time.time(), "started": time.time(), "finished_at": time.time(),
    })


def _get_badge(client) -> dict:
    r = client.get("/api/badge")
    assert r.status_code == 200
    return r.json()


# ---- 三源求和 ----------------------------------------------------------------

def test_badge_sums_three_sources(client, monkeypatch):
    _seed_session("s-unread", last_finished=time.time() + 10)
    _seed_run("sr-1")
    monkeypatch.setattr("ginno_runtime.teams.store.list_teams",
                        lambda *a, **k: [{"id": "t1"}])
    monkeypatch.setattr("ginno_runtime.teams.status.rollup",
                        lambda t: {"blocked": 1, "done_unread": 2})
    b = _get_badge(client)
    assert b["ok"] is True
    assert b["sessions"] == 1
    assert b["schedule_runs"] == 1
    assert b["teams"] == 3 and b["blocked"] == 1 and b["done_unread"] == 2
    assert b["needs"] == 5


def test_badge_empty_home_is_zero(client):
    b = _get_badge(client)
    assert b["needs"] == 0
    assert b == {"ok": True, "needs": 0, "sessions": 0, "schedule_runs": 0,
                 "teams": 0, "blocked": 0, "done_unread": 0, "running": 0,
                 "running_sessions": 0, "running_tasks": 0, "tok_s": 0.0,
                 "pinned_sessions": []}


# ---- running：menubar 状态（经活性验证读，2026-11-22 僵死 turn 修复）--------

def test_badge_running_counts_streaming_turns(client):
    """running = 活跃 turn 数（live_running_turns）：无流式 → 0；登记后随之
    增长（跨 session 并发 >1 是正常值），且不影响 needs 等既有字段。根
    conftest autouse fixture 每测试前 clear()——这里只往同一 dict 里塞
    条目，不 setattr 替换。无 AT 时间戳 = 刚 arm 起步中 → 保守计活。"""
    from ginno_runtime import server_shared

    assert _get_badge(client)["running"] == 0
    server_shared._RUNNING_TURNS["sid-a"] = "turn-1"
    server_shared._RUNNING_TURNS["sid-b"] = "turn-2"
    b = _get_badge(client)
    assert b["running"] == 2
    assert b["needs"] == 0 and b["sessions"] == 0  # running 不进 Dock 徽标口径
    server_shared._RUNNING_TURNS.pop("sid-a")
    assert _get_badge(client)["running"] == 1
    server_shared._RUNNING_TURNS.pop("sid-b")
    assert _get_badge(client)["running"] == 0


def test_badge_counts_side_questions_independently(client, monkeypatch):
    from unittest.mock import Mock

    from ginno_runtime import server_shared
    from ginno_runtime.api.stream import side_question

    server_shared._RUNNING_TURNS["a"] = "main"
    baseline = _get_badge(client)
    for sid in ("a", "b"):
        run = side_question.BtwRun(f"btw-{sid}", sid, "question", "main", task=Mock(done=Mock(return_value=False)))
        monkeypatch.setitem(side_question._ACTIVE, sid, run)
    # running 仍按「turn 数 + 侧问数」计（=3），但 menubar 的会话数按去重
    # sid 计（a 的主回合 + 侧问只算 1 个会话，b 另有侧问 → 共 2 个会话）。
    assert _get_badge(client) == {**baseline, "running": 3, "running_sessions": 2}
    side_question._ACTIVE["a"].task.done.return_value = True
    assert _get_badge(client)["running"] == 2
    assert _get_badge(client)["running_sessions"] == 2
    server_shared._RUNNING_TURNS.pop("a")
    assert _get_badge(client)["running"] == 1
    assert _get_badge(client)["running_sessions"] == 1
    side_question._ACTIVE["b"].task.done.return_value = True
    assert _get_badge(client)["running"] == 0
    assert _get_badge(client)["running_sessions"] == 0


def test_badge_running_heals_stale_zombie_entry(client, caplog):
    """僵死条目（超 STALE 窗口、无活 task）不再计入 running，且读路径就地
    heal（摘除 + warning 日志可追）——侧栏/menubar「运行中」不再永久悬挂。
    2026-11-22 真机：子代理 turn 僵死 4 小时，_RUNNING_TURNS 永不摘除。"""
    import logging
    import time as _t

    from ginno_runtime import server_shared

    # 僵死条目：有 AT 心跳但远超 20min 窗口，无活 task、非 parked
    server_shared._RUNNING_TURNS["sid-zombie"] = "turn-dead"
    server_shared._RUNNING_TURNS_AT["sid-zombie"] = (
        _t.time() - server_shared.RUNNING_TURN_STALE_S - 10
    )
    # 正常条目：心跳新鲜
    server_shared._RUNNING_TURNS["sid-live"] = "turn-live"
    server_shared._RUNNING_TURNS_AT["sid-live"] = _t.time() - 30
    try:
        with caplog.at_level(logging.WARNING, logger="ginno.turn"):
            b = _get_badge(client)
        assert b["running"] == 1  # 僵死的不计，正常的不误伤
        # 就地 heal：登记表摘除（下一次读也不计）
        assert "sid-zombie" not in server_shared._RUNNING_TURNS
        assert "sid-zombie" not in server_shared._RUNNING_TURNS_AT
        assert "sid-live" in server_shared._RUNNING_TURNS
        assert _get_badge(client)["running"] == 1
        heals = [
            r for r in caplog.records if "running_turn_stale_healed" in r.message
        ]
        assert heals and "session=sid-zombie" in heals[0].getMessage()
    finally:
        server_shared._RUNNING_TURNS.pop("sid-zombie", None)
        server_shared._RUNNING_TURNS_AT.pop("sid-zombie", None)
        server_shared._RUNNING_TURNS.pop("sid-live", None)
        server_shared._RUNNING_TURNS_AT.pop("sid-live", None)


def test_badge_running_keeps_parked_and_tasked_turns(client):
    """不误伤两类合法「活」：parked（ask_user 等应答）与刚 arm 无时间戳。"""
    import time as _t

    from ginno_runtime import server_shared

    server_shared._RUNNING_TURNS["sid-parked"] = "turn-p"
    server_shared._RUNNING_TURNS_AT["sid-parked"] = (
        _t.time() - server_shared.RUNNING_TURN_STALE_S * 3
    )
    server_shared._PENDING_RESUME.add("sid-parked")
    server_shared._RUNNING_TURNS["sid-armed"] = "turn-a"  # 无 AT：起步中
    try:
        assert _get_badge(client)["running"] == 2
        assert "sid-parked" in server_shared._RUNNING_TURNS  # parked 不 heal
    finally:
        server_shared._PENDING_RESUME.discard("sid-parked")
        server_shared._RUNNING_TURNS.pop("sid-parked", None)
        server_shared._RUNNING_TURNS_AT.pop("sid-parked", None)
        server_shared._RUNNING_TURNS.pop("sid-armed", None)


# ---- 置顶会话列表（menubar 托盘快速导航）---------------------------------------

def test_badge_pinned_sessions_list(client):
    """pinned_sessions 只收 pinned：未置顶/归档的不进列表，含 id+title。"""
    _seed_session("p1", pinned=True, title="周报整理")
    _seed_session("p2", pinned=True, title="Ginno 排障")
    _seed_session("plain", title="普通会话")
    _seed_session("arch", pinned=True, title="归档置顶", archived=True)
    b = _get_badge(client)
    ids = [s["id"] for s in b["pinned_sessions"]]
    assert ids == ["p2", "p1"]  # updated 倒序（p2 后写 → 更新）
    assert b["pinned_sessions"][0] == {"id": "p2", "title": "Ginno 排障"}


def test_badge_pinned_sessions_capped_at_8(client):
    """超过 8 条截断——托盘菜单要短，排序仍按 updated 倒序。"""
    for i in range(10):
        _seed_session(f"pin-{i}", pinned=True, title=f"s{i}")
    b = _get_badge(client)
    assert len(b["pinned_sessions"]) == 8
    assert [s["id"] for s in b["pinned_sessions"]] == [f"pin-{i}" for i in range(9, 1, -1)]


def test_badge_pinned_sessions_empty(client):
    """无置顶 → 空列表（托盘菜单落「暂无置顶会话」空态行）。"""
    _seed_session("plain", title="普通会话")
    assert _get_badge(client)["pinned_sessions"] == []


# ---- 会话未读收件箱语义 --------------------------------------------------------

def test_session_unread_inbox_semantics(client):
    # 已看过的（seen ≥ last_finished）不算；没跑完过的不算
    _seed_session("s-seen", last_finished=100.0, seen=200.0)
    _seed_session("s-never")
    assert _get_badge(client)["sessions"] == 0
    # 跑完未看 → 未读
    _seed_session("s-fresh", last_finished=300.0)
    assert _get_badge(client)["sessions"] == 1
    # seen 上报后清除（touch=False：updated 不变，侧栏排序不受读取影响）
    before = {m["id"]: m["updated"] for m in _session_meta_list("default")}
    r = client.post("/api/sessions/s-fresh/seen")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert _get_badge(client)["sessions"] == 0
    after = {m["id"]: m["updated"] for m in _session_meta_list("default")}
    assert after["s-fresh"] == before["s-fresh"]


def test_session_unread_excluded_types(client):
    for i, t in enumerate(
        ["scheduled", "team", "team-member", "subagent", "delegation"]
    ):
        _seed_session(f"s-x{i}", type=t, last_finished=time.time() + 10)
    assert _get_badge(client)["sessions"] == 0


def test_seen_endpoint_unknown_session(client):
    r = client.post("/api/sessions/nope/seen")
    assert r.status_code == 200
    assert r.json() == {"ok": False, "error": "not_found"}


# ---- 会话列表 unread 装饰 ------------------------------------------------------

def test_list_sessions_decorates_unread(client):
    _seed_session("s-unread", last_finished=300.0)
    _seed_session("s-read", last_finished=100.0, seen=200.0)
    rows = {s["id"]: s for s in client.get("/api/sessions").json()}
    assert rows["s-unread"]["unread"] is True
    assert rows["s-read"]["unread"] is False


# ---- 定时任务未读 + memo -------------------------------------------------------

def test_schedule_runs_seen_clears_badge(client):
    _seed_run("sr-1", "ok")
    _seed_run("sr-2", "error")
    _seed_run("sr-3", "missed")
    assert _get_badge(client)["schedule_runs"] == 3
    # mark_runs_seen 写 seen.json → mtime 变 → memo 失效 → 数字回落
    client.post("/api/schedule/runs/seen", json={"all": True})
    assert _get_badge(client)["schedule_runs"] == 0


def test_schedule_runs_memo_invalidates_on_new_run(client):
    _seed_run("sr-1")
    assert _get_badge(client)["schedule_runs"] == 1
    _seed_run("sr-2")  # 新 run 落盘改 mtime，第二轮必须看到
    assert _get_badge(client)["schedule_runs"] == 2


# ---- 手动「标为未读」（2026-11-16 forced_unread）--------------------------------

def test_mark_unread_endpoint_and_badge(client):
    """forced_unread：已读会话标未读 → badge/list 装饰未读；打开（seen）清除。"""
    _seed_session("s-manual", last_finished=100.0, seen=200.0)  # 已读基线
    assert _get_badge(client)["sessions"] == 0

    r = client.post("/api/sessions/s-manual/unread")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert _get_badge(client)["sessions"] == 1
    rows = {s["id"]: s for s in client.get("/api/sessions").json()}
    assert rows["s-manual"]["unread"] is True

    # seen 端点（前端「正在看」/标已读共用）清除 forced_unread
    assert client.post("/api/sessions/s-manual/seen").json()["ok"] is True
    assert _get_badge(client)["sessions"] == 0


def test_mark_unread_touch_false_no_reorder(client):
    """置未读不改 updated——读态操作不重排侧栏（同 seen 语义）。"""
    _seed_session("s-keep", last_finished=100.0, seen=200.0, updated=111.0)
    before = {m["id"]: m["updated"] for m in _session_meta_list("default")}
    client.post("/api/sessions/s-keep/unread")
    after = {m["id"]: m["updated"] for m in _session_meta_list("default")}
    assert after["s-keep"] == before["s-keep"]


def test_mark_unread_endpoint_unknown_session(client):
    r = client.post("/api/sessions/nope/unread")
    assert r.status_code == 200
    assert r.json() == {"ok": False, "error": "not_found"}


def test_forced_unread_survives_new_turn_finish(client):
    """手动未读不被后台 turn 终态写入自然覆盖（独立标志，与 last_finished
    解耦——伪造成 last_finished 的方案会在下次 turn finish 时语义漂移）。"""
    import time as _t
    _seed_session("s-bg", last_finished=100.0, seen=200.0)
    client.post("/api/sessions/s-bg/unread")
    # 后台 turn 又跑完一次（note_turn_finished 语义）
    from ginno_runtime.session_unread import note_turn_finished
    note_turn_finished("default", "s-bg", at=_t.time() - 10)
    assert _get_badge(client)["sessions"] == 1  # 仍只算 1（forced or finished>seen）
    client.post("/api/sessions/s-bg/seen")
    assert _get_badge(client)["sessions"] == 0  # seen 同时压掉两条路径


# ---- menubar 多指标（2026-12-26 托盘升级）--------------------------------------

def test_badge_running_sessions_dedups_sessions_and_tasks(client, monkeypatch):
    """running_sessions = 去重 sid 数（含仍占闸门的 _TURN_TASKS）；
    running_tasks = registry 里 running 的后台任务（detached 也算）。"""
    from ginno_runtime import server_shared
    from ginno_runtime.tasks import store as task_store

    class _Task:
        def __init__(self, done: bool):
            self._done = done

        def done(self) -> bool:
            return self._done

    server_shared._RUNNING_TURNS["s-main"] = "t1"
    server_shared._RUNNING_TURNS["s-sub"] = "t2"
    # 仍占着发送闸门、但尚未在 _RUNNING_TURNS 登记的会话也算
    server_shared._TURN_TASKS["s-pending"] = _Task(False)  # type: ignore[assignment]
    server_shared._TURN_TASKS["s-finished"] = _Task(True)  # type: ignore[assignment]

    records = [
        {"id": "bg-1", "status": task_store.STATUS_RUNNING},
        {"id": "bg-2", "status": task_store.STATUS_RUNNING, "detached": True},
        {"id": "bg-3", "status": "done"},
        {"id": "bg-4", "status": "failed"},
    ]

    class _FakeRegistry:
        def list(self):
            return records

    monkeypatch.setattr("ginno_runtime.api.badge.get_registry", lambda: _FakeRegistry())
    try:
        b = _get_badge(client)
        assert b["running_sessions"] == 3  # s-main / s-sub / s-pending（finished 不算）
        assert b["running_tasks"] == 2  # bg-1 + bg-2(detached)；done/failed 不算
    finally:
        for sid in ("s-pending", "s-finished"):
            server_shared._TURN_TASKS.pop(sid, None)


def test_badge_running_tasks_zero_when_registry_unavailable(client, monkeypatch):
    """registry 未起/抛错：后台任务数兜底 0，badge 不 500。"""
    def boom():
        raise RuntimeError("registry not ready")

    monkeypatch.setattr("ginno_runtime.api.badge.get_registry", boom)
    b = _get_badge(client)
    assert b["running_tasks"] == 0


def test_badge_tok_s_aggregates_input_plus_output(client):
    """tok_s = 最近 10s 窗口内 (input+output) token / 窗口秒数（并发叠加的总吞吐）。"""
    import time as _t

    from ginno_runtime import token_rate

    assert _get_badge(client)["tok_s"] == 0.0
    now = _t.time()
    token_rate.note_call(ts=now - 2, input_tokens=5_000, output_tokens=500, duration_ms=1_000)
    token_rate.note_call(ts=now - 1, input_tokens=3_000, output_tokens=1_500, duration_ms=1_500)
    # 两条合计 10,000 tokens 都落在 10s 窗口内 → 10,000 / 10s = 1,000 tok/s
    assert token_rate.current_tok_s(now) == 1000.0
    assert _get_badge(client)["tok_s"] == 1000.0


def test_badge_tok_s_zero_when_idle(client):
    """超过窗口没有新调用 → 归零（空闲托盘保留 0）。"""
    from ginno_runtime import token_rate

    old = 1_700_000_000.0
    token_rate.note_call(ts=old, input_tokens=10_000, output_tokens=0, duration_ms=1_000)
    assert token_rate.current_tok_s(old + 1) == 1000.0
    assert token_rate.current_tok_s(old + token_rate.WINDOW_S + 1) == 0.0
