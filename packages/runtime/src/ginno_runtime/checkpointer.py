"""File-based LangGraph checkpointer (plan E5: incremental snapshots).

Stores checkpoints as an **append-only JSONL log** under
`~/.ginno/projects/<slug>/sessions/<session_id>.jsonl` — one JSON event per
line, so committing a checkpoint is a single ``O_APPEND`` line write instead
of re-serializing and rewriting the whole session document (a 25 MB session
was rewritten in full on every superstep).

Event kinds (v2 log)::

    {"op":"header","v":2,"session_id":"..."}       # first line, informational
    {"op":"cp", <same fields a v1 entry carried>}  # one checkpoint entry
    {"op":"writes","checkpoint_id":"...","items":[{"task_id","channel","value"}]}
    {"op":"truncate","to":"<checkpoint_id>"}       # rerun_from rewind

Reads fold the log in file order into the same ``{"checkpoints": [...]}``
record shape the rest of the class works with, so v1 semantics are preserved:
``writes`` attach to their checkpoint (or the head when no id was passed) and
``truncate`` cuts the folded tail and re-arms the head for re-execution.
The file itself is never rewritten — not even for rerun_from.

Two entry modes coexist inside an entry:

* ``full``   — the whole checkpoint serialized (legacy behavior; also the
  fallback whenever the message history does not extend the parent's, e.g.
  after compaction rewrites it).
* ``delta``  — only the APPENDED messages since the parent checkpoint, plus
  the small non-message channels and checkpoint statics. Reconstruction
  folds deltas over the parent chain (iteratively, in-memory — the file is
  read once per get_tuple). This is what keeps session files from growing
  quadratically: a 400-step session previously stored the full (ever longer)
  history 400 times.

``put_writes`` persists each superstep's writes under the owning checkpoint
entry (crash forensics + groundwork for mid-step resume); get_tuple keeps
returning ``pending_writes=None`` to preserve today's exact resume semantics.

Legacy v1 files (`<session_id>.json`, one JSON document with a
``checkpoints`` list) stay readable and are migrated to the log on the first
write. Readers always prefer the log when both exist.

``settings.context.checkpoint_mode`` = "delta" (default) | "full".
Reads always handle both modes regardless of the setting.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import tempfile
import threading
import time
import uuid
from collections import Counter, OrderedDict
from copy import deepcopy
from sys import getsizeof

try:  # POSIX only (runtime targets macOS/Linux desktop builds)
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]
from pathlib import Path
from typing import Any, NamedTuple

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from ginno_runtime import jsonx as json

from . import paths
from .checkpoint_fingerprint import Fingerprints, plain
from .message_changes import changes_since, revision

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


def _fold_events(lines: list[str], early_out: dict[str, list] | None = None) -> list[dict]:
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
                # 尾窗视图里 target 被窗口切掉：跳过（截掉的死链不影响
                # entries[-1]——truncate 之后必有 re-run 追加的更新链尾）。
                continue
            del entries[idx + 1 :]
            entries[idx].pop("pending_writes", None)
            by_id = {str(c["checkpoint_id"]): c for c in entries}
        # "header" and unknown ops carry nothing to fold
    if early_out is not None:
        early_out.update(early_writes)
    return entries


def _read_log(path: Path, *, cache_signature: tuple[int, ...] | None = None) -> list[dict]:
    """Fold the whole event log into the entry list (see module docstring).

    2026-11-08 切分感知：主文件首部 seg 事件引用的归档段（<sid>.seg.N.
    jsonl，按 seq 升序）先于主段 fold——与切分前的全量语义完全一致
    （checkpoint_segment.py 的事务顺序保证归档段只被 header 引用后生效）。
    未切分/孤儿归档（header 未引用）天然忽略。
    A ``cache_signature`` allows limited listings to retain a bounded suffix
    when the fold used only the main file and its signature stayed stable.
    """
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    # seg header 检测：首 2 行内找 {"op":"seg",...}（首行可能是 v2 header）
    seg = None
    for i, raw in enumerate(lines[:3]):
        try:
            ev = json.loads(raw)
        except Exception:
            break
        if not isinstance(ev, dict):
            break
        if ev.get("op") == "seg":
            seg = (i, ev)
            break
        if ev.get("op") not in ("header",):
            break
    if seg is None:
        entries = _fold_events(lines)
        if cache_signature is not None:
            _remember_list_suffix(path, cache_signature, entries)
        return entries
    idx, ev = seg
    archives = [
        path.parent / str(name)
        for name in (ev.get("archives") or [])
        if str(name)
    ]
    archives.sort(key=lambda p: _seg_seq(p.name))
    all_lines: list[str] = []
    for a in archives:
        try:
            all_lines.extend(
                a.read_text(encoding="utf-8").splitlines())
        except OSError:
            _log.warning("checkpoint_archive_missing path=%s", a)
    all_lines.extend(lines[idx + 1:])  # 主段（跳过 seg header 行）
    return _fold_events(all_lines)


def _seg_seq(name: str) -> int:
    """<sid>.seg.N.jsonl 的 N（排序用）。"""
    try:
        return int(name.rsplit(".seg.", 1)[-1].split(".")[0])
    except Exception:  # noqa: BLE001
        return 10**9


# A bounded suffix of the verified fold, reused only for the same file version.
# Cache copies of the encoded entries. Each listing uses its own record, serde
# and pending-writes policy. Segmented logs and legacy documents use their
# existing readers.
_LIST_SUFFIX_BYTES = 4 * 1024 * 1024
_LIST_CACHE_SIZE = 4


class _ListSnapshot(NamedTuple):
    signature: tuple[int, ...]
    entries: list[dict]
    complete: bool


_LIST_CACHE: OrderedDict[Path, _ListSnapshot] = OrderedDict()
_LIST_CACHE_LOCK = threading.Lock()


def _log_signature(path: Path) -> tuple[int, ...] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _bounded_suffix(entries: list[dict]) -> list[dict]:
    """Choose a suffix within budget before retaining copies of its entries."""
    remaining = _LIST_SUFFIX_BYTES
    for i in range(len(entries) - 1, -1, -1):
        values = [entries[i]]
        while values:
            value = values.pop()
            remaining -= getsizeof(value)
            if remaining < 0:
                return entries[i + 1:]
            if isinstance(value, dict):
                values.extend(value)
                values.extend(value.values())
            elif isinstance(value, list):
                values.extend(value)
    return entries


def _remember_list_suffix(path: Path, signature: tuple[int, ...], entries: list[dict]) -> None:
    # A malformed id anywhere in the fold can make _entries_by_id fail, even
    # for a delta whose entire base chain would otherwise be in the suffix.
    if _log_signature(path) != signature or not all(
        isinstance(entry["checkpoint_id"], str) for entry in entries
    ):
        return
    suffix = _bounded_suffix(entries)
    if not suffix:
        return
    try:
        snapshot = _ListSnapshot(signature, deepcopy(suffix), len(suffix) == len(entries))
    except RecursionError:
        return
    with _LIST_CACHE_LOCK:
        _LIST_CACHE[path] = snapshot
        _LIST_CACHE.move_to_end(path)
        if len(_LIST_CACHE) > _LIST_CACHE_SIZE:
            _LIST_CACHE.popitem(last=False)


# ---- 尾窗读（2026-11-08 切换会话卡顿治理） ---------------------------------
#
# 全量 fold 对 516MB 级日志是 O(日志)（实测 1.2s），而热路径（get_tuple 无
# id / get_pending_interrupt / put 的 record 读）只需要「最新 checkpoint 及
# 其 delta 链到最近 full 锚点」。尾窗读保留所有完整事件，包含可能先于
# 首条 cp 提交的 writes；链锚不在窗口内则翻倍重试，
# 上限后回退全量。零双写零缓存——纯函数，任何异常回退现状路径。

_TAIL_WINDOW_MIN_B = 4 * 1024 * 1024
_TAIL_WINDOW_MAX_B = 64 * 1024 * 1024


def _has_full_anchor(entries: list[dict]) -> bool:
    """entries[-1] 沿 base 链能否在窗口内回溯到 full 锚点。"""
    if not entries:
        return True
    by_id = {str(c.get("checkpoint_id")): c for c in entries}
    cur = entries[-1]
    seen: set[str] = set()
    while cur.get("mode", "full") == "delta" and "checkpoint" not in cur:
        cid = str(cur.get("checkpoint_id"))
        if cid in seen:
            return True  # 环——交给 _reconstruct 的守卫报错，不当缺锚
        seen.add(cid)
        base = by_id.get(str(cur.get("base")))
        if base is None:
            return False
        cur = base
    return True


def _fork_chain(path: Path, target: str | None = None) -> list[dict] | None:
    """Read only the head's dependency chain. Fork never resumes pending writes.

    Scan backwards in blocks, including oversized lines, stopping at a full anchor.
    A truncate at the tip selects its target instead of the discarded suffix.
    Return None for legacy/segmented chains needing the ordinary reader.
    """
    chain = []
    wanted = target
    last = True
    with path.open("rb") as stream:
        pos = stream.seek(0, os.SEEK_END)
        fragments = []
        while pos:
            size = min(pos, _TAIL_WINDOW_MIN_B)
            pos -= size
            stream.seek(pos)
            parts = stream.read(size).split(b"\n")
            for i in range(len(parts) - 1, -1, -1):
                if i == 0 and pos:
                    fragments.append(parts[i])
                    break
                raw = parts[i]
                if fragments:
                    raw = b"".join([raw, *reversed(fragments)])
                    fragments.clear()
                if not raw.strip():
                    continue
                try:
                    event = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeError):
                    if not last:
                        raise
                    last = False  # Same torn-tail tolerance as _fold_events.
                    continue
                last = False
                if not isinstance(event, dict):
                    continue
                if event.get("op") == "truncate" and wanted is None:
                    wanted = event.get("to")
                if event.get("op") != "cp" or not event.get("checkpoint_id"):
                    continue
                if wanted is not None and event["checkpoint_id"] != wanted:
                    continue
                chain.append(event)
                if event.get("mode") != "delta" or "checkpoint" in event:
                    return chain[::-1]
                wanted = event.get("base")
                if not wanted:
                    return None
    return None


def _read_tail(path: Path, early_out: dict[str, list] | None = None) -> list[dict]:
    """尾部窗口 fold（热路径读）。结构见上方设计注释。"""
    import os as _os

    try:
        size = _os.path.getsize(path)
    except OSError:
        return []
    window = _TAIL_WINDOW_MIN_B
    while True:
        start = max(0, size - window)
        with open(path, "rb") as fh:
            fh.seek(start)
            chunk = fh.read(size - start)
        lines = chunk.decode("utf-8", "replace").splitlines()
        if start > 0 and lines:
            lines = lines[1:]  # 窗口首行可能被切半
        entries = _fold_events(lines, early_out)
        if start == 0:
            return entries
        if entries and _has_full_anchor(entries):
            return entries
        if window >= _TAIL_WINDOW_MAX_B:
            return _read_log(path)  # 超长 delta 链：回退全量（正确性优先）
        window *= 4


def load_entries(path: Path) -> list[dict]:
    """Checkpoint entries stored in ``path`` (v2 JSONL log or v1 document)."""
    return _read_log(path) if path.suffix == ".jsonl" else _read_legacy(path)


def clone_checkpoint(
    project_slug: str, source_session_id: str, target_session_id: str
) -> Path | None:
    """Copy a session's checkpoint history onto another thread id (retry and
    rerun forks), retagging the embedded session id. Always writes the
    canonical log, so cloning a v1 source migrates it for the fork too.
    Returns the new path, or None when the source has no checkpoint file."""
    src = existing_checkpoint_path(project_slug, source_session_id)
    if src is None:
        return None
    dst = checkpoint_path(project_slug, target_session_id)
    _write_events_atomic(
        dst,
        [_header_event(target_session_id)]
        + [{**e, "op": "cp"} for e in load_entries(src)],
    )
    try:
        legacy_checkpoint_path(project_slug, target_session_id).unlink()
    except OSError:
        pass
    return dst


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


def _file_sig(path: Path) -> tuple[int, int, int] | None:
    """Identity of a log file's current on-disk state: (inode, mtime_ns, size).

    Every write path changes the size (append) or the mtime (truncate, atomic
    rewrite, segment rotation), so a changed signature always means "re-read".
    Same invalidation contract as ``FileCheckpointer._TUPLE_CACHE``.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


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


