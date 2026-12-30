"""Per-project artifact list, file-backed at artifacts_path(slug).

An artifact is anything produced or referenced worth surfacing in the
Artifacts panel: a file written, a doc, a workflow run, a link. The WS
layer auto-registers file/doc refs (from attach_ref) and the agent can
also register explicitly via the artifact_register tool.
"""

from __future__ import annotations

import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from ginno_runtime import jsonx as json

from .. import paths


def _read(slug: str) -> list[dict[str, Any]]:
    p = paths.artifacts_path(slug)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text() or "[]")
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def _write(slug: str, items: list[dict[str, Any]]) -> None:
    p = paths.artifacts_path(slug)
    p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=p.parent, delete=False) as tmp:
        staging = Path(tmp.name)
        try:
            tmp.write(json.dumps(items, indent=2, ensure_ascii=False))
            tmp.close()
            staging.replace(p)
        finally:
            staging.unlink(missing_ok=True)


def list_artifacts(slug: str, session_id: str | None = None) -> list[dict[str, Any]]:
    """List artifacts for a project, newest first.

    ``session_id=None`` returns everything (back-compat). Passing a session id
    scopes the Artifacts panel to that session's artifacts.
    """
    items = _read(slug)
    items.sort(key=lambda a: a.get("created", 0), reverse=True)
    from ..files.images import is_bundled_image

    if session_id is not None:
        items = [a for a in items if a.get("session_id") == session_id]
    latest = set()
    for item in items:
        ref = item.get("ref") or ""
        if item.get("origin") == "remote":
            continue
        # Legacy bash captures used kind=image, attach_ref used kind=file.
        if item.get("kind") == "image" and not item.get("source") and is_bundled_image(ref):
            item["source"] = "build"
        if item.get("version"):
            key = (item.get("session_id"), ref)
            if key in latest:
                item["previous"] = True
            latest.add(key)
    return items


def add_artifact(
    slug: str,
    kind: str,
    name: str,
    ref: str = "",
    session_id: str | None = None,
    origin: str = "",
    *,
    automatic: bool = False,
    turn_id: str = "",
) -> dict[str, Any]:
    """Register an artifact; ``origin="remote"`` marks a remote-peer ref.

    Remote refs (remote-session attach_ref forwarded back by the remote turn)
    point at a path on the peer machine — it never exists locally, so prune
    must not drop it and the UI degrades the click to a remote notice.
    """
    items = _read(slug)
    from ..files.images import IMAGE_EXTS, is_bundled_image

    # The registry tracks a mutable path. Keep a separate record per observed
    # image revision, including when attach_ref uses kind=file for that image.
    image = not origin and (
        kind == "image" or (kind == "file" and Path(ref or "").suffix.lower() in IMAGE_EXTS)
    )
    version = ""
    if image and ref and Path(ref).is_absolute():
        try:
            stat = Path(ref).stat()
            version = f"{stat.st_mtime_ns}-{stat.st_size}"
        except (OSError, ValueError):
            pass
    source = "explicit"
    if automatic:
        source = "build" if is_bundled_image(ref) else "generated"
    for it in reversed(items):
        if (it.get("ref") or it.get("name")) != (ref or name):
            continue
        if (it.get("origin") or "") != origin:
            continue
        if not image:
            if it.get("kind") == kind:
                return it
            continue
        if it.get("session_id") != session_id:
            continue
        if it.get("kind") not in ("file", "image"):
            continue
        if version and it.get("version") and it["version"] != version:
            continue
        # Adopt the first observable revision on legacy rows, without
        # downgrading an explicit file reference to an automatic capture.
        changed = False
        if version and not it.get("version"):
            it["version"] = version
            changed = True
        if not automatic and it.get("source") != "explicit":
            it.update(source="explicit", name=name, kind=kind)
            changed = True
        if changed:
            _write(slug, items)
        return it
    item = {
        "id": uuid.uuid4().hex[:10],
        "kind": kind,
        "name": name,
        "ref": ref,
        "session_id": session_id,
        "created": time.time(),
    }
    if image:
        item["source"] = source
        if version:
            item["version"] = version
        if turn_id:
            item["turn_id"] = turn_id
    if origin:
        item["origin"] = origin
    items.append(item)
    _write(slug, items)
    return item


def delete_artifact(slug: str, artifact_id: str) -> bool:
    """Remove an artifact entry by exact id. Returns False if not found.

    Only the panel entry is deleted — any file on disk is left in place, so a
    mistaken delete is recoverable (re-attach / re-register re-surfaces it).
    """
    if not artifact_id:
        return False
    items = _read(slug)
    kept = [it for it in items if it.get("id") != artifact_id]
    if len(kept) == len(items):
        return False
    _write(slug, kept)
    return True


def _is_local_path(ref: str) -> bool:
    """True for a filesystem ref (not a URL / workflow id / data: payload)."""
    return ref.startswith("/") or ref.startswith("~") or ref.startswith("./")


def prune_artifacts(slug: str, valid_session_ids: set[str]) -> int:
    """Prune orphaned entries and missing local docs without a relink action.

    Keep file and image references available for explicit relinking even
    when their old path is gone or they were never in the file registry.
    Returns how many panel entries were dropped. No files are touched.
    """
    items = _read(slug)
    if not items:
        return 0
    kept: list[dict[str, Any]] = []
    dropped = 0
    for it in items:
        sid = it.get("session_id")
        if sid and str(sid) not in valid_session_ids:
            dropped += 1
            continue
        if it.get("kind") == "doc" and it.get("origin") != "remote":
            ref = str(it.get("ref") or "")
            if ref and _is_local_path(ref) and not os.path.exists(os.path.expanduser(ref)):
                dropped += 1
                continue
        kept.append(it)
    if dropped:
        _write(slug, kept)
    return dropped


def get_artifact(slug: str, artifact_id: str) -> dict[str, Any] | None:
    if not artifact_id:
        return None
    for it in _read(slug):
        if it.get("id") == artifact_id:
            return it
    return None


def set_ref(slug: str, artifact_id: str, new_ref: str) -> dict[str, Any] | None:
    """Rewrite an artifact's ``ref`` in place (e.g. after its file moved).

    Must be an in-place edit rather than ``add_artifact`` under the new path:
    ``add_artifact`` de-dupes by ``(kind, ref or name)``, so re-adding with a
    changed ref would create a duplicate record instead of updating this one.
    """
    if not artifact_id:
        return None
    items = _read(slug)
    for it in items:
        if it.get("id") == artifact_id:
            it["ref"] = new_ref
            _write(slug, items)
            return it
    return None


# User-correctable fields only — id/created/session_id are system-managed,
# and anything outside this whitelist is silently ignored (foolproof PATCH).
_UPDATABLE = {"name", "kind", "ref", "schema"}


def update_artifact(
    slug: str, artifact_id: str, patch: dict[str, Any]
) -> dict[str, Any] | None:
    """Apply whitelisted edits to an artifact. Returns the updated item, or
    None if not found. Blank names are rejected (a nameless row is useless).
    ``schema`` holds a user-corrected summary that prompt injection prefers
    over the auto-computed one (see server._resolve_attached_files).
    """
    if not artifact_id:
        return None
    items = _read(slug)
    for it in items:
        if it.get("id") != artifact_id:
            continue
        name = patch.get("name")
        if name is not None and not str(name).strip():
            return None  # reject blank name; nothing else is applied
        for k, v in patch.items():
            if k in _UPDATABLE and v is not None:
                it[k] = str(v).strip() if k != "schema" else str(v)
        _write(slug, items)
        return it
    return None
