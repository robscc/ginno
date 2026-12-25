"""P06/P07 记忆边界回归（agent-product-review 技术方案 v1.3 §6 / §9）。

覆盖：A/B/两团队哨兵隔离、off 零写入、团队默认隔离、off 与项目 Hindsight 不冒充私有、
删除与候选并发不复活、实际注入清单、旧数据兼容（legacy memory_scope / 旧全局池混合来源 /
无 frontmatter 旧条目）、公共知识索引不扫私有目录、配置无个人知识源字段。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from ginno_runtime import paths
from ginno_runtime.agents import registry as agents_reg
from ginno_runtime.knowledge import indexer as kb_indexer
from ginno_runtime.memory import agent_drafts, pool
from ginno_runtime.memory.capture import candidate_path, capture_turn
from ginno_runtime.memory.hindsight import bank_for, build_hindsight_tools
from ginno_runtime.memory.inject import build_injection, last_manifest, record_manifest
from ginno_runtime.memory.recall import recall_memory
from ginno_runtime.memory.scope import resolve_scope
from ginno_runtime.memory.store import MemoryStoreError, agent_store
from ginno_runtime.server_shared import _SESSIONS
from ginno_runtime.teams import store as team_store
from ginno_runtime.world_state import MemorySection

pytestmark = pytest.mark.unit

A, B = "dev", "writer"


def _register(sid: str, agent_id: str, **extra) -> str:
    _SESSIONS[sid] = {"agent_id": agent_id, **extra}
    return sid


def _seed_sentinels() -> None:
    agent_store(A).create("SENTINEL-A only dev knows the launch code", actor="user")
    agent_store(B).create("SENTINEL-B only writer knows the recipe", actor="user")
    paths.memory_index_path().write_text("## Global\n- GLOBAL-PREF prefers Chinese answers\n", encoding="utf-8")


def _no_files(*paths_to_check) -> list[str]:
    return [str(p) for p in paths_to_check if p.exists()]


# ---------------------------------------------------------------- scope ----

def test_personal_scope_defaults_match_current_behaviour(isolated_home):
    agents_reg.ensure_seeded()
    scope = resolve_scope(_register("s1", A), actor_agent_id=A)
    assert scope.identity_ok and scope.agent_id == A
    assert scope.read_private and scope.read_global and scope.capture
    assert scope.capture_target == "agent"
    assert scope.to_dict()["read_private"] is True


def test_off_mode_reads_nothing_and_writes_nothing(isolated_home):
    _seed_sentinels()
    scope = resolve_scope(_register("s-off", A, memory_mode="off"), actor_agent_id=A, memory_mode="off")
    assert scope.mode == "off" and not scope.read_private and not scope.read_global and not scope.capture
    private, public, manifest = build_injection(scope, 8000)
    assert private == "" and public == "" and manifest["entries"] == []
    assert {s["reason"] for s in manifest["skipped"]} == {"read_global_off", "read_private_off"}
    assert MemorySection().snapshot(_ctx("s-off", A, "off")) is None
    # 零写入：采集调用不落任何文件
    assert capture_turn(scope, "s-off", "secret turn") is False
    assert _no_files(paths.memory_pool_dir(), agent_store(A).pool_dir) == []
    assert pool.read_pool() == [] and pool.read_pool(A) == []


def test_identity_mismatch_and_unknown_identity_are_denied(isolated_home):
    _seed_sentinels()
    mismatch = resolve_scope(_register("s-m", A), actor_agent_id=B)
    assert not mismatch.identity_ok and mismatch.reasons == ("identity_mismatch",)
    assert not mismatch.read_private and not mismatch.capture
    unknown = resolve_scope(_register("s-u", "ghost"), actor_agent_id="ghost")
    assert unknown.reasons == ("identity_not_found",) and not unknown.read_private
    # 请求体自报别人的 agent_id 不能让别人读到私有记忆
    assert recall_memory("SENTINEL", B, 5, include_global=False, include_private=mismatch.read_private) == []


def test_policy_can_close_private_or_global(isolated_home):
    agents_reg.ensure_seeded()
    agents_reg.update_agent(A, {"memory_policy": {"read_private": False, "read_global": False, "capture": "off"}})
    scope = resolve_scope(_register("s-p", A), actor_agent_id=A)
    assert not scope.read_private and not scope.read_global and not scope.capture
    assert scope.to_dict()["read_global"] is False


# ------------------------------------------------------------ isolation ----

def test_private_capture_never_leaks_to_global_or_other_agent(isolated_home):
    agents_reg.ensure_seeded()
    scope = resolve_scope(_register("s-a", A), actor_agent_id=A)
    assert capture_turn(scope, "s-a", "dev private turn") is True
    assert [e["content"] for e in pool.read_pool(A)] == ["dev private turn"]
    assert pool.read_pool() == []            # 全局池零写入
    assert pool.read_pool(B) == []           # 他人私有池零写入
    assert not paths.memory_pool_dir().exists()


def test_ab_sentinel_isolation_in_prompt_and_recall(isolated_home):
    _seed_sentinels()
    paths.agent_memory_index_path(B).write_text(
        "## Preferences\n- SENTINEL-B pumpernickel reviews\n", encoding="utf-8")
    sec = MemorySection()
    snap_a = sec.snapshot(_ctx("s-a", A))
    text_a = sec.render(snap_a)
    assert "SENTINEL-A" in text_a and "GLOBAL-PREF" in text_a
    assert "SENTINEL-B" not in text_a and "pumpernickel" not in text_a
    text_b = sec.render(sec.snapshot(_ctx("s-b", B)))
    assert "SENTINEL-B" in text_b and "pumpernickel" in text_b and "SENTINEL-A" not in text_b
    # 同一查询，各自只能命中自己的私有块
    hits_a = recall_memory("SENTINEL", A, 10, include_global=False)
    hits_b = recall_memory("SENTINEL", B, 10, include_global=False)
    assert {h["scope"] for h in hits_a} == {"private"} and all("SENTINEL-A" in h["text"] for h in hits_a)
    assert hits_b and all("SENTINEL-A" not in h["text"] for h in hits_b)
    assert any("SENTINEL-B" in h["text"] for h in hits_b)
    assert hits_a[0]["memory_id"] not in {h["memory_id"] for h in hits_b}


def _make_team(name: str, tid: str, agent_id: str) -> str:
    main = _register(f"{tid}-main", agent_id)
    team = team_store.create_team(name, "default", main)
    assert team is not None
    member_sid = _register(f"{tid}-m", agent_id)
    member = team_store.add_member(str(team["id"]), agent_id, member_sid)
    assert member is not None
    return member_sid


def test_team_instances_are_isolated_by_default(isolated_home):
    agents_reg.ensure_seeded()
    sid_t1 = _make_team("One", "team1", A)
    sid_t2 = _make_team("Two", "team2", A)  # 同一 Agent 入两群
    s1 = resolve_scope(sid_t1, actor_agent_id=A)
    s2 = resolve_scope(sid_t2, actor_agent_id=A)
    assert s1.is_team and s2.is_team and s1.team_id != s2.team_id
    # 团队默认：不读 agent 私有、不写私有池、不写全局池
    assert not s1.read_private and s1.read_global and s1.capture
    assert s1.capture_target == "team"
    agent_store(A).create("SENTINEL-A private", actor="user")
    paths.memory_index_path().write_text("- GLOBAL-SHARED-PREF\n", encoding="utf-8")
    snap = MemorySection().snapshot(_ctx(sid_t1, A))
    assert snap["manifest"]["agent_id"] == A and snap["manifest"]["entries"] == []
    assert {x["reason"] for x in snap["manifest"]["skipped"]} == {"team_private_off"}
    text = MemorySection().render(snap)
    assert "SENTINEL-A" not in text and "GLOBAL-SHARED-PREF" in text
    assert capture_turn(s1, sid_t1, "team one turn") and capture_turn(s2, sid_t2, "team two turn")
    assert pool.read_pool() == [] and pool.read_pool(A) == []
    c1, c2 = candidate_path(s1), candidate_path(s2)
    assert "team one turn" in c1.read_text(encoding="utf-8") and "team two turn" not in c1.read_text(encoding="utf-8")
    assert "team two turn" in c2.read_text(encoding="utf-8") and "team one turn" not in c2.read_text(encoding="utf-8")
    # team_private=true 只是总开关：没有本群显式授权条目时仍然不读私有（不跨群暴露）
    agents_reg.update_agent(A, {"memory_policy": {"team_private": True}})
    s1b = resolve_scope(sid_t1, actor_agent_id=A)
    assert not s1b.read_private and s1b.private_grant == ()
    assert "SENTINEL-A" not in MemorySection().render(MemorySection().snapshot(_ctx(sid_t1, A)))


def test_hindsight_bank_is_project_scoped_and_never_impersonates_private(isolated_home):
    _seed_sentinels()
    scope = resolve_scope(_register("s-h", A, memory_mode="hindsight"), actor_agent_id=A, memory_mode="hindsight", project="proj-x")
    assert scope.mode == "hindsight" and not scope.read_private and not scope.capture
    assert MemorySection().snapshot(_ctx("s-h", A, "hindsight")) is None
    assert bank_for("proj-x") != bank_for("default") and bank_for("proj-x").startswith("ginno-")
    # 个人：显式 retain 仍在；团队：默认关闭项目 Bank 写入
    assert {t.name for t in build_hindsight_tools("proj-x", allow_write=False)} == {"memory_recall"}
    team_sid = _make_team("H", "teamh", A)
    from ginno_runtime.tools.memory_tools import build_memory_tools

    names = lambda tools: {t.name for t in tools}  # noqa: E731
    _register("personal", A, type="main")
    assert "hindsight_retain" in names(build_memory_tools("personal", "hindsight", "proj-x"))
    assert "hindsight_retain" not in names(build_memory_tools("unregistered", "hindsight", "proj-x"))
    assert "hindsight_retain" not in names(build_memory_tools(team_sid, "hindsight", "proj-x"))
    agents_reg.update_agent(A, {"memory_policy": {"hindsight_write": True}})
    assert "hindsight_retain" in names(build_memory_tools(team_sid, "hindsight", "proj-x"))


# ------------------------------------------- delete vs candidate races ----

def test_delete_tombstone_blocks_revival_and_stale_revision(isolated_home):
    agents_reg.ensure_seeded()
    store = agent_store(A)
    entry = store.create("to be deleted")
    rev = entry.revision
    assert store.delete(entry.id, expected_revision=rev) is True
    assert store.get(entry.id) is None
    # 同 id 迟到写入 / 旧草稿复活 → 拒绝
    with pytest.raises(MemoryStoreError) as exc:
        store.create("resurrected", entry_id=entry.id)
    assert exc.value.code == "entry_deleted" and exc.value.status == 409
    # 版本冲突不覆盖
    other = store.create("still here")
    store.update(other.id, text="edited once")
    with pytest.raises(MemoryStoreError) as conflict:
        store.update(other.id, text="stale overwrite", expected_revision=1)
    assert conflict.value.code == "revision_conflict" and conflict.value.current_revision == 2
    assert store.get(other.id).text == "edited once"
    # 删除后再删除 / 不存在 → 404
    with pytest.raises(MemoryStoreError) as twice:
        store.delete(entry.id)
    assert twice.value.status == 404
    with pytest.raises(MemoryStoreError) as missing:
        store.delete("0" * 32)
    assert missing.value.status == 404


def test_draft_accept_clears_only_confirmed_samples_and_refuses_on_change(isolated_home):
    agents_reg.ensure_seeded()
    store = agent_store(A)
    for i in range(3):
        pool.append_to_pool("s", A, f"sample {i}", target="agent")
    built = agent_drafts.build_agent_draft(A)
    assert built["ok"] and len(built["draft"]["sample_ids"]) == 3
    pool.append_to_pool("s", A, "arrived after draft", target="agent")
    # 草稿基于旧版本时有人在改条目 → 拒绝覆盖
    store.create("edited meanwhile")
    refused = agent_drafts.accept_agent_draft(A, built["draft"]["id"])
    assert refused == {"ok": False, "error": "memory_changed", "current_revision": store.revision}
    assert pool_count(A) == 4
    forced = agent_drafts.accept_agent_draft(A, built["draft"]["id"], content="- distilled", force=True)
    assert forced["ok"] and forced["cleared"] == 3
    assert [e["content"] for e in pool.read_pool(A)] == ["arrived after draft"]
    entry = store.get(forced["entry_id"])
    assert entry is not None and entry.text == "- distilled" and entry.actor == "distill"
    # 删除该条目后，重新接受同一草稿不会复活
    assert agent_drafts.accept_agent_draft(A, built["draft"]["id"])["error"] == "not_pending"
    store.delete(forced["entry_id"])
    assert store.get(forced["entry_id"]) is None
    with pytest.raises(MemoryStoreError):
        store.create("x", entry_id=forced["entry_id"])


pool_count = lambda agent_id: len(pool.read_pool(agent_id))  # noqa: E731
def test_reject_keeps_pool_for_redistill(isolated_home):
    agents_reg.ensure_seeded()
    for i in range(3):
        pool.append_to_pool("s", A, f"sample {i}", target="agent")
    built = agent_drafts.build_agent_draft(A)
    assert agent_drafts.reject_agent_draft(A, built["draft"]["id"]) == {"ok": True, "pool_entries": 3}
    assert agent_drafts.list_agent_drafts(A, status="pending") == []
    assert pool_count(A) == 3


def test_share_requires_explicit_call_and_is_idempotent(isolated_home):
    agents_reg.ensure_seeded()
    store = agent_store(A)
    entry = store.create("shared fact")
    assert paths.memory_index_path().exists() is False
    first = store.share_to_global(entry.id, expected_revision=1)
    assert first == {"ok": True, "shared": True, "duplicate": False, "revision": 1, "_shared_text": entry.text}
    again = store.share_to_global(entry.id)
    assert again["duplicate"] is True and "_shared_text" not in again
    text = paths.memory_index_path().read_text(encoding="utf-8")
    assert text.count("shared fact") == 1 and f"shared from agent:{A}" in text
    # 源条目更新后再分享 → 新版本追加，旧公开副本保留（边界明确）
    store.update(entry.id, text="shared fact v2")
    store.share_to_global(entry.id)
    assert paths.memory_index_path().read_text(encoding="utf-8").count("shared fact") == 2


# ---------------------------------------------------- actual manifest ----

def test_injection_manifest_reports_selected_and_skipped(isolated_home):
    agents_reg.ensure_seeded()
    store = agent_store(A)
    pinned = store.create("PINNED-ENTRY " + "p" * 50, pinned=True)
    recent = store.create("RECENT-ENTRY " + "r" * 50)
    big = store.create("BIG-ENTRY " + "b" * 400)
    # 旧文件（无 frontmatter）只读、不注入
    (store.entries_dir / "old-note.md").write_text("LEGACY-UNPARSED notes\n", encoding="utf-8")
    scope = resolve_scope(_register("s-m", A), actor_agent_id=A)
    private, public, manifest = build_injection(scope, budget=300)
    ids = [e["id"] for e in manifest["entries"]]
    assert ids == [pinned.id, recent.id]  # 固定优先，其后按时间
    assert {s["entry_id"]: s["reason"] for s in manifest["skipped"]} == {big.id: "budget", "old-note": "legacy_unparsed"}
    assert "PINNED-ENTRY" in private and "BIG-ENTRY" not in private and "LEGACY-UNPARSED" not in private
    assert manifest["truncated"] is True and manifest["budget"] == 300
    record_manifest("s-m", manifest)
    assert last_manifest("s-m")["entries"][0]["id"] == pinned.id
    # 索引里的投影块可重建，用户手写内容原样保留
    paths.agent_memory_index_path(A).write_text("# Dev Agent Memory\n\nUSER WRITTEN LINE\n", encoding="utf-8")
    store.rebuild_index()
    idx = paths.agent_memory_index_path(A).read_text(encoding="utf-8")
    assert "USER WRITTEN LINE" in idx and "[old-note] (legacy, read-only)" in idx and pinned.id in idx
    assert "USER WRITTEN LINE" in store.user_index() and "Entries" not in store.user_index()


# ------------------------------------------------------- legacy compat ----

def test_legacy_memory_scope_maps_to_policy_and_bad_values_rejected(isolated_home):
    agents_reg.ensure_seeded()
    cfg = agents_reg.update_agent(A, {"memory_scope": "off"})
    assert cfg.memory_policy["read_private"] is False and cfg.memory_policy["capture"] == "off"
    cfg = agents_reg.update_agent(B, {"memory_scope": "global"})
    assert cfg.memory_policy["read_private"] is False and cfg.memory_policy["read_global"] is True
    # 坏值：整份旧文件仍可读（回退默认），API 写入严格拒绝
    p = paths.agents_dir() / "writer.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    data["memory_policy"] = {"capture": "sometimes", "future_field": 1}
    p.write_text(json.dumps(data), encoding="utf-8")
    # 全是坏值的文件按老默认（先审）回落：证据不足不自动保存，也不迁到全自动
    assert agents_reg.get_agent(B).memory_policy == agents_reg.LEGACY_MEMORY_POLICY
    with pytest.raises(ValueError):
        agents_reg.update_agent(A, {"memory_policy": {"capture": "sometimes"}})
    with pytest.raises(ValueError):
        agents_reg.update_agent(A, {"memory_policy": {"schema_version": 9}})  # 未知未来字段拒绝写入


def test_legacy_global_pool_with_agent_turns_freezes_auto_apply(isolated_home, monkeypatch):
    pool.append_to_pool("s", "dev", "legacy mixed turn")  # 旧采集路径：全局池带 agent_id
    from ginno_runtime.memory.summarize import auto_apply_draft, create_draft, read_draft

    assert pool.pool_is_mixed(pool.read_pool())
    _patch_distill_model(monkeypatch, "## Preferences\n- legacy distilled")
    built = asyncio.run(create_draft(trigger="auto"))
    assert built["ok"] and built["id"], built
    meta = read_draft(built["id"])["meta"]
    assert meta["mixed_origin"] is True and meta["requires_review"] is True
    assert auto_apply_draft(built["id"]) == {"ok": False, "error": "review_required"}


def test_pure_global_pool_keeps_auto_apply(isolated_home, monkeypatch):
    from ginno_runtime.memory.summarize import auto_apply_draft, create_draft, read_draft

    pool.append_to_pool("s", None, "pure global turn")
    _patch_distill_model(monkeypatch, "## Preferences\n- pure distilled")
    built = asyncio.run(create_draft(trigger="auto"))
    assert read_draft(built["id"])["meta"]["mixed_origin"] is False
    assert auto_apply_draft(built["id"])["ok"] is True


def _patch_distill_model(monkeypatch, text: str) -> None:
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    monkeypatch.setattr(
        "ginno_runtime.memory.summarize.build_model",
        lambda *_: ScriptedChatModel(scripts=[script(text=text)]),
    )


def test_legacy_entries_are_read_only_until_explicit_import(isolated_home):
    agents_reg.ensure_seeded()
    store = agent_store(A)
    (store.entries_dir / "hand-written.md").write_text("hand written notes\n", encoding="utf-8")  # type: ignore[union-attr]
    (store.entries_dir / "hand-written.md").chmod(0o600)
    legacy = next(e for e in store.entries() if e.id == "hand-written")
    assert legacy.legacy is True
    with pytest.raises(MemoryStoreError) as exc:
        store.update("hand-written", text="edit")
    assert exc.value.code == "legacy_read_only"
    imported = store.import_legacy("hand-written")
    assert imported.legacy is False and imported.revision == 1
    body = (store.entries_dir / "hand-written.md").read_text(encoding="utf-8")  # type: ignore[union-attr]
    assert body.startswith("---\nid: hand-written\n") and "hand written notes" in body
    assert store.update("hand-written", text="edited after import").revision == 2


def test_fork_copies_policy_but_not_private_memory(isolated_home):
    agents_reg.ensure_seeded()
    agents_reg.update_agent(A, {"memory_policy": {"read_global": False}})
    agent_store(A).create("PRIVATE-DEV-FACT")
    fork = agents_reg.fork_agent(A, "dev-fork")
    assert fork.memory_policy["read_global"] is False
    assert agent_store("dev-fork").entries() == []
    assert not (paths.agents_dir() / "dev-fork" / ".memory").exists()


# ------------------------------------------------------------ P07 ----------

def test_no_personal_knowledge_source_and_public_index_skips_private_dirs(isolated_home, tmp_path):
    agents_reg.ensure_seeded()
    agent_store(A).create("PRIVATE-DEV-FACT for index test")
    fields = set(agents_reg.AgentConfig.__dataclass_fields__)
    assert not {f for f in fields if "knowledge" in f or "vault" in f or "source" in f}
    from ginno_runtime.knowledge.config import KnowledgeConfig

    assert not {f for f in KnowledgeConfig.__dataclass_fields__ if "agent" in f}
    vault = tmp_path / "vault"
    (vault / "Raw").mkdir(parents=True)
    (vault / "Raw" / "note.md").write_text("# Public note\nPUBLIC-WIKI-FACT\n", encoding="utf-8")
    index = kb_indexer.get_indexer(vault, 0)
    texts = " ".join(e.summary for e in index.get_entries())
    assert "PUBLIC-WIKI-FACT" in texts and "PRIVATE-DEV-FACT" not in texts
    # 另开（fork）不改原挂载：新 fork 没有自己的 vault / 知识源配置
    agents_reg.fork_agent(A, "dev-fork2")
    assert "vault_path" not in json.loads((paths.agents_dir() / "dev-fork2.json").read_text(encoding="utf-8"))


# ------------------------------------------------------------- ctx ----------

def _ctx(session_id: str, agent_id: str, memory_mode: str = "native"):
    from ginno_runtime.world_state import SessionCtx

    _register(session_id, agent_id, memory_mode=memory_mode)
    return SessionCtx(session_id=session_id, agent_id=agent_id, project_slug="default",
                      tool_policy={"memory_mode": memory_mode})


# ------------------------------------------- private auto-distill ----------

def test_private_auto_distill_only_builds_pending_drafts_for_the_agent(isolated_home, monkeypatch):
    from types import SimpleNamespace

    from ginno_runtime.memory.capture import maybe_auto_distill_private

    agents_reg.ensure_seeded()
    monkeypatch.setattr(agent_drafts, "MIN_DRAFT_SAMPLES", 2)
    agents_reg.update_agent(A, {"memory_policy": dict(agents_reg.LEGACY_MEMORY_POLICY)})   # 先审：阈值路径才起草
    cfg = SimpleNamespace(pool_flush_threshold=1)
    personal = resolve_scope(_register("s-ad", A), actor_agent_id=A)
    assert maybe_auto_distill_private(personal, cfg) is False  # 样本不足
    pool.append_to_pool("s-ad", A, "one", target="agent")
    assert maybe_auto_distill_private(personal, cfg) is False
    pool.append_to_pool("s-ad", A, "two", target="agent")
    assert maybe_auto_distill_private(personal, cfg) is True
    pending = agent_drafts.list_agent_drafts(A, status="pending")
    assert len(pending) == 1 and pending[0]["source"] == "distill"
    assert maybe_auto_distill_private(personal, cfg) is False  # 已有待审 → 不重复起草原型
    assert agent_drafts.list_agent_drafts(B) == []
    # 团队实例：候选不自动提炼；关闭采集：不提炼
    team_sid = _make_team("AD", "teamad", A)
    assert maybe_auto_distill_private(resolve_scope(team_sid, actor_agent_id=A), cfg) is False
    agents_reg.update_agent(A, {"memory_policy": {"capture": "off"}})
    assert maybe_auto_distill_private(resolve_scope("s-ad", actor_agent_id=A), cfg) is False
