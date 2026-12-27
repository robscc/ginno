"""Delta encoding / reconstruction mixin for the file checkpointer.

Split out of ``checkpointer.py`` (structural refactor, no behavior change).
``FileCheckpointer`` inherits this; the methods only touch ``self.serde``,
``self.stats`` and other mixin methods.
"""

from __future__ import annotations

import time
from typing import Any

from langgraph.checkpoint.base import Checkpoint, CheckpointTuple
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from .checkpoint_fingerprint import plain
from .checkpoint_log import _dump_typed, _load_typed, _msg_id
from .message_changes import changes_since

_MESSAGES_CHANNEL = "messages"
_APP_PENDING_CHANNELS = {"parallel_progress"}


class _CheckpointDeltaMixin:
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
