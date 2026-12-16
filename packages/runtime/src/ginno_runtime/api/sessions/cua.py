"""Local UI only. POST also for listing so same-origin webviews send Origin."""

from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict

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


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    decision: Literal["allow", "deny", "session"]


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
    if decision in ("deny", "revoke"):
        return
    if not ui_attached(sid):
        raise HTTPException(403, "请在本机关联会话中授权。")
    if family_running(sid):
        raise HTTPException(409, "请等待当前会话及委派任务结束后再授权。")


@router.post("/api/sessions/{session_id}/cua-access/list")
async def list_access(request: Request, session_id: str) -> dict:
    return _check(request, session_id).view(session_id)


@router.post("/api/sessions/{session_id}/cua-access/decide")
async def decide_access(request: Request, session_id: str, body: Answer) -> dict:
    store = _check(request, session_id)
    _require_idle_ui(session_id, body.decision)
    try:
        store.decide(session_id, body.request_id, body.decision)
    except Stale:
        raise HTTPException(409, "请求已失效，请刷新。") from None
    return store.view(session_id)


@router.post("/api/sessions/{session_id}/cua-access/manage")
async def manage_access(request: Request, session_id: str, body: Change) -> dict:
    store = _check(request, session_id)
    _require_idle_ui(session_id, body.decision)
    try:
        store.manage(session_id, body.resource, body.generation, body.decision)
    except Stale:
        raise HTTPException(409, "授权已变化，请刷新。") from None
    return store.view(session_id)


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
