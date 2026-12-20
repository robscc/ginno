"""E2E: memory capture after a turn + refinery gates (capture flag, auto-draft)."""

from __future__ import annotations

import time

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.e2e


def _set_knowledge(**overrides) -> None:
    sp = paths.settings_path()
    settings = json.loads(sp.read_text()) if sp.exists() else {}
    settings["knowledge"] = {**(settings.get("knowledge") or {}), **overrides}
    sp.write_text(json.dumps(settings))


def test_capture_after_turn(client, create_session, ws_conv):
    """After a turn with text output the bound agent's PRIVATE pool holds the
    captured text — the global pool stays empty (P06: 私有采集零泄漏到全局)."""
    from ginno_runtime.memory import pool_count, read_pool

    sid = create_session([script(text="the assistant reply text")])
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")

    assert [e["content"] for e in read_pool("dev")] == ["the assistant reply text"]
    assert read_pool("dev")[0]["session_id"] == sid and read_pool("dev")[0]["scope"] == "agent"
    assert pool_count() == 0  # 全局池零写入
    assert client.get("/api/memory").json()["pool_count"] == 0
    # 私有池计数走私有接口
    assert client.get("/api/agents/dev/memories").json()["pool_entries"] == 1


def test_capture_disabled_skips_pool(client, create_session, ws_conv):
    """`capture: false` (revived dead config) stops pool capture entirely."""
    _set_knowledge(capture=False)
    sid = create_session([script(text="should not be captured")])
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")

    mem = client.get("/api/memory").json()
    assert mem["pool_count"] == 0


def test_auto_distill_at_threshold_produces_private_draft(client, create_session, ws_conv, monkeypatch):
    """A5b（P06 分区版）：绑定智能体的私有池到阈值 → 只在**该智能体**的待审区生成
    DRAFT，绝不进全局草稿队列、绝不静默写入任何 MEMORY.md。（先审策略；全自动下阈值路径不再起草，
    见下方回合循环用例。）"""
    import ginno_runtime.memory.agent_drafts as agent_drafts

    monkeypatch.setattr(agent_drafts, "MIN_DRAFT_SAMPLES", 1)  # 默认至少 3 条样本才起草原型
    _dev_policy(monkeypatch, capture="auto", write_target="review")   # 先审策略：阈值路径只起草
    _set_knowledge(auto_summarize=True, pool_flush_threshold=1)
    sid = create_session([script(text="turn one content")])
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")

    from ginno_runtime.memory import has_draft, read_pool
    from ginno_runtime.memory.agent_drafts import list_agent_drafts

    deadline = time.time() + 10
    while time.time() < deadline and not list_agent_drafts("dev", status="pending"):
        time.sleep(0.1)
    pending = list_agent_drafts("dev", status="pending")
    assert pending, "private auto-draft never appeared"
    assert pending[0]["source"] == "distill" and "turn one content" in pending[0]["text"]
    assert has_draft() is False  # 全局草稿队列零写入
    assert not paths.agent_memory_index_path("dev").exists() or "turn one content" not in paths.agent_memory_index_path("dev").read_text(encoding="utf-8")
    assert [e["content"] for e in read_pool("dev")] == ["turn one content"]  # 池保留到人工接受


def test_unresolvable_identity_turn_writes_nowhere(client, create_session, ws_conv):
    """P06：会话绑定的角色不存在（身份失效）→ 回合结束后任何池都是零写入。
    旧的「无身份落全局池」路径已收回：证据不足不采集。"""
    # 集成约束（P02-03/P03）：创建时显式目标不存在即 422，不再能「带幽灵身份建会话」；
    # 身份失效改为：绑定真实角色建会话 → 删除该角色（P03 只读，恢复后才能续聊）。
    sid = create_session([script(text="legacy global turn")], agent_id="writer")
    assert client.delete("/api/agents/writer").json()["ok"] is True
    assert client.patch(f"/api/sessions/{sid}", json={"agent_id": "dev"}).status_code == 409
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")
    assert client.get("/api/memory").json()["pool_count"] == 0
    from ginno_runtime.memory import read_pool

    assert read_pool() == [] and read_pool("dev") == [] and read_pool("writer") == []


