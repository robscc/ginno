"""On-disk checkpoint log: event folding, tail windows, path helpers.

Split out of ``checkpointer.py`` (structural refactor, no behavior change).
Every name here is re-exported from ``ginno_runtime.checkpointer`` so existing
callers and tests keep importing it from there.

Readers whose module globals are monkeypatched through
``ginno_runtime.checkpointer`` by tests (``_read_log`` / ``_read_tail`` /
``_has_full_anchor`` / ``_TAIL_WINDOW_*`` / ``_bounded_suffix`` /
``_LIST_SUFFIX_BYTES`` / ``_file_sig``) deliberately stay in
``checkpointer.py``: the reader and the constant must live in the same module.
"""

from __future__ import annotations

import base64
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import CheckpointTuple

from ginno_runtime import jsonx as json

from . import paths

_log = logging.getLogger(__name__)

_MESSAGES_CHANNEL = "messages"

_LOG_VERSION = 2

# App-level channels persisted via put_writes for node-internal bookkeeping
# (per-item progress of the parallel gather adapter, stability follow-up
# 2026-08-17). They are crash-durable and readable via get_app_pending, but
# MUST stay invisible to pregel: langgraph treats a task that has pending
# writes as "already finished" and would skip the body node on resume.
_APP_PENDING_CHANNELS = {"parallel_progress"}

# langgraph records a raised interrupt() as a pending write on this channel.
_INTERRUPT_CHANNEL = "__interrupt__"
STOP_HEAL_KEY = "ginno_stop_heal"
CODE_MODE_TURN_KEY = "code_mode_turn_enabled"
DELEGATED_CHAT_OWNER_TURN = "delegated_chat_owner_turn"


def _dump_typed(typed: tuple[str, bytes]) -> dict:
    """Serialize serde's (type_tag, bytes) tuple into JSON-safe dict."""
    type_tag, data = typed
    if isinstance(data, (bytes, bytearray)):
        data = base64.b64encode(data).decode("ascii")
    return {"type": type_tag, "data": data}


def _load_typed(stored: dict) -> tuple[str, bytes]:
    """Reconstruct serde's (type_tag, bytes) tuple from JSON-loaded dict."""
    raw = stored["data"]
    if isinstance(raw, str):
        raw = base64.b64decode(raw)
    return (stored["type"], raw)


def checkpoint_path(project_slug: str, session_id: str) -> Path:
    """Canonical append-log path for a session's checkpoints."""
    return paths.project_sessions_dir(project_slug) / f"{session_id}.jsonl"


def legacy_checkpoint_path(project_slug: str, session_id: str) -> Path:
    """Pre-log single-document checkpoint file (read-only; migrated on write)."""
    return paths.project_sessions_dir(project_slug) / f"{session_id}.json"


def existing_checkpoint_path(project_slug: str, session_id: str) -> Path | None:
    """The file readers must use: the log when present, else the legacy doc."""
    log = checkpoint_path(project_slug, session_id)
    if log.exists():
        return log
    legacy = legacy_checkpoint_path(project_slug, session_id)
    return legacy if legacy.exists() else None


def remove_checkpoint_files(project_slug: str, session_id: str) -> bool:
    """Delete every on-disk form of a session's checkpoints. True if any went.

    2026-11-08 切分感知：归档段（<sid>.seg.N.jsonl）与首次切分备份
    （<sid>.jsonl.bak-first）一并清理。"""
    from .context_activity import clear as clear_context_activity

    clear_context_activity(project_slug, session_id)
    try:
        from .history_index import forget as _forget_history_index

        _forget_history_index(project_slug, session_id)
    except Exception:  # noqa: BLE001 — derived index cleanup is best effort
        _log.warning("history_index_forget_failed session=%s", session_id, exc_info=True)
    removed = False
    main = checkpoint_path(project_slug, session_id)
    for p in (
        main,
        legacy_checkpoint_path(project_slug, session_id),
    ):
        if not p.exists():
            continue
        try:
            p.unlink()
            removed = True
        except OSError:
            _log.warning("checkpoint_unlink_failed path=%s", p)
    main_gone = not main.exists()
    if main_gone:
        # 归档段与备份：按名字 glob（主文件删了它们也不该留）
        import glob as _glob

        for pat in (f"{session_id}.seg.*.jsonl", f"{session_id}.jsonl.bak-*"):
            for extra in _glob.glob(str(main.parent / pat)):
                try:
                    Path(extra).unlink()
                    removed = True
                except OSError:
                    _log.warning("checkpoint_unlink_failed path=%s", extra)
    return removed


