"""P12-07 旧库待认领（docs/agent-product-review 技术方案 §8.1 第 4 点 / 验收 P12-07）。

主审复现的缺陷：``freeze_legacy_store`` 之后 ``inventory.rules`` 从 1 变 0（盘点只数
原位目录），InstinctsPage 的「有 N 条旧规则待审」提示随之消失，而隔离文件里明明
还有 1 条。

本文件钉住：
- 启动默认只盘点 + 逻辑停用，**不移动**原始数据；显式确认才物理隔离；
- 盘点在「原位 / 已隔离 / 中断批次」三种形态下计数一致、不重复；
- 按条预览、指定唯一目标认领；认领落 pending（零注入），审核采纳后才注入；
- 幂等与重试：重复认领不产生副本；台账记在落盘前，中断后重试复用同一 ID；
- 跨人隔离：已认领给别人的 409；trusted 条目只能归证据指向的人；
- 旧观察流没有可信证据，永不迁移、不按「当前会话」猜归属。

全部用隔离的临时 GINNO_HOME（isolated_home），不触碰真实数据。
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ginno_runtime.agents.registry import create_agent, get_agent
from ginno_runtime.api import instincts as api_mod
from ginno_runtime.instincts import build_instinct_context, legacy, store
from ginno_runtime.instincts.types import Instinct

pytestmark = pytest.mark.unit

ROOT_REL = "global/active/old.yaml"


def _yaml(iid="old", trigger="清理 build 目录时", behavior="直接删", **extra) -> str:
    lines = [f"id: {iid}", f"trigger: {trigger}", f"behavior: {behavior}",
             "confidence: 0.9", "status: active", "scope: global", "source: manual"]
    if extra.get("evidence_refs") is not None:
        lines.append("evidence_refs:")
        for r in extra["evidence_refs"]:
            lines += [f"  - session_id: {r}", "    turn_id: t", "    at: '2026-10-01T00:00:00+08:00'"]
    return "\n".join(lines) + "\n"


@pytest.fixture
def home(isolated_home, monkeypatch):
    monkeypatch.setattr("ginno_runtime.instincts.types._read_settings", lambda: {})
    create_agent({"id": "alpha", "name": "Alpha"})
    create_agent({"id": "beta", "name": "Beta"})
    root = isolated_home / "instincts"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _seed_session(isolated_home, slug: str, sid: str, agent_id: str) -> None:
    """在会话索引里登记一条会话 → 智能体（证据归属查询的唯一数据源）。"""
    d = isolated_home / "projects" / slug / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    idx = d / "_index.json"
    rows = json.loads(idx.read_text()) if idx.exists() else []
    rows.append({"id": sid, "title": sid, "agent_id": agent_id, "workspace": str(d / sid)})
    idx.write_text(json.dumps(rows), encoding="utf-8")


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(api_mod.router)
    app.include_router(api_mod.agent_router)
    return TestClient(app)


# ── 盘点 / 停用 / 隔离 ───────────────────────────────────────────────────


def test_reviewer_repro_inventory_survives_freeze(home):
    """主审复现：隔离前 rules=1，隔离后仍须为 1（提示不消失）。"""
    (home / ROOT_REL).parent.mkdir(parents=True)
    (home / ROOT_REL).write_text(_yaml(), encoding="utf-8")
    assert legacy.inventory()["rules"] == 1
    legacy.freeze_legacy_store(confirm=True)
    inv = legacy.inventory()
    assert inv["rules"] == 1 and inv["pending"] == 1 and inv["frozen"] is True
    assert inv["present"] is True
    assert [r["ref"] for r in legacy.list_rules()] == [ROOT_REL]


def test_startup_disable_only_inventories_and_never_moves(home):
    """启动默认：只写台账（state=disabled），原始文件一个都不动。"""
    (home / ROOT_REL).parent.mkdir(parents=True)
    (home / ROOT_REL).write_text(_yaml(), encoding="utf-8")
    (home / "observations.jsonl").write_text('{"type":"tool_denied"}\n')
    before = sorted(p.relative_to(home).as_posix() for p in home.rglob("*") if p.is_file())
    rec = legacy.disable_legacy_store()
    assert rec["state"] == "disabled"
    after_files = {p.relative_to(home).as_posix(): p.read_text() for p in home.rglob("*") if p.is_file()}
    assert set(before) <= set(after_files), "startup must not remove/move any legacy file"
    assert set(after_files) - set(before) == {"legacy-quarantine/ledger.json"}
    assert all(e["state"] == "in-place" for e in rec["entries"])
    assert not (home / legacy.QUARANTINE_DIR / "legacy-v1").exists()
    # 幂等
    again = legacy.disable_legacy_store()
    assert again == rec
    inv = legacy.inventory()
    assert inv["rules"] == 1 and inv["observations"] == 1 and inv["frozen"] is False
    assert inv["disabled"] is True and inv["in_place"] is True


def test_startup_maintenance_calls_disable_not_freeze(home, monkeypatch):
    """接线守卫：启动维护走 disable（不搬），不调 freeze。"""
    (home / ROOT_REL).parent.mkdir(parents=True)
    (home / ROOT_REL).write_text(_yaml(), encoding="utf-8")
    from ginno_runtime import maintenance

    calls = []
    monkeypatch.setattr(legacy, "freeze_legacy_store",
                        lambda **k: calls.append("freeze") or {})
    monkeypatch.setattr("ginno_runtime.instincts.capture.decay_scan", lambda: 0)
    maintenance.run_startup_maintenance()
    assert calls == []
    assert legacy.ledger()["state"] == "disabled"
    assert legacy.inventory()["disabled"] is True


def test_empty_home_has_no_ledger(isolated_home):
    assert legacy.disable_legacy_store() is None
    assert legacy.ledger() is None
    assert legacy.inventory() == {
        "version": 1, "rules": 0, "pending": 0, "claimed": 0, "unresolvable": 0,
        "observations": 0, "frozen": False, "disabled": False, "in_place": False,
        "present": False,
    }


def test_interrupted_freeze_batch_is_still_inventoried_and_claimable(home):
    """上一版升级搬到一半：条目已在隔离批次目录里、台账没记——照样盘点得到、认领得了。"""
    q = home / legacy.QUARANTINE_DIR / "legacy-v1-20261218-000000"
    (q / ROOT_REL).parent.mkdir(parents=True)
    (q / ROOT_REL).write_text(_yaml(), encoding="utf-8")
    (q / "observations.jsonl").write_text('{"type":"tool_denied"}\n')
    # 台账缺失/损坏都不能让条目消失
    (home / legacy.QUARANTINE_DIR / "ledger.json").write_text("{not json", encoding="utf-8")
    inv = legacy.inventory()
    assert inv["rules"] == 1 and inv["observations"] == 1 and inv["present"] is True
    rec = legacy.disable_legacy_store()
    assert rec["batches"][0]["state"] == "recovered"
    r = legacy.claim_rules([ROOT_REL], "beta")
    assert r["claimed"] == 1
    assert store.get_instinct("beta", "old").status == "pending"
    assert (q / ROOT_REL).exists(), "claim never touches the legacy file"
    # 原位与隔离区各有一条同名 ref → 只算一条（原位优先），不重复计数
    (home / ROOT_REL).parent.mkdir(parents=True)
    (home / ROOT_REL).write_text(_yaml(), encoding="utf-8")
    assert legacy.inventory()["rules"] == 1


# ── 认领 ─────────────────────────────────────────────────────────────────


def test_claim_preview_single_target_then_review_before_injection(home):
    (home / ROOT_REL).parent.mkdir(parents=True)
    (home / ROOT_REL).write_text(_yaml(), encoding="utf-8")
    c = _client()
    # 按条预览：不落盘
    prev = c.get("/api/agents/beta/instincts/legacy", params={"refs": ROOT_REL}).json()
    assert prev["inventory"]["rules"] == 1
    item = prev["rules"][0]
    assert item["ref"] == ROOT_REL and item["trigger"] == "清理 build 目录时"
    assert item["trust"] == "unknown" and item["suggested_agent_id"] == ""
    assert item["attribution"] == "no-session-evidence"
    assert item["claim"] is None
    assert store.list_instincts("beta") == [] and legacy.ledger() is None

    r = c.post("/api/agents/beta/instincts/legacy/claim", json={"refs": [ROOT_REL]})
    assert r.status_code == 200 and r.json()["claimed"] == 1
    assert r.json()["agent_id"] == "beta"
    # 落 pending：审核前零注入；保留旧库的 scope/project 触发条件；证据不带入
    inst = store.get_instinct("beta", "old")
    assert inst.status == "pending" and inst.scope == "global" and inst.agent_id == "beta"
    assert inst.evidence_refs == [] and inst.evidence["observed"] == 0
    assert inst.origin_key == f"legacy|{ROOT_REL}"
    assert build_instinct_context("清理 build 目录", "demo", "beta") is None
    assert store.list_instincts("alpha") == []
    # 审核（采纳）后：仅目标人可匹配
    adopted = c.put("/api/agents/beta/instincts/old", json={
        "id": "old", "trigger": inst.trigger, "behavior": inst.behavior, "confidence": 0.9,
        "domain": inst.domain, "scope": "global", "project_slug": "", "source": "manual",
        "status": "active",
    })
    assert adopted.status_code == 200
    assert build_instinct_context("清理 build 目录", "demo", "beta") is not None
    assert build_instinct_context("清理 build 目录", "demo", "alpha") is None
    # 待认领区与生效区计数不重叠：pending=0，claimed=1
    inv = legacy.inventory()
    assert inv["pending"] == 0 and inv["claimed"] == 1 and inv["rules"] == 1


def test_claim_is_idempotent_and_retry_reuses_id(home, monkeypatch):
    (home / ROOT_REL).parent.mkdir(parents=True)
    (home / ROOT_REL).write_text(_yaml(), encoding="utf-8")
    first = legacy.claim_rules([ROOT_REL], "alpha")
    iid = first["items"][0]["instinct_id"]
    again = legacy.claim_rules([ROOT_REL], "alpha")
    assert again["claimed"] == 0 and again["already"] == 1
    assert len(store.list_instincts("alpha")) == 1
    assert legacy.ledger()["migrated"] == 1  # 不重复计分
    # 中断在「意图已记、文件未落」：重试复用同一 ID，不产生第二份
    store.delete_instinct("alpha", iid, hard=True)
    doc = legacy.ledger()
    doc["claims"][ROOT_REL]["state"] = "pending"
    (home / legacy.QUARANTINE_DIR / "ledger.json").write_text(json.dumps(doc), encoding="utf-8")
    store._tombstone_path("alpha", iid).unlink(missing_ok=True)  # 模拟硬删残留不挡重试
    retried = legacy.claim_rules([ROOT_REL], "alpha")
    assert retried["claimed"] == 1 and retried["items"][0]["instinct_id"] == iid
    assert [i.id for i in store.list_instincts("alpha")] == [iid]
    assert legacy.ledger()["migrated"] == 1


def test_claim_is_isolated_across_agents(home):
    (home / ROOT_REL).parent.mkdir(parents=True)
    (home / ROOT_REL).write_text(_yaml(), encoding="utf-8")
    c = _client()
    assert c.post("/api/agents/alpha/instincts/legacy/claim",
                  json={"refs": [ROOT_REL]}).status_code == 200
    # 已认领给 alpha：beta 再认领 → 409，且 beta 库不变
    r = c.post("/api/agents/beta/instincts/legacy/claim", json={"refs": [ROOT_REL]})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "LEGACY_ALREADY_CLAIMED"
    assert r.json()["detail"]["retryable"] is False
    assert store.list_instincts("beta") == []
    # 待认领列表里带上认领归属，不再出现在「待认领」计数
    item = c.get("/api/agents/beta/instincts/legacy").json()["rules"][0]
    assert item["claim"]["agent_id"] == "alpha" and item["claim"]["state"] == "done"
    assert c.get("/api/agents/beta/instincts/legacy").json()["inventory"]["pending"] == 0
    # 整批校验：一批里有一条是别人的 → 整批不落盘
    (home / "global/active/other.yaml").write_text(_yaml("other"), encoding="utf-8")
    r = c.post("/api/agents/beta/instincts/legacy/claim", json={"refs": ["global/active/other.yaml", ROOT_REL]})
    assert r.status_code == 409 and store.get_instinct("beta", "other") is None
    # 跨人读取：beta 看不到 alpha 认领来的规则
    assert c.get("/api/agents/beta/instincts/old").status_code == 404


def test_trusted_evidence_pins_the_only_allowed_target(home, isolated_home):
    _seed_session(isolated_home, "demo", "s1", "alpha")
    _seed_session(isolated_home, "demo", "s2", "alpha")
    (home / ROOT_REL).parent.mkdir(parents=True)
    (home / ROOT_REL).write_text(_yaml(evidence_refs=["s1", "s2"]), encoding="utf-8")
    item = legacy.list_rules()[0]
    assert item["trust"] == "trusted" and item["suggested_agent_id"] == "alpha"
    # 全量证据指向 alpha：认领给 beta → 422，只能入本人
    c = _client()
    r = c.post("/api/agents/beta/instincts/legacy/claim", json={"refs": [ROOT_REL]})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "LEGACY_TRUSTED_ELSEWHERE"
    assert store.list_instincts("beta") == []
    assert c.post("/api/agents/alpha/instincts/legacy/claim",
                  json={"refs": [ROOT_REL]}).status_code == 200


def test_mixed_and_missing_evidence_never_guess_ownership(home, isolated_home):
    _seed_session(isolated_home, "demo", "s1", "alpha")
    _seed_session(isolated_home, "demo", "s2", "beta")
    _seed_session(isolated_home, "demo", "gone", "alpha")
    (home / ROOT_REL).parent.mkdir(parents=True)
    cases = {
        "mixed.yaml": _yaml("m", evidence_refs=["s1", "s2"]),
        "partial.yaml": _yaml("p", evidence_refs=["s1", "nope"]),
        "orphan.yaml": _yaml("o", evidence_refs=["nope"]),
    }
    for name, text in cases.items():
        (home / "global/active" / name).write_text(text, encoding="utf-8")
    by_id = {r["id"]: r for r in legacy.list_rules()}
    assert by_id["m"]["trust"] == "mixed" and by_id["m"]["suggested_agent_id"] == ""
    assert by_id["p"]["trust"] == "mixed" and by_id["p"]["suggested_agent_id"] == "alpha"
    # 会话全部找不到 = 没有可信证据 → unknown，绝不回退到「当前会话/默认人」
    assert by_id["o"]["trust"] == "unknown" and by_id["o"]["suggested_agent_id"] == ""
    # mixed/unknown 由人工指定目标；认领后同样 pending 零注入
    r = legacy.claim_rules(["global/active/mixed.yaml"], "beta")
    assert r["claimed"] == 1 and store.get_instinct("beta", "m").status == "pending"


def test_claim_validation_and_id_rebuild(home, monkeypatch):
    (home / ROOT_REL).parent.mkdir(parents=True)
    (home / ROOT_REL).write_text(_yaml(), encoding="utf-8")
    (home / "global/active/broken.yaml").write_text("- [not, a, map]", encoding="utf-8")
    c = _client()
    assert c.post("/api/agents/beta/instincts/legacy/claim", json={"refs": []}).status_code == 422
    assert c.post("/api/agents/beta/instincts/legacy/claim",
                  json={"refs": ["../../etc/passwd.yaml"]}).status_code == 422
    assert c.post("/api/agents/beta/instincts/legacy/claim",
                  json={"refs": ["global/active/nope.yaml"]}).status_code == 404
    assert c.post("/api/agents/beta/instincts/legacy/claim",
                  json={"refs": ["global/active/broken.yaml"]}).status_code == 422
    # 归档冻结的人不能作为目标（归档字段由并行分支提供，这里模拟 _read）
    import ginno_runtime.agents.registry as registry

    _real_read = registry._read
    monkeypatch.setattr(registry, "_read", lambda aid: (
        (lambda cfg: (setattr(cfg, "archived_at", "2026-12-19T00:00:00"), cfg)[1])(_real_read(aid))
        if aid == "alpha" and _real_read(aid) is not None else _real_read(aid)))
    r = c.post("/api/agents/alpha/instincts/legacy/claim", json={"refs": [ROOT_REL]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "AGENT_ARCHIVED"
    # 目标库已有同 ID 的本人规则 → 重建独立 ID，不覆盖
    store.save_instinct(Instinct(id="old", agent_id="beta", trigger="t", behavior="b",
                                 scope="global", status="active"))
    r = c.post("/api/agents/beta/instincts/legacy/claim", json={"refs": [ROOT_REL]})
    assert r.status_code == 200
    new_id = r.json()["items"][0]["instinct_id"]
    assert new_id != "old" and store.get_instinct("beta", new_id).status == "pending"
    assert store.get_instinct("beta", "old").behavior == "b"


def test_freeze_endpoint_needs_confirmation(home):
    (home / ROOT_REL).parent.mkdir(parents=True)
    (home / ROOT_REL).write_text(_yaml(), encoding="utf-8")
    c = _client()
    r = c.post("/api/agents/alpha/instincts/legacy/freeze", json={"confirm": False})
    assert r.status_code == 422 and (home / ROOT_REL).exists()
    r = c.post("/api/agents/alpha/instincts/legacy/freeze", json={"confirm": True})
    assert r.status_code == 200 and r.json()["moved"] == 1
    assert not (home / "global").exists()
    assert r.json()["inventory"]["rules"] == 1  # 隔离后计数不丢
    # 旧入口同样必须显式带身份
    assert c.get("/api/instincts/legacy").status_code == 400


def test_legacy_observations_are_counted_but_never_migrated(home):
    (home / "observations.jsonl").write_text(
        "\n".join(json.dumps({"type": "user_correction", "after": "不要这样做", "session": "s1"})
                  for _ in range(3)) + "\n")
    assert legacy.inventory()["observations"] == 3
    assert all("observation" not in r["ref"] for r in legacy.list_rules())
    assert get_agent("alpha") is not None
    assert not store.observations_path("alpha").exists()
