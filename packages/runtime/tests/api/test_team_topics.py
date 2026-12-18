"""团队空间 v1.3 回归（docs/agent-product-review P08–P09 / P14-09，技术方案 §7）。

验收矩阵对应：

* P08-01 移除成员只删成员关系，原 Agent / 另一群 / 个人历史不动，署名墓碑保留
* P08-02 同身份多实例精确寻址：只投指定 instance_id；话题间工作记录隔离
* P08-03 话题成员会话独立目录默认空；挂载必须明确写给成员且不跨话题（跨群隐私留集成）
* P09-01 点名模式：无目标仅公告；文本里的 @instance / 引用不投递
* P09-02 主持 / 自由 / 旧群路由；主持人缺席不静默换人
* P09-03 同一动作键重复请求实际投递一次；同键不同正文拒绝；预算不重复扣；
  failed 同键重放不自动再执行，显式重试 = 新动作键 + retry_of 关联旧记录
* P09-04 多人部分失败逐人回执；blocked 零投递；stalled 零自动重发
* P09-05 停止后零新执行、迟到结果只落记录、续开不重放
* P14-09 团队成员派子任务：沿用成员角色模型覆盖 + 受团队收紧项限制

全部走隔离 GINNO_HOME + fake model，不触发真实外发。
"""

from __future__ import annotations

import json

import pytest

from ginno_runtime import server_shared
from ginno_runtime.teams import deliver as team_deliver
from ginno_runtime.teams import lifecycle, route, store as team_store
from ginno_runtime.teams import topics as team_topics

pytestmark = pytest.mark.api


def _model(*texts):
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    return ScriptedChatModel(scripts=[script(text=t) for t in texts])


def _create_team(client, name="研发群", mode="", **kw):
    r = client.post("/api/teams", json={"name": name, "project_slug": "default", "mode": mode, **kw})
    data = r.json()
    assert r.status_code == 200 and data.get("ok"), data
    return data["team"]


def _add(client, team_id, agent_id="dev", display_name="", **kw):
    r = client.post(f"/api/teams/{team_id}/members",
                    json={"agent_id": agent_id, "display_name": display_name, **kw})
    data = r.json()
    assert r.status_code == 200 and data.get("ok"), data
    return data["member"]


def _topic(client, team_id, title="话题一"):
    r = client.post(f"/api/teams/{team_id}/topics", json={"title": title})
    data = r.json()
    assert r.status_code == 200 and data.get("ok"), data
    return data["topic"]


@pytest.fixture
def no_turn(monkeypatch):
    """把「起成员 turn」换成记录器：断言的是投递次数，不跑真模型。"""
    calls: list[tuple] = []

    async def fake_turn(team_id, instance_id, text, *a, **k):
        member = team_store.get_member(team_id, instance_id)
        sid = member["session_id"]
        if k.get("topic_id") and k["topic_id"] != "main":
            tp = team_store.get_topic(team_store.get_team(team_id), k["topic_id"]) or {}
            sid = (tp.get("member_sessions") or {}).get(instance_id, {}).get("active_sid") or sid
        calls.append((instance_id, sid, text))
        server_shared._RUNNING_TURNS[sid] = "t-fake"
        server_shared.notify_turn_started(sid)
        server_shared._RUNNING_TURNS.pop(sid, None)
        team_deliver._release(team_id, instance_id)

    from ginno_runtime.api import sessions as sessions_api

    monkeypatch.setattr(team_deliver, "_run_member_turn", fake_turn)
    monkeypatch.setattr(team_deliver, "_ACK_TIMEOUT_S", 0.2)
    monkeypatch.setattr(
        sessions_api, "_ensure_session",
        lambda sid: {"graph": object(), "agent_id": "dev", "project_slug": "default"},
    )
    yield calls
    team_deliver._QUEUES.clear()
    team_deliver._STARTING.clear()


# --------------------------------------------------------------------------- #
# P08-01 团队引用与移除
# --------------------------------------------------------------------------- #
def test_p08_01_remove_member_keeps_agent_and_other_team(client, patch_build_model):
    from ginno_runtime.agents.registry import get_agent

    patch_build_model(_model("unused"))
    t1 = _create_team(client, "研发群")
    t2 = _create_team(client, "行业群")
    m1 = _add(client, t1["id"], "research", "研究员甲")
    m2 = _add(client, t2["id"], "research", "研究员乙")
    sid1 = m1["session_id"]

    r = client.delete(f"/api/teams/{t1['id']}/members/{m1['instance_id']}")
    assert r.json()["ok"] is True

    # 原 Agent 没被删、没有被重复创建；另一个群与个人历史保留。
    assert get_agent("research") is not None
    assert team_store.get_member(t2["id"], m2["instance_id"]) is not None
    from ginno_runtime.session_meta import _find_meta

    assert _find_meta(sid1) is None  # 被移出群的成员**会话**按既有语义级联删
    # 署名墓碑：历史消息的 instance_id 仍可解析到原身份。
    team = client.get(f"/api/teams/{t1['id']}").json()["team"]
    departed = {d["instance_id"] for d in team["departed"]}
    assert m1["instance_id"] in departed
    assert {d["agent_id"] for d in team["departed"]} == {"research"}
    # 被移除的实例不再是寻址目标。
    assert route.route_targets(team, [m1["instance_id"]]) == []