def _header_event(session_id: str) -> dict:
    return {"op": "header", "v": _LOG_VERSION, "session_id": session_id}


def _event_line(event: dict) -> str:
    """One JSONL line (jsonx/orjson escapes newlines inside payload strings)."""
    return json.dumps(event, default=str, ensure_ascii=False) + "\n"


def _write_events_atomic(path: Path, events: list[dict]) -> None:
    """Whole-log write — migration and clone only; commits append (see _append)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.writelines(_event_line(e) for e in events)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_legacy(path: Path) -> list[dict]:
    doc = json.loads(path.read_text(encoding="utf-8") or "{}")
    if not isinstance(doc, dict):
        return []
    cps = doc.get("checkpoints")
    return [c for c in cps if isinstance(c, dict)] if isinstance(cps, list) else []


class _MissingTruncateTarget(Exception):
    """A window cannot resolve the rewind without older records."""


def _fold_events(
    lines: list[str], early_out: dict[str, list] | None = None, *, window: bool = False,
) -> list[dict]:
    """Fold event lines into the entry list (see module docstring).

    ``early_out`` (write-path hot cache): collects ``writes`` events whose
    checkpoint has not appeared yet. The plain fold drops them at the end;
    the incremental fold needs them because LangGraph can flush a task's
    writes before the checkpoint that owns them, and the next ``put`` must
    attach them exactly as a fresh fold of the log would.

    Torn-tail 语义与整文件一致：仅对最后一行非空行容错（进程在写()与尾
    随换行之间死掉的半行；窗口读时窗口尾=文件尾，语义不变）。"""
    entries: list[dict] = []
    by_id: dict[str, dict] = {}
    early_writes: dict[str, list] = {}
    last = max((i for i, ln in enumerate(lines) if ln.strip()), default=-1)
    for i, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except Exception as exc:
            if i == last:
                # Torn tail: the process died between write() and the trailing
                # newline (or mid-line). Nothing follows it, so no committed
                # event is lost by dropping it.
                _log.warning("checkpoint_torn_tail line=%d", i + 1)
                break
            raise ValueError(
                f"corrupt checkpoint log: unparsable line {i + 1}"
            ) from exc
        if not isinstance(event, dict):
            continue
        op = event.get("op")
        if op == "cp":
            entry = {k: v for k, v in event.items() if k != "op"}
            cid = entry.get("checkpoint_id")
            if not cid:
                continue
            if pending := early_writes.pop(str(cid), None):
                entry.setdefault("pending_writes", []).extend(pending)
            entries.append(entry)
            by_id[str(cid)] = entry
        elif op == "writes":
            cid = str(event.get("checkpoint_id") or "")
            items = event.get("items") or []
            if cid and cid not in by_id:
                # LangGraph can flush task writes before their checkpoint.
                early_writes.setdefault(cid, []).extend(items)
            elif entry := (by_id[cid] if cid else (entries[-1] if entries else None)):
                entry.setdefault("pending_writes", []).extend(items)
        elif op == "truncate":
            early_writes.clear()
            if early_out is not None:
                early_out.clear()
            # rerun_from: the log stays append-only; the folded view drops
            # everything after the cut and re-arms the head for re-execution.
            cid = str(event.get("to") or "")
            idx = next(
                (
                    j
                    for j, c in enumerate(entries)
                    if str(c.get("checkpoint_id")) == cid
                ),
                None,
            )
            if idx is None:
                if window:
                    # The process may restart before the rerun writes a new head.
                    raise _MissingTruncateTarget(cid)
                continue
            del entries[idx + 1 :]
            entries[idx].pop("pending_writes", None)
            by_id = {str(c["checkpoint_id"]): c for c in entries}
        # "header" and unknown ops carry nothing to fold
    if early_out is not None:
        early_out.update(early_writes)
    return entries


def _seg_seq(name: str) -> int:
    """<sid>.seg.N.jsonl 的 N（排序用）。"""
    try:
        return int(name.rsplit(".seg.", 1)[-1].split(".")[0])
    except Exception:  # noqa: BLE001
        return 10**9



# Turn ids abandoned by the stall watchdog (server.py). A detached graph run
# can "revive" later (a hung gateway eventually answering) and would then write
# checkpoints that race — and possibly roll back — any retry turn that ran in
# the meantime. The watchdog registers abandoned turn ids here; aput /
# aput_writes refuse to persist them.
ABANDONED_TURNS: set[str] = set()


def _checkpoint_mode() -> str:
    try:
        from .world_state import context_settings

        return str(context_settings().get("checkpoint_mode", "delta"))
    except Exception:
        return "delta"


def _msg_id(m: Any) -> Any:
    return getattr(m, "id", None)


# Issue #15: the instance-level ``_write_lock`` only serializes writers that
# share one FileCheckpointer object. The runtime is a single process, but a
# session can legitimately be touched by several instances (API + workflow
# engine + tests); those must not interleave their read-modify-write / append
# cycles on the same log file. Key the lock by resolved log path so every
# instance converges on the same mutex. Cross-PROCESS locking (fcntl.flock)
# is applied at write time in ``_append`` — multi-process writers are not a
# supported runtime topology, but a stray second process can no longer tear
# the log either.
_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _path_lock(path: Path) -> threading.RLock:
    key = str(path)
    with _PATH_LOCKS_GUARD:
        lk = _PATH_LOCKS.get(key)
        if lk is None:
            lk = _PATH_LOCKS[key] = threading.RLock()
        return lk



# Private key on cached hot records only (never persisted): writes that are
# waiting for the checkpoint they belong to.
_EARLY_KEY = "_early_writes"


def _fold_onto(record: dict[str, Any], events: list[dict]) -> dict[str, Any]:
    """Fold freshly appended events onto a hot record, copy-on-write.

    Mirrors ``_fold_events`` for the two ops the write path emits (``cp`` and
    ``writes``). Entries already in ``record`` are shared, never mutated: a
    ``writes`` event replaces its target with a shallow copy carrying the
    extended ``pending_writes`` — readers holding the previous record keep a
    consistent view. A ``writes`` event whose checkpoint has not been written
    yet is held under ``_EARLY_KEY`` and attached when that checkpoint
    arrives, exactly as the full fold's ``early_writes`` does (LangGraph can
    flush a task's writes before the checkpoint that owns them).
    """
    entries: list[dict] = list(record.get("checkpoints") or [])
    index = {str(c.get("checkpoint_id")): i for i, c in enumerate(entries)}
    early: dict[str, list] = dict(record.get(_EARLY_KEY) or {})
    for event in events:
        op = event.get("op")
        if op == "cp":
            entry = {k: v for k, v in event.items() if k != "op"}
            cid = entry.get("checkpoint_id")
            if not cid:
                continue
            if pending := early.pop(str(cid), None):
                entry["pending_writes"] = list(entry.get("pending_writes") or []) + list(pending)
            entries.append(entry)
            index[str(cid)] = len(entries) - 1
        elif op == "writes":
            cid = str(event.get("checkpoint_id") or "")
            items = event.get("items") or []
            if cid:
                i = index.get(cid)
                if i is None:
                    early.setdefault(cid, []).extend(items)
                    continue
            else:
                i = len(entries) - 1 if entries else None
            if i is None:
                continue
            target = entries[i]
            entries[i] = {
                **target,
                "pending_writes": [*(target.get("pending_writes") or []), *items],
            }
        else:
            raise ValueError(f"_fold_onto does not handle op={op!r}")
    return {"session_id": record.get("session_id"), "checkpoints": entries, _EARLY_KEY: early}


def checkpoint_code_mode(saved: CheckpointTuple | None, initial_mode: bool) -> bool:
    """Read the graph mode even before the start node has applied the input."""
    if saved is None:
        return initial_mode
    if saved.metadata.get("source") == "input":
        mode = saved.metadata.get(CODE_MODE_TURN_KEY)
        if type(mode) is bool:
            return mode
    mode = saved.checkpoint.get("channel_values", {}).get(CODE_MODE_TURN_KEY)
    return mode if type(mode) is bool else initial_mode
