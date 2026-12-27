"""history_index 的读取侧：源签名、展示依赖快照、消息编解码与行/尾页读取。

从 history_index.py 拆出（纯搬移）：history_index 继续 re-export 全部符号，
外部调用方零改动。
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from pathlib import Path


from . import context_activity, paths
from .history_index_db import (
    _TAIL_SIG_BYTES,
    _loads,
    _open,
    _stat_sig,
)

_log = logging.getLogger("ginno.history_index")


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
        from .api.sessions.history import _digest  # 局部 import：api.sessions 反向依赖本包，避免循环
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
    from .api.sessions.history import (  # 局部 import：api.sessions 反向依赖本包，避免循环
        plan_page,
        revision_from_digests,
    )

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
