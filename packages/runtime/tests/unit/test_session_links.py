"""会话订阅投影(linked sessions, topbar-unification.md §3)机制层单测。

覆盖:
* stamp_link:幂等(同 id 同 rel 刷 ts)、rel 优先级(spawned 不被 watching
  覆盖)、自链/未知会话拒绝、内存 _SESSIONS 副本同步
* linked_report:派生(订阅反查 + assigned/watching 戳;2026-11-19 起不含
  parent==me 的结构孩子)、每行 subscriptions 回传方式独立于 rel、
  live 投影(working 置顶)、incoming(subscribers → watching_me /
  in_links → assigned_me)、missing 目标行
* migrate_mounted_links:存量手动挂载一次性转 digest 订阅,linked_user /
  linked_hidden 整键清除,touch=False,幂等
* 收尾提醒去重:有订阅登记的 incoming 不再收 linked.done
"""

from __future__ import annotations

import time

import pytest

from ginno_runtime import server_shared
from ginno_runtime.session_links import (
    linked_report,
    stamp_link,
)
from ginno_runtime.session_meta import _session_meta_list, _session_meta_upsert
from ginno_runtime.worker_bus import deliver as wd

pytestmark = pytest.mark.unit

SLUG = "default"


@pytest.fixture(autouse=True)
def _clean_state():
    server_shared._SESSIONS.clear()
    server_shared._RUNNING_TURNS.clear()
    server_shared._MANAGED_TURNS.clear()
    server_shared._PENDING_RESUME.clear()
    yield
    server_shared._SESSIONS.clear()
    server_shared._RUNNING_TURNS.clear()
    server_shared._MANAGED_TURNS.clear()
    server_shared._PENDING_RESUME.clear()


def _meta(sid: str, **kw) -> dict:
    m = {
        "id": sid,
        "title": kw.pop("title", f"t-{sid}"),
        "type": kw.pop("type", "main"),
        "created": time.time(),
        "updated": kw.pop("updated", time.time()),
    }
    m.update(kw)
    return m


def _put_watcher(sid: str, target: str):
    """把 sid 记为 target 的 subscriber(模拟 watch_worker 落的 meta)。"""
    from ginno_runtime import session_meta as sm
    items = sm._session_meta_list(SLUG)
    for m in items:
        if m.get("id") == target:
            subs = [x for x in (m.get("subscribers") or []) if isinstance(x, dict)]
            subs.append({"session_id": sid, "want": "digest", "since": 1})
            m["subscribers"] = subs
    sm._write_index(SLUG, items)


def _put(sid: str, **kw) -> dict:
    m = _meta(sid, **kw)
    _session_meta_upsert(SLUG, m)
    return m


def _get(sid: str) -> dict | None:
    return next((m for m in _session_meta_list(SLUG) if m.get("id") == sid), None)


# ---------- stamp_link ----------


def test_stamp_link_idempotent_and_precedence():
    _put("boss")
    _put("w1")
    assert stamp_link("boss", "w1", "assigned")
    assert stamp_link("boss", "w1", "assigned")  # 幂等:一条
    stamps = _get("boss")["linked_auto"]
    assert len(stamps) == 1 and stamps[0]["id"] == "w1"
    # assigned(更强)不被 watching 覆盖
    assert stamp_link("boss", "w1", "watching")
    stamps = _get("boss")["linked_auto"]
    assert len(stamps) == 1 and stamps[0]["rel"] == "assigned"