def _team_turn(client, create_session, ws_conv, *, mode="native", reply="team member reply"):
    """建一个真实团队（主会话 type=team + writer 成员实例），在成员会话里跑一个回合。"""
    from ginno_runtime import paths
    from ginno_runtime.memory import read_pool
    from ginno_runtime.memory.store import agent_store

    # 成员会话由建队接口创建，沿用此刻装载的假模型脚本（回复正文 = reply）
    main_sid = create_session([script(text=reply)], agent_id="dev")
    team = client.post("/api/teams", json={"name": "Memory Isolation", "main_session_id": main_sid}).json()["team"]
    keep = agent_store("writer").create("SENTINEL-W writer private only", actor="user")
    member = client.post(f"/api/teams/{team['id']}/members", json={"agent_id": "writer"}).json()["member"]
    member_sid = member["session_id"]
    assert client.get(f"/api/sessions/{member_sid}").json()["type"] == "team-member"
    if mode != "native":
        assert client.patch(f"/api/sessions/{member_sid}", json={"memory_mode": mode}).status_code == 200
    with ws_conv(member_sid) as conv:
        conv.invoke("hello team")
        conv.recv_until("message.end", "error")
    usage = client.get(f"/api/sessions/{member_sid}/memory-usage").json()
    return {"team": team, "member": member, "member_sid": member_sid, "keep": keep, "usage": usage,
            "paths": paths, "read_pool": read_pool, "store": agent_store}


def test_team_member_turn_reads_no_private_and_only_writes_candidates(client, create_session, ws_conv):
    """P08 × P06：真实团队回合——真实提示清单无私有、recall 读不到、采集只落候选文件。"""
    r = _team_turn(client, create_session, ws_conv)
    paths, read_pool, team = r["paths"], r["read_pool"], r["team"]
    scope = r["usage"]["scope"]
    assert scope["team_id"] == team["id"] and scope["identity_ok"] and scope["capture_target"] == "team"
    assert scope["read_private"] is False and scope["read_global"] is True
    assert r["usage"]["entries"] == [] and {x["reason"] for x in r["usage"]["skipped"]} == {"team_private_off"}
    # 采集：只进该实例的候选文件；私有池 / 全局池 / notes / TEAM.md 零写入
    cand = paths.team_member_notes_dir(team["id"], r["member"]["instance_id"]) / "memory-candidates.jsonl"
    assert cand.exists() and "team member reply" in cand.read_text(encoding="utf-8")
    assert read_pool() == [] and read_pool("writer") == [] and read_pool("dev") == []
    assert not (cand.parent / "notes.md").exists() or "team member reply" not in (cand.parent / "notes.md").read_text(encoding="utf-8")
    assert not paths.team_md_path(team["id"]).exists()
    # 候选审核：不确认不能接受；确认后进实例 notes（不进 TEAM.md、不进任何记忆池）
    base = f"/api/teams/{team['id']}/memory-candidates"
    ids = [c["id"] for c in client.get(base).json()["candidates"]]
    assert len(ids) == 1
    assert client.post(f"{base}/review", json={"ids": ids, "action": "accept"}).status_code == 400
    assert client.post(f"{base}/review", json={"ids": ids, "action": "accept", "confirm": True}).json()["ok"]
    assert "- team member reply" in (cand.parent / "notes.md").read_text(encoding="utf-8")
    assert read_pool() == [] and read_pool("writer") == [] and client.get(base).json()["total"] == 0


def test_team_member_in_off_and_hindsight_modes_writes_nothing(client, create_session, ws_conv):
    @pytest.mark.parametrize("mode", ["off", "hindsight"])
    def _inner(mode):
        r = _team_turn(client, create_session, ws_conv, mode=mode, reply=f"{mode} reply")
        team, paths_ = r["team"], r["paths"]
        assert r["usage"]["scope"]["mode"] == mode and r["usage"]["entries"] == []
        assert not (paths_.team_member_notes_dir(team["id"], r["member"]["instance_id"]) / "memory-candidates.jsonl").exists()
        assert r["read_pool"]() == [] and r["read_pool"]("writer") == []
    _inner("off")
    _inner("hindsight")


