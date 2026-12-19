"""E2E: WorldState change announcements over the real WS flow (plan C1-C3).

Covers the chip display-level table inputs (what the backend emits; the
frontend decides visibility — date-only changes are silent in the UI but the
event still arrives, per spec), agent switch / prompt edit / permission
toggle / date rollover / mcp drift, plus D2 usage events.
"""

from __future__ import annotations

import pytest
from conftest import events_of
from langchain_core.messages import AIMessage

from ginno_runtime import agents as agents_reg
from ginno_runtime import jsonx as json
from ginno_runtime import paths
from ginno_runtime.world_state import UPDATE_MSG_PREFIX, world_state_path

pytestmark = pytest.mark.e2e


def _ai(text="ok", usage=None):
    kw = {"id": None}
    if usage:
        kw["usage_metadata"] = usage
    return AIMessage(content=text, **{k: v for k, v in kw.items() if v is not None})


def _history_context_blocks(client, sid):
    r = client.get(f"/api/sessions/{sid}/history").json()
    out = []
    for entry in r.get("messages", []):
        if entry.get("role") == "system":
            for b in entry.get("blocks", []):
                if b.get("kind") == "context":
                    out.append(b["text"])
    return out


def test_first_turn_no_announcement(create_session, ws_conv, client):
    from conftest import script

    sid = create_session([script(text="你好")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hi")
        events = conv.recv_until("message.end", "error")
    # baseline recorded silently — world already conveyed by the system layer
    assert events_of(events, "context.updated") == []
    assert _history_context_blocks(client, sid) == []
    assert world_state_path("default", sid).exists()


def test_agent_prompt_edit_announced(create_session, ws_conv, client):
    from conftest import script

    sid = create_session([script(text="你好"), script(text="好的")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hi")
        conv.recv_until("message.end", "error")

    dev = agents_reg.get_agent("dev")
    new_prompt = (dev.system_prompt or "") + "\nAlways be brief."
    agents_reg.update_agent("dev", {"system_prompt": new_prompt})

    with ws_conv(sid) as conv:
        conv.invoke("next")
        events = conv.recv_until("message.end", "error")

    ups = events_of(events, "context.updated")
    assert len(ups) == 1
    assert {c["section"] for c in ups[0]["changes"]} == {"agent"}
    assert "persona prompt" in ups[0]["changes"][0]["summary"]
    # the update message landed in history as a system context block (chip row);
    # the renderer strips the machine prefix ("never show it"), the summary stays
    blocks = _history_context_blocks(client, sid)
    assert any("persona prompt" in b and not b.startswith(UPDATE_MSG_PREFIX) for b in blocks)


def test_agent_switch_rejected_no_context_update(create_session, ws_conv, client):
    """P03-03：个人会话的身份锁定后，WS 携带冲突目标零写入、零执行，也不再
    有「Switched to」的上下文变更播报（身份根本没变）。"""
    from conftest import script

    sid = create_session([script(text="你好"), script(text="切换了")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hi")
        conv.recv_until("message.end", "error")
    with ws_conv(sid) as conv:
        conv.invoke("do research", agent_id="research")
        events = conv.recv_until("message.end", "error")
    assert events_of(events, "context.updated") == []
    assert events_of(events, "error")[0]["code"] == "SESSION_AGENT_LOCKED"
    assert client.get(f"/api/sessions/{sid}").json()["agent_id"] == "dev"


def test_permission_toggle_announced(create_session, ws_conv, client, isolated_home):
    from conftest import script

    sid = create_session([script(text="你好"), script(text="好")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hi")
        conv.recv_until("message.end", "error")

    sp = paths.settings_path()
    s = json.loads(sp.read_text())
    s["bypass_permissions"] = not s.get("bypass_permissions", True)
    sp.write_text(json.dumps(s))

    with ws_conv(sid) as conv:
        conv.invoke("again")
        events = conv.recv_until("message.end", "error")
    ups = events_of(events, "context.updated")
    assert len(ups) == 1
    assert ups[0]["changes"][0]["section"] == "permissions"


def test_date_rollover_announced_once(create_session, ws_conv, client):
    from conftest import script

    sid = create_session([script(text="你好"), script(text="新的一天")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hi")
        conv.recv_until("message.end", "error")

    # simulate a midnight rollover: rewind the stored baseline date
    p = world_state_path("default", sid)
    data = json.loads(p.read_text())
    data["snapshot"]["environment"]["date"] = "1999-12-31"
    data["snapshot"]["environment"]["weekday"] = "星期五"
    p.write_text(json.dumps(data))

    with ws_conv(sid) as conv:
        conv.invoke("next day")
        events = conv.recv_until("message.end", "error")
    ups = events_of(events, "context.updated")
    assert len(ups) == 1
    assert ups[0]["changes"][0]["section"] == "environment"  # UI renders this silent
    blocks = _history_context_blocks(client, sid)
    assert any("Date updated" in b for b in blocks)

    # third turn: nothing changed → no further announcements
    with ws_conv(sid) as conv:
        conv.invoke("and another")
        events = conv.recv_until("message.end", "error")
    assert events_of(events, "context.updated") == []


def test_background_changes_replay_and_update_real_model_context(client, patch_build_model, ws_conv, tmp_path):
    from ginno_runtime import context_folders
    from ginno_runtime.context_activity import FOLDER_RULES, GLOBAL_MEMORY
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    class RecordingModel(ScriptedChatModel):
        def _next(self, messages=None):
            requests.append(messages)
            return super()._next(messages)

    requests = []
    patch_build_model(RecordingModel(scripts=[script(text="before"), script(text="after")]))
    folder = tmp_path / "mounted"
    folder.mkdir()
    rules = folder / "AGENTS.md"
    rules.write_text("original rule fixture")
    paths.memory_index_path().write_text("original global memory fixture")
    mount = context_folders.add_folder(str(folder))
    created = client.post("/api/sessions", json={
        "agent_id": "dev", "project_slug": "default", "workspace": str(folder), "context_folders": [mount["id"]],
    })
    assert created.status_code == 200, created.json()
    sid = created.json()["id"]
    with ws_conv(sid) as conv:
        conv.invoke("before rules change")
        conv.recv_until("message.end", "error")

    rules.write_text("updated mounted rule fixture")
    paths.memory_index_path().write_text("updated long-term memory fixture")
    with ws_conv(sid) as conv:
        conv.invoke("after rules change")
        events = conv.recv_until("message.end", "error")
    update, = events_of(events, "context.updated")
    assert update["changes"] == []
    assert {row["kind"] for row in update["activity"]} == {"memory", "folder_rules"}
    assert next(row for row in update["activity"] if row["kind"] == "folder_rules")["file"] == "AGENTS.md"
    assert len(requests) == 2
    system = "\n".join(str(m.content) for m in requests[-1] if m.type == "system")
    assert "updated mounted rule fixture" in system and "updated long-term memory fixture" in system
    for message in requests[-1]:
        if message.type == "human":
            assert not any(summary in str(message.content) for summary in (*FOLDER_RULES[1], *GLOBAL_MEMORY))
    endpoint = f"/api/sessions/{sid}/history"
    assert client.get(endpoint).json()["context_activity"] == update["activity"]
    assert client.get(endpoint, params={"turns": 10}).json()["context_activity"] == update["activity"]
    assert _history_context_blocks(client, sid) == []
    assert "context_activity" not in client.get(endpoint, params={"index": "true"}).json()


def test_tool_count_changes_are_activity_only_in_the_ui(create_session, ws_conv, client):
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    requests = []

    class RecordingModel(ScriptedChatModel):
        def _next(self, messages=None):
            requests.append(messages)
            return super()._next(messages)

    sid = create_session(RecordingModel(scripts=[script(text="first"), script(text="second")]), agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hi")
        conv.recv_until("message.end", "error")

    p = world_state_path("default", sid)
    data = json.loads(p.read_text())
    current = data["snapshot"]["agent"]["tool_count"]
    data["snapshot"]["agent"]["tool_count"] = current + 3
    data["snapshot"]["mcp"] = {"count": 3, "hash": "stale"}
    p.write_text(json.dumps(data))

    with ws_conv(sid) as conv:
        conv.invoke("again")
        events = conv.recv_until("message.end", "error")
    update, = events_of(events, "context.updated")
    assert update["changes"] == []
    activity = update["activity"]
    assert [(row["kind"], row["previous_count"], row["count"]) for row in activity] == [
        ("role_tools", current + 3, current), ("mcp_tools", 3, 0),
    ]
    endpoint = f"/api/sessions/{sid}/history"
    assert client.get(endpoint).json()["context_activity"] == activity
    assert client.get(endpoint, params={"turns": 10}).json()["context_activity"] == activity
    assert _history_context_blocks(client, sid) == []
    with ws_conv(sid) as conv:
        conv.send({"type": "turn_state", "include_context_activity": True})
        assert conv.recv_until("turn.state")[-1]["activity"] == activity
    scaffold, = [m.content for m in requests[-1] if isinstance(m.content, str) and m.content.startswith(UPDATE_MSG_PREFIX)]
    assert f"Available tool count in your current role changed: {current + 3} → {current}." in scaffold
    assert "MCP tools updated: 3 → 0." in scaffold


def test_usage_events_accumulate(create_session, ws_conv):
    # langchain 1.x shape: `input_tokens` is already the WHOLE prompt
    # (cached portions included) and passes through extraction unchanged
    # (usage-stats-design.md §3.5). NOTE: scripted replies must stay ≥2 chars —
    # the degenerate-final-reply nudge (graph.py) re-invokes the model in-turn
    # for shorter replies, which would emit a second usage event per turn.
    usage1 = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110,
              "input_token_details": {"cache_read": 40, "cache_creation": 0}}
    usage2 = {"input_tokens": 150, "output_tokens": 12, "total_tokens": 162,
              "input_token_details": {"cache_read": 90, "cache_creation": 5}}
    sid = create_session([_ai("first answer", usage1), _ai("second answer", usage2)], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("t1")
        e1 = conv.recv_until("message.end", "error")
        conv.invoke("t2")
        e2 = conv.recv_until("message.end", "error")

    u1 = events_of(e1, "usage")
    assert len(u1) == 1 and u1[0]["turn"]["input_tokens"] == 100
    assert u1[0]["session"]["calls"] == 1
    assert u1[0]["session"]["cache_read_tokens"] == 40

    u2 = events_of(e2, "usage")
    assert len(u2) == 1 and u2[0]["turn"]["input_tokens"] == 150
    assert u2[0]["session"]["calls"] == 2
    assert u2[0]["session"]["input_tokens"] == 100 + 150
    assert u2[0]["session"]["cache_read_tokens"] == 130
    assert u2[0]["session"]["cache_creation_tokens"] == 5
    # Hit ratio uses whole-prompt input as denominator (never > 100%).
    assert u2[0]["cache_hit_ratio"] == round(130 / (100 + 150), 4)
