"""Lightweight global activity hints (dormant session wake-up / reconciliation)."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import WebSocketDisconnect

from ginno_runtime import server_shared
from ginno_runtime.api import activity

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def send_json(self, data: dict) -> None:
        self.sent.append(json.dumps(data))

    def frames(self) -> list[dict]:
        return [json.loads(item) for item in self.sent]


@pytest.fixture(autouse=True)
def isolated_sockets(monkeypatch):
    activity_ws = set()
    session_ws: dict = {}
    monkeypatch.setattr(server_shared, "_ACTIVITY_WS", activity_ws)
    monkeypatch.setattr(server_shared, "_SESSION_WS", session_ws)
    return activity_ws, session_ws


async def test_push_activity_hint_is_lightweight(isolated_sockets):
    activity_ws, _ = isolated_sockets
    ws = FakeSocket()
    activity_ws.add(ws)
    await server_shared.push_activity_hint(
        "sess-1", "subagent.status",
        {"status": "done", "body": "x" * 10000, "result_summary": "secret"},
        "turn-7",
    )
    [frame] = ws.frames()
    assert frame["event"] == "session.activity.hint"
    assert frame["frame_session"] == "sess-1"
    assert frame["activity_event"] == "subagent.status"
    assert frame["status"] == "done"
    assert frame["turn_id"] == "turn-7"
    assert "hint_id" in frame
    assert "body" not in frame and "result_summary" not in frame


async def test_dormant_session_gets_hint_without_session_socket(isolated_sockets):
    activity_ws, session_ws = isolated_sockets
    ws = FakeSocket()
    activity_ws.add(ws)
    assert session_ws.get("sess-dormant") is None
    await server_shared._push_session_event("sess-dormant", "user.question", {"question": "q"})
    frames = [f for f in ws.frames() if f.get("activity_event") == "user.question"]
    assert len(frames) == 1
    assert frames[0]["frame_session"] == "sess-dormant"


async def test_delta_frames_never_flood_the_global_channel(isolated_sockets):
    activity_ws, _ = isolated_sockets
    ws = FakeSocket()
    activity_ws.add(ws)
    await server_shared._push_session_event("sess-1", "token.delta", {"content": "x"})
    assert ws.frames() == []


async def test_turn_started_and_settled_hint_even_when_dormant(isolated_sockets):
    activity_ws, _ = isolated_sockets
    ws = FakeSocket()
    activity_ws.add(ws)
    server_shared.notify_turn_started("sess-2")
    server_shared.notify_turn_settled("sess-2")
    await asyncio.sleep(0.05)
    kinds = [f.get("activity_event") for f in ws.frames()]
    assert "turn.started" in kinds
    assert "session.settled" in kinds


async def test_activity_ws_registers_and_cleans_up(isolated_sockets):
    activity_ws, _ = isolated_sockets

    class EndpointSocket(FakeSocket):
        async def accept(self) -> None:
            pass

        async def receive_text(self) -> str:
            assert self in activity_ws
            raise WebSocketDisconnect(code=1000)

    ws = EndpointSocket()
    await activity.activity_ws(ws)
    assert ws not in activity_ws
    assert any(json.loads(item).get("event") == "activity.ready" for item in ws.sent)


@pytest.mark.parametrize("event", ["permission.request", "version.propose", "user.question"])
async def test_direct_stream_interrupt_wakes_dormant_session(event, isolated_sockets, monkeypatch):
    from types import SimpleNamespace

    from ginno_runtime.api.stream.stages import streamio
    from ginno_runtime.channels import ask_relay

    subscribers, _ = isolated_sockets
    ws = FakeSocket()
    subscribers.add(ws)
    monkeypatch.setattr(streamio.eng, "_journal_frame", lambda *args: None)
    monkeypatch.setattr(streamio.eng._vibe_island, "on_turn_event", lambda *args: None)
    monkeypatch.setattr(ask_relay, "on_turn_event", lambda *args: None)
    ctx = SimpleNamespace(session_id="cold", ui_turn_id="t", reasoning_summary=SimpleNamespace(current=None))
    emit = streamio.make_emit(ctx)
    emit(event, {"body": "private"})
    await asyncio.sleep(0.05)
    [hint] = ws.frames()
    assert (hint["frame_session"], hint["turn_id"], hint["activity_event"]) == ("cold", "t", event)
    assert "private" not in ws.sent[0]


async def test_background_completion_hints_before_coalescing_without_command(isolated_sockets, monkeypatch):
    from ginno_runtime.api import sessions
    from ginno_runtime.tasks import inject, store

    subscribers, _ = isolated_sockets
    ws = FakeSocket()
    subscribers.add(ws)
    monkeypatch.setattr(sessions, "_ensure_session", lambda sid: {"id": sid})
    monkeypatch.setattr(inject, "_session_live", lambda sid: False)
    monkeypatch.setattr(inject, "_queue_injection", lambda *args: None)
    monkeypatch.setattr(inject, "render_event", lambda *args, **kwargs: "private")
    inject.on_task_event({"id": "t", "origin_session": "cold", "command": "private"}, store.STATUS_FINISHED)
    await asyncio.sleep(0.05)
    [hint] = ws.frames()
    assert (hint["frame_session"], hint["activity_event"]) == ("cold", "task.finished")
    assert "private" not in ws.sent[0]
