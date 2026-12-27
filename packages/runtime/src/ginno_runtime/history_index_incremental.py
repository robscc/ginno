"""history_index 的纯追加快路径（_try_incremental）：只重投影受影响的尾 turn。

从 history_index.py 拆出（纯搬移）：history_index 继续 re-export，
外部调用方零改动。
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from collections import Counter
from pathlib import Path


from .history_index_db import (
    _TAIL_SIG_BYTES,
    _cache_drop,
    _corrupt,
    _dumps,
    _loads,
    _open,
    _reset_db,
    _store_meta_only,
    _write_meta_only,
)
from .history_index_rows import (
    _changes_legacy_activity,
    _deps_after_incremental,
    _dump_messages,
    _has_web_sources,
    _load_tail,
    _tool_ids,
    _unresolved_web_refs,
)

_log = logging.getLogger("ginno.history_index")


def _try_incremental(
    slug: str, session_id: str, meta: dict, path: Path, sig: dict,
    agent_id: str | None, last_error: dict | None,
) -> dict | None:
    from .api.sessions.history import (  # 局部 import：api.sessions 反向依赖本包，避免循环
        _digest,
        address_rows,
        stub_tool_records,
        tool_records_numbered,
    )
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