# --------------------------------------------------------------------------- #
# P08-02 同身份多实例
# --------------------------------------------------------------------------- #
def test_p08_02_multi_instance_addressed_by_instance_id(client, ws_conv, patch_build_model, no_turn):
    patch_build_model(_model("unused"))
    team = _create_team(client, "研发群")
    first = _add(client, team["id"], "research", "研究员一")
    second = _add(client, team["id"], "research", "研究员二")
    assert first["agent_id"] == second["agent_id"] == "research"
    # 候选 / 署名标签：昵称 + 短 ID，可区分。
    rows = client.get(f"/api/teams/{team['id']}").json()["team"]["member_rows"]
    labels = {r["instance_id"]: r["label"] for r in rows}
    assert "研究员一 ·" in labels[first["instance_id"]]
    assert "研究员二 ·" in labels[second["instance_id"]]
    assert labels[first["instance_id"]] != labels[second["instance_id"]]

    tp = _topic(client, team["id"], "话题一")
    with ws_conv(tp["main_session_id"]) as conv:
        conv.send({"type": "invoke", "turn_id": "t1", "message": "查一下竞品",
                   "mentions": [{"kind": "instance", "id": second["instance_id"]}]})
        events = conv.recv_until("message.end", "error")
        assert events[-1]["event"] == "message.end"
    delivered = [e for e in events if e["event"] == "team.delivered"]
    assert len(delivered) == 1 and delivered[0]["instance_id"] == second["instance_id"]
    # 只向指定 instance_id 和目标 sid 投递 1 次；实例一 0 次。
    assert [(c[0]) for c in no_turn] == [second["instance_id"]]
    team_now = team_store.get_team(team["id"])
    tp_now = team_store.get_topic(team_now, tp["topic_id"])
    target_sid = tp_now["member_sessions"][second["instance_id"]]["active_sid"]
    assert no_turn[0][1] == target_sid != second["session_id"]

    # 话题二无话题一工作记录；其成员会话按需创建，不是话题一的那条。
    tp2 = _topic(client, team["id"], "话题二")
    d2 = client.get(f"/api/teams/{team['id']}/topics/{tp2['topic_id']}/deliveries").json()["deliveries"]
    assert d2 == []
    tp2_now = team_store.get_topic(team_store.get_team(team["id"]), tp2["topic_id"])
    assert tp2_now["member_sessions"] == {}
    # 话题一的投递台账恰好一条，指向实例二。
    d1 = client.get(f"/api/teams/{team['id']}/topics/{tp['topic_id']}/deliveries").json()["deliveries"]
    assert [(x["target_instance"], x["state"], x["topic_id"]) for x in d1] == [
        (second["instance_id"], "delivered", tp["topic_id"])]
    assert d1[0]["target_label"].startswith("研究员二 ·")
    # 老 API 不带 topic → 默认话题，落成员的默认会话（旧群行为）。
    r = client.post(f"/api/teams/{team['id']}/deliver",
                    json={"instance_id": first["instance_id"], "text": "旧路径"})
    assert r.status_code == 200, r.text
    assert r.json()["receipt"] == "delivered" and r.json()["topic_id"] == "main"
    assert no_turn[-1][1] == first["session_id"]


def test_p08_02_instance_mention_only_in_own_plaza(client, patch_build_model, no_turn):
    """跨群 / 非广场不可按 instance 寻址；agent 点名仍解析到首个实例。"""
    from ginno_runtime.commands.resolver import resolve_mentions

    patch_build_model(_model("unused"))
    t1 = _create_team(client, "研发群")
    t2 = _create_team(client, "行业群")
    a = _add(client, t1["id"], "research", "研究员一")
    _add(client, t1["id"], "research", "研究员二")
    _add(client, t2["id"], "research", "研究员丙")

    resolved, _ = resolve_mentions([{"kind": "instance", "id": a["instance_id"]}],
                                   "hi", "default", cur_session_id=t2["main_session_id"])
    assert resolved == []
    # 文本里的 @instance: / 引用里的 @ 不解析（结构化列表才是唯一通道）。
    resolved, _ = resolve_mentions([{"kind": "agent", "id": "research"}],
                                   "引用：@instance:ai_x 只是一段粘贴文本", "default",
                                   cur_session_id=t1["main_session_id"])
    assert [r["kind"] for r in resolved] == ["agent"]


# --------------------------------------------------------------------------- #
# P09-01 / P09-02 路由与模式
# --------------------------------------------------------------------------- #
def test_p09_route_modes(client, patch_build_model):
    patch_build_model(_model("unused"))
    team = _create_team(client, "研发群", mode="mention")
    a = _add(client, team["id"], "dev", "开发")
    b = _add(client, team["id"], "research", "研究", role="leader")
    tid = team["id"]

    # 点名：无目标 = 公告（零调用）；有目标 = 只投被点名的。
    assert route.route_targets(team_store.get_team(tid)) == []
    assert route.route_targets(team_store.get_team(tid), [a["instance_id"]]) == [a["instance_id"]]
    # 主持：无目标交给主持人（负责人）；显式改选主持人后跟随新主持人。
    assert client.patch(f"/api/teams/{tid}", json={"mode": "moderator"}).json()["ok"]
    assert route.route_targets(team_store.get_team(tid)) == [b["instance_id"]]
    assert client.patch(f"/api/teams/{tid}", json={"moderator_instance_id": a["instance_id"]}).json()["ok"]
    assert route.route_targets(team_store.get_team(tid)) == [a["instance_id"]]
    # 主持人被移除：指针清空，回落到负责人（负责人是缺省主持人）。
    assert client.delete(f"/api/teams/{tid}/members/{a['instance_id']}").json()["ok"]
    assert team_store.get_team(tid).get("moderator_instance_id") in ("", None)
    assert route.route_targets(team_store.get_team(tid)) == [b["instance_id"]]
    # 主持人也缺席（负责人降级）→ 空：调用方提示改选，不静默换人。
    client.patch(f"/api/teams/{tid}/members/{b['instance_id']}", json={"role": "member"})
    assert route.route_targets(team_store.get_team(tid)) == []
    # 自由：有主持人交给主持人；没有主持人**不广播**（只给建议，见下方专项用例）。
    assert client.patch(f"/api/teams/{tid}", json={"mode": "free"}).json()["ok"]
    # 无主持人：零目标 + free_suggest（不再广播全部成员）。
    assert route.resolve_route(team_store.get_team(tid), "x")["reason"] == "free_suggest"
    assert client.patch(f"/api/teams/{tid}/members/{b['instance_id']}", json={"role": "leader"}).json()["ok"]
    assert route.route_targets(team_store.get_team(tid)) == [b["instance_id"]]
    # 非法模式 422；主持人必须是编制里的实例。
    assert client.patch(f"/api/teams/{tid}", json={"mode": "chaos"}).status_code == 422
    assert client.patch(f"/api/teams/{tid}", json={"moderator_instance_id": "ai_ghost"}).json()["ok"]
    assert team_store.get_team(tid).get("moderator_instance_id") != "ai_ghost"


def test_p09_legacy_group_route_unchanged(client, patch_build_model):
    """旧群（无 mode）：负责人路由 / 无负责人广播 / 空团队空数组，逐字不变。"""
    patch_build_model(_model("unused"))
    team = _create_team(client, "旧群")
    tid = team["id"]
    assert route.route_targets(team_store.get_team(tid)) == []
    a = _add(client, tid, "dev", "开发")
    b = _add(client, tid, "research", "研究")
    # 无负责人 → 广播
    assert route.route_targets(team_store.get_team(tid)) == [a["instance_id"], b["instance_id"]]
    client.patch(f"/api/teams/{tid}/members/{a['instance_id']}", json={"role": "leader"})
    assert route.route_targets(team_store.get_team(tid)) == [a["instance_id"]]
    # 旧群成员不拿成员工具（成员互通不开放）。
    from ginno_runtime.tools.team import build_team_tools

    assert build_team_tools(b["session_id"]) == []
    # 新模式群的非领队成员拿「名单 + 结构化点名」，旧群不变。
    client.patch(f"/api/teams/{tid}", json={"mode": "mention"})
    names = {t.name for t in build_team_tools(b["session_id"])}
    assert names == {"list_members", "send_to_member"}


