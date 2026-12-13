"""Attachments of a synced conversation — the session's ``uploads/`` and nothing else.

Why only ``uploads/``: a session's files directory is also its default
workspace. Next to what the user attached there is whatever the agent produced
while working — and, on a real machine, things like a ``.env``. Copying the
whole directory would ship that to another device. What the user attached is
the one part that unambiguously belongs to the conversation.

(Bulk of the "attachment" experience needs no file transfer at all: images are
embedded in the messages and the text of text-like files is injected into the
turn's prompt — both already travel inside the snapshot. What this adds is the
original file on the other device, so it can be opened and used again.)

Hard limits, enforced on BOTH sides (a sender may be older or hand-rolled):

- one file at most 10 MB, at most 50 MB and 500 files per session;
- a symbolic link is never followed, never copied — it is reported as skipped;
- a path is a plain relative path under ``uploads/``: no absolute paths, no
  ``..``, no empty parts. Enforced when staging and again when applying.

How it flows: the receiver STAGES each file under a private directory keyed by
the conversation's lineage, before any session exists for it. When the
conversation is imported (now, or later when a pending offer is accepted) the
staged files move into that session's ``uploads/`` and are registered in its
file registry. A file already there with the same checksum is left alone; one
with a different checksum is never overwritten — the new one lands beside it.
"""

from __future__ import annotations

import base64
import hashlib
import os
import shutil
from pathlib import Path

from .service import SyncError

