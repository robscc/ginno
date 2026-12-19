"""P06/P08 团队与身份不明会话的记忆隔离回归（主审隔离复现 → 修复前后对照）。

复现矩阵（修复前全部漏成「个人会话」：read_private=True、capture_target='agent'）：
* 团队主会话（type=team，名册命中 member=None）
* 团队成员 / 子树（subagent 子会话继承父会话的团队）
* 声明了团队类型但名册缺失 / 名册异常
* sid 有值但身份失效（任何登记处都查不到 / 成员被移除 / 换绑）
* team_private 全局布尔开关不得跨群暴露
* 团队候选审核确认路径、私有条目授权、默认先审与显式自动保存
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from ginno_runtime import paths
from ginno_runtime.agents import registry as agents_reg
from ginno_runtime.memory import agent_drafts, pool, team_candidates
from ginno_runtime.memory.capture import candidate_path, capture_turn, maybe_auto_distill_private
from ginno_runtime.memory.inject import build_injection
from ginno_runtime.memory.scope import resolve_scope
from ginno_runtime.memory.store import agent_store
from ginno_runtime.server_shared import _SESSIONS
from ginno_runtime.teams import store as team_store

pytestmark = pytest.mark.unit

A, B = "dev", "writer"
SENTINEL = "SENTINEL-A only dev knows the launch code"


def _register(sid: str, agent_id: str, **extra) -> str:
    _SESSIONS[sid] = {"agent_id": agent_id, **extra}
    return sid


def _team(tid: str, *, main_agent: str = A, member_agent: str = A, main_type: str = "team") -> dict:
    """tid 作团队 id 不方便（store 自生成）——返回 {'team','main','member'} 三个句柄。"""
    main = _register(f"{tid}-main", main_agent, type=main_type)
    team = team_store.create_team(tid, "default", main)
    assert team is not None
    member_sid = _register(f"{tid}-m", member_agent, type="team-member", parent_session_id=main)
    member = team_store.add_member(str(team["id"]), member_agent, member_sid)
    assert member is not None
    return {"team": team, "main": main, "member": member_sid, "iid": str(member["instance_id"])}


def _private_written() -> list[str]:
    return [str(p) for p in (agent_store(A).pool_dir, agent_store(B).pool_dir, paths.memory_pool_dir()) if p.exists()]


# ============================================================ 主审复现 ====

def test_repro_team_main_session_is_team_not_personal(isolated_home):
    """复现 1：type=team + 名册 (T, None)。修复前 read_private=True / capture_target='agent'。"""
    agents_reg.ensure_seeded()
    agent_store(A).create(SENTINEL, actor="user")
    h = _team("main")
    s = resolve_scope(h["main"], actor_agent_id=A)
    assert s.identity_ok and s.is_team and s.team_role == "main" and s.instance_id == ""
    assert s.read_private is False and s.read_global is True
    assert s.capture_target == "team"
    _private, public, manifest = build_injection(s, 8000)
    assert SENTINEL not in _private and manifest["entries"] == []
    assert {x["reason"] for x in manifest["skipped"]} == {"team_private_off"}
    # 采集只落团队根候选文件；私有池 / 全局池 / TEAM.md 零写入（发布必须人工确认）
    assert capture_turn(s, h["main"], "lead turn") is True
    assert candidate_path(s) == paths.teams_dir() / h["team"]["id"] / "memory-candidates.jsonl"
    assert "lead turn" in candidate_path(s).read_text(encoding="utf-8")
    assert _private_written() == [] and not paths.team_md_path(h["team"]["id"]).exists()


def test_repro_patched_meta_and_roster_like_main_review(isolated_home, monkeypatch):
    """主审的 patch 式复现：meta={agent_id:'dev',type:'team'} + team_of_session→({'id':'T'},None)。"""
    from ginno_runtime.session_meta import _resolve_session_meta
    agents_reg.ensure_seeded()
    agent_store(A).create(SENTINEL, actor="user")
    monkeypatch.setattr("ginno_runtime.session_meta._resolve_session_meta",
                        lambda sid: {"agent_id": A, "type": "team"} if sid == "synthetic-team" else _resolve_session_meta(sid))
    monkeypatch.setattr(team_store, "team_of_session", lambda sid: ({"id": "T"}, None) if sid == "synthetic-team" else None)
    s = resolve_scope("synthetic-team", actor_agent_id=A)
    assert s.is_team and s.team_id == "T" and s.read_private is False and s.capture_target == "team"
    assert build_injection(s, 8000)[0] == ""


def test_repro_team_member_without_roster_is_denied(isolated_home):
    """复现 2：type=team-member 但名册查不到（被移除 / 孤儿 / 团队已删）。"""
    agents_reg.ensure_seeded()
    agent_store(A).create(SENTINEL, actor="user")
    sid = _register("orphan", A, type="team-member")
    s = resolve_scope(sid, actor_agent_id=A)
    assert not s.identity_ok and s.reasons == ("team_roster_missing",)
    assert s.read_private is False and s.capture is False and s.capture_target is None
    assert build_injection(s, 8000)[0] == ""
    assert capture_turn(s, sid, "orphan turn") is False and _private_written() == []
    # 成员被移除后其会话立刻失去一切私有访问（退出即撤销）
    h = _team("removed")
    before = resolve_scope(h["member"], actor_agent_id=A)
    assert before.is_team and before.team_role == "member"
    assert team_store.remove_member(h["team"]["id"], h["iid"]) is True
    after = resolve_scope(h["member"], actor_agent_id=A)
    assert not after.identity_ok and after.reasons == ("team_roster_missing",)
    assert build_injection(after, 8000)[0] == "" and SENTINEL not in json.dumps(after.to_dict())


def test_repro_synthetic_sid_with_or_without_actor_is_denied(isolated_home):
    """复现 3：resolve_scope('synthetic') —— sid 有值但任何登记处都查不到。"""
    agents_reg.ensure_seeded()
    agent_store(A).create(SENTINEL, actor="user")
    for actor in (None, A):
        s = resolve_scope("synthetic", actor_agent_id=actor)
        assert not s.identity_ok and s.reasons == ("session_not_found",), actor
        assert s.read_private is False and s.capture is False and s.hindsight_write is False
        assert build_injection(s, 8000)[0] == "" and capture_turn(s, "synthetic", "x") is False
    # 对照：无 sid 的 CLI 直调仍信任运行时 actor（没有可核验的会话记录，也没有可冒充的 sid）
    assert resolve_scope(None, actor_agent_id=A).read_private is True
    assert _private_written() == []


def test_subagent_subtree_inherits_parent_team(isolated_home):
    agents_reg.ensure_seeded()
    agent_store(A).create(SENTINEL, actor="user")
    h = _team("sub")
    child = _register("sub-child", A, type="subagent", parent_session_id=h["member"])
    s = resolve_scope(child, actor_agent_id=A)
    assert s.is_team and s.team_role == "subtree" and s.team_id == h["team"]["id"] and s.instance_id == h["iid"]
    assert s.read_private is False and s.capture_target == "team"
    assert capture_turn(s, child, "child turn") is True
    assert "child turn" in candidate_path(s).read_text(encoding="utf-8")
    assert candidate_path(s).parent == paths.team_member_notes_dir(h["team"]["id"], h["iid"])
    assert _private_written() == []
    # 个人会话的子树仍是个人会话（正向对照）
    personal = _register("p-parent", A, type="main")
    pchild = _register("p-child", A, type="subagent", parent_session_id=personal)
    ps = resolve_scope(pchild, actor_agent_id=A)
    assert not ps.is_team and ps.read_private is True and ps.capture_target == "agent"
    assert SENTINEL in build_injection(ps, 8000)[0]


def test_broken_roster_denies_unknown_origin_sessions_only(isolated_home):
    agents_reg.ensure_seeded()
    agent_store(A).create(SENTINEL, actor="user")
    paths.teams_dir().mkdir(parents=True, exist_ok=True)
    (paths.teams_dir() / "t_broken.json").write_text("{not json", encoding="utf-8")
    untyped = resolve_scope(_register("u", A), actor_agent_id=A)
    assert not untyped.identity_ok and untyped.reasons == ("team_roster_unreadable",)
    assert untyped.read_private is False
    # 明确的个人类型不受别的团队坏文件牵连
    typed = resolve_scope(_register("t", A, type="main"), actor_agent_id=A)
    assert typed.identity_ok and not typed.is_team and typed.read_private is True
    (paths.teams_dir() / "t_broken.json").unlink()
    assert resolve_scope("u", actor_agent_id=A).identity_ok  # 索引恢复 → 回到个人


def test_roster_lookup_exception_and_malformed_roster_deny(isolated_home, monkeypatch):
    agents_reg.ensure_seeded()
    sid = _register("x", A, type="team")
    monkeypatch.setattr(team_store, "team_of_session", lambda _sid: (_ for _ in ()).throw(OSError("boom")))
    assert resolve_scope(sid, actor_agent_id=A).reasons == ("team_roster_unreadable",)
    monkeypatch.setattr(team_store, "team_of_session", lambda _sid: ({"id": "T"}, {"instance_id": ""}))
    assert resolve_scope(sid, actor_agent_id=A).reasons == ("team_roster_unreadable",)


def test_rebound_member_session_is_denied(isolated_home):
    """名册记着实例属于 writer，会话却被换绑到 dev → 两边的私有记忆都不读。"""
    agents_reg.ensure_seeded()
    agent_store(A).create(SENTINEL, actor="user")
    agent_store(B).create("SENTINEL-B only writer", actor="user")
    h = _team("rebound", member_agent=B)
    _SESSIONS[h["member"]]["agent_id"] = A
    s = resolve_scope(h["member"], actor_agent_id=A)
    assert not s.identity_ok and s.reasons == ("team_member_mismatch",)
    text = build_injection(s, 8000)[0]
    assert "SENTINEL" not in text and capture_turn(s, h["member"], "x") is False


# ================================================== team_private 不跨群 ====

def test_team_private_switch_never_exposes_across_teams_without_grant(isolated_home):
    agents_reg.ensure_seeded()
    keep = agent_store(A).create(SENTINEL, actor="user")
    secret = agent_store(A).create("SENTINEL-UNGRANTED not for any team", actor="user")
    paths.agent_memory_index_path(A).write_text("## Preferences\n- INDEX-WORDS dev only\n", encoding="utf-8")
    t1, t2 = _team("g1"), _team("g2")
    agents_reg.update_agent(A, {"memory_policy": {"team_private": True}})  # 仅角色级全局布尔开关
    s1, s2 = resolve_scope(t1["member"], actor_agent_id=A), resolve_scope(t2["member"], actor_agent_id=A)
    assert not s1.read_private and not s2.read_private and s1.private_grant == ()
    # 布尔形式（private_memory: true）不算授权：必须「所选条目」
    team_store.patch_member(t1["team"]["id"], t1["iid"], {"private_memory": True})
    assert resolve_scope(t1["member"], actor_agent_id=A).read_private is False
    # 只给群 1 的这个实例授权一条
    team_store.patch_member(t1["team"]["id"], t1["iid"], {"private_memory": {"entries": [keep.id]}})
    s1, s2 = resolve_scope(t1["member"], actor_agent_id=A), resolve_scope(t2["member"], actor_agent_id=A)
    assert s1.read_private and s1.private_grant == (keep.id,)
    assert s2.read_private is False
    private, _pub, manifest = build_injection(s1, 8000)
    assert SENTINEL in private and [e["id"] for e in manifest["entries"]] == [keep.id]
    assert "SENTINEL-UNGRANTED" not in private and "INDEX-WORDS" not in private  # 不带索引原话、不带未授权条目
    assert build_injection(s2, 8000)[0] == ""
    assert {x["scope"] for x in build_injection(s2, 8000)[2]["skipped"]} >= {"agent"}
    # 同群另一个实例（不同角色）拿不到；总开关关掉后已授权的群也读不到
    other = _register("g1-other", B, type="team-member", parent_session_id=t1["main"])
    team_store.add_member(t1["team"]["id"], B, other)
    assert resolve_scope(other, actor_agent_id=B).read_private is False
    agents_reg.update_agent(A, {"memory_policy": {"team_private": False}})
    assert resolve_scope(t1["member"], actor_agent_id=A).read_private is False
    # 删除条目 → 授权自动失效（墓碑不复活）
    agents_reg.update_agent(A, {"memory_policy": {"team_private": True}})
    agent_store(A).delete(secret.id)
    assert resolve_scope(t1["member"], actor_agent_id=A).read_private is True
    agent_store(A).delete(keep.id)
    s1 = resolve_scope(t1["member"], actor_agent_id=A)
    assert s1.read_private is False and s1.private_grant == () and build_injection(s1, 8000)[0] == ""


def test_archived_team_keeps_isolation_and_stops_capture(isolated_home):
    agents_reg.ensure_seeded()
    agent_store(A).create(SENTINEL, actor="user")
    h = _team("arch")
    team_store.update_team(h["team"]["id"], {"archived": True})
    s = resolve_scope(h["member"], actor_agent_id=A)
    assert s.is_team and s.team_archived and "team_archived" in s.reasons
    assert s.read_private is False and s.capture is False and s.capture_target is None
    assert capture_turn(s, h["member"], "x") is False and _private_written() == []
    agents_reg.update_agent(A, {"memory_policy": {"hindsight_write": True}})
    assert resolve_scope(h["member"], actor_agent_id=A, memory_mode="hindsight").hindsight_write is False


# ======================================================= 团队候选审核 ====

def test_team_candidates_need_explicit_confirmed_review(isolated_home):
    agents_reg.ensure_seeded()
    h = _team("cand", member_agent=B)
    s = resolve_scope(h["member"], actor_agent_id=B)
    tid = h["team"]["id"]
    assert capture_turn(s, h["member"], "deploy on fridays is risky", turn_id="turn-1") is True
    assert capture_turn(s, h["member"], "deploy on fridays is risky", turn_id="turn-1") is False  # 去重
    assert capture_turn(resolve_scope(h["main"], actor_agent_id=A), h["main"], "team convention: review first", turn_id="turn-2")
    pending = team_candidates.list_candidates(tid)
    assert [c["content"] for c in pending] == ["deploy on fridays is risky", "team convention: review first"]
    assert pending[0]["instance_id"] == h["iid"] and pending[1]["instance_id"] == ""
    # 候选落盘 ≠ 发布：notes / TEAM.md / 私有池 / 全局池 都没动
    notes = paths.team_member_notes_dir(tid, h["iid"]) / "notes.md"
    assert not notes.exists() and not paths.team_md_path(tid).exists() and _private_written() == []
    member_cid, main_cid = pending[0]["id"], pending[1]["id"]
    assert team_candidates.review_candidates(tid, [member_cid], action="accept")["error"] == "confirm_required"
    assert team_candidates.review_candidates(tid, [member_cid], action="publish")["error"] == "invalid_action"
    assert team_candidates.review_candidates(tid, ["nope"], action="reject")["error"] == "unknown_or_resolved_candidates"
    # 接受成员候选：默认进该实例 notes，不进 TEAM.md
    ok = team_candidates.review_candidates(tid, [member_cid], action="accept", confirm=True)
    assert ok["ok"] and ok["resolved"] == [{"id": member_cid, "action": "accept", "target": "notes"}]
    assert notes.read_text(encoding="utf-8") == "- deploy on fridays is risky\n" and not paths.team_md_path(tid).exists()
    # 拒绝主会话候选：丢弃、不复活；重放同回合不再进候选
    assert team_candidates.review_candidates(tid, [main_cid], action="reject")["ok"]
    assert team_candidates.list_candidates(tid) == []
    assert team_candidates.review_candidates(tid, [member_cid], action="reject")["error"] == "unknown_or_resolved_candidates"
    assert capture_turn(s, h["member"], "deploy on fridays is risky", turn_id="turn-1") is False
    assert team_candidates.list_candidates(tid) == []
    # 显式 target=team 才进 TEAM.md（全员可见，必须确认）
    assert capture_turn(s, h["member"], "standup at 10", turn_id="turn-3")
    cid = team_candidates.list_candidates(tid)[0]["id"]
    assert team_candidates.review_candidates(tid, [cid], action="accept", target="team", confirm=True)["ok"]
    assert paths.team_md_path(tid).read_text(encoding="utf-8") == "- standup at 10\n"
    assert notes.read_text(encoding="utf-8") == "- deploy on fridays is risky\n"


# ================================================ 默认先审 / 自动保存 ====

def test_accept_requires_reviewed_text_not_raw_samples(isolated_home):
    agents_reg.ensure_seeded()
    for i in range(3):
        pool.append_to_pool("s", A, f"raw sample {i}", target="agent")
    built = agent_drafts.build_agent_draft(A)
    assert "raw sample 0" in built["draft"]["text"]
    assert agent_drafts.accept_agent_draft(A, built["draft"]["id"])["error"] == "content_required"
    assert agent_store(A).entries() == [] and len(pool.read_pool(A)) == 3
    ok = agent_drafts.accept_agent_draft(A, built["draft"]["id"], content="- distilled conclusion")
    assert ok["ok"] and agent_store(A).get(ok["entry_id"]).text == "- distilled conclusion"


def test_capture_policy_default_reviews_and_explicit_auto_save(isolated_home, monkeypatch):
    import asyncio

    agents_reg.ensure_seeded()
    assert agents_reg.get_agent(A).memory_policy["capture"] == "auto"  # 默认
    sid = _register("auto", A, type="main")
    s = resolve_scope(sid, actor_agent_id=A)
    assert s.capture and s.passive_capture  # auto = 采集回合，提炼后先审（没有任何自动应用）
    agents_reg.update_agent(A, {"memory_policy": {"capture": "review"}})
    s = resolve_scope(sid, actor_agent_id=A)
    assert s.capture and not s.passive_capture  # review = 不被动采集回合，显式 memory_save 仍可
    assert capture_turn(s, sid, "explicit save") is True
    assert [e["content"] for e in pool.read_pool(A)] == ["explicit save"]  # 显式保存仍进本人私有池待审
    pool.clear_pool(agent_id=A)

    # auto-save：LLM 提炼成结论后自动写入**本人私有**记忆；原文不入；失败留在待审区
    monkeypatch.setattr(agent_drafts, "MIN_DRAFT_SAMPLES", 2)
    agents_reg.update_agent(A, {"memory_policy": {"capture": "auto-save"}})
    s = resolve_scope(sid, actor_agent_id=A)
    assert s.passive_capture

    class Fake:
        def __init__(self, text):
            self.content = text

        async def ainvoke(self, _msgs):
            if isinstance(self.content, Exception):
                raise self.content
            return self

    calls = []

    def fake_build(*_a, **_k):
        return Fake(calls.pop(0))

    monkeypatch.setattr("ginno_runtime.models.build_model", fake_build)
    monkeypatch.setattr("ginno_runtime.knowledge.config.load_knowledge_config",
                        lambda: SimpleNamespace(summarize_model="x", summarize_model_id="", semantic_weight=0.0))
    pool.append_to_pool(sid, A, "raw one", target="agent")
    pool.append_to_pool(sid, A, "raw two", target="agent")
    assert maybe_auto_distill_private(s, SimpleNamespace(pool_flush_threshold=1)) is True
    calls.append(RuntimeError("llm down"))
    assert asyncio.run(agent_drafts.auto_save_private(A)) is False
    assert agent_store(A).entries() == [] and len(agent_drafts.list_agent_drafts(A, status="pending")) == 1
    calls.append("- dev prefers checklists before executing multi-step tasks")
    assert asyncio.run(agent_drafts.auto_save_private(A)) is True
    entries = agent_store(A).entries()
    assert [e.text for e in entries] == ["- dev prefers checklists before executing multi-step tasks"]
    assert entries[0].actor == "distill" and pool.read_pool(A) == []
    assert agent_drafts.list_agent_drafts(A, status="pending") == []
    assert agent_drafts.list_agent_drafts(A, status="accepted")[0]["auto_saved"] is True
    # 不发布、不共享：全局 MEMORY.md 与全局草稿队列零写入
    global_text = paths.memory_index_path().read_text(encoding="utf-8") if paths.memory_index_path().exists() else ""
    assert "checklists" not in global_text and "raw one" not in global_text
    from ginno_runtime.memory.summarize import has_draft

    assert not has_draft()
    with pytest.raises(ValueError):
        agents_reg.update_agent(B, {"memory_policy": {"capture": "auto-publish"}})  # 没有「自动发布」这种策略


def test_off_and_hindsight_never_capture_or_read_private(isolated_home):
    agents_reg.ensure_seeded()
    agent_store(A).create(SENTINEL, actor="user")
    h = _team("oh")
    off = resolve_scope(h["member"], actor_agent_id=A, memory_mode="off")
    assert not off.read_private and not off.read_global and not off.capture and not off.hindsight_write
    hind = resolve_scope(h["member"], actor_agent_id=A, memory_mode="hindsight")
    assert not hind.read_private and not hind.capture and not hind.hindsight_write
    assert build_injection(hind, 8000)[:2] == ("", "")