def test_stamp_link_guards():
    """自链 / 不认识的 owner：返回 False **且** 不落任何戳；目标不存在不算错。

    只看返回值分不出「嘴上说 False、手上却写了戳」的实现，所以三条之后
    直接核对磁盘索引：boss 只有 ghost 一条，nobody 没被凭空建出来。
    """
    _put("boss")
    assert stamp_link("boss", "boss", "assigned") is False  # 自链
    assert stamp_link("nobody", "boss", "assigned") is False  # 未知 owner
    # 目标不存在允许落戳(戳后目标被删是正常演化,面板给 missing 行可 detach)
    assert stamp_link("boss", "ghost", "assigned") is True

    stamps = _get("boss")["linked_auto"]
    assert [e["id"] for e in stamps] == ["ghost"], stamps
    assert _get("nobody") is None, "被拒绝的 owner 不得被建出 meta"

    # owner 只剩内存条目、磁盘索引里已没有（回执晚到于会话删除）：同样拒绝。
    server_shared._SESSIONS["ghost-owner"] = {
        "session_id": "ghost-owner", "title": "ghost-owner", "project_slug": SLUG,
    }
    assert stamp_link("ghost-owner", "boss", "assigned") is False
    assert "linked_auto" not in server_shared._SESSIONS["ghost-owner"]
    assert _get("ghost-owner") is None


def test_stamp_link_syncs_memory_entry():
    _put("boss")
    server_shared._SESSIONS["boss"] = {
        "session_id": "boss", "title": "boss", "project_slug": SLUG,
    }
    assert stamp_link("boss", "w9", "assigned") is True
    mem = server_shared._SESSIONS["boss"]
    # The in-memory copy must carry the same stamp as the persisted index —
    # id, rel AND ts (a memory copy missing rel/ts renders as an unknown
    # relation until the next reload).
    assert mem["linked_auto"] == _get("boss")["linked_auto"]
    assert [(e["id"], e["rel"]) for e in mem["linked_auto"]] == [("w9", "assigned")]
    assert isinstance(mem["linked_auto"][0]["ts"], int)
    assert mem["linked_auto"][0]["ts"] <= int(time.time())


# ---------- linked_report ----------


def test_report_subscription_only_no_parent_children():
    """2026-11-19 面板改纯订阅/意图语义:parent==me 的孩子(spawned/
    delegated)不再进 members——只有订阅派生与动作戳。"""
    _put("boss")
    _put("c1", type="subagent", parent_session_id="boss", subagent={"status": "done"})
    _put("d1", type="delegation", parent_session_id="boss", stop_reason="running")
    _put("w1")
    _put("w2")
    stamp_link("boss", "w1", "assigned")
    stamp_link("boss", "w2", "watching")

    rep = linked_report("boss")
    assert rep["ok"]
    rels = {m["id"]: m["rel"] for m in rep["members"]}
    assert "c1" not in rels and "d1" not in rels  # 结构关系不进视野面板
    assert rels["w1"] == "assigned"
    assert rels["w2"] == "watching"
    # 订阅派生:subscribers 含我 → watching(w2 无戳也应在,由 1) 分支兜底)
    _put("w3")
    _put_watcher("boss", "w3")  # boss 订阅 w3:subscribers 落在被看方 w3
    rep2 = linked_report("boss")
    rels2 = {m["id"]: m["rel"] for m in rep2["members"]}
    assert rels2.get("w3") == "watching"
    w3 = next(m for m in rep2["members"] if m["id"] == "w3")
    # 回传方式是独立字段,不靠 rel 表达
    assert w3["subscriptions"] == [{"want": "digest", "since": 1}]
    assert next(m for m in rep2["members"] if m["id"] == "w1")["subscriptions"] == []


def test_report_working_first_and_live_count():
    _put("boss")
    _put("idle1", updated=1000.0)
    _put("busy1", updated=500.0)
    stamp_link("boss", "idle1", "assigned")
    stamp_link("boss", "busy1", "assigned")
    server_shared._RUNNING_TURNS["busy1"] = "turn-x"  # dict:sid → turn_id

    rep = linked_report("boss")
    assert rep["members"][0]["id"] == "busy1"
    assert rep["members"][0]["live_status"] == "working"
    assert rep["live"] == 1


