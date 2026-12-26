"""REST：后台任务中心（background-tasks-design.md §6.2/§7）。

只读 + stop/remove（评审决策 3：不开 POST /api/tasks——任务只能由 agent 的
bg_run 发起）。任务中心与聊天 TaskCard 均以轮询消费本接口（WS 是
per-session 的，任务天然跨 session，1–2s 轮询足够）。
"""

from __future__ import annotations

import logging

from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from ..tasks import get_registry
from ..tasks import origin as task_origin
from ..tasks import store as task_store
from . import config as config_api

_log = logging.getLogger("ginno.api.tasks")

router = APIRouter()


def _task_or_404(task_id: str) -> dict:
    """活任务（registry 内存）优先；终态/重启前历史任务回落 index。

    回放聊天里的 TaskCard 会轮询此端点——任务在 sidecar 重启后不在内存
    （startup 只加载 running），但 index 里有最终记录（interrupted/
    finished），必须能查，否则整张卡 404（2026-10-29 实录）。"""
    # 经 registry.lookup：与列表共用同一条历史来源补全——详情先于列表
    # 被访问时 origin 字段也与列表一致（P13 §8.2）。
    rec = get_registry().lookup(task_id)
    if rec is None:
        raise HTTPException(
            404, detail={"ok": False, "error": f"unknown task: {task_id}"}
        )
    return rec


DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 500


def _source_session_view(record: dict, cache: dict[str, dict | None]) -> dict | None:
    """来源会话的最小展示视图（任务中心「哪个 session 发起的 · 点击跳过去」）。

    与 ``origin``（发起身份：角色/团队）分开，不往 origin 视图塞会话标题
    （P13 契约：origin 视图不含源会话标题）。这里只返回 title/available/
    archived 三个展示位——任务中心本来就能看到 ``origin_session`` 原始 id，
    展示标题不扩大权限面；不返回路径/日志。

    同一页内按 distinct session id 缓存，``_find_meta`` 逐个查（
    ``_session_meta_list`` 有 mtime 缓存）。会话已删 → available=False，
    前端灰显不可点；历史记录 origin_session 为空 → None。
    """
    sid = record.get("origin_session")
    if not sid:
        return None
    key = str(sid)
    if key not in cache:
        try:
            from ..session_meta import _find_meta

            found = _find_meta(key)
        except Exception:  # noqa: BLE001 — 坏索引不拖垮任务列表
            found = None
        if found is None:
            cache[key] = {
                "id": key,
                "title": "",
                "available": False,
                "archived": False,
            }
        else:
            meta = (found[0] or {})
            cache[key] = {
                "id": key,
                "title": str(meta.get("title") or ""),
                "available": True,
                "archived": bool(meta.get("archived")),
            }
    view = cache[key]
    return dict(view) if view is not None else None


def _terminal(status: str | None) -> bool:
    return bool(status) and status != task_store.STATUS_RUNNING


def _matches(
    rec: dict, *, agent_id: str | None, team_id: str | None, status: str | None, kind: str | None = None
) -> bool:
    """发起身份/状态筛选：与既有状态分组、排序取交集（只过滤，不重排）。"""
    if agent_id and rec.get("origin_agent_id") != agent_id:
        return False
    if team_id and rec.get("origin_team_id") != team_id:
        return False
    if kind and (rec.get("origin_kind") or task_origin.KIND_UNKNOWN) != kind:
        return False
    if status == "running" and _terminal(rec.get("status")):
        return False
    if status == "done" and not _terminal(rec.get("status")):
        return False
    return True


@router.get("/api/tasks")
async def list_tasks_endpoint(
    agent_id: str | None = Query(default=None, max_length=128),
    team_id: str | None = Query(default=None, max_length=128),
    status: str | None = Query(default=None, pattern="^(running|done)$"),
    kind: str | None = Query(default=None, pattern="^(agent|member|team|system|unknown)$"),
    offset: int | None = Query(default=None, ge=0),
    limit: int | None = Query(default=None, ge=1, le=MAX_PAGE_SIZE),
) -> list[dict] | dict:
    """后台任务列表（running 置顶、新在前）——任务中心与侧栏计数共用。

    * 不带任何参数：历史形状（裸数组，全部任务）——侧栏全局运行数仍按
      此口径，不受任务中心的筛选影响（P13-02）。
    * 带 ``agent_id`` / ``team_id`` / ``kind`` / ``status`` / ``offset`` / ``limit``：
      服务端**先筛选再分页**，返回 ``{ok, tasks, total, all_total, offset,
      limit, running_total, origins}``；``running_total`` 与 ``origins``（发起身份
      分组计数）恒为全局口径。每行附 ``origin`` 标签视图（只含角色/团队
      名称与状态标记，不含路径、日志或源会话标题）与独立的 ``source_session``
      展示视图（id/title/available/archived，供任务中心展示来源会话并跳转）。
    """
    items = get_registry().list()
    paged = any(v is not None for v in (agent_id, team_id, status, kind, offset, limit))
    if not paged:
        return items
    catalog = task_origin.OriginCatalog()
    matched = [
        r for r in items
        if _matches(r, agent_id=agent_id, team_id=team_id, status=status, kind=kind)
    ]
    off = offset or 0
    lim = limit or DEFAULT_PAGE_SIZE
    session_cache: dict[str, dict | None] = {}
    page = [
        {
            **r,
            "origin": catalog.view(r),
            "source_session": _source_session_view(r, session_cache),
        }
        for r in matched[off : off + lim]
    ]
    return {
        "ok": True,
        "tasks": page,
        "total": len(matched),
        "all_total": len(items),
        "offset": off,
        "limit": lim,
        "running_total": sum(1 for r in items if not _terminal(r.get("status"))),
        "origins": task_origin.facets(items, catalog),
    }


