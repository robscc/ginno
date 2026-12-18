"""P05 独立技能 · 端到端（真实 LangGraph turn + WebSocket + 子任务派发）。

「回归测试覆盖真实加载与拒绝」：模型真的调用 use_skill，断言打在
(a) 工具返回（拒绝文案点名技能与原因）与 (b) **实际正文加载次数**
（monkeypatch ``skills.loader._parse_skill_file`` 计数 include_body=True）。
每个拒绝用例都带一个正向对照（同一计数器在允许时 ≥1），证明 0 不是空转。

用例对应 docs/agent-product-review 端到端测试用例 P05-02（禁用后全入口）、
P05-03（同名来源）、P14-05（子任务技能上限）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import event_names, events_of, script, script_tool_call

from ginno_runtime import paths, server_shared
from ginno_runtime import agents as agents_reg
from ginno_runtime.skills import loader as loader_mod

pytestmark = pytest.mark.e2e

WS = "/tmp/ginno-skill-e2e"


def _skill(root: Path, name: str, marker: str, *, tools: list[str] | None = None, sticky: bool = False) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    fm = [f"name: {name}", f"description: desc-{name}", "trigger: both"]
    if tools:
        fm.append("tools: [" + ", ".join(tools) + "]")
    if sticky:
        fm.append("sticky: true")
    (d / "SKILL.md").write_text("---\n" + "\n".join(fm) + f"\n---\n\n{marker}\n", encoding="utf-8")
    return d / "SKILL.md"


@pytest.fixture
def reads(monkeypatch):
    counts: dict[str, int] = {}
    real = loader_mod._parse_skill_file

    def counting(p: Path, builtin: bool = False, *, include_body: bool = True):
        if include_body:
            counts[str(p)] = counts.get(str(p), 0) + 1
        return real(p, builtin=builtin, include_body=include_body)

    monkeypatch.setattr(loader_mod, "_parse_skill_file", counting)
    return counts


@pytest.fixture
def world(isolated_home, reads):
    paths.global_skills_dir().mkdir(parents=True, exist_ok=True)
    agents_reg.list_agents()
    return {
        "k": _skill(paths.global_skills_dir(), "K", "GLOBAL-K-BODY"),
        "stk": _skill(paths.global_skills_dir(), "STK", "STK-BODY", tools=["write_file"], sticky=True),
    }


def _set(agent_id: str, policy: dict | None):
    agents_reg.update_agent(agent_id, {"skill_policy": policy} if policy is not None else {})


def _tool_ends(events):
    return [e.get("content") or "" for e in events_of(events, "tool.end")]


def _state(sid: str) -> dict:
    return server_shared._SESSIONS[sid]["graph"].get_state({"configurable": {"thread_id": sid}}).values


def test_model_calling_a_disabled_skill_loads_nothing_even_after_reconnect(create_session, ws_conv, world, reads):
    model = [
        script(tool_calls=[script_tool_call("use_skill", {"name": "K"})]),  # turn 1：允许
        script(text="done"),
        script(tool_calls=[script_tool_call("use_skill", {"name": "K"})]),  # turn 2：关闭后重连
        script(text="done"),
    ]
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("use K")
        first = conv.recv_until("message.end", "error")
    assert "GLOBAL-K-BODY" in _tool_ends(first)[0]
    before = reads[str(world["k"])]
    assert before >= 1  # 正向对照：允许时确实加载了正文

    _set("dev", {"mode": "none", "refs": [], "deny": []})
    # 重连（新 WS 连接）后同一会话续跑：每次正文加载 0 次
    with ws_conv(sid) as conv:
        conv.invoke("use K again")
        second = conv.recv_until("message.end", "error")
    assert "error" not in event_names(second)
    out = _tool_ends(second)[0]
    assert out.startswith("[error] skill 'K'")
    assert "已被该智能体关闭" in out or "turned off" in out
    assert reads[str(world["k"])] == before
    # 本轮快照写进了图状态：K 不在可见集合
    snap = _state(sid)["skill_policy"]
    assert "K" not in snap["visible"] and snap["hidden"]["K"] == "agent_none"


def test_slash_on_a_disabled_skill_answers_with_a_reasoned_notice(create_session, ws_conv, world, reads):
    _set("dev", {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "STK"}], "deny": []})
    sid = create_session([script(text="unused")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("/K please")
        events = conv.recv_until("message.end", "error")
    assert event_names(events) == ["notice", "message.end"]
    notice = events_of(events, "notice")[0]["message"]
    assert notice.startswith("[error] skill 'K'")
    assert "not enabled" in notice or "未对该智能体启用" in notice
    assert reads.get(str(world["k"]), 0) == 0


def test_sticky_activation_does_not_revive_after_the_agent_turns_it_off(create_session, ws_conv, world, reads):
    model = [
        script(tool_calls=[script_tool_call("use_skill", {"name": "STK"})]),
        script(text="done"),
        script(tool_calls=[script_tool_call("use_skill", {"name": "STK"})]),
        script(text="done"),
    ]
    sid = create_session(model, agent_id="dev")
    from ginno_runtime.graph import _skill_extra_allow

    with ws_conv(sid) as conv:
        conv.invoke("activate")
        first = conv.recv_until("message.end", "error")
    assert "STK-BODY" in _tool_ends(first)[0]
    state = _state(sid)
    assert "STK" in state["sticky_skills"]
    assert state["sticky_skill_refs"]["STK"].startswith("global\u001flocal\u001f")
    assert _skill_extra_allow(state) == ["write_file"]  # 激活后放宽生效（对照）
    before = reads[str(world["stk"])]

    _set("dev", {"mode": "inherit", "refs": [], "deny": ["STK"]})
    with ws_conv(sid) as conv:
        conv.invoke("again")
        second = conv.recv_until("message.end", "error")
    assert _tool_ends(second)[0].startswith("[error] skill 'STK'")
    assert reads[str(world["stk"])] == before
    state = _state(sid)
    assert "STK" in state["sticky_skills"]  # 追加式通道里的旧记录还在……
    assert _skill_extra_allow(state) == []  # ……但读取时重验：不复活、不放宽工具


def test_session_disable_of_a_sticky_skill_survives_reopen(client, create_session, ws_conv, world, reads):
    """持久禁用后重开也不复活：会话层关闭 STK（落盘 meta）→ 从 meta 重建会话
    （模拟重启后重开）→ 旧 sticky 记录（追加式通道里仍在）不再放宽工具，正文 0 次。"""
    model = [
        script(tool_calls=[script_tool_call("use_skill", {"name": "STK"})]),
        script(text="done"),
        script(text="done"),
        script(text="done"),
    ]
    sid = create_session(model, agent_id="dev")
    from ginno_runtime.graph import _skill_extra_allow
    from ginno_runtime.session_meta import _find_meta

    with ws_conv(sid) as conv:
        conv.invoke("activate")
        conv.recv_until("message.end", "error")
    state = _state(sid)
    assert "STK" in state["sticky_skills"] and _skill_extra_allow(state) == ["write_file"]  # 对照
    before = reads[str(world["stk"])]

    # 持久禁用（与权限面板同一条 HTTP 面），落盘；随后把会话从注册表移除并重建
    assert client.put(f"/api/sessions/{sid}/tool_policy", json={"mode": "custom", "skills_disabled": ["STK"]}).json()["ok"]
    assert "STK" in _find_meta(sid)[0]["tool_policy"]["skills_disabled"]
    server_shared._SESSIONS.pop(sid, None)
    from ginno_runtime.api.sessions._base import _ensure_session

    _ensure_session(sid)
    assert _state(sid)["sticky_skills"]  # 旧记录仍在 checkpoint 里（追加式通道）
    with ws_conv(sid) as conv:
        conv.invoke("after reopen")
        events = conv.recv_until("message.end", "error")
    assert "error" not in event_names(events)
    state = _state(sid)
    assert "STK" in state["sticky_skills"]
    assert _skill_extra_allow(state) == []  # 重开后不复活
    assert state["skill_policy"]["hidden"]["STK"] == "session_disabled"
    assert reads[str(world["stk"])] == before


def test_same_name_in_two_sources_resolves_to_the_bound_one(create_session, ws_conv, world, reads):
    slug = "repo-bind"
    paths.project_skills_dir(slug).mkdir(parents=True, exist_ok=True)
    proj_k = _skill(paths.project_skills_dir(slug), "K", "PROJECT-K-BODY")
    _set("dev", {"mode": "selected", "refs": [{"scope": "project", "source_id": slug, "name": "K"}], "deny": []})
    model = [
        script(tool_calls=[script_tool_call("use_skill", {"name": "K"})]),
        script(text="done"),
        script(tool_calls=[script_tool_call("use_skill", {"name": "K"})]),
        script(text="done"),
    ]
    sid = create_session(model, agent_id="dev", slug=slug)
    with ws_conv(sid) as conv:
        conv.invoke("go")
        first = conv.recv_until("message.end", "error")
    assert "PROJECT-K-BODY" in _tool_ends(first)[0] and reads.get(str(world["k"]), 0) == 0

    # 卸载项目目录：保留绑定、拒绝、公共同名加载 0 次
    proj_k.unlink()
    proj_k.parent.rmdir()
    with ws_conv(sid) as conv:
        conv.invoke("go again")
        second = conv.recv_until("message.end", "error")
    out = _tool_ends(second)[0]
    assert out.startswith("[error] skill 'K'") and "project/repo-bind" in out
    assert reads.get(str(world["k"]), 0) == 0
    assert agents_reg.get_agent("dev").skill_policy["refs"][0]["scope"] == "project"


def test_subagent_inherits_a_skill_ceiling_that_later_changes_cannot_widen(client, create_session, world, reads):
    parent = create_session([script(text="ok")], agent_id="dev")
    # 父会话禁用 K 后派发：子上限固化（不含 K），且继承父的会话禁用
    assert client.put(f"/api/sessions/{parent}/tool_policy", json={"mode": "custom", "skills_disabled": ["K"]}).json()["ok"]
    child = client.post("/api/sessions", json={
        "project_slug": "default", "workspace": WS, "agent_id": "dev", "type": "subagent", "parent_session_id": parent,
    }).json()
    assert child.get("ok", True), child
    sid = child["id"]
    cap = server_shared._SESSIONS[sid]["skill_cap"]
    assert cap is not None and "K" not in cap and "STK" in cap and "browser" not in cap  # 豁免内置不占上限

    from ginno_runtime.session_meta import _find_meta

    assert _find_meta(sid)[0]["skill_cap"] == cap
    # 构建该子会话的技能工具闭包（与 create_session 同一入口 build_all_tools；
    # use_skill 在调用时按 session_id 解析上限与会话策略）
    from ginno_runtime.graph import build_all_tools

    closure = {t.name: t for t in build_all_tools(
        [], project_slug="default", session_id=sid, agent_id="dev")}
    assert closure["use_skill"].invoke({"name": "STK"}).startswith('<skill name="STK">')
    assert closure["use_skill"].invoke({"name": "K"}).startswith("[error] skill 'K'")
    # 之后把子会话自己的会话禁用放开：上限仍在——技能不能绕过父限制
    assert client.put(f"/api/sessions/{sid}/tool_policy", json={"mode": "all"}).json()["ok"]
    out = closure["use_skill"].invoke({"name": "K"})
    assert out.startswith("[error] skill 'K'")
    assert "父任务" in out or "parent task" in out
    assert reads.get(str(world["k"]), 0) == 0
    assert closure["use_skill"].invoke({"name": "STK"}).startswith('<skill name="STK">')

    # 重启重建（_ensure_session 从 meta 恢复）：上限不丢
    from ginno_runtime.api.sessions._base import _ensure_session

    server_shared._SESSIONS.pop(sid, None)
    restored = _ensure_session(sid)
    assert restored["skill_cap"] == cap


def test_subagent_of_an_agent_with_optional_skills_off_gets_an_empty_ceiling(client, create_session, world):
    _set("dev", {"mode": "none", "refs": [], "deny": []})
    parent = create_session([script(text="ok")], agent_id="dev")
    child = client.post("/api/sessions", json={
        "project_slug": "default", "workspace": WS, "agent_id": "dev", "type": "subagent", "parent_session_id": parent,
    }).json()
    from ginno_runtime.session_meta import _find_meta

    cap = _find_meta(child["id"])[0].get("skill_cap")
    assert cap == []  # 空集合：不是 None（未设），更不是「全部」


def test_ordinary_session_has_no_ceiling(client, create_session, world):
    sid = create_session([script(text="ok")], agent_id="dev")
    assert "skill_cap" not in server_shared._SESSIONS[sid]
    assert "skill_cap" not in _state_meta(sid)


def _state_meta(sid: str) -> dict:
    from ginno_runtime.session_meta import _find_meta

    return _find_meta(sid)[0]
