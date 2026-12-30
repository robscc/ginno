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

from .checkpoint_api import _CheckpointApiMixin
from .checkpoint_cache import _CheckpointCacheMixin
from .checkpoint_delta import _CheckpointDeltaMixin
from .checkpoint_log import (  # noqa: F401  (re-export: moved log helpers/constants)
    _APP_PENDING_CHANNELS,
    _EARLY_KEY,
    _INTERRUPT_CHANNEL,
    _LOG_VERSION,
    _MESSAGES_CHANNEL,
    _MissingTruncateTarget,
    _PATH_LOCKS,
    _PATH_LOCKS_GUARD,
    _msg_id,
    ABANDONED_TURNS,
    CODE_MODE_TURN_KEY,
    DELEGATED_CHAT_OWNER_TURN,
    STOP_HEAL_KEY,
    _dump_typed,
    _event_line,
    _fold_events,
    _fold_onto,
    _header_event,
    _load_typed,
    _checkpoint_mode,
    _path_lock,
    _read_legacy,
    _seg_seq,
    _write_events_atomic,
    checkpoint_code_mode,
    checkpoint_path,
    existing_checkpoint_path,
    legacy_checkpoint_path,
    remove_checkpoint_files,
)

_log = logging.getLogger(__name__)


def _read_log(
    path: Path, *, cache_signature: tuple[int, ...] | None = None,
    early_out: dict[str, list] | None = None,
) -> list[dict]:
    """Fold the whole event log into the entry list (see module docstring).

    2026-11-08 切分感知：主文件首部 seg 事件引用的归档段（<sid>.seg.N.
    jsonl，按 seq 升序）先于主段 fold——与切分前的全量语义完全一致
    （checkpoint_segment.py 的事务顺序保证归档段只被 header 引用后生效）。
    未切分/孤儿归档（header 未引用）天然忽略。
    A ``cache_signature`` allows limited listings to retain a bounded suffix
    when the fold used only the main file and its signature stayed stable.
    """
    # Split on physical LF only. A torn UTF-8 sequence belongs to the last
    # event, and Unicode line separators are legal inside JSON strings.
    lines = path.read_text(encoding="utf-8", errors="surrogateescape").split("\n")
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
        entries = _fold_events(lines, early_out)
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
                a.read_text(encoding="utf-8", errors="surrogateescape").split("\n"))
        except OSError:
            _log.warning("checkpoint_archive_missing path=%s", a)
    all_lines.extend(lines[idx + 1:])  # 主段（跳过 seg header 行）
    return _fold_events(all_lines, early_out)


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
        lines = chunk.decode("utf-8", "surrogateescape").split("\n")
        if start > 0 and lines:
            lines = lines[1:]  # 窗口首行可能被切半
        try:
            entries = _fold_events(lines, early_out, window=True)
        except _MissingTruncateTarget:
            # The target can also live in an archive outside the main file.
            return _read_log(path, early_out=early_out)
        if start == 0:
            return entries
        if entries and _has_full_anchor(entries):
            return entries
        if window >= _TAIL_WINDOW_MAX_B:
            return _read_log(path, early_out=early_out)  # 超长 delta 链：回退全量（正确性优先）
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


class FileCheckpointer(
    _CheckpointCacheMixin, _CheckpointDeltaMixin, _CheckpointApiMixin, BaseCheckpointSaver
):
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

    @staticmethod
    def _repair_tail(fh) -> None:
        """Repair under the append lock. A failed repair must abort the append."""
        size = fh.seek(0, os.SEEK_END)
        if not size:
            return
        fh.seek(-1, os.SEEK_END)
        if fh.read(1) == b"\n":
            return
        pos = size - 1
        while pos:
            step = min(4096, pos)
            pos -= step
            fh.seek(pos)
            if (nl := fh.read(step).rfind(b"\n")) != -1:
                pos += nl + 1
                break
        fh.seek(pos)
        try:
            json.loads(fh.read())
        except json.JSONDecodeError:
            os.ftruncate(fh.fileno(), pos)
        else:
            # Readers already expose a complete final event without its LF.
            fh.write(b"\n")
            fh.flush()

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
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a+b") as fh:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                # Closing the descriptor releases flock even on a failed flush.
                self._repair_tail(fh)
                before = _file_sig(log)
                created = fh.seek(0, os.SEEK_END) == 0
                if created:
                    payload = _event_line(_header_event(session_id)) + payload
                fh.write(payload.encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
                return before, _file_sig(log), created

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
