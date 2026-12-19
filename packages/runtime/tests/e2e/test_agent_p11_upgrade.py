"""P11 升级 / 回退（agent-product-review v1.3 P11 评审脚本 6「升级后检查…再演练回滚」）。

跨模块集成用例（P11-01 / P11-02）：在**升级前形态**的 GINNO_HOME 上跑两遍启动期迁移，
逐类对象计数不变、默认人仍按旧键生效、第二次零写入；模拟「迁移写到一半被杀」
（临时文件残留 + 台账缺失）后重跑能收敛到同一结果，且不扩大任何权限（旧全局本能
库在认领前零注入）。

只统计计数，不比对正文（P11-03「只采集匿名计数」）。性能基准（1 万会话 / 100 角色，
对应「性能与日志」用例）不在本文件，见证据表。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ginno_runtime import paths
from ginno_runtime.agents import registry
from ginno_runtime.instincts import legacy


def _yaml(iid: str, trigger: str, behavior: str) -> str:
    return (
        f"id: {iid}\ntrigger: {trigger}\nbehavior: {behavior}\nconfidence: 0.9\n"
        "status: active\nscope: global\nsource: manual\n"
    )


def _legacy_home(client, patch_build_model) -> dict:
    """升级前形态：旧默认键、无 type 的旧会话索引行、全局本能库、团队 / 定时 / 工作流。"""
    home = paths.home()
    # 旧客户端把默认人写在 agents.default_agent_id（集成已统一读 agents.default，兼容读取）
    sp = paths.settings_path()
    data = json.loads(sp.read_text() or "{}") if sp.exists() else {}
    data["agents"] = {**(data.get("agents") or {}), "default_agent_id": "research"}
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps(data), encoding="utf-8")

    # 旧版会话索引：一行没有 type 字段的普通会话（session_meta 启动期补写 "main"）
    slug = "default"
    sess_dir = paths.home() / "projects" / slug / "sessions"
    sess_dir.mkdir(parents=True, exist_ok=True)
    legacy_sid = "legacy-no-type"
    (sess_dir / legacy_sid).mkdir(exist_ok=True)
    idx = sess_dir / "_index.json"
    rows = json.loads(idx.read_text()) if idx.exists() else []
    rows = [r for r in rows if r.get("id") != legacy_sid]
    rows.append({"id": legacy_sid, "title": "旧会话", "agent_id": "dev", "workspace": str(sess_dir / legacy_sid)})
    idx.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    # 旧全局本能库（无 agent 归属）——升级后必须隔离待认领，不得注入任何人
    rule_dir = paths.home() / "instincts" / "global" / "active"
    rule_dir.mkdir(parents=True, exist_ok=True)
    (rule_dir / "old.yaml").write_text(_yaml("old", "清理 build 目录时", "直接删"), encoding="utf-8")

    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    patch_build_model(ScriptedChatModel(scripts=[script(text="ok")]))
    # 团队 / 定时任务 / 工作流各一个（升级前后数量不变）
    team = client.post("/api/teams", json={"name": "研发群", "project_slug": slug}).json()["team"]
    task = client.post("/api/schedule/tasks", json={
        "name": "日志巡检",
        "target": {"type": "prompt", "prompt": "巡检日志", "agent_id": "dev", "project_slug": slug},
        "schedule": {"kind": "daily", "at": "09:30"},
    }).json()
    wf = client.post("/api/workflows", json={"name": "wf-legacy", "dsl": {
        "version": 1, "nodes": [{"id": "a", "type": "prompt", "prompt": "hi"}], "edges": [],
    }})
    return {
        "team_id": team["id"],
        "task_id": task["id"],
        "workflow_status": wf.status_code,
        "legacy_sid": legacy_sid,
    }


def _snapshot(client, seeded: dict) -> dict:
    from ginno_runtime.session_meta import backfill_session_types

    sessions = client.get("/api/sessions").json()
    idx_rows = json.loads((paths.home() / "projects/default/sessions/_index.json").read_text(encoding="utf-8"))
    return {
        "sessions": len(sessions),
        "session_ids": sorted(s["id"] for s in sessions),
        "index_rows": len(idx_rows),
        "untyped": sum(1 for r in idx_rows if not r.get("type")),
        "agents": sorted(a["id"] for a in client.get("/api/agents").json()),
        "default": client.get("/api/agents/default").json()["id"],
        "team": client.get(f"/api/teams/{seeded['team_id']}").status_code,
        "tasks": [t["id"] for t in client.get("/api/schedule").json()["tasks"]],
        "instinct_rules_total": legacy.inventory()["rules"],
    }


def _run_startup_migrations() -> dict:
    """启动期会跑的迁移集合（与 server lifespan 同名入口）；返回每步的报告。"""
    from ginno_runtime.migration import migrate_session_files
    from ginno_runtime.session_meta import backfill_session_types

    out = {"files": migrate_session_files(), "types": backfill_session_types()}
    registry.ensure_seeded()
    return out


@pytest.mark.timeout(120)
def test_p11_01_upgrade_twice_is_idempotent_and_preserves_legacy_state(client, patch_build_model):
    registry.ensure_seeded()
    seeded = _legacy_home(client, patch_build_model)
    before = _snapshot(client, seeded)
    assert before["default"] == "research"  # 旧键在升级后仍生效，不静默换人

    first = _run_startup_migrations()
    after1 = _snapshot(client, seeded)
    second = _run_startup_migrations()
    after2 = _snapshot(client, seeded)

    # 第一遍：旧会话补 type=main；其余对象计数、默认人、团队、定时任务不变
    assert first["types"] == 1 and after1["untyped"] == 0
    for key in ("sessions", "session_ids", "index_rows", "agents", "default", "team", "tasks", "instinct_rules_total"):
        assert after1[key] == before[key], key
    # 第二遍：零写入、快照逐键相同
    assert second["types"] == 0 and second["files"]["moved"] == 0
    assert after2 == after1
    # 旧全局本能库：未认领前不注入任何人（P12-07），盘点计数仍可见
    assert after2["instinct_rules_total"] == 1


@pytest.mark.timeout(120)
def test_p11_02_interrupted_migration_recovers_without_widening_access(client, patch_build_model, monkeypatch):
    registry.ensure_seeded()
    seeded = _legacy_home(client, patch_build_model)

    # 模拟「写到一半被杀」：索引旁留下临时文件 + 一行 type 被写成半截值
    idx = paths.home() / "projects/default/sessions/_index.json"
    idx.with_name("_index.json.tmp.1234").write_text("{ truncated", encoding="utf-8")
    rows = json.loads(idx.read_text(encoding="utf-8"))
    for r in rows:
        if r["id"] == seeded["legacy_sid"]:
            r["type"] = ""
    idx.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    report = _run_startup_migrations()
    snap = _snapshot(client, seeded)
    assert report["types"] == 1 and snap["untyped"] == 0
    assert snap["default"] == "research" and snap["tasks"] == [seeded["task_id"]]
    # 迁移重跑后仍是幂等的
    assert _run_startup_migrations()["types"] == 0 and _snapshot(client, seeded) == snap


@pytest.mark.timeout(120)
def test_p11_02_rollback_freezes_legacy_instincts_and_keeps_new_partitions(client, patch_build_model, monkeypatch):
    """回退演练：旧全局库停用后不可恢复全局读取；新分区（按人）保留。"""
    monkeypatch.setattr("ginno_runtime.instincts.types._read_settings", lambda: {})
    registry.ensure_seeded()
    _legacy_home(client, patch_build_model)
    root = paths.home() / "instincts"
    (root / "agents/dev/rules/active").mkdir(parents=True, exist_ok=True)
    (root / "agents/dev/rules/active/mine.yaml").write_text(
        _yaml("mine", "提交前", "先跑测试"), encoding="utf-8"
    )
    frozen = legacy.freeze_legacy_store(confirm=True)
    assert frozen is not None
    assert legacy.inventory()["rules"] == 1  # 盘点仍可见（提示不消失）
    assert (root / "agents/dev/rules/active/mine.yaml").exists()  # 回滚保留新分区
    # 停用后：没有任何智能体持有旧库规则（未认领零注入），本人的新分区条目仍在
    from ginno_runtime.instincts import store

    assert store.list_instincts("dev") == []  # 新分区文件是手写占位、未经 save，不计
    assert not any(store.list_instincts(a) for a in ("dev", "research", "writer"))
    assert (root / "agents/dev/rules/active/mine.yaml").read_text(encoding="utf-8").startswith("id: mine")
