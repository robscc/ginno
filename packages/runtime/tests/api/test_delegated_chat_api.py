import asyncio
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage

from ginno_runtime import graph, paths, server, server_shared
from ginno_runtime.commands.session_cmds import _clear_async_handler
from ginno_runtime.delegated_chat import runtime, turns
from ginno_runtime.session_meta import _session_meta_remove, _session_meta_upsert
from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call

from conftest import WSConversation

pytestmark = pytest.mark.api
BASE = "/api/delegated-chat"
OWNER = {"project_slug": "default", "session_id": "local-chat"}
BINDING = {"instance_id": "mock", "binding_ref": "demo:chat-01"}
INTENT = {**OWNER, **BINDING, "goal": "约周五评审", "scope": "只确认时间", "mode": "review"}


def _seed_owner(sid, **metadata):
    _session_meta_upsert("default", {"id": sid, "type": "main", "created": time.time(), "updated": time.time(), **metadata})


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost")


class _Model:
    def __init__(self):
        self.inputs = []

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        data = json.loads(messages[-1].content)
        self.inputs.append(data)
        if "trial" in data:
            return AIMessage(content="试说正文")
        if "incoming" not in data:
            return AIMessage(content="简明礼貌")
        if any(record["text"] == "周六方便吗？" for record in data["incoming"]):
            return AIMessage(content=json.dumps({"action": "ask_owner", "question": "可以改到周六吗？", "evidence": [
                record["event_id"] for record in data["incoming"]], "decision": {
                "plan": "按原计划约周五", "proposal": "对方希望改到周六", "recommendation": "可以接受",
                "options": [{"id": "sat", "label": "同意改到周六", "consequence": "代聊将确认周六"},
                            {"id": "fri", "label": "坚持周五", "consequence": "代聊将婉拒改期"}]}}))
        if data["opening"]:
            if data["selected_files"] and not data["local_reads"]:
                return AIMessage(content="", tool_calls=[{
                    "name": "read_file", "args": {"path": data["selected_files"][0]}, "id": "agenda",
                }])
            return AIMessage(content='{"action":"reply","text":"您好，想约周五评审。"}')
        return AIMessage(content=json.dumps({"action": "reply", "text": "确认 " + "/".join(
            record["text"] for record in data["incoming"]),
            "evidence": [record["event_id"] for record in data["incoming"]]}))


async def _observed(client, mandate, condition):
    async with asyncio.timeout(8):
        while True:
            response = await client.get(f"{BASE}/{mandate}", params=OWNER)
            snapshot = response.json()
            assert response.status_code == 200, snapshot
            if condition(snapshot):
                return snapshot
            await asyncio.sleep(.015)


def _configure_mock(isolated_home):
    mock_db = isolated_home / "mock.sqlite3"
    mock_shim = Path(__file__).resolve().parents[4] / "integrations/delegated-chat/mock_shim.py"
    (isolated_home / "delegated-chat-shims.json").write_text(json.dumps({"instances": [{
        "instance_id": "mock", "command": sys.executable, "args": [str(mock_shim), "--db", str(mock_db)],
    }]}))
    return mock_db


def _remote_texts(db):
    with sqlite3.connect(db) as connection:
        return [row[0] for row in connection.execute("SELECT text FROM mock_remote ORDER BY remote_id")]


async def _action(client, state, action, key, **data):
    return await client.post(f"{BASE}/{state['id']}/actions", json={
        **OWNER, "request_id": key, "action": action, "expected_revision": state["revision"], **data,
    })


class _Socket:
    def __init__(self):
        self.frames = []

    async def send_text(self, frame):
        self.frames.append(json.loads(frame))


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_config", [False, True])
async def test_server_lifespan_without_shim_creates_no_database(isolated_home, empty_config):
    if empty_config:
        (isolated_home / "delegated-chat-shims.json").write_text('{"instances": []}')
    async with server.app.router.lifespan_context(server.app), _client() as client:
        _seed_owner(OWNER["session_id"])
        assert (await client.get(f"{BASE}/bindings")).json() == {"bindings": []}
        assert (await client.get(BASE, params=OWNER)).json() == {"mandates": []}
        assert (await client.post(BASE, json={**INTENT, "request_id": "no-shim"})).status_code == 404
        assert not (isolated_home / "delegated-chat.sqlite3").exists()


@pytest.mark.asyncio
async def test_set_followup_reminder_is_owner_only_and_validated(isolated_home, monkeypatch):
    """`set_followup` only records the owner's reminder setting: it sends nothing and is idempotent."""
    mock_db = _configure_mock(isolated_home)
    monkeypatch.setattr(turns, "_configured_model", lambda *_: turns._Selection(_Model(), "controlled"))
    async with server.app.router.lifespan_context(server.app), _client() as client:
        _seed_owner(OWNER["session_id"])
        first = await client.post(BASE, json={**INTENT, "request_id": "followup"})
        assert first.status_code == 200, first.text
        mandate = first.json()["id"]
        assert "followup" not in first.json()
        dest = f"{BASE}/{mandate}/actions"
        for bad in (59, 2592001, "3600", 3600.0):
            response = await client.post(dest, json={**OWNER, "request_id": f"bad-{bad!r}", "action": "set_followup",
                                                      "remind_after": bad})
            assert response.status_code == 422, response.text
        foreign = await client.post(dest, json={**OWNER, "session_id": "missing-chat", "request_id": "followup-set",
                                                "action": "set_followup", "remind_after": 7200})
        assert foreign.status_code == 404
        armed, replay = await asyncio.gather(*(client.post(dest, json={
            **OWNER, "request_id": "followup-set", "action": "set_followup", "remind_after": 7200}) for _ in range(2)))
        assert armed.status_code == 200, armed.text
        assert armed.json()["followup"] == replay.json()["followup"] == {
            "remind_after": 7200, "reminded_at": None, "pending": False}
        # The opening draft is produced asynchronously (the voice-preference lookup yields the
        # loop), so "ready" may land a moment after the POST returns: poll for it.
        for _ in range(50):
            inbox = (await runtime.service().inbox(OWNER["project_slug"]))["items"]
            if inbox and inbox[0]["needs_action"]:
                break
            await asyncio.sleep(0.1)
        assert [item["id"] for item in inbox] == [mandate]
        assert inbox[0]["needs_action"] == ["confirm_opening"], inbox[0]  # armed but not reminded: not an inbox reason
        cleared = await client.post(dest, json={**OWNER, "request_id": "followup-clear", "action": "set_followup",
                                                "remind_after": None})
        assert cleared.status_code == 200 and "followup" not in cleared.json()
        assert _remote_texts(mock_db) == []  # nothing reached the contact


