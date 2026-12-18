"""智能体目录（agent-product-review v1.3 P04 / P14）回归。

P04-01 新建与持久化（服务端生成 ID、ID 不可变）
P04-02 默认与排序解耦
P04-03 复制身份边界（白名单，私有数据不带入）
P04-05 归档保护与恢复（依赖阻塞、默认替换、最后角色、归档后不可新建）
P04-06 版本冲突（expected_revision）
P14-01/02/03 子智能体模型解析链（覆盖 → 类型默认 → 父会话）与失效回退
P14-04 类型表加载失败 ≠ 空表（503）
P14-06 全局类型影响范围
"""

from __future__ import annotations

import asyncio
import json

import pytest


def asyncio_run(coro):
    return asyncio.run(coro)

from ginno_runtime import providers as prov_mod
from ginno_runtime import subagent_types as st_mod
from ginno_runtime import subagent_types
from ginno_runtime.agents import registry

pytestmark = pytest.mark.unit


def _providers(monkeypatch, *, p2_enabled=True, p2_default="M3"):
    providers = {
        "p1": {"enabled": True, "name": "甲", "models": ["M1", "M2"], "default_model": "M1"},
        "p2": {"enabled": p2_enabled, "name": "乙", "models": ["M3"], "default_model": p2_default},
    }
    configs = {
        "p1": {"id": "p1", "name": "甲", "models": ["M1", "M2"]},
        "p2": {"id": "p2", "name": "乙", "models": ["M3"]},
    }
    monkeypatch.setattr(prov_mod, "load_providers", lambda: providers)
    monkeypatch.setattr(prov_mod, "load_configs", lambda *a, **k: list(configs.values()))
    monkeypatch.setattr(prov_mod, "get_config", lambda pid, *a, **k: configs.get(pid))
    configs["custom"] = {"id": "custom", "name": "内置", "models": ["M9"]}
    monkeypatch.setattr(
        prov_mod, "model_for_provider",
        lambda provs, pid: (provs.get(pid) or {}).get("default_model") or "",
    )
    return providers


def _seed_type(home, name="researcher", model="p1/M2"):
    st_mod.ensure_seeded()  # 内置四类型（reviewer/implementer…）与真机一致
    d = home / "agents" / "subagents"
    d.mkdir(parents=True, exist_ok=True)
    fm = f"name: {name}\ndescription: t\nmodel: {model}\n"
    (d / f"{name}.md").write_text(f"---\n{fm}---\n\nbody\n", encoding="utf-8")
    st_mod._CACHE = None
    st_mod._DIR_STATE = None


# ------------------------- P04-01 -------------------------


def test_create_generates_stable_id_and_id_is_immutable(isolated_home):
    made = registry.create_agent({"name": "QA Helper"})
    assert made.id == "qa-helper"
    again = registry.create_agent({"name": "QA Helper"})
    assert again.id == "qa-helper-2"  # 重名 → 新 ID 区分，不覆盖
    updated = registry.update_agent(made.id, {"id": "hacked", "name": "renamed"})
    assert updated.id == "qa-helper" and updated.name == "renamed"
    # 角色配置无个人知识库 / 默认目录字段
    assert not {"knowledge_base", "default_project", "default_dir", "workspace"} & set(
        updated.to_dict()
    )


def test_deleted_id_is_not_reused(isolated_home):
    made = registry.create_agent({"id": "temp-role", "name": "x"})
    registry.delete_agent(made.id)
    assert registry.generate_agent_id("temp-role") != "temp-role"
    with pytest.raises(ValueError):
        registry.create_agent({"id": made.id, "name": "again"})


# ------------------------- P04-02 -------------------------


