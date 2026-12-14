"""External session scenes: discovery, code download and the scene gallery.

The read side is unchanged: code is served as ``text/plain`` so the webview
stores it as a string and runs it in its sandboxed worker. The gallery side
installs, updates and uninstalls scenes under ``$GINNO_HOME/scenes``; nothing
here executes or evaluates a scene either — see ``scene_gallery``.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Response

from .. import scenes
from ..scene_gallery import GalleryError, InstallRequest, gallery

router = APIRouter()

_CODE_HEADERS = {"Cache-Control": "no-store"}
_PREVIEW_HEADERS = {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"}


def _problem(error: GalleryError) -> HTTPException:
    return HTTPException(status_code=error.status, detail={"code": error.code, "message": error.message})


@router.get("/api/scenes")
async def list_external_scenes() -> dict:
    """Scenes found under ``$GINNO_HOME/scenes``; invalid ones are skipped."""
    return gallery().list_scenes()


@router.get("/api/scenes/{scene_id}/code")
async def external_scene_code(scene_id: str) -> Response:
    """The scene's ``scene.mjs``. 404 for anything that does not list."""
    try:
        code = scenes.read_scene_code(scene_id)
    except scenes.SceneError as error:
        raise HTTPException(status_code=404, detail=error.reason) from None
    return Response(content=code, media_type="text/plain; charset=utf-8", headers=_CODE_HEADERS)


@router.get("/api/scenes/gallery")
async def scene_gallery(
    source: str | None = Query(default=None, max_length=512), refresh: bool = Query(default=False)
) -> dict:
    """What the gallery offers and how each item compares to what is installed."""
    try:
        return await gallery().view(source, refresh=refresh)
    except GalleryError as error:
        raise _problem(error) from None


@router.get("/api/scenes/gallery/{scene_id}/preview")
async def scene_gallery_preview(scene_id: str, source: str | None = Query(default=None, max_length=512)) -> Response:
    """A preview image from the gallery clone; only bitmap types are served."""
    try:
        data, media_type = await gallery().preview(scene_id, source)
    except GalleryError as error:
        raise _problem(error) from None
    return Response(content=data, media_type=media_type, headers=_PREVIEW_HEADERS)


@router.post("/api/scenes/installations", status_code=202)
async def install_scene(body: InstallRequest) -> dict:
    """Start an install or update. Poll ``GET /api/scenes/installations/{job_id}``."""
    try:
        return await gallery().install(body)
    except GalleryError as error:
        raise _problem(error) from None


@router.get("/api/scenes/installations/{job_id}")
async def scene_installation(job_id: str) -> dict:
    try:
        return gallery().job(job_id)
    except GalleryError as error:
        raise _problem(error) from None


@router.delete("/api/scenes/installations/{job_id}")
async def cancel_scene_installation(job_id: str) -> dict:
    """Cancel a running job. A job already moving files finishes and reports that."""
    try:
        return await gallery().cancel(job_id)
    except GalleryError as error:
        raise _problem(error) from None


@router.delete("/api/scenes/{scene_id}")
async def uninstall_scene(scene_id: str) -> dict:
    """Remove an external scene directory and its install record."""
    try:
        return await gallery().uninstall(scene_id)
    except GalleryError as error:
        raise _problem(error) from None
