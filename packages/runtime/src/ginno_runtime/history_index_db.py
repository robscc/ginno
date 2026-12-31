"""history_index 的持久层：SQLite 连接、会话锁、meta 缓存与 schema。

从 history_index.py 拆出（纯搬移）：history_index 继续 re-export 全部符号，
外部调用方零改动。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path

import orjson

from . import paths

_log = logging.getLogger("ginno.history_index")

FORMAT = 5  # Rebuild autonomous goal rows with their actual continuation turn IDs.
_TAIL_SIG_BYTES = 4096
_META_CACHE_MAX = 32
_META_CACHE_BYTES_MAX = 8 * 1024 * 1024
_META_CACHE: "OrderedDict[tuple[str, str], tuple[tuple, dict, int]]" = OrderedDict()
_META_CACHE_BYTES = 0
_META_CACHE_LOCK = threading.Lock()
_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[tuple[str, str], list] = {}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS history_sessions(
    slug TEXT NOT NULL,
    session_id TEXT NOT NULL,
    meta TEXT NOT NULL,
    PRIMARY KEY(slug, session_id)
);
CREATE TABLE IF NOT EXISTS history_rows(
    slug TEXT NOT NULL,
    session_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    row_id TEXT,
    row_digest TEXT NOT NULL,
    row_json TEXT NOT NULL,
    nameless_identity TEXT,
    PRIMARY KEY(slug, session_id, ordinal)
);
CREATE TABLE IF NOT EXISTS history_tools(
    slug TEXT NOT NULL,
    session_id TEXT NOT NULL,
    key TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    content TEXT,
    diff_json TEXT,
    PRIMARY KEY(slug, session_id, key)
);
CREATE INDEX IF NOT EXISTS idx_history_tools_ord
    ON history_tools(slug, session_id, ordinal);
CREATE TABLE IF NOT EXISTS history_tool_ids(
    slug TEXT NOT NULL,
    session_id TEXT NOT NULL,
    tool_id TEXT NOT NULL,
    msg_index INTEGER NOT NULL,
    PRIMARY KEY(slug, session_id, tool_id)
);
CREATE TABLE IF NOT EXISTS history_tail(
    slug TEXT NOT NULL,
    session_id TEXT NOT NULL,
    payload_type TEXT NOT NULL,
    payload BLOB NOT NULL,
    PRIMARY KEY(slug, session_id)
);
"""


def _enabled() -> bool:
    return os.environ.get("GINNO_HISTORY_INDEX", "1").strip().lower() not in (
        "0", "false", "off", "no",
    )


def _db_path() -> Path:
    return paths.home() / "index" / "history.db"


def _dumps(value) -> str:
    return orjson.dumps(value, option=orjson.OPT_NON_STR_KEYS).decode()


def _loads(value: str | bytes | None):
    return orjson.loads(value) if value else None


_SCHEMA_VERSION = 1


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error:
        version = -1
    if version != _SCHEMA_VERSION:
        conn.executescript(_SCHEMA)
        conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
    return conn


