"""File registry — identity ledger for files a session cares about.

Every uploaded or agent-produced file becomes a ``FileEntry`` with a stable
``id`` ↔ canonical ``path`` mapping, persisted per project at
``projects/<slug>/files.json`` (no database, consistent with Ginno's
file-only storage). The registry is also the reactive touch-point:

- ``touch(path, reason)`` is called when any tool/MCP call mutates a file;
  it notifies per-path subscribers (the WS layer subscribes while a preview
  is open → ``preview.invalidate`` → UI refetch).
- ``list_session(session_id)`` bounds the mtime watcher's stat set to the
  session's artifacts instead of the whole workspace.
"""

from __future__ import annotations

import stat
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import paths

# A FileEntry is a plain dict (JSON-friendly):
#   {id, name, path, kind, mime, size, session_id, project_slug,
#    created, artifact_id, mtime, stale}
FileEntry = dict[str, Any]

TouchCallback = Callable[[FileEntry, str], None]

_BY_ID: dict[str, FileEntry] = {}
_BY_PATH: dict[str, FileEntry] = {}
_SUBSCRIBERS: dict[str, list[TouchCallback]] = {}
_LOADED = False


def _norm(p: str | Path) -> str:
    return str(Path(p).expanduser().resolve())


# Public alias: callers that store paths alongside registry entries (e.g.
# artifact refs) must normalize identically, or lookups by path mismatch on
# symlinked prefixes (macOS: /tmp → /private/tmp).
norm_path = _norm


def unique_dest(candidate: Path) -> Path:
    """foo.csv → foo (1).csv → foo (2).csv … so moves/saves never clobber."""
    if not candidate.exists():
        return candidate
    stem, suffix = candidate.stem, candidate.suffix
    for i in range(1, 1000):
        alt = candidate.with_name(f"{stem} ({i}){suffix}")
        if not alt.exists():
            return alt
    return candidate.with_name(f"{stem}-{uuid.uuid4().hex[:6]}{suffix}")


def _ensure_loaded() -> None:
    global _LOADED
    if _LOADED:
        return
    root = paths.home() / "projects"
    if root.is_dir():
        for idx in root.glob("*/files.json"):
            try:
                from ginno_runtime import jsonx as json

                for e in json.loads(idx.read_text() or "[]"):
                    _BY_ID[e["id"]] = e
                    _BY_PATH[_norm(e["path"])] = e
            except Exception:
                continue
    _LOADED = True


def _persist(slug: str) -> None:
    entries = [e for e in _BY_ID.values() if e.get("project_slug") == slug]
    p = paths.files_index_path(slug)
    p.parent.mkdir(parents=True, exist_ok=True)
    from ginno_runtime import jsonx as json

    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=p.parent, delete=False) as tmp:
        staging = Path(tmp.name)
        try:
            tmp.write(json.dumps(entries, indent=2, ensure_ascii=False))
            tmp.close()
            staging.replace(p)
        finally:
            staging.unlink(missing_ok=True)


