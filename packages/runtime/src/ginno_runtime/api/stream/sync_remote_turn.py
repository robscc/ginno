"""A turn started on a device that HANDED THIS CONVERSATION TO ANOTHER ONE.

The user is back on the device that gave the conversation away and types. The
right to write is elsewhere (session_sync/authority.py), so the turn is run by
the holder and its events are replayed here under our own session id — the
same "same-shaped events" contract as remote_turn.py, so the page renders it
like any turn. Our own copy is read-only; it is brought up to date afterwards.

Fail-fast, never fall back to running locally (the initiator has no right to).
"""

from __future__ import annotations

import asyncio
import uuid

from ...lang import t
from ...server_shared import _log, _push_session_event
from .outcome import TurnOutcome

OFFLINE_EN = "The other device did not answer, so nothing was sent. Check that it is running, then try again."
OFFLINE_ZH = "对方设备没有响应，这条消息没有发出。确认它在运行后重试。"
INTERRUPT_EN = ("This turn is waiting for a confirmation on the other device. "
                "Answer it there, then continue here.")
INTERRUPT_ZH = "这一回合停在对方设备上的一个确认步骤。请在那台设备上处理，再回到这里继续。"


def _holder_of(session) -> dict:
    from ...session_meta import _find_meta
    from ...session_sync import authority

    found = _find_meta(str(session.get("session_id") or session.get("id") or ""))
    return authority.authority_of(found[0]) if found else None


def _sync_state():
    from ...session_sync.service import State

    return State()


async def run_sync_remote_turn(session, user_text: str, turn_id: str | None = None,
                               *, agent_id: str | None = None, origin: str = "interactive") -> TurnOutcome:
    """Run one turn on the device that holds this conversation. Never raises
    for a failed turn — it always ends the turn so the composer unlocks."""
    from ...session_sync.remote import continue_on_holder
    from ...session_sync.service import SyncError

    sid = str(session.get("session_id") or session.get("id") or "")
    tid = turn_id or uuid.uuid4().hex

    async def fail(message_en: str, message_zh: str, code: str, **extra) -> TurnOutcome:
        await _push_session_event(
            sid, "notice", {"message": t(message_en, message_zh), "i18n_key": code,
                            "kind": "error", **extra}, tid)
        await _push_session_event(sid, "message.end", {}, tid)
        return TurnOutcome.FAILED

    try:
        reply = await asyncio.to_thread(continue_on_holder, _sync_state(), sid, user_text, turn_id=tid)
    except SyncError as exc:
        # The holder's own words come back in ``detail``; our offline text
        # stands in when there are none (it never answered).
        if exc.code == "BUSY":
            return await fail("This conversation is already running on the other device. Wait for it to finish.",
                              "这段对话正在对方设备上执行，等它结束再发。", "stream.sync_remote_busy")
        return await fail(exc.detail or OFFLINE_EN, exc.detail or OFFLINE_ZH, "stream.sync_remote_failed")
    except Exception:  # noqa: BLE001 — a turn must always end for the user
        _log.exception("sync_remote_turn_failed session=%s", sid)
        return await fail(OFFLINE_EN, OFFLINE_ZH, "stream.sync_remote_failed")

    interrupted = bool(reply.get("interrupted"))
    said = False

    async def explain_interrupt() -> None:
        nonlocal said
        if interrupted and not said:
            said = True
            await _push_session_event(
                sid, "notice",
                {"message": t(INTERRUPT_EN, INTERRUPT_ZH), "i18n_key": "stream.sync_remote_interrupt"}, tid)

    for event in reply.get("events") or []:
        if not isinstance(event, dict) or not event.get("event"):
            continue
        # frame_session and turn_id are OURS: the page drops frames that name
        # another session (rendering-leak guard), and the turn it is tracking
        # is this one, not the holder's.
        data = {k: v for k, v in event.items() if k not in ("event", "turn_id", "frame_session")}
        if event["event"] == "message.end":
            # Ahead of the closing frame: the composer unlocks on it, and the
            # explanation of "why is nothing happening now" must land with it.
            await explain_interrupt()
        await _push_session_event(sid, str(event["event"]), data, tid)
    names = {str(e.get("event")) for e in reply.get("events") or [] if isinstance(e, dict)}
    if "turn.stopped" in names:
        return TurnOutcome.STOPPED
    await explain_interrupt()
    if "message.end" not in names:
        await _push_session_event(sid, "message.end", {"origin": origin}, tid)
    return TurnOutcome.COMPLETED if reply.get("ok") else TurnOutcome.FAILED
