"""显式人工规则 vs 自动学习门槛（agent-product-review P12-03 / P12-04 回归）。

现象：管理页 / API 手写的规则不带分数，服务端默认补 0.5——既低于注入门槛 0.7
导致「生效」却从不注入，又把 0.5 / 50% 当成真实分数显示。

口径：
- ``confidence is None`` = 没有分数。``source=manual`` 且无分数 = 显式人工规则：
  不受 ``inject_min_confidence`` 约束，提示词与 API 都不出现分数。
- 自动学习条目（permission-deny / user-correction / retry-recover）照旧走门槛；
  给了分数的人工规则（旧库认领、显式填写）同样按分数过门槛。
- 作用域 / 记忆关闭 / 停用 / 冲突冻结 / 归档的限制对人工规则一律保留。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ginno_runtime.agents.registry import create_agent, update_agent
from ginno_runtime.instincts import (
    build_instinct_context,
    get_instinct,
    list_instincts,
    note_injection_feedback,
    save_instinct,
)
from ginno_runtime.api import instincts as api_mod
from ginno_runtime.instincts import capture
from ginno_runtime.instincts.capture import _INJECTED
from ginno_runtime.instincts.inject import select_for_injection
from ginno_runtime.instincts.types import Instinct

pytestmark = pytest.mark.unit

TRIG = "deploy-friday"
BEHAVIOR = "run the release checklist before shipping"


@pytest.fixture
def env(isolated_home, monkeypatch):
    monkeypatch.setattr("ginno_runtime.instincts.types._read_settings", lambda: {})
    create_agent({"id": "dev", "name": "Dev"})
    create_agent({"id": "research", "name": "Research"})
    return isolated_home


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(api_mod.router)
    app.include_router(api_mod.agent_router)
    return TestClient(app)


def _manual(iid="ia", *, behavior=BEHAVIOR, status="active", scope="project", slug="demo", agent="dev"):
    return save_instinct(Instinct(id=iid, agent_id=agent, trigger=TRIG, behavior=behavior, status=status,
                                  scope=scope, project_slug=slug, source="manual"))


# ── API：不虚构分数 ──────────────────────────────────────────────────────


def test_api_manual_create_without_confidence_has_no_score(env):
    c = _client()
    r = c.post("/api/agents/dev/instincts", json={
        "id": "ia", "trigger": TRIG, "behavior": BEHAVIOR, "status": "active", "scope": "project",
        "project_slug": "demo", "source": "manual"})
    assert r.status_code == 200, r.text
    assert r.json()["confidence"] is None
    assert c.get("/api/agents/dev/instincts").json()[0]["confidence"] is None
    # 编辑（停用 / 恢复）不补分数；状态校验照旧
    r = c.put("/api/agents/dev/instincts/ia", json={
        "id": "ia", "trigger": TRIG, "behavior": BEHAVIOR, "status": "pruned",
        "scope": "project", "project_slug": "demo"})
    assert r.status_code == 200 and r.json()["confidence"] is None
    # 显式给分数仍然收（不是禁用分数，而是不替人造）；越界照旧 422
    assert c.post("/api/agents/dev/instincts", json={
        "id": "x", "trigger": "t", "behavior": "b", "confidence": 1.5}).status_code == 422
    assert c.post("/api/agents/dev/instincts", json={
        "id": "y", "trigger": "t", "behavior": "b", "confidence": 0.9, "scope": "global"}).json()["confidence"] == 0.9


def test_api_learned_source_without_confidence_does_not_get_a_made_up_score(env):
    """学习条目缺分数 → 不补 0.5，按不达标处理（不注入）。"""
    c = _client()
    r = c.post("/api/agents/dev/instincts", json={
        "id": "l1", "trigger": TRIG, "behavior": BEHAVIOR, "status": "active", "scope": "global",
        "source": "user-correction"})
    assert r.status_code == 200 and r.json()["confidence"] is None
    assert build_instinct_context(f"we {TRIG} now", project_slug="demo", agent_id="dev") is None


# ── 注入：人工规则过、学习门槛保留 ──────────────────────────────────────


def test_unscored_manual_rule_is_injected_without_a_number(env):
    _manual()
    ctx = build_instinct_context(f"we {TRIG} today", project_slug="demo", agent_id="dev")
    assert ctx is not None and BEHAVIOR in ctx and TRIG in ctx
    # 提示词里不得出现任何编造的分数标记
    assert "[" not in ctx.split("\n", 1)[1] and "0.5" not in ctx and "低置信" not in ctx
    assert [i.id for i in select_for_injection("x", "demo", "dev")] == ["ia"]


def test_scored_rules_still_gated_by_learned_threshold(env):
    _manual("low", behavior="scored manual 0.5")
    low = get_instinct("dev", "low")
    low.confidence = 0.5
    save_instinct(low)
    save_instinct(Instinct(id="hi", agent_id="dev", trigger=TRIG, behavior="learned 0.9", confidence=0.9,
                           status="active", scope="project", project_slug="demo", source="user-correction"))
    save_instinct(Instinct(id="mid", agent_id="dev", trigger=TRIG, behavior="learned 0.7", confidence=0.7,
                           status="active", scope="project", project_slug="demo", source="permission-deny"))
    ids = [i.id for i in select_for_injection("x", "demo", "dev")]
    assert set(ids) == {"hi", "mid"} and "low" not in ids, ids
    ctx = build_instinct_context("x", project_slug="demo", agent_id="dev")
    assert "[0.9]" in ctx and "[0.7]" in ctx and "0.5" not in ctx


def test_threshold_raised_to_max_does_not_block_unscored_manual_rule(env, monkeypatch):
    from ginno_runtime.instincts.types import InstinctsConfig

    _manual()
    monkeypatch.setattr("ginno_runtime.instincts.inject.load_instincts_config",
                        lambda settings=None: InstinctsConfig(inject_min_confidence=1.0))
    assert build_instinct_context("anything", project_slug="demo", agent_id="dev") is not None


def test_manual_rule_keeps_scope_and_disable_limits(env):
    _manual("ia", scope="project", slug="other")
    assert build_instinct_context(f"we {TRIG}", project_slug="demo", agent_id="dev") is None  # 项目条件保留
    assert build_instinct_context(f"we {TRIG}", project_slug="other", agent_id="research") is None  # 他人不可见
    assert build_instinct_context(f"we {TRIG}", project_slug="other") is None  # 身份不明
    _manual("ib")
    for status in ("pending", "pruned", "conflict", "evolved"):
        inst = get_instinct("dev", "ib")
        inst.status = status
        save_instinct(inst)
        assert build_instinct_context(f"we {TRIG}", project_slug="demo", agent_id="dev") is None, status
    inst = get_instinct("dev", "ib")
    inst.status = "active"
    save_instinct(inst)
    update_agent("dev", {"instinct_policy": {"apply": False}})
    assert build_instinct_context(f"we {TRIG}", project_slug="demo", agent_id="dev") is None
    update_agent("dev", {"instinct_policy": {"apply": True}})
    assert build_instinct_context(f"we {TRIG}", project_slug="demo", agent_id="dev") is not None


# ── 反馈 / 衰减：不编分数 ────────────────────────────────────────────────


def test_correction_counts_evidence_without_inventing_a_score(env):
    _manual()
    _INJECTED[("s1", "t1")] = ("dev", ["ia"])
    try:
        assert note_injection_feedback(f"no, do not {BEHAVIOR}", "dev", session_id="s1", turn_id="t1",
                                       had_correction=True) == 1
    finally:
        _INJECTED.clear()
    inst = get_instinct("dev", "ia")
    assert inst.confidence is None and inst.evidence["corrected"] == 1


def test_decay_never_prunes_unscored_manual_rule(env):
    _manual()
    inst = get_instinct("dev", "ia")
    inst.evidence["last_seen"] = (datetime.now().astimezone() - timedelta(days=400)).isoformat(timespec="seconds")
    inst.updated = inst.evidence["last_seen"]
    save_instinct(inst)
    for _ in range(10):
        capture.decay_scan()
    inst = get_instinct("dev", "ia")
    assert inst.status == "active" and inst.confidence is None


def test_yaml_roundtrip_keeps_none_and_list_sorts_manual_first(env):
    _manual("zz")
    save_instinct(Instinct(id="aa", agent_id="dev", trigger="t", behavior="b", confidence=0.9,
                           status="active", scope="global", source="user-correction"))
    assert get_instinct("dev", "zz").confidence is None
    assert [i.id for i in list_instincts("dev")] == ["zz", "aa"]
    assert [i.id for i in list_instincts("dev", min_confidence=0.7)] == ["zz", "aa"]
    assert Instinct.from_yaml_dict({"id": "n", "trigger": "t", "behavior": "b"}).confidence is None
    assert Instinct.from_yaml_dict({"id": "n", "trigger": "t", "behavior": "b", "confidence": "x"}).confidence is None
    assert Instinct.from_yaml_dict({"id": "n", "trigger": "t", "behavior": "b", "confidence": 1.7}).confidence == 1.0


# ── 暂停学习 / 归档：反馈与学习入口为 0 ──────────────────────────────────


def test_feedback_is_not_counted_while_learning_is_paused(env):
    _manual()
    update_agent("dev", {"instinct_policy": {"learn": False}})
    _INJECTED[("s1", "t1")] = ("dev", ["ia"])
    try:
        assert note_injection_feedback("anything", "dev", session_id="s1", turn_id="t1") == 0
    finally:
        _INJECTED.clear()
    inst = get_instinct("dev", "ia")
    assert inst.evidence == {"observed": 0, "applied": 0, "uncorrected": 0, "corrected": 0, "last_seen": ""}
    # 注入本身不受影响（关的是学习，不是应用）
    assert build_instinct_context("x", project_slug="demo", agent_id="dev") is not None
    update_agent("dev", {"instinct_policy": {"learn": True}})
    _INJECTED[("s2", "t2")] = ("dev", ["ia"])
    try:
        assert note_injection_feedback("x", "dev", session_id="s2", turn_id="t2") == 1
    finally:
        _INJECTED.clear()
    assert get_instinct("dev", "ia").evidence["applied"] == 1


def test_archived_agent_analyze_is_rejected_like_other_writes(env):
    from ginno_runtime.agents.registry import archive_agent

    archive_agent("dev", new_default_id="research")
    c = _client()
    r = c.post("/api/agents/dev/instincts/analyze")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "AGENT_ARCHIVED", r.text
    r = c.post("/api/agents/dev/instincts", json={"id": "x", "trigger": "t", "behavior": "b", "scope": "global"})
    assert r.status_code == 409
    assert c.get("/api/agents/dev/instincts").status_code == 200  # 只读仍可用


# ── 状态迁移的写入顺序（P12-03 打包回归）─────────────────────────────────


def test_save_instinct_writes_new_status_dir_before_removing_old(env, monkeypatch):
    """软删 active → pruned：新目录的文件必须先落盘，再删旧目录的文件。

    list_instincts / get_instincts 不持锁；先删后写会让并发读者在两步之间看到条目
    「不存在」（打包 P12-03 实测：UI 停用后列表轮询瞬时为空 → IndexError）。"""
    from ginno_runtime.instincts import store

    _manual()
    inst = get_instinct("dev", "ia")
    inst.status = "pruned"
    active_file = store.instincts_dir_for("dev", "active") / "ia.yaml"
    pruned_file = store.instincts_dir_for("dev", "pruned") / "ia.yaml"
    seen: dict[str, bool] = {}
    real_dump = store._dump

    def spy(inst_):
        # 写新文件的瞬间：旧文件必须仍在（不能先删）
        seen["old_still_present_when_writing_new"] = active_file.exists()
        seen["new_listed_alongside_old"] = any(i.id == "ia" for i in store.list_instincts("dev"))
        return real_dump(inst_)

    monkeypatch.setattr(store, "_dump", spy)
    save_instinct(inst)
    assert seen == {"old_still_present_when_writing_new": True, "new_listed_alongside_old": True}
    assert not active_file.exists() and pruned_file.exists()
    assert [i.status for i in store.list_instincts("dev")] == ["pruned"]