def test_p09_01_mention_mode_announcement_zero_calls(client, ws_conv, patch_build_model, no_turn):
    patch_build_model(_model("unused"))
    team = _create_team(client, "研发群", mode="mention")
    a = _add(client, team["id"], "dev", "开发")
    sid = team["main_session_id"]
    with ws_conv(sid) as conv:
        conv.send({"type": "invoke", "turn_id": "ann", "message": "今晚发版，请知悉"})
        events = conv.recv_until("message.end", "error")
        assert events[-1]["event"] == "message.end"
        assert not [e for e in events if e["event"] == "team.delivered"]
    assert no_turn == []
    # 公告落公共流（重载可见）。
    rows = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    assert [r["role"] for r in rows] == ["user"]
    with ws_conv(sid) as conv:
        conv.send({"type": "invoke", "turn_id": "m1", "message": "看看这个 @research 只是文本",
                   "mentions": [{"kind": "instance", "id": a["instance_id"]}]})
        events = conv.recv_until("message.end", "error")
        assert len([e for e in events if e["event"] == "team.delivered"]) == 1
    assert [c[0] for c in no_turn] == [a["instance_id"]]


# --------------------------------------------------------------------------- #
# P09-03 去重与预算
# --------------------------------------------------------------------------- #
def test_p09_03_same_action_key_delivers_once(client, patch_build_model, no_turn):
    patch_build_model(_model("unused"))
    team = _create_team(client, "研发群", mode="mention")
    a = _add(client, team["id"], "dev", "开发")
    body = {"instance_id": a["instance_id"], "text": "盘点依赖", "action_key": "k1"}
    r1 = client.post(f"/api/teams/{team['id']}/deliver", json=body).json()
    r2 = client.post(f"/api/teams/{team['id']}/deliver", json=body).json()
    assert r1["receipt"] == "delivered" and r1["delivery_id"]
    assert r2["replay"] is True and r2["delivery_id"] == r1["delivery_id"]
    assert len(no_turn) == 1
    tp = team_store.get_topic(team_store.get_team(team["id"]), "main")
    assert tp["budget"]["used"] == 1  # 重放不另扣预算
    # 同键不同正文 → 409，不投递。
    r3 = client.post(f"/api/teams/{team['id']}/deliver", json={**body, "text": "换个内容"})
    assert r3.status_code == 409 and r3.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(no_turn) == 1
    d = client.get(f"/api/teams/{team['id']}/topics/main/deliveries").json()["deliveries"]
    assert len(d) == 1 and d[0]["state"] == "delivered"


def test_p09_budget_and_hop_pause_discussion(client, patch_build_model, no_turn):
    patch_build_model(_model("unused"))
    team = _create_team(client, "研发群", mode="free")
    a = _add(client, team["id"], "dev", "开发")
    tid = team["id"]
    for i in range(team_store.DEFAULT_MAX_RESPONSES):
        r = client.post(f"/api/teams/{tid}/deliver",
                        json={"instance_id": a["instance_id"], "text": f"第{i}次"}).json()
        assert r["receipt"] == "delivered", r
    r = client.post(f"/api/teams/{tid}/deliver", json={"instance_id": a["instance_id"], "text": "第7次"}).json()
    assert r["receipt"] == "failed" and r["reason"] == "budget_exhausted"
    tp = team_store.get_topic(team_store.get_team(tid), "main")
    assert tp["state"] == "paused" and tp["paused_reason"] == "budget_exhausted"
    assert len(no_turn) == 6
    # 暂停期间零投递；续开后新一代 + 预算重置，再投递才执行。
    r = client.post(f"/api/teams/{tid}/deliver", json={"instance_id": a["instance_id"], "text": "暂停中"}).json()
    assert r["reason"] == "paused" and len(no_turn) == 6
    gen0 = tp["generation"]
    resumed = client.post(f"/api/teams/{tid}/topics/main/resume").json()
    assert resumed["ok"] and resumed["topic"]["generation"] == gen0 + 1
    assert resumed["topic"]["budget"]["used"] == 0 and resumed["topic"]["state"] == "active"
    assert len(no_turn) == 6  # 续开不重放
    r = client.post(f"/api/teams/{tid}/deliver", json={"instance_id": a["instance_id"], "text": "续开后"}).json()
    assert r["receipt"] == "delivered" and len(no_turn) == 7
    # hop 超深度直接拒绝（成员转发时按根消息计深度）。
    rr = team_topics.reserve(tid, "main", a["instance_id"], body="deep", action_key="deep-1", sender="u", hop=4)
    assert rr["ok"] is False and rr["reason"] == "hop_exhausted"
    assert len(no_turn) == 7