class FileCheckpointer(BaseCheckpointSaver):
    """One append-only JSONL log per session (see module docstring)."""

    serde = JsonPlusSerializer()
    def __init__(self, project_slug: str, surface_pending_writes: bool = False) -> None:
        super().__init__()
        self.project_slug = project_slug
        self.stats = Counter()
        self.fast_path = os.getenv("GINNO_CHECKPOINT_FAST", "1") != "0"
        self.shadow = os.getenv("GINNO_CHECKPOINT_SHADOW") == "1"
        # When True, get_tuple returns stored put_writes (minus app-level
        # channels) so langgraph gets its standard mid-step resume semantics:
        # tasks that already completed inside an interrupted superstep are not
        # re-executed. The workflow engine opts in; chat keeps the historical
        # pending_writes=None behavior for byte-identical resume semantics.
        self.surface_pending_writes = surface_pending_writes
        # Serializes read-modify-write cycles on the session file. aput and
        # aput_writes run on thread-pool executors and LangGraph may drive them
        # concurrently (e.g. the interrupted superstep); without this lock the
        # two writers race and one checkpoint entry is silently lost. Reads are
        # lock-free: _write is atomic (temp+rename), so readers always see a
        # complete file.
        self._write_lock = threading.RLock()
        # (session, UI turn, prior checkpoint). Empty checkpoint denotes a fresh chat.
        self.fork_boundary: tuple[str, str, str] | None = None
        paths.project_sessions_dir(project_slug).mkdir(parents=True, exist_ok=True)

    def _read(self, session_id: str) -> dict[str, Any]:
        path = existing_checkpoint_path(self.project_slug, session_id)
        if path is None:
            return {"session_id": session_id, "checkpoints": []}
        return {"session_id": session_id, "checkpoints": load_entries(path)}

    # Retain only encoded records. Each caller gets independent state and its
    # own pending-writes policy, including on cache hits across instances.
    _TUPLE_CACHE: OrderedDict[tuple[str, str], tuple[tuple[int, ...], dict]] = OrderedDict()
    _TUPLE_CACHE_LOCK = threading.Lock()
    _TUPLE_CACHE_BUDGET = 64 * 1024 * 1024
    _TUPLE_CACHE_BYTES: "dict[tuple[str, str], int]" = {}
    _TUPLE_CACHE_TOTAL = 0

    # ---- 写路径热缓存（2026-12-12 回合循环开销治理）----
    # 剖析（100 轮工具调用、零耗时假模型）：单次 put 约 30ms，其中 _read_hot
    # 的尾窗 fold 约 16ms、_try_messages_delta 的父链物化 + 前缀指纹约 10ms。
    # 两者都是「磁盘上不可变内容的纯函数」，在一次写和下一次写之间反复重算。
    #
    # _HOT：_read_hot 的尾窗 fold 结果，类级共享（sessions.py 等每请求新建
    # 实例），按 (slug, sid) 存、按 _file_sig 校验。任何改动文件的操作都会
    # 改变签名（另一个实例/进程的写入、truncate_to、原子重写、切段）→ 失效
    # 回源。本进程自己的追加由 _commit_hot 把刚提交的事件按 _fold_events
    # 的同一规则折叠到旧记录上（copy-on-write，见 _fold_onto）；提交前后
    # 的签名与缓存签名对不上时一律丢弃缓存，绝不带着不确定的状态续用。
    #
    # _PARENT：_try_messages_delta 需要的父检查点物化结果与消息字节指纹，
    # 按 checkpoint_id 缓存。条目一旦落盘就不会变（truncate 只改折叠视图）。
    # 线性追加时每次 put 的父都是上一次刚写的检查点，所以不是「读时查找」
    # 而是「写时递增」：put 提交后 _seed_parent 用刚写入的增量在父视图上
    # 折出 新检查点的视图与指纹（与磁盘重建走同一个 _apply_delta），下一次
    # put 直接命中，不再走 delta 链、不再重算父侧指纹。冷启动（或缓存被
    # 外部写入打掉后）的第一次从日志推导。签名变化即整体重建。
    #
    # Only decoded log data is cached. Reducer provenance narrows eligibility
    # but never exempts live values from comparison against that data.
    _HOT: "OrderedDict[tuple[str, str], tuple[tuple[int, int, int], dict]]" = OrderedDict()
    _HOT_LOCK = threading.Lock()
    # Allow more small active sessions without retaining eight giant logs.
    # File size is a conservative proxy for encoded tail size, not an RSS cap.
    _HOT_MAX = 8
    _LOG_BUDGET = 128 * 1024 * 1024
    _PARENT: "OrderedDict[tuple[str, str], dict[str, Any]]" = OrderedDict()
    _PARENT_LOCK = threading.Lock()
    _PARENT_MAX_SESSIONS = _HOT_MAX
    _PARENT_KEEP = 4
    # Process-wide retained fingerprint budget, including list/tuple overhead.
    _FP_BUDGET = 32 * 1024 * 1024

    @classmethod
    def _trim_sessions(cls, cache, limit, signature):
        # Preserve the old two-session working set even for very large logs.
        while len(cache) > limit or (
            len(cache) > 2 and sum(signature(v)[2] for v in cache.values()) > cls._LOG_BUDGET
        ):
            cache.popitem(last=False)

    @staticmethod
    def _hot_key(project_slug: str, session_id: str) -> tuple[str, str]:
        return (project_slug, str(session_id))

    def _drop_caches(self, session_id: str) -> None:
        """Forget every cached view of this session's log (truncate / rewrite)."""
        key = self._hot_key(self.project_slug, session_id)
        with FileCheckpointer._HOT_LOCK:
            FileCheckpointer._HOT.pop(key, None)
        with FileCheckpointer._PARENT_LOCK:
            FileCheckpointer._PARENT.pop(key, None)

    def _peek_hot_sig(self, session_id: str) -> tuple[int, int, int] | None:
        key = self._hot_key(self.project_slug, session_id)
        with FileCheckpointer._HOT_LOCK:
            hit = FileCheckpointer._HOT.get(key)
            return hit[0] if hit is not None else None

    def _commit_hot(
        self,
        session_id: str,
        events: list[dict],
        sig_used: tuple[int, int, int] | None,
        bracket: "tuple[tuple[int, int, int] | None, tuple[int, int, int] | None, bool] | None",
    ) -> bool:
        """Advance the caches over our own append, or drop them when unsure.

        Returns True when the caches now describe the log as of this append.

        ``sig_used`` is the signature the hot record was read under; ``before``
        / ``after`` bracket the append (both taken while holding the path
        lock, so no other writer can sit between them). The caches advance
        only when all three line up with what is cached — a torn tail trimmed
        by _repair_tail, a concurrent foreign write, or a cold read all fall
        back to "drop and re-read next time". The one cold case that is
        still exact is a log created by this very append (``created``): it
        then holds nothing but the events being folded.
        """
        before, after, created = bracket or (None, None, False)
        key = self._hot_key(self.project_slug, session_id)
        with FileCheckpointer._HOT_LOCK:
            hit = FileCheckpointer._HOT.get(key)
            continued = (
                after is not None
                and hit is not None
                and hit[0] == sig_used
                and sig_used == before
            )
            fresh = after is not None and created and hit is None and sig_used is None
            if continued or fresh:
                base = hit[1] if continued else {"session_id": session_id, "checkpoints": []}
                FileCheckpointer._HOT[key] = (after, _fold_onto(base, events))
                FileCheckpointer._HOT.move_to_end(key)
                self._trim_sessions(self._HOT, self._HOT_MAX, lambda hit: hit[0])
            else:
                FileCheckpointer._HOT.pop(key, None)
        with FileCheckpointer._PARENT_LOCK:
            parent = FileCheckpointer._PARENT.get(key)
            if parent is None:
                return continued or fresh
            advanced = (continued or fresh) and parent["sig"] == before
            if advanced:
                parent["sig"] = after  # existing entries are immutable: stay valid
            else:
                FileCheckpointer._PARENT.pop(key, None)
        return continued or fresh

    def _parent_cache(self, session_id: str, expected) -> dict[str, Any] | None:
        """Per-session cache of materialized parents, rebuilt when the file changed."""
        path = existing_checkpoint_path(self.project_slug, session_id)
        if path is None or path.suffix != ".jsonl":
            return None
        sig = _file_sig(path)
        if sig is None or sig != expected:
            return None
        key = self._hot_key(self.project_slug, session_id)
        with FileCheckpointer._PARENT_LOCK:
            cache = FileCheckpointer._PARENT.get(key)
            if cache is None or cache["sig"] != sig:
                cache = {"sig": sig, "cps": OrderedDict(), "fps": OrderedDict(), "revisions": {}}
                FileCheckpointer._PARENT[key] = cache
            FileCheckpointer._PARENT.move_to_end(key)
            self._trim_sessions(self._PARENT, self._PARENT_MAX_SESSIONS, lambda c: c["sig"])
            return cache

    def _parent_view(self, session_id, record, entry, seed):
        cid = str(entry["checkpoint_id"])
        cache = self._parent_cache(session_id, seed.get("signature"))
        parent = None
        if cache is not None:
            with self._PARENT_LOCK:
                parent = cache["cps"].get(cid)
                fp = cache["fps"].get(cid)
                if parent is not None and fp is not None:
                    seed["revision"] = cache["revisions"].get(cid)
                    self.stats["parent_hits"] += 1
                    return parent, fp
        self.stats["parent_misses"] += 1
        if parent is None:
            try:
                parent = self._reconstruct_checkpoint(record, entry)
            except Exception:
                return None, None
        msgs = (parent.get("channel_values") or {}).get(_MESSAGES_CHANNEL) or []
        fp = self._fingerprints(msgs)
        self._parent_store(cache, cid, parent, fp)
        return parent, fp

    @classmethod
    def fingerprint_bytes(cls):
        with cls._PARENT_LOCK:
            return sum(fp.size for c in cls._PARENT.values() for fp in c["fps"].values())

    def _parent_store(self, cache, cid, materialized, fp, version=None):
        if cache is None:
            return
        with self._PARENT_LOCK:
            cache["cps"][cid] = materialized
            cache["cps"].move_to_end(cid)
            cache["revisions"][cid] = version
            while len(cache["cps"]) > self._PARENT_KEEP:
                old, _ = cache["cps"].popitem(last=False)
                cache["revisions"].pop(old, None)
                cache["fps"].pop(old, None)
            cache["fps"].pop(cid, None)
            if fp.size <= self._FP_BUDGET:
                cache["fps"][cid] = fp
            else:
                self.stats["over_budget"] += 1
            total = sum(f.size for c in self._PARENT.values() for f in c["fps"].values())
            # Shed older versions before stealing another active session's head.
            for keep in (1, 0):
                for c in self._PARENT.values():
                    while total > self._FP_BUDGET and len(c["fps"]) > keep:
                        total -= c["fps"].popitem(last=False)[1].size
                        self.stats["fp_evictions"] += 1

    def _fingerprints(self, messages, prefix=None):
        start = time.perf_counter_ns()
        fp = Fingerprints(messages, self.serde.dumps_typed, prefix)
        self.stats["serialized"] += len(messages) - len(prefix or ())
        self.stats["fingerprint_ns"] += time.perf_counter_ns() - start
        return fp

    def _seed_parent(self, session_id, cid, entry, seed, signature, version):
        """Decode committed bytes only. Never retain references to the live graph."""
        try:
            cache = self._parent_cache(session_id, signature)
            if cache is None:
                return
            if entry["mode"] == "full":
                materialized = self.serde.loads_typed(_load_typed(entry["checkpoint"]))
            else:
                materialized = self._apply_delta(seed["parent_cp"], entry)
            msgs = (materialized.get("channel_values") or {}).get(_MESSAGES_CHANNEL) or []
            fp = self._fingerprints(msgs, seed.get("prefix") if entry["mode"] == "delta" else None)
            self._parent_store(cache, cid, materialized, fp, version)
        except Exception:
            # Already durable. A cache failure must not prompt a second append.
            self._drop_caches(session_id)
            _log.warning("checkpoint_seed_failed session=%s", session_id, exc_info=True)

    def _read_hot(self, session_id: str) -> dict[str, Any]:
        return self._read_hot_sig(session_id)[0]

    def _read_hot_sig(self, session_id: str) -> tuple[dict[str, Any], tuple[int, int, int] | None]:
        """热路径读（2026-11-08 切换会话卡顿治理）：尾部窗口 fold——热路径
        （get_tuple 无 id / get_pending_interrupt / get_app_pending / put 的
        record 读）只需要最新 checkpoint 及其 delta 链锚；O(日志) → O(窗口)。
        结构异常（corrupt 等）回退全量读保持既有报错语义。带指定
        checkpoint_id 的 get_tuple 和 truncate_to 走全量 _read。"""
        path = existing_checkpoint_path(self.project_slug, session_id)
        if path is None:
            return {"session_id": session_id, "checkpoints": []}, None
        if path.suffix != ".jsonl":
            # v1 legacy 单文档（.json）：无事件流可尾读，走全量（含
            # _read_legacy 兼容；首个 commit 时 _append 会折叠迁移）。
            return self._read(session_id), None
        key = self._hot_key(self.project_slug, session_id)
        sig = _file_sig(path)
        if sig is not None:
            with FileCheckpointer._HOT_LOCK:
                hit = FileCheckpointer._HOT.get(key)
                if hit is not None and hit[0] == sig:
                    FileCheckpointer._HOT.move_to_end(key)
                    return hit[1], sig
        early: dict[str, list] = {}
        try:
            entries = _read_tail(path, early)
        except Exception:  # noqa: BLE001 — 窗口读任何异常回退全量（现状语义）
            _log.warning("checkpoint_tail_window_fallback session=%s",
                         session_id, exc_info=True)
            entries = load_entries(path)
        record = {"session_id": session_id, "checkpoints": entries}
        if early:
            record[_EARLY_KEY] = early
        cached = None
        if sig is not None:
            # 只在文件仍是读时的状态时登记：读期间有写入 → 签名已变，下次再读。
            with FileCheckpointer._HOT_LOCK:
                if _file_sig(path) == sig:
                    FileCheckpointer._HOT[key] = (sig, record)
                    FileCheckpointer._HOT.move_to_end(key)
                    self._trim_sessions(self._HOT, self._HOT_MAX, lambda hit: hit[0])
                    cached = sig
        return record, cached

    def _migrate_legacy(self, session_id: str) -> None:
        """Fold a v1 single-document file into the append log (one-time)."""
        log = checkpoint_path(self.project_slug, session_id)
        legacy = legacy_checkpoint_path(self.project_slug, session_id)
        if log.exists() or not legacy.exists():
            return
        _write_events_atomic(
            log,
            [_header_event(session_id)]
            + [{**e, "op": "cp"} for e in _read_legacy(legacy)],
        )
        try:
            legacy.unlink()
        except OSError:
            _log.warning("checkpoint_legacy_unlink_failed path=%s", legacy)

    def _repair_tail(self, log: Path) -> None:
        """Drop a torn last line left by a crash mid-append.

        Readers already ignore an unparsable LAST line, but a later append
        would turn that line into interior corruption — which they refuse to
        skip. Trimming the incomplete tail before every commit keeps the log
        parseable after a crash (only the uncommitted event is lost)."""
        try:
            with open(log, "rb+") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if size == 0:
                    return
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) == b"\n":
                    return
                pos = size - 1
                while pos > 0:
                    step = min(4096, pos)
                    pos -= step
                    fh.seek(pos)
                    if (nl := fh.read(step).rfind(b"\n")) != -1:
                        os.truncate(log, pos + nl + 1)
                        return
                os.truncate(log, 0)
        except OSError:
            _log.warning("checkpoint_tail_repair_failed path=%s", log)

    def _append(
        self, session_id: str, events: list[dict]
    ) -> tuple[tuple[int, int, int] | None, tuple[int, int, int] | None, bool]:
        """Commit events as one O_APPEND write — never a full-file rewrite.

        Returns ``(before, after, created)``: the log's file signatures taken
        while holding the path lock (so the caller can tell whether its cached
        view still lines up with what is on disk — see ``_commit_hot``), and
        whether this append created the log.

        Locking contract (issue #15): the per-path lock serializes all
        instances in this process; ``flock`` extends that to a stray second
        process (POSIX only); ``fsync`` bounds the loss window of a hard
        crash to the events not yet flushed (the tail-repair pass in readers
        covers any line that still ends up torn)."""
        log = checkpoint_path(self.project_slug, session_id)
        # Lock order is ALWAYS instance → path (put/put_writes already hold
        # _write_lock when they call _append; the RLock re-enters cleanly).
        # Acquiring in the opposite order anywhere would deadlock one writer
        # holding the path lock while another holds the instance lock.
        with self._write_lock, _path_lock(log):
            self._migrate_legacy(session_id)
            payload = "".join(_event_line(e) for e in events)
            created = not log.exists()
            if not created:
                self._repair_tail(log)
            else:
                payload = _event_line(_header_event(session_id)) + payload
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as fh:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                before = _file_sig(log)
                try:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                finally:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return before, _file_sig(log), created

    # ---- reconstruction helpers ------------------------------------------- #
    def _entries_by_id(self, record: dict) -> dict[str, dict]:
        return {c["checkpoint_id"]: c for c in record.get("checkpoints", [])}

    def _reconstruct_checkpoint(self, record: dict, entry: dict) -> Checkpoint:
        """Materialize a checkpoint entry (full or delta chain) into a Checkpoint."""
        if entry.get("mode", "full") == "full" or "checkpoint" in entry:
            return self.serde.loads_typed(_load_typed(entry["checkpoint"]))

        # delta: walk the parent chain down to a full anchor, then fold forward.
        chain: list[dict] = [entry]
        seen: set[int] = {id(entry)}
        cur = entry
        by_id = self._entries_by_id(record)
        while cur.get("mode") == "delta" and "checkpoint" not in cur:
            base = by_id.get(cur.get("base"))
            if base is None:
                raise ValueError(
                    f"checkpoint chain broken: missing base {cur.get('base')} "
                    f"for {cur.get('checkpoint_id')}"
                )
            if id(base) in seen:
                # A re-put checkpoint dict reusing its parent's id links an
                # entry to itself; without this guard the walk would spin
                # forever and every read of the session would hang.
                raise ValueError(
                    f"checkpoint chain cycle at {cur.get('checkpoint_id')} "
                    f"(base {cur.get('base')})"
                )
            seen.add(id(base))
            chain.append(base)
            cur = base
        checkpoint = self.serde.loads_typed(_load_typed(chain[-1]["checkpoint"]))
        for delta_entry in reversed(chain[:-1]):
            checkpoint = self._apply_delta(checkpoint, delta_entry)
        return checkpoint

    def _apply_delta(self, base: Checkpoint, delta_entry: dict) -> Checkpoint:
        static = self.serde.loads_typed(_load_typed(delta_entry["static"]))
        base_values = base.get("channel_values") or {}
        # channel_values is rebuilt ONLY from this delta's channels — it must
        # NOT be seeded from ``base``. A delta records exactly the channels
        # present in its own checkpoint's ``channel_values`` (messages as an
        # append diff, everything else full). Langgraph drops consumed trigger
        # channels (``__start__``, ``branch:to:*``) from ``channel_values`` in
        # later checkpoints; inheriting them from the anchor would resurrect
        # stale triggers and corrupt ``StateSnapshot.next`` (the stale
        # ``branch:to:*`` re-fires the agent node on every read).
        values: dict[str, Any] = {}
        for channel, payload in (delta_entry.get("channels") or {}).items():
            if payload.get("mode") == "append":
                extra = self.serde.loads_typed(_load_typed(payload["items"]))
                values[channel] = list(base_values.get(channel) or []) + list(extra)
            else:
                values[channel] = self.serde.loads_typed(_load_typed(payload["value"]))
        static["channel_values"] = values
        return static

    def _msgs_fingerprint(self, msgs: list) -> list:
        """Byte fingerprint of a message list (issue #13 rewrite detection)."""
        return [self.serde.dumps_typed(m) for m in msgs]

    def _matches(self, parent, current, fp, fast):
        """Verify every position, even on tracked append (including third-party nodes)."""
        reused = serialized = 0
        matches = True
        for i, old in enumerate(parent):
            new = current[i]
            if (
                fast and fp.flat[i] and type(old) is type(new)
                and plain(new) and old.__dict__ == new.__dict__
            ):
                reused += 1
                continue
            if _msg_id(old) != _msg_id(new):
                matches = False
                break
            serialized += 1
            if self.serde.dumps_typed(new) != fp[i]:
                matches = False
                break
        self.stats["serialized"] += serialized
        self.stats["reused"] += reused
        self.stats["hits" if reused else "fallbacks"] += 1
        if self.shadow and fast:
            self.stats["shadow_checks"] += 1
            reference = self._msgs_fingerprint(current[:len(parent)]) == self._msgs_fingerprint(parent)
            reference = reference and all(_msg_id(a) == _msg_id(b) for a, b in zip(parent, current))
            self.stats["serialized"] += 2 * len(parent)
            if matches != reference:
                self.stats["shadow_mismatches"] += 1
                self.fast_path = False
                return False
        return matches

    def _try_messages_delta(
        self,
        record: dict,
        parent_id: str,
        checkpoint: Checkpoint,
        *,
        session_id: str | None = None,
        seed: dict | None = None,
    ) -> dict | None:
        """Return a delta entry if the new checkpoint extends the parent's
        message history by pure append; None otherwise (caller stores full)."""
        by_id = self._entries_by_id(record)
        parent_entry = by_id.get(parent_id)
        if parent_entry is None:
            return None
        if session_id is None:  # no cache scope: plain reconstruct
            try:
                parent_cp = self._reconstruct_checkpoint(record, parent_entry)
            except Exception:
                return None
            parent_fp = None
        else:
            parent_cp, parent_fp = self._parent_view(
                session_id, record, parent_entry, seed if seed is not None else {}
            )
        if parent_cp is None:
            return None
        parent_values = parent_cp.get("channel_values") or {}
        new_values = checkpoint.get("channel_values") or {}
        if _MESSAGES_CHANNEL not in new_values:
            return None
        parent_msgs = parent_values.get(_MESSAGES_CHANNEL) or []
        current = new_values[_MESSAGES_CHANNEL]
        new_msgs = list(current or [])
        if len(new_msgs) < len(parent_msgs):
            return None
        changes = changes_since(current, (seed or {}).get("revision"))
        fast = (
            self.fast_path and parent_fp is not None and parent_entry is record["checkpoints"][-1]
            and bool(changes) and all(op == "APPEND" for op in changes)
            and type(self.serde) is JsonPlusSerializer
        )
        if parent_fp is None:
            parent_fp = self._fingerprints(parent_msgs)
        start = time.perf_counter_ns()
        matches = self._matches(parent_msgs, new_msgs, parent_fp, fast)
        self.stats["fingerprint_ns"] += time.perf_counter_ns() - start
        if not matches:
            return None
        if seed is not None:
            seed["parent_cp"] = parent_cp
            seed["prefix"] = parent_fp

        channels: dict[str, dict] = {
            _MESSAGES_CHANNEL: {
                "mode": "append",
                "items": _dump_typed(self.serde.dumps_typed(new_msgs[len(parent_msgs):])),
            }
        }
        for ch, val in new_values.items():
            if ch == _MESSAGES_CHANNEL:
                continue
            channels[ch] = {"mode": "full", "value": _dump_typed(self.serde.dumps_typed(val))}
        static = {k: v for k, v in checkpoint.items() if k != "channel_values"}
        return {
            "mode": "delta",
            "base": parent_id,
            "static": _dump_typed(self.serde.dumps_typed(static)),
            "channels": channels,
        }

    # ---- LangGraph BaseCheckpointSaver API (sync) ----
    def put(
        self,
        config: dict,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:  # type: ignore[override]
        session_id = config["configurable"]["thread_id"]
        cid = str(checkpoint.get("id") or uuid.uuid4().hex)
        # langgraph（锁版 1.2.x）把 PARENT checkpoint id 放在 ``config`` 里，
        # checkpoint dict 不再携带 ``parent_config``（实测：put N+1 的
        # config["configurable"]["checkpoint_id"] == put N 写入的 checkpoint id）。
        # 旧版（<1.x）的 parent_config 兼容读取已随锁版移除——从 parent_config
        # 读父 id 曾静默关掉 delta 模式，每个 superstep 存全量、会话文件平方级膨胀。
        parent_id = config["configurable"].get("checkpoint_id")
        mode = config["configurable"].get(CODE_MODE_TURN_KEY)
        # The first input checkpoint can still carry the previous turn's state.
        if metadata.get("source") == "input" and type(mode) is bool:
            metadata = {**metadata, CODE_MODE_TURN_KEY: mode}
        # Bind the desktop provenance to this session so a copied checkpoint
        # cannot give a fork the original session's delegated-chat access.
        if config["configurable"].get(DELEGATED_CHAT_OWNER_TURN) is True:
            metadata = {**metadata, DELEGATED_CHAT_OWNER_TURN: session_id}
        with self._write_lock, _path_lock(checkpoint_path(self.project_slug, session_id)):
            # aput may have queued this worker before stop. Recheck under the
            # same lock as a later repair so this run cannot replace its head.
            if config["configurable"].get("turn_id") in ABANDONED_TURNS:
                return config
            # 尾窗读：put 只需要链尾做 delta 指纹/parent 推断（2026-11-08
            # 写路径放大治理——全量读曾让每 turn 提交都 O(日志)）。读之前记下
            # 缓存签名：_read_hot 命中时返回的就是这个签名下的记录。
            record, sig_used = self._read_hot_sig(session_id)

            if not parent_id and record.get("checkpoints"):
                # Last resort (direct put() calls carrying no parent info):
                # in a linear flow the parent is the last checkpoint stored.
                # Safe even when the guess is wrong (branch/rewind):
                # ``_try_messages_delta`` re-validates the pure-append
                # invariant and degrades to a full snapshot instead of
                # corrupting the chain.
                parent_id = record["checkpoints"][-1]["checkpoint_id"]

            entry: dict[str, Any] = {
                "checkpoint_id": cid,
                "parent_id": parent_id,
                "metadata": _dump_typed(self.serde.dumps_typed(metadata)),
                "channel_versions": dict(new_versions),
                "ts": time.time(),
            }
            if config["configurable"].get(STOP_HEAL_KEY):
                entry[STOP_HEAL_KEY] = True
            delta = None
            # ``parent_id == cid`` means the same checkpoint dict is being put
            # twice (langgraph never does this; a manual re-put might). A delta
            # onto itself would make the chain cyclic and permanently unreadable.
            seed: dict = {"signature": sig_used}
            if _checkpoint_mode() == "delta" and parent_id and parent_id != cid:
                delta = self._try_messages_delta(
                    record, parent_id, checkpoint, session_id=session_id, seed=seed
                )
            if delta is not None:
                entry.update(delta)
            else:
                entry["mode"] = "full"
                entry["checkpoint"] = _dump_typed(self.serde.dumps_typed(checkpoint))
            event = {**entry, "op": "cp"}
            bracket = self._append(session_id, [event])
            self.stats[entry["mode"]] += 1
            if self._commit_hot(session_id, [event], sig_used, bracket):
                version = revision((checkpoint.get("channel_values") or {}).get(_MESSAGES_CHANNEL))
                self._seed_parent(session_id, cid, entry, seed, bracket[1], version)
        return {"configurable": {"thread_id": session_id, "checkpoint_id": cid}}

    def _tuple_from(self, record: dict, session_id: str, entry: dict) -> Any:
        """Build one CheckpointTuple from a stored entry (shared by get_tuple
        and list)."""
        checkpoint = self._reconstruct_checkpoint(record, entry)
        metadata = self.serde.loads_typed(_load_typed(entry["metadata"]))
        pending = None
        if self.surface_pending_writes:
            # Standard langgraph mid-step resume: completed tasks inside an
            # interrupted superstep are skipped on re-entry. App-level
            # bookkeeping channels are filtered out (see _APP_PENDING_CHANNELS).
            pending = [
                (
                    w.get("task_id") or "",
                    w["channel"],
                    self.serde.loads_typed(_load_typed(w["value"])),
                )
                for w in (entry.get("pending_writes") or [])
                if w.get("channel") not in _APP_PENDING_CHANNELS
            ] or None
        return CheckpointTuple(
            config={"configurable": {"thread_id": session_id, "checkpoint_id": entry["checkpoint_id"]}},
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=(
                {"configurable": {"thread_id": session_id, "checkpoint_id": entry["parent_id"]}}
                if entry.get("parent_id")
                else None
            ),
            pending_writes=pending,
        )

    def get_tuple(self, config: dict) -> Any:
        session_id = config["configurable"]["thread_id"]
        target = config["configurable"].get("checkpoint_id")
        # 无指定 id = 链尾查询（history 端点 / resume 探测，热路径）→ 尾窗；
        # 指定 id（rerun-from-node 等冷路径）→ 全量。
        record = (self._read(session_id) if target
                  else self._read_hot(session_id))
        cps = record.get("checkpoints", [])
        if not cps:
            return None
        if target:
            entry = next((c for c in cps if c["checkpoint_id"] == target), None)
        else:
            entry = cps[-1]
        if not entry:
            return None
        return self._tuple_from(record, session_id, entry)

    def fork_messages(self, session_id: str, target: str | None = None) -> list:
        """Latest committed context only. Never collect earlier turns from old snapshots."""
        if target == "":
            return []
        path = existing_checkpoint_path(self.project_slug, session_id)
        if path and path.suffix == ".jsonl" and path.stat().st_size > _TAIL_WINDOW_MIN_B:
            chain = _fork_chain(path, target)
            if chain:
                checkpoint = self._reconstruct_checkpoint({"checkpoints": chain}, chain[-1])
                return checkpoint.get("channel_values", {}).get("messages") or []
        if target:
            head = self.get_tuple({"configurable": {"thread_id": session_id, "checkpoint_id": target}})
            if head is None:
                raise ValueError("Fork boundary no longer available")
        else:
            head = self._cached_head_tuple({"configurable": {"thread_id": session_id}})
        return (head.checkpoint.get("channel_values", {}).get("messages") or []) if head else []

    def _cached_head_tuple(self, config: dict) -> Any:
        """Reuse the encoded tail, never a previously returned mutable tuple."""
        session_id = config["configurable"]["thread_id"]
        path = existing_checkpoint_path(self.project_slug, session_id)
        if path is None or path.suffix != ".jsonl" or (sig := _log_signature(path)) is None:
            return self.get_tuple(config)
        key = (self.project_slug, session_id)
        with FileCheckpointer._TUPLE_CACHE_LOCK:
            hit = FileCheckpointer._TUPLE_CACHE.get(key)
            if hit and hit[0] == sig:
                FileCheckpointer._TUPLE_CACHE.move_to_end(key)
        if hit and hit[0] == sig:
            record = hit[1]
            return self._tuple_from(record, session_id, record["checkpoints"][-1])
        record = self._read_hot(session_id)
        if not record["checkpoints"]:
            return None
        tup = self._tuple_from(record, session_id, record["checkpoints"][-1])
        if _log_signature(path) != sig:
            return tup
        size = 0
        stack = [record]
        while stack:
            value = stack.pop()
            size += getsizeof(value)
            if isinstance(value, dict):
                stack.extend(value.keys())
                stack.extend(value.values())
            elif isinstance(value, list):
                stack.extend(value)
        with FileCheckpointer._TUPLE_CACHE_LOCK:
            prev = FileCheckpointer._TUPLE_CACHE_BYTES.get(key, 0)
            FileCheckpointer._TUPLE_CACHE[key] = (sig, record)
            FileCheckpointer._TUPLE_CACHE.move_to_end(key)
            FileCheckpointer._TUPLE_CACHE_BYTES[key] = size
            FileCheckpointer._TUPLE_CACHE_TOTAL += size - prev
            while (
                len(FileCheckpointer._TUPLE_CACHE) > 8
                or FileCheckpointer._TUPLE_CACHE_TOTAL > FileCheckpointer._TUPLE_CACHE_BUDGET
            ):
                evicted_key, _ = FileCheckpointer._TUPLE_CACHE.popitem(last=False)
                FileCheckpointer._TUPLE_CACHE_TOTAL -= FileCheckpointer._TUPLE_CACHE_BYTES.pop(evicted_key, 0)
        return tup

    def get_pending_interrupt(self, config: dict) -> list | None:
        """The parked turn's interrupt(s), or None if the graph is not suspended.

        Read-only companion for the reconnect re-emit in ``api/stream.py``. That
        path used ``graph.aget_state().tasks[].interrupts``, which is unreliable
        here for two independent reasons:

        * ``get_tuple`` hides pending writes by default (see
          ``surface_pending_writes``), so langgraph rebuilds no interrupts; and
        * even with them surfaced it still misses the common case — an interrupt
          raised inside the ``tools`` node gets one extra WRITE-LESS checkpoint
          committed on top of it, so the newest entry carries no
          ``__interrupt__``. (Measured: a permission-node interrupt lands on the
          newest entry, a tools-node one — every ``ask_user``, and
          ``workflow_propose_edit`` — lands one entry back.)

        Liveness rule: walk back to the newest entry that has ANY pending
        writes. ``__interrupt__`` there means the graph is still suspended; any
        ordinary channel write means the turn moved on. A stop heal also
        retires the earlier interrupt, even when it emits no pending writes.
        """
        session_id = config["configurable"]["thread_id"]
        record = self._read_hot(session_id)
        for entry in reversed(record.get("checkpoints") or []):
            if entry.get(STOP_HEAL_KEY):
                return None
            writes = entry.get("pending_writes") or []
            if not writes:
                continue
            for w in writes:
                if w.get("channel") != _INTERRUPT_CHANNEL:
                    continue
                try:
                    return self.serde.loads_typed(_load_typed(w["value"]))
                except Exception:
                    return None
            # Newest writes are ordinary channel updates → the turn is running.
            return None
        return None

    def get_app_pending(self, config: dict, channel: str) -> Any:
        """Latest app-level pending write for ``channel`` (last write wins).

        Companion to :data:`_APP_PENDING_CHANNELS`: nodes persist incremental
        bookkeeping (parallel gather per-item progress) via ``put_writes`` and
        read it back here on re-execution, skipping already-finished work after
        a pause/resume or a crash-retry (the retry endpoint copies the whole
        checkpoint file, pending writes included)."""
        if channel not in _APP_PENDING_CHANNELS:
            return None
        session_id = config["configurable"]["thread_id"]
        record = self._read_hot(session_id)
        cps = record.get("checkpoints", [])
        target = config["configurable"].get("checkpoint_id")
        entries = reversed(cps) if not target else (
            c for c in reversed(cps) if c["checkpoint_id"] == target
        )
        for entry in entries:
            for w in reversed(entry.get("pending_writes") or []):
                if w.get("channel") == channel:
                    try:
                        return self.serde.loads_typed(_load_typed(w["value"]))
                    except Exception:
                        return None
        return None

    def put_writes(self, config: dict, writes: list, task_id: str) -> None:
        """Persist a superstep's writes as log events owned by their checkpoint.

        Stored for crash forensics and future mid-step resume; get_tuple does
        not expose them yet (behavior parity). Serialization failures are
        swallowed — losing the forensics copy must never break a turn.
        """
        try:
            session_id = config["configurable"]["thread_id"]
            cid = (config.get("configurable") or {}).get("checkpoint_id")
            items: list[dict] = []
            for channel, value in writes or []:
                try:
                    items.append(
                        {
                            "task_id": task_id,
                            "channel": channel,
                            "value": _dump_typed(self.serde.dumps_typed(value)),
                        }
                    )
                except Exception:
                    continue
            if items:
                event = {"op": "writes", "checkpoint_id": cid, "items": items}
                # Same instance lock as put: LangGraph flushes several tasks'
                # writes concurrently, and commits must land in file order or
                # the hot cache cannot be extended (it would be dropped and
                # re-read every time two of them interleave).
                with self._write_lock, _path_lock(checkpoint_path(self.project_slug, session_id)):
                    if config["configurable"].get("turn_id") in ABANDONED_TURNS:
                        return
                    sig_used = self._peek_hot_sig(session_id)
                    self._commit_hot(session_id, [event], sig_used, self._append(session_id, [event]))
        except Exception:
            pass

    def truncate_to(self, session_id: str, checkpoint_id: str) -> bool:
        """Make ``checkpoint_id`` the HEAD of the session's history (rerun-from).

        Appends a ``truncate`` event instead of rewriting the file: the folded
        view drops everything after the cut (later supersteps, newer
        interrupts) and clears the head's pending writes so langgraph
        re-executes the node instead of treating it as already finished.
        Returns False when the id is unknown or already the head (parity with
        the previous in-place rewrite, which left the head untouched).
        """
        with self._write_lock, _path_lock(checkpoint_path(self.project_slug, session_id)):
            cps = self._read(session_id).get("checkpoints") or []
            idx = next(
                (
                    i
                    for i, c in enumerate(cps)
                    if str(c.get("checkpoint_id")) == str(checkpoint_id)
                ),
                None,
            )
            if idx is None or idx == len(cps) - 1:
                return False
            self._append(session_id, [{"op": "truncate", "to": checkpoint_id}])
            self._drop_caches(session_id)  # folded view changed: re-read next time
            return True

    # ---- LangGraph BaseCheckpointSaver API (async) ----
    async def aget_tuple(self, config: dict) -> Any:
        # 无指定 id 的链尾查询走编码记录缓存（P0；sessions history / resume
        # 探测等热路径），带 id 冷路径直读。
        if config.get("configurable", {}).get("checkpoint_id"):
            return await asyncio.to_thread(self.get_tuple, config)
        return await asyncio.to_thread(self._cached_head_tuple, config)

    async def aput(
        self,
        config: dict,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> Any:
        if (config.get("configurable") or {}).get("turn_id") in ABANDONED_TURNS:
            return config  # abandoned run: never persist, can't roll back retries
        return await asyncio.to_thread(
            self.put, config, checkpoint, metadata, new_versions
        )

    async def aput_writes(self, config: dict, writes: list, task_id: str) -> None:
        if (config.get("configurable") or {}).get("turn_id") in ABANDONED_TURNS:
            return
        return await asyncio.to_thread(self.put_writes, config, writes, task_id)

    def list(
        self, config: dict, *, filter: dict | None = None, before: Any = None, limit: int | None = None
    ) -> Any:
        """Checkpoint history, newest first (design B P2: run rerun-from-node).

        The entries are already stored append-only with parent links, so a
        listing is just a reverse walk with tuple materialization. ``before``
        is exclusive (langgraph convention: stop at that checkpoint id);
        ``limit`` counts yielded tuples. A broken delta chain skips that entry
        rather than killing the whole listing — history consumers (rerun_from)
        prefer a partial listing over none. ``filter`` (source/step metadata)
        is not supported."""
        session_id = config["configurable"]["thread_id"]
        before_id = None
        if isinstance(before, dict):
            before_id = (before.get("configurable") or before).get("checkpoint_id")
        if limit is not None and limit > 0:
            path = existing_checkpoint_path(self.project_slug, session_id)
            if path is not None and path.suffix == ".jsonl":
                return iter(self._list_limited_log(path.absolute(), session_id, before_id, limit))
        out, _ = self._list_tuples(self._read(session_id), session_id, before_id, limit)
        return iter(out)

    def _list_limited_log(
        self, path: Path, session_id: str, before_id: Any, limit: int
    ) -> list[CheckpointTuple]:
        signature = _log_signature(path)
        with _LIST_CACHE_LOCK:
            snapshot = _LIST_CACHE.get(path)
            if snapshot is not None and snapshot.signature == signature:
                _LIST_CACHE.move_to_end(path)
            else:
                snapshot = None
        if snapshot is not None and (
            snapshot.complete or before_id is not None or len(snapshot.entries) >= limit
        ):
            try:
                cached_entries = deepcopy(snapshot.entries)
            except RecursionError:
                cached_entries = None
            if cached_entries is not None:
                record = {"session_id": session_id, "checkpoints": cached_entries}
                out, complete = self._list_tuples(
                    record, session_id, before_id, limit, partial=not snapshot.complete
                )
                if complete:
                    return out

        record = {
            "session_id": session_id,
            "checkpoints": _read_log(path, cache_signature=signature),
        }
        out, _ = self._list_tuples(record, session_id, before_id, limit)
        return out

    def _list_tuples(
        self, record: dict, session_id: str, before_id: Any, limit: int | None, *, partial: bool = False
    ) -> tuple[list[CheckpointTuple], bool]:
        """Return the tuples and whether this record answered the query."""
        out: list[CheckpointTuple] = []
        for entry in reversed(record.get("checkpoints", [])):
            if before_id is not None and entry.get("checkpoint_id") == before_id:
                return out, True
            try:
                out.append(self._tuple_from(record, session_id, entry))
            except Exception:
                if partial:
                    # The base may be in the discarded prefix. A fresh fold
                    # decides whether to yield or skip this candidate.
                    return [], False
                continue
            if limit is not None and len(out) >= limit:
                return out, True
        return out, not partial

    async def alist(
        self, config: dict, *, filter: dict | None = None, before: Any = None, limit: int | None = None
    ) -> Any:
        for tup in await asyncio.to_thread(
            self.list, config, filter=filter, before=before, limit=limit
        ):
            yield tup