@pytest.mark.asyncio
async def test_stdio_mock_rest_and_recovery(isolated_home, monkeypatch):
    mock_db = _configure_mock(isolated_home)
    model = _Model()
    monkeypatch.setattr(turns, "_configured_model", lambda *_: turns._Selection(model, "controlled"))
    owner_socket, other_socket = _Socket(), _Socket()
    process = None
    async with server.app.router.lifespan_context(server.app), _client() as client:
        selection = (await client.get(f"{BASE}/bindings")).json()["bindings"]
        assert len(selection) == 1 and selection[0]["capabilities"]["replay"]
        service = runtime.service()
        process = service.shim._instances["mock"].connection.proc
        assert process.returncode is None
        _seed_owner(OWNER["session_id"])
        _seed_owner("other-chat")
        _seed_owner("channel-chat", type="channel", channel="wecom")
        _seed_owner("remote-chat", remote_peer="peer")
        _seed_owner("subagent-chat", parent_session_id=OWNER["session_id"])
        monkeypatch.setitem(server_shared._SESSION_WS, OWNER["session_id"], [owner_socket])
        monkeypatch.setitem(server_shared._SESSION_WS, "other-chat", [other_socket])
        for sid in ("unknown", "channel-chat", "remote-chat", "subagent-chat", "../local-chat"):
            assert (await client.post(BASE, json={**INTENT, "session_id": sid, "request_id": sid})).status_code == 404
        assert (await client.get(f"{BASE}/bindings", headers={"origin": "chrome-extension://sample"})).status_code == 403
        assert (await client.post(BASE, json={**INTENT, "request_id": "escape", "resources": [str(mock_db)]})).status_code == 400
        workspace = paths.session_files_dir(OWNER["project_slug"], OWNER["session_id"])
        workspace.mkdir(parents=True, exist_ok=True)
        file = workspace / "agenda.txt"
        file.write_text("周五 16:00", encoding="utf-8")
        create = {**INTENT, "request_id": "new", "resources": ["agenda.txt"]}
        first, replay = await asyncio.gather(*(client.post(BASE, json=create) for _ in range(2)))
        assert first.status_code == replay.status_code == 200, (first.text, replay.text)
        mandate = first.json()["id"]
        assert replay.json()["id"] == mandate and first.json()["resources"] == [str(file)]
        assert (await client.post(BASE, json={**create, "scope": "different"})).status_code == 409
        assert (await client.get(f"{BASE}/{mandate}", params={**OWNER, "session_id": "other-chat"})).status_code == 404
        assert (await client.get(f"{BASE}/{mandate}", params={**OWNER, "project_slug": "wrong"})).status_code == 404
        ready = await _observed(client, mandate, lambda snap: snap["phase"] == "ready")
        assert not ready["started"] and _remote_texts(mock_db) == []
        assert "周五 16:00" in json.dumps(model.inputs[-1]["local_reads"], ensure_ascii=False)
        draft = ready["draft"]
        dest = f"{BASE}/{mandate}/actions"
        assert (await client.post(dest, json={**OWNER, "session_id": "other-chat", "request_id": "wrong", "action": "start",
                                             "expected_revision": ready["revision"], "draft_id": draft["id"]})).status_code == 404
        assert (await client.post(dest, json={**OWNER, "request_id": "missing", "action": "start", "draft_id": draft["id"]})).status_code == 400
        assert (await _action(client, {**ready, "revision": ready["revision"] + 1}, "start", "stale", draft_id=draft["id"])).status_code == 409
        profile = {"name": "个人口吻", "traits": "简明", "samples": "收到。"}
        trial = {"profile": profile, "trial": "时间方便吗"}
        calls = len(model.inputs)
        for _ in range(2):
            assert (await _action(client, ready, "preview", "preview", **trial)).json() == {"text": "试说正文"}
        assert len(model.inputs) == calls + 1
        assert (await _action(client, ready, "preview", "preview", **{**trial, "trial": "另一句"})).status_code == 409
        assert (await _action(client, ready, "distill", "distill", samples="好的，谢谢。")).json() == {"text": "简明礼貌"}
        assert _remote_texts(mock_db) == []
        changed = (await _action(client, ready, "edit", "edit-opening", draft_id=draft["id"], text="用户确认的首句")).json()
        assert (await _action(client, ready, "start", "stale-edited", draft_id=draft["id"])).status_code == 409
        opening = changed["draft"]
        for _ in range(2):
            assert (await _action(client, changed, "start", "go", draft_id=opening["id"], text=opening["text"])).status_code == 200
        await _observed(client, mandate, lambda snap: snap["phase"] == "waiting")
        assert _remote_texts(mock_db) == [opening["text"]]
        for eid, text in [("one", "周五"), ("two", "16:00")]:
            await service.shim.request("mock", "mock.inbound", {"binding_ref": BINDING["binding_ref"], "event_id": eid, "text": text})
        pending = await _observed(client, mandate, lambda snap: snap["draft"] is not None and snap["draft"]["evidence"] == ["in:one", "in:two"])
        assert pending["phase"] == "review" and _remote_texts(mock_db) == [opening["text"]]
        updates = [frame for frame in owner_socket.frames if frame["event"] == "delegated_chat.updated"]
        assert updates and all(frame["frame_session"] == OWNER["session_id"] and frame["mandate_id"] == mandate for frame in updates)
        assert other_socket.frames == []
    assert process.returncode == 0 and runtime.service() is None
    with pytest.raises(ProcessLookupError):
        os.kill(process.pid, 0)

    async with server.app.router.lifespan_context(server.app), _client() as client:
        current = await _observed(client, mandate, lambda snap: snap["phase"] == "review")
        assert current["draft"]["id"] == pending["draft"]["id"]
        drafted = current["draft"]
        assert (await _action(client, current, "approve", "approve", draft_id=drafted["id"], text=drafted["text"])).status_code == 200
        settled = await _observed(client, mandate, lambda snap: snap["phase"] == "waiting")
        assert _remote_texts(mock_db) == [opening["text"], drafted["text"]]
        assert [event["draft_id"] for event in settled["events"] if event["kind"] == "outgoing"] == [opening["id"], drafted["id"]]
        assert drafted["id"] not in {event["draft_id"] for event in settled["events"] if event["kind"] == "draft_revoked"}
        assert (await _action(client, settled, "take_over", "take")).json()["phase"] == "taken"
        taken = (await client.get(f"{BASE}/{mandate}", params=OWNER)).json()
        assert (await _action(client, taken, "resume", "resume")).status_code == 200
        resumed = await _observed(client, mandate, lambda snap: snap["phase"] == "waiting")
        for save_as in ("default", "contact"):
            profile = {"name": save_as, "traits": "简洁", "samples": "好的"}
            saved = await _action(client, resumed, "set_profile", save_as, profile=profile, save_as=save_as)
            assert saved.status_code == 200
            resumed = saved.json()
        assert (await _action(client, resumed, "end", "end")).json()["phase"] == "finished"
        tools = graph.build_all_tools(project_slug=OWNER["project_slug"], session_id=OWNER["session_id"])
        prepare = next(tool for tool in tools if tool.name == "prepare_delegated_chat")
        intent = {"contact": "王宁", "goal": "联系王宁", "scope": "只问时间"}
        config = {"thread_id": OWNER["session_id"], "turn_id": "user-turn"}
        rejected = await prepare.ainvoke(intent, config={"configurable": config})
        assert "只能在本地普通会话" in rejected
        result = await prepare.ainvoke(intent, config={
            "configurable": {**config, "delegated_chat_owner_turn": True},
        })
        assert "已准备" in result
        mandates = (await client.get(BASE, params=OWNER)).json()["mandates"]
        assert len(mandates) == 2 and not mandates[-1]["started"]
        assert mandates[-1]["profile"]["name"] == "contact"
        assert _remote_texts(mock_db) == [opening["text"], drafted["text"]]
        retired = mandates[-1]["id"]
        assert (await client.post("/api/sessions/bulk", json={"ids": [OWNER["session_id"]], "action": "archive"})).json()["done"] == [OWNER["session_id"]]
        assert (await client.get(f"{BASE}/{retired}", params=OWNER)).status_code == 404
        assert (await client.post("/api/sessions/bulk", json={"ids": [OWNER["session_id"]], "action": "unarchive"})).status_code == 200
        assert (await client.get(BASE, params=OWNER)).json() == {"mandates": []}
        latest = (await client.post(BASE, json={**INTENT, "request_id": "after-archive"})).json()

        class Checkpoint:
            async def aget_state(self, config):
                return SimpleNamespace(values={"messages": [HumanMessage(content="旧消息", id="old")]}, next=[])

            async def aupdate_state(self, config, update, as_node):
                assert update["messages"] == [RemoveMessage(id="old")]

        await _clear_async_handler(session={**OWNER, "graph": Checkpoint()})
        assert (await client.get(f"{BASE}/{latest['id']}", params=OWNER)).status_code == 404
        assert (await client.get(BASE, params=OWNER)).json() == {"mandates": []}
        expired_at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        expired = await client.post(BASE, json={**INTENT, "request_id": "expired", "expires_at": expired_at})
        assert expired.status_code == 400
        latest = (await client.post(BASE, json={**INTENT, "request_id": "after-clear"})).json()
        assert (await client.delete(f"/api/sessions/{OWNER['session_id']}?force=true")).status_code == 200
        assert (await client.get(f"{BASE}/{latest['id']}", params=OWNER)).status_code == 404
        assert _remote_texts(mock_db) == [opening["text"], drafted["text"]]

        _seed_owner(OWNER["session_id"])
        orphan = (await client.post(BASE, json={**INTENT, "request_id": "orphan"})).json()
        _session_meta_remove(OWNER["project_slug"], OWNER["session_id"])

    async with server.app.router.lifespan_context(server.app), _client() as client:
        _seed_owner(OWNER["session_id"])
        assert (await client.get(f"{BASE}/{orphan['id']}", params=OWNER)).status_code == 404
        state = runtime.service().store.get(orphan["id"])
        assert state["terminal"] == "finished" and state["owner_retired"] == "unavailable"
        assert (await client.post(BASE, json={**INTENT, "request_id": "replacement"})).status_code == 200
        assert _remote_texts(mock_db) == [opening["text"], drafted["text"]]


