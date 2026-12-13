"""Keep another device up to date without pressing "send" after every turn.

Opt-in per session: sending with ``--auto`` records on the session which
device should receive progress and in what form (a follow, or a read-only
mirror). After that, every turn that ends on this device sends the new
messages in the background.

Rules that keep this harmless:

- A session without the mark costs one cached index read per turn, nothing else.
- The send waits until the turn has released its lock; if another turn has
  already started, it steps aside — that turn's own end will send.
- It can never break the turn it follows: everything runs in a background task
  and every failure is caught. A failure is shown once, when things go from
  working to not working, not after every turn.
- The receiver must have auto-accept on, or the offers wait in its inbox.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time

from . import authority as auth
from .service import State, SyncError, _own_session, after_send, export_payload

KEY = "sync_auto"
ACTIVE: set[str] = set()
THREADS: dict[str, threading.Thread] = {}
LAST_OK: dict[str, bool] = {}
FAILED_EN = "Automatic sync to {name} did not go through: {reason}. It will be retried after the next turn."
FAILED_ZH = "自动同步到「{name}」没有成功：{reason}。下一回合结束后会再试。"
RESTORED_EN = "Automatic sync to {name} is working again."
RESTORED_ZH = "自动同步到「{name}」已恢复。"


def config_of(meta: dict | None) -> dict | None:
    c = (meta or {}).get(KEY)
    if isinstance(c, dict) and c.get("to_device_id"):
        return c
    return None


def set_auto(session_id: str, *, to_device_id: str, to_device: str, access: str,
             files: bool = False) -> bool:
    from ..session_meta import _session_meta_patch

    own = _own_session(session_id)
    if not own:
        return False
    return _session_meta_patch(own[1], session_id, {KEY: {
        "to_device_id": to_device_id, "to_device": to_device, "access": access,
        "files": bool(files)}}) is not None


def clear_auto(session_id: str) -> bool:
    """Switch it off. Returns whether there was anything to switch off.

    The key is REMOVED, not patched to None: the index patch drops None values
    (a patch means "set these"), so patching None would silently keep the old
    setting — and "turned off" that keeps syncing is worse than no feature."""
    from ..session_meta import _IDX_LOCK, _find_meta, _session_meta_list, _write_index

    own = _own_session(session_id)
    if not own:
        return False
    slug = own[1]
    with _IDX_LOCK:
        items = _session_meta_list(slug)
        target = next((m for m in items if m.get("id") == session_id), None)
        if target is None:
            return False
        had = target.pop(KEY, None) is not None
        _write_index(slug, items)
    return had


def send_follow(session_id: str) -> dict:
    """Blocking. One automatic send for a session. Returns what happened; never raises."""
    own = _own_session(session_id)
    conf = config_of(own[0]) if own else None
    if not conf:
        return {"sent": False, "why": "off"}
    if auth.readonly_reason(session_id) == "sync_readonly":
        return {"sent": False, "why": "mirror"}  # nobody here executes it; nothing to push
    state = State()
    peer = state.store.peer(str(conf.get("to_device_id") or ""))
    if not peer:
        return {"sent": False, "why": "unpaired", "name": str(conf.get("to_device") or "")}
    mirror = conf.get("access") == "mirror"
    try:
        payload = asyncio.run(export_payload(state, session_id, follow=True, mirror=mirror,
                                             files=conf.get("files") is True))
    except SyncError as exc:
        return {"sent": False, "why": exc.code, "name": peer["name"], "reason": exc.detail}
    from .service import PeerClient

    client = PeerClient(peer, state.identity, timeout=30.0)
    try:
        response = client.send_offer(payload)
        # Still on the open connection: the attachments (if any) follow it.
        rights = after_send(state, session_id, peer, response, client=client, payload=payload)
    except SyncError as exc:
        return {"sent": False, "why": exc.code, "name": peer["name"], "reason": exc.detail or "对方没有响应"}
    finally:
        client.close()
    out = {"sent": True, "why": response.get("state"), "name": peer["name"]}
    if conf.get("files") is True:
        out["files"] = rights.get("files") or {"pushed": 0, "failed": []}
    return out


def on_turn_settled(session_id: str) -> None:
    """Called from the one place every turn's end goes through. Starts the send
    and returns immediately.

    The send runs on its own thread, not as a task on the turn's loop: a turn
    run by a short-lived process (a CLI) reaches this point with its loop about
    to close, and a pending task there would be cancelled before it ever sent.
    Such callers must then call :func:`flush` before they exit — a thread that
    outlives the interpreter cannot send (the executor pool is already closed).
    A long-lived runtime needs nothing: the thread just runs in the background.
    """
    if not session_id or session_id in ACTIVE:
        return
    from ..session_meta import _find_meta

    found = _find_meta(session_id)
    if not found or not config_of(found[0]):
        return
    ACTIVE.add(session_id)
    thread = threading.Thread(target=_job, args=(session_id,), name="ginno-sync-auto", daemon=True)
    THREADS[session_id] = thread
    thread.start()


def flush(session_id: str, timeout: float = 90.0) -> None:
    """Wait for the automatic sync a just-finished turn started, if any. For
    processes that are about to exit (CLI turns). Never raises."""
    try:
        thread = THREADS.get(session_id)
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout)
    except Exception:  # noqa: BLE001
        pass


def _job(session_id: str) -> None:
    try:
        from .. import server_shared as shared

        # The turn that just ended is still in the registry while its caller
        # finishes cleanup. Wait for THAT to clear (bounded); give up only when
        # a DIFFERENT turn has taken over — its own end will send.
        settled = shared._RUNNING_TURNS.get(session_id)
        result: dict = {}
        deadline = time.monotonic() + 12.0
        while True:
            result = send_follow(session_id)
            if result.get("sent") or result.get("why") != "BUSY":
                break
            now = shared._RUNNING_TURNS.get(session_id)
            if (now and now != settled) or time.monotonic() > deadline:
                return
            time.sleep(0.5)
        shared.spawn_bg(_report(session_id, result))
    except Exception:  # noqa: BLE001 — never let this touch the turn it follows
        logging.getLogger("ginno.sync").exception("auto_sync_failed session=%s", session_id)
    finally:
        ACTIVE.discard(session_id)


async def _report(session_id: str, result: dict) -> None:
    from .. import server_shared as shared
    from ..lang import t

    name = str(result.get("name") or "")
    if not name:
        return
    ok = bool(result.get("sent"))
    was = LAST_OK.get(session_id)
    LAST_OK[session_id] = ok
    if ok and was is False:
        await shared._push_session_event(session_id, "notice", {
            "message": t(RESTORED_EN, RESTORED_ZH).format(name=name),
            "i18n_key": "stream.sync_auto_restored", "kind": "info"})
    elif not ok and was is not False:
        reason = str(result.get("reason") or "")
        if result.get("why") == "unpaired":
            reason = "已解除配对"
        await shared._push_session_event(session_id, "notice", {
            "message": t(FAILED_EN, FAILED_ZH).format(name=name, reason=reason),
            "i18n_key": "stream.sync_auto_failed", "kind": "warning"})
