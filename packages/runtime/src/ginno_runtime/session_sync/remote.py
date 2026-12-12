"""Continue a handed-off conversation FROM the device that gave it up.

The holder device (the one whose authority record says ``writable``) exposes
one route, ``POST /sync/v1/turns``: run a single turn on ITS copy of the
conversation and return that turn's events. The device that handed off asks
for it, brings its own read-only copy up to date, and replays the events under
its own session id so the page renders them like any local turn.

Deliberately narrow (v1):

- plain text only. Attachments, mentions and skills are resolved by the
  initiator when it builds a LOCAL turn; forwarding text alone would silently
  drop them, so such a turn is refused outright.
- a turn that stops for a confirmation (permission / question) can only be
  answered on the holder. The initiator is told so instead of being left with
  a question card it cannot answer.
- never falls back to running locally: the initiator does not hold the right,
  and "looked like it ran over there, actually ran here" is the worst outcome.
"""

from __future__ import annotations

import asyncio
import json
import uuid

from . import authority as auth
from .service import SyncError

# A long turn (many tool calls) can run for minutes; the holder's own timeout
# policy decides when a turn is over, this only bounds a dead connection.
TURN_TIMEOUT_S = 900.0
MAX_EVENTS = 1500
MAX_BYTES = 4_000_000
INTERRUPT_EVENTS = ("permission.request", "user.question")


# --------------------------------------------------------------------------- #
# holder side
# --------------------------------------------------------------------------- #
class _Sink:
    """Stands in for a websocket so a headless turn's events are captured."""

    def __init__(self) -> None:
        self.frames: list[str] = []

    async def send_text(self, data: str) -> None:
        self.frames.append(data)


def _trim(events: list[dict]) -> list[dict]:
    """Keep a turn's event list small enough to ship. Token deltas are the
    bulk and the least valuable in bulk (the text is in the history), so when
    there are too many, middle deltas go first — every other event survives."""
    if len(events) <= MAX_EVENTS and sum(len(json.dumps(e, default=str)) for e in events) <= MAX_BYTES:
        return events
    deltas = [i for i, e in enumerate(events) if e.get("event") == "token.delta"]
    drop: set[int] = set()
    if len(deltas) > 400:
        # keep the first and last 150: the bubble opens and closes on time
        drop = set(deltas[150:-150])
    kept = [e for i, e in enumerate(events) if i not in drop]
    while kept and sum(len(json.dumps(e, default=str)) for e in kept) > MAX_BYTES:
        rest = [i for i, e in enumerate(kept) if e.get("event") == "token.delta"]
        if not rest:
            break
        drop.add(rest[len(rest) // 2])
        kept = [e for i, e in enumerate(events) if i not in drop]
    return kept


async def run_turn_for_peer(state, body: dict) -> dict:
    """Run ONE turn on this device's copy of a conversation a paired device
    handed to us. Called from the mTLS app after the usual authentication."""
    from .. import server_shared as shared
    from ..api.sessions import _ensure_session
    from ..api.stream.turn import _run_stream
    from ..scheduler import _last_assistant_text

    lineage = str(body.get("lineage") or "").strip()
    prompt = str(body.get("prompt") or "").strip()
    if not lineage or not prompt:
        raise SyncError(422, "BAD_REQUEST", "缺少谱系或消息内容")
    found = auth.find_by_lineage(lineage)
    if not found:
        raise SyncError(404, "NOT_FOUND", "这台设备上没有这段对话")
    slug, meta = found
    sid = str(meta["id"])
    record = auth.authority_of(meta)
    if not record or record.get("writable") is False:
        # Not ours to write. Never run it anyway: that is the two-writers bug
        # this whole feature exists to prevent.
        raise SyncError(423, "NOT_HOLDER", "这段对话不在这台设备上执行")
    if shared.turn_gate_busy(sid):
        raise SyncError(409, "BUSY", "这段对话正在执行，等这一回合结束后再发")
    session = _ensure_session(sid)
    if not session or session.get("graph") is None:
        raise SyncError(422, "SESSION_UNAVAILABLE", "无法加载这段对话")

    turn_id = str(body.get("turn_id") or "") or uuid.uuid4().hex
    config = {"configurable": {
        "thread_id": sid, "project_slug": slug, "agent_id": session.get("agent_id"),
        "turn_id": turn_id, "user_text": prompt, "usage_source": "sync-remote",
    }}
    sink = _Sink()
    # A second "socket" on the session: the holder's own page sees the turn
    # live, and we keep a copy of exactly what it saw.
    shared._SESSION_WS.setdefault(sid, []).append(sink)
    shared._RUNNING_TURNS[sid] = turn_id
    outcome = "failed"
    try:
        outcome = str(await _run_stream(
            None, session["graph"], config, prompt, session, session.get("agent_id"), origin="remote"))
    finally:
        socks = shared._SESSION_WS.get(sid) or []
        if sink in socks:
            socks.remove(sink)
        if shared._RUNNING_TURNS.get(sid) == turn_id:
            shared._RUNNING_TURNS.pop(sid, None)

    events: list[dict] = []
    for frame in sink.frames:
        try:
            events.append(json.loads(frame))
        except ValueError:
            continue
    names = {str(e.get("event")) for e in events}
    interrupted = sorted(names & set(INTERRUPT_EVENTS))
    text = ""
    if outcome == "completed":
        text = await _last_assistant_text(sid, slug) or ""
    return {
        "ok": outcome == "completed", "outcome": outcome, "session_id": sid, "project": slug,
        "turn_id": turn_id, "events": _trim(events),
        "interrupted": interrupted, "text": text,
    }


# --------------------------------------------------------------------------- #
# initiator side
# --------------------------------------------------------------------------- #
def continue_on_holder(state, session_id: str, prompt: str, *, turn_id: str = "") -> dict:
    """Blocking (run it in a thread): ask the holder to run one turn, then
    bring OUR read-only copy up to date with what it now contains."""
    from .service import PeerClient, _import, _own_session

    own = _own_session(session_id)
    if not own:
        raise SyncError(404, "NOT_FOUND", "会话不存在或无法加载")
    meta, slug = own
    record = auth.authority_of(meta)
    if not record or record.get("writable") is not False:
        raise SyncError(409, "NOT_HANDED_OFF", "这段对话没有交给别的设备，直接在这里发就行")
    peer = state.store.peer(str(record.get("holder_id") or ""))
    if not peer:
        raise SyncError(409, "HOLDER_UNKNOWN",
                        "不知道这段对话交给了哪台设备（可能已解除配对）。要在这台设备上继续，先接回："
                        "ginno sync reclaim --session " + session_id)
    client = PeerClient(peer, state.identity, timeout=TURN_TIMEOUT_S)
    try:
        reply = client.run_turn(str(record["lineage"]), prompt, turn_id)
        synced = "ok"
        try:
            # The turn already ran over there. Our copy only lags if this
            # fails, so say so rather than reporting the whole thing broken.
            payload = client.pull_snapshot(str(reply["session_id"]))
            # A pulled snapshot is bare: without these the import would make
            # ANOTHER copy instead of bringing our own session up to date.
            payload["mode"] = "follow"
            payload["lineage"] = str(record["lineage"])
            result = asyncio.run(_import(state, payload, peer["name"],
                                         from_device_id=peer["device_id"], mode="follow", explicit=False))
            reply["synced_messages"] = result.get("messages")
        except (SyncError, KeyError) as exc:
            synced = getattr(exc, "code", None) or "FAILED"
    finally:
        client.close()
    reply["holder"] = str(peer.get("name") or "")
    reply["synced"] = synced
    return reply