async def test_owner_send_interject_and_decide_relay_exact_input_through_rest(isolated_home, monkeypatch):
    mock_db = _configure_mock(isolated_home)
    model = _Model()
    monkeypatch.setattr(turns, "_configured_model", lambda *_: turns._Selection(model, "controlled"))
    async with server.app.router.lifespan_context(server.app), _client() as client:
        _seed_owner(OWNER["session_id"])
        mandate = (await client.post(BASE, json={**INTENT, "request_id": "owner-send"})).json()["id"]
        ready = await _observed(client, mandate, lambda snap: snap["phase"] == "ready")
        assert ready["pending_decision"] is None and ready["can_owner_send"] is False
        refused = await _action(client, ready, "owner_send", "early", text="提前插话")
        assert refused.status_code == 409, refused.text
        assert set(refused.json()) == {"code", "message"} and refused.json()["code"] == "NOT_TAKEN_OVER", refused.text
        assert (await _action(client, ready, "owner_send", "blank", text="  ")).status_code == 400
        assert (await _action(client, ready, "owner_interject", "long", text="长" * 4001)).status_code == 400
        assert (await _action(client, ready, "owner_decide", "none", decision_id="delegate:1")).status_code == 400
        assert (await _action(client, ready, "owner_decide", "both", decision_id="delegate:1", option_id="sat", text="其他")).status_code == 400
        assert (await _action(client, ready, "owner_decide", "no-id", option_id="sat")).status_code == 400
        opening = ready["draft"]
        assert (await _action(client, ready, "start", "go", draft_id=opening["id"], text=opening["text"])).status_code == 200
        waiting = await _observed(client, mandate, lambda snap: snap["phase"] == "waiting")
        await _action(client, waiting, "take_over", "take")
        # The opening message's echo may still be ingesting right after take-over; the channel
        # reports busy (can_owner_send=false, owner_send -> SEND_IN_PROGRESS) until it settles.
        taken = await _observed(client, mandate, lambda snap: snap["can_owner_send"] is True and snap["phase"] == "taken")
        assert taken["pending_decision"] is None
        sent = await _action(client, taken, "owner_send", "as-owner", text="我来回复：周五可以")
        assert sent.status_code == 200, sent.text
        snapshot = sent.json()
        assert snapshot["phase"] == "taken" and snapshot["pending_decision"] is None and snapshot["pending_delivery"] is None
        # The mock shim echoes the delivery right after the receipt; ingestion briefly reports the channel busy.
        settled = await _observed(client, mandate, lambda snap: snap["can_owner_send"] is True and snap["phase"] == "taken")
        assert any(event["kind"] == "outgoing" and event.get("author") == "owner" for event in settled["events"])
        outgoing = [event for event in snapshot["events"] if event["kind"] == "outgoing"][-1]
        assert outgoing["author"] == "owner" and outgoing["status"] == "accepted"
        assert _remote_texts(mock_db) == [opening["text"], "我来回复：周五可以"]
        replay = await _action(client, taken, "owner_send", "as-owner", text="我来回复：周五可以")
        assert replay.status_code == 200 and len(_remote_texts(mock_db)) == 2
        assert (await _action(client, taken, "owner_send", "as-owner", text="改口")).status_code == 409
        interject = await _action(client, replay.json(), "owner_interject", "interject", text="这句我自己回")
        assert interject.status_code == 200, interject.text
        resumed = await _observed(client, mandate, lambda snap: snap["phase"] == "waiting")
        assert resumed["can_owner_send"] is False and len(model.inputs) == 1
        assert _remote_texts(mock_db) == [opening["text"], "我来回复：周五可以", "这句我自己回"]
        assert [event["kind"] for event in resumed["events"] if event.get("author") == "owner"] == [
            "outgoing", "outgoing", "owner_resume"]
        assert (await _action(client, resumed, "owner_decide", "stale", decision_id="delegate:1", text="x")).status_code == 409

        await runtime.service().shim.request("mock", "mock.inbound", {
            "binding_ref": BINDING["binding_ref"], "event_id": "saturday", "text": "周六方便吗？"})
        decision = await _observed(client, mandate, lambda snap: snap["pending_decision"] is not None)
        assert decision["phase"] == "decision"
        pending = decision["pending_decision"]
        assert pending == {"id": "delegate:" + str([e for e in decision["events"] if e["kind"] == "decision"][-1]["seq"]),
                           "source": "delegate", "question": "可以改到周六吗？", "refs": [],
                           "plan": "按原计划约周五", "proposal": "对方希望改到周六", "recommendation": "可以接受",
                           "options": [{"id": "sat", "label": "同意改到周六", "consequence": "代聊将确认周六"},
                                       {"id": "fri", "label": "坚持周五", "consequence": "代聊将婉拒改期"}],
                           "quotes": [{"event_id": "in:saturday", "text": "周六方便吗？"}]}
        assert (await _action(client, decision, "owner_decide", "bad-option", decision_id=pending["id"], option_id="nope")).status_code == 400
        assert (await _action(client, decision, "owner_decide", "bad-id", decision_id="delegate:0", option_id="sat")).status_code == 409
        decided = await _action(client, decision, "owner_decide", "decide", decision_id=pending["id"], option_id="sat")
        assert decided.status_code == 200, decided.text
        assert decided.json()["pending_decision"] is None and decided.json()["question"] is None
        record = [event for event in decided.json()["events"] if event["kind"] == "owner_decision"][-1]
        assert (record["surface"], record["option_id"], record["author"], record["text"]) == ("panel", "sat", "owner", "同意改到周六")
        assert (await _action(client, decision, "owner_decide", "decide", decision_id=pending["id"], option_id="sat")).status_code == 200
        again = await _action(client, decided.json(), "owner_decide", "decide-again", decision_id=pending["id"], option_id="fri")
        assert again.status_code == 409 and again.json() == {"detail": "question has changed"}
        assert len([e for e in (await client.get(f"{BASE}/{mandate}", params=OWNER)).json()["events"] if e["kind"] == "owner_decision"]) == 1


