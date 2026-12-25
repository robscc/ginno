"""记忆 P1 五组**集成**回归（core / api / auto / history / inject / recall 用真实实现）。

与 ``test_memory_p1_{core,api,auto}.py`` 的区别：这里**没有任何业务替身**——不换 ``_core()`` /
``_auto()`` / ``_history()``，HTTP 走真实 ``TestClient``，提炼走真实 ``propose_facts`` /
``review_proposal`` / ``apply_capture``，注入走真实 ``build_injection``。唯一的替代是**模型**：
``p1_core._run_extraction`` 换成按场景给候选的假抽取（记忆识别是模型的事，不是被测逻辑）。
数据全部是 ``$GINNO_HOME``（tmp）里的合成 agent / 会话 / checkpoint，不碰真实用户数据。

这些用例钉住的是五组拼在一起才会暴露的接缝（契约 docs/memory-p1/contract.md）：

* capture 直写与审核共用同一条应用路径：同 request_id 重放只写一次、提案不留 pending；
* 纠正 / 冲突永远进审核，只有 review 能让旧条目 superseded；
* **只让有效条目生效**：个人注入、团队授权注入、检索在预算 / 授权之前排除 archived / superseded；
* 归档触发：显式开启 + 基线不倒扫 + 采集证据限定的回合 + 短会话明确事实；
* 空闲提炼只按采集证据配对，原生待审草稿在时不重复提炼、不清池。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from pathlib import Path

from ginno_runtime import paths, server_shared
from ginno_runtime.agents import registry as agents_reg
from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.memory import agent_drafts, inject, p1_auto, p1_core, p1_history, pool, recall
from ginno_runtime.memory.capture import note_capture_evidence, proven_turns, read_capture_evidence
from ginno_runtime.memory.scope import MODE_NATIVE, MemoryScope
from ginno_runtime.memory.store import agent_store
from test_memory_p1_api import TEXTS, _messages, _session
from test_memory_p1_api import events as events  # noqa: F401 — 夹具复用（显式再导出）
from test_memory_p1_api import OTHER  # noqa: F401
from test_memory_p1_auto import _ensure_agent, _write_knowledge

pytestmark = pytest.mark.unit

A = "dev"
BASE = f"/api/agents/{A}"
GOOD_PROOF = {"policy": "auto", "global": True, "mode": "native", "at": 1.0}


@pytest.fixture
def live(monkeypatch, isolated_home):
    """真实 core / auto / history + 假模型。"""
    _write_knowledge()
    p1_auto._reset_schedule_state()
    agents_reg.ensure_seeded()
    _ensure_agent(A)
    agents_reg.update_agent(A, {"memory_policy": {"capture": "auto-save", "write_target": "agent"}})

    class Model:
        def __init__(self) -> None:
            self.facts: list[dict] = []
            self.calls: list[dict] = []
            self.down = False

        def __call__(self, kinds, turns, existing):
            self.calls.append({"kinds": list(kinds), "turns": [dict(t) for t in turns], "existing": existing})
            return None if self.down else [dict(f) for f in self.facts]

    model = Model()
    monkeypatch.setattr(p1_core, "_run_extraction", model)
    _session("s_main", msgs=_messages(*TEXTS), title="主会话", updated=3000.0)
    return model


def _candidate(text: str, *, kind: str = "preference", turn_id: str = "u1", confidence: float = 0.9,
               corrects: str | None = None) -> dict:
    return {"kind": kind, "text": text, "confidence": confidence, "role": "user", "turn_id": turn_id,
            "excerpt": "帮我以后都用中文回答", "corrects": corrects}


def _capture(client: TestClient, **body):
    return client.post(f"{BASE}/memory/capture", json={"session_id": "s_main", "turn_id": "u1", "role": "user", **body})


def _seeded_sample(sid: str, user_id: str, user_text: str, answer: str, *, at: float = 1.0) -> str:
    assert pool.append_to_pool(sid, A, answer, target="agent", user_message_id=user_id, user_text=user_text,
                               capture_proof=dict(GOOD_PROOF))
    return pool.read_pool(A)[-1]["id"]


# ------------------------------------------------------------ capture ----

def test_capture_direct_save_writes_once_with_sources_and_no_leftover(live, events) -> None:
    """auto-save × 本人：真正写入、保留来源、提案随条目 accepted；同 request_id 重放 = 同一条目、零残留候选。"""
    live.facts = [_candidate("用户希望助手始终用中文回答")]
    client = TestClient(server_app())
    r = _capture(client, request_id="req-1")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["target"] == "agent" and body["reused"] is False
    fact = body["entry"]
    pid = next(c.proposal_id for c in p1_core.list_changes(A) if c.action == "propose")
    assert pid and body["entry"]["reason_ref"] == f"proposal:{pid}"
    assert fact["state"] == "effective" and fact["kind"] == "preference" and fact["actor"] == "user"
    assert fact["source_session"] == "s_main" and fact["turn_id"] == "u1"
    assert fact["sources"] == [{"session_id": "s_main", "turn_id": "u1", "message_id": "u1", "role": "user",
                                "excerpt": "帮我以后都用中文回答"}]
    assert sorted((c.action, c.entry_id or "", c.proposal_id or "") for c in p1_core.list_changes(A)) == [
        ("capture", fact["id"], pid), ("propose", "", pid)]
    # 同一请求重放：幂等键命中同一运行、apply_capture 按变更记录回放 → 不第二次写
    for _ in range(2):
        r2 = _capture(client, request_id="req-1")
        assert r2.status_code == 200 and r2.json()["reused"] is True and r2.json()["entry"]["id"] == fact["id"]
    assert len(agent_store(A).entries()) == 1 and len(live.calls) == 1
    assert p1_core.list_proposals(A, status="pending") == []
    assert [(p.id, p.status) for p in p1_core.list_proposals(A)] == [
        (pid, "accepted")]
    assert len([c for c in p1_core.list_changes(A) if c.action == "capture"]) == 1
    assert [(e, d["action"], d["entry_id"]) for e, d in events] == [("memory.changed", "capture", fact["id"])] * 3
    # 契约快照：落库后的状态计数与 GET /memories 的真实 state 一致
    status = client.get(f"{BASE}/memory/status").json()["status"]
    assert status["counts"]["effective"] == 1 and status["counts"]["pending_proposals"] == 0
    assert status["policy"]["capture_mode"] == "auto-save" and status["policy"]["blocker"] == ""
    rows = client.get(f"{BASE}/memories").json()["entries"]
    assert [(r["id"], r["kind"], r["state"], r["reason"]) for r in rows] == [(fact["id"], "preference", "effective", "")]


def test_capture_correction_and_conflict_only_land_through_review(live) -> None:
    """纠正 / 冲突：capture 一律 target=review（即使 auto-save）；review 才 supersede 旧条目；重复 review 幂等。"""
    client = TestClient(server_app())
    live.facts = [_candidate("用户希望助手始终用中文回答")]
    first = _capture(client).json()["entry"]
    old_id = first["id"]
    live.facts = [_candidate("用户改为希望助手始终用英文回答", kind="correction", turn_id="u3", corrects=old_id)]
    r = client.post(f"{BASE}/memory/capture",
                    json={"session_id": "s_main", "turn_id": "u3", "role": "user", "request_id": "req-c"})
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["target"] == "review" and result["fallback"] is False
    assert [(p["kind"], p["status"]) for p in result["proposals"]] == [("correction", "pending")]
    pid = result["proposals"][0]["id"]
    assert len(agent_store(A).entries()) == 1                     # 没有旁路直写
    rev = client.post(f"{BASE}/memory/proposals/{pid}/review", json={"action": "accept", "request_id": "rv-1"})
    assert rev.status_code == 200, rev.text
    out = rev.json()
    assert out["superseded_ids"] == [old_id] and out["entry"]["state"] == "effective"
    facts = {f.id: f for f in p1_core.list_facts(A)}
    assert facts[old_id].state == "superseded" and facts[old_id].reason == "superseded"
    assert facts[old_id].reason_ref == f"proposal:{pid}"
    assert facts[out["entry"]["id"]].kind == "correction"
    # 同一 review 重放：reused，不新建条目
    again = client.post(f"{BASE}/memory/proposals/{pid}/review", json={"action": "accept", "request_id": "rv-1"}).json()
    assert again["reused"] is True and again["entry"]["id"] == out["entry"]["id"] and len(agent_store(A).entries()) == 2
    assert client.post(f"{BASE}/memory/proposals/{pid}/review", json={"action": "reject"}).json()["code"] == "proposal_not_found"


def test_stale_proposal_reject_goes_through_without_force(live) -> None:
    """提案 base_revision 过期时，拒绝不写条目 → 直接 200 并离开待审；accept 仍然 409 要 force。"""
    client = TestClient(server_app())
    live.facts = [_candidate("用户希望助手始终用中文回答")]
    first = _capture(client).json()["entry"]
    live.facts = [_candidate("用户改为希望助手始终用英文回答", kind="correction", turn_id="u3", corrects=first["id"])]
    proposed = client.post(f"{BASE}/memory/capture", json={"session_id": "s_main", "turn_id": "u3", "role": "user"})
    pid = proposed.json()["proposals"][0]["id"]
    # 别的写入让 store revision 前进 → 提案过期
    agent_store(A).create("另一条新条目", actor="user")
    pending = client.get(f"{BASE}/memory/proposals", params={"status": "pending"}).json()
    assert [p["id"] for p in pending["proposals"]] == [pid]
    # 接受仍然要求 force（乐观锁不变）
    stale_accept = client.post(f"{BASE}/memory/proposals/{pid}/review", json={"action": "accept"})
    assert stale_accept.status_code == 409 and stale_accept.json()["code"] == "memory_changed"
    # 拒绝不需要 force：成功、提案不再 pending、不新增条目
    r = client.post(f"{BASE}/memory/proposals/{pid}/review", json={"action": "reject", "request_id": "rej-stale"})
    assert r.status_code == 200, r.text
    assert r.json()["proposal"]["status"] == "rejected"
    assert client.get(f"{BASE}/memory/proposals", params={"status": "pending"}).json()["proposals"] == []
    assert sorted(e.text for e in agent_store(A).entries()) == sorted(["用户希望助手始终用中文回答", "另一条新条目"])


def _server():
    from ginno_runtime import server

    return server.app


def server_app():
    return _server()


# ------------------------------------------- only effective entries ----

def _entry(text: str, *, kind: str = "fact") -> str:
    eid = agent_store(A).create(text, actor="user").id
    with p1_core._lock(f"p1:{agent_store(A).key}"):
        p1_core._set_record(agent_store(A), eid, kind=kind, state="effective", dedupe_key=text, sources=[])
    return eid


def test_only_effective_entries_reach_prompt_granted_recall_and_listing(live, monkeypatch) -> None:
    """主审阻断项：archived / superseded 的条目在 effective→archived→effective 三态下，个人注入、团队授权
    注入、检索都只让有效条目生效；排除在预算之前；状态批量加载（侧车文件整轮只读一次）。"""
    keep = _entry("部署窗口固定在每周三凌晨")
    gone = _entry("用户偏好使用 npm 管理依赖")
    superseded = _entry("用户偏好使用 yarn 管理依赖", kind="preference")
    with p1_core._lock(f"p1:{agent_store(A).key}"):      # 被纠正取代的旧条目（等同于 review supersede 的落盘结果）
        p1_core._set_record(agent_store(A), superseded, state="superseded", reason="superseded",
                            reason_ref="proposal:p_old")
    client = TestClient(server_app())
    personal = MemoryScope(session_id="", mode=MODE_NATIVE, agent_id=A, identity_ok=True)
    # 团队 scope 走真实名册 + 真实授权（授权绑定内容版本，读取时会回查名册上的现行授权，
    # 手工拼一个无会话的团队 scope 已不再代表生产链路）
    from ginno_runtime.memory.scope import grant_map, resolve_scope
    from ginno_runtime.server_shared import _SESSIONS
    from ginno_runtime.teams import store as team_store

    _SESSIONS["p1-team-main"] = {"agent_id": A, "type": "team"}
    group = team_store.create_team("p1-team", "default", "p1-team-main")
    _SESSIONS["p1-team-m"] = {"agent_id": A, "type": "team-member", "parent_session_id": "p1-team-main"}
    inst = team_store.add_member(str(group["id"]), A, "p1-team-m")
    assert inst is not None
    team_store.patch_member(str(group["id"]), str(inst["instance_id"]),
                            {"private_memory": {"entries": [{"id": keep, "revision": 1}, {"id": gone, "revision": 1},
                                                            {"id": superseded, "revision": 1}]}})
    agents_reg.ensure_seeded()
    agents_reg.update_agent(A, {"memory_policy": {"team_private": True}})  # 角色级总开关 × 显式授权
    team = resolve_scope("p1-team-m", actor_agent_id=A)
    assert team.identity_ok and team.is_team and team.read_private and len(team.private_grant) == 3
    assert grant_map({"private_memory": {"entries": [keep]}}) == {keep: 1}  # 旧数据（裸 id）= 版本 1

    def _assert_injection(expect_keep: bool, expect_gone: bool) -> None:
        text, _g, manifest = inject.build_injection(personal, 100000)
        assert ("每周三" in text) is expect_keep and ("npm" in text) is expect_gone and ("yarn" in text) is False
        ids = {e["id"] for e in manifest["entries"]}
        assert (keep in ids) is expect_keep and (gone in ids) is expect_gone and superseded not in ids
        granted_text, _g2, gm = inject.build_injection(team, 100000)
        assert ("每周三" in granted_text) is expect_keep and ("npm" in granted_text) is expect_gone
        want = ({keep} if expect_keep else set()) | ({gone} if expect_gone else set())
        assert {e["id"] for e in gm["entries"]} == want
        hits = recall.recall_memory("依赖管理工具", A, 10, include_global=False)
        assert any(h["memory_id"].startswith("private:") and "npm" in h["text"] for h in hits) is expect_gone
        assert not any("yarn" in h["text"] for h in hits)
        thits = recall.recall_granted(team, "依赖管理工具", 10, include_global=False)
        assert any("npm" in h["text"] for h in thits) is expect_gone and not any("yarn" in h["text"] for h in thits)

    # 状态批量加载：整轮读路径里侧车文件只被读取固定次数（不随条目数线性增长）
    loads: list[str] = []
    real_load = p1_core._load_entries

    def _counting(store):
        loads.append(store.key)
        return real_load(store)

    monkeypatch.setattr(p1_core, "_load_entries", _counting)
    _assert_injection(True, True)
    per_pass = len(loads)
    assert p1_core.set_fact_state(A, gone, "archived")["ok"] is True
    monkeypatch.setattr(p1_core, "_load_entries", _counting)
    loads.clear()
    _assert_injection(True, False)
    after = len(loads)
    # 归档后每个读路径 1 次批量加载：personal 注入、团队注入（granted_entries + _selection）、个人检索、团队检索
    assert after == per_pass, (per_pass, after)
    assert {r["reason"] for r in inject.build_injection(personal, 100000)[2]["skipped"]} >= {"archived"}
    assert {r["reason"] for r in inject.build_injection(team, 100000)[2]["skipped"]} >= {"archived", "superseded"}
    assert p1_core.set_fact_state(A, gone, "effective")["ok"] is True
    _assert_injection(True, True)
    # 预算之前排除：预算只够一条时，归档条目不占预算挤掉有效条目
    budget = len(agent_store(A).get(keep).text) + len(agent_store(A).get(keep).summary) + 24
    p1_core.set_fact_state(A, gone, "archived")
    chosen = inject.build_injection(personal, budget)[2]
    p1_core.set_fact_state(A, gone, "archived")
    assert [e["id"] for e in chosen["entries"]] == [keep]                                  # 归档 / 被取代的不占预算；另一条有效条目才是 budget
    # 管理页：归档条目照列、带真实 state，可恢复
    rows = {r["id"]: r for r in client.get(f"{BASE}/memories").json()["entries"]}
    assert (rows[gone]["state"], rows[gone]["reason"]) == ("archived", "archived") and rows[gone]["archived_at"]
    assert (rows[superseded]["state"], rows[superseded]["kind"]) == ("superseded", "preference")
    assert rows[keep]["state"] == "effective"
    restored = client.post(f"{BASE}/memories/{gone}/restore")
    assert restored.status_code == 200 and restored.json()["entry"]["state"] == "effective"
    _assert_injection(True, True)


def test_archive_restore_and_correction_show_real_state(live) -> None:
    """状态展示：归档可恢复；纠正被接受后旧条目 superseded（不再注入）；面板 / 列表不显示默认生效。"""
    client = TestClient(server_app())
    old = _entry("用户使用 npm", kind="preference")
    live.facts = [_candidate("用户改用 pnpm", kind="correction", turn_id="u2", corrects=old)]
    res = client.post(f"{BASE}/memory/distill", json={"trigger": "history", "session_ids": ["s_main"]}).json()
    pid = res["proposals"][0]["id"]
    assert client.post(f"{BASE}/memory/proposals/{pid}/review", json={"action": "accept"}).json()["superseded_ids"] == [old]
    text = inject.build_injection(MemoryScope(session_id="", mode=MODE_NATIVE, agent_id=A, identity_ok=True), 100000)[0]
    assert "pnpm" in text and "使用 npm" not in text
    facts = {f.id: f for f in p1_core.list_facts(A)}
    assert facts[old].state == "superseded" and facts[old].reason == "superseded"
    new_id = next(f.id for f in facts.values() if f.state == "effective")
    assert client.post(f"{BASE}/memories/{new_id}/archive").json()["entry"]["state"] == "archived"
    assert "pnpm" not in inject.build_injection(MemoryScope(session_id="", mode=MODE_NATIVE, agent_id=A, identity_ok=True), 100000)[0]
    status = client.get(f"{BASE}/memory/status").json()["status"]
    assert status["counts"]["effective"] == 0 and status["counts"]["superseded"] == 1 and status["counts"]["archived"] == 1
    assert {r["reason"]: r["count"] for r in status["reasons"]}["superseded"] >= 1
    assert client.post(f"{BASE}/memories/{new_id}/restore").json()["entry"]["state"] == "effective"


# ------------------------------------------------------------- archive ----

def test_archive_trigger_full_policy(live, monkeypatch) -> None:
    """归档触发：默认关 → 开启打基线不倒扫 → 只处理启用后新归档 + 有采集证据 + 原生模式；
    只提炼到被证明的消息为止；短会话有明确事实也产候选；「先审」策略下全程只产提案
    （全自动策略下的落库与撤销见 test_memory_p1_auto_apply.py 与 e2e test_memory_capture.py）。"""
    client = TestClient(server_app())
    agents_reg.update_agent(A, {"memory_policy": dict(agents_reg.LEGACY_MEMORY_POLICY)})  # 本用例钉先审策略
    cfg = client.get(f"{BASE}/memory/config").json()["config"]
    assert cfg["archive_distill"] is False
    _session("s_before", msgs=_messages(*TEXTS), archived=True, updated=100.0)
    note_capture_evidence(A, "s_before", "u3")
    # 默认关：不扫
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == [] and live.calls == []
    # 开启：此刻已归档的会话打基线标记
    r = client.put(f"{BASE}/memory/config", json={"archive_distill": True})
    assert r.status_code == 200 and r.json()["config"]["archive_distill"] is True
    assert json.loads(p1_auto._done_path(A).read_text(encoding="utf-8")) == {"s_before": "pre-enable"}
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == [] and live.calls == []
    # 启用后新归档：off / hindsight / 无证据的会话不读 checkpoint
    reads: list[str] = []
    real_get = FileCheckpointer.get_tuple

    def _counting(self, cfg, *a, **k):  # noqa: ANN001
        reads.append(cfg["configurable"]["thread_id"])
        return real_get(self, cfg, *a, **k)

    monkeypatch.setattr(FileCheckpointer, "get_tuple", _counting)
    _session("s_off", msgs=_messages(TEXTS[0]), archived=True, updated=200.0, memory_mode="off")
    _session("s_hind", msgs=_messages(TEXTS[0]), archived=True, updated=201.0, memory_mode="hindsight")
    _session("s_noev", msgs=_messages(*TEXTS), archived=True, updated=202.0)
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert sorted((o["session_id"], o["skipped"]) for o in out) == [
        ("s_hind", "mode_not_native"), ("s_noev", "no_capture_evidence"), ("s_off", "mode_not_native")]
    assert reads == []
    # 有证据（停在第 2 条用户消息）：只提炼前 2 个回合——第 3 个回合没有采集证明，不重放
    _session("s_ev", msgs=_messages(*TEXTS), archived=True, updated=300.0)
    note_capture_evidence(A, "s_ev", "u1")
    note_capture_evidence(A, "s_ev", "u2")
    live.facts = [_candidate("用户要求项目统一使用 pnpm", kind="constraint", turn_id="u2")]
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert [(o["session_id"], o["skipped"], o["proposals"]) for o in out] == [("s_ev", "", 1)]
    assert [t["turn_id"] for t in live.calls[-1]["turns"]] == ["u1", "u2"] and live.calls[-1]["kinds"] == ["preference", "constraint", "decision", "correction"]
    assert reads == ["s_ev"]
    done = json.loads(p1_auto._done_path(A).read_text(encoding="utf-8"))
    assert done["s_ev"].startswith("run") and agent_store(A).entries() == []        # 只产提案，永不直写
    props = p1_core.list_proposals(A, status="pending")
    assert [(p.trigger, p.sources[0]["message_id"]) for p in props] == [("archive", "u2")]
    # 再跑一轮：全部已打标，零 checkpoint 读取、零模型调用
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == [] and reads == ["s_ev"] and len(live.calls) == 1
    # 短会话（系统自动归档 ≤2 条消息）含明确事实 → 产候选；寒暄 → 跳过
    _session("s_short", msgs=_messages(("请记住以后一律用 pnpm，不要再用 npm", "好的")), archived=True, updated=400.0)
    note_capture_evidence(A, "s_short", "u1")
    live.facts = [_candidate("用户要求统一使用 pnpm", kind="constraint", turn_id="u1")]
    _session("s_chat", msgs=_messages(("你好", "你好！")), archived=True, updated=401.0)
    note_capture_evidence(A, "s_chat", "u1")
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert sorted((o["session_id"], o["skipped"]) for o in out) == [("s_chat", "too_few_turns"), ("s_short", "")]
    assert len(live.calls) == 2 and [t["turn_id"] for t in live.calls[-1]["turns"]] == ["u1"]
    # 采集关闭（仅显式）或全局自动提炼关：归档路径整体不跑，之前没处理完的也不补扫
    _session("s_later", msgs=_messages(*TEXTS), archived=True, updated=500.0)
    note_capture_evidence(A, "s_later", "u3")
    agents_reg.update_agent(A, {"memory_policy": {"capture": "off", "write_target": "agent"}})
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == [] and len(live.calls) == 2
    st = client.get(f"{BASE}/memory/status").json()["status"]["policy"]
    assert st["capture_mode"] == "off" and st["blocker"] == "policy_capture_off"
    agents_reg.update_agent(A, {"memory_policy": {"capture": "auto", "write_target": "review"}})
    _write_knowledge(auto_summarize=False)
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == []
    _write_knowledge()
    assert client.get(f"{BASE}/memory/status").json()["status"]["policy"]["capture_mode"] == "review"
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) != []          # 恢复后处理启用期间新归档的会话
    # 失败不误报成功：模型不可用 → 不打标、不发事件
    _session("s_fail", msgs=_messages(*TEXTS), archived=True, updated=600.0)
    note_capture_evidence(A, "s_fail", "u3")
    live.down = True
    pushed: list[tuple[str, dict]] = []

    async def _push(event: str, data: dict) -> None:
        pushed.append((event, data))

    monkeypatch.setattr(server_shared, "_push_global_event", _push)
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert [(o["session_id"], o["skipped"], o["proposals"]) for o in out] == [("s_fail", "model_unavailable", 0)]
    assert pushed == [] and "s_fail" not in json.loads(p1_auto._done_path(A).read_text(encoding="utf-8"))
    live.facts = [_candidate("用户指定周三为部署窗口", kind="decision", turn_id="u3")]
    live.down = False
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert out[0]["skipped"] == "" and [e for e, _ in pushed] == ["memory.changed"] and pushed[0][1]["action"] == "propose"


def test_history_distill_single_turn_and_skipped_sessions(live) -> None:
    """手动历史选择：只有 1 个有效回合的会话也可提炼；off / Hindsight 会话进 skipped_session_ids，不进模型。"""
    client = TestClient(server_app())
    _session("s_one", msgs=_messages(("以后请一律用 pnpm", "好的")), updated=10.0)
    _session("s_off", msgs=_messages(TEXTS[0]), memory_mode="off", updated=11.0)
    live.facts = [_candidate("用户要求统一使用 pnpm", kind="constraint", turn_id="u1")]
    r = client.post(f"{BASE}/memory/distill", json={"trigger": "history", "session_ids": ["s_one", "s_off", "s_main"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["skipped_session_ids"] == ["s_off"] and body["samples"] == 4 and len(body["proposals"]) == 1
    assert [t["turn_id"] for t in live.calls[0]["turns"]] == ["u1", "u1", "u2", "u3"]
    # capture_off（仅显式）：手动提炼也被拒
    agents_reg.update_agent(A, {"memory_policy": {"capture": "off", "write_target": "review"}})
    r = client.post(f"{BASE}/memory/distill", json={"trigger": "history", "session_ids": ["s_one"]})
    assert r.status_code == 403 and r.json()["code"] == "capture_off"


def test_history_list_counts_are_opt_in(live, monkeypatch) -> None:
    """设置页列表带回合数；调度路径 ``with_counts=False`` 不读 checkpoint（201 条会话 0 次）。"""
    reads: list[str] = []
    real_get = FileCheckpointer.get_tuple

    def _counting(self, cfg, *a, **k):  # noqa: ANN001
        reads.append(cfg["configurable"]["thread_id"])
        return real_get(self, cfg, *a, **k)

    monkeypatch.setattr(FileCheckpointer, "get_tuple", _counting)
    for n in range(200):
        _session(f"s_{n:03d}", msgs=None, updated=5000.0 + n)
    reads.clear()
    rows = p1_auto._own_sessions(A)                         # 调度路径（idle_state / 归档都走它）；默认上限 200 条
    assert len(rows) == 200 and all(r["turns"] is None for r in rows) and reads == []
    assert len(p1_history.own_sessions(A, with_counts=False, limit=500)) == 201 and reads == []
    client = TestClient(server_app())
    page1 = client.get(f"{BASE}/memory/history/sessions?include_archived=true&limit=150").json()
    page2 = client.get(f"{BASE}/memory/history/sessions?include_archived=true&limit=150&offset=150").json()
    assert page1["has_more"] is True and page2["has_more"] is False and len(page2["sessions"]) == 51
    listed = page1["sessions"] + page2["sessions"]
    ids = [r["session_id"] for r in listed]
    assert len(ids) == 201 and len(set(ids)) == 201 and ids == sorted(ids, key=lambda i: -next(
        r["updated"] for r in listed if r["session_id"] == i))      # 翻页不重不漏、全程 updated 倒序
    assert ids[-1] == "s_main"
    assert len(reads) == 201                                     # 只有列表才逐会话数回合，且每页只数本页
    assert next(r for r in listed if r["session_id"] == "s_main")["turns"] == 3
    assert all(r["turns"] == 0 for r in listed if r["session_id"] != "s_main")


# ---------------------------------------------------------------- idle ----

def test_idle_pairs_by_evidence_and_respects_native_draft(live, monkeypatch) -> None:
    """空闲提炼：只按采集证据配对；原生待审草稿在时不重复提炼、不清池。"""
    agents_reg.update_agent(A, {"memory_policy": {"capture": "auto", "write_target": "review"}})
    client = TestClient(server_app())
    assert client.put(f"{BASE}/memory/config", json={"idle_distill": True, "idle_minutes": 5}).status_code == 200
    _session("s_pool", msgs=_messages(*TEXTS), updated=9000.0)       # 最新活动：比 s_main(3000) 更晚
    now = 9000.0 + 6 * 60
    p1 = _seeded_sample("s_pool", "u1", TEXTS[0][0], TEXTS[0][1], at=1001.0)
    p2 = _seeded_sample("s_pool", "u2", TEXTS[1][0], TEXTS[1][1], at=1002.0)
    orphan = pool.append_to_pool("s_pool", A, "升级前的旧样本，没有采集证据", target="agent") and \
        next(e["id"] for e in pool.read_pool(A) if e["id"] not in {p1, p2})
    _seeded_sample("s_pool", "u3", TEXTS[2][0], TEXTS[2][1], at=1003.0)
    live.facts = [_candidate("用户希望始终用中文回答", turn_id="u1")]
    reads: list[str] = []
    real_get = FileCheckpointer.get_tuple
    monkeypatch.setattr(FileCheckpointer, "get_tuple",
                        lambda self, cfg, *a, **k: reads.append(cfg["configurable"]["thread_id"]))
    result = asyncio.run(p1_auto.maybe_idle_distill(A, now=now))
    assert result["ok"] and reads == []                                          # 空闲路径不读 checkpoint
    by_id = {t["pool_ids"][0]: t for t in live.calls[0]["turns"]}
    assert by_id[p1]["turn_id"] == "u1" and by_id[p1]["user_text"] == TEXTS[0][0]
    assert "turn_id" in by_id[p1]
    assert by_id[p2]["turn_id"] == "u2" and orphan not in by_id
    assert {e["id"] for e in pool.read_pool(A)} == {orphan}  # 未授权样本不消费
    assert p1_core.list_proposals(A, status="pending")[0].trigger == "idle"
    # 第二批：原生阈值提炼已产出待审草稿 → 空闲提炼不动
    for n, (u, a) in enumerate(TEXTS):
        _seeded_sample("s_pool", f"u{n + 1}", u, a, at=1010.0 + n)
    _session("s_pool", msgs=_messages(*TEXTS), updated=now + 60)      # 新一轮活动：重新计空闲
    now += 60 + 6 * 60
    monkeypatch.setattr(agent_drafts, "list_agent_drafts", lambda *a, **k: [{"id": "d1", "status": "pending"}])
    before = {e["id"] for e in pool.read_pool(A)}
    st = p1_auto.idle_state(A, now=now + 120)
    assert st["due"] is False and st["blocked"] == "draft_pending"
    assert asyncio.run(p1_auto.maybe_idle_distill(A, now=now + 120)) is None
    assert len(live.calls) == 1 and {e["id"] for e in pool.read_pool(A)} == before
    monkeypatch.setattr(agent_drafts, "list_agent_drafts", lambda *a, **k: [])
    assert p1_auto.idle_state(A, now=now + 120)["due"] is True
    # 采集关闭（仅显式）：空闲不跑、池不动
    agents_reg.update_agent(A, {"memory_policy": {"capture": "off", "write_target": "review"}})
    assert asyncio.run(p1_auto.maybe_idle_distill(A, now=now + 120)) is None and len(live.calls) == 1
    assert client.get(f"{BASE}/memory/status").json()["status"]["idle"]["auto_off"] is True


def test_capture_turn_records_evidence_and_proven_turns(live) -> None:
    """采集入口：带用户行 id 时把可信配对证据写进池样本与 capture-evidence；无 id 不写（不猜）。"""
    from ginno_runtime.memory.capture import capture_turn

    scope = MemoryScope(session_id="s_main", mode=MODE_NATIVE, agent_id=A, identity_ok=True,
                        policy={"capture": "auto", "write_target": "review"})
    assert capture_turn(scope, "s_main", "好的，之后都用中文", user_message_id="u1", user_text=TEXTS[0][0]) is True
    sample = pool.read_pool(A)[-1]
    assert sample["user_message_id"] == "u1" and sample["user_text"] == TEXTS[0][0]
    # 采集证明四项齐全才构成「采集那一刻就是全自动」：先审（auto × review）的样本 policy 不是 auto-save，
    # write_target 也不是 agent → 自动路径不认，只能走先审提案（不倒灌）
    assert sample["capture_proof"] == {"policy": "auto", "write_target": "review", "global": True, "auto_summarize": True,
                                       "mode": "native", "at": sample["capture_proof"]["at"]}
    assert p1_auto._auto_proof(sample) is False
    # 真实旧样本：升级前只有 policy=auto-save（controls 早期写法）、缺 write_target / auto_summarize → 不算证明
    legacy = {**sample, "capture_proof": {"policy": "auto-save", "global": True, "mode": "native", "at": 1.0}}
    assert p1_auto._auto_proof(legacy) is False
    half = {**sample, "capture_proof": {"policy": "auto-save", "write_target": "agent", "global": True, "auto_summarize": False,
                                        "mode": "native", "at": 1.0}}
    assert p1_auto._auto_proof(half) is False
    review_hist = {**sample, "capture_proof": {"policy": "auto-save", "write_target": "review", "global": True,
                                               "auto_summarize": True, "mode": "native", "at": 1.0}}
    assert p1_auto._auto_proof(review_hist) is False
    full = {**sample, "capture_proof": {"policy": "auto-save", "write_target": "agent", "global": True,
                                        "auto_summarize": True, "mode": "native", "at": 1.0}}
    assert p1_auto._auto_proof(full) is True
    assert read_capture_evidence(A, "s_main")["user_message_id"] == "u1"
    assert capture_turn(scope, "s_main", "没有来源的回复") is True
    assert "user_message_id" not in pool.read_pool(A)[-1] and "capture_proof" not in pool.read_pool(A)[-1]
    # 回归：回合文本是多模态内容（列表）时只取 text 片段，不让类型错误打断回合（曾让 /api/chat 流出 error 事件）
    assert capture_turn(scope, "s_main", "多模态提问的回答", user_message_id="u9",
                        user_text=[{"type": "text", "text": "看这张图"}, {"type": "image_url", "image_url": {"url": "x"}}]) is True
    assert pool.read_pool(A)[-1]["user_text"] == "看这张图" and read_capture_evidence(A, "s_main")["user_message_id"] == "u9"
    assert capture_turn(scope, "s_main", "没有文本的回合", user_message_id="u10", user_text=[{"type": "image_url", "image_url": {"url": "x"}}]) is True
    assert pool.read_pool(A)[-1]["user_text"] == ""                                   # 无文本：证据只留 id
    turns = [{"user_message_id": "u1"}, {"user_message_id": "u2"}, {"user_message_id": "u3"}]
    assert proven_turns({"user_message_id": "u2"}, turns) == turns[1:2]
    assert proven_turns({}, turns) == [] and proven_turns({"user_message_id": "zz"}, turns) == []


# ----------------------------------------------------------- snapshots ----

def test_policy_three_modes_snapshot(live) -> None:
    """三种采集模式的提示与快照：仅显式 / 自动采集先审 / 自动保存（前端提示按 capture_mode + blocker 取文案）。"""
    client = TestClient(server_app())
    snapshot: dict[str, dict] = {}
    for name, capture, target in (("off", "off", "review"), ("review", "auto", "review"), ("auto-save", "auto-save", "agent")):
        agents_reg.update_agent(A, {"memory_policy": {"capture": capture, "write_target": target}})
        pol = client.get(f"{BASE}/memory/status").json()["status"]["policy"]
        snapshot[name] = {k: pol[k] for k in ("capture_mode", "blocker", "reason_key", "blocker_key", "global_capture",
                                               "auto_distill_pool", "pool_threshold", "hindsight_write")}
        snapshot[name]["policy"] = {k: pol["policy"][k] for k in ("capture", "write_target")}
    assert snapshot == {
        "off": {"capture_mode": "off", "blocker": "policy_capture_off", "reason_key": "memory.capture.mode.off",
                "blocker_key": "memory.capture.blocker.policy_capture_off", "global_capture": True,
                "auto_distill_pool": True, "pool_threshold": 30, "hindsight_write": False,
                "policy": {"capture": "off", "write_target": "review"}},
        "review": {"capture_mode": "review", "blocker": "", "reason_key": "memory.capture.mode.review",
                   "blocker_key": "", "global_capture": True, "auto_distill_pool": True, "pool_threshold": 30,
                   "hindsight_write": False, "policy": {"capture": "auto", "write_target": "review"}},
        "auto-save": {"capture_mode": "auto-save", "blocker": "", "reason_key": "memory.capture.mode.auto-save",
                      "blocker_key": "", "global_capture": True, "auto_distill_pool": True, "pool_threshold": 30,
                      "hindsight_write": False, "policy": {"capture": "auto-save", "write_target": "agent"}},
    }
    # auto-save × write_target=review：想自动保存但被降为先审（不算关）
    agents_reg.update_agent(A, {"memory_policy": {"capture": "auto-save", "write_target": "review"}})
    pol = client.get(f"{BASE}/memory/status").json()["status"]["policy"]
    assert (pol["capture_mode"], pol["blocker"], pol["blocker_key"]) == ("review", "write_target_review",
                                                                        "memory.capture.blocker.write_target_review")
    assert client.get(f"{BASE}/memory/status").json()["status"]["hindsight"]["auto_write"] is False


def test_no_real_user_data_touched(isolated_home) -> None:
    """全部读写都落在隔离 HOME，不在用户真实数据目录下。"""
    assert str(paths.home()).startswith(str(isolated_home)) and paths.home() != Path.home()


def test_archive_requires_individual_turn_evidence(live):
    turns = [{"user_message_id": f"u{n}"} for n in range(5)]
    for uid in ("u1", "u3", "u3"):
        note_capture_evidence(A, "s_main", uid)
    proof = read_capture_evidence(A, "s_main")
    assert proven_turns(proof, turns) == [turns[1], turns[3]]
    assert proven_turns({"user_message_id": "u3"}, turns) == [turns[3]]


def test_explicit_only_disables_automation(live):
    agents_reg.update_agent(A, {"memory_policy": {"capture": "review", "write_target": "review"}})
    policy = p1_auto.effective_policy(A)
    assert policy["capture_mode"] == "review"
    p1_core.set_p1_config(A, {"idle_distill": True})
    assert not p1_auto._auto_allowed(policy)
    assert p1_auto.idle_state(A).get("auto_off") is True


@pytest.mark.parametrize(('mode', 'expected'), [('off', 403), ('hindsight', 409)])
def test_capture_ignores_mode_override(live, mode, expected):
    _session('s_mode', msgs=_messages(TEXTS[0]), memory_mode=mode, updated=10.0)
    response = _capture(TestClient(server_app()), session_id='s_mode', memory_mode='native')
    assert response.status_code == expected
    assert not live.calls


def test_capture_model_failure_is_not_empty_success(live, events):
    live.down = True
    result = _capture(TestClient(server_app())).json()
    assert result.get('skipped') == 'model_unavailable'
    assert not events and not p1_core.list_changes(A)


def test_capture_unknown_turn_and_fabricated_excerpt(live):
    live.facts = [_candidate('用户偏好简短邮件', turn_id='missing'),
                  {**_candidate('用户偏好中文答复'), 'excerpt': '虚构摘录'}]
    result = _capture(TestClient(server_app())).json()
    assert result['target'] == 'agent'
    assert result['entry']['sources'][0]['excerpt'] == ''
    assert len(agent_store(A).entries()) == 1


def test_hindsight_timeout_is_degraded_status(live, monkeypatch):
    def timeout(*args, **kwargs):
        raise TimeoutError
    monkeypatch.setattr(p1_core, '_run', timeout)
    assert p1_core.fact_status(A)['hindsight']['state'] == 'unavailable'


def test_idle_retains_too_few_samples(live, monkeypatch):
    monkeypatch.setattr(p1_auto, 'idle_state', lambda *a, **kw: {'due': True, 'due_at': 20})
    for i in range(3):
        _seeded_sample('s_main', f'u{i}', '测试提问', '示例回答内容满足样本长度要求')
    async def insufficient(*a, **kw):
        return {'ok': True, 'skipped': 'too_few_samples'}
    monkeypatch.setattr(p1_auto, '_propose', insufficient)
    asyncio.run(p1_auto.maybe_idle_distill(A))
    assert len(pool.read_pool(A)) == 3


def test_capture_input_uses_only_exact_user_row():
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, HumanMessage
    from ginno_runtime.api.stream.stages.finalize import _capture_input

    messages = [HumanMessage(content="context"), AIMessage(id="u", content="wrong"),
                HumanMessage(id="u", content=[{"type": "image_url", "image_url": "private"},
                                              {"type": "text", "text": "actual question"}]),
                HumanMessage(id="modctx-u", content="injected")]
    ctx = SimpleNamespace(ui_turn_id="u", input_state={"messages": messages}, turn_text=["reply"])
    assert _capture_input(ctx) == ("u", "actual question")
    ctx.ui_turn_id = "unknown"
    assert _capture_input(ctx) == (None, None)
    ctx.input_state = None
    assert _capture_input(ctx) == (None, None)


def test_auto_notice_requires_a_pending_proposal():
    duplicate = {"id": "dup", "kind": "duplicate", "status": "rejected"}
    assert p1_auto._first_proposal_id({"proposals": [duplicate]}) is None
    assert p1_auto._first_proposal_id({"proposals": [duplicate, {"id": "p", "status": "pending"}]}) == "p"
