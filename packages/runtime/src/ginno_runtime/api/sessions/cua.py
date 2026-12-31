"""Local UI only. POST also for listing so same-origin webviews send Origin."""

import logging
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict

from ... import cua_wait, server_shared as shared
from ...browser import routing
from ...cua_access import (
    Blocked,
    Stale,
    access,
    family_running,
    local_ui,
    root_session,
    ui_attached,
)
from ._base import router

_log = logging.getLogger(__name__)


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    decision: Literal["allow", "deny", "session", "recheck", "cancel", "takeover"]


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resource: str
    generation: str
    decision: Literal["allow", "deny", "ask", "revoke"]


def _check(request: Request, sid: str):
    if not local_ui(request) or request.headers.get("x-cua-session") != sid:
        raise HTTPException(403, "仅限本机会话界面。")
    try:
        if root_session(sid) == sid:
            return access()
    except Blocked:
        pass
    raise HTTPException(403, "仅限本机可写根会话。")


def _require_idle_ui(sid: str, decision: str) -> None:
    # A running agent must not grant itself via a loopback shell request.
    # Explicit denial and removal of a session grant remain immediate.
    if decision in ("deny", "revoke", "cancel"):
        return
    if not ui_attached(sid):
        raise HTTPException(403, "请在本机关联会话中授权。")
    if family_running(sid):
        raise HTTPException(409, "请等待当前会话及委派任务结束后再授权。")


@router.post("/api/sessions/{session_id}/cua-access/list")
async def list_access(request: Request, session_id: str) -> dict:
    store = _check(request, session_id)
    return _view(store, session_id)


def _view(store, sid):
    result = store.view(sid)
    if cua_wait.parked(sid) and (wait := cua_wait.waiting.get(sid)):
        result["pending"] = [wait.view()]
        result["wait_id"] = wait.token
        result["busy"] = family_running(sid)
    return result


async def _answer_wait(store, sid, body, wait):
    from ..stream.resume import _pending_interrupt_values, _rebuild_config, _spawn_resume_task

    session = shared._SESSIONS.get(sid)
    if not session:
        raise Stale
    config = _rebuild_config(session)
    graph = session["graph"]

    def check():
        if (
            not cua_wait.parked(sid)
            or cua_wait.waiting.get(sid) is not wait
            or wait.request_id != body.request_id
            or shared._SESSIONS.get(sid) is not session
            or session.get("graph") is not graph
            or shared._turn_lock(sid).locked()
            or _pending_interrupt_values(graph, config)
            != [{"kind": cua_wait.KIND, "token": wait.token}]
        ):
            raise Stale
        _require_idle_ui(sid, body.decision)

    check()
    if body.decision in ("deny", "cancel"):
        cua_wait.cancel(sid)
        return _view(store, sid)
    if body.decision != "recheck" and (wait.host is not None) != (body.decision == "takeover"):
        raise Stale
    control = None
    try:
        if body.decision == "takeover":
            control = await wait.verify_control()
        else:
            await wait.verify()
    except Exception as exc:
        # A temporarily absent native receipt is not a stop request. Keep the
        # original interrupt intact. Never resend the user's action or fall
        # back to a different tab. Log codes only, not URLs or request IDs.
        keep = isinstance(exc, cua_wait.ControlNeeded) and wait.host is not None
        reason = type(exc).__name__
        if isinstance(exc, Stale) and exc.args and exc.args[0] in (
            "authority", "grant", "socket", "receipt", "route", "host", "denied",
        ):
            reason = exc.args[0]
        _log.warning("browser_control_verify session=%s turn=%s reason=%s retained=%s",
                     sid, wait.turn, reason, keep)
        if cua_wait.waiting.get(sid) is wait and wait.request_id == body.request_id:
            if keep:
                check()
                wait.renew()
                return _view(store, sid)
            cua_wait.cancel(sid)
        raise Stale from None
    check()
    if body.decision == "recheck":
        wait.renew()
        return _view(store, sid)
    if wait.view()["expired"] or store is not access():
        raise Stale
    if control is not None:
        wait.control = control
        wait.host.remember_turn(sid, wait.turn)
        wait.host.approved_control = (sid, *control)
    else:
        store.grant_missing(sid, wait.grant, wait.missing, body.decision)
    wait.granted()
    shared._PENDING_RESUME.remove(sid)
    shared._PENDING_KIND.pop(sid)
    shared._RUNNING_TURNS[sid] = wait.turn
    config["configurable"].update(_ui_turn_id=wait.turn, usage_source="chat")
    _spawn_resume_task(sid, {"cua_receipt": wait.receipt}, config)
    return _view(store, sid)


@router.post("/api/sessions/{session_id}/cua-access/decide")
async def decide_access(request: Request, session_id: str, body: Answer) -> dict:
    store = _check(request, session_id)
    _require_idle_ui(session_id, body.decision)
    try:
        if cua_wait.parked(session_id) and (wait := cua_wait.waiting.get(session_id)):
            return await _answer_wait(store, session_id, body, wait)
        if body.decision in ("recheck", "cancel", "takeover"):
            raise Stale
        store.decide(session_id, body.request_id, body.decision)
    except Stale:
        raise HTTPException(409, "请求已失效，请刷新。") from None
    return _view(store, session_id)


@router.post("/api/sessions/{session_id}/cua-access/manage")
async def manage_access(request: Request, session_id: str, body: Change) -> dict:
    store = _check(request, session_id)
    _require_idle_ui(session_id, body.decision)
    try:
        store.manage(session_id, body.resource, body.generation, body.decision)
    except Stale:
        raise HTTPException(409, "授权已变化，请刷新。") from None
    return _view(store, session_id)


class BrowserPreferenceChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    backend: routing.Backend
    reveal: bool
    background: bool
    share_login: bool
    auto_control: bool | None = None
    revision: str


@router.post("/api/sessions/{session_id}/browser-preferences")
async def browser_preferences(
    request: Request, session_id: str, body: BrowserPreferenceChange | None = None
) -> dict:
    _check(request, session_id)
    try:
        if body is None:
            return routing.describe(session_id)
        _require_idle_ui(session_id, "select")
        if cua_wait.parked(session_id) or session_id in shared._PENDING_RESUME:
            raise HTTPException(409, "请先处理等待中的任务。")
        return routing.update(
            session_id, body.revision, body.backend, body.reveal,
            background=body.background, share_login=body.share_login, auto_control=body.auto_control,
        )
    except Stale:
        raise HTTPException(409, "会话浏览器设置已变化，请刷新。") from None
    except Blocked as exc:
        raise HTTPException(409, str(exc)) from None


class DesktopCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    command: Literal[
        "status", "enable", "select", "authorize", "execute", "stop", "takeover", "revoke"
    ]
    backend: Literal["native", "dsh"] | None = None
    generation: str = ""
    pid: int | None = None
    allow_launch: bool = False
    window: str = ""
    operation: Literal["observe", "scroll_down"] | None = None


@router.post("/api/sessions/{session_id}/computer-use")
async def desktop_command(request: Request, session_id: str, body: DesktopCommand) -> dict:
    from ...desktop_cua import control

    _check(request, session_id)
    if body.command not in ("status", "stop", "takeover", "revoke"):
        _require_idle_ui(session_id, "allow")
    return await control(session_id, body)
