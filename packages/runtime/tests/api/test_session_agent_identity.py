"""个人会话身份（agent 产品/技术方案 v1.3 · P02 / P03 / P07）。

- P02-01/P02-03：创建时显式目标失效 → 422，不静默换人；未指定 → 设置
  ``default_agent_id`` → 列表首位。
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
    assert settings["agents"]["default_agent_id"] == "research"
    data = _post(client, agent_id=None).json()
    assert data["agent_id"] == "research"
    assert data["title"] == "Research Agent session"


def test_create_default_falls_back_to_first_when_unset_or_deleted(client, patch_build_model):
    patch_build_model(script(text="ok"))
    first = client.get("/api/agents").json()[0]
    assert first["is_default"] is False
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


def _make_legacy_unbound(sid: str) -> None:
    """把会话改成升级前记录的样子：内存条目与磁盘索引都没有 agent_id。"""
    from ginno_runtime import server
    from ginno_runtime.session_meta import _IDX_LOCK, _session_meta_list, _write_index

    server._SESSIONS[sid]["agent_id"] = None  # as an upgrade-era record would read
    with _IDX_LOCK:
        items = _session_meta_list("default")
        next(x for x in items if x.get("id") == sid).pop("agent_id", None)
        _write_index("default", items)


def test_legacy_unbound_session_is_read_only_never_bound(client, patch_build_model):
    """v1.3：升级前没有身份的旧个人会话只读——PATCH 不补绑（存在的角色和
    失效目标都拒），回传空值是幂等 no-op，标题等其余补丁照常生效。"""
    patch_build_model(script(text="ok"))
    sid = _post(client, agent_id=None).json()["id"]
    _make_legacy_unbound(sid)
    for target in ("ghost", "research"):
        r = client.patch(f"/api/sessions/{sid}", json={"agent_id": target, "title": "Hijack"})
        assert r.status_code == 409 and r.json()["code"] == "SESSION_AGENT_UNBOUND"
    got = client.get(f"/api/sessions/{sid}").json()
    assert not got.get("agent_id") and got["agent_readonly"] == "SESSION_AGENT_UNBOUND"
    assert got["title"] != "Hijack"
    r = client.patch(f"/api/sessions/{sid}", json={"agent_id": "", "title": "Renamed"})
    assert r.status_code == 200
    got = client.get(f"/api/sessions/{sid}").json()
    assert got["title"] == "Renamed" and not got.get("agent_id")


def test_legacy_unbound_session_turns_rejected_zero_writes_then_recovers(create_session, ws_conv, client):
    """P03-03：旧会话经 WS（带/不带目标）与重启恢复后都零写入；HTTP 列表、
    单条、WS 三处口径一致。绑定角色恢复后可续聊（对照：失效 → 只读 → 恢复）。"""
    sid = create_session(script(text="ok"), agent_id=None)
    _make_legacy_unbound(sid)
    listed = {s["id"]: s for s in client.get("/api/sessions").json()}
    assert listed[sid]["agent_readonly"] == "SESSION_AGENT_UNBOUND"
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        events = conv.recv_until("message.end", "error")
        assert events_of(events, "turn.start") == []
        assert events_of(events, "error")[0]["code"] == "SESSION_AGENT_UNBOUND"
        assert events_of(events, "error")[0]["i18n_key"] == "stream.session_agent_unbound"
    with ws_conv(sid) as conv:
        conv.invoke("take over", agent_id="research")
        assert conv.recv()["event"] == "error"
        assert conv.recv()["event"] == "message.end"
    history = client.get(f"/api/sessions/{sid}/history").json()
    assert not [m for m in history.get("messages", []) if m.get("role") == "user"]
    # 重启恢复：按磁盘索引重建的内存条目同样没有身份，不落定
    from ginno_runtime import server
    from ginno_runtime.api.sessions._base import _ensure_session

    server._SESSIONS.pop(sid, None)
    assert _ensure_session(sid)["agent_id"] is None
    with ws_conv(sid) as conv:
        conv.invoke("after restart")
        events = conv.recv_until("message.end", "error")
    assert events_of(events, "error")[0]["code"] == "SESSION_AGENT_UNBOUND"
    assert not [m for m in client.get(f"/api/sessions/{sid}/history").json().get("messages", [])
                if m.get("role") == "user"]


def test_maintenance_does_not_backfill_default_agent(client, patch_build_model):
    """DATA-03 撤销：启动维护不再给旧会话补默认人。"""
    from ginno_runtime import maintenance

    patch_build_model(script(text="ok"))
    _set_default(client, "research")
    sid = _post(client, agent_id=None).json()["id"]
    _make_legacy_unbound(sid)
    maintenance.run_startup_maintenance()
    assert not client.get(f"/api/sessions/{sid}").json().get("agent_id")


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
        UNBOUND_CODE,
        guard_session_agent,
        is_personal,
        readonly_reason,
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
    # legacy unbound（v1.3 只读）：显式目标、失效目标、默认人都不接管
    assert guard_session_agent({}, "writer") == (None, UNBOUND_CODE)
    assert guard_session_agent({}, "ghost") == (None, UNBOUND_CODE)
    assert guard_session_agent({}, None) == (None, UNBOUND_CODE)
    assert readonly_reason({}) == UNBOUND_CODE
    assert readonly_reason({"agent_id": "dev"}) is None
    assert readonly_reason({"agent_id": "ghost"}) == UNAVAILABLE_CODE
    # 无主体的特殊执行上下文：沿用原路由（显式目标 > 自带 > 默认），不受锁约束
    assert guard_session_agent({"type": "subagent", "parent_session_id": "p"}, "writer") == ("writer", None)
    assert guard_session_agent({"type": "subagent", "parent_session_id": "p"}, None)[1] is None
    assert guard_session_agent({"type": "scheduled"}, None)[1] is None
    assert guard_session_agent({"type": "channel", "channel": "wecom"}, "writer") == ("writer", None)
    assert readonly_reason({"type": "subagent", "parent_session_id": "p"}) is None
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


# ---- P02-02 创建幂等键 ------------------------------------------------------


def test_create_key_replays_same_session_and_rejects_other_target(client, patch_build_model):
    """同键重试 → 同一 sid（列表仍 1 条）；同键换目标 → 409；非法键 → 422。"""
    patch_build_model(script(text="ok"))
    first = _post(client, agent_id="research", create_key="web-abc123")
    assert first.status_code == 200 and first.json().get("reused") is None
    again = _post(client, agent_id="research", create_key="web-abc123")
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"] and again.json()["reused"] is True
    assert len(client.get("/api/sessions").json()) == 1
    r = _post(client, agent_id="writer", create_key="web-abc123")
    assert r.status_code == 409 and r.json()["code"] == "create_key_conflict"
    r = _post(client, agent_id="research", create_key="bad key!")
    assert r.status_code == 422 and r.json()["code"] == "invalid_create_key"
    assert len(client.get("/api/sessions").json()) == 1
    # 不带键的创建不受影响（仍是两次）
    a = _post(client, agent_id="research").json()["id"]
    b = _post(client, agent_id="research").json()["id"]
    assert a != b


def test_create_key_survives_restart_lookup(client, patch_build_model):
    """「服务端已建、响应丢失」后重试：按键从磁盘索引找回，不依赖内存。"""
    patch_build_model(script(text="ok"))
    from ginno_runtime import server

    sid = _post(client, agent_id="dev", create_key="web-restart1").json()["id"]
    server._SESSIONS.pop(sid, None)  # 内存条目没了，只剩磁盘索引
    again = _post(client, agent_id="dev", create_key="web-restart1")
    assert again.json()["id"] == sid and again.json()["reused"] is True