# --------------------------------------------------------------------------- #
# P09-04 多人部分失败
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_p09_04_partial_failure_per_member(seeded_home, monkeypatch):
    """三名成员：正常 / 等待审批 / 回执缺失。逐人回执，blocked 零投递，
    stalled 零自动重发，预算只记真正跑过的。"""
    t = team_store.create_team(name="三人组", project_slug="default", main_session_id="main-s")
    ok = team_store.add_member(t["id"], "dev", "s-ok", display_name="正常")
    blocked = team_store.add_member(t["id"], "writer", "s-blocked", display_name="审批")
    stalled = team_store.add_member(t["id"], "research", "s-stalled", display_name="缺失")
    team_store.update_team(t["id"], {"mode": "mention"})
    from ginno_runtime.api import sessions as sessions_api

    monkeypatch.setattr(sessions_api, "_ensure_session",
                        lambda sid: {"graph": object(), "agent_id": "dev", "project_slug": "default"})
    monkeypatch.setattr(team_deliver, "_ACK_TIMEOUT_S", 0.05)
    started: list[str] = []

    async def fake_turn(team_id, instance_id, text, *a, **k):
        started.append(instance_id)
        if instance_id == stalled["instance_id"]:
            return  # 永不登记 → ack 超时 → stalled（发了但没进 working）
        sid = team_store.get_member(team_id, instance_id)["session_id"]
        server_shared._RUNNING_TURNS[sid] = "t"
        server_shared.notify_turn_started(sid)
        server_shared._RUNNING_TURNS.pop(sid, None)
        team_deliver._release(team_id, instance_id)

    monkeypatch.setattr(team_deliver, "_run_member_turn", fake_turn)
    server_shared._PENDING_RESUME.add("s-blocked")
    server_shared._PENDING_KIND["s-blocked"] = "permission"
    try:
        out = await team_topics.send_to_member(
            "main-s", [ok["instance_id"], blocked["instance_id"], stalled["instance_id"]], "都看一下")
        # 发件人必须是成员实例：广场主会话不能冒充成员发件。
        assert out["ok"] is False and out["reason"] == "not_a_member"

        # 由「正常」成员转发（自由模式下成员可主动发起）。
        team_store.update_team(t["id"], {"mode": "free"})
        out = await team_topics.send_to_member(
            "s-ok", [ok["instance_id"], blocked["instance_id"], stalled["instance_id"]], "都看一下")
        by = {r["target_instance"]: r for r in out["results"]}
        assert by[ok["instance_id"]]["reason"] == "self_trigger"        # 不自触发
        assert by[blocked["instance_id"]]["receipt"] == "failed"
        assert by[blocked["instance_id"]]["reason"] == "agent_blocked"  # 阻塞者实际投递 0 次
        assert by[stalled["instance_id"]]["receipt"] == "stalled"
        assert started.count(blocked["instance_id"]) == 0
        assert started.count(stalled["instance_id"]) == 1
        # stalled：同键重放返回原回执，自动重发 0 次（断线重连 / 客户端重试）。
        r1 = await team_topics.deliver_tracked(t["id"], "main", stalled["instance_id"], "都看一下",
                                                action_key="k-stalled")
        assert r1["receipt"] == "stalled"
        assert started.count(stalled["instance_id"]) == 2
        r2 = await team_topics.deliver_tracked(t["id"], "main", stalled["instance_id"], "都看一下",
                                                action_key="k-stalled")
        assert r2.get("replay") is True and r2["delivery_id"] == r1["delivery_id"]
        assert started.count(stalled["instance_id"]) == 2
        # 补回执：凭证补齐只更新原记录，不新建投递。
        did = by[stalled["instance_id"]]["delivery_id"]
        team_topics.finalize(t["id"], did, "delivered", evidence_id="ckpt:42")
        d = [x for x in team_topics.deliveries_view(team_store.get_team(t["id"])) if x["delivery_id"] == did]
        assert len(d) == 1 and d[0]["state"] == "delivered" and d[0]["evidence_id"] == "ckpt:42"
        # 预算：self/blocked 不计；stalled（可能已生效）计 1。
        tp = team_store.get_topic(team_store.get_team(t["id"]), "main")
        assert tp["budget"]["used"] == 2  # 两次 stalled 各记一次；self / blocked 不计
    finally:
        server_shared._PENDING_RESUME.discard("s-blocked")
        server_shared._PENDING_KIND.pop("s-blocked", None)


# --------------------------------------------------------------------------- #
# P09-05 停止与迟到结果
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_p09_05_stop_boundary(patch_build_model, isolated_home, monkeypatch):
    """一条执行中 + 一条排队转发：停止后待派发撤销、新增调用 0、迟到结果只
    落记录、续开不重放。"""
    from ginno_runtime.api.sessions import CreateSessionRequest, create_session
    from ginno_runtime.api import teams as teams_api

    patch_build_model(_model("迟到结果正文-不应进公共流", "unused", "unused", "unused"))
    main = await create_session(CreateSessionRequest(project_slug="default", workspace="", title="👥 研发群", type="team"))
    created = await teams_api.create_team_endpoint(
        teams_api.CreateTeamRequest(name="研发群", project_slug="default", main_session_id=main["id"], mode="free"))
    team = created["team"]
    tid = team["id"]
    a = (await teams_api.add_member_endpoint(tid, teams_api.AddMemberRequest(agent_id="dev", display_name="开发")))["member"]
    b = (await teams_api.add_member_endpoint(tid, teams_api.AddMemberRequest(agent_id="writer", display_name="写作")))["member"]

    started: list[str] = []

    async def fake_turn(team_id, instance_id, text, *a_, **k):
        started.append(instance_id)
        sid = team_store.get_member(team_id, instance_id)["session_id"]
        server_shared._RUNNING_TURNS[sid] = "t"
        server_shared.notify_turn_started(sid)
        server_shared._RUNNING_TURNS.pop(sid, None)
        team_deliver._release(team_id, instance_id)

    monkeypatch.setattr(team_deliver, "_run_member_turn", fake_turn)
    monkeypatch.setattr(team_deliver, "_ACK_TIMEOUT_S", 0.2)
    monkeypatch.setenv("GINNO_TEAM_MAX_CONCURRENT", "1")
    # 成员 a 的「迟到产出」：真 turn 由 _run_managed_turn 写 checkpoint，这里直接给正文。
    async def _late(slug, sid, team_id=""):
        return "迟到结果正文-不应进公共流" if sid == a["session_id"] else ""

    monkeypatch.setattr(team_deliver, "_final_text", _late)
    try:
        r1 = await team_topics.deliver_tracked(tid, "main", a["instance_id"], "第一条", action_key="d1")
        assert r1["receipt"] == "delivered" and started == [a["instance_id"]]
        # a 仍在途（手动登记活 turn + 停止信号，真 turn 由 _run_managed_turn 登记），
        # b 的投递进并发闸队列。
        import asyncio

        server_shared._RUNNING_TURNS[a["session_id"]] = "t-a"
        server_shared._TURN_STOP[a["session_id"]] = asyncio.Event()
        r2 = await team_topics.deliver_tracked(tid, "main", b["instance_id"], "排队的转发", action_key="d2")
        assert r2["receipt"] == "delivered" and r2["channel"] == "queue" and started == [a["instance_id"]]

        stopped = await teams_api.stop_topic_endpoint(tid, "main")
        assert stopped["ok"] and stopped["topic"]["state"] == "stopped" and stopped["queue_cancelled"] == 1
        gen = stopped["topic"]["generation"]
        # 在途：请求取消（与用户 ⏹ 同一协作式停止信号）。
        assert server_shared._TURN_STOP[a["session_id"]].is_set()
        # 停止后：API 投递 / 成员转发 / 广场发送全部零投递。
        r = await team_topics.deliver_tracked(tid, "main", b["instance_id"], "停", action_key="d3")
        assert r["receipt"] == "failed" and r["reason"] == "topic_stopped"
        r = await team_topics.send_to_member(a["session_id"], [b["instance_id"]], "停后转发")
        assert r["ok"] is False and r["results"][0]["reason"] == "topic_stopped"
        assert started == [a["instance_id"]]
        # 停止幂等。
        again = await teams_api.stop_topic_endpoint(tid, "main")
        assert again["topic"]["generation"] == gen

        # a 的 turn 迟到结束：只落记录 + 公共流一条停止标记，正文不进公共流。
        server_shared._RUNNING_TURNS.pop(a["session_id"], None)
        await lifecycle.on_turn_settled(a["session_id"], "")
        d = team_topics.deliveries_view(team_store.get_team(tid), "main")
        states = sorted(x["state"] for x in d)
        assert states == ["stopped", "stopped"], d  # 排队撤销 / 在途迟到（停后拒绝的不进台账）
        late = next(x for x in d if x.get("late_result") is not None)
        assert "迟到结果正文" in late["late_result"]
        assert started == [a["instance_id"]]  # 停止后新增调用 0
        from ginno_runtime.checkpointer import FileCheckpointer

        ck = FileCheckpointer("default").get_tuple({"configurable": {"thread_id": main["id"]}})
        msgs = (ck.checkpoint or {}).get("channel_values", {}).get("messages") or []
        texts = " ".join(str(m.content) for m in msgs)
        assert "迟到结果正文" not in texts and msgs, "公共流不得出现迟到正文"
        replies = [m for m in msgs if (m.additional_kwargs or {}).get("ginno_team_reply")]
        assert len(replies) == 1 and replies[0].additional_kwargs["ginno_team_reply"]["stopped"] is True
        # 成员不置 done / 未读。
        assert not team_store.get_member(tid, a["instance_id"]).get("last_completed")

        # 续开：新一代 + 预算重置；不重放被撤销的排队投递（队列已空）。
        resumed = await teams_api.resume_topic_endpoint(tid, "main")
        assert resumed["topic"]["generation"] == gen + 1 and resumed["topic"]["budget"]["used"] == 0
        await team_deliver._drain_queue(tid)
        assert started == [a["instance_id"]]
    finally:
        server_shared._RUNNING_TURNS.pop(a["session_id"], None)
        server_shared._TURN_STOP.pop(a["session_id"], None)
        team_deliver._QUEUES.clear()