class FileRegistry:
    """Per-project file ledger. Use :func:`get_registry` for shared instances."""

    def __init__(self, slug: str) -> None:
        self.slug = slug
        _ensure_loaded()

    # ---- writes ----
    def register(
        self,
        name: str,
        path: str | Path,
        kind: str = "",
        mime: str = "",
        size: int = 0,
        session_id: str = "",
        artifact_id: str | None = None,
        *,
        require_file: bool = False,
    ) -> FileEntry:
        """Register a file (idempotent by path: re-registering updates it)."""
        from .extractors import classify

        norm = _norm(path)
        existing = _BY_PATH.get(norm)
        try:
            st = Path(norm).stat()
            if require_file and not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError(norm)
            mtime = st.st_mtime
            size = size or st.st_size
        except OSError:
            if require_file:
                raise
            mtime = 0.0
        if existing is not None:
            existing.update(
                {
                    "name": name,
                    "kind": kind or classify(norm),
                    "mime": mime or existing.get("mime", ""),
                    "size": size,
                    "session_id": session_id or existing.get("session_id", ""),
                    "artifact_id": artifact_id or existing.get("artifact_id"),
                    "mtime": mtime,
                    "stale": False,
                }
            )
            _persist(self.slug)
            return existing
        entry: FileEntry = {
            "id": uuid.uuid4().hex[:10],
            "name": name,
            "path": norm,
            "kind": kind or classify(norm),
            "mime": mime,
            "size": size,
            "session_id": session_id,
            "project_slug": self.slug,
            "created": time.time(),
            "artifact_id": artifact_id,
            "mtime": mtime,
            "stale": False,
        }
        _BY_ID[entry["id"]] = entry
        _BY_PATH[norm] = entry
        try:
            _persist(self.slug)
        except OSError:
            _BY_ID.pop(entry["id"])
            _BY_PATH.pop(norm)
            raise
        return entry

    def mark_stale(self, file_id: str, stale: bool = True) -> FileEntry | None:
        e = _BY_ID.get(file_id)
        if e is not None:
            e["stale"] = stale
        return e

    def set_kind(self, path: str | Path, kind: str) -> FileEntry | None:
        """Override the classified kind for a path (user correction) + persist."""
        e = _BY_PATH.get(_norm(path))
        if e is not None and kind:
            e["kind"] = kind
            _persist(self.slug)
        return e

    def relocate(
        self, file_id: str, new_path: str | Path, *, artifact_id: str | None = None,
    ) -> FileEntry | None:
        """Re-key the same file ID and re-stat its destination."""
        e = _BY_ID.get(file_id)
        if e is None:
            return None
        old_norm = _norm(e["path"])
        new_norm = _norm(new_path)
        occupant = _BY_PATH.get(new_norm)
        if occupant is not None and occupant is not e:
            raise FileExistsError(new_norm)
        before = e.copy()
        try:
            st = Path(new_norm).stat()
            if artifact_id and not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError(new_norm)
            e.update(size=st.st_size, mtime=st.st_mtime)
        except OSError:
            if artifact_id:
                raise
            e["mtime"] = 0.0
        if artifact_id:
            e["artifact_id"] = artifact_id
            if Path(old_norm).suffix.lower() != Path(new_norm).suffix.lower():
                from .extractors import classify

                e.update(kind=classify(new_norm), mime="")
        _BY_PATH.pop(old_norm, None)
        e.update(path=new_norm, stale=False)
        _BY_PATH[new_norm] = e
        try:
            _persist(self.slug)
        except OSError:
            _BY_PATH.pop(new_norm)
            e.update(before)
            _BY_PATH[old_norm] = e
            raise
        return e

    def unregister(self, file_id: str) -> bool:
        """Remove an entry from the ledger (does NOT delete the file)."""
        e = _BY_ID.pop(file_id, None)
        if e is None:
            return False
        _BY_PATH.pop(_norm(e["path"]), None)
        _SUBSCRIBERS.pop(_norm(e["path"]), None)
        _persist(self.slug)
        return True

    # ---- reads ----
    def get(self, file_id: str) -> FileEntry | None:
        return _BY_ID.get(file_id)

    def find_by_path(self, path: str | Path) -> FileEntry | None:
        return _BY_PATH.get(_norm(path))

    def list_all(self) -> list[FileEntry]:
        return [e for e in _BY_ID.values() if e.get("project_slug") == self.slug]

    def list_session(self, session_id: str) -> list[FileEntry]:
        return [
            e
            for e in _BY_ID.values()
            if e.get("project_slug") == self.slug and e.get("session_id") == session_id
        ]


_REGISTRIES: dict[str, FileRegistry] = {}


def get_registry(slug: str) -> FileRegistry:
    reg = _REGISTRIES.get(slug)
    if reg is None:
        reg = FileRegistry(slug)
        _REGISTRIES[slug] = reg
    return reg


def get_by_id(file_id: str) -> FileEntry | None:
    """Cross-project lookup by id (REST endpoints don't know the slug)."""
    _ensure_loaded()
    entry = _BY_ID.get(file_id)
    if entry and paths.is_code_mode_private_path(_norm(entry["path"])):
        return None
    return entry


# --------------------------------------------------------------------------
# reactive layer: touch + subscribe
# --------------------------------------------------------------------------

def touch(path: str | Path, reason: str = "write") -> list[FileEntry]:
    """A file changed (tool/MCP wrote it). Notify subscribers for its path.

    Returns the registered entries matched (may be empty for untracked files).
    """
    _ensure_loaded()
    norm = _norm(path)
    entries = [e for e in _BY_PATH.values() if _norm(e["path"]) == norm]
    for e in entries:
        try:
            e["mtime"] = Path(norm).stat().st_mtime
        except OSError:
            pass
    for cb in list(_SUBSCRIBERS.get(norm, [])):
        for e in entries:
            try:
                cb(e, reason)
            except Exception:
                continue
    return entries


def subscribe(path: str | Path, cb: TouchCallback) -> Callable[[], None]:
    """Register a touch callback for a path; returns an unsubscribe fn."""
    norm = _norm(path)
    _SUBSCRIBERS.setdefault(norm, []).append(cb)

    def unsub() -> None:
        lst = _SUBSCRIBERS.get(norm, [])
        if cb in lst:
            lst.remove(cb)

    return unsub


def reset_registries() -> None:
    """Clear all caches (tests redirect GINNO_HOME between cases)."""
    global _LOADED
    _BY_ID.clear()
    _BY_PATH.clear()
    _SUBSCRIBERS.clear()
    _REGISTRIES.clear()
    _LOADED = False