def test_local_websocket_intent_prepares_without_sending(isolated_home, monkeypatch, patch_build_model):
    mock_db = _configure_mock(isolated_home)
    model = _Model()
    monkeypatch.setattr(turns, "_configured_model", lambda *_: turns._Selection(model, "controlled"))
    patch_build_model(ScriptedChatModel(scripts=[
        script(tool_calls=[script_tool_call("prepare_delegated_chat", {
            "contact": "王宁", "goal": "约评审", "scope": "只问时间",
        })]),
        script(text="请在委托卡确认首句。"),
    ]))
    with TestClient(server.app) as client:
        response = client.post("/api/sessions", json={"project_slug": "default", "workspace": str(isolated_home)})
        assert response.status_code == 200, response.text
        sid = response.json()["id"]
        with WSConversation(client, sid) as conv:
            conv.invoke("帮我联系王宁约评审，只问时间。")
            events = conv.recv_until("message.end", "error", "permission.request")
            if events[-1]["event"] == "permission.request":
                conv.respond_permission("allow")
                events.extend(conv.recv_until("message.end", "error"))
        assert events[-1]["event"] == "message.end", events
        mandates = client.get(BASE, params={"project_slug": "default", "session_id": sid}).json()["mandates"]
        assert len(mandates) == 1 and mandates[0]["goal"] == "约评审"
        assert not mandates[0]["started"] and _remote_texts(mock_db) == []