@router.get("/api/tasks/{task_id}")
async def get_task_endpoint(task_id: str) -> dict:
    rec = _task_or_404(task_id)
    # TaskCard 对运行中任务 1–2s 轮询本端点：无身份字段（系统/未知）的记录
    # 不去读 agents/teams 目录。
    if rec.get("origin_agent_id") or rec.get("origin_team_id"):
        origin_view = task_origin.OriginCatalog().view(rec)
    else:
        origin_view = task_origin.view(rec, {}, {}, None)
    return {**rec, "origin": origin_view, "source_session": _source_session_view(rec, {})}


@router.get("/api/tasks/{task_id}/logs")
async def task_logs_endpoint(
    task_id: str,
    tail: int = 200,
    offset: int = -1,
) -> dict:
    """Log view for the task center. ``offset`` = line count the client has
    (follow mode: returns only new lines); -1 → plain ``tail`` read."""
    rec = _task_or_404(task_id)
    if offset >= 0:
        lines, total = task_store.read_log(task_id, offset_line=offset)
        return {"status": rec.get("status"), "lines": lines, "total": total}
    if tail > 0:
        lines = task_store.read_log_tail(task_id, tail)
        total = len(task_store.read_log(task_id)[0])
        return {"status": rec.get("status"), "lines": lines, "total": total}
    lines, total = task_store.read_log(task_id)
    return {"status": rec.get("status"), "lines": lines, "total": total}


@router.post("/api/tasks/{task_id}/stop")
async def stop_task_endpoint(task_id: str) -> dict:
    rec = _task_or_404(task_id)
    try:
        rec = get_registry().stop(task_id)
    except KeyError:
        # index-only（重启后历史任务）：本就没有活进程可停，原样返回。
        pass
    return {"ok": True, "task": rec}


@router.delete("/api/tasks/{task_id}")
async def delete_task_endpoint(task_id: str) -> dict:
    _task_or_404(task_id)
    try:
        get_registry().remove(task_id)
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/api/tasks/shell-handoff/{session_id}/{call_id}")
async def get_shell_handoff(session_id: str, call_id: str) -> dict:
    from ..tools.shell_handoff import lookup

    from ..tools.shell_handoff import admissible

    handle = lookup(session_id, call_id)
    live = bool(handle and handle.task_id is None and handle.pid and not handle.finished.is_set())
    # ``admissible`` marks a build/test command that is running under supervision
    # but has not been registered by the user yet.
    return {"available": bool(handle and handle.task_id is None and handle.eligible()),
            "turn_id": handle.turn if handle else None, "task_id": handle.task_id if handle else None,
            "command": handle.command if live else None,
            "cwd": handle.cwd if live and admissible(handle.cwd, handle.command) else None}


class ShellHandoffAuthorize(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(min_length=1, max_length=512)


@router.post("/api/tasks/shell-handoff/{session_id}/{call_id}/authorize")
async def authorize_shell_handoff(session_id: str, call_id: str, body: ShellHandoffAuthorize, turn_id: str):
    """Register the running command for its directory after an explicit user confirmation."""
    from ..tools.shell_handoff import admissible, lookup

    handle = lookup(session_id, call_id)
    cwd = handle.cwd if handle else None
    if (not handle or not cwd or handle.turn != turn_id or handle.task_id or handle.finished.is_set()
            or handle.command != body.command or not admissible(cwd, body.command)):
        raise HTTPException(409, detail="The original tool call can no longer be moved to the background")
    directory = str(Path(cwd).resolve())
    command = body.command

    def register(current: dict[str, list[str]]) -> dict[str, list[str]]:
        return {**current, directory: sorted([*current.get(directory, []), command])}

    saved = config_api.save_shell_handoff_commands(register, None)
    if saved == 500:
        raise HTTPException(503, detail="The registration could not be saved")
    if isinstance(saved, str):
        raise HTTPException(409, detail="Settings are corrupt; repair them in Settings before registering commands")
    if isinstance(saved, int):
        raise HTTPException(409, detail="The registration could not be saved")
    return {"ok": True, "command": command, "cwd": directory}


@router.post("/api/tasks/shell-handoff/{session_id}/{call_id}")
async def transfer_shell_handoff(session_id: str, call_id: str, turn_id: str) -> dict:
    from ..tools.shell_handoff import lookup

    handle = lookup(session_id, call_id)
    if not handle or handle.turn != turn_id:
        raise HTTPException(409, detail="The original tool call is no longer running")
    try:
        return {"ok": True, "task_id": handle.transfer()}
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, detail="The background task could not be saved") from exc