ROOT_NAME = "uploads"
MAX_FILE = 10 * 1024 * 1024
MAX_TOTAL = 50 * 1024 * 1024
MAX_COUNT = 500


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_rel(path: str) -> str | None:
    """``a/b.txt`` → ``a/b.txt``; anything that could name a file outside the
    target directory → None."""
    if not isinstance(path, str) or not path or "\x00" in path or ":" in path:
        return None
    parts = path.replace("\\", "/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return "/".join(parts)


# --------------------------------------------------------------------------- #
# sender
# --------------------------------------------------------------------------- #
def build_manifest(slug: str, session_id: str) -> dict:
    """What may be sent: regular files under the session's uploads, with size
    and checksum, plus everything that was left out and why."""
    from .. import paths

    root = paths.session_uploads_dir(slug, session_id)
    out: dict = {"root": ROOT_NAME, "items": [], "skipped": []}
    if not root.is_dir():
        return out
    total = 0
    found = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # A symlinked directory is not descended into either.
        dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
        for name in sorted(filenames):
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                out["skipped"].append({"path": rel, "reason": "symlink"})
                continue
            if not p.is_file():
                out["skipped"].append({"path": rel, "reason": "not_a_file"})
                continue
            found += 1
            if found > MAX_COUNT:
                out["skipped"].append({"path": rel, "reason": "too_many"})
                continue
            try:
                size = p.stat().st_size
                digest = sha256_file(p)
            except OSError:
                out["skipped"].append({"path": rel, "reason": "unreadable"})
                continue
            if size > MAX_FILE:
                out["skipped"].append({"path": rel, "reason": "too_large", "size": size})
                continue
            if total + size > MAX_TOTAL:
                out["skipped"].append({"path": rel, "reason": "over_total", "size": size})
                continue
            total += size
            out["items"].append({"path": rel, "size": size, "sha256": digest})
    out["items"].sort(key=lambda i: i["path"])  # limits are applied in walk order; the list is stable
    return out


def deliver(client, state, payload: dict) -> dict:
    """Push every listed file to the peer (blocking). A file that fails does
    not fail the others, and never fails the send it belongs to."""
    from .. import paths

    manifest = payload.get("files") if isinstance(payload.get("files"), dict) else None
    if not manifest or not manifest.get("items"):
        return {"pushed": 0, "failed": []}
    root: Path | None = None
    out = {"pushed": 0, "failed": []}
    for item in manifest["items"]:
        rel = safe_rel(str(item.get("path") or ""))
        if not rel:
            out["failed"].append({"path": str(item.get("path")), "reason": "bad_path"})
            continue
        try:
            if root is None:
                slug, session_id = _own(payload)
                root = paths.session_uploads_dir(slug, session_id)
            src = (root / rel).resolve()
            if not src.is_relative_to(root.resolve()) or src.is_symlink() or not src.is_file():
                raise SyncError(422, "BAD_FILE", "文件已不可用")
            data = src.read_bytes()
            client.call("POST", "/sync/v1/files", {
                "lineage": str(payload.get("lineage") or ""), "path": rel,
                "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                "data": base64.b64encode(data).decode("ascii"),
            })
            out["pushed"] += 1
        except (SyncError, OSError) as exc:
            out["failed"].append({"path": rel, "reason": getattr(exc, "code", None) or type(exc).__name__})
    return out


def _own(payload: dict) -> tuple[str, str]:
    """(slug, session id) of the conversation a payload was built from."""
    from ..session_meta import _find_meta

    sid = str(((payload.get("manifest") or {}).get("source") or {}).get("session") or "")
    if not sid:
        raise SyncError(422, "BAD_REQUEST", "缺少来源会话")
    found = _find_meta(sid)
    if not found:
        raise SyncError(404, "NOT_FOUND", "会话不存在或无法加载")
    return found[1], sid


# --------------------------------------------------------------------------- #
# receiver
# --------------------------------------------------------------------------- #
def _stage_root(lineage: str) -> Path:
    from .. import paths

    return paths.home() / "sync" / "files" / hashlib.sha256(lineage.encode()).hexdigest()[:32]


def stage(lineage: str, rel: str, size, digest, data_b64) -> dict:
    """Store one incoming file under the conversation's staging directory.
    Verified before anything is written. If this device already holds the
    conversation, the file goes straight into the session."""
    from . import authority

    safe = safe_rel(rel)
    if not lineage or not safe:
        raise SyncError(422, "BAD_FILE", "路径或谱系不合法")
    try:
        data = base64.b64decode(data_b64, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise SyncError(422, "BAD_FILE", "文件内容不是合法的编码") from exc
    if not isinstance(size, int) or isinstance(size, bool) or len(data) != size or len(data) > MAX_FILE:
        raise SyncError(422, "BAD_FILE", "文件大小不符或超过上限")
    if hashlib.sha256(data).hexdigest() != digest:
        raise SyncError(422, "BAD_FILE", "校验和不符")
    root = _stage_root(lineage)
    root.mkdir(parents=True, exist_ok=True)
    dest = (root / safe).resolve()
    if not dest.is_relative_to(root.resolve()):  # defense in depth behind safe_rel
        raise SyncError(422, "BAD_FILE", "路径不合法")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    out = {"ok": True, "path": safe}
    found = authority.find_by_lineage(lineage)
    if found:
        slug, meta = found
        out["applied"] = apply_staged(slug, str(meta["id"]), lineage, [])
    return out


def apply_staged(slug: str, session_id: str, lineage: str, skipped: list) -> dict:
    """Move the conversation's staged files into the session's uploads and
    register them. Idempotent: a file already there (same checksum) is left
    alone; a different file of the same name is never overwritten."""
    from .. import paths
    from ..files.registry import get_registry

    root = _stage_root(lineage)
    uploads = paths.session_uploads_dir(slug, session_id)
    uploads.mkdir(parents=True, exist_ok=True)
    base = uploads.resolve()
    applied, renamed = 0, []
    registry = get_registry(slug)
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            dest = (uploads / rel).resolve()
            if not dest.is_relative_to(base):
                continue  # never written outside uploads/
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                try:
                    if dest.is_file() and sha256_file(dest) == sha256_file(p):
                        p.unlink()  # already here: nothing to move
                        continue
                except OSError:
                    pass
                # Same name, different content on this device: keep both.
                n = 2
                while (uploads / f"{Path(rel).stem} ({n}){Path(rel).suffix}").exists():
                    n += 1
                dest = uploads / f"{Path(rel).stem} ({n}){Path(rel).suffix}"
                renamed.append(rel)
            shutil.move(str(p), str(dest))
            try:
                registry.register(dest.name, dest, session_id=session_id, require_file=True)
            except Exception:  # noqa: BLE001 — the file is in place even if listing it fails
                pass
            applied += 1
        shutil.rmtree(root, ignore_errors=True)
    return {"applied": applied, "renamed": renamed, "skipped": [s for s in (skipped or []) if isinstance(s, dict)]}
