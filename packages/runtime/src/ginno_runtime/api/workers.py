"""Worker 花名册 HTTP 面 — 刷新/清理的最小后端契约（2026-12-20 注册表状态回收）。

* ``GET  /api/workers``          → ``{ok, rows, counts}``：``list_worker_rows``
  的行（``status`` 含第七态 ``stale``，行带 ``last_hb``），``counts`` 按状态计数。
* ``POST /api/workers/refresh``  → 立即跑一次定期检查（活性复核 + 对执行器已
  退出者强制终态），回 ``{ok, checked, alive, stale, forced, rows, counts}``。
* ``POST /api/workers/clear``    → ``{"session_id": <id>}`` 清理指定 stale
  worker，或空体清全部当前 stale：``{ok, cleared: [id…], failed: [{session_id,
  error, status?}]}``。活着的 / 不存在的 / 非 stale 的进 ``failed``。

只做参数解析与 JSON 包装——语义全在 ``worker_bus.liveness``，P2 任务中心 /
作战室集成直接复用同一组 Python 函数。前端展示（stale 文案、失联标记）
留给后续 PR；本 PR 只钉后端契约。
"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from ..worker_bus import clear_stale_workers, list_worker_rows, refresh_workers

router = APIRouter()


class ClearRequest(BaseModel):
    session_id: str | None = None


def _counts(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in rows:
        key = str(r.get("status") or "")
        counts[key] = counts.get(key, 0) + 1
    return counts


@router.get("/api/workers")
async def list_workers(
    limit: int = 50,
    status: str = "",
    query: str = "",
    type_filter: str = "",
) -> dict:
    rows = list_worker_rows(
        None, query=query, type_filter=type_filter, status_filter=status, limit=limit,
    )
    return {"ok": True, "rows": rows, "counts": _counts(rows)}


@router.post("/api/workers/refresh")
async def refresh() -> dict:
    result = await refresh_workers()
    return {**result, "counts": _counts(result["rows"])}


@router.post("/api/workers/clear")
async def clear(req: ClearRequest | None = None) -> dict:
    sid = (req.session_id or "").strip() if req is not None else ""
    return await clear_stale_workers(sid or None)