def test_personal_turn_positive_control(client, create_session, ws_conv):
    """正向对照：同一 writer 在个人会话里——私有记忆进提示、回合进本人私有池。"""
    from ginno_runtime.memory import read_pool
    from ginno_runtime.memory.store import agent_store

    agent_store("writer").create("SENTINEL-W writer private only", actor="user")
    sid = create_session([script(text="personal reply")], agent_id="writer")
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")
    usage = client.get(f"/api/sessions/{sid}/memory-usage").json()
    assert usage["scope"]["team_id"] == "" and usage["scope"]["read_private"] is True
    assert [e["text"] for e in usage["entries"]] == ["SENTINEL-W writer private only"]  # 真实入选清单
    assert [e["content"] for e in read_pool("writer")] == ["personal reply"] and read_pool() == []


def test_agent_can_propose_and_user_can_approve_removing_last_memory(
    client, create_session, ws_conv,
):
    from ginno_runtime import paths, settings_store
    from ginno_runtime.memory.recall import memory_blocks
    from ginno_runtime.testing.fake_model import script, script_tool_call

    settings_store.update(lambda settings: {**settings, "bypass_permissions": False})
    memory = paths.memory_index_path()
    original = "Prefers Jasmine tea."
    memory.write_text(original, encoding="utf-8")
    block = memory_blocks(original, "global", memory)[0]
    sid = create_session([
        script(tool_calls=[script_tool_call("memory_forget", {"memory_id": block.entry.relative_path})]),
        script(text="移除草稿已提交审核。"),
    ])
    with ws_conv(sid) as conv:
        conv.invoke("请忘记我之前偏爱茉莉花茶。")
        prompt = conv.recv_until("permission.request", "message.end", "error")[-1]
        assert prompt["event"] == "permission.request" and prompt["tool"] == "memory_forget"
        assert client.get("/api/memory/draft").json()["draft"] is None
        conv.respond_permission("allow")
        assert conv.recv_until("message.end", "error")[-1]["event"] == "message.end"

    pending = client.get("/api/memory/draft").json()
    assert pending["operation"] == "forget" and pending["draft"] == ""
    detail = client.get(f"/api/memory/drafts/{pending['id']}")
    assert detail.status_code == 200 and detail.json()["draft"] == ""
    assert memory.read_text(encoding="utf-8") == original
    assert client.post(f"/api/memory/drafts/{pending['id']}/apply", json={}).json()["ok"]
    assert memory.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("mode", ["off", "hindsight"])
def test_non_native_turn_does_not_feed_local_memory(client, create_session, ws_conv, mode, monkeypatch):
    from ginno_runtime.memory import hindsight

    async def unexpected(*args):
        pytest.fail("ordinary messages must not trigger remote memory calls")

    monkeypatch.setattr(hindsight, "call", unexpected)
    sid = create_session([script(text="synthetic reply")])
    assert client.patch(f"/api/sessions/{sid}", json={"memory_mode": mode}).json()["ok"]
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        frames = conv.recv_until("message.end", "error")
    assert frames[-1]["event"] == "message.end"
    assert client.get("/api/memory").json()["pool_count"] == 0


# ---- write_target × capture=auto-save：真实回合 finalize 采集（老智能体默认先审） ----
# 模型一律本地假模型（monkeypatch ginno_runtime.models.build_model），零外部请求。

def _dev_policy(monkeypatch, **policy):
    import ginno_runtime.memory.agent_drafts as agent_drafts
    from ginno_runtime.agents import registry as agents_reg

    agents_reg.ensure_seeded()
    agents_reg.update_agent("dev", {"memory_policy": policy})
    monkeypatch.setattr(agent_drafts, "MIN_DRAFT_SAMPLES", 1)
    _set_knowledge(auto_summarize=True, pool_flush_threshold=1)


def _fake_distill_model(monkeypatch, reply):
    import ginno_runtime.models
    from ginno_runtime.testing.fake_model import ScriptedChatModel

    monkeypatch.setattr(ginno_runtime.models, "build_model", lambda *a, **k: ScriptedChatModel(scripts=[reply]))


def _run_turn(client, create_session, ws_conv, reply, user_text: str = "hello"):
    sid = create_session([script(text=reply)])
    with ws_conv(sid) as conv:
        conv.invoke(user_text)
        conv.recv_until("message.end", "error")
    return sid


