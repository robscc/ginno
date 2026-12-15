"""Explicit, generation-bound cleanup. Turn completion never stops long-lived tasks."""
from fastapi import HTTPException, Request

from ... import held_resources as held
from ... import server_shared as shared
from ...session_meta import _find_meta
from ...session_sync.authority import readonly_reason
from ._base import router


def _local_session(request: Request, session_id: str) -> None:
    # In addition to the application's OriginGuard, disallow remote clients and extensions.
    if (not request.client or request.client.host not in {"127.0.0.1", "::1"}
            or request.headers.get("origin", "").startswith("chrome-extension://")):
        raise HTTPException(403, "仅可在本机应用中管理会话资源。")
    if not _find_meta(session_id):
        raise HTTPException(404, "会话不存在。")


@router.get("/api/sessions/{session_id}/resources")
async def session_resources(request: Request, session_id: str) -> list[held.ResourceStatus]:
    _local_session(request, session_id)
    return held.resources(session_id)


@router.post("/api/sessions/{session_id}/resources/release")
async def release_resource(request: Request, session_id: str, body: held.ResourceAction) -> held.ResourceStatus:
    _local_session(request, session_id)
    if readonly_reason(session_id):
        raise HTTPException(403, "当前设备对该会话只有读取权限。")
    try:
        lease = held.resolve(session_id, body)
        if body.kind == "shell":
            return await lease.release(body.action)
        lock = shared._turn_lock(session_id)
        task = shared._TURN_TASKS.get(session_id)
        if (lock.locked() or shared.turn_gate_busy(session_id) or session_id in shared._MANAGED_TURNS
                or session_id in shared._COMPACTING or (task and not task.done())):
            raise HTTPException(409, "会话正在执行，请等当前操作结束再释放。")
        async with lock:
            return await lease.release(body.action)
    except held.Conflict as exc:
        raise HTTPException(409, str(exc)) from None
