"""Lightweight global activity channel (frontend session resource manager).

Session sockets only exist for awake sessions. This channel carries small
hints (start/settled/pending/worker completion) for EVERY session so dormant
clients can wake the right session immediately without polling every one.
It intentionally carries no message bodies.
"""

from __future__ import annotations

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .. import server_shared

router = APIRouter()


@router.websocket("/api/ws/activity")
async def activity_ws(ws: WebSocket) -> None:
    await ws.accept()
    server_shared._ACTIVITY_WS.add(ws)
    try:
        await ws.send_json({"event": "activity.ready"})
        while True:
            msg = await ws.receive_text()
            if msg.strip() in {"ping", '{"type":"ping"}'}:
                await ws.send_json({"event": "activity.pong"})
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 — best-effort channel, never crash the server
        pass
    finally:
        server_shared._ACTIVITY_WS.discard(ws)