@pytest.mark.parametrize(("initial_origin", "resume_origin", "can_prepare"), [
    ("tauri://localhost", "tauri://localhost", True),
    ("https://external.example", "tauri://localhost", False),
    ("tauri://localhost", "https://external.example", False),
])
def test_delegation_after_answer_respects_both_turn_origins(
    isolated_home, monkeypatch, patch_build_model, initial_origin, resume_origin, can_prepare,
):
    mock_db = _configure_mock(isolated_home)
    monkeypatch.setenv("GINNO_ALLOWED_ORIGINS", "https://external.example")
    monkeypatch.setattr(turns, "_configured_model", lambda *_: turns._Selection(_Model(), "controlled"))
    patch_build_model(ScriptedChatModel(scripts=[
        script(tool_calls=[script_tool_call("ask_user", {
            "question": "确认委托范围？", "options": ["只问时间", "暂不委托"],
        })]),
        script(tool_calls=[script_tool_call("prepare_delegated_chat", {
            "contact": "王宁", "goal": "约评审", "scope": "只问时间",
        })]),
        script(text="已处理。"),
    ]))

    def receive_until(ws, expected):
        while True:
            event = ws.receive_json()
            if event["event"] == "permission.request":
                ws.send_json({"type": "permission_response", "decision": "allow"})
            elif event["event"] in {expected, "message.end", "error"}:
                assert event["event"] == expected, event
                return

    with TestClient(server.app) as client:
        response = client.post("/api/sessions", json={"project_slug": "default", "workspace": str(isolated_home)})
        sid = response.json()["id"]
        url = f"/api/ws/sessions/{sid}"
        with client.websocket_connect(url, headers={"Origin": initial_origin}) as ws:
            ws.send_json({"type": "invoke", "message": "帮我联系王宁约评审。"})
            receive_until(ws, "user.question")
        with client.websocket_connect(url, headers={"Origin": resume_origin}) as ws:
            receive_until(ws, "user.question")
            ws.send_json({"type": "user_answer", "answer": "只问时间", "option_index": 0})
            receive_until(ws, "message.end")
        mandates = client.get(BASE, params={"project_slug": "default", "session_id": sid}).json()["mandates"]
        if can_prepare:
            [mandate] = mandates
            assert mandate["goal"] == "约评审" and mandate["scope"] == "只问时间"
            assert not mandate["started"]
        else:
            assert mandates == []
        assert _remote_texts(mock_db) == []


