"""Idle push connections must not hold up Uvicorn shutdown."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from ginno_runtime.api.event_socket import forward_events

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_disconnect_wakes_idle_sender():
    incoming = asyncio.Queue()
    outgoing = asyncio.Queue()
    delivered = asyncio.Event()
    ws = AsyncMock()
    ws.receive.side_effect = incoming.get
    ws.send_json.side_effect = lambda _: delivered.set()
    pump = asyncio.create_task(forward_events(ws, outgoing))
    incoming.put_nowait({"type": "websocket.receive", "text": "ignored"})
    outgoing.put_nowait({"type": "updated"})
    await asyncio.wait_for(delivered.wait(), 2)
    ws.send_json.assert_awaited_once_with({"type": "updated"})
    incoming.put_nowait({"type": "websocket.disconnect"})
    await asyncio.wait_for(pump, 2)
    outgoing.put_nowait("next")
    await asyncio.sleep(0)
    assert outgoing.get_nowait() == "next"


@pytest.mark.parametrize("cancel", [False, True])
async def test_sender_failure_or_cancellation_reaps_receiver(cancel):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def receive():
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    ws = AsyncMock()
    ws.receive.side_effect = receive
    ws.send_json.side_effect = OSError("closed")
    queue = asyncio.Queue()
    pump = asyncio.create_task(forward_events(ws, queue))
    await asyncio.wait_for(started.wait(), 2)
    if cancel:
        pump.cancel()
    else:
        queue.put_nowait({})
    with pytest.raises(asyncio.CancelledError if cancel else OSError):
        await asyncio.wait_for(pump, 2)
    assert stopped.is_set()
