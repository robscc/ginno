"""个人会话身份（agent 产品/技术方案 v1.3 · P02 / P03 / P07）。

- P02-01/P02-03：创建时显式目标失效 → 422，不静默换人；未指定 → 设置
  ``agents.default``（兼容旧键 ``default_agent_id``；与设置目录 P04 同一实现）→ 列表首位。
- P03-01/02/03：创建后 ``agent_id`` 不可变——PATCH、WS invoke、续跑、重试
  等旧入口的冲突目标一律零写入零执行；绑定角色失效时只读。
- P03-04/05：同身份复制继承 ``agent_id``；换人只能独立新建。
- P07：智能体配置没有个人知识库 / 默认目录字段，公共资源不随人走。
"""

from __future__ import annotations

import json
import pytest
from conftest import event_names, events_of

from ginno_runtime import paths
from ginno_runtime.agents import registry
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.api


def _post(client, **overrides):
    body = {"project_slug": "default", "workspace": "/tmp/gw", "agent_id": "dev"}
    body.update(overrides)
    return client.post("/api/sessions", json=body)


def _set_default(client, agent_id: str):
    r = client.post(f"/api/agents/{agent_id}/default")
    assert r.status_code == 200 and r.json()["ok"] is True


# ---- P02 创建与目标优先级 -------------------------------------------------


def test_create_explicit_unknown_agent_is_rejected(client, patch_build_model):
    patch_build_model(script(text="ok"))
    r = _post(client, agent_id="ghost")
    assert r.status_code == 422
    assert r.json()["code"] == "AGENT_UNAVAILABLE"
    # nothing was created — no silent fallback to the default agent
    assert client.get("/api/sessions").json() == []


def test_create_without_agent_uses_configured_default(client, patch_build_model):
    patch_build_model(script(text="ok"))
    ids = {a["id"] for a in client.get("/api/agents").json()}
    assert "research" in ids and "writer" in ids
    _set_default(client, "research")
    listed = {a["id"]: a["is_default"] for a in client.get("/api/agents").json()}
    assert listed["research"] is True
    assert sum(listed.values()) == 1
    # default persists in settings.json, decoupled from the order list
    settings = json.loads(paths.settings_path().read_text())
    assert settings["agents"]["default"] == "research"
    data = _post(client, agent_id=None).json()
    assert data["agent_id"] == "research"
    assert data["title"] == "Research Agent session"


def test_create_default_falls_back_to_first_when_unset_or_deleted(client, patch_build_model):
    patch_build_model(script(text="ok"))
    # 未显式设置：registry 回退列表首位（P04-02 升级前语义），is_default 标在首位
    first = client.get("/api/agents").json()[0]
    assert first["is_default"] is True
    data = _post(client, agent_id=None).json()
    assert data["agent_id"] == first["id"]
    _set_default(client, "research")
    assert client.delete("/api/agents/research").json()["ok"] is True
    # dangling default → first available, never the deleted id
    data = _post(client, agent_id=None).json()
    assert data["agent_id"] == first["id"] or data["agent_id"] != "research"


def test_set_default_rejects_unknown_agent(client):
    r = client.post("/api/agents/ghost/default")
    assert r.status_code == 404


def test_reorder_does_not_change_default(client, patch_build_model):
    """P04-02：排序与默认解耦——排序不改默认人。"""
    patch_build_model(script(text="ok"))
    _set_default(client, "writer")
    ids = [a["id"] for a in client.get("/api/agents").json()]
    assert client.post("/api/agents/reorder", json={"order": list(reversed(ids))}).json()["ok"]
    assert _post(client, agent_id=None).json()["agent_id"] == "writer"


# ---- P03 身份锁定 -----------------------------------------------------------


def test_patch_clear_agent_is_rejected_whole_patch_dropped(client, patch_build_model):
    patch_build_model(script(text="ok"))
    data = _post(client, agent_id="dev").json()
    r = client.patch(f"/api/sessions/{data['id']}", json={"agent_id": "", "title": "Hijack"})
    assert r.status_code == 409
    assert r.json()["code"] == "SESSION_AGENT_LOCKED"
    got = client.get(f"/api/sessions/{data['id']}").json()
    assert got["agent_id"] == "dev" and got["title"] == data["title"]