@pytest.mark.asyncio
async def test_confirmed_rebind_is_atomic_and_keeps_the_previous_sessions_history(isolated_home, monkeypatch):
    from ginno_runtime.delegated_chat import DelegatedChatError

    mock_db = _configure_mock(isolated_home)
    monkeypatch.setattr(turns, "_configured_model", lambda *_: turns._Selection(_Model(), "controlled"))
    target = {**OWNER, "session_id": "new-owner"}
    async with server.app.router.lifespan_context(server.app), _client() as client:
        _seed_owner(OWNER["session_id"])
        _seed_owner(target["session_id"])
        created = await client.post(BASE, json={**INTENT, "request_id": "old"})
        old = await _observed(client, created.json()["id"], lambda row: row["phase"] == "ready")
        attempt = {**INTENT, **target, "goal": "改约下周", "request_id": "new"}
        blocked = await client.post(BASE, json=attempt)
        assert blocked.status_code == 409
        info = blocked.json()
        assert set(info) == {"code", "message", "same_session", "replace_token"}
        assert info["code"] == "BINDING_IN_USE" and info["same_session"] is False
        stale = {**attempt, "replace_token": info["replace_token"]}
        assert (await _action(client, old, "take_over", "take")).status_code == 200
        changed = await client.post(BASE, json=stale)
        assert changed.status_code == 409 and changed.json()["replace_token"] != info["replace_token"]
        confirmed = {**attempt, "replace_token": changed.json()["replace_token"]}

        def fail_insert(_):
            raise DelegatedChatError("test insert failure")

        with monkeypatch.context() as failing:
            failing.setattr(runtime.service().store, "insert", fail_insert)
            assert (await client.post(BASE, json=confirmed)).status_code == 400
        unchanged = (await client.get(f"{BASE}/{old['id']}", params=OWNER)).json()
        assert unchanged["phase"] == "taken" and not any(event["kind"] == "result" for event in unchanged["events"])
        assert (await client.get(BASE, params=target)).json() == {"mandates": []}
        response, repeat = await asyncio.gather(client.post(BASE, json=confirmed), client.post(BASE, json=confirmed))
        assert response.status_code == repeat.status_code == 200
        created = response.json()
        assert created["id"] == repeat.json()["id"] and created["id"] != old["id"]
        assert created["goal"] == "改约下周" and not created["started"]
        [saved] = (await client.get(BASE, params=target)).json()["mandates"]
        assert saved["id"] == created["id"]
        assert (await client.get(f"{BASE}/{old['id']}", params=target)).status_code == 404
        ended = (await client.get(f"{BASE}/{old['id']}", params=OWNER)).json()
        assert ended["phase"] == "finished" and ended["goal"] == old["goal"]
        assert _remote_texts(mock_db) == []


def test_chat_rebind_requires_the_current_local_confirmation_card(isolated_home, monkeypatch, patch_build_model):
    mock_db = _configure_mock(isolated_home)
    monkeypatch.setattr(turns, "_configured_model", lambda *_: turns._Selection(_Model(), "controlled"))
    model = patch_build_model(ScriptedChatModel())
    with TestClient(server.app) as client:
        _seed_owner(OWNER["session_id"])
        old = client.post(BASE, json={**INTENT, "request_id": "old"}).json()
        response = client.post("/api/sessions", json={"project_slug": "default", "workspace": str(isolated_home)})
        response.raise_for_status()
        target = {"project_slug": "default", "session_id": response.json()["id"]}
        conflict = client.post(BASE, json={**INTENT, **target, "request_id": "try"}).json()
        model.scripts = [
            script(tool_calls=[script_tool_call("prepare_delegated_chat", {
                "contact": "王宁", "goal": "约下周评审", "scope": "只问时间", "replace_token": conflict["replace_token"],
            })]),
            script(text="请审核新首句。"),
        ]
        with WSConversation(client, target["session_id"]) as conv:
            conv.invoke("结束旧委托，在这个会话里重新委托。")
            events = conv.recv_until("user.question", "permission.request", "message.end", "error")
            if events[-1]["event"] == "permission.request":
                conv.respond_permission("allow")
                events = conv.recv_until("user.question", "message.end", "error")
            question = events[-1]
            assert question["event"] == "user.question", question
            assert client.get(f"{BASE}/{old['id']}", params=OWNER).json()["phase"] != "finished"
            assert client.get(BASE, params=target).json() == {"mandates": []}
            conv.send({"type": "user_answer", "question_id": "stale", "option_index": 1})
            conv.send({"type": "user_answer", "question_id": question["id"], "option_index": 0})
            assert conv.recv_until("message.end", "error")[-1]["event"] == "message.end"
        [new] = client.get(BASE, params=target).json()["mandates"]
        assert new["goal"] == "约下周评审" and not new["started"]
        assert client.get(f"{BASE}/{old['id']}", params=OWNER).json()["phase"] == "finished"
        assert _remote_texts(mock_db) == []