def test_reorder_does_not_change_default_and_default_is_explicit(isolated_home):
    registry.ensure_seeded()
    assert registry.default_agent_id() == "dev"  # 首位回退（升级前语义）
    registry.set_default_agent("dev")  # 显式化后排序才与默认解耦
    registry.set_agent_order(["research", "dev", "writer", "workflow-dev"])
    assert [a.id for a in registry.list_agents()][0] == "research"
    assert registry.default_agent_id() == "dev"  # 排序不改默认
    registry.set_default_agent("writer")
    assert registry.default_agent_source() == {
        "id": "writer", "source": "explicit", "configured": "writer"
    }
    # 显式默认被永久删除 → 回退首位（删除端点清掉失效默认）
    registry.delete_agent("writer")
    src = registry.default_agent_source()
    assert src == {"id": "research", "source": "first", "configured": None}
    # 显式默认被归档（指定顶替者）→ 默认人随之切换
    registry.set_default_agent("research")
    registry.archive_agent("research", new_default_id="dev")
    assert registry.default_agent_id() == "dev"


@pytest.mark.api
def test_api_default_endpoint_and_order(client):
    ids = [a["id"] for a in client.get("/api/agents").json()]
    assert client.get("/api/agents/default").json() == {
        "id": ids[0], "source": "first", "configured": None
    }
    r = client.post("/api/agents/research/default")
    assert r.status_code == 200 and r.json()["ok"]
    assert all(a["is_default"] == (a["id"] == "research") for a in client.get("/api/agents").json())
    moved = ["writer", *ids[:1], "research", "workflow-dev"]
    assert client.post("/api/agents/reorder", json={"order": moved}).json()["ok"]
    assert client.get("/api/agents/default").json()["id"] == "research"


# ------------------------- P04-03 -------------------------


def test_clone_whitelist_excludes_private_data(isolated_home, monkeypatch):
    _providers(monkeypatch)
    _seed_type(isolated_home)
    src = registry.create_agent(
        {
            "id": "src",
            "name": "源",
            "description": "职责",
            "system_prompt": "p",
            "provider": "p1",
            "provider_explicit": True,
            "model": "M2",
            "tools_allow": ["*"],
            "subagent_models": {"researcher": {"provider": "p1", "model": "M1"}},
        }
    )
    (isolated_home / "agents" / "src" / "memory").mkdir(parents=True)
    (isolated_home / "agents" / "src" / "memory" / "e1.md").write_text("private")
    clone = registry.clone_agent("src")
    assert clone.id != "src"
    assert (clone.name, clone.description, clone.system_prompt) == ("源 (copy)", "职责", "p")
    assert (clone.provider, clone.model) == ("p1", "M2")
    assert clone.tools_allow == registry._CLONE_READONLY_TOOLS  # 未确认权限 → 只读基线
    assert clone.subagent_models == {}  # P14-08 默认不复制绑定
    assert not (isolated_home / "agents" / clone.id / "memory").exists()  # 记忆不带入
    full = registry.clone_agent(
        "src", copy_tools=True, copy_connectors=True, copy_subagent_models=True
    )
    assert full.tools_allow == ["*"]
    assert full.subagent_models == {"researcher": {"provider": "p1", "model": "M1"}}
    full2 = registry.update_agent(full.id, {"subagent_models": {}})
    assert registry.get_agent("src").subagent_models  # 改副本不影响源
    assert full2.subagent_models == {}


@pytest.mark.api
def test_api_clone_endpoint(client, monkeypatch):
    _providers(monkeypatch)
    r = client.post("/api/agents/research/clone", json={"copy_subagent_models": False})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["agent"]["id"] != "research" and body["agent"]["subagent_models"] == {}
    dup = client.post("/api/agents/research/clone", json={"new_id": body["agent"]["id"]})
    assert dup.status_code == 409 and dup.json()["code"] == "AGENT_CLONE_INVALID"
    assert client.post("/api/agents/nope/clone", json={}).status_code == 404


# ------------------------- P04-05 -------------------------