# --------------------------------------------------------------------------- #
# P14-09 团队成员派子任务
# --------------------------------------------------------------------------- #
def test_p14_09_team_dispatch_uses_member_agent_and_limits(client, patch_build_model, isolated_home, monkeypatch):
    from ginno_runtime.subagent_scheduler import spawn as sched

    patch_build_model(_model("unused"))
    team = _create_team(client, "研发群", mode="mention")
    a = _add(client, team["id"], "research", "研究员", restrict_tools=["read_*", "grep_*"])
    # 群设置不复制模型 / 技能配置：成员条目只有昵称 / 职责 / 收紧项。
    m = team_store.get_member(team["id"], a["instance_id"])
    assert m["restrict_tools"] == ["grep_*", "read_*"] and m["agent_id"] == "research"
    # 群设置不复制模型 / 技能 / 个人记忆配置。
    assert not {"model", "provider", "skill_policy", "memory_policy"} & set(m)

    # 模型：成员对应智能体的按类型覆盖 → 同一解析器。
    from ginno_runtime.agents.registry import update_agent

    # 统一解析器会校验覆盖是否有效（供应商启用 + 模型在列）：给一份含 p1/M2 的供应商表。
    from ginno_runtime import providers as prov_mod

    _providers = {
        "p1": {"enabled": True, "name": "甲", "models": ["M1", "M2"], "default_model": "M1"},
    }
    _configs = [{"id": "p1", "name": "甲", "models": ["M1", "M2"]}]
    monkeypatch.setattr(prov_mod, "load_providers", lambda: _providers)
    monkeypatch.setattr(prov_mod, "load_configs", lambda *a, **k: _configs)
    monkeypatch.setattr(prov_mod, "get_config", lambda pid, *a, **k: next((c for c in _configs if c["id"] == pid), None))
    update_agent("research", {"subagent_models": {"researcher": {"provider": "p1", "model": "M2"}}})
    try:
        class _ST:
            name = "researcher"
            model = ""
            tools_allow = ["read_file", "grep_files", "write_file"]

        parent = {"agent_id": "research", "model_provider": "p1", "model_name": "M1"}
        (provider, model), source = sched.resolve_dispatch_model(parent, _ST)
        assert (provider, model, source) == ("p1", "M2", "agent")
        # 个人页同一角色派发同参 → 同结果（配置只属于 Agent，群不复制）。
        # 集成后派发与设置页预览共用 resolve_subagent_model（真实配置，不打桩）。
        (provider2, model2), source2 = sched.resolve_dispatch_model(
            {"agent_id": "research", "model_provider": "p1", "model_name": "M1"}, _ST)
        assert (provider2, model2, source2) == ("p1", "M2", "agent")
        # 另一群 / 另一角色互不影响。
        (provider3, model3), _ = sched.resolve_dispatch_model({"agent_id": "dev", "model_provider": "p1", "model_name": "M1"}, _ST)
        assert (provider3, model3) == ("p1", "M1")
    finally:
        update_agent("research", {"subagent_models": {}})

    # 工具上限：类型白名单 ∩ 成员收紧项；求交为空 → 拒绝（空集不被当成全部）。
    limits = sched._team_member_limits(a["session_id"])
    assert limits["restrict_tools"] == ["grep_*", "read_*"]
    allow, why = sched._intersect_tool_limits(["read_file", "grep_files", "write_file"], limits)
    assert allow == ["read_file", "grep_files"] and why == ""
    allow, why = sched._intersect_tool_limits(["write_file"], limits)
    assert allow == [] and why == "team_limits_empty_intersection"
    assert sched._intersect_tool_limits([], {}) == ([], "")
    allow, why = sched._intersect_tool_limits([], {"restrict_tools": ["read_*"]})
    assert allow == ["read_*"] and why == ""
    # 非成员会话零收紧。
    assert sched._team_member_limits("not-a-member") == {}
    # 成员 restrict_tools 不能经通用 PATCH 写入 agent_id（身份不可换）。
    r = client.patch(f"/api/teams/{team['id']}/members/{a['instance_id']}",
                     json={"agent_id": "dev", "duty": "负责调研", "restrict_tools": "not-a-list"})
    assert r.status_code == 422
    r = client.patch(f"/api/teams/{team['id']}/members/{a['instance_id']}",
                     json={"agent_id": "dev", "duty": "负责调研"})
    assert r.json()["ok"]
    m = team_store.get_member(team["id"], a["instance_id"])
    assert m["agent_id"] == "research" and m["duty"] == "负责调研"
    assert client.patch(f"/api/teams/{team['id']}/members/{a['instance_id']}",
                        json={"deny_tools": ["write_file"]}).json()["ok"]
    assert sched._team_member_limits(a["session_id"])["deny_tools"] == ["write_file"]