@pytest.mark.asyncio
async def test_contact_discovery_requires_an_eligible_owner_and_binds_a_candidate(isolated_home):
    adapter = Path(__file__).resolve().parents[1] / "e2e/_delegated_chat_shim.py"
    mock_db = isolated_home / "contacts.sqlite3"
    (isolated_home / "delegated-chat-shims.json").write_text(json.dumps({"instances": [{
        "instance_id": "mock", "command": sys.executable, "args": [str(adapter), str(mock_db), "contacts"],
    }]}))
    async with server.app.router.lifespan_context(server.app), _client() as client:
        _seed_owner(OWNER["session_id"])
        _seed_owner("remote", type="channel", channel="wecom")
        assert (await client.get(f"{BASE}/bindings")).json() == {"bindings": [], "contact_discovery": True}
        query, pick = f"{BASE}/contacts/search", f"{BASE}/contacts/bind"
        assert (await client.post(query, json={**OWNER, "session_id": "remote"})).status_code == 404
        assert (await client.post(query, json=OWNER, headers={"origin": "https://example.net"})).status_code == 403
        reauth = mock_db.with_suffix(".reauth")
        reauth.touch()
        unauthorized = await client.post(query, json=OWNER)
        assert unauthorized.status_code == 401
        assert unauthorized.json() == {
            "code": "CONTACT_AUTH_REQUIRED", "message": "Delegated chat account requires reauthorization", "instance_id": "mock",
        }
        assert (await client.post(pick, json={**OWNER, "instance_id": "mock", "contact_ref": "1002"})).status_code == 401
        authorize = f"{BASE}/contacts/authorize"
        assert (await client.post(authorize, json={**OWNER, "session_id": "remote", "instance_id": "mock"})).status_code == 404
        assert (await client.post(authorize, json={**OWNER, "instance_id": "other"})).status_code == 503
        assert reauth.exists()
        response = await client.post(authorize, json={**OWNER, "instance_id": "mock"})
        assert response.status_code == 200 and response.json() == {"authorized": True}
        assert not reauth.exists()
        mock_db.with_suffix(".cached-recent").touch()
        recent = await client.post(query, json=OWNER)
        assert recent.status_code == 200 and recent.json()["contacts"][0]["cached"] is True
        response = await client.post(query, json={**OWNER, "query": " 1002 "})
        assert response.status_code == 200
        assert response.json()["contacts"] == [{
            "instance_id": "mock", "contact_ref": "1002", "peer_label": "王宁", "account_label": "演示账号", "detail": "1002",
        }]
        assert (await client.post(pick, json={**OWNER, "instance_id": "mock", "contact_ref": "forged"})).status_code == 409
        candidate = {**OWNER, "instance_id": "mock", "contact_ref": "1002"}
        failure = mock_db.with_suffix(".contact-bind-error")
        for code, status in (("DWS_TIMEOUT", 504), ("CONTACT_UNVERIFIED", 422), ("DWS_FAILED", 503), ("DWS_NETWORK_UNAVAILABLE", 503)):
            failure.write_text(code)
            error = await client.post(pick, json=candidate)
            assert error.status_code == status
            if code == "DWS_NETWORK_UNAVAILABLE":
                assert error.json()["code"] == "CONTACT_NETWORK_UNAVAILABLE"
        assert (await client.get(f"{BASE}/bindings")).json()["bindings"] == []
        failure.unlink()
        selected = await client.post(pick, json=candidate)
        assert selected.status_code == 200
        assert selected.json()["binding_ref"] == BINDING["binding_ref"]
        assert selected.json()["capabilities"]["requires_confirmation"] is True
        assert (await client.get(f"{BASE}/bindings")).json()["bindings"] == [selected.json()]
        assert (await client.post(BASE, json={**INTENT, "request_id": "must-review", "mode": "auto"})).status_code == 400
        assert _remote_texts(mock_db) == []


@pytest.mark.asyncio
async def test_main_session_can_read_public_sources_without_opening_another_sessions_delegation(isolated_home, monkeypatch):
    from ginno_runtime.delegated_chat.owner_tool import build_owner_tools
    from ginno_runtime.delegated_chat.references import feedback_context, public_source, referenced_context

    _configure_mock(isolated_home)
    model = _Model()
    monkeypatch.setattr(turns, "_configured_model", lambda *_: turns._Selection(model, "controlled"))
    other = {**OWNER, "session_id": "another-session"}
    async with server.app.router.lifespan_context(server.app), _client() as client:
        _seed_owner(OWNER["session_id"])
        _seed_owner(other["session_id"])
        created = await client.post(BASE, json={**INTENT, "request_id": "read-delegation"})
        assert created.status_code == 200
        mandate = created.json()["id"]
        await _observed(client, mandate, lambda row: row["phase"] == "ready")
        store = runtime.service().store
        store.event(mandate, "incoming", "周五 14:30 可以。", external_id="peer-1")
        store.event(mandate, "private", "内部备注只用于代聊")
        snapshot = (await client.get(f"{BASE}/{mandate}", params=OWNER)).json()
        peer = next(row for row in snapshot["events"] if row["kind"] == "incoming")
        private = next(row for row in snapshot["events"] if row["kind"] == "private")
        source = public_source(snapshot, peer["seq"])
        assert source["text"] == "周五 14:30 可以。"
        assert public_source(snapshot, private["seq"]) is None
        token = f"[delegated-source]({source['source']})"
        ctx = await referenced_context(token + "\n" + token, **OWNER)
        assert ctx.count("周五 14:30 可以。") == 1 and "内部备注" not in ctx
        impersonated = source["source"].replace(OWNER["session_id"], other["session_id"])
        assert "周五 14:30 可以。" not in await referenced_context(f"[delegated-source]({impersonated})", **other)
        assert await referenced_context(token, **other) == ""
        read = next(tool for tool in build_owner_tools(**OWNER) if tool.name == "read_delegated_chat")
        config = {"configurable": {"thread_id": OWNER["session_id"], "turn_id": "reader", "delegated_chat_owner_turn": True}}
        data = json.loads(await read.ainvoke({"contact": "王宁"}, config=config))
        [row] = data["mandates"]
        assert row["mandate_id"] == mandate and row["sources"] == [source]
        assert "内部备注" not in json.dumps(data, ensure_ascii=False)
        read_other = next(tool for tool in build_owner_tools(**other) if tool.name == "read_delegated_chat")
        wrong = {"configurable": {**config["configurable"], "thread_id": other["session_id"]}}
        assert source["text"] not in await read_other.ainvoke({"mandate_id": mandate}, config=wrong)
        assert source["text"] not in await read.ainvoke({"mandate_id": mandate}, config={})
        assert not feedback_context(**OWNER)
        ended = (await _action(client, snapshot, "end", "finish-without-assessment")).json()
        assert ended["phase"] == "finished" and ended["feedback"] is None
        context = feedback_context(**OWNER)
        assert ended["summary"] in context and '"refs": ["result"]' in context
        assert "内部备注" not in context and not feedback_context(**other)