def _wait(pred, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        out = pred()
        if out:
            return out
        time.sleep(0.1)
    return pred()


# ------------------------------------------------ 全自动回合循环（真实 HTTP / ws 回合）----
#
# 这组走真实业务层：ws 回合 → finalize 采集（capture_proof 四项齐全）→ queue_auto_turn → drain_auto_turns
# → p1_core.automate_turns → 条目 / 变更记录 → HTTP 撤销。只把模型抽取（``p1_core._run_extraction``）
# 换成假实现；数据全部是隔离 HOME 里的合成数据，不接真实服务。

TEA_INPUT = "我喜欢乌龙茶不加糖"
TEA = {"kind": "preference", "text": "用户偏好乌龙茶，不加糖", "confidence": 0.95, "role": "user", "excerpt": TEA_INPUT}


def _fake_extraction(monkeypatch, facts, calls: list | None = None):
    """假模型抽取：记录调用次数，返回给定候选（None = 模型不可用）。"""
    from ginno_runtime.memory import p1_core

    def run(kinds, turns, existing):
        if calls is not None:
            calls.append(len(turns))
        return None if facts is None else [{**f, "turn_id": turns[0]["turn_id"]} for f in facts]

    monkeypatch.setattr(p1_core, "_run_extraction", run)


def _drain() -> list[dict]:
    """立刻同步跑一轮后台回合循环（不等 8s 短延迟；定时器若已武装则取消，避免两个 worker 抢）。"""
    from ginno_runtime.memory import p1_auto

    return p1_auto.drain_auto_turns()


def _capture_memory_events(monkeypatch, events: list[dict]) -> None:
    """收下经 socket 推送的 ``memory.changed`` 事件（回合循环与 HTTP 路由最终都走 server_shared._push_global_event）。"""
    import ginno_runtime.server_shared as shared

    async def _push(name: str, payload: dict) -> None:
        if name == "memory.changed":
            events.append(dict(payload))

    monkeypatch.setattr(shared, "_push_global_event", _push)


def _reset_loop() -> None:
    from ginno_runtime.memory import p1_auto

    p1_auto._reset_schedule_state()   # 清掉上一个用例留下的队列 / 重试 / 定时器（不动样本池）


def _auto_changes(action: str) -> list[dict]:
    from ginno_runtime.memory import p1_core

    return [c.to_dict() for c in p1_core.list_changes("dev", limit=200) if c.action == action]


def test_auto_save_single_turn_writes_private_entry_and_is_undoable_over_http(client, create_session, ws_conv, monkeypatch):
    """capture=auto-save × write_target=agent：**单回合**（不等 30 条、不等归档、不等点击）→ 回合循环提炼
    → 直接成为 dev 的私有条目 + auto_saved 变更记录（trigger=automatic、可回源）；池样本清空；全局池零写入。
    随后经唯一的 HTTP 撤销路由删除条目（墓碑）、再撤销一次幂等（reused）、记 undo_auto_saved 并推事件。"""
    from ginno_runtime.memory import pool_count, read_pool
    from ginno_runtime.memory import p1_auto
    from ginno_runtime.memory.store import agent_store

    _dev_policy(monkeypatch, capture="auto-save", write_target="agent")
    _reset_loop()
    calls: list = []
    _fake_extraction(monkeypatch, [TEA], calls)
    events: list[dict] = []
    _capture_memory_events(monkeypatch, events)
    sid = _run_turn(client, create_session, ws_conv, "assistant reply about tea", TEA_INPUT)
    samples = read_pool("dev")
    assert len(samples) == 1 and p1_auto.auto_turn_pending("dev") is True and calls == []   # 入队不调模型
    proof = samples[0]["capture_proof"]
    assert (proof["policy"], proof["write_target"], proof["global"], proof["auto_summarize"], proof["mode"]) == (
        "auto-save", "agent", True, True, "native")

    out = _drain()
    assert calls == [1] and out[-1]["ok"] is True and out[-1]["skipped"] == ""
    entries = agent_store("dev").entries()
    assert [e.text for e in entries] == ["用户偏好乌龙茶，不加糖"] and entries[0].actor == "user"
    assert read_pool("dev") == [] and read_pool() == [] and pool_count() == 0
    assert client.get("/api/agents/dev/memories").json()["entries"][0]["text"] == "用户偏好乌龙茶，不加糖"
    saved = _auto_changes("auto_saved")
    assert len(saved) == 1
    rec = saved[0]
    assert (rec["trigger"], rec["run_id"], rec["entry_ids"], rec["saved_count"], rec["undo_of"]) == (
        "automatic", out[-1]["run_id"], [entries[0].id], 1, None)
    srcs = client.get(f"/api/agents/dev/memories/{entries[0].id}/sources").json()["sources"]
    assert srcs[0]["excerpt"] == TEA_INPUT
    assert srcs and srcs[0]["role"] == "user" and srcs[0]["session_id"] == sid
    assert [(e["draft"], e.get("action"), e.get("saved_count")) for e in events] == [
        (False, "auto_saved", 1)]   # 通知只报条数，不带正文
    assert "乌龙茶" not in json.dumps(events, ensure_ascii=False)

    # 撤销：唯一路由 POST …/memory/changes/{id}/undo
    url = f"/api/agents/dev/memory/changes/{rec['id']}/undo"
    undone = client.post(url, json={"request_id": "undo-1"})
    assert undone.status_code == 200, undone.text
    body = undone.json()
    assert (body["ok"], body["undo_of"], body["removed"], body["restored"], body["reused"]) == (
        True, rec["id"], [entries[0].id], [], False)
    assert body["change_id"] and body["entry"] is None
    assert agent_store("dev").entries() == [] and agent_store("dev").is_deleted(entries[0].id)
    rows = _auto_changes("undo_auto_saved")
    assert len(rows) == 1 and rows[0]["undo_of"] == rec["id"] and rows[0]["trigger"] == "automatic"
    assert events[-1]["action"] == "undo_auto_saved" and events[-1]["undo_of"] == rec["id"]
    n_events = len(events)
    # 再撤销一次：同 request_id 重放 → reused，不第二次写记录、不再发成功事件
    again = client.post(url, json={"request_id": "undo-1"}).json()
    assert again["reused"] is True and again["removed"] == [] and again["action"] == "none"
    assert client.post(url, json={"request_id": "undo-2"}).json()["reused"] is True   # 不带 / 换 request_id 同样幂等
    assert len(_auto_changes("undo_auto_saved")) == 1 and len(events) == n_events   # 幂等重放不再发事件
    assert client.get("/api/agents/dev/memories").json()["entries"] == []
    # 不是 auto_saved 的记录不能经这条路由撤销
    bad = client.post(f"/api/agents/dev/memory/changes/{rows[0]['id']}/undo", json={"request_id": "u"})
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_action"   # 撤销记录本身不能再撤销
    assert client.post("/api/agents/dev/memory/changes/chg_missing/undo", json={"request_id": "u"}).status_code == 404


def test_auto_save_undo_refuses_after_user_edit(client, create_session, ws_conv, monkeypatch):
    """自动落库后用户改过条目（PATCH 正文）→ 撤销返回 409 memory_changed，用户的改动原样保留。"""
    from ginno_runtime.memory.store import agent_store

    _dev_policy(monkeypatch, capture="auto-save", write_target="agent")
    _reset_loop()
    _fake_extraction(monkeypatch, [TEA])
    _run_turn(client, create_session, ws_conv, "reply about tea", TEA_INPUT)
    _drain()
    entry = agent_store("dev").entries()[0]
    patched = client.patch(f"/api/agents/dev/memories/{entry.id}", json={"text": "用户改过的内容"})
    assert patched.status_code == 200, patched.text
    rec = _auto_changes("auto_saved")[0]
    res = client.post(f"/api/agents/dev/memory/changes/{rec['id']}/undo", json={"request_id": "undo-e"})
    assert res.status_code == 409 and res.json()["code"] == "memory_changed"
    assert agent_store("dev").get(entry.id).text == "用户改过的内容"
    assert _auto_changes("undo_auto_saved") == []


def test_auto_save_turn_model_failure_keeps_sample_for_retry(client, create_session, ws_conv, monkeypatch):
    """抽取模型不可用 → 条目零写入、样本留在池里、回合按退避留在循环里（不是完成、不清池）。"""
    from ginno_runtime.memory import p1_auto, read_pool
    from ginno_runtime.memory.store import agent_store

    _dev_policy(monkeypatch, capture="auto-save", write_target="agent")
    _reset_loop()
    _fake_extraction(monkeypatch, None)
    _run_turn(client, create_session, ws_conv, "reply that should be retried")
    out = _drain()
    assert out[-1]["skipped"] == "model_unavailable"
    assert agent_store("dev").entries() == [] and len(_auto_changes("auto_saved")) == 0
    assert len(read_pool("dev")) == 1 and p1_auto.auto_turn_pending("dev") is True


def test_auto_save_turn_nothing_to_keep_clears_pool(client, create_session, ws_conv, monkeypatch):
    """模型判定没有值得长期保留的内容 → 不写条目，但回合算完成：样本清出池、变更记录零条。"""
    from ginno_runtime.memory import read_pool
    from ginno_runtime.memory.store import agent_store

    _dev_policy(monkeypatch, capture="auto-save", write_target="agent")
    _reset_loop()
    _fake_extraction(monkeypatch, [])
    _run_turn(client, create_session, ws_conv, "small talk only")
    out = _drain()
    assert out[-1]["skipped"] == "nothing_extracted"
    assert agent_store("dev").entries() == [] and read_pool("dev") == []


def test_auto_save_never_applies_when_write_target_is_review(client, create_session, ws_conv, monkeypatch):
    """write_target=review（老配置默认）：即便 capture=auto-save，提炼结果也不自动应用——
    不入队、模型调用压根不发生（计数 0）；样本带先审证明留在池里，等待审路径（不倒灌）。"""
    from ginno_runtime.memory import p1_auto
    from ginno_runtime.memory.agent_drafts import list_agent_drafts
    from ginno_runtime.memory.scope import resolve_scope
    from ginno_runtime.memory.store import agent_store

    _dev_policy(monkeypatch, capture="auto-save", write_target="review")  # 想自动保存但去向是先审
    _reset_loop()
    calls: list = []
    _fake_extraction(monkeypatch, [TEA], calls)
    sid = _run_turn(client, create_session, ws_conv, "reviewed before saving")
    assert resolve_scope(sid, actor_agent_id="dev").auto_save is False
    pending = _wait(lambda: list_agent_drafts("dev", status="pending") or None)
    assert pending and agent_store("dev").entries() == []
    assert p1_auto.auto_turn_pending("dev") is False
    time.sleep(0.2)
    assert calls == [] and pending[0]["status"] == "pending"


def test_auto_save_turn_with_opt_out_or_secret_is_never_captured(client, create_session, ws_conv, monkeypatch):
    """用户明确说「别记这个」/ 消息里有凭证：全自动回合在 capture_turn 就不落池、不写证据、不入队。"""
    from ginno_runtime.memory import p1_auto, read_pool
    from ginno_runtime.memory.capture import read_capture_evidence
    from ginno_runtime.memory.store import agent_store

    _dev_policy(monkeypatch, capture="auto-save", write_target="agent")
    _reset_loop()
    calls: list = []
    _fake_extraction(monkeypatch, [TEA], calls)
    sid = _run_turn(client, create_session, ws_conv, "ok", "我的 api_key=sk-abcdefghijklmnop 请记住")
    assert read_pool("dev") == [] and agent_store("dev").entries() == []
    assert p1_auto.auto_turn_pending("dev") is False and calls == [] and len(read_pool("dev")) == 0
    assert read_capture_evidence("dev", sid) == {}
    _run_turn(client, create_session, ws_conv, "ok", "这件事不要记住，不要记录到记忆里")
    assert read_pool("dev") == []
    # 对照：普通回合照常采集并入队（正常自动回合不被这道闸误伤）
    _run_turn(client, create_session, ws_conv, "ok", "hello")
    assert len(read_pool("dev")) == 1 and p1_auto.auto_turn_pending("dev") is True


def test_unrelated_greeting_cannot_support_automatic_tea_preference(client, create_session, ws_conv, monkeypatch):
    from ginno_runtime.memory.store import agent_store

    _dev_policy(monkeypatch, capture="auto-save", write_target="agent")
    _reset_loop()
    calls = []
    _fake_extraction(monkeypatch, [{**TEA, "excerpt": "hello"}], calls)
    _run_turn(client, create_session, ws_conv, "assistant reply about tea", "hello")
    _drain()
    assert calls == [1]
    assert not agent_store("dev").entries()
    assert not _auto_changes("auto_saved")
