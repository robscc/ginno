"""Session files management (Settings → 会话文件) endpoints.

Split out of ``api/files.py`` (pure structural move — no behavior change):
per-session file directory browsing, reveal, delete and orphan cleanup. The
parent module re-exports every helper/endpoint below and appends this router's
routes at the end of its own, so the historical namespace
(``ginno_runtime.api.files.X``, also re-exported by ``server``) and the route
order are unchanged.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool

from .. import artifacts as art_store
from .. import files as files_mod
from .. import paths
from ..session_meta import _session_meta_list

router = APIRouter()

# Session-files list scans every session directory (one live session can hold
# tens of thousands of files). Per-directory stats are cached briefly and the
# scan runs off the event loop so opening Settings → 会话文件 never freezes the
# runtime; mutations below invalidate the affected session's entry.
_DIR_STATS_TTL_S = 30.0
_DIR_STATS_CACHE: dict[str, tuple[float, int, int, float]] = {}


# ---- session files management (Settings → 会话文件) ----
def _session_file_guard(slug: str, session_id: str, sub: str | None) -> Path | None:
    """Resolve ``sub`` (a path relative to the session dir) and require it to
    stay inside ``sessions/<session_id>/``. Returns the resolved Path, or None
    if the session_id/sub is malformed or escapes the dir (path traversal)."""
    if not session_id or "/" in session_id or "\\" in session_id or ".." in session_id:
        return None
    base = paths.session_files_dir(slug, session_id).resolve()
    if not sub:
        return base
    target = (base / sub).resolve()
    try:
        if not target.is_relative_to(base):
            return None
    except ValueError:
        return None
    return target


def _is_orphaned_session(slug: str, session_id: str) -> bool:
    """True when the session no longer exists in the project's session index.

    Deletion of session files is restricted to orphaned sessions: an active
    session's files are "live" (in use by the conversation), so they can be
    browsed/revealed but not removed from Settings. Only once the session itself
    is deleted do its preserved files become cleanable.
    """
    if not session_id:
        return False
    return not any(m.get("id") == session_id for m in _session_meta_list(slug))


def _dir_stats_uncached(d: Path) -> tuple[int, int, float]:
    """(file_count, total_bytes, newest mtime) for a directory tree.

    Iterative ``os.scandir`` (one syscall per entry, no Path objects, symlinks
    not followed) — ~3x faster than ``Path.rglob`` on large session dirs.
    """
    n = 0
    size = 0
    mtime = 0.0
    stack = [str(d)]
    while stack:
        current = stack.pop()
        try:
            it = os.scandir(current)
        except OSError:
            continue
        with it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        n += 1
                        st = entry.stat(follow_symlinks=False)
                        size += st.st_size
                        if st.st_mtime > mtime:
                            mtime = st.st_mtime
                except OSError:
                    continue
    return n, size, mtime


def _dir_stats(
    d: Path, *, use_cache: bool = True, now: float | None = None
) -> tuple[int, int, float]:
    """Cached wrapper around :func:`_dir_stats_uncached` (TTL 30s)."""
    if not use_cache:
        return _dir_stats_uncached(d)
    key = str(d)
    now = time.monotonic() if now is None else now
    hit = _DIR_STATS_CACHE.get(key)
    if hit is not None and 0 <= now - hit[0] < _DIR_STATS_TTL_S:
        return hit[1], hit[2], hit[3]
    n, size, mtime = _dir_stats_uncached(d)
    _DIR_STATS_CACHE[key] = (now, n, size, mtime)
    return n, size, mtime


def _invalidate_session_dir_stats(slug: str, session_id: str) -> None:
    _DIR_STATS_CACHE.pop(str(paths.session_files_dir(slug, session_id)), None)


def _list_session_file_dirs() -> dict:
    """Sync body of ``GET /api/session-files/dirs`` (runs in a worker thread)."""
    out: list[dict] = []
    projects_root = paths.home() / "projects"
    if projects_root.is_dir():
        for proj in sorted(projects_root.iterdir()):
            if not proj.is_dir():
                continue
            slug = proj.name
            sessions_root = paths.project_sessions_dir(slug)
            if not sessions_root.is_dir():
                continue
            metas = {m.get("id"): m for m in _session_meta_list(slug)}
            for d in sorted(sessions_root.iterdir()):
                if not d.is_dir():  # skips _index.json and <sid>.json checkpoints
                    continue
                sid = d.name
                meta = metas.get(sid)
                n, size, mtime = _dir_stats(d)
                out.append(
                    {
                        "project_slug": slug,
                        "session_id": sid,
                        "title": (meta or {}).get("title"),
                        "orphaned": meta is None,
                        "dir": str(d),
                        "file_count": n,
                        "total_bytes": size,
                        "mtime": mtime,
                    }
                )
    out.sort(key=lambda x: x.get("mtime", 0), reverse=True)
    return {"ok": True, "sessions": out}


@router.get("/api/session-files/dirs")
async def list_session_file_dirs_endpoint() -> dict:
    """List every per-session files directory across all projects, including
    orphaned ones (session deleted but its files preserved)."""
    return await run_in_threadpool(_list_session_file_dirs)


@router.get("/api/session-files/list")
async def list_session_files_endpoint(
    project_slug: str = "default", session_id: str = "", sub: str | None = None
) -> dict:
    target = _session_file_guard(project_slug, session_id, sub)
    if target is None:
        return {"ok": False, "error": "invalid session or path"}
    if not target.is_dir():
        return {"ok": True, "path": str(target), "entries": []}
    entries = []
    for child in target.iterdir():
        if child.name.startswith("."):
            continue
        try:
            st = child.stat()
        except OSError:
            continue
        entries.append(
            {
                "name": child.name,
                "type": "dir" if child.is_dir() else "file",
                "size": st.st_size if child.is_file() else 0,
                "mtime": st.st_mtime,
            }
        )
    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
    base = paths.session_files_dir(project_slug, session_id).resolve()
    rel = str(target.relative_to(base)) if target != base else ""
    return {"ok": True, "path": rel, "entries": entries}


@router.post("/api/session-files/reveal")
async def reveal_session_file_endpoint(req: dict) -> dict:
    """Reveal a session file/dir in the OS file manager (Finder on macOS)."""
    import subprocess
    import sys

    slug = (req or {}).get("project_slug") or "default"
    sid = (req or {}).get("session_id") or ""
    sub = (req or {}).get("path") or ""
    target = _session_file_guard(slug, sid, sub)
    if target is None or not target.exists():
        return {"ok": False, "error": "File not found"}
    try:
        if sys.platform == "darwin":
            if target.is_dir():
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["open", "-R", str(target)])
        elif sys.platform.startswith("win"):
            subprocess.Popen(["explorer", f"/select,{target}"])
        else:
            subprocess.Popen(["xdg-open", str(target.parent)])
    except OSError as e:
        return {"ok": False, "error": f"Failed to open file manager: {e}"}
    return {"ok": True}


@router.delete("/api/session-files/file")
async def delete_session_file_endpoint(req: dict) -> dict:
    """Delete one file inside a session dir; also drops its registry entry and
    artifact panel row so the UI reflects the removal.

    Only files of an ORPHANED session (already deleted) can be removed — an
    active session's files are live and protected.
    """
    slug = (req or {}).get("project_slug") or "default"
    sid = (req or {}).get("session_id") or ""
    sub = (req or {}).get("path") or ""
    if not _is_orphaned_session(slug, sid):
        return {
            "ok": False,
            "error": "Only files of deleted sessions can be removed here; delete the session first",
        }
    target = _session_file_guard(slug, sid, sub)
    if target is None:
        return {"ok": False, "error": "invalid session or path"}
    if not target.is_file():
        return {"ok": False, "error": "File not found"}
    reg = files_mod.get_registry(slug)
    entry = reg.find_by_path(target)
    unregistered = False
    if entry is not None:
        art_id = entry.get("artifact_id")
        reg.unregister(entry["id"])
        if art_id:
            art_store.delete_artifact(slug, art_id)
        unregistered = True
    try:
        target.unlink()
    except OSError as e:
        return {"ok": False, "error": f"Failed to delete: {e}"}
    _invalidate_session_dir_stats(slug, sid)
    return {"ok": True, "unregistered": unregistered}


@router.delete("/api/session-files/dir")
async def delete_session_dir_endpoint(req: dict) -> dict:
    """Delete a subdirectory (or the whole session dir when ``path`` is omitted).
    Purges registry + artifact rows for the files inside first.

    Only an ORPHANED session's directory can be removed — an active session's
    files are live and protected.
    """
    import shutil

    slug = (req or {}).get("project_slug") or "default"
    sid = (req or {}).get("session_id") or ""
    sub = (req or {}).get("path") or ""
    if not _is_orphaned_session(slug, sid):
        return {
            "ok": False,
            "error": "Only files of deleted sessions can be removed here; delete the session first",
        }
    target = _session_file_guard(slug, sid, sub)
    if target is None:
        return {"ok": False, "error": "invalid session or path"}
    if not target.is_dir():
        return {"ok": False, "error": "Directory not found"}
    reg = files_mod.get_registry(slug)
    removed = 0
    prefix = str(target.resolve())
    for e in reg.list_all():
        p = e.get("path") or ""
        if p == prefix or p.startswith(prefix + "/") or p.startswith(prefix + "\\"):
            art_id = e.get("artifact_id")
            reg.unregister(e["id"])
            if art_id:
                art_store.delete_artifact(slug, art_id)
            removed += 1
    try:
        shutil.rmtree(target)
    except OSError as e:
        return {"ok": False, "error": f"Failed to delete: {e}"}
    _invalidate_session_dir_stats(slug, sid)
    return {"ok": True, "files_removed": removed}


@router.post("/api/session-files/cleanup-orphans")
async def cleanup_orphan_session_dirs_endpoint() -> dict:
    """One-click cleanup (2026-10-21): remove EVERY orphaned session files dir
    across all projects — sessions deleted but whose preserved files linger.
    Same semantics as ``/dir`` per session (registry + artifact purge first);
    an active session's dir is never touched. Per-dir failures are reported
    and skipped, not fatal — the rest still cleans."""
    import shutil

    removed: list[dict] = []
    failed: list[dict] = []
    freed_bytes = 0
    projects_root = paths.home() / "projects"
    if not projects_root.is_dir():
        return {"ok": True, "removed": [], "failed": [], "freed_bytes": 0}
    for proj in sorted(projects_root.iterdir()):
        if not proj.is_dir():
            continue
        slug = proj.name
        sessions_root = paths.project_sessions_dir(slug)
        if not sessions_root.is_dir():
            continue
        for d in sorted(sessions_root.iterdir()):
            if not d.is_dir():  # _index.json / checkpoints
                continue
            sid = d.name
            if not _is_orphaned_session(slug, sid):
                continue
            _n, size, _mt = _dir_stats(d, use_cache=False)
            reg = files_mod.get_registry(slug)
            purged = 0
            prefix = str(d.resolve())
            for e in reg.list_all():
                p = e.get("path") or ""
                if p == prefix or p.startswith(prefix + "/") or p.startswith(prefix + "\\"):
                    art_id = e.get("artifact_id")
                    reg.unregister(e["id"])
                    if art_id:
                        art_store.delete_artifact(slug, art_id)
                    purged += 1
            try:
                shutil.rmtree(d)
                _DIR_STATS_CACHE.pop(str(d), None)
                freed_bytes += size
                removed.append({"project_slug": slug, "session_id": sid, "bytes": size})
            except OSError as e:
                failed.append(
                    {
                        "project_slug": slug,
                        "session_id": sid,
                        "error": f"{type(e).__name__}: {e}"[:200],
                    }
                )
    return {
        "ok": len(failed) == 0,
        "removed": removed,
        "failed": failed,
        "freed_bytes": freed_bytes,
    }