@pytest.mark.asyncio
async def test_inbox_lists_mandates_across_sessions_with_server_side_buckets(isolated_home, monkeypatch):
    from ginno_runtime import session_meta

    _configure_mock(isolated_home)
    model = _Model()
    monkeypatch.setattr(turns, "_configured_model", lambda *_: turns._Selection(model, "controlled"))
    other = {**OWNER, "session_id": "another-session"}
    async with server.app.router.lifespan_context(server.app), _client() as client:
        _seed_owner(OWNER["session_id"])
        _seed_owner(other["session_id"])
        created = await client.post(BASE, json={**INTENT, "request_id": "inbox"})
        assert created.status_code == 200
        mandate = created.json()["id"]
        ready = await _observed(client, mandate, lambda row: row["phase"] == "ready")
        snapshot = (await client.get(f"{BASE}/{mandate}", params=OWNER)).json()
        # (B) every event written by the coordinator carries its write time; (C) progress is derived.
        assert all(isinstance(event["at"], str) and event["at"].endswith("+00:00") for event in snapshot["events"])
        assert snapshot["progress"] == {"steps": [{"key": "open", "state": "todo"}, {"key": "finish", "state": "todo"}],
                                        "latest_reply": None}
        assert snapshot["created_at"] == ready["created_at"]  # real clock: stored once at creation
        stamps = [datetime.fromisoformat(value) for value in (snapshot["created_at"], snapshot["events"][0]["at"])]
        assert stamps[1] - stamps[0] < timedelta(seconds=5)
        # A row without a timestamp (older coordinator / direct store write) is returned as null.
        runtime.service().store.event(mandate, "private", "旧记录没有时间")
        legacy = (await client.get(f"{BASE}/{mandate}", params=OWNER)).json()["events"][-1]
        assert legacy == {"seq": snapshot["events"][-1]["seq"] + 1, "kind": "private", "text": "旧记录没有时间", "at": None}

        for bad in ({"project_slug": "no-such-project"}, {"project_slug": ".."},
                    {"project_slug": "default", "session_id": "missing-session"}):
            assert (await client.get(f"{BASE}/inbox", params=bad)).status_code == 404, bad
        assert (await client.get(f"{BASE}/inbox", params={"project_slug": "default", "bucket": "nope"})).status_code == 422
        response = await client.get(f"{BASE}/inbox", params={"project_slug": "default"})
        assert response.status_code == 200
        [item] = response.json()["items"]
        assert response.json()["hidden"] == 0
        assert item == {"id": mandate, "session_id": OWNER["session_id"], "instance_id": "mock",
                        "account_label": created.json()["account_label"], "peer_label": created.json()["peer_label"],
                        "goal": INTENT["goal"], "phase": "ready", "bucket": "action", "needs_action": ["confirm_opening"],
                        "has_pending_decision": False, "pending_delivery": None, "last_message": None, "summary": None,
                        "created_at": ready["created_at"], "degraded": False}
        assert (await client.get(f"{BASE}/inbox", params={"project_slug": "default", "session_id": "another-session"})).status_code == 200
        for bucket, ids in (("action", [mandate]), ("active", []), ("done", [])):
            assert [row["id"] for row in (await client.get(f"{BASE}/inbox", params={
                "project_slug": "default", "bucket": bucket})).json()["items"]] == ids
        # (A) one unreadable owner session degrades to a hidden count, not an error.
        _session_meta_remove("default", OWNER["session_id"])
        session_meta._IDX_CACHE.clear()
        degraded = await client.get(f"{BASE}/inbox", params={"project_slug": "default"})
        assert degraded.status_code == 200 and degraded.json() == {"items": [], "hidden": 1}
        (paths.session_index_path("default")).write_text("{not json", encoding="utf-8")
        session_meta._IDX_CACHE.clear()
        corrupt = await client.get(f"{BASE}/inbox", params={"project_slug": "default"})
        assert corrupt.status_code == 200 and corrupt.json() == {"items": [], "hidden": 1}


@pytest.mark.asyncio
async def test_contact_targets_are_validated_over_rest_and_single_contact_wire_format_is_unchanged(
    isolated_home, monkeypatch,
):
    mock_db = _configure_mock(isolated_home)
    monkeypatch.setattr(turns, "_configured_model", lambda *_: turns._Selection(_Model(), "controlled"))
    async with server.app.router.lifespan_context(server.app), _client() as client:
        _seed_owner(OWNER["session_id"])
        same = {**INTENT, "request_id": "same", "contacts": [{"binding_ref": BINDING["binding_ref"]}]}
        rejected = await client.post(BASE, json=same)
        assert rejected.status_code == 400 and "distinct" in rejected.text
        assert (await client.post(BASE, json={**INTENT, "request_id": "shape", "contacts": [{}]})).status_code == 422
        created = await client.post(BASE, json={**INTENT, "request_id": "single", "contacts": None})
        assert created.status_code == 200, created.text
        assert "contacts" not in created.json()
        fetched = await client.get(f"{BASE}/{created.json()['id']}", params=OWNER)
        assert fetched.status_code == 200 and "contacts" not in fetched.json()
        assert _remote_texts(mock_db) == []