@pytest.mark.api
def test_archive_blocks_on_dependencies_then_restores(client, monkeypatch):
    from ginno_runtime import schedule_store

    task_id = schedule_store.new_task_id()
    schedule_store.upsert_task({"id": task_id, "name": "t", "agent_id": "research", "enabled": True})
    imp = client.get("/api/agents/research/impact").json()
    assert [b["kind"] for b in imp["blocks"]] == ["schedule"]  # 工作流引用只列不阻塞
    assert imp["is_default"] is False
    r = client.post("/api/agents/research/archive", json={})
    assert r.status_code == 409 and r.json()["code"] == "AGENT_ARCHIVE_BLOCKED"
    assert r.json()["blocks"][0]["id"] == task_id
    assert registry.get_agent("research").archived_at is None  # 原记录不变

    schedule_store.patch_task(task_id, {"enabled": False})
    assert client.post("/api/agents/research/archive", json={}).status_code == 200
    # 归档：目录默认不列出、显示已归档时列出、写被拒、新建会话 409
    assert "research" not in [a["id"] for a in client.get("/api/agents").json()]
    arch = [a for a in client.get("/api/agents?include_archived=true").json() if a["id"] == "research"]
    assert arch and arch[0]["archived"] is True
    w = client.put("/api/agents/research", json={"name": "x"})
    assert w.status_code == 409 and w.json()["code"] == "AGENT_ARCHIVED"
    c = client.post("/api/sessions", json={"project_slug": "default", "agent_id": "research",
                                           "workspace": str(monkeypatch)})
    assert c.status_code == 409 and c.json()["code"] == "AGENT_ARCHIVED"
    assert client.post("/api/agents/research/default").status_code == 409

    assert client.post("/api/agents/research/restore").status_code == 200
    assert registry.get_agent("research").archived_at is None  # 原 ID 可续聊
    assert "research" in [a["id"] for a in client.get("/api/agents").json()]