# --------------------------------------------------------------------------- #
# P09-03 补：failed 不因重放自动执行；显式重试关联旧记录
# --------------------------------------------------------------------------- #
def test_p09_03_failed_replay_does_not_reexecute_explicit_retry_links_old(
    client, patch_build_model, no_turn,
):
    patch_build_model(_model("unused"))
    team = _create_team(client, "研发群", mode="mention")
    a = _add(client, team["id"], "dev", "开发")
    tid = team["id"]
    body = {"instance_id": a["instance_id"], "text": "盘点依赖", "action_key": f"plaza:turn-1:{a['instance_id']}"}
    # 首次：成员在等待审批 → blocked 原子拒绝（确定没发）。
    server_shared._PENDING_RESUME.add(a["session_id"])
    server_shared._PENDING_KIND[a["session_id"]] = "permission"
    try:
        r1 = client.post(f"/api/teams/{tid}/deliver", json=body).json()
        assert r1["receipt"] == "failed" and r1["reason"] == "agent_blocked" and len(no_turn) == 0
    finally:
        server_shared._PENDING_RESUME.discard(a["session_id"])
    # 断线重放（同键同载荷）：阻塞已解除，**仍不得自动执行**——只回原回执 + retryable。
    r2 = client.post(f"/api/teams/{tid}/deliver", json=body).json()
    assert r2["replay"] is True and r2["delivery_id"] == r1["delivery_id"]
    assert r2["receipt"] == "failed" and r2["reason"] == "agent_blocked" and r2["retryable"] is True
    assert len(no_turn) == 0
    rows = client.get(f"/api/teams/{tid}/topics/main/deliveries").json()["deliveries"]
    assert len(rows) == 1 and rows[0]["state"] == "failed"
    assert "body" not in rows[0]  # 正文留档只在编制文件里，不随载荷外发

    # 显式重试：新动作键、新记录，retry_of / retried_by 互相关联；这次真正执行一次。
    rt = client.post(f"/api/teams/{tid}/deliveries/{r1['delivery_id']}/retry",
                     json={"request_id": "click-1"}).json()
    assert rt["receipt"] == "delivered" and len(no_turn) == 1
    assert rt["delivery_id"] != r1["delivery_id"] and rt["retry_of"] == r1["delivery_id"]
    rows = client.get(f"/api/teams/{tid}/topics/main/deliveries").json()["deliveries"]
    assert len(rows) == 2
    old = next(x for x in rows if x["delivery_id"] == r1["delivery_id"])
    new = next(x for x in rows if x["delivery_id"] == rt["delivery_id"])
    assert new["retry_of"] == old["delivery_id"] and old["retried_by"] == new["delivery_id"]
    assert new["state"] == "delivered" and old["state"] == "failed"
    team = team_store.get_team(tid)
    assert team_topics._retry_action_key(team, r1["delivery_id"], "click-1") in team["idempotency"]
    # 同一次点击的重放：同键 → 合并，不执行第二次。
    rt2 = client.post(f"/api/teams/{tid}/deliveries/{r1['delivery_id']}/retry",
                      json={"request_id": "click-1"}).json()
    assert rt2["replay"] is True and rt2["delivery_id"] == rt["delivery_id"] and len(no_turn) == 1
    # 已被成功重试接手 / 非 failed：拒绝重试。
    rt3 = client.post(f"/api/teams/{tid}/deliveries/{r1['delivery_id']}/retry",
                      json={"request_id": "click-2"}).json()
    assert rt3["receipt"] == "failed" and rt3["reason"] == "already_retried"
    rt4 = client.post(f"/api/teams/{tid}/deliveries/{rt['delivery_id']}/retry",
                      json={"request_id": "click-3"}).json()
    assert rt4["reason"] == "not_retryable" and len(no_turn) == 1


# --------------------------------------------------------------------------- #
# P09-02 补：自由模式无主持人不广播，按职责给可见建议
# --------------------------------------------------------------------------- #
def test_p09_02_free_mode_without_moderator_suggests_instead_of_broadcast(
    client, ws_conv, patch_build_model, no_turn,
):
    patch_build_model(_model("unused"))
    team = _create_team(client, "自由群", mode="free")
    legal = _add(client, team["id"], "legal", "法务", duty="合同审查 法务合规")
    fe = _add(client, team["id"], "dev", "前端", duty="前端开发 React")
    tid = team["id"]
    t_now = team_store.get_team(tid)
    # 路由：零目标；建议按职责相关度排序（合同 → 法务）。
    r = route.resolve_route(t_now, "帮忙审一下采购合同的付款条款")
    assert r["targets"] == [] and r["reason"] == "free_suggest"
    assert [x["instance_id"] for x in r["suggestions"]] == [legal["instance_id"], fe["instance_id"]]
    assert r["suggestions"][0]["duty"] == "合同审查 法务合规" and r["suggestions"][0]["score"] == 1  # 「合同」
    assert r["suggestions"][1]["score"] == 0
    # 英文职责词整词命中。
    r2 = route.resolve_route(t_now, "the React bundle is too large")
    assert r2["targets"] == [] and r2["suggestions"][0]["instance_id"] == fe["instance_id"]
    # 有主持人仍是主持人路由，无建议。
    assert client.patch(f"/api/teams/{tid}", json={"moderator_instance_id": fe["instance_id"]}).json()["ok"]
    r3 = route.resolve_route(team_store.get_team(tid), "合同")
    assert r3 == {"targets": [fe["instance_id"]], "suggestions": [], "reason": ""}
    assert client.patch(f"/api/teams/{tid}", json={"moderator_instance_id": ""}).json()["ok"]

    # 广场：无点名消息 → 零投递、零 team.delivered、一条带结构化建议的 notice，消息仍落公共流。
    sid = team["main_session_id"]
    with ws_conv(sid) as conv:
        conv.send({"type": "invoke", "turn_id": "f1", "message": "帮忙审一下采购合同的付款条款"})
        events = conv.recv_until("message.end", "error")
    assert not [e for e in events if e["event"] == "team.delivered"]
    assert len(no_turn) == 0
    notices = [e for e in events if e["event"] == "notice"]
    assert len(notices) == 1, events
    payload = notices[0]  # 事件字段平铺
    assert payload["kind"] == "free_suggest"
    assert [x["instance_id"] for x in payload["suggestions"]] == [legal["instance_id"], fe["instance_id"]]
    assert "法务" in payload["message"]
    rows = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    assert [x["role"] for x in rows] == ["user"]
    # 点名后照常投递一次。
    with ws_conv(sid) as conv:
        conv.send({"type": "invoke", "turn_id": "f2", "message": "审一下 @legal",
                   "mentions": [{"kind": "instance", "id": legal["instance_id"]}]})
        events = conv.recv_until("message.end", "error")
    assert [c[0] for c in no_turn] == [legal["instance_id"]]
    # 旧群（无 mode）无负责人仍广播——升级前行为不变。
    legacy = _create_team(client, "旧群")
    _add(client, legacy["id"], "dev", "开发")
    assert route.resolve_route(team_store.get_team(legacy["id"]), "x")["targets"]
    assert route.resolve_route(team_store.get_team(legacy["id"]), "x")["reason"] == ""


