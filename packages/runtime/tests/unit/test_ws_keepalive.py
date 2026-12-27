"""Exercise the turn's real 15-second keepalive without waiting on wall time."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ginno_runtime import server_shared
from ginno_runtime.api.stream.stages import streamio

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("connected", [True, False], ids=["silent", "disconnected"])
async def test_keepalive_ticks_until_cancelled(monkeypatch, connected):
    ticks = asyncio.Queue()
    release = asyncio.Event()

    async def sleep(delay):
        ticks.put_nowait(delay)
        await release.wait()
        release.clear()

    monkeypatch.setattr(streamio, "asyncio", SimpleNamespace(
        sleep=sleep, CancelledError=asyncio.CancelledError,
    ))
    ws = SimpleNamespace(send_text=AsyncMock())
    ctx = SimpleNamespace(session_id="silent-turn", emit=server_shared._ev)
    ctx.safe_send = streamio.make_safe_send(ctx)
    monkeypatch.setitem(streamio.eng._SESSION_WS, ctx.session_id, [ws] if connected else [])

    task = asyncio.create_task(streamio.keepalive(ctx))
    try:
        for tick in range(2):
            assert await asyncio.wait_for(ticks.get(), timeout=2) == 15
            assert ws.send_text.await_count == (tick if connected else 0)
            release.set()
        assert await asyncio.wait_for(ticks.get(), timeout=2) == 15
        assert ctx.ws_closed is not connected
        assert [json.loads(call.args[0]) for call in ws.send_text.await_args_list] == (
            [{"event": "keepalive"}] * 2 if connected else []
        )
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("sender", ["turn", "session"])
async def test_session_broadcast_does_not_overwrite_a_reconnected_socket(monkeypatch, sender):
    sid = "reconnect-during-send"
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_send(_data):
        entered.set()
        await release.wait()

    old = SimpleNamespace(send_text=slow_send)
    successor = SimpleNamespace(send_text=AsyncMock())
    monkeypatch.setitem(server_shared._SESSION_WS, sid, [old])
    ctx = SimpleNamespace(session_id=sid)
    send = streamio.make_safe_send(ctx)
    first = send("first") if sender == "turn" else server_shared._push_session_event(sid, "test", {})
    pending = asyncio.create_task(first)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        # close_connection replaces the list, then open_connection appends to the new list.
        server_shared._SESSION_WS[sid] = []
        server_shared._SESSION_WS[sid].append(successor)
    finally:
        release.set()
        await pending
    await send("after reconnect")
    successor.send_text.assert_awaited_once_with("after reconnect")
    assert server_shared._SESSION_WS[sid] == [successor]
    assert not ctx.ws_closed


@pytest.mark.parametrize("channel", ["session", "activity"])
async def test_failed_broadcast_disconnects_only_the_failed_websocket(monkeypatch, channel):
    from starlette.websockets import WebSocket

    sid = "stuck-websocket"
    failed = Mock(spec=WebSocket)
    failed.send_text = AsyncMock(side_effect=TimeoutError())
    closed = asyncio.Event()
    failed.close = AsyncMock(side_effect=lambda **kwargs: closed.set())
    peer = Mock(spec=WebSocket)
    if channel == "session":
        monkeypatch.setitem(server_shared._SESSION_WS, sid, [failed, peer])
        await server_shared._push_session_event(sid, "test", {})
        assert server_shared._SESSION_WS[sid] == [peer]
    else:
        monkeypatch.setattr(server_shared, "_ACTIVITY_WS", {failed, peer})
        await server_shared.push_activity_hint(sid, "test")
        assert server_shared._ACTIVITY_WS == {peer}
    peer.send_text.assert_awaited_once()
    await asyncio.wait_for(closed.wait(), 1)
    failed.close.assert_awaited_once_with(code=1011)
    peer.close.assert_not_called()
