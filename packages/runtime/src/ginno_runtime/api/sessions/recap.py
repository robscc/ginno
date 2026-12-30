"""Session recap endpoints (on-demand + cached read).

``GET /api/sessions/{id}/recap`` returns the cached recap (no model call).
``POST /api/sessions/{id}/recap`` generates a recap via
:mod:`ginno_runtime.recap`; body ``{"trigger": "manual" | "auto"}``. Model or
IO failures are reported in ``outcome`` / ``ok`` with HTTP 200 so the chat
flow never sees an exception for a recap request.
"""

from __future__ import annotations

from fastapi import HTTPException

from ._base import router


def _meta_or_404(session_id: str) -> dict:
    from ...session_meta import _find_meta

    found = _find_meta(session_id)
    if not found:
        raise HTTPException(status_code=404, detail={"ok": False, "error": "unknown session"})
    return found[0]


def _cached(meta: dict) -> dict | None:
    recap = meta.get("recap")
    return recap if isinstance(recap, dict) and recap.get("summary") else None


@router.get("/api/sessions/{session_id}/recap")
async def get_session_recap(session_id: str) -> dict:
    return {"ok": True, "recap": _cached(_meta_or_404(session_id))}


@router.post("/api/sessions/{session_id}/recap")
async def generate_session_recap(session_id: str, body: dict | None = None) -> dict:
    from ...recap import generate_recap

    trigger = str((body or {}).get("trigger") or "manual")
    if trigger not in ("manual", "auto"):
        raise HTTPException(
            status_code=422,
            detail={"ok": False, "error": "trigger must be 'manual' or 'auto'"},
        )
    _meta_or_404(session_id)
    return await generate_recap(session_id, trigger)