def test_patch_legacy_unbound_session_binds_once_then_locks(client, patch_build_model):
    """升级前没有身份的旧会话：首次显式绑定后同样锁定；失效目标拒绝。"""
    patch_build_model(script(text="ok"))
    sid = _post(client, agent_id=None).json()["id"]
    from ginno_runtime import server

    server._SESSIONS[sid]["agent_id"] = None  # as an upgrade-era record would read
    r = client.patch(f"/api/sessions/{sid}", json={"agent_id": "ghost"})
    assert r.status_code == 422
    r = client.patch(f"/api/sessions/{sid}", json={"agent_id": "research"})
    assert r.status_code == 200 and r.json()["session"]["agent_id"] == "research"
    r = client.patch(f"/api/sessions/{sid}", json={"agent_id": "writer"})
    assert r.status_code == 409


def test_ws_conflicting_target_zero_writes_then_legal_turn_runs(create_session, ws_conv, client):
    """P03-03：冲突 invoke 不写用户消息、不调模型；合法消息恰好执行一次。"""
    sid = create_session(script(text="ok"), agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("take over", agent_id="research")
        events = conv.recv_until("message.end", "error")
    assert events_of(events, "turn.start") == []
    assert events_of(events, "error")[0]["code"] == "SESSION_AGENT_LOCKED"
    # the rejection is closed by message.end right after the error frame
    with ws_conv(sid) as conv:
        conv.invoke("take over", agent_id="research")
        assert conv.recv()["event"] == "error"
        assert conv.recv()["event"] == "message.end"
    history = client.get(f"/api/sessions/{sid}/history").json()
    assert not [m for m in history.get("messages", []) if m.get("role") == "user"]
    assert client.get(f"/api/sessions/{sid}").json()["agent_id"] == "dev"
    with ws_conv(sid) as conv:
        conv.invoke("legal")
        events = conv.recv_until("message.end", "error")
    starts = events_of(events, "turn.start")
    assert len(starts) == 1 and starts[0]["agent_id"] == "dev"


def test_bound_agent_deleted_session_is_read_only(create_session, ws_conv, client):
    """P03：身份缺失/归档时只读——恢复原身份后才能续聊。"""
    model = script(text="ok")
    sid = create_session(model, agent_id="research")
    assert client.delete("/api/agents/research").json()["ok"] is True
    with ws_conv(sid) as conv:
        conv.invoke("still there?")
        events = conv.recv_until("message.end", "error")
    assert events_of(events, "turn.start") == []
    assert events_of(events, "error")[0]["code"] == "AGENT_UNAVAILABLE"
    assert events_of(events, "error")[0]["i18n_key"] == "stream.agent_unavailable"
    assert client.get(f"/api/sessions/{sid}").json()["agent_id"] == "research"


def test_guard_rules_unit(isolated_home):
    from ginno_runtime.agents.identity import (
        LOCKED_CODE,
        UNAVAILABLE_CODE,
        guard_session_agent,
        is_personal,
    )

    registry.ensure_seeded()
    assert is_personal({"type": None}) and is_personal({"type": "subagent"})
    assert not is_personal({"type": "team"}) and not is_personal({"type": "team-member"})
    # bound personal session
    assert guard_session_agent({"agent_id": "dev"}, None) == ("dev", None)
    assert guard_session_agent({"agent_id": "dev"}, "dev") == ("dev", None)
    assert guard_session_agent({"agent_id": "dev"}, "writer") == (None, LOCKED_CODE)
    assert guard_session_agent({"agent_id": "dev"}, "") == (None, LOCKED_CODE)
    assert guard_session_agent({"agent_id": "ghost"}, None) == (None, UNAVAILABLE_CODE)
    # legacy unbound
    assert guard_session_agent({}, "writer") == ("writer", None)
    assert guard_session_agent({}, "ghost") == (None, UNAVAILABLE_CODE)
    # team / remote keep their own routing
    assert guard_session_agent({"type": "team", "agent_id": "dev"}, "writer") == ("writer", None)
    assert guard_session_agent({"agent_id": "dev", "remote_peer": "vps"}, "writer") == ("writer", None)


# ---- P03-04/05 同身份复制 / 独立另开 ---------------------------------------


def test_fork_keeps_agent_identity(create_session, ws_conv, client):
    sid = create_session([script(text="one"), script(text="two")], agent_id="dev")
    for text in ("one", "two"):
        with ws_conv(sid) as conv:
            conv.invoke(text)
            conv.recv_until("message.end", "error")
    r = client.post(f"/api/sessions/{sid}/fork").json()
    assert r["ok"] is True, r
    copy = client.get(f"/api/sessions/{r['new_id']}").json()
    assert copy["id"] != sid and copy["agent_id"] == "dev"


def test_other_agent_means_independent_session(client, patch_build_model):
    """P03-05：从另一人名下新建是独立会话——新 sid、新身份，无原挂载。"""
    patch_build_model(script(text="ok"))
    src = _post(client, agent_id="dev", title="dev work").json()
    other = _post(client, agent_id="research", title="research work").json()
    assert other["id"] != src["id"]
    assert other["agent_id"] == "research" and src["agent_id"] == "dev"
    assert not other.get("context_folders") and not other.get("primary_folder")


# ---- P07 公共资源不随人 ------------------------------------------------------


def test_agent_config_has_no_private_knowledge_or_directory():
    """P07：智能体配置无私有知识库/默认目录字段——知识库公共，目录只随会话。"""
    fields = set(registry.AgentConfig.__dataclass_fields__)
    for forbidden in ("knowledge", "knowledge_bases", "default_folder", "context_folders",
                      "primary_folder", "workspace", "project", "members"):
        assert forbidden not in fields


def test_two_sessions_of_same_agent_mount_independent_folders(client, patch_build_model):
    """P07-02：同一角色两个会话各自挂载不同目录，互不影响；新会话默认无挂载。"""
    patch_build_model(script(text="ok"))
    from ginno_runtime import context_folders as cf

    library = paths.home() / "library"
    for name in ("alpha", "beta"):
        d = library / name
        d.mkdir(parents=True)
        cf.add_folder(str(d), name=name)
    ids = {f["name"]: f["id"] for f in cf.load_library()}
    a = _post(client, agent_id="dev", context_folders=[ids["alpha"]]).json()
    b = _post(client, agent_id="dev", context_folders=[ids["beta"]]).json()
    empty = _post(client, agent_id="dev").json()
    assert a["context_folders"] == [ids["alpha"]]
    assert b["context_folders"] == [ids["beta"]]
    assert empty.get("context_folders", []) == []
    # mounts live on the session, never on the agent record
    dev = client.get("/api/agents/dev").json()
    assert not any(k in dev for k in ("context_folders", "primary_folder", "knowledge"))


def test_legacy_default_agent_id_key_is_read_but_normalized(client, patch_build_model):
    """集成取舍：settings / session 两套默认人实现统一到 registry，规范键
    ``agents.default``；旧键 ``agents.default_agent_id`` 仍被读取，下次写入时清除。"""
    patch_build_model(script(text="ok"))
    paths.settings_path().write_text(json.dumps({"agents": {"default_agent_id": "writer"}}), encoding="utf-8")
    listed = {a["id"]: a["is_default"] for a in client.get("/api/agents").json()}
    assert listed["writer"] is True and sum(listed.values()) == 1
    assert client.get("/api/agents/default").json()["configured"] == "writer"
    assert _post(client, agent_id=None).json()["agent_id"] == "writer"
    # 再设默认：只写规范键，旧键不并存
    _set_default(client, "research")
    agents_cfg = json.loads(paths.settings_path().read_text())["agents"]
    assert agents_cfg["default"] == "research" and "default_agent_id" not in agents_cfg
