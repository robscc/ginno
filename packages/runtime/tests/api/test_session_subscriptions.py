"""POST /api/sessions/{id}/subscriptions —— 右上角「订阅会话」面板的主动订阅。

复用 watch_worker 的目标判定/幂等/回执;退订沿用 DELETE …/subscriptions/{target}。
面板数据源 GET …/linked 每行带 subscriptions(回传方式),独立于 rel。
"""

from __future__ import annotations

import pytest

from ginno_runtime.session_meta import _find_meta, _session_meta_patch

pytestmark = pytest.mark.api


def _member(client, sid: str, tid: str) -> dict | None:
    rep = client.get(f"/api/sessions/{sid}/linked").json()
    assert rep["ok"]
    return next((m for m in rep["members"] if m["id"] == tid), None)


def _error(r) -> dict:
    """HTTPException 的 detail 由全局异常处理器摊平到顶层(与旧 sidecar 兼容形态)。"""
    body = r.json()
    return body.get("detail", body)


def _subscribers(tid: str) -> list[dict]:
    return [s for s in (_find_meta(tid)[0].get("subscribers") or []) if isinstance(s, dict)]


def test_subscribe_progress_is_default_idempotent_and_cancel_removes_row(client, create_session):
    me = create_session([], title="Boss")
    target = create_session([], title="Worker")

    r = client.post(f"/api/sessions/{me}/subscriptions", json={"target": target})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] and r.json()["want"] == "digest" and r.json()["watched"] is True

    row = _member(client, me, target)
    assert row is not None and row["rel"] == "watching"
    assert [s["want"] for s in row["subscriptions"]] == ["digest"]
    # 目标视角:谁在订阅我
    inc = client.get(f"/api/sessions/{target}/linked").json()["incoming"]
    assert [(m["id"], m["rel"]) for m in inc] == [(me, "watching_me")]
    assert [s["want"] for s in inc[0]["subscriptions"]] == ["digest"]

    # 重复提交同一方式:仍是一条登记(幂等)
    again = client.post(f"/api/sessions/{me}/subscriptions", json={"target": target, "want": "digest"})
    assert again.status_code == 200
    assert len(_subscribers(target)) == 1

    # 退订:登记与订阅方戳一起消失 → 面板不再有这一行
    d = client.delete(f"/api/sessions/{me}/subscriptions/{target}")
    assert d.status_code == 200 and d.json()["ok"]
    assert _subscribers(target) == []
    assert _member(client, me, target) is None


def test_assigned_target_can_also_subscribe_and_shows_both(client, create_session):
    from ginno_runtime.session_links import stamp_link

    me = create_session([], title="Boss")
    target = create_session([], title="Worker")
    assert stamp_link(me, target, "assigned")  # 派活关系(assign 链路落的戳)

    r = client.post(f"/api/sessions/{me}/subscriptions", json={"target": target})
    assert r.status_code == 200
    row = _member(client, me, target)
    assert row["rel"] == "assigned"  # 关系来源保留
    assert [s["want"] for s in row["subscriptions"]] == ["digest"]  # 回传方式独立可见


def test_terminal_mode_only_for_task_sessions(client, create_session):
    me = create_session([], title="Boss")
    main_target = create_session([], title="Ongoing chat")
    r = client.post(f"/api/sessions/{me}/subscriptions", json={"target": main_target, "want": "terminal"})
    assert r.status_code == 400
    assert "digest" in _error(r)["error"]
    assert _subscribers(main_target) == [] and _member(client, me, main_target) is None

    task = create_session([], title="Build check")
    _session_meta_patch("default", task, {"type": "subagent", "subagent": {"status": "running", "goal": "g"}})
    r = client.post(f"/api/sessions/{me}/subscriptions", json={"target": task, "want": "terminal"})
    assert r.status_code == 200 and r.json()["want"] == "terminal"
    assert [s["want"] for s in _member(client, me, task)["subscriptions"]] == ["terminal"]


def test_settled_task_returns_existing_result_without_registering(client, create_session):
    me = create_session([], title="Boss")
    done = create_session([], title="Finished build")
    _session_meta_patch("default", done, {
        "type": "subagent",
        "subagent": {"status": "done", "goal": "g", "result_summary": "All checks passed."},
    })
    r = client.post(f"/api/sessions/{me}/subscriptions", json={"target": done, "want": "terminal"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["already_settled"] is True and body["status"] == "done"
    assert body["result_summary"] == "All checks passed."
    assert _subscribers(done) == []  # 不登记:结果已直接带回
    assert _member(client, me, done) is None


def test_subscribe_rejects_invalid_targets(client, create_session):
    me = create_session([], title="Boss")
    channel = create_session([], title="DingTalk chat")
    _session_meta_patch("default", channel, {"type": "channel-dingtalk"})

    for body in ({"target": me}, {"target": "no-such-session"}, {"target": channel}):
        r = client.post(f"/api/sessions/{me}/subscriptions", json=body)
        assert r.status_code == 400, body
        assert _error(r)["ok"] is False
    assert client.post(f"/api/sessions/{me}/subscriptions", json={"target": "x", "want": "bogus"}).status_code == 400
    assert client.get(f"/api/sessions/{me}/linked").json()["members"] == []


def test_linked_report_json_matches_panel_contract(client, create_session):
    """前端 apps/web/src/lib/api/sessions.ts 的 SessionRelation / LinkedReport 逐键对齐。
    后端加键前端可以忽略，少键/改名则面板行直接失效——这里钉住最小契约。"""
    me = create_session([], title="Boss")
    target = create_session([], title="Worker")
    r = client.post(f"/api/sessions/{me}/subscriptions", json={"target": target, "want": "digest"})
    assert set(r.json()) == {"ok", "watched", "status", "want"}

    body = client.get(f"/api/sessions/{me}/linked").json()
    assert {"ok", "relations", "members", "incoming", "live"} <= set(body)
    (row,) = body["relations"]
    assert set(row) == {
        "id", "title", "type", "subscriptions", "live_status", "updated", "terminal",
        "watching", "watching_me", "assigned", "assigned_me", "incoming_subscriptions",
        "state", "stale_watch", "readonly", "actions",
    }, set(row)
    assert row["state"] in ("available", "unavailable", "missing")
    assert row["live_status"] in (
        "working", "waiting", "idle", "done", "failed", "stopped", "stale", "unknown", "missing"
    )
    assert set(row["actions"]) <= {"watching", "watching_me", "assigned", "assigned_me", "orphan"}
    assert [(s["want"], set(s)) for s in row["subscriptions"]] == [("digest", {"want", "since"})]
    assert body["live"] == sum(
        1 for m in body["members"] if m["live_status"] in ("working", "waiting")
    )

