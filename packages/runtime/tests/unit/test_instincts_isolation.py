"""P12 本能按智能体隔离（docs/agent-product-review 技术方案 §8.1 / 验收 P12）。

覆盖：同项目同名规则 A/B 隔离（列表、注入、反馈、冲突、导出、技能草稿）、
未知旧规则零注入（旧库冻结隔离、不自动迁移）、团队零采样、身份不明跳过、
learn/apply 策略、跨人 ID 404、旧无作用域入口 400、导入预览/重建 ID/混合
批次/墓碑、复制不带样本、归档冻结。

只用隔离的临时 GINNO_HOME（isoled_home），不触碰真实数据。
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ginno_runtime import server_shared
from ginno_runtime.agents.registry import create_agent, fork_agent, get_agent, update_agent
from ginno_runtime.api import instincts as api_mod
from ginno_runtime.instincts import (
    build_instinct_context,
    capture,
    list_instincts,
    maybe_analyze,
    observe,
    resolve_scope,
)
from ginno_runtime.instincts import evolve as evolve_mod
from ginno_runtime.instincts import legacy, store
from ginno_runtime.instincts.observer import capture_correction_signal, run_observer
from ginno_runtime.instincts.types import Instinct

pytestmark = pytest.mark.unit


@pytest.fixture
def two_agents(isolated_home, monkeypatch):
    monkeypatch.setattr("ginno_runtime.instincts.types._read_settings", lambda: {})
    create_agent({"id": "alpha", "name": "Alpha"})
    create_agent({"id": "beta", "name": "Beta"})
    return "alpha", "beta"


def _rule(agent: str, iid: str, trigger: str, behavior: str, conf: float = 0.8,
          status: str = "active", slug: str = "demo") -> Instinct:
    return store.save_instinct(Instinct(
        id=iid, agent_id=agent, trigger=trigger, behavior=behavior, confidence=conf,
        domain="tool-usage", scope="project", project_slug=slug, source="manual",
        status=status,
    ))


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(api_mod.router)
    app.include_router(api_mod.agent_router)
    return TestClient(app)


# ── 存储/列表 ───────────────────────────────────────────────────────────


def test_same_id_same_project_rules_are_isolated(two_agents):
    """同项目、同 ID、同 trigger 的规则各写各的：列表/读取互不可见。"""
    _rule("alpha", "r1", "清理 build 目录时", "先列文件再删")
    _rule("beta", "r1", "清理 build 目录时", "直接删，不要问")
    assert [i.behavior for i in list_instincts("alpha")] == ["先列文件再删"]
    assert [i.behavior for i in list_instincts("beta")] == ["直接删，不要问"]
    roots = {i.agent_id for i in (store.get_instinct("alpha", "r1"), store.get_instinct("beta", "r1"))}
    assert roots == {"alpha", "beta"}
    assert store.agent_instincts_root("alpha") != store.agent_instincts_root("beta")
    # 软删只影响本人
    assert store.delete_instinct("alpha", "r1") is True
    assert store.get_instinct("alpha", "r1").status == "pruned"
    assert store.get_instinct("beta", "r1").status == "active"


def test_no_agent_id_means_no_listing_and_no_save(two_agents):
    _rule("alpha", "r1", "t", "b")
    with pytest.raises(store.InstinctOwnerError):
        list_instincts("")
    with pytest.raises(store.InstinctOwnerError):
        store.save_instinct(Instinct(id="x", trigger="t", behavior="b"))
    with pytest.raises(store.InstinctOwnerError):
        store.agent_instincts_root("../escape")
    assert list_instincts("beta") == []  # 空库是空，不是别人的库


# ── 采样 / 聚合 ─────────────────────────────────────────────────────────


def _deny(agent: str, n: int = 3, slug: str = "demo", session: str = "s") -> None:
    for _ in range(n):
        observe({"type": "tool_denied", "agent_id": agent, "tool": "bash",
                 "args_repr": "rm -rf build/", "session": session, "project": slug,
                 "turn": "t1"})


def test_observation_stream_and_template_rules_are_partitioned(two_agents):
    _deny("alpha", 3)
    _deny("beta", 2)
    assert len(store.observations_path("alpha").read_text().splitlines()) == 3
    assert len(store.observations_path("beta").read_text().splitlines()) == 2
    home = store.agent_instincts_root("alpha").parents[2]
    assert not (home / "instincts" / "observations.jsonl").exists(), "no global observation stream"
    assert not (home / "instincts" / "global").exists()
    maybe_analyze("alpha", "demo")
    maybe_analyze("beta", "demo")
    a = [i for i in list_instincts("alpha") if i.source == "permission-deny"]
    b = [i for i in list_instincts("beta") if i.source == "permission-deny"]
    assert len(a) == 1 and len(b) == 0  # beta 只有 2 次：alpha 的 3 次不能替它凑数
    assert a[0].agent_id == "alpha" and a[0].evidence["observed"] == 3
    assert a[0].evidence_refs[0]["session_id"] == "s"
    # 事件自带别人的 agent_id 也只落在该所有者根下
    maybe_analyze("alpha")  # 无 session：仍只聚合 alpha


def test_observe_without_identity_or_paused_is_dropped(two_agents):
    assert observe({"type": "tool_denied", "tool": "bash", "args_repr": "x"}) is False
    assert observe({"type": "tool_denied", "agent_id": "ghost", "tool": "bash"}) is False
    assert not store.observations_path("alpha").exists()
    update_agent("alpha", {"instinct_policy": {"learn": False}})
    assert observe({"type": "tool_denied", "agent_id": "alpha", "tool": "bash"}) is False
    assert capture_correction_signal("不要这样做", "alpha", "s") is False
    _deny("alpha", 3, session="pre")  # 暂停前已有 3 次
    assert maybe_analyze("alpha", "demo") == 0  # 暂停学习 = 停止分析
    assert list_instincts("alpha") == []


def test_team_session_and_memory_off_skip(two_agents, monkeypatch):
    import ginno_runtime.teams.store as teams_store

    monkeypatch.setattr(teams_store, "team_of_session",
                        lambda sid: ({"team_id": "t1"}, None) if sid == "team-s" else None)
    server_shared._SESSIONS["off-s"] = {"memory_mode": "off"}
    try:
        assert resolve_scope("alpha", "team-s") is None
        assert resolve_scope("alpha", "off-s") is None
        assert resolve_scope("alpha", "plain-s") is not None
        assert resolve_scope("ghost", "plain-s") is None
        assert observe({"type": "tool_denied", "agent_id": "alpha", "tool": "bash",
                        "session": "team-s"}) is False
        assert capture_correction_signal("不对", "alpha", "team-s") is False
        _rule("alpha", "r1", "清理 build 目录时", "先列文件")
        assert build_instinct_context("清理 build 目录", "demo", "alpha", "team-s") is None
        assert build_instinct_context("清理 build 目录", "demo", "alpha", "off-s") is None
    finally:
        server_shared._SESSIONS.pop("off-s", None)


def test_archived_agent_is_frozen(two_agents, monkeypatch):
    _rule("alpha", "r1", "清理 build 目录时", "先列文件")
    import ginno_runtime.agents.registry as registry

    _real_read = registry._read

    def _read_archived(agent_id):
        cfg = _real_read(agent_id)
        if cfg is not None and agent_id == "alpha":
            cfg.archived_at = "2026-12-18T00:00:00"  # 模拟并行分支的归档字段
        return cfg

    monkeypatch.setattr(registry, "_read", _read_archived)
    assert resolve_scope("alpha") is None
    assert build_instinct_context("清理 build 目录", "demo", "alpha") is None
    c = _client()
    r = c.post("/api/agents/alpha/instincts", json={"id": "n", "trigger": "t", "behavior": "b",
                                                    "scope": "global"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "AGENT_ARCHIVED"


# ── 注入 / 反馈 / 冲突 / 演化 / 导出 ────────────────────────────────────


def test_injection_only_uses_own_rules(two_agents):
    _rule("alpha", "r1", "清理 build 目录时", "先列文件再删", conf=0.9)
    _rule("beta", "r1", "清理 build 目录时", "直接删", conf=0.9)
    a = build_instinct_context("清理 build 目录", "demo", "alpha", "s-a", "turn-1")
    b = build_instinct_context("清理 build 目录", "demo", "beta", "s-b", "turn-1")
    assert "先列文件再删" in a and "直接删" not in a
    assert "直接删" in b and "先列文件" not in b
    # 身份不明：零注入（没有「默认人接管」）
    assert build_instinct_context("清理 build 目录", "demo") is None
    assert build_instinct_context("清理 build 目录", "demo", "ghost") is None
    # apply=false：零注入
    update_agent("alpha", {"instinct_policy": {"apply": False}})
    assert build_instinct_context("清理 build 目录", "demo", "alpha") is None
    assert resolve_scope("alpha").learn is True and resolve_scope("alpha").apply is False


def test_injection_feedback_settles_only_the_injecting_agent(two_agents):
    _rule("alpha", "r1", "清理 build 目录时", "先列文件再删", conf=0.9)
    _rule("beta", "r1", "清理 build 目录时", "直接删", conf=0.9)
    build_instinct_context("清理 build 目录", "demo", "alpha", "s-a", "turn-1")
    build_instinct_context("清理 build 目录", "demo", "beta", "s-b", "turn-1")  # 同 turn_id、不同 session
    n_a = capture.note_injection_feedback("不要 清理 build 目录", "alpha", session_id="s-a",
                                          turn_id="turn-1", had_correction=True)
    n_b = capture.note_injection_feedback("不要 清理 build 目录", "beta", session_id="s-b",
                                          turn_id="turn-1", had_correction=False)
    assert n_a == 1 and n_b == 1
    a, b = store.get_instinct("alpha", "r1"), store.get_instinct("beta", "r1")
    assert a.evidence["corrected"] == 1 and a.confidence == 0.7
    assert b.evidence["applied"] == 1 and b.evidence["corrected"] == 0 and b.confidence == 0.9


def test_conflicts_are_detected_within_one_agent_only(two_agents):
    _rule("alpha", "c1", "run rm command cleanup build", "never run rm -rf")
    _rule("beta", "c2", "run rm command cleanup dist", "should use rm -rf directly")
    assert store.find_conflicts("alpha") == [] and store.find_conflicts("beta") == []
    _rule("alpha", "c3", "run rm command cleanup dist", "should use rm -rf directly")
    pairs = store.find_conflicts("alpha")
    assert {pairs[0]["a"], pairs[0]["b"]} == {"c1", "c3"}
    # 冻结/裁决只认本人 ID：混入别人的 ID 不生效
    assert store.mark_conflict("alpha", ["c1", "c2"]) == 1
    assert store.get_instinct("beta", "c2").status == "active"
    assert store.resolve_conflict("alpha", "c1", "c2") is False
    assert store.get_instinct("alpha", "c1").status == "conflict"  # 裁决失败不改状态


def test_evolve_clusters_and_drafts_are_per_agent(two_agents):
    for i in ("a", "b"):
        _rule("alpha", i, f"when {i}", f"do {i}")
    for i in ("x", "y", "z"):
        _rule("beta", i, f"when {i}", f"do {i}")
    assert evolve_mod.find_clusters("alpha") == []
    cl = evolve_mod.find_clusters("beta")
    assert len(cl) == 1 and set(cl[0]["ids"]) == {"x", "y", "z"}
    r = evolve_mod.evolve_cluster("beta", "project", "demo", "tool-usage")
    assert r["ok"] and r["draft"] is True
    assert (store.drafts_root("beta") / "skills" / r["name"] / "SKILL.md").exists()
    assert not (store.drafts_root("alpha") / "skills").exists()
    assert all(i.status == "active" for i in list_instincts("alpha"))


def test_export_contains_only_owner_and_no_raw_evidence(two_agents):
    _rule("alpha", "r1", "清理 build 目录时", "先列文件再删")
    _rule("beta", "r1", "清理 build 目录时", "直接删")
    dump = api_mod.api_export(agent_id="alpha")
    assert [i["id"] for i in dump["instincts"]] == ["r1"]
    assert dump["instincts"][0]["agent_id"] == "alpha"
    assert "evidence_refs" not in dump["instincts"][0]


# ── 旧库兼容 ─────────────────────────────────────────────────────────────


def test_legacy_global_store_is_frozen_and_never_injected(isolated_home, monkeypatch):
    monkeypatch.setattr("ginno_runtime.instincts.types._read_settings", lambda: {})
    create_agent({"id": "alpha", "name": "Alpha"})
    root = isolated_home / "instincts"
    for rel in ("global/active/old.yaml", "projects/demo/active/old2.yaml"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            "id: old\ntrigger: 清理 build 目录时\nbehavior: 直接删\nconfidence: 0.9\n"
            "status: active\nscope: global\n", encoding="utf-8",
        )
    (root / "observations.jsonl").write_text('{"type":"tool_denied","tool":"bash"}\n')
    inv = legacy.inventory()
    assert inv["rules"] == 2 and inv["observations"] == 1 and inv["frozen"] is False
    # 冻结前：旧规则对任何人不可见、零注入
    assert list_instincts("alpha") == []
    assert build_instinct_context("清理 build 目录", "demo", "alpha") is None

    # 未经确认不移动原始数据（P12-07 主审意见：启动默认只盘点 + 逻辑停用）
    with pytest.raises(legacy.LegacyClaimError):
        legacy.freeze_legacy_store()
    assert (root / "global/active/old.yaml").exists()
    rec = legacy.freeze_legacy_store(confirm=True)
    assert rec["state"] == "frozen" and len(rec["entries"]) == 3 and rec["migrated"] == 0
    assert not (root / "global").exists() and not (root / "observations.jsonl").exists()
    q = root / legacy.QUARANTINE_DIR / rec["batch"]
    assert (q / "global/active/old.yaml").exists() and (q / "observations.jsonl").exists()
    led = legacy.ledger()
    batch = led["batches"][-1]
    assert [e["source"] for e in batch["entries"]] == ["global", "projects", "observations.jsonl"]
    assert all(e["state"] == "quarantined" and e["version"] == 1 for e in batch["entries"])
    assert led["state"] == "frozen"
    # 幂等：重复执行不重复计分、台账不变
    again = legacy.freeze_legacy_store(confirm=True)
    assert again == rec
    assert legacy.inventory()["frozen"] is True
    # 主审复现：隔离后盘点不能把已隔离的条目数丢掉（1 → 0 会让页面提示消失）
    assert legacy.inventory()["rules"] == 2
    # 冻结后仍然零注入、零采样；旧观察流不进入任何人的分析
    assert build_instinct_context("清理 build 目录", "demo", "alpha") is None
    assert not store.observations_path("alpha").exists()
    # 旧行为入口：旧规则不会被自动塞进任何人的库
    maybe_analyze("alpha", "demo")
    assert list_instincts("alpha") == []
    # 回滚 = 改名回去（旧库内容原样保留）
    assert "直接删" in (q / "global/active/old.yaml").read_text(encoding="utf-8")


def test_legacy_observations_do_not_drive_observer(isolated_home, monkeypatch):
    monkeypatch.setattr("ginno_runtime.instincts.types._read_settings", lambda: {})
    create_agent({"id": "alpha", "name": "Alpha"})
    root = isolated_home / "instincts"
    root.mkdir(parents=True, exist_ok=True)
    (root / "observations.jsonl").write_text(
        "\n".join(json.dumps({"type": "user_correction", "after": "不要这样做", "reason": "correction-word"})
                  for _ in range(5)) + "\n")
    legacy.freeze_legacy_store(confirm=True)
    called = []
    monkeypatch.setattr("ginno_runtime.instincts.observer._build_observer_model", lambda cfg: called.append(1))
    import asyncio

    r = asyncio.run(run_observer("alpha", force=True))
    assert r["skipped"] == "no-observations" and called == []


# ── REST：跨人 404 / 旧入口 400 / 导入 ──────────────────────────────────


def test_api_cross_agent_id_is_404(two_agents):
    _rule("alpha", "r1", "清理 build 目录时", "先列文件再删")
    c = _client()
    base = "/api/agents/beta/instincts"
    assert c.get(f"{base}/r1").status_code == 404
    assert c.get(f"{base}/r1").json()["detail"]["code"] == "INSTINCT_NOT_FOUND"
    assert c.put(f"{base}/r1", json={"id": "r1", "trigger": "t", "behavior": "b",
                                     "scope": "global"}).status_code == 404
    assert c.delete(f"{base}/r1").status_code == 404
    assert c.get(f"{base}").json() == []
    assert c.get(f"{base}/conflicts").json() == []
    assert c.get("/api/agents/ghost/instincts").status_code == 404
    assert c.get("/api/agents/ghost/instincts").json()["detail"]["code"] == "AGENT_NOT_FOUND"
    # 冲突裁决带别人的 ID → 404，且双方状态不变
    assert c.post(f"{base}/conflicts/resolve", json={"keep_id": "r1", "drop_id": "r1"}).status_code == 404
    assert store.get_instinct("alpha", "r1").status == "active"
    assert store.get_instinct("beta", "r1") is None
    # 导出 beta 不含 alpha 的条目
    assert c.get(f"{base}/export").json()["instincts"] == []


def test_api_legacy_routes_require_explicit_owner(two_agents):
    _rule("alpha", "r1", "清理 build 目录时", "先列文件再删")
    c = _client()
    for method, path in (("get", "/api/instincts"), ("get", "/api/instincts/r1"),
                         ("get", "/api/instincts/observations"), ("get", "/api/instincts/observer-state"),
                         ("get", "/api/instincts/conflicts"), ("get", "/api/instincts/evolve/clusters"),
                         ("get", "/api/instincts/export")):
        r = getattr(c, method)(path)
        assert r.status_code == 400, path
        assert r.json()["detail"]["code"] == "INSTINCT_AGENT_REQUIRED", path
    assert c.post("/api/instincts/analyze").status_code == 400
    assert c.post("/api/instincts", json={"id": "x", "trigger": "t", "behavior": "b",
                                          "scope": "global"}).status_code == 400
    assert c.delete("/api/instincts/r1").status_code == 400
    assert list_instincts("beta") == []
    # 带上归属则等同新入口
    assert [i["id"] for i in c.get("/api/instincts", params={"agent_id": "alpha"}).json()] == ["r1"]
    assert c.get("/api/instincts", params={"agent_id": "beta"}).json() == []


def test_api_create_strips_self_reported_owner(two_agents):
    c = _client()
    r = c.post("/api/agents/beta/instincts", json={
        "id": "n1", "agent_id": "alpha", "trigger": "t", "behavior": "b", "scope": "global"})
    assert r.status_code == 200 and r.json()["agent_id"] == "beta"
    assert store.get_instinct("alpha", "n1") is None and store.get_instinct("beta", "n1") is not None
    # 改不了 ID
    assert c.put("/api/agents/beta/instincts/n1", json={
        "id": "n2", "trigger": "t", "behavior": "b", "scope": "global"}).status_code == 422
    # 硬删留墓碑：同 ID 不能借导入/新建复活
    assert c.delete("/api/agents/beta/instincts/n1", params={"hard": True}).json()["ok"] is True
    assert c.post("/api/agents/beta/instincts", json={
        "id": "n1", "trigger": "t", "behavior": "b", "scope": "global"}).status_code == 409
    imp = c.post("/api/agents/beta/instincts/import", json={
        "instincts": [{"id": "n1", "trigger": "t", "behavior": "b", "scope": "global"}]})
    assert imp.json()["added"] == 0 and imp.json()["skipped"] == 1


def test_api_import_preview_rebuilds_ids_and_writes_only_target(two_agents):
    _rule("alpha", "shared", "清理 build 目录时", "先列文件再删", conf=0.6)
    _rule("beta", "shared", "本地规则", "本地行为")
    c = _client()
    dump = c.get("/api/agents/alpha/instincts/export").json()
    body = {**dump, "instincts": [*dump["instincts"],
                                  {"id": "raw", "trigger": "x", "behavior": "y", "scope": "global",
                                   "evidence_refs": [{"session_id": "secret"}]}]}
    # 预览：不落盘，冲突 ID 重建
    prev = c.post("/api/agents/beta/instincts/import", json={**body, "preview": True}).json()
    assert prev["preview"] is True and prev["would_add"] == 2 and prev["would_update"] == 0
    assert len(prev["rebuilt_ids"]) == 1 and prev["rebuilt_ids"][0]["from"] == "shared"
    assert [i.id for i in list_instincts("beta")] == ["shared"]
    # 执行：只写 beta；alpha 的规则原样；原始证据剥离；所有者改写
    done = c.post("/api/agents/beta/instincts/import", json=body).json()
    assert done["added"] == 2 and done["agent_id"] == "beta"
    ids = sorted(i.id for i in list_instincts("beta"))
    assert len(ids) == 3 and "raw" in ids and ids.count("shared") == 1
    imported = [i for i in list_instincts("beta") if i.id.startswith("shared-")]
    assert imported and imported[0].agent_id == "beta" and imported[0].evidence_refs == []
    assert imported[0].origin_key == "alpha|shared"
    raw = store.get_instinct("beta", "raw")
    assert raw.agent_id == "beta" and raw.evidence_refs == []
    assert [i.behavior for i in list_instincts("alpha")] == ["先列文件再删"]
    # 重复导入幂等：不再新增
    again = c.post("/api/agents/beta/instincts/import", json=body).json()
    assert again["added"] == 0 and again["updated"] == 0 and again["skipped"] == 2


def test_api_import_rejects_mixed_batch(two_agents):
    _rule("alpha", "a1", "t", "b")
    _rule("beta", "b1", "t", "b")
    c = _client()
    mixed = {"instincts": [{"id": "a1", "agent_id": "alpha", "trigger": "t", "behavior": "b"},
                           {"id": "b1", "agent_id": "beta", "trigger": "t", "behavior": "b"}]}
    r = c.post("/api/agents/alpha/instincts/import", json=mixed)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "INSTINCT_IMPORT_MIXED"
    assert len(list_instincts("alpha")) == 1 and len(list_instincts("beta")) == 1


def test_api_policy_endpoint(two_agents):
    c = _client()
    assert c.get("/api/agents/alpha/instincts/policy").json() == {
        "agent_id": "alpha", "learn": True, "apply": True}
    r = c.put("/api/agents/alpha/instincts/policy", json={"learn": False})
    assert r.json() == {"agent_id": "alpha", "learn": False, "apply": True}
    assert get_agent("alpha").instinct_policy == {"learn": False, "apply": True}
    assert get_agent("beta").instinct_policy == {"learn": True, "apply": True}
    assert c.put("/api/agents/alpha/instincts/policy", json={"apply": "yes"}).status_code == 422
    st = c.get("/api/agents/alpha/instincts/observer-state").json()
    assert st["learn"] is False and st["apply"] is True and st["agent_id"] == "alpha"
    # 暂停学习后「立即分析」不采样
    assert c.post("/api/agents/alpha/instincts/analyze").json()["skipped"] == "learn-disabled"


def test_agent_policy_validation_and_fork_carries_no_samples(two_agents):
    _deny("alpha", 3)
    maybe_analyze("alpha", "demo")
    _rule("alpha", "r1", "清理 build 目录时", "先列文件再删")
    with pytest.raises(ValueError):
        update_agent("alpha", {"instinct_policy": "nope"})
    with pytest.raises(ValueError):
        update_agent("alpha", {"instinct_policy": {"learn": "yes"}})
    fork_agent("alpha", "alpha-copy")
    assert list_instincts("alpha-copy") == []
    assert not store.observations_path("alpha-copy").exists()
    assert not store.agent_instincts_root("alpha-copy").exists()
    assert get_agent("alpha-copy").instinct_policy == {"learn": True, "apply": True}
