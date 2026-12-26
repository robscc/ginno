"""Persistent, session-isolated display index for paged session history.

The checkpoint log remains the source of truth. This module stores only a
derived projection (addressed UI rows with tool bodies split into a detail
table), plus enough metadata to serve pages and tool details without loading
the full checkpoint or re-running ``_messages_to_ui`` over the whole session.

Design:
* SQLite at ``~/.ginno/index/history.db`` (WAL), keyed by ``(slug, session_id)``.
* Fast path validates the checkpoint file signature and a small display
  dependency snapshot, then reads only the requested row range / tool body.
* Pure appends are updated from the appended JSONL events only, re-projecting
  the affected tail turn (not the whole transcript).
* Any rewrite (compaction, rollback, same-id edit, full checkpoint, truncate,
  segment rotation, external display dependency change) falls back to a full
  rebuild; the original endpoint path is the final fallback on any failure.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from collections import Counter, OrderedDict
from pathlib import Path

import orjson

from . import context_activity, paths
from .api.sessions.history import (
    _digest,
    address_rows,
    plan_page,
    revision_from_digests,
    stub_tool_records,
    tool_records_numbered,
)

_log = logging.getLogger("ginno.history_index")
FORMAT = 1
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


def _source_sig(path: Path) -> dict | None:
    for _ in range(2):
        try:
            st = path.stat()
            with open(path, "rb") as fh:
                if st.st_size > _TAIL_SIG_BYTES:
                    fh.seek(st.st_size - _TAIL_SIG_BYTES)
                tail = fh.read()
            st2 = path.stat()
        except OSError:
            return None
        if (st.st_ino, st.st_size, st.st_mtime_ns) != (st2.st_ino, st2.st_size, st2.st_mtime_ns):
            continue
        return {
            "path": str(path),
            "kind": path.suffix,
            "ino": st2.st_ino,
            "size": st2.st_size,
            "mtime_ns": st2.st_mtime_ns,
            "tail": hashlib.sha256(tail).hexdigest(),
        }
    return None


def _live(session_id: str) -> bool:
    try:
        from .api.messages_ui import _live_turn_ids

        return session_id in _live_turn_ids()
    except Exception:  # noqa: BLE001
        return False


def _run_cache_sig(run_id: str) -> str | None:
    try:
        from .tools.workflow_tools import RUN_CACHE

        run = RUN_CACHE.get(run_id)
        return _digest(run) if run is not None else None
    except Exception:  # noqa: BLE001
        return None


def _dep_paths(slug: str, session_id: str, rows: list[dict]) -> tuple[list[list[str]], list[str]]:
    session_dir = paths.session_files_dir(slug, session_id)
    project_dir = paths.project_dir(slug)
    dep_paths = [
        ["turns", str(session_dir / "turns.jsonl")],
        ["baselines", str(session_dir / "baselines.json")],
        ["files", str(project_dir / "files.json")],
        ["code_mode", str(project_dir / paths.CODE_MODE_STATE_DIR / "state.sqlite3")],
        ["code_mode_wal", str(project_dir / paths.CODE_MODE_STATE_DIR / "state.sqlite3-wal")],
        ["code_mode_shm", str(project_dir / paths.CODE_MODE_STATE_DIR / "state.sqlite3-shm")],
    ]
    run_ids: set[str] = set()
    image_ids: set[str] = set()
    for row in rows:
        for block in row.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            if block.get("kind") == "workflow":
                run = block.get("run")
                if isinstance(run, dict) and isinstance(run.get("id"), str) and run["id"]:
                    run_ids.add(run["id"])
            elif block.get("kind") == "image" and isinstance(block.get("fileId"), str):
                image_ids.add(block["fileId"])
    for run_id in sorted(run_ids):
        dep_paths.append([f"run:{run_id}", str(paths.home() / "workflow_runs" / f"{run_id}.json")])
    for file_id in sorted(image_ids):
        try:
            from . import files as files_mod

            entry = files_mod.get_by_id(file_id)
            if entry and entry.get("path"):
                dep_paths.append([f"image:{file_id}", str(entry["path"])])
        except Exception:  # noqa: BLE001
            pass
    return dep_paths, sorted(run_ids)


def _deps_snapshot(slug: str, session_id: str, rows: list[dict], agent_id: str | None) -> dict:
    dep_paths, run_ids = _dep_paths(slug, session_id, rows)
    return {
        "paths": [[name, path, _stat_sig(path)] for name, path in dep_paths],
        "run_cache": [[run_id, _run_cache_sig(run_id)] for run_id in run_ids],
        "agent_id": agent_id,
        "live": _live(session_id),
    }


def _deps_valid(meta: dict, agent_id: str | None, session_id: str) -> bool:
    deps = meta.get("deps")
    if not isinstance(deps, dict):
        return False
    if deps.get("agent_id") != agent_id:
        return False
    if deps.get("live") != _live(session_id):
        return False
    for _name, path, sig in deps.get("paths") or []:
        if _stat_sig(path) != sig:
            return False
    for run_id, sig in deps.get("run_cache") or []:
        if _run_cache_sig(run_id) != sig:
            return False
    return True


def _deps_after_incremental(
    meta: dict, slug: str, session_id: str, tail_rows: list[dict], agent_id: str | None,
) -> dict:
    old = meta.get("deps") or {}
    merged: dict[tuple[str, str], str] = {}
    for name, path, _sig in old.get("paths") or []:
        merged[(name, path)] = path
    new_paths, new_runs = _dep_paths(slug, session_id, tail_rows)
    for name, path in new_paths:
        merged[(name, path)] = path
    old_runs = {run_id for run_id, _sig in old.get("run_cache") or []}
    run_ids = sorted(old_runs | set(new_runs))
    return {
        "paths": [[name, path, _stat_sig(path)] for (name, path) in merged],
        "run_cache": [[run_id, _run_cache_sig(run_id)] for run_id in run_ids],
        "agent_id": agent_id,
        "live": _live(session_id),
    }


def _has_web_sources(rows: list[dict]) -> bool:
    for row in rows:
        for block in row.get("blocks") or []:
            if not isinstance(block, dict) or block.get("kind") != "sources":
                continue
            if any(
                isinstance(item, dict) and item.get("kind") == "web"
                for item in block.get("items") or []
            ):
                return True
    return False


def _unresolved_web_refs(rows: list[dict]) -> list[str]:
    refs: set[str] = set()
    for row in rows:
        for block in row.get("blocks") or []:
            if not isinstance(block, dict) or block.get("kind") != "sources":
                continue
            for item in block.get("items") or []:
                if isinstance(item, dict) and item.get("kind") == "web":
                    ref = item.get("ref") or ""
                    if isinstance(ref, str) and re.fullmatch(r"s\d+", ref, re.I):
                        refs.add(ref.lower())
    return sorted(refs)


def _tool_ids(messages: list) -> list[tuple[str, int]]:
    from langchain_core.messages import AIMessage, ToolMessage

    out: list[tuple[str, int]] = []
    for index, message in enumerate(messages):
        if isinstance(message, AIMessage):
            for call in getattr(message, "tool_calls", None) or []:
                if isinstance(call, dict) and isinstance(call.get("id"), str) and call["id"]:
                    out.append((call["id"], index))
        elif isinstance(message, ToolMessage):
            tool_id = getattr(message, "tool_call_id", None)
            if isinstance(tool_id, str) and tool_id:
                out.append((tool_id, index))
    return out


def _changes_legacy_activity(messages: list) -> bool:
    from langchain_core.messages import HumanMessage, ToolMessage

    from .microcompact import _is_cleared
    from .world_state import UPDATE_MSG_PREFIX

    prefixes = (UPDATE_MSG_PREFIX, *context_activity.LEGACY_WS_UPDATE_MARKERS)
    for message in messages:
        if isinstance(message, HumanMessage) and isinstance(message.content, str):
            if message.content.startswith(prefixes):
                return True
        elif isinstance(message, ToolMessage) and isinstance(message.content, str):
            if _is_cleared(message.content):
                return True
    return False


def _dump_messages(messages: list) -> tuple[str, bytes]:
    from .checkpointer import FileCheckpointer

    kind, data = FileCheckpointer.serde.dumps_typed(list(messages))
    if isinstance(data, str):
        data = data.encode("utf-8")
    return kind, bytes(data)


def _load_messages(kind: str, data: bytes) -> list:
    from .checkpointer import FileCheckpointer

    return list(FileCheckpointer.serde.loads_typed((kind, bytes(data))))


def _store_full(
    slug: str, session_id: str, meta: dict, rows: list[dict], nameless_ids: list[str | None],
    tool_rows: list[tuple[int, str, str, dict | None]], tool_ids: list[tuple[str, int]],
    tail_messages: list,
) -> bool:
    tail_kind, tail_data = _dump_messages(tail_messages)
    try:
        conn = _open()
        try:
            with conn:
                for table in ("history_rows", "history_tools", "history_tool_ids", "history_tail"):
                    conn.execute(f"DELETE FROM {table} WHERE slug=? AND session_id=?", (slug, session_id))
                conn.executemany(
                    "INSERT INTO history_rows(slug, session_id, ordinal, row_id, row_digest, row_json, nameless_identity) "
                    "VALUES(?,?,?,?,?,?,?)",
                    [
                        (slug, session_id, ordinal, meta["row_ids"][ordinal], meta["row_digests"][ordinal],
                         _dumps(row), nameless_ids[ordinal] if ordinal < len(nameless_ids) else None)
                        for ordinal, row in enumerate(rows)
                    ],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO history_tools(slug, session_id, key, ordinal, content, diff_json) VALUES(?,?,?,?,?,?)",
                    [
                        (slug, session_id, key, ordinal, content, _dumps(diff) if diff else None)
                        for ordinal, key, content, diff in tool_rows
                    ],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO history_tool_ids(slug, session_id, tool_id, msg_index) VALUES(?,?,?,?)",
                    [(slug, session_id, tool_id, msg_index) for tool_id, msg_index in tool_ids],
                )
                conn.execute(
                    "INSERT INTO history_tail(slug, session_id, payload_type, payload) VALUES(?,?,?,?)",
                    (slug, session_id, tail_kind, tail_data),
                )
                _write_meta_only(conn, slug, session_id, meta)
        finally:
            conn.close()
        _cache_drop(slug, session_id)
        return True
    except Exception as exc:  # noqa: BLE001 — write failure must degrade safely
        if isinstance(exc, sqlite3.Error) and _corrupt(exc):
            _reset_db()
        _log.warning("history_index_store_failed session=%s", session_id, exc_info=True)
        return False


def _build_full_locked(
    slug: str, session_id: str, path: Path, agent_id: str | None, last_error: dict | None,
) -> dict | None:
    from .api.messages_ui import _messages_to_ui
    from .checkpointer import FileCheckpointer
    from .session_meta import _find_meta

    tup = None
    sig = None
    for _ in range(3):
        before = _source_sig(path)
        tup = FileCheckpointer(slug).get_tuple({"configurable": {"thread_id": session_id}})
        after = _source_sig(path)
        if before is not None and before == after:
            sig = after
            break
    if sig is None:
        return None
    checkpoint = tup.checkpoint if tup else None
    channel = (checkpoint or {}).get("channel_values") or {}
    messages = list(channel.get("messages") or [])
    attached = channel.get("attached_files") or []
    meta_row, _ = (_find_meta(session_id) or ({}, None))
    if isinstance(meta_row, dict):
        agent_id = meta_row.get("agent_id")
        last_error = meta_row.get("last_error") if checkpoint else None
    starts: set[int] = set()
    aliases: dict[str, tuple[int, int | None]] = {}
    turn_msgs: list[tuple[int, int]] = []
    turn_contexts: list[tuple[int, set[str]]] = []
    ctx: dict = {}
    rows = _messages_to_ui(
        messages, agent_id, attached, project_slug=slug, session_id=session_id,
        turn_starts=starts, message_aliases=aliases, context_out=ctx,
        turn_start_messages=turn_msgs, turn_contexts=turn_contexts,
    )
    nameless_ids = [
        _digest([row["role"], row["blocks"]]) if not row.get("id") else None
        for row in rows
    ]
    address_rows(rows)
    turn_ids = [
        [ordinal, row.get("turnId") or row["id"]]
        for ordinal, row in enumerate(rows) if row["role"] == "user"
    ]
    notice = rows[0] if rows and str(rows[0].get("id", "")).startswith("microcompact:") else None
    row_ids = [row["id"] for row in rows]
    row_digests = [_digest(row) for row in rows]
    first = int(notice is not None)
    boundaries = sorted({first, *(i for i in starts if first <= i < len(rows))})
    tool_rows = [
        (ordinal, key, block["content"], block.get("diff"))
        for ordinal, _row, _index, block, key in tool_records_numbered(rows)
    ]
    stub_tool_records(rows, session_id=session_id)
    legacy = context_activity.legacy_activity_for_session(slug, session_id, messages)
    disclosure = channel.get("tool_disclosure")
    summary = disclosure.get("summary") if isinstance(disclosure, dict) else None
    if turn_msgs:
        last_local = max(msg_index for msg_index, _ in turn_msgs)
        last_row = next((row_index for msg_index, row_index in turn_msgs if msg_index == last_local), 0)
        tail_messages = messages[last_local:]
        tail_start_msg = last_local
        tail_row_start = last_row
        tail_prefix_glm = next(
            (seen for msg_index, seen in turn_contexts if msg_index == last_local), set(),
        )
    else:
        tail_messages = messages
        tail_start_msg = 0
        tail_row_start = 0
        tail_prefix_glm = set()
    meta = {
        "format": FORMAT,
        "source": sig,
        "indexed_size": sig.get("size"),
        "checkpoint_id": (
            (tup.config or {}).get("configurable", {}).get("checkpoint_id") if tup else None
        ),
        "has_checkpoint": bool(checkpoint),
        "message_count": len(messages),
        "row_ids": row_ids,
        "row_digests": row_digests,
        "starts": sorted(starts),
        "aliases": {key: [value[0], value[1]] for key, value in aliases.items()},
        "notice": notice,
        "last_error": last_error,
        "turn_start_messages": [[msg_index, row_index] for msg_index, row_index in turn_msgs],
        "turn_ids": turn_ids,
        "tail_start_msg": tail_start_msg,
        "tail_row_start": tail_row_start,
        "glm_seen": sorted(ctx.get("glm_seen") or ()),
        "tail_prefix_glm_seen": sorted(tail_prefix_glm),
        "ref_map": ctx.get("ref_map") or {},
        "legacy_activity": legacy,
        "tool_disclosure": summary,
        "attached_files_digest": _digest(attached),
        "agent_id": agent_id,
        "deps": _deps_snapshot(slug, session_id, rows, agent_id),
        "unresolved_web_refs": _unresolved_web_refs(rows),
        "has_web_sources": _has_web_sources(rows),
    }
    if not _store_full(
        slug, session_id, meta, rows, nameless_ids, tool_rows,
        _tool_ids(messages), tail_messages,
    ):
        return None
    return meta


def _load_rows(slug: str, session_id: str, start: int, end: int) -> list[dict] | None:
    if start >= end:
        return []
    try:
        conn = _open()
        try:
            rows = conn.execute(
                "SELECT row_json FROM history_rows WHERE slug=? AND session_id=? "
                "AND ordinal>=? AND ordinal<? ORDER BY ordinal",
                (slug, session_id, start, end),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        _log.warning("history_index_rows_read_failed session=%s", session_id, exc_info=True)
        return None
    if len(rows) != end - start:
        return None
    try:
        return [_loads(row["row_json"]) for row in rows]
    except Exception:  # noqa: BLE001
        return None


def _serve_from_meta(
    meta: dict, slug: str, session_id: str, *, turns: int, before: str | None,
    refresh: str | None, coverage: str | None, revision: str | None,
    target: str | None, last_error: dict | None, include_activity: bool = True,
) -> dict | None:
    row_ids = list(meta.get("row_ids") or [])
    starts = set(meta.get("starts") or ())
    aliases = {key: tuple(value) for key, value in (meta.get("aliases") or {}).items()}
    notice = meta.get("notice")
    row_digests = list(meta.get("row_digests") or [])
    notice_digest = row_digests[0] if notice is not None and row_digests else None
    first = int(notice is not None)
    boundaries = sorted({first, *(i for i in starts if first <= i < len(row_ids))})
    current, cursors = revision_from_digests(
        row_ids, row_digests, set(boundaries), notice_digest, last_error,
    )
    plan = plan_page(
        row_ids, starts, aliases, notice=notice, turns=turns, before=before,
        refresh=refresh, coverage=coverage, revision=revision, target=target,
        current=current, cursors=cursors,
    )
    rows = _load_rows(slug, session_id, plan["start"], plan["end"])
    if rows is None:
        return None
    page = {key: value for key, value in plan.items() if key not in ("start", "end")}
    activity: dict = {}
    if include_activity:
        records = context_activity.history_from_legacy(
            slug, session_id, meta.get("legacy_activity") or [],
        )
        if records:
            activity["context_activity"] = records
        if meta.get("tool_disclosure"):
            activity["tool_disclosure"] = meta["tool_disclosure"]
    effective_error = last_error if meta.get("has_checkpoint", True) else None
    return {
        "ok": True,
        "messages": rows,
        "last_error": effective_error or None,
        "page": page,
        **activity,
    }


def _load_tail(conn: sqlite3.Connection, slug: str, session_id: str) -> list | None:
    row = conn.execute(
        "SELECT payload_type, payload FROM history_tail WHERE slug=? AND session_id=?",
        (slug, session_id),
    ).fetchone()
    if row is None:
        return None
    try:
        return _load_messages(row["payload_type"], row["payload"])
    except Exception:  # noqa: BLE001
        return None


def _try_incremental(
    slug: str, session_id: str, meta: dict, path: Path, sig: dict,
    agent_id: str | None, last_error: dict | None,
) -> dict | None:
    from .checkpointer import FileCheckpointer, _load_typed

    if path.suffix != ".jsonl":
        return None
    old_source = meta.get("source") or {}
    if sig.get("ino") != old_source.get("ino"):
        return None
    indexed_size = meta.get("indexed_size")
    if not isinstance(indexed_size, int) or sig.get("size", 0) <= indexed_size:
        return None
    size = sig["size"]
    prefix_start = max(0, indexed_size - _TAIL_SIG_BYTES)
    try:
        with open(path, "rb") as fh:
            fh.seek(prefix_start)
            prefix_tail = fh.read(indexed_size - prefix_start)
            fh.seek(indexed_size)
            raw = fh.read(size - indexed_size)
    except OSError:
        return None
    if hashlib.sha256(prefix_tail).hexdigest() != old_source.get("tail"):
        return None
    if not raw or not raw.endswith(b"\n"):
        return None
    serde = FileCheckpointer.serde
    appended: list = []
    prev_cid = meta.get("checkpoint_id")
    latest_cid = prev_cid
    disclosure_seen = False
    disclosure = meta.get("tool_disclosure")
    try:
        for line in raw.split(b"\n"):
            if not line.strip():
                continue
            event = _loads(line)
            if not isinstance(event, dict):
                return None
            op = event.get("op")
            if op == "writes":
                continue
            if op != "cp":
                return None
            if event.get("mode") != "delta" or "checkpoint" in event:
                return None
            if event.get("base") != prev_cid:
                return None
            cid = event.get("checkpoint_id")
            if not cid:
                return None
            prev_cid = cid
            latest_cid = cid
            channels = event.get("channels") or {}
            msg_channel = channels.get("messages")
            if msg_channel is not None:
                if msg_channel.get("mode") != "append":
                    return None
                value = serde.loads_typed(_load_typed(msg_channel["items"]))
                appended.extend(list(value or []))
            for channel, payload in channels.items():
                if channel == "messages":
                    continue
                if payload.get("mode") != "full":
                    return None
                if channel == "attached_files":
                    value = serde.loads_typed(_load_typed(payload["value"]))
                    if _digest(value or []) != meta.get("attached_files_digest"):
                        return None
                elif channel == "agent_id":
                    value = serde.loads_typed(_load_typed(payload["value"]))
                    if value != meta.get("agent_id"):
                        return None
                elif channel == "tool_disclosure":
                    value = serde.loads_typed(_load_typed(payload["value"]))
                    disclosure = value.get("summary") if isinstance(value, dict) else None
                    disclosure_seen = True
    except Exception:  # noqa: BLE001 — malformed/incompatible append → full rebuild
        return None

    if not appended:
        if disclosure_seen and disclosure != meta.get("tool_disclosure"):
            new_meta = {**meta, "tool_disclosure": disclosure, "source": sig,
                        "indexed_size": size, "checkpoint_id": latest_cid}
            return new_meta if _store_meta_only(slug, session_id, new_meta) else None
        new_meta = {**meta, "source": sig, "indexed_size": size, "checkpoint_id": latest_cid}
        return new_meta if _store_meta_only(slug, session_id, new_meta) else None

    if not meta.get("row_ids") or meta.get("message_count", 0) <= 0:
        return None
    if _changes_legacy_activity(appended):
        return None
    old_msg_count = int(meta.get("message_count") or 0)
    if old_msg_count <= 0:
        return None

    from .api.messages_ui import _messages_to_ui, starts_ui_turn

    if starts_ui_turn(appended[0]):
        prefix_len = len(meta["row_ids"])
        tail_start_msg = old_msg_count
        tail_messages = appended
    else:
        prefix_len = int(meta.get("tail_row_start") or 0)
        tail_start_msg = int(meta.get("tail_start_msg") or 0)
        if prefix_len > len(meta["row_ids"]):
            return None
        try:
            conn = _open()
            try:
                old_tail = _load_tail(conn, slug, session_id)
                nameless_rows = conn.execute(
                    "SELECT nameless_identity, COUNT(*) AS c FROM history_rows "
                    "WHERE slug=? AND session_id=? AND ordinal<? AND nameless_identity IS NOT NULL "
                    "GROUP BY nameless_identity",
                    (slug, session_id, prefix_len),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
        if old_tail is None or len(old_tail) != old_msg_count - tail_start_msg:
            return None
        tail_messages = [*old_tail, *appended]
    if prefix_len <= 0:
        # Re-projecting the very first turn would need the session's attached
        # files for its first bubble; rebuild from the checkpoint instead.
        return None

    # Prefix nameless counts are needed only when recomputing an existing tail.
    if starts_ui_turn(appended[0]):
        try:
            conn = _open()
            try:
                nameless_rows = conn.execute(
                    "SELECT nameless_identity, COUNT(*) AS c FROM history_rows "
                    "WHERE slug=? AND session_id=? AND ordinal<? AND nameless_identity IS NOT NULL "
                    "GROUP BY nameless_identity",
                    (slug, session_id, prefix_len),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
    prefix_nameless = Counter({
        row["nameless_identity"]: row["c"] for row in nameless_rows
    })
    prefix_turn_id = next(
        (
            turn_id for ordinal, turn_id in reversed(meta.get("turn_ids") or [])
            if ordinal < prefix_len
        ),
        None,
    )

    starts_local: set[int] = set()
    aliases_local: dict[str, tuple[int, int | None]] = {}
    turn_msgs_local: list[tuple[int, int]] = []
    turn_contexts_local: list[tuple[int, set[str]]] = []
    ctx: dict = {}
    new_turn_at_end = starts_ui_turn(appended[0])
    seed_glm = (
        set(meta.get("glm_seen") or ())
        if new_turn_at_end else set(meta.get("tail_prefix_glm_seen") or ())
    )
    seed = {
        "ref_map": meta.get("ref_map") or {},
        "glm_seen": seed_glm,
    }
    tail_rows = _messages_to_ui(
        tail_messages, meta.get("agent_id"), [], project_slug=slug, session_id=session_id,
        turn_starts=starts_local, message_aliases=aliases_local, context_out=ctx,
        turn_start_messages=turn_msgs_local, seed=seed, turn_contexts=turn_contexts_local,
    )
    new_ref_map = ctx.get("ref_map") or {}
    new_ref_keys = set(new_ref_map.keys()) - set(seed["ref_map"].keys())
    if new_ref_keys & set(meta.get("unresolved_web_refs") or ()):
        return None
    if meta.get("has_web_sources") and any(
        key in seed["ref_map"] and seed["ref_map"][key] != value
        for key, value in new_ref_map.items()
    ):
        return None
    nameless_ids = [
        _digest([row["role"], row["blocks"]]) if not row.get("id") else None
        for row in tail_rows
    ]
    address_rows(tail_rows, seen=prefix_nameless, turn_id=prefix_turn_id)
    tail_digests = [_digest(row) for row in tail_rows]
    tool_rows = [
        (prefix_len + ordinal, key, block["content"], block.get("diff"))
        for ordinal, _row, _index, block, key in tool_records_numbered(tail_rows)
    ]
    stub_tool_records(tail_rows, session_id=session_id)

    new_row_ids = [*meta["row_ids"][:prefix_len], *[row["id"] for row in tail_rows]]
    new_row_digests = [*meta["row_digests"][:prefix_len], *tail_digests]
    new_starts = sorted(
        {i for i in meta.get("starts") or () if i < prefix_len}
        | {prefix_len + i for i in starts_local}
    )
    new_aliases = {
        key: list(value) for key, value in (meta.get("aliases") or {}).items()
        if value[0] < prefix_len
    }
    for key, (row_index, block_index) in aliases_local.items():
        new_aliases[key] = [prefix_len + row_index, block_index]
    new_turn_msgs = [
        [msg_index, row_index] for msg_index, row_index in meta.get("turn_start_messages") or []
        if msg_index < tail_start_msg
    ]
    for local_msg, local_row in turn_msgs_local:
        new_turn_msgs.append([tail_start_msg + local_msg, prefix_len + local_row])
    new_turn_ids = [
        [ordinal, turn_id] for ordinal, turn_id in meta.get("turn_ids") or []
        if ordinal < prefix_len
    ]
    for ordinal, row in enumerate(tail_rows):
        if row["role"] == "user":
            new_turn_ids.append([prefix_len + ordinal, row.get("turnId") or row["id"]])

    last_local = max((msg_index for msg_index, _ in turn_msgs_local), default=0)
    tail_prefix_glm = next(
        (seen for msg_index, seen in turn_contexts_local if msg_index == last_local),
        seed_glm,
    )
    new_tail_messages = tail_messages[last_local:]
    new_tail_start_msg = tail_start_msg + last_local
    new_tail_row_start = next(
        (prefix_len + local_row for local_msg, local_row in turn_msgs_local if local_msg == last_local),
        prefix_len,
    )

    tail_tool_ids = _tool_ids(tail_messages)
    prefix_tool_ids = {tool_id for tool_id, _ in tail_tool_ids}
    tail_tool_keys = {key for _ordinal, key, _content, _diff in tool_rows}
    if prefix_tool_ids or tail_tool_keys:
        try:
            conn = _open()
            try:
                if prefix_tool_ids:
                    placeholders = ",".join("?" for _ in prefix_tool_ids)
                    hit = conn.execute(
                        f"SELECT tool_id FROM history_tool_ids WHERE slug=? AND session_id=? "
                        f"AND msg_index<? AND tool_id IN ({placeholders}) LIMIT 1",
                        (slug, session_id, tail_start_msg, *prefix_tool_ids),
                    ).fetchone()
                    if hit is not None:
                        return None
                if tail_tool_keys:
                    placeholders = ",".join("?" for _ in tail_tool_keys)
                    hit = conn.execute(
                        f"SELECT key FROM history_tools WHERE slug=? AND session_id=? "
                        f"AND ordinal<? AND key IN ({placeholders}) LIMIT 1",
                        (slug, session_id, prefix_len, *tail_tool_keys),
                    ).fetchone()
                    if hit is not None:
                        return None
            finally:
                conn.close()
        except sqlite3.Error:
            return None

    new_unresolved = sorted(
        set(meta.get("unresolved_web_refs") or ()) | set(_unresolved_web_refs(tail_rows))
    )
    new_meta = {
        **meta,
        "source": sig,
        "indexed_size": size,
        "checkpoint_id": latest_cid,
        "message_count": old_msg_count + len(appended),
        "row_ids": new_row_ids,
        "row_digests": new_row_digests,
        "starts": new_starts,
        "aliases": new_aliases,
        "turn_start_messages": new_turn_msgs,
        "turn_ids": new_turn_ids,
        "tail_start_msg": new_tail_start_msg,
        "tail_row_start": new_tail_row_start,
        "glm_seen": sorted(ctx.get("glm_seen") or ()),
        "tail_prefix_glm_seen": sorted(tail_prefix_glm),
        "ref_map": ctx.get("ref_map") or {},
        "tool_disclosure": disclosure,
        "last_error": last_error,
        "deps": _deps_after_incremental(meta, slug, session_id, tail_rows, agent_id),
        "unresolved_web_refs": new_unresolved,
        "has_web_sources": bool(meta.get("has_web_sources")) or _has_web_sources(tail_rows),
    }
    tail_kind, tail_data = _dump_messages(new_tail_messages)
    try:
        conn = _open()
        try:
            with conn:
                conn.execute(
                    "DELETE FROM history_rows WHERE slug=? AND session_id=? AND ordinal>=?",
                    (slug, session_id, prefix_len),
                )
                conn.execute(
                    "DELETE FROM history_tools WHERE slug=? AND session_id=? AND ordinal>=?",
                    (slug, session_id, prefix_len),
                )
                conn.execute(
                    "DELETE FROM history_tool_ids WHERE slug=? AND session_id=? AND msg_index>=?",
                    (slug, session_id, tail_start_msg),
                )
                conn.executemany(
                    "INSERT INTO history_rows(slug, session_id, ordinal, row_id, row_digest, row_json, nameless_identity) "
                    "VALUES(?,?,?,?,?,?,?)",
                    [
                        (slug, session_id, prefix_len + ordinal, new_row_ids[prefix_len + ordinal],
                         tail_digests[ordinal], _dumps(row),
                         nameless_ids[ordinal] if ordinal < len(nameless_ids) else None)
                        for ordinal, row in enumerate(tail_rows)
                    ],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO history_tools(slug, session_id, key, ordinal, content, diff_json) VALUES(?,?,?,?,?,?)",
                    [
                        (slug, session_id, key, ordinal, content, _dumps(diff) if diff else None)
                        for ordinal, key, content, diff in tool_rows
                    ],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO history_tool_ids(slug, session_id, tool_id, msg_index) VALUES(?,?,?,?)",
                    [
                        (slug, session_id, tool_id, tail_start_msg + local_index)
                        for tool_id, local_index in tail_tool_ids
                    ],
                )
                conn.execute(
                    "INSERT INTO history_tail(slug, session_id, payload_type, payload) VALUES(?,?,?,?) "
                    "ON CONFLICT(slug, session_id) DO UPDATE SET "
                    "payload_type=excluded.payload_type, payload=excluded.payload",
                    (slug, session_id, tail_kind, tail_data),
                )
                _write_meta_only(conn, slug, session_id, new_meta)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        if _corrupt(exc):
            _reset_db()
        _log.warning("history_index_incremental_write_failed session=%s", session_id, exc_info=True)
        return None
    _cache_drop(slug, session_id)
    return new_meta


def serve_history(
    slug: str, session_id: str, *, turns: int, before: str | None, refresh: str | None,
    coverage: str | None, revision: str | None, target: str | None,
    index: bool = False,
) -> dict | None:
    if not _enabled() or turns is None:
        return None
    try:
        from .checkpointer import existing_checkpoint_path
        from .session_meta import _find_meta

        with _session_lock(slug, session_id):
            meta_row, _ = (_find_meta(session_id) or ({}, None))
            agent_id = meta_row.get("agent_id") if isinstance(meta_row, dict) else None
            last_error = meta_row.get("last_error") if isinstance(meta_row, dict) else None
            path = existing_checkpoint_path(slug, session_id)
            if path is None:
                forget(slug, session_id)
                return None
            sig = _source_sig(path)
            if sig is None:
                return None
            meta = _load_meta(slug, session_id)

            def serve(meta_to_serve: dict) -> dict | None:
                result = _serve_from_meta(
                    meta_to_serve, slug, session_id, turns=turns, before=before,
                    refresh=refresh, coverage=coverage, revision=revision, target=target,
                    last_error=last_error, include_activity=not index,
                )
                if result is not None:
                    return result
                # Missing/corrupt derived rows are rebuildable: drop and rebuild once.
                forget(slug, session_id)
                rebuilt = _build_full_locked(slug, session_id, path, agent_id, last_error)
                if rebuilt is None:
                    return None
                return _serve_from_meta(
                    rebuilt, slug, session_id, turns=turns, before=before, refresh=refresh,
                    coverage=coverage, revision=revision, target=target, last_error=last_error,
                    include_activity=not index,
                )

            if (
                meta is not None and meta.get("source") == sig
                and _deps_valid(meta, agent_id, session_id)
            ):
                return serve(meta)
            if (
                meta is not None and meta.get("source") != sig
                and _deps_valid(meta, agent_id, session_id)
            ):
                updated = _try_incremental(slug, session_id, meta, path, sig, agent_id, last_error)
                if updated is not None:
                    return serve(updated)
            built = _build_full_locked(slug, session_id, path, agent_id, last_error)
            if built is None:
                return None
            return serve(built)
    except Exception:  # noqa: BLE001 — persistent index is an optimization, never a hard dependency
        _log.warning("history_index_serve_failed session=%s", session_id, exc_info=True)
        return None


def serve_tool(slug: str, session_id: str, key: str) -> dict | None:
    if not _enabled():
        return None
    try:
        from .checkpointer import existing_checkpoint_path
        from .session_meta import _find_meta

        with _session_lock(slug, session_id):
            meta_row, _ = (_find_meta(session_id) or ({}, None))
            agent_id = meta_row.get("agent_id") if isinstance(meta_row, dict) else None
            last_error = meta_row.get("last_error") if isinstance(meta_row, dict) else None
            path = existing_checkpoint_path(slug, session_id)
            if path is None:
                forget(slug, session_id)
                return None
            sig = _source_sig(path)
            if sig is None:
                return None
            meta = _load_meta(slug, session_id)
            if meta is None or meta.get("source") != sig:
                if (
                    meta is not None and meta.get("source") != sig
                    and _deps_valid(meta, agent_id, session_id)
                ):
                    updated = _try_incremental(slug, session_id, meta, path, sig, agent_id, last_error)
                    meta = updated
                if meta is None or meta.get("source") != sig:
                    meta = _build_full_locked(slug, session_id, path, agent_id, last_error)
            if meta is None:
                return None
            conn = _open()
            try:
                row = conn.execute(
                    "SELECT content, diff_json FROM history_tools WHERE slug=? AND session_id=? AND key=?",
                    (slug, session_id, key),
                ).fetchone()
            finally:
                conn.close()
            if row is None:
                return None
            return {
                "ok": True,
                "content": row["content"],
                "diff": _loads(row["diff_json"]) if row["diff_json"] else None,
            }
    except Exception:  # noqa: BLE001
        _log.warning("history_index_tool_failed session=%s", session_id, exc_info=True)
        return None
