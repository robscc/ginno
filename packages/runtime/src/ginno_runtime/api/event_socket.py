"""Lifetime of server-push WebSockets with an otherwise idle event queue."""

import asyncio

from anyio import CancelScope
from fastapi import WebSocket


async def forward_events(ws: WebSocket, queue: asyncio.Queue) -> None:
    # An idle queue never wakes up on peer disconnect or Uvicorn shutdown.
    async def receive_disconnect():
        while (await ws.receive())["type"] != "websocket.disconnect":
            pass  # push-only channel, ignore unsolicited data

    async def send_events():
        while True:
            await ws.send_json(await queue.get())

    tasks = (asyncio.create_task(receive_disconnect()), asyncio.create_task(send_events()))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        # ASGI servers may cancel the handler on disconnect. Shield only the
        # join so cancellation cannot strand a reader or queue waiter.
        with CancelScope(shield=True):
            await asyncio.gather(*tasks, return_exceptions=True)