@pytest.mark.api
def test_archive_default_requires_replacement(client):
    first = client.get("/api/agents/default").json()["id"]
    r = client.post(f"/api/agents/{first}/archive", json={})
    assert r.status_code == 409 and r.json()["code"] == "AGENT_DEFAULT_UNREPLACED"
    r2 = client.post(f"/api/agents/{first}/archive", json={"new_default_id": "research"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["default_id"] == "research"
    assert client.get("/api/agents/default").json()["id"] == "research"


def test_last_usable_agent_cannot_be_archived(isolated_home):
    registry.ensure_seeded()
    for a in list(registry.list_agents()):
        if a.id != "dev":
            registry.archive_agent(a.id) if registry.default_agent_id() != a.id else None
    with pytest.raises(registry.LastAgentError):
        registry.archive_agent("dev", new_default_id="dev")
    assert registry.get_agent("dev").archived_at is None


# ------------------------- P04-06 -------------------------


@pytest.mark.api
def test_update_revision_conflict_and_affected_sessions(client):
    row = client.get("/api/agents/dev").json()
    r1 = client.put("/api/agents/dev", json={"name": "窗口甲", "expected_revision": row["revision"]})
    assert r1.status_code == 200 and r1.json()["revision"] == row["revision"] + 1
    assert r1.json()["saved_at"] > 0 and r1.json()["affected_sessions"] == 0
    r2 = client.put("/api/agents/dev", json={"name": "窗口乙", "expected_revision": row["revision"]})
    assert r2.status_code == 409 and r2.json()["code"] == "AGENT_REVISION_CONFLICT"
    assert r2.json()["current"]["name"] == "窗口甲"  # 差异可读
    assert client.get("/api/agents/dev").json()["name"] == "窗口甲"  # 甲未被覆盖


# ------------------------- P14 -------------------------


def _resolve(monkeypatch, agent_id, parent, type_name="researcher"):
    from ginno_runtime.subagent_scheduler.spawn import resolve_subagent_model

    return resolve_subagent_model(agent_id, subagent_types.get_subagent_type(type_name), parent)


def test_p14_resolution_chain(isolated_home, monkeypatch):
    _providers(monkeypatch)
    _seed_type(isolated_home, model="p1/M2")  # 类型默认 甲 M2
    registry.ensure_seeded()
    registry.update_agent(
        "dev", {"subagent_models": {
            "researcher": {"provider": "p2", "model": "M3"},   # 显式模型
            "reviewer": {"provider": "p2", "model": ""},       # 供应商默认
        }}
    )
    assert _resolve(monkeypatch, "dev", ("p1", "M1")) .__dict__ == {
        "provider": "p2", "model": "M3", "source": "override", "reason": ""}
    assert _resolve(monkeypatch, "research", ("p1", "M1")).__dict__ == {
        "provider": "p1", "model": "M2", "source": "type", "reason": ""}  # 他人不受影响
    # 评审型无类型默认 → 跟随父会话；执行型未覆盖 → 父会话 M1
    assert _resolve(monkeypatch, "dev", ("p1", "M1"), "reviewer").__dict__ == {
        "provider": "p2", "model": "M3", "source": "override", "reason": ""}
    assert _resolve(monkeypatch, "dev", ("p1", "M1"), "implementer").__dict__ == {
        "provider": "p1", "model": "M1", "source": "parent", "reason": ""}
    # 恢复继承：只移除目标项，其余绑定与配置保留
    kept = registry.update_agent("dev", {"subagent_models": {"reviewer": {"provider": "p2", "model": ""}}})
    assert set(kept.subagent_models) == {"reviewer"}
    assert _resolve(monkeypatch, "dev", ("p1", "M1")).source == "type"
    # 无父会话上下文（设置页预览）：跟随父会话且 model 留空
    assert _resolve(monkeypatch, "dev", None, "implementer").model == ""


def test_p14_invalid_override_falls_back_with_reason(isolated_home, monkeypatch):
    _providers(monkeypatch, p2_enabled=True)
    _seed_type(isolated_home, model="p1/M2")
    registry.ensure_seeded()
    registry.update_agent("dev", {"subagent_models": {
        "researcher": {"provider": "p2", "model": "M3"},
        "reviewer": {"provider": "p2", "model": ""},  # 供应商默认
    }})
    # 供应商禁用 → 跳过覆盖回落类型默认，原因可读
    _providers(monkeypatch, p2_enabled=False)
    r = _resolve(monkeypatch, "dev", ("p1", "M1"))
    assert (r.provider, r.model, r.source) == ("p1", "M2", "type")
    assert r.reason == "provider_disabled:p2"
    # 供应商默认缺失 → 同样回落
    _providers(monkeypatch, p2_default="")
    r2 = _resolve(monkeypatch, "dev", ("p1", "M1"), "reviewer")
    assert r2.source == "parent" and r2.reason == "provider_no_default_model:p2"
    # 原绑定保留在配置里，不被清空
    assert registry.get_agent("dev").subagent_models["researcher"] == {"provider": "p2", "model": "M3"}


def test_p14_spawn_uses_same_resolver(isolated_home, monkeypatch):
    """派发路径与预览同源：旧入口 _agent_type_model_override（scheduler 导出）
    与 resolve_subagent_model 给出同一结果。"""
    from ginno_runtime.subagent_scheduler import spawn

    _providers(monkeypatch)
    _seed_type(isolated_home, model="p1/M2")
    registry.ensure_seeded()
    registry.update_agent("dev", {"subagent_models": {"researcher": {"provider": "p2", "model": "M3"}}})
    r = spawn.resolve_subagent_model("dev", subagent_types.get_subagent_type("researcher"), ("p1", "M1"))
    assert (r.provider, r.model, r.source) == ("p2", "M3", "override")
    assert spawn._agent_type_model_override("dev", "researcher") == ("p2", "M3")
    assert spawn._agent_type_model_override("research", "researcher") is None


def test_p14_api_preview_and_type_impact(client, monkeypatch):
    _providers(monkeypatch)
    r = client.get("/api/agents/dev/subagent-models", params={"parent_provider": "p1", "parent_model": "M1"})
    assert r.status_code == 200, r.text
    body = r.json()
    names = [x["type"] for x in body["rows"]]
    assert {"explore", "researcher", "reviewer", "implementer"} <= set(names)
    row = next(x for x in body["rows"] if x["type"] == "researcher")
    assert row["override"] is None and row["effective"]["source"] == "parent"
    assert row["has_parent"] is True

    imp = client.get("/api/subagent_types/researcher/impact")
    assert imp.status_code == 200
    assert imp.json()["inheriting"] and imp.json()["overriding"] == []
    assert client.get("/api/subagent_types/nope/impact").status_code == 404


    # 类型目录加载失败 → 503，不是空表
    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(subagent_types, "load_subagent_types", _boom)
    r2 = client.get("/api/agents/dev/subagent-models")
    assert r2.status_code == 503 and r2.json()["code"] == "SUBAGENT_TYPES_UNAVAILABLE"

def test_workflow_fork_is_idempotent_with_residual_dir(isolated_home):
    """回归：工作流 fork 的私有目录先于配置存在 / 配置被删而目录残留时，fork 仍可
    创建且幂等（曾因 id_is_taken 把残留目录算作占用而让 workflow 恢复失败）。"""
    registry.ensure_seeded()
    (isolated_home / "agents" / "wf-run1-dev" / "memory").mkdir(parents=True)
    fork = registry.fork_agent("dev", "wf-run1-dev")
    assert fork.id == "wf-run1-dev"
    assert registry.fork_agent("dev", "wf-run1-dev").id == "wf-run1-dev"
    registry.delete_agent("wf-run1-dev")  # 目录仍在
    assert registry.fork_agent("dev", "wf-run1-dev").id == "wf-run1-dev"


# ------------------------- P04-05 归档：替代校验与「不继续执行」------------------


def _default_is_dev(client) -> None:
    if client.get("/api/agents/default").json()["source"] != "explicit":
        assert client.post("/api/agents/dev/default").status_code == 200
    assert client.get("/api/agents/default").json()["id"] == "dev"


@pytest.mark.api
@pytest.mark.parametrize(
    ("new_default", "code"),
    [
        ("dev", "AGENT_DEFAULT_SELF_REPLACEMENT"),  # 主审复现：自身顶替自身
        ("nope-such", "AGENT_ARCHIVE_INVALID"),
        ("", "AGENT_DEFAULT_UNREPLACED"),
    ],
)
def test_archive_default_rejects_self_or_invalid_replacement_without_write(client, new_default, code):
    """主审复现：ensure_seeded(); set_default_agent('dev'); archive_agent('dev',
    new_default_id='dev') 曾成功且默认静默滑到 research。"""
    _default_is_dev(client)
    before = {a["id"]: a for a in client.get("/api/agents?include_archived=true").json()}
    r = client.post("/api/agents/dev/archive", json={"new_default_id": new_default})
    assert r.status_code in (409, 422), r.text
    assert r.json()["code"] == code
    # 校验失败零写入：归档标记、revision、默认人均不变
    after = {a["id"]: a for a in client.get("/api/agents?include_archived=true").json()}
    assert after == before
    assert client.get("/api/agents/default").json()["id"] == "dev"


def test_archive_self_replacement_registry_level(isolated_home):
    registry.ensure_seeded()
    registry.set_default_agent("dev")
    before = registry.get_agent("dev").to_dict()
    for bad in ("dev", "missing-agent"):
        with pytest.raises(ValueError):
            registry.archive_agent("dev", new_default_id=bad)
        assert registry.get_agent("dev").to_dict() == before
        assert registry.default_agent_id() == "dev"


def test_archived_agent_is_not_executed_and_does_not_fall_back(isolated_home):
    """归档后：fork / 工作流节点不再以该角色执行；会话守卫识别归档绑定；
    静态引用（工作流定义、团队署名）照旧可读。"""
    from ginno_runtime.api.sessions import archived_session_agent
    from ginno_runtime.workflows.nodes import agent_helpers as ah

    registry.ensure_seeded()
    registry.set_default_agent("dev")
    registry.archive_agent("research", new_default_id="dev")
    # get_agent 仍可读（只读详情 / 影响盘点需要）
    assert registry.get_agent("research").archived_at
    with pytest.raises(registry.AgentArchivedError):
        registry.fork_agent("research", "wf-x-research")
    # 工作流：显式引用归档角色 → 不以其 persona 执行，回退并给出可见警告
    agent, warn = ah.resolve_agent("research")
    assert agent.id != "research" and warn and "research" in warn
    # 未指定 agent（DSL 缺省 dev）且 dev 也归档 → 仍不落到归档角色
    registry.archive_agent("dev", new_default_id="writer")
    agent2, warn2 = ah.resolve_agent(None)
    assert agent2.id == "writer" and not agent2.archived_at and warn2
    # 会话守卫：按会话绑定 / 显式 agent_id 识别；可用角色与未知 id 不拦
    assert archived_session_agent({"agent_id": "research"}) == "research"
    assert archived_session_agent({"agent_id": "writer"}, "research") == "research"
    assert archived_session_agent({"agent_id": "writer"}) == ""
    assert archived_session_agent({"agent_id": "ghost-id"}) == ""
    assert archived_session_agent(None, "research") == "research"


@pytest.mark.api
def test_run_stream_refuses_archived_agent_without_fallback(client, monkeypatch):
    """_run_stream 是全部回合入口的单点：归档角色 → 不跑图、不换人、发
    AGENT_ARCHIVED 错误 + message.end。"""
    import asyncio

    from ginno_runtime import server_shared as shared
    from ginno_runtime.api.stream.turn import _run_stream
    from ginno_runtime.api.stream.outcome import TurnOutcome

    _default_is_dev(client)
    assert client.post("/api/agents/research/archive", json={}).status_code == 200
    events: list[tuple[str, dict]] = []
    sid = "sess-archived-test"

    async def fake_push(session_id, ev, data, turn_id=None, **kw):
        events.append((ev, data))

    monkeypatch.setattr(shared, "_push_session_event", fake_push)
    monkeypatch.setattr("ginno_runtime.api.stream.turn._push_session_event", fake_push)
    monkeypatch.setattr("ginno_runtime.api.stream.turn._sync_authority.reason", lambda s: None)
    ran = []

    async def boom(*a, **k):
        ran.append(1)

    monkeypatch.setattr("ginno_runtime.api.stream.turn._stream_graph", boom)
    out = asyncio.run(
        _run_stream(None, object(), {"configurable": {"turn_id": "t1"}}, "hi",
                    {"session_id": sid, "agent_id": "research"})
    )
    assert out is TurnOutcome.FAILED and ran == []
    kinds = [e for e, _ in events]
    assert kinds == ["notice", "message.end"]
    assert events[0][1]["code"] == "AGENT_ARCHIVED" and events[0][1]["agent_id"] == "research"


@pytest.mark.api
def test_team_add_member_and_schedule_refuse_archived_agent(client, monkeypatch):
    from ginno_runtime import schedule_store

    provs = _providers(monkeypatch)
    provs["custom"] = {"enabled": True, "name": "内置", "models": ["M9"], "default_model": "M9"}
    _default_is_dev(client)
    assert client.post("/api/agents/research/archive", json={}).status_code == 200
    team = client.post("/api/teams", json={"name": "归档校验", "project_slug": "default", "agent_id": "dev"})
    assert team.status_code == 200, team.text
    assert team.json().get("ok"), team.text
    tid = team.json()["team"]["id"]
    r = client.post(f"/api/teams/{tid}/members", json={"agent_id": "research", "display_name": "r"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("ok") is False and body.get("code") == "AGENT_ARCHIVED", body
    members = [m["agent_id"] for m in client.get(f"/api/teams/{tid}").json()["team"]["members"]]
    assert "research" not in members
    # 定时任务：归档后重新启用的窗口内不再自动执行（记失败，不建会话）
    from ginno_runtime import scheduler

    task_id = schedule_store.new_task_id()
    schedule_store.upsert_task({
        "id": task_id, "name": "t", "agent_id": "research", "enabled": True,
        "target": {"type": "prompt", "project_slug": "default", "agent_id": "research", "prompt": "x"},
    })
    res = asyncio_run(scheduler._run_prompt_target(schedule_store.get_task(task_id), {"run_id": "r-x"}))
    assert res["ok"] is False and res.get("code") == "AGENT_ARCHIVED"


# ------------------------- P04-04 描述生成草稿 -------------------------


class _FakeModel:
    def __init__(self, text: str):
        self.text = text
        self.calls = 0

    async def ainvoke(self, msgs):
        self.calls += 1
        from langchain_core.messages import AIMessage

        return AIMessage(content=self.text)


@pytest.mark.api
def test_draft_from_description_previews_without_creating_or_granting(client, monkeypatch, tmp_path):
    """模拟生成器返回包含写权限的建议：只得到草稿，角色数 +0，tools_allow 为
    只读基线，写工具只出现在建议里且标 write=true。"""
    from ginno_runtime.api import agents_admin, team_generate

    fake = _FakeModel(
        '{"name": "发布助手", "description": "负责发版", "system_prompt": "你负责发版。", '
        '"icon": "Rocket", "color": "pink", "tools": ["read_file", "git_push", "bash", "bad tool!", "read_file"]}'
    )
    monkeypatch.setattr(team_generate, "_default_model", lambda: fake)
    monkeypatch.setattr("ginno_runtime.usage.record_message", lambda *a, **k: None)
    before = sorted(p.name for p in (tmp_path / "agents").glob("*.json"))
    n0 = len(client.get("/api/agents?include_archived=true").json())
    r = client.post("/api/agents/draft", json={"description": "帮我管理发版流程，必要时提交代码"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["created"] is False and fake.calls == 1
    d = body["draft"]
    assert d["name"] == "发布助手" and d["icon"] == "rocket" and d["color"] == "blue"  # 非主题色回落
    assert d["tools_allow"] == registry._CLONE_READONLY_TOOLS  # 不自动授权
    assert d["suggested_tools"] == [
        {"tool": "read_file", "write": False},
        {"tool": "git_push", "write": True},
        {"tool": "bash", "write": True},
    ]
    # 零写入：角色数与文件都不变
    assert len(client.get("/api/agents?include_archived=true").json()) == n0
    assert sorted(p.name for p in (tmp_path / "agents").glob("*.json")) == before
    # 空描述 / 模型返回垃圾 → 422，同样不创建
    assert client.post("/api/agents/draft", json={"description": "  "}).status_code == 422
    monkeypatch.setattr(team_generate, "_default_model", lambda: _FakeModel("not json"))
    bad = client.post("/api/agents/draft", json={"description": "x"})
    assert bad.status_code == 422 and bad.json()["code"] == "AGENT_DRAFT_INVALID"
    assert len(client.get("/api/agents?include_archived=true").json()) == n0
    assert agents_admin._clean_draft({"name": "x", "color": "violet"}, "d")["color"] == "violet"
    assert agents_admin.draft_write_tool("write_file") and agents_admin.draft_write_tool("browser_navigate")
    assert not agents_admin.draft_write_tool("read_file") and not agents_admin.draft_write_tool("todo_list")
