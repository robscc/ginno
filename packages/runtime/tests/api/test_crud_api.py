"""API integration tests for the CRUD endpoints (agents/todos/workflows/etc).

Note: the FastAPI lifespan seeds default agents (dev/research/writer), 7 todos,
and the pr-triage workflow into the isolated home on startup.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


# ------------------------------ agents ------------------------------ #
def test_agents_seeded(client):
    ids = {a["id"] for a in client.get("/api/agents").json()}
    assert {"dev", "research", "writer"} <= ids


def test_agent_create_update_delete(client):
    r = client.post("/api/agents", json={"id": "qa", "name": "QA"}).json()
    assert r["ok"] and r["agent"]["id"] == "qa"
    r = client.put("/api/agents/qa", json={"name": "QA2"}).json()
    assert r["agent"]["name"] == "QA2"
    assert client.delete("/api/agents/qa").json()["ok"] is True


def test_agent_duplicate_returns_error(client):
    r = client.post("/api/agents", json={"id": "dev", "name": "dup"}).json()
    assert r["ok"] is False and "already exists" in r["error"]


def test_agent_reorder_roundtrip(client):
    ids = [a["id"] for a in client.get("/api/agents").json()]
    assert ids == sorted(ids)  # 无 order 键 → 字母序起点
    rev = list(reversed(ids))
    assert client.post("/api/agents/reorder", json={"order": rev}).json()["ok"] is True
    assert [a["id"] for a in client.get("/api/agents").json()] == rev


def test_agent_reorder_validates_payload(client):
    ids = [a["id"] for a in client.get("/api/agents").json()]
    # 非列表 body
    r = client.post("/api/agents/reorder", json={"order": "dev"}).json()
    assert r["ok"] is False
    # 缺员（必须恰好覆盖全集）
    r = client.post("/api/agents/reorder", json={"order": ids[:1]}).json()
    assert r["ok"] is False
    # 重复 + 幽灵 id
    r = client.post("/api/agents/reorder", json={"order": ids + [ids[0]]}).json()
    assert r["ok"] is False
    r = client.post("/api/agents/reorder", json={"order": ids + ["ghost"]}).json()
    assert r["ok"] is False
    # 校验失败不得落盘
    assert [a["id"] for a in client.get("/api/agents").json()] == ids


# ------------------------------ todos ------------------------------ #
def test_todos_seeded_by_lifespan(client):
    assert len(client.get("/api/todos").json()) == 7


def test_todo_crud(client):
    before = len(client.get("/api/todos").json())
    todo = client.post("/api/todos", json={"title": "API task", "priority": "high"}).json()["todo"]
    assert todo["id"]
    assert len(client.get("/api/todos").json()) == before + 1
    upd = client.patch(f"/api/todos/{todo['id']}", json={"done": True}).json()
    assert upd["todo"]["done"] is True
    assert client.delete(f"/api/todos/{todo['id']}").json()["ok"] is True


def test_todo_create_requires_title(client):
    r = client.post("/api/todos", json={"title": ""}).json()
    assert r["ok"] is False


def test_todo_patch_unknown(client):
    r = client.patch("/api/todos/nope", json={"done": True}).json()
    assert r["ok"] is False


# ---------------------------- workflows ---------------------------- #
def test_workflows_seeded(client):
    ids = {w["id"] for w in client.get("/api/workflows").json()}
    assert "pr-triage" in ids


def test_workflow_create_and_delete(client):
    wf = client.post(
        "/api/workflows",
        json={"name": "Release", "description": "d", "steps": [{"title": "a"}, {"title": "b"}]},
    ).json()["workflow"]
    assert len(wf["steps"]) == 2
    assert client.delete(f"/api/workflows/{wf['id']}").json()["ok"] is True


def test_workflow_runs_list(client, monkeypatch):
    """运行列表以运行记录为准：初始为空；创建一个后恰好列出它（带 id 与状态）。"""
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script
    from ginno_runtime.workflows import store as wf_store

    assert client.get("/api/workflow_runs").json() == []
    monkeypatch.setattr(
        "ginno_runtime.api.workflows.build_model",
        lambda *a, **k: ScriptedChatModel(scripts=[script(text="ok")]),
    )
    wf = wf_store.create_def({"name": "LsWf", "dsl": {
        "entry": "s1",
        "nodes": [{"id": "s1", "type": "step", "agent": "dev", "goal": "x"}],
        "edges": [],
    }})
    run = client.post("/api/workflow_runs", json={"workflow_id": wf["id"]}).json()["run"]
    client.post(f"/api/workflow_runs/{run['id']}/_await")
    rows = client.get("/api/workflow_runs").json()
    assert [(r["id"], r["workflow_id"], r["status"]) for r in rows] == [
        (run["id"], wf["id"], "done")
    ], rows


# ---------------------------- providers ---------------------------- #
def test_providers_get(client):
    r = client.get("/api/providers").json()
    assert "default_provider" in r
    assert "providers" in r and "custom" in r["providers"]


def test_providers_put_and_default(client):
    r = client.put(
        "/api/providers",
        json={"providers": {"custom": {"enabled": True, "api_key": "k"}}, "default_provider": "custom"},
    ).json()
    assert r["ok"] is True
    assert r["default_provider"] == "custom"
    # round-trips
    assert client.get("/api/providers").json()["providers"]["custom"]["enabled"] is True


def test_provider_verify_endpoint_never_500s(client):
    r = client.post("/api/providers/does-not-exist/verify")
    assert r.status_code == 200
    assert r.json()["ok"] is False


# ------------------------------ skills ------------------------------ #
def test_skill_create_list_body_delete(client):
    body = "---\nname: hello\ndescription: say hi\n---\n# Body\nSay hello.\n"
    assert client.post("/api/skills", json={"name": "hello", "body": body}).json()["ok"] is True
    names = {s["name"] for s in client.get("/api/skills").json()}
    assert "hello" in names
    assert "Say hello." in client.get("/api/skills/hello/body").json()["body"]
    assert client.delete("/api/skills/hello").json()["ok"] is True


def test_skill_create_requires_name(client):
    r = client.post("/api/skills", json={"name": "", "body": "x"}).json()
    assert r["ok"] is False


# --------------------------- mcp / kb --------------------------- #
def test_mcp_config_get_put(client):
    assert client.get("/api/mcp/config").json() == {"mcpServers": {}}
    cfg = {"mcpServers": {"vault": {"transport": "stdio", "command": "x"}}}
    assert client.put("/api/mcp", json=cfg).json()["ok"] is True
    assert "vault" in client.get("/api/mcp/config").json()["mcpServers"]


def test_mcp_config_corrupt_reports_parse_error(client):
    """损坏的 mcp.json 不能伪装成空配置（否则前端读改写会覆盖原文件）：
    GET 带 parseError 报警，轮询端点也不得 500。"""
    from ginno_runtime import paths

    p = paths.mcp_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{ not valid json")
    r = client.get("/api/mcp/config").json()
    assert r["mcpServers"] == {} and r["parseError"]
    assert client.get("/api/mcp").status_code == 200


def test_mcp_empty_registry(client):
    r = client.get("/api/mcp").json()
    # status 数组（逐服务器连接状态，含 enabled/disabledTools/toolDetails）已进契约
    assert r == {"servers": [], "tools": [], "failed": [], "status": []}


def test_kb_servers_empty(client):
    assert client.get("/api/kb/servers").json() == []


# ---------------------------- artifacts ---------------------------- #
def test_artifacts_initially_empty(client):
    assert client.get("/api/artifacts?project_slug=default").json() == []


def test_artifact_delete_endpoint(client):
    from ginno_runtime import artifacts as art_store

    a = art_store.add_artifact("default", "file", "notes.md", "/v/notes.md")
    listed = client.get("/api/artifacts?project_slug=default").json()
    assert any(it["id"] == a["id"] for it in listed)
    assert client.delete(f"/api/artifacts/{a['id']}?project_slug=default").json() == {"ok": True}
    assert client.get("/api/artifacts?project_slug=default").json() == []
    # re-deleting an already-deleted id reports ok:false (idempotent, no side effects)
    assert client.delete(f"/api/artifacts/{a['id']}").json() == {"ok": False}


def test_artifact_delete_unknown_id(client):
    assert client.delete("/api/artifacts/nope").json() == {"ok": False}


def test_artifacts_session_filter_endpoint(client):
    from ginno_runtime import artifacts as art_store

    art_store.add_artifact("default", "file", "s1.csv", "/v/s1.csv", session_id="s1")
    art_store.add_artifact("default", "file", "s2.csv", "/v/s2.csv", session_id="s2")
    # unscoped (back-compat) returns both
    all_items = client.get("/api/artifacts?project_slug=default").json()
    assert {a["name"] for a in all_items} == {"s1.csv", "s2.csv"}
    # scoped returns only that session's artifacts
    s1 = client.get("/api/artifacts?project_slug=default&session_id=s1").json()
    assert [a["name"] for a in s1] == ["s1.csv"]
    assert client.get("/api/artifacts?project_slug=default&session_id=zz").json() == []
