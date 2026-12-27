"""In-process, single-use browser admission before the tools superstep.

Only opaque ids enter the interrupt. Neither a checkpoint nor a generic
permission_response can mint the live receipt consumed by wait_node.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, replace

from langgraph.types import Command, interrupt

from . import server_shared as shared
from .browser.access import BrowserSnapshot, inspect_browser
from .cua_access import Blocked, Grant, Stale, access, local_ui, root_session, ui_attached
from .hooks import prepare

KIND = "cua_request"


def candidate(name):
    from .tools.browser_tools import BROWSER_TOOL_NAMES

    return name in BROWSER_TOOL_NAMES and name != "browser_stop"


def eligible(sid):
    try:
        return bool(sid and ui_attached(sid) and root_session(sid) == sid)
    except Blocked:
        return False


@dataclass
class Wait:
    token: str
    calls: list[dict]
    frames: list[BrowserSnapshot]
    targets: list[str]
    grant: Grant
    missing: tuple[str, ...]
    hooks: object
    stamp: str
    sockets: tuple
    request_id: str = ""
    deadline: float = 0
    turn: str = ""
    receipt: str = ""

    def renew(self):
        self.request_id = secrets.token_hex(16)
        self.deadline = time.monotonic() + 120

    def attached(self):
        return any(
            ws is old and local_ui(ws)
            for ws in shared._SESSION_WS.get(self.grant.root, ())
            for old in self.sockets
        )

    def view(self):
        return dict(
            tool=self.frames[0].tool,
            session_id=self.grant.root,
            request_id=self.request_id,
            resources=self.grant.resources,
            missing=self.missing,
            expires_in=max(0, int(self.deadline - time.monotonic())),
            expired=time.monotonic() >= self.deadline,
            operations=[
                dict(
                    tool=f.tool,
                    tab_id=f.tab_id,
                    action=c["args"].get("action") if f.tool == "browser_computer" else None,
                )
                for c, f in zip(self.calls, self.frames)
            ],
        )

    async def verify(self):
        sid = self.grant.root
        for call, frame, target in zip(self.calls, self.frames, self.targets):
            latest = await inspect_browser(sid, frame.tool, call["args"], backend())
            if (
                latest.connection is not frame.connection
                or latest != frame
                or prepare.browser_target(latest, original_sockets=self.sockets) != target
            ):
                raise Stale
        if (
            not self.attached()
            or self.stamp != prepare.authority(sid, self.hooks)
            or access().snapshot(sid, self.grant.resources) != self.grant
            or any(
                backend() != f.backend or prepare.browser_target(f, original_sockets=self.sockets) != t
                for f, t in zip(self.frames, self.targets)
            )
        ):
            raise Stale

    def granted(self):
        store = access()
        sid = self.grant.root
        self.grant = store.snapshot(sid, self.grant.resources)
        self.frames = [
            replace(f, grant=store.snapshot(sid, f.grant.resources)) for f in self.frames
        ]
        self.targets = [prepare.browser_target(f, original_sockets=self.sockets) for f in self.frames]
        self.receipt = secrets.token_hex(16)


waiting: dict[str, Wait] = {}


def backend():
    from .tools.browser_tools import relay_state

    return "extension" if relay_state().connected else "profile"


async def capture(sid, calls, stamps, approvals, hooks):
    from .tools.browser_tools import _COMPUTER_ACTIONS

    store = access()
    sockets = tuple(ws for ws in shared._SESSION_WS.get(sid, ()) if local_ui(ws))
    frames, targets = [], []
    for call in calls:
        if call["name"] == "browser_computer" and call["args"].get("action") not in _COMPUTER_ACTIONS:
            raise Blocked("CUA_TARGET_UNKNOWN")
        frame = await inspect_browser(sid, call["name"], call["args"], backend())
        frames.append(frame)
        targets.append(prepare.browser_target(frame, original_sockets=sockets))
    keys = tuple(dict.fromkeys(k for frame in frames for k in frame.grant.resources))
    grant = store.snapshot(sid, keys)
    if any(store.state(sid, k) == "deny" for k in keys):
        raise Blocked("CUA_DENIED")
    missing = tuple(k for k in keys if store.state(sid, k) == "ask")
    if not missing:
        for call, frame in zip(calls, frames):
            if call["id"] in approvals:
                approvals[call["id"]] = prepare.label_browser(frame)
        return None
    stamp = prepare.authority(sid, hooks)
    if (
        not sockets
        or grant.root != sid
        or (len(waiting) >= 128 and sid not in waiting)
        or any(stamps[c["id"]] != stamp for c in calls)
    ):
        raise Blocked("APP_APPROVAL_UNAVAILABLE")
    wait = Wait(
        secrets.token_hex(16), calls, frames, targets, grant, missing, hooks, stamp, sockets
    )
    wait.renew()
    waiting[sid] = wait
    return wait.token


async def wait_node(state, config):
    sid = config["configurable"]["thread_id"]
    token = state["cua_wait_id"]
    answer = interrupt({"kind": KIND, "token": token})
    wait = waiting.get(sid)
    if not (
        wait and wait.token == token and wait.receipt and answer == {"cua_receipt": wait.receipt}
    ):
        raise Blocked("CUA_STALE")
    del waiting[sid]
    await wait.verify()
    access().revalidate(wait.grant)
    scopes = dict(state["approval_scopes"])
    bound = {}
    for call, frame in zip(wait.calls, wait.frames):
        if call not in state["pending_tool_calls"]:
            raise Blocked("CUA_STALE")
        bound[call["id"]] = prepare.label_browser(frame)
        if call["id"] in scopes:
            scopes[call["id"]] = bound[call["id"]]
    return Command(
        goto="permission_wait" if scopes else "tools",
        update={"approval_scopes": scopes, "cua_wait_id": None, "cua_scopes": bound},
    )


def payload(wait):
    return {"tool": wait.frames[0].tool, "args": {}, "cuaWaitId": wait.token}


def parked(sid):
    return sid in shared._PENDING_RESUME and shared._PENDING_KIND.get(sid) == KIND


def cancel(sid):
    if not parked(sid):
        return
    from .api.stream.resume import spawn_stop_parked_turn

    wait = waiting.pop(sid, None)
    shared._PENDING_RESUME.discard(sid)
    shared._PENDING_KIND.pop(sid, None)
    if session := shared._SESSIONS.get(sid):
        spawn_stop_parked_turn(session, sid, wait.turn if wait else "")


def park(ctx, value):
    import asyncio

    sid = ctx.session_id
    wait = waiting.get(sid)
    if not wait or wait.token != value["token"]:
        raise Stale
    wait.turn = ctx.ui_turn_id
    shared._PENDING_RESUME.add(sid)
    shared._PENDING_KIND[sid] = KIND

    def drained(task):
        # Never exempt a parked turn from family_running. Retire execution
        # only after its task (including checkpoint drain) has actually exited.
        if not parked(sid) or waiting.get(sid) is not wait:
            return
        if (
            shared._EXEC_TURN_TASKS.get((sid, wait.turn)) is not task
            or shared._RUNNING_TURNS.get(sid) != wait.turn
        ):
            return
        shared._RUNNING_TURNS.pop(sid, None)
        shared._RUNNING_TURNS_AT.pop(sid, None)
        shared._LIVE_TURN_CTX.pop(sid, None)
        shared._EXEC_TURN_TASKS.pop((sid, wait.turn), None)
        if task.cancelled() or task.exception() or not wait.attached() or ctx.stop_evt.is_set():
            cancel(sid)
            return
        shared.spawn_bg(
            shared._push_session_event(sid, "permission.request", payload(wait), wait.turn)
        )

    asyncio.current_task().add_done_callback(drained)
