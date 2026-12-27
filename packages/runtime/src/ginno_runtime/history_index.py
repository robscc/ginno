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

# --------------------------------------------------------------------------- #
# 拆出的子模块（re-export：本模块对外符号面保持不变）
# --------------------------------------------------------------------------- #
from .history_index_db import (  # noqa: F401 — re-export
    FORMAT,
    _LOCKS,
    _LOCKS_GUARD,
    _META_CACHE,
    _META_CACHE_BYTES,
    _META_CACHE_BYTES_MAX,
    _META_CACHE_LOCK,
    _META_CACHE_MAX,
    _SCHEMA,
    _SCHEMA_VERSION,
    _SessionLock,
    _TAIL_SIG_BYTES,
    _cache_drop,
    _cache_get,
    _cache_put,
    _connect,
    _corrupt,
    _db_path,
    _db_sig,
    _dumps,
    _enabled,
    _load_meta,
    _loads,
    _open,
    _reset_db,
    _session_lock,
    _store_meta_only,
    _write_meta_only,
    forget,
)
from .history_index_incremental import _try_incremental  # noqa: F401 — re-export
from .history_index_rows import (  # noqa: F401 — re-export
    _changes_legacy_activity,
    _dep_paths,
    _deps_after_incremental,
    _deps_snapshot,
    _deps_valid,
    _dump_messages,
    _has_web_sources,
    _live,
    _load_messages,
    _load_rows,
    _load_tail,
    _run_cache_sig,
    _serve_from_meta,
    _source_sig,
    _stat_sig,
    _tool_ids,
    _unresolved_web_refs,
)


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
