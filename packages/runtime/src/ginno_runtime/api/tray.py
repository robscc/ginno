"""Lightweight tray-panel session query.

The desktop Rune panel only needs the newest 12 active sessions and seven
fields per row.  It used to pull the whole ``/api/sessions`` list (which also
carries tags, unread decorations, MCP/env state and large fields) and filter
it in the shell.  This endpoint owns that filter/sort/take so the wire stays
small while keeping the exact semantics the panel relied on:

* drop archived rows and rows with an empty id;
* newest ``updated`` first (Python's stable sort, ties keep index order);
* at most ``limit`` rows (default and ceiling 12);
* only id/title/type/model/agent_id/updated/schedule_run_id are returned.

``/api/sessions`` itself is untouched — the sidebar still needs every row.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query

from .. import server_shared
from ..session_meta import _find_meta, _session_meta_list
from .badge import running_session_ids, running_tasks

router = APIRouter()

TRAY_SESSION_LIMIT = 12
_TRAY_FIELDS = (
    "id",
    "title",
    "type",
    "model",
    "agent_id",
    "updated",
    "schedule_run_id",
)


def tray_sessions(slug: str, limit: int = TRAY_SESSION_LIMIT) -> list[dict]:
    """Pure projection used by the endpoint and unit tests."""
    limit = max(1, min(int(limit or TRAY_SESSION_LIMIT), TRAY_SESSION_LIMIT))
    on_disk = _session_meta_list(slug)
    rows = on_disk if on_disk else [
        s for s in server_shared._SESSIONS.values() if s.get("project_slug") == slug
    ]
    active = [
        r for r in rows if not r.get("archived") and str(r.get("id") or "").strip()
    ]
    active.sort(key=lambda r: r.get("updated") or 0, reverse=True)
    out: list[dict] = []
    for r in active[:limit]:
        row = {k: r.get(k) for k in _TRAY_FIELDS}
        row["id"] = str(row["id"])
        row["title"] = str(row.get("title") or "")
        row["type"] = str(row.get("type") or "")
        row["model"] = str(row.get("model") or "")
        row["updated"] = float(row.get("updated") or 0)
        out.append(row)
    return out


@router.get("/api/tray/sessions")
async def get_tray_sessions(
    project_slug: str | None = None,
    limit: int = Query(TRAY_SESSION_LIMIT, ge=1, le=TRAY_SESSION_LIMIT),
) -> dict:
    slug = project_slug or "default"
    return {
        "ok": True,
        "sessions": tray_sessions(slug, limit),
        "limit": TRAY_SESSION_LIMIT,
    }


def _session_row(sid: str, side_only: set[str]) -> dict:
    try:
        # The in-memory graph may lack the replay target, or still have a
        # pre-rename title. Use indexed metadata even outside Recent's 12 rows.
        saved = _find_meta(sid)
        meta = saved[0] if saved else server_shared._SESSIONS.get(sid, {})
    except Exception:  # Missing labels cannot change the number of active rows.
        meta = {}
    kind = "side_question" if sid in side_only else str(meta.get("type") or "main")
    row = {"id": sid, "title": str(meta.get("title") or ""), "kind": kind}
    if kind == "scheduled" and meta.get("schedule_run_id"):
        row["schedule_run_id"] = meta["schedule_run_id"]
    return row


@router.get("/api/tray/running")
async def get_tray_running() -> dict:
    """Match the menu bar. Keep command arguments, session bodies and
    subagent instructions out of the tray feed.
    """
    side_only: set[str] = set()
    active = running_session_ids(side_only=side_only)
    waiting = sorted(server_shared._PENDING_RESUME)
    # Newest turns first, with an ID tie-breaker for stable button positions.
    ordered = sorted(active, key=lambda sid: (-server_shared._RUNNING_TURNS_AT.get(sid, 0), sid))
    tasks = [{"id": rec["id"], "title": str(rec.get("title") or "")}
             for rec in running_tasks() if rec.get("id")]
    # Freeze membership before yielding. Disk-backed label lookups stay off
    # the event loop, even with many workers across projects.
    rows = await asyncio.to_thread(lambda: [_session_row(sid, side_only) for sid in ordered + waiting])
    return {
        "ok": True,
        "sessions": rows[:len(ordered)],
        "waiting": rows[len(ordered):],
        "tasks": tasks,
        "count": len(active) + len(tasks),
    }
