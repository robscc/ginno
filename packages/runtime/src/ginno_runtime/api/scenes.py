"""External session scenes: discovery and code download (session-scene protocol v1).

Only two read-only endpoints. The code is served as ``text/plain`` so the
webview stores it as a string and runs it in its sandboxed worker; nothing
here executes or evaluates a scene.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Response

from .. import scenes

router = APIRouter()

_CODE_HEADERS = {"Cache-Control": "no-store"}


@router.get("/api/scenes")
async def list_external_scenes() -> dict:
    """Scenes found under ``$GINNO_HOME/scenes``; invalid ones are skipped."""
    found, _skipped = scenes.scan_scenes()
    return {"scenes": found}


@router.get("/api/scenes/{scene_id}/code")
async def external_scene_code(scene_id: str) -> Response:
    """The scene's ``scene.mjs``. 404 for anything that does not list."""
    try:
        code = scenes.read_scene_code(scene_id)
    except scenes.SceneError as error:
        raise HTTPException(status_code=404, detail=error.reason) from None
    return Response(content=code, media_type="text/plain; charset=utf-8", headers=_CODE_HEADERS)