def _corrupt(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(token in text for token in ("not a database", "malformed", "corrupt"))


def _reset_db() -> None:
    base = str(_db_path())
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(base + suffix).unlink()
        except OSError:
            pass
    with _META_CACHE_LOCK:
        _META_CACHE.clear()
        globals()["_META_CACHE_BYTES"] = 0


def _open() -> sqlite3.Connection:
    try:
        return _connect()
    except sqlite3.Error as exc:
        if _corrupt(exc):
            _reset_db()
            return _connect()
        raise


class _SessionLock:
    def __init__(self, key: tuple[str, str]):
        self.key = key

    def __enter__(self):
        with _LOCKS_GUARD:
            entry = _LOCKS.get(self.key)
            if entry is None:
                entry = [threading.RLock(), 0]
                _LOCKS[self.key] = entry
            entry[1] += 1
            self._lock = entry[0]
        self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()
        with _LOCKS_GUARD:
            entry = _LOCKS.get(self.key)
            if entry is not None:
                entry[1] -= 1
                if entry[1] <= 0:
                    _LOCKS.pop(self.key, None)
        return False


def _session_lock(slug: str, session_id: str) -> _SessionLock:
    return _SessionLock((slug, session_id))


def _db_sig() -> tuple:
    return (_stat_sig(_db_path()), _stat_sig(Path(str(_db_path()) + "-wal")))


def _cache_get(slug: str, session_id: str) -> dict | None:
    key = (slug, session_id)
    sig = _db_sig()
    with _META_CACHE_LOCK:
        hit = _META_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _META_CACHE.move_to_end(key)
            return hit[1]
    return None


def _cache_put(slug: str, session_id: str, meta: dict, size: int) -> None:
    global _META_CACHE_BYTES
    key = (slug, session_id)
    sig = _db_sig()
    with _META_CACHE_LOCK:
        prev = _META_CACHE.pop(key, None)
        if prev is not None:
            _META_CACHE_BYTES -= prev[2]
        _META_CACHE[key] = (sig, meta, size)
        _META_CACHE_BYTES += size
        while len(_META_CACHE) > _META_CACHE_MAX or _META_CACHE_BYTES > _META_CACHE_BYTES_MAX:
            _, old = _META_CACHE.popitem(last=False)
            _META_CACHE_BYTES -= old[2]


def _cache_drop(slug: str, session_id: str) -> None:
    global _META_CACHE_BYTES
    with _META_CACHE_LOCK:
        prev = _META_CACHE.pop((slug, session_id), None)
        if prev is not None:
            _META_CACHE_BYTES -= prev[2]


def _load_meta(slug: str, session_id: str) -> dict | None:
    cached = _cache_get(slug, session_id)
    if cached is not None:
        return cached
    try:
        conn = _open()
        try:
            row = conn.execute(
                "SELECT meta FROM history_sessions WHERE slug=? AND session_id=?",
                (slug, session_id),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        if _corrupt(exc):
            _reset_db()
        else:
            _log.warning("history_index_load_failed session=%s", session_id, exc_info=True)
        return None
    if row is None:
        return None
    try:
        meta = _loads(row["meta"])
    except Exception:  # noqa: BLE001 — corrupt metadata is rebuildable
        meta = None
    if not isinstance(meta, dict) or meta.get("format") != FORMAT:
        return None
    _cache_put(slug, session_id, meta, len(row["meta"]))
    return meta


def _write_meta_only(conn: sqlite3.Connection, slug: str, session_id: str, meta: dict) -> None:
    conn.execute(
        "INSERT INTO history_sessions(slug, session_id, meta) VALUES(?,?,?) "
        "ON CONFLICT(slug, session_id) DO UPDATE SET meta=excluded.meta",
        (slug, session_id, _dumps(meta)),
    )


def _store_meta_only(slug: str, session_id: str, meta: dict) -> bool:
    try:
        conn = _open()
        try:
            with conn:
                _write_meta_only(conn, slug, session_id, meta)
        finally:
            conn.close()
        _cache_drop(slug, session_id)
        return True
    except sqlite3.Error:
        _log.warning("history_index_meta_write_failed session=%s", session_id, exc_info=True)
        return False


def forget(slug: str, session_id: str) -> None:
    """Drop all derived history data for one session (best effort)."""
    from . import history_images

    history_images.forget(slug, session_id)
    try:
        conn = _open()
        try:
            with conn:
                for table in ("history_rows", "history_tools", "history_tool_ids", "history_tail", "history_sessions"):
                    conn.execute(f"DELETE FROM {table} WHERE slug=? AND session_id=?", (slug, session_id))
        finally:
            conn.close()
    except sqlite3.Error:
        _log.warning("history_index_forget_failed session=%s", session_id, exc_info=True)
    _cache_drop(slug, session_id)


def _stat_sig(path) -> list | None:
    try:
        st = os.stat(path)
        return [st.st_ino, st.st_size, st.st_mtime_ns]
    except OSError:
        return None