# --------------------------------------------------------------------------- #
# P08-03：话题成员会话独立目录默认空；挂载明确写给成员、不跨话题
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_p08_03_topic_session_independent_dir_and_explicit_mounts(isolated_home, patch_build_model):
    patch_build_model(_model("unused"))
    from ginno_runtime import context_folders as cf
    from ginno_runtime.api import teams as teams_api
    from ginno_runtime.api.sessions import CreateSessionRequest, create_session
    from ginno_runtime.session_meta import _find_meta

    home = isolated_home
    shared_dir = home / "team-ws"
    shared_dir.mkdir()
    main = await create_session(CreateSessionRequest(project_slug="default", workspace="", title="👥 群", type="team"))
    assert main.get("ok"), main
    (home / "docs").mkdir()
    folder = cf.add_folder(str(home / "docs"))
    await teams_api.create_team_endpoint(teams_api.CreateTeamRequest(
        name="群", project_slug="default", main_session_id=main["id"], mode="mention",
        workspace=str(shared_dir), context_folders=[folder["id"]]))
    team = team_store.list_teams()[0]
    tid = team["id"]
    assert team["shared_workspace"]["context_folders"] == [folder["id"]]
    a = (await teams_api.add_member_endpoint(tid, teams_api.AddMemberRequest(agent_id="dev", display_name="开发")))["member"]
    b = (await teams_api.add_member_endpoint(tid, teams_api.AddMemberRequest(agent_id="writer", display_name="写作")))["member"]

    tp = (await teams_api.create_topic_endpoint(tid, teams_api.TopicCreateRequest(title="Q1")))["topic"]
    assert tp["mounts"] == []
    topic_dir = shared_dir / "topics" / tp["topic_id"]
    assert tp["workspace"] == str(topic_dir) and topic_dir.is_dir()
    team = team_store.get_team(tid)

    # 默认话题（旧群兼容）：成员会话沿用团队共享目录 + 团队挂载。
    folders, primary = team_topics.member_context_folders(team, team_store.get_topic(team, "main"), a["instance_id"])
    assert folders == [folder["id"]] and primary is None
    assert team_topics.topic_workspace(team, team_store.get_topic(team, "main")) == str(shared_dir)
    # 新话题：默认空——不继承团队挂载，也不继承别的成员的。
    q1 = team_store.get_topic(team, tp["topic_id"])
    assert team_topics.topic_workspace(team, q1) == str(topic_dir)
    assert team_topics.member_context_folders(team, q1, a["instance_id"]) == ([], None)

    # 挂载校验：目录必须团队已授权；成员必须明确、在编；默认话题不能按话题挂。
    assert team_topics.set_topic_mounts(tid, tp["topic_id"], [{"folder": "nope", "instance_ids": [a["instance_id"]]}])["reason"] == "unknown_folder"
    assert team_topics.set_topic_mounts(tid, tp["topic_id"], [{"folder": folder["id"], "instance_ids": ["ai_ghost"]}])["reason"] == "unknown_member"
    assert team_topics.set_topic_mounts(tid, tp["topic_id"], [{"folder": folder["id"], "instance_ids": []}])["reason"] == "no_member"
    assert team_topics.set_topic_mounts(tid, "main", [{"folder": folder["id"], "instance_ids": [a["instance_id"]]}])["reason"] == "default_topic"
    r = await teams_api.patch_topic_endpoint(tid, tp["topic_id"], {"mounts": [{"folder": "nope", "instance_ids": [a["instance_id"]]}]})
    assert r.status_code == 422 and json.loads(r.body)["code"] == "INVALID_MOUNT"
    # 合法挂载只写给 a：a 的新会话带它，b 的新会话不带；默认话题不受影响。
    r = await teams_api.patch_topic_endpoint(tid, tp["topic_id"], {"mounts": [{"folder": folder["id"], "instance_ids": [a["instance_id"]]}]})
    assert r["ok"] and r["topic"]["mounts"] == [{"folder": folder["id"], "instance_ids": [a["instance_id"]]}]
    team = team_store.get_team(tid)
    q1 = team_store.get_topic(team, tp["topic_id"])
    assert team_topics.member_context_folders(team, q1, a["instance_id"]) == ([folder["id"]], None)
    assert team_topics.member_context_folders(team, q1, b["instance_id"]) == ([], None)
    assert team_topics.member_context_folders(team, team_store.get_topic(team, "main"), b["instance_id"]) == ([folder["id"]], None)

    # 真建会话：a 在 Q1 的会话只挂 [docs]；b 为空（会话文件目录本就各自独立，
    # create_session 不采用 req.workspace——这里断言的是授权面：context_folders）。
    # 话题目录默认空，建会话不往里写任何东西。成员默认会话不动。
    sid_a = await team_topics.ensure_topic_member_session(team, tp["topic_id"], a["instance_id"])
    sid_b = await team_topics.ensure_topic_member_session(team, tp["topic_id"], b["instance_id"])
    meta_a, meta_b = _find_meta(sid_a)[0], _find_meta(sid_b)[0]
    assert meta_a["context_folders"] == [folder["id"]]
    assert meta_b["context_folders"] == []
    # 已建会话也必须跟随话题撤销，重用同一成员会话不能保留旧授权。
    revoked = await teams_api.patch_topic_endpoint(tid, tp["topic_id"], {"mounts": []})
    assert revoked["ok"]
    refreshed = team_store.list_teams()[0]
    reused = await team_topics.ensure_topic_member_session(refreshed, tp["topic_id"], a["instance_id"])
    assert reused == sid_a
    assert _find_meta(reused)[0]["context_folders"] == []
    assert meta_a["workspace"] != meta_b["workspace"]  # 各自独立的会话文件目录
    assert list(topic_dir.iterdir()) == []
    assert meta_a["parent_session_id"] == tp["main_session_id"]
    assert meta_a["type"] == "team-member"
    assert team_store.get_member(tid, a["instance_id"])["session_id"] == a["session_id"]
    # 升级前建的话题（无 workspace 字段）→ 现算独立目录，不回落团队共享目录。
    q1.pop("workspace")
    assert team_topics.topic_workspace(team, q1) == str(topic_dir)


