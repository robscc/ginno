"""LangGraph BaseCheckpointSaver API mixin for the file checkpointer.

Split out of ``checkpointer.py`` (structural refactor, no behavior change).
``FileCheckpointer`` inherits this; reads/writes go through the mixin methods
in ``checkpoint_cache.py`` / ``checkpoint_delta.py`` and the helpers that stay
in ``checkpointer.py`` (``_read_hot_sig`` / ``_cached_head_tuple`` / ...).
"""

from __future__ import annotations

import asyncio
from typing import Any

from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
)

from .checkpoint_log import (
    _APP_PENDING_CHANNELS,
    _INTERRUPT_CHANNEL,
    ABANDONED_TURNS,
    STOP_HEAL_KEY,
    _dump_typed,
    _load_typed,
    _path_lock,
    checkpoint_path,
    existing_checkpoint_path,
)


class _CheckpointApiMixin:
    # ---- LangGraph BaseCheckpointSaver API (sync) ----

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


    async def alist(
        self, config: dict, *, filter: dict | None = None, before: Any = None, limit: int | None = None
    ) -> Any:
        for tup in await asyncio.to_thread(
            self.list, config, filter=filter, before=before, limit=limit
        ):
            yield tup
