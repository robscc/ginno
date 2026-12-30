"""Deterministic reconnect interleavings, without a transport or a live model."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ginno_runtime import server_shared as shared, session_meta, subagent_scheduler
from ginno_runtime.api import sessions
from ginno_runtime.api.stream import resume, turn
from ginno_runtime.api.stream.ws import closing, handshake, steer
from ginno_runtime.teams import lifecycle

pytestmark = pytest.mark.unit
SID = "interrupt-race"


def socket():
    return SimpleNamespace(headers={}, state=SimpleNamespace(), accept=AsyncMock(), send_text=AsyncMock(), close=AsyncMock())


@pytest.fixture
async def parked(monkeypatch):
    pending = [{"kind": "permission_request", "tool": "example"}]
    cp = SimpleNamespace(get_pending_interrupt=lambda cfg: pending)
    session = dict(graph=SimpleNamespace(checkpointer=cp), project_slug="default", agent_id="fake")
    monkeypatch.setitem(shared._SESSIONS, SID, session)
    monkeypatch.setattr(session_meta, "_find_meta", lambda sid: ({}, None))
    monkeypatch.setattr(handshake.files_mod, "get_registry", Mock())
    monkeypatch.setattr(handshake._vibe_island, "on_turn_event", Mock())
    monkeypatch.setattr(handshake, "_start_goal_driver", Mock())
    monkeypatch.setattr(sessions, "_start_goal_driver", Mock())
    monkeypatch.setattr(subagent_scheduler, "on_turn_settled", AsyncMock())
    monkeypatch.setattr(lifecycle, "spawn_settled", Mock())
    monkeypatch.setattr(turn, "_run_resume", AsyncMock())
    monkeypatch.setattr(shared, "_WS_SEND_TIMEOUT_S", 0.05)
    before = asyncio.all_tasks()
    yield pending
    for t in asyncio.all_tasks() - before - {asyncio.current_task()}:
        if "_file_watcher" in t.get_coro().__qualname__:
            t.cancel()
    resume._stopping_questions.discard(SID)
    shared._PENDING_RESUME.discard(SID)
    for table in (
        shared._SESSION_WS,
        shared._PENDING_KIND,
        shared._RUNNING_TURNS,
        shared._TURN_LOCKS,
        shared._TURN_TASKS,
        shared._TURN_STOP,
    ):
        table.pop(SID, None)


@pytest.mark.parametrize("kind", ["permission_request", "version_propose", "user_question"])
async def test_reconnect_during_consumed_checkpoint(parked, kind):
    parked[0].update(kind=kind, id="call", qid="q")
    a, b = (
        await handshake.open_connection(socket(), SID),
        await handshake.open_connection(socket(), SID),
    )
    respond = (
        steer.handle_user_answer if kind == "user_question" else steer.handle_permission_response
    )
    msg = {"decision": "allow", "qid": "q", "question_id": "call", "answer": "yes"}
    async with shared._turn_lock(SID):
        await respond(a, msg)
        first = shared._TURN_TASKS[SID]
        closing.close_connection(a.ws, SID, a)
        c = await handshake.open_connection(socket(), SID)
        await respond(b, msg)
        last = shared._TURN_TASKS[SID]
    await asyncio.gather(first, last)
    turn._run_resume.assert_awaited_once()
    c.ws.send_text.assert_not_awaited()
    assert shared._SESSION_WS[SID] == [b.ws, c.ws]
    assert SID not in shared._PENDING_RESUME


async def test_cancel_handshake_during_drain(parked):
    active = await handshake.open_connection(socket(), SID)
    before = asyncio.all_tasks()
    async with shared._turn_lock(SID):
        task = asyncio.create_task(handshake.open_connection(socket(), SID))
        await asyncio.sleep(0)
        assert len(shared._SESSION_WS[SID]) == 2
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.sleep(0)
    assert shared._SESSION_WS[SID] == [active.ws]
    assert not any(
        "_file_watcher" in t.get_coro().__qualname__ for t in asyncio.all_tasks() - before
    )
    assert SID in shared._PENDING_RESUME


@pytest.mark.parametrize("blocked", [True, False])
async def test_failed_replay_disconnects_only_broken_peer(parked, blocked):
    active = await handshake.open_connection(socket(), SID)
    broken = socket()

    async def fail(frame):
        if blocked:
            await asyncio.Event().wait()
        raise OSError("closed")

    broken.send_text.side_effect = fail
    assert await asyncio.wait_for(handshake.open_connection(broken, SID), 1) is None
    assert shared._SESSION_WS[SID] == [active.ws]
    assert SID in shared._PENDING_RESUME
    broken.close.assert_awaited_once_with(code=1011)


async def test_stop_heal_does_not_rearm_permission(parked):
    resume._stopping_questions.add(SID)
    peer = await handshake.open_connection(socket(), SID)
    peer.ws.send_text.assert_not_awaited()
    assert SID not in shared._PENDING_RESUME


async def test_late_question_identifiers_leave_new_card_answerable(parked):
    parked[0].update(kind="user_question", id="new", qid="current")
    peer = await handshake.open_connection(socket(), SID)
    for qid, call in [("old", "new"), ("current", "old")]:
        await steer.handle_user_answer(peer, dict(qid=qid, question_id=call, answer="late"))
        assert SID in shared._PENDING_RESUME
    await steer.handle_user_answer(peer, dict(qid="current", question_id="new", answer="ok"))
    await shared._TURN_TASKS[SID]
    turn._run_resume.assert_awaited_once()


async def test_replaced_during_accept_cannot_replay_old_graph(parked):
    stale = socket()

    async def replace():
        shared._SESSIONS[SID] = dict(shared._SESSIONS[SID], graph=object())

    stale.accept.side_effect = replace
    assert await handshake.open_connection(stale, SID) is None
    stale.send_text.assert_not_awaited()
    assert SID not in shared._PENDING_RESUME
    assert SID not in shared._SESSION_WS


async def test_pruned_socket_cannot_consume_new_permission(parked):
    from ginno_runtime.api.stream.ws.loop import run_receive_loop
    from fastapi import WebSocketDisconnect

    stale = await handshake.open_connection(socket(), SID)
    current = await handshake.open_connection(socket(), SID)
    stale.ws.send_text.side_effect = OSError("gone")
    await shared.broadcast_session_frame(SID, "frame")
    assert shared._SESSION_WS[SID] == [current.ws]
    stale.ws.receive_text = AsyncMock(
        side_effect=[
            '{"type":"permission_response","decision":"allow"}',
            WebSocketDisconnect(),
        ]
    )
    try:
        await run_receive_loop(stale)
    except WebSocketDisconnect:
        pass
    if task := shared._TURN_TASKS.get(SID):
        await task
    assert SID in shared._PENDING_RESUME
    closing.close_connection(stale.ws, SID, stale)
    assert shared._SESSION_WS[SID] == [current.ws]


async def test_last_close_releases_registry_entry(parked):
    parked.clear()
    conn = await handshake.open_connection(socket(), SID)
    closing.close_connection(conn.ws, SID, conn)
    assert SID not in shared._SESSION_WS


@pytest.mark.parametrize("question", [True, False])
async def test_explicit_old_turn_cannot_answer_current_card(parked, question):
    if question:
        parked[0].update(kind="user_question", id="call", qid="new")
    shared._RUNNING_TURNS[SID] = "current"
    conn = await handshake.open_connection(socket(), SID)
    respond = steer.handle_user_answer if question else steer.handle_permission_response
    await respond(conn, dict(turn_id="old", decision="allow", answer="late"))
    if task := shared._TURN_TASKS.get(SID):
        await task
    assert SID in shared._PENDING_RESUME
    await respond(conn, dict(turn_id="current", decision="deny", answer="ok"))
    await shared._TURN_TASKS[SID]
    turn._run_resume.assert_awaited_once()


async def test_replay_send_finishing_after_acceptance_does_not_notify_again(parked):
    active = await handshake.open_connection(socket(), SID)
    other = socket()

    async def answer_during_send(frame):
        await steer.handle_permission_response(active, {"decision": "deny"})
        await shared._TURN_TASKS[SID]

    other.send_text.side_effect = answer_during_send
    await handshake.open_connection(other, SID)
    turn._run_resume.assert_awaited_once()
    handshake._vibe_island.on_turn_event.assert_called_once()


@pytest.mark.parametrize("kind", ["permission_request", "version_propose"])
async def test_replayed_decision_id_only_settles_current_card(parked, kind):
    parked[0]["kind"] = kind
    a = await handshake.open_connection(socket(), SID)
    b = await handshake.open_connection(socket(), SID)
    current = json.loads(a.ws.send_text.await_args.args[0])["decisionId"]
    assert current and json.loads(b.ws.send_text.await_args.args[0])["decisionId"] == current
    for bad in (None, "stale", ""):
        await steer.handle_permission_response(a, {"decision": "allow", "decisionId": bad})
    await steer.handle_permission_response(a, {"decision": "invalid", "decisionId": current})
    assert SID in shared._PENDING_RESUME
    await steer.handle_permission_response(b, {"decision": "deny", "decisionId": current})
    await shared._TURN_TASKS[SID]
    turn._run_resume.assert_awaited_once()
    assert SID not in shared._PENDING_RESUME


async def test_non_object_frames_preserve_socket_and_pending_card(parked):
    from fastapi import WebSocketDisconnect

    from ginno_runtime.api.stream.ws.loop import run_receive_loop

    peer = await handshake.open_connection(socket(), SID)
    peer.ws.send_text.reset_mock()
    peer.ws.receive_text = AsyncMock(side_effect=["null", "[]", '"invalid"', '{"type":"ping"}', WebSocketDisconnect()])
    with pytest.raises(WebSocketDisconnect):
        await run_receive_loop(peer)
    replies = [json.loads(call.args[0]) for call in peer.ws.send_text.await_args_list]
    assert [frame["event"] for frame in replies] == ["error", "error", "error", "pong"]
    assert SID in shared._PENDING_RESUME and peer.is_current()
