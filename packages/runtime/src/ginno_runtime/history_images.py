"""Transport-only references for inline chat images. Never accept file paths."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import sqlite3
import time
from collections import OrderedDict
from contextlib import closing
from threading import Lock
from urllib.parse import quote

from anyio.lowlevel import RunVar

from . import paths
from .checkpoint_log import existing_checkpoint_path
from .history_index_db import _enabled, _load_meta, _session_lock
from .history_index_rows import _load_rows, _source_sig

_log = logging.getLogger(__name__)
_MIME = {"image/png", "image/jpeg", "image/webp", "image/gif"}
_DISK = 256 << 20
_RAM = 32 << 20
_recent = OrderedDict()
_bytes = 0
_lock = Lock()


_slots = RunVar[asyncio.Semaphore]("history_thumbnail_slots")


def limiter() -> asyncio.Semaphore:
    try:
        return _slots.get()
    except LookupError:
        slots = asyncio.Semaphore(3)
        _slots.set(slots)
        return slots


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _inline(block):
    url = block.get("url")
    if block.get("kind") == "image" and isinstance(url, str) and url.startswith("data:image/"):
        head = url[:40].split(",", 1)[0]
        if head.endswith(";base64") and head[5:-7] in _MIME:
            return url
    return None


def project(result: dict, sid: str, search: bool) -> dict:
    # Called after addressing, paging and revision hashing. Keep block ordinals.
    for row in result.get("messages", []):
        for block in row.get("blocks", []):
            if search and block.get("kind") == "image":
                block.pop("url", None)
                continue
            if not (url := _inline(block)):
                continue
            del block["url"]
            key = _hash(str(row.get("id"))) + "." + _hash(url)
            block["historyImage"] = f"/sessions/{quote(sid, safe='')}/history/images/{key}"
            try:
                from PIL import Image

                # Only inspect a bounded header. Never decode pixels during paging.
                start = url.index(",") + 1
                with Image.open(io.BytesIO(base64.b64decode(url[start:start + 32768])),
                                formats=["PNG", "JPEG", "WEBP", "GIF"]) as im:
                    block.update(width=im.width, height=im.height)
            except Exception:  # An incomplete header does not invalidate the original.
                pass
    return result


def _find(rows, digest):
    for row in rows:
        for block in row.get("blocks", []):
            if (url := _inline(block)) and _hash(url) == digest:
                return url
    return None


def _original(slug, sid, sig, row_hash, digest):
    if _enabled():
        try:
            meta = _load_meta(slug, sid)
            if meta and meta["source"] == sig:
                for i, rid in enumerate(meta["row_ids"]):
                    if _hash(str(rid)) == row_hash:
                        rows = _load_rows(slug, sid, i, i + 1)
                        if rows and (url := _find(rows, digest)):
                            return url
        except Exception:
            _log.warning("history image index unavailable", exc_info=True)
    # Disabled, evicted or rewritten index. Only resolve currently visible images.
    from .api.messages_ui import _messages_to_ui
    from .checkpointer import FileCheckpointer

    messages = FileCheckpointer(slug).fork_messages(sid)
    return _find(_messages_to_ui(messages, None, [], project_slug=slug, session_id=sid), digest)


def _thumbnail(data, edge):
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "GIF", "WEBP"]) as im:
        if max(im.size) <= edge or im.width * im.height > 32000000:
            return None
        im.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        ImageOps.exif_transpose(im).convert("RGBA").save(out, format="PNG")
        return out.getvalue() if out.tell() < len(data) else None


# Separate file: thumbnail writes must not invalidate history_index_db._db_sig.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS history_thumbs(
    slug TEXT NOT NULL, session_id TEXT NOT NULL, key TEXT NOT NULL,
    used INTEGER NOT NULL, png BLOB NOT NULL, PRIMARY KEY(slug, session_id, key)
);
CREATE INDEX IF NOT EXISTS thumb_age ON history_thumbs(used);
"""


def _path():
    return paths.home() / "index" / "history-thumbnails.db"


def _disk(slug, sid, key, data=None):
    if not _enabled():
        return None
    try:
        path = _path()
        if data is None and not path.exists():
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=0.2)) as db, db:
            db.executescript(_SCHEMA)
            args = (slug, sid, key)
            if data is None:
                hit = db.execute("SELECT png FROM history_thumbs WHERE slug=? AND session_id=? AND key=?", args).fetchone()
                if hit:
                    db.execute("UPDATE history_thumbs SET used=? WHERE slug=? AND session_id=? AND key=?",
                               (time.time_ns(), *args))
                    return hit[0]
            else:
                db.execute("INSERT OR REPLACE INTO history_thumbs VALUES(?,?,?,?,?)", (*args, time.time_ns(), data))
                if db.execute("SELECT sum(length(png)) FROM history_thumbs").fetchone()[0] > _DISK:
                    db.execute("""DELETE FROM history_thumbs WHERE rowid IN (
                        SELECT rowid FROM (SELECT rowid, sum(length(png)) OVER (ORDER BY used DESC, rowid DESC) AS total
                        FROM history_thumbs) WHERE total > ?)""", (_DISK,))
    except (OSError, sqlite3.Error):
        _log.warning("thumbnail cache unavailable", exc_info=True)
    return None


def forget(slug, sid):
    clear_memory(slug, sid)
    try:
        if _path().exists():
            with closing(sqlite3.connect(_path(), timeout=0.2)) as db, db:
                db.execute("DELETE FROM history_thumbs WHERE slug=? AND session_id=?", (slug, sid))
    except (OSError, sqlite3.Error):
        _log.warning("thumbnail cleanup failed", exc_info=True)


def clear_memory(slug, sid):
    global _bytes
    with _lock:
        for key in list(_recent):
            if key[:2] == (slug, sid):
                _bytes -= len(_recent.pop(key))


def load(slug: str, sid: str, key: str, edge: int) -> tuple[bytes, str] | None:
    global _bytes
    row_hash, digest = key.split(".")
    with _session_lock(slug, sid):
        path = existing_checkpoint_path(slug, sid)
        if not path or not (sig := _source_sig(path)):
            return None
        thumb = f"v1:{edge}:{digest}"
        cache_key = (slug, sid, thumb, tuple(sig.values()))
        if edge:
            with _lock:
                if cached := _recent.get(cache_key):
                    _recent.move_to_end(cache_key)
                    return cached, "image/png"
        # Even a disk cache hit must prove membership in this session's current history.
        url = _original(slug, sid, sig, row_hash, digest)
        if not url or _source_sig(path) != sig:
            return None
        png = _disk(slug, sid, thumb) if edge else None
        if not png:
            head, payload = url.split(",", 1)
            try:
                original = base64.b64decode(payload, validate=True)
            except ValueError:
                return None
            if edge:
                try:
                    png = _thumbnail(original, edge)
                except Exception:
                    _log.debug("thumbnail unsupported", exc_info=True)
            if not png:
                return original, head[5:-7]
            _disk(slug, sid, thumb, png)
        with _lock:
            _recent[cache_key] = png
            _bytes += len(png)
            while _bytes > _RAM or len(_recent) > 512:
                _bytes -= len(_recent.popitem(last=False)[1])
        return png, "image/png"