async def test_p08_04_topic_mount_revoke_tightens_existing_sessions(isolated_home, patch_build_model):
    """P08 撤销验证：话题挂载的授予/撤销对**已建**成员会话立即生效——内存
    （活跃 graph 的 context_dirs）、持久化（meta）与重启恢复三处一致；撤销后
    文件工具拒读被撤销目录，其它成员、其它话题、默认话题均不受影响。"""
    patch_build_model(_model("unused"))
    from ginno_runtime import context_folders as cf
    from ginno_runtime import server_shared
    from ginno_runtime.api import teams as teams_api
    from ginno_runtime.api.sessions import CreateSessionRequest, create_session
    from ginno_runtime.session_meta import _find_meta
    from ginno_runtime.tools import build_builtin_tools

    home = isolated_home
    (home / "ws").mkdir()
    (home / "docs").mkdir()
    (home / "docs" / "secret.txt").write_text("granted-content\n", encoding="utf-8")
    (home / "extra").mkdir()
    (home / "extra" / "note.txt").write_text("extra-content\n", encoding="utf-8")
    docs, extra = cf.add_folder(str(home / "docs")), cf.add_folder(str(home / "extra"))
    main = await create_session(CreateSessionRequest(project_slug="default", workspace="", title="👥 群", type="team"))
    await teams_api.create_team_endpoint(teams_api.CreateTeamRequest(
        name="群", project_slug="default", main_session_id=main["id"], mode="mention",
        workspace=str(home / "ws"), context_folders=[docs["id"], extra["id"]], primary_folder=docs["id"]))
    tid = team_store.list_teams()[0]["id"]
    a = (await teams_api.add_member_endpoint(tid, teams_api.AddMemberRequest(agent_id="dev", display_name="开发")))["member"]
    b = (await teams_api.add_member_endpoint(tid, teams_api.AddMemberRequest(agent_id="writer", display_name="写作")))["member"]
    q1 = (await teams_api.create_topic_endpoint(tid, teams_api.TopicCreateRequest(title="Q1")))["topic"]
    q2 = (await teams_api.create_topic_endpoint(tid, teams_api.TopicCreateRequest(title="Q2")))["topic"]
    aid, bid = a["instance_id"], b["instance_id"]

    def _reader(sid: str):
        """用该会话**当前**活跃 graph 的挂载集构建文件工具并读文件（与 turn
        层 build_all_tools(context_dirs=session.context_dirs) 同源）。"""
        s = server_shared._SESSIONS[sid]
        tool = next(t for t in build_builtin_tools(
            workspace=str(s.get("workspace") or ""), context_dirs=list(s.get("context_dirs") or []),
            primary_path=s.get("primary_path") or None, session_id=sid) if t.name == "read_file")
        return tool

    def _read(sid: str, path: str) -> str:
        return str(_reader(sid).func(path=path))

    async def _mount(topic_id: str, mounts: list[dict]) -> dict:
        r = await teams_api.patch_topic_endpoint(tid, topic_id, {"mounts": mounts})
        assert r.get("ok"), getattr(r, "body", None) and json.loads(r.body) or r
        return r
        return r

    # --- 授予：只写给 a@Q1；先建会话再授予，验证「既有会话」同步获得挂载。
    sid_a1 = await team_topics.ensure_topic_member_session(team_store.get_team(tid), q1["topic_id"], aid)
    sid_b1 = await team_topics.ensure_topic_member_session(team_store.get_team(tid), q1["topic_id"], bid)
    sid_a2 = await team_topics.ensure_topic_member_session(team_store.get_team(tid), q2["topic_id"], aid)
    assert _read(sid_a1, str(home / "docs" / "secret.txt")).startswith("[error]")
    r = await _mount(q1["topic_id"], [{"folder": docs["id"], "instance_ids": [aid]}])
    assert sorted(r["synced_sessions"]) == sorted([sid_a1, sid_b1])  # 本话题全部已登记会话都对账
    assert "granted-content" in _read(sid_a1, str(home / "docs" / "secret.txt"))
    assert _find_meta(sid_a1)[0]["context_folders"] == [docs["id"]]
    assert server_shared._SESSIONS[sid_a1]["context_folders"] == [docs["id"]]
    assert _read(sid_b1, str(home / "docs" / "secret.txt")).startswith("[error]")  # 未写给 b
    assert _read(sid_a2, str(home / "docs" / "secret.txt")).startswith("[error]")  # 不跨话题

    active_reader = _reader(sid_a1)
    old_path = str(home / "docs" / "secret.txt")
    assert "granted-content" in str(active_reader.func(path=old_path))

    # --- 撤销 docs、改授 extra：a 的同一会话立即拒读 docs、可读 extra；重用 sid 不变。
    r = await _mount(q1["topic_id"], [{"folder": extra["id"], "instance_ids": [aid]}])
    reused = await team_topics.ensure_topic_member_session(team_store.list_teams()[0], q1["topic_id"], aid)
    assert reused == sid_a1
    assert str(active_reader.func(path=old_path)).startswith("[error]")
    assert _read(sid_a1, str(home / "docs" / "secret.txt")).startswith("[error]")
    assert "extra-content" in _read(sid_a1, str(home / "extra" / "note.txt"))
    assert _find_meta(sid_a1)[0]["context_folders"] == [extra["id"]]
    assert _find_meta(sid_a1)[0]["primary_folder"] in ("", None)

    # --- 模拟重启：会话不再活跃，仅 meta 落盘；撤销后 meta 同步收紧，恢复时不会带回旧目录。
    server_shared._SESSIONS.pop(sid_a1, None)
    r = await _mount(q1["topic_id"], [])
    assert r["synced_sessions"] == [sid_a1] or sid_a1 in r["synced_sessions"]
    meta = _find_meta(sid_a1)[0]
    assert meta["context_folders"] == [] and meta["primary_folder"] in ("", None)
    # 旧缓存：即便内存/磁盘某处残留旧挂载，派发前对账也会收紧。
    slug = _find_meta(sid_a1)[1]
    from ginno_runtime.session_meta import _session_meta_patch
    _session_meta_patch(slug, sid_a1, {"context_folders": [docs["id"]], "primary_folder": docs["id"]})
    assert await team_topics.ensure_topic_member_session(team_store.list_teams()[0], q1["topic_id"], aid) == sid_a1
    assert _find_meta(sid_a1)[0]["context_folders"] == []

    # --- 其它成员 / 话题 / 默认话题全程不变。
    assert _find_meta(sid_b1)[0]["context_folders"] == []
    assert _find_meta(sid_a2)[0]["context_folders"] == []
    team = team_store.get_team(tid)
    assert team_topics.member_context_folders(team, team_store.get_topic(team, "main"), bid) == (
        [docs["id"], extra["id"]], docs["id"])  # 默认话题仍继承团队挂载（旧群兼容）
    assert team["shared_workspace"]["context_folders"] == [docs["id"], extra["id"]]
    assert cf.get_folder(docs["id"]) is not None  # 撤销的是话题授权，不删目录库条目
    tp1 = team_store.get_topic(team, q1["topic_id"])
    assert tp1["mounts"] == [] and (tp1.get("member_sessions") or {})[aid]["active_sid"] == sid_a1