def test_report_subscription_modes_independent_of_rel():
    """2026-12-04:同一目标既被派活又订阅时,rel 按 _PRECEDENCE 留「派活」,
    但 subscriptions 必须把回传方式带出来——否则面板看不出已订阅。
    digest/terminal 可并存;旧安装缺 want 的条目按 digest 计。"""
    _put("boss")
    _put("w1", subscribers=[
        {"session_id": "boss", "want": "digest", "since": 1},
        {"session_id": "boss", "want": "terminal", "since": 2},
    ])
    stamp_link("boss", "w1", "assigned")
    _put("w2", subscribers=[{"session_id": "boss", "since": 3}])  # 旧条目缺 want

    rep = linked_report("boss")
    w1 = next(m for m in rep["members"] if m["id"] == "w1")
    assert w1["rel"] == "assigned"
    assert w1["subscriptions"] == [{"want": "digest", "since": 1}, {"want": "terminal", "since": 2}]
    w2 = next(m for m in rep["members"] if m["id"] == "w2")
    assert w2["rel"] == "watching"
    assert w2["subscriptions"] == [{"want": "digest", "since": 3}]


def test_report_incoming_from_subscribers_and_in_links():
    _put("me")
    _put("watcher")
    _put("assigner")
    _put("me2", subscribers=[{"session_id": "watcher", "want": "digest", "since": 1}])
    # 直接铺 in_links 戳(assign 路径在 test_report_assign_flow 里过一遍真实调用)
    _session_meta_upsert(
        SLUG,
        dict(_get("me2"), in_links=[{"id": "assigner", "rel": "assigned-by", "ts": 1}]),
    )
    # 同一行主既派我又订阅我:rel 取 watching_me(subscribers 先到),
    # subscriptions 列出它订阅我的方式
    _session_meta_upsert(SLUG, dict(_get("me2"), subscribers=[
        {"session_id": "watcher", "want": "digest", "since": 1},
        {"session_id": "assigner", "want": "terminal", "since": 4},
    ]))
    rep = linked_report("me2")
    inc = {m["id"]: m for m in rep["incoming"]}
    assert inc["watcher"]["rel"] == "watching_me"
    assert inc["watcher"]["subscriptions"] == [{"want": "digest", "since": 1}]
    assert inc["assigner"]["rel"] == "watching_me"
    assert inc["assigner"]["subscriptions"] == [{"want": "terminal", "since": 4}]
    assert rep["members"] == []


def test_report_derives_watching_from_same_project_subscribers():
    """2026-10-30 实机踩坑:历史 watch 只在目标方留 subscribers,订阅方
    无 linked_auto 戳 → members 空。同项目索引内直接派生兜底。"""
    _put("chan", type="channel")  # 订阅方(渠道会话也能看面板)
    _put("t1", subscribers=[{"session_id": "chan", "want": "digest", "since": 1}])
    rep = linked_report("chan")
    rels = {m["id"]: m["rel"] for m in rep["members"]}
    assert rels["t1"] == "watching"
    # 戳的 rel 更强时不被兜底覆盖(assign + 被订阅同目标)
    _put("t2", subscribers=[{"session_id": "chan", "want": "digest", "since": 1}])
    stamp_link("chan", "t2", "assigned")
    rep = linked_report("chan")
    rels = {m["id"]: m["rel"] for m in rep["members"]}
    assert rels["t2"] == "assigned"


def test_backfill_linked_stamps_idempotent():
    from ginno_runtime.session_links import backfill_linked_stamps

    _put("sub")
    _put("t1", subscribers=[{"session_id": "sub", "want": "digest", "since": 1}])
    _put("t2", subscribers=[{"session_id": "ghost", "want": "digest", "since": 1}])  # 订阅方已删:跳过
    assert backfill_linked_stamps() == 1
    stamps = _get("sub")["linked_auto"]
    assert [e["id"] for e in stamps] == ["t1"] and stamps[0]["rel"] == "watching"
    assert backfill_linked_stamps() == 0  # 幂等:收敛后零写入


def test_report_missing_target_row():
    _put("boss")
    stamp_link("boss", "ghost", "assigned")  # 目标已删(或从未存在)
    rep = linked_report("boss")
    assert len(rep["members"]) == 1
    m = rep["members"][0]
    assert m["id"] == "ghost" and m["live_status"] == "missing" and m["terminal"]
    assert m["subscriptions"] == []


def test_report_unknown_session():
    assert not linked_report("nope")["ok"]


# ---------- assign 真实链路落戳(deliver.py 三 ok 出口之一) ----------


