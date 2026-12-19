"""Private-memory management for one agent (agent-product-review 技术方案 §3).

    GET    /api/agents/{id}/memories                 分页列出私有条目（含旧文件标记）
    POST   /api/agents/{id}/memories                 新建条目（服务端生成 id）
    PATCH  /api/agents/{id}/memories/{entry}         If-Match 版本，冲突 409
    DELETE /api/agents/{id}/memories/{entry}         软删除（墓碑，不复活）
    POST   /api/agents/{id}/memories/{entry}/share   显式分享到全局 MEMORY.md
    POST   /api/agents/{id}/memories/{entry}/import  旧文件显式导入为受管条目
    GET    /api/agents/{id}/drafts                   提炼待审池
    POST   /api/agents/{id}/drafts                   从私有池生成待审草稿
    POST   /api/agents/{id}/drafts/{draft}/accept|reject   accept 必须带人工改写后的 content
    GET    /api/sessions/{sid}/memory-usage          本轮真实入选清单与截断原因

跨范围资源统一 404（不泄露存在性）。错误体为结构化 ``{code, message, ...}``。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Response

from ..agents import registry as agents_reg
from ..memory.agent_drafts import accept_agent_draft, build_agent_draft, list_agent_drafts, reject_agent_draft
from ..memory.inject import compute_manifest, last_manifest
from ..memory.pool import read_pool
from ..memory.store import MemoryStoreError, MemoryStore, agent_store, valid_agent_id

router = APIRouter()


async def _notify(draft: bool) -> None:
    from .memory import _notify_memory_changed

    await _notify_memory_changed(draft=draft)


def _store(agent_id: str) -> MemoryStore:
    if not valid_agent_id(agent_id) or agents_reg.get_agent(agent_id) is None:
        raise HTTPException(status_code=404, detail={"code": "agent_not_found", "message": "agent not found"})
    return agent_store(agent_id)


def _if_match(if_match: str | None) -> int | None:
    if not if_match:
        return None
    raw = if_match.strip().removeprefix("W/").strip('"')
    try:
        return int(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail={"code": "invalid_if_match", "message": "If-Match must be a revision"}) from None


def _etag(store: MemoryStore, agent_id: str) -> str:
    """列表 ETag 覆盖响应里的全部可变字段：条目版本 **和** 私有池样本数。
    只用 store.revision 会让「只写了池、没改条目」的列表被浏览器 304 复用成旧值。"""
    return f'"a-{agent_id}-{store.revision}-{len(read_pool(agent_id))}"'


def _run(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except MemoryStoreError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.payload()) from None


def _rows_with_state(store: MemoryStore, entries: list) -> list[dict]:
    """管理页列表行 = 条目字段 + **真实** P1 状态（kind / state / reason / reason_ref / sources）。

    归档 / 被取代的条目照样列出（可恢复），但带真实 state，不显示成默认生效；
    侧车表整批加载一次（不逐条读文件）。侧车读不出时退回条目自身字段（不伪造状态）。"""
    try:
        from ..memory.p1_core import _load_entries, fact_of

        records = _load_entries(store)
    except Exception:  # noqa: BLE001
        return [e.to_dict() for e in entries]
    return [fact_of(store, e, records).to_dict() for e in entries]


@router.get("/api/agents/{agent_id}/memories")
def list_memories(
    agent_id: str, response: Response, limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
    if_none_match: str | None = Header(default=None),
) -> dict:
    store = _store(agent_id)
    rows = _rows_with_state(store, store.entries())
    pool_entries = len(read_pool(agent_id))
    etag = f'"a-{agent_id}-{store.revision}-{pool_entries}"'
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"  # 每次重验证；304 只在 ETag 真未变时
    if if_none_match and etag in [t.strip() for t in if_none_match.split(",")]:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return {"ok": True, "agent_id": agent_id, "revision": store.revision, "total": len(rows),
            "entries": rows[offset : offset + limit], "pool_entries": pool_entries}


@router.post("/api/agents/{agent_id}/memories")
def create_memory(agent_id: str, data: dict, response: Response) -> dict:
    store = _store(agent_id)
    body = data or {}
    source = body.get("source_session")
    if source is not None and not isinstance(source, str):
        raise HTTPException(status_code=422, detail={"code": "invalid_source_session", "message": "source_session must be a string"})
    entry = _run(store.create, str(body.get("text") or ""), source_session=source or None,
                 turn_id=(str(body["turn_id"]) if body.get("turn_id") else None), actor="user",
                 pinned=bool(body.get("pinned")))
    response.headers["ETag"] = _etag(store, agent_id)
    return {"ok": True, "entry": entry.to_dict()}


@router.patch("/api/agents/{agent_id}/memories/{entry_id}")
def update_memory(agent_id: str, entry_id: str, data: dict, response: Response, if_match: str | None = Header(default=None)) -> dict:
    store = _store(agent_id)
    body = data or {}
    if not body:
        raise HTTPException(status_code=422, detail={"code": "empty_patch", "message": "nothing to update"})
    entry = _run(store.update, entry_id, text=str(body["text"]) if "text" in body else None,
                 pinned=bool(body["pinned"]) if "pinned" in body else None, expected_revision=_if_match(if_match))
    response.headers["ETag"] = _etag(store, agent_id)
    return {"ok": True, "entry": entry.to_dict()}


@router.delete("/api/agents/{agent_id}/memories/{entry_id}")
def delete_memory(agent_id: str, entry_id: str, response: Response, if_match: str | None = Header(default=None)) -> dict:
    store = _store(agent_id)
    _run(store.delete, entry_id, expected_revision=_if_match(if_match))
    response.headers["ETag"] = _etag(store, agent_id)
    return {"ok": True, "deleted": entry_id}


@router.post("/api/agents/{agent_id}/memories/{entry_id}/share")
def share_memory(agent_id: str, entry_id: str, data: dict | None = None, if_match: str | None = Header(default=None)) -> dict:
    store = _store(agent_id)
    if not (data or {}).get("confirm"):
        raise HTTPException(status_code=400, detail={"code": "confirm_required", "message": "share requires confirm:true"})
    return {"ok": True, **_run(store.share_to_global, entry_id, expected_revision=_if_match(if_match))}


@router.post("/api/agents/{agent_id}/memories/{entry_id}/import")
def import_memory(agent_id: str, entry_id: str) -> dict:
    entry = _run(_store(agent_id).import_legacy, entry_id)
    return {"ok": True, "entry": entry.to_dict()}


@router.get("/api/agents/{agent_id}/drafts")
def list_drafts(agent_id: str, status: str | None = None, limit: int = Query(default=50, ge=1, le=200)) -> dict:
    _store(agent_id)
    return {"ok": True, "drafts": list_agent_drafts(agent_id, status=status, limit=limit)}


@router.post("/api/agents/{agent_id}/drafts")
async def create_draft(agent_id: str) -> dict:
    _store(agent_id)
    result = build_agent_draft(agent_id)
    if result.get("draft"):
        await _notify(draft=True)
    return result


@router.post("/api/agents/{agent_id}/drafts/{draft_id}/accept")
async def accept_draft(agent_id: str, draft_id: str, data: dict | None = None) -> dict:
    _store(agent_id)
    body = data or {}
    result = accept_agent_draft(agent_id, draft_id, content=body.get("content"), force=bool(body.get("force")))
    if result.get("ok"):
        await _notify(draft=False)
    if result.get("error") == "content_required":
        # 草稿正文是样本原文投影（审阅用）；接受必须带人工改写后的 content。
        raise HTTPException(status_code=400, detail={"code": "content_required",
                                                     "message": "accept requires the reviewed memory text"})
    if not result.get("ok") and result.get("error") == "memory_changed":
        raise HTTPException(status_code=409, detail={"code": "memory_changed", "retryable": True,
                                                     "current_revision": result.get("current_revision")})
    return result


@router.post("/api/agents/{agent_id}/drafts/{draft_id}/reject")
async def reject_draft(agent_id: str, draft_id: str) -> dict:
    _store(agent_id)
    result = reject_agent_draft(agent_id, draft_id)
    if result.get("ok"):
        await _notify(draft=False)
    return result


@router.get("/api/sessions/{session_id}/memory-usage")
def session_memory_usage(session_id: str) -> dict[str, Any]:
    """What memory actually rode this session's last turn (and what was left out)."""
    from ..memory.scope import resolve_scope

    scope = resolve_scope(session_id)
    manifest = last_manifest(session_id)
    if manifest is None:
        manifest = compute_manifest(scope)
    return {"ok": True, "session_id": session_id, "scope": scope.to_dict(), **manifest}