async def test_assign_flow_stamps_both_sides(monkeypatch):
    _put("sender")
    _put("w1", type="subagent", subagent={"status": "running", "goal": "g"})

    async def _fake_wake(*a, **k):
        return "ran"

    monkeypatch.setattr(wd, "_wake_parent_turn", _fake_wake)

    out = await wd.assign_to_worker("sender", "w1", "do it")
    assert out["ok"] and out["receipt"] == "absorbed"
    # 发送方 linked_auto + 目标方 in_links 双侧戳
    rep = linked_report("sender")
    assert [m["rel"] for m in rep["members"] if m["id"] == "w1"] == ["assigned"]
    inc = {m["id"]: m["rel"] for m in linked_report("w1")["incoming"]}
    assert inc["sender"] == "assigned_me"


# ---------- 手动挂载 → 订阅 一次性迁移 ----------


def test_migrate_mounted_links_to_digest_subscriptions():
    """2026-12-04 面板改纯订阅:存量 linked_user 转成 digest 订阅、
    linked_hidden/linked_user 整键清除;目标方 incoming 能看到迁移后的订阅方
    (原「挂载方收不到 linked.done」的闭环由订阅回传承接)。"""
    from ginno_runtime.worker_bus import watch as ww

    _put("main-watcher", title="watcher", updated=123.456,
         linked_user=["target-x", "gone", "main-watcher"], linked_hidden=["h1"])
    _put("target-x", title="target", updated=999.0)
    assert ww.migrate_mounted_links() == 1
    target = _get("target-x")
    sub = target["subscribers"][0]
    assert sub["session_id"] == "main-watcher" and sub["want"] == "digest" and sub["watch_id"]
    assert target["updated"] == 999.0  # touch=False
    watcher = _get("main-watcher")
    assert "linked_user" not in watcher and "linked_hidden" not in watcher
    assert watcher["updated"] == 123.456
    assert [e["id"] for e in watcher["linked_auto"]] == ["target-x"]
    assert "target-x" in ww._WATCHED
    ww._WATCHED.discard("target-x")
    # 面板视角:订阅方看到目标 + 回传方式;目标 incoming 看到订阅方
    row = linked_report("main-watcher")["members"][0]
    assert row["id"] == "target-x" and row["subscriptions"] == [{"want": "digest", "since": sub["since"]}]
    inc = linked_report("target-x")["incoming"]
    assert [(r["id"], r["rel"]) for r in inc] == [("main-watcher", "watching_me")]
    assert ww.migrate_mounted_links() == 0  # 幂等:收敛后零写入


def test_migrate_mounted_links_respects_existing_and_cap():
    from ginno_runtime.worker_bus import watch as ww

    _put("owner", linked_user=["has-sub", "capped"])
    _put("has-sub", subscribers=[{"session_id": "owner", "want": "terminal", "since": 1}])
    _put("capped", subscribers=[
        {"session_id": f"s{i}", "want": "digest", "since": 1} for i in range(ww.SUBSCRIBER_CAP)
    ])
    assert ww.migrate_mounted_links() == 0
    assert [s["want"] for s in _get("has-sub")["subscribers"]] == ["terminal"]  # 不重复登记
    assert len(_get("capped")["subscribers"]) == ww.SUBSCRIBER_CAP  # 满员跳过
    assert "linked_user" not in _get("owner")


# ---------- 收尾提醒去重 ----------


def test_linked_done_skips_registered_subscribers():
    """2026-12-04:有订阅登记的 incoming 走 worker.progress / 终态回传,
    不再叠加 linked.done;无登记的派活方仍收。"""
    from ginno_runtime.api.stream.stages.finalize import _linked_done_targets

    incoming = [
        {"id": "assigner", "rel": "assigned_me", "subscriptions": []},
        {"id": "digest-sub", "rel": "watching_me", "subscriptions": [{"want": "digest", "since": 1}]},
        {"id": "legacy-sub", "rel": "watching_me", "subscriptions": [{"want": "digest", "since": 0}]},
        {"rel": "assigned_me"},  # 无 id 的脏行
    ]
    assert [w["id"] for w in _linked_done_targets(incoming)] == ["assigner"]
