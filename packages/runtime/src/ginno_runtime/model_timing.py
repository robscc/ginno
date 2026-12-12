"""Model-request latency breakdown — a pure observation side channel.

Why
---
Performance work ("move the checkpoint off the superstep path" and friends)
needs per-request numbers: where the time between two model steps goes, how
long until the first token, how much of a "slow request" was our own back-off.
Each field is measured on the running turn and written to the usage log
(``usage_store.record``) plus one ``model_latency`` log line.

Rules (load-bearing)
--------------------
* No behaviour change. Every function swallows its own errors; call sites
  guard on ``if timing_key`` / ``if timing``. No event is emitted, no frame
  changes, nothing enters the checkpoint.
* Not the custom stream bus. The T3 ``ginno_llm_event`` frames still travel the
  graph's custom channel, but the engine's translation branch was removed
  (2026-11-18: it hung CI on ubuntu), so timing goes through this in-process
  table instead.
* Keyed by session, consumed in order. A session runs one model call at a time
  and every completed call surfaces as exactly one AIMessage in the
  ``updates`` stream (the empty-reply nudge loop returns its intermediate
  replies too), so a per-session FIFO pairs entries with usage records without
  carrying an id through LangGraph. A logical request that fails as a whole
  yields no AIMessage and is dropped by :func:`abandon`.

Fields (milliseconds, ``time.monotonic``)
-----------------------------------------
- ``attempts`` — physical attempts in this logical request (retries included).
- ``wait_ms`` — time spent in our own back-off sleeps between attempts.
- ``total_ms`` — request sent → ``ainvoke`` returned (graph side, exact).
- ``ttfb_ms`` — request sent → first streamed chunk reached the engine.
- ``first_token_ms`` — request sent → first chunk carrying text, reasoning or
  tool-call arguments (skips the empty role / tool-name chunks).
- ``stream_ms`` — first chunk → ``ainvoke`` returned.
- ``gap_ms`` — previous model step returned → this request sent. After tool
  calls it is tool execution + graph overhead (checkpoint write, scheduling,
  prompt rendering); after an in-node nudge it is the node's own turnaround.
- ``tool_ms`` — the part of ``gap_ms`` up to the last ToolMessage of that gap;
  ``gap_ms - tool_ms`` bounds the graph overhead after the tools finished.

Caveats
-------
- ``ttfb_ms`` / ``first_token_ms`` / ``tool_ms`` are stamped when the engine
  consumes the chunk/message, so they include the graph→engine hop (sub-frame
  scale; ``total_ms`` and ``gap_ms`` are graph-side and exact).
- ``gap_ms`` only exists inside one continuous execution segment: the table is
  cleared when a turn segment ends, so a resume after an approval does not
  bill the user's thinking time as overhead.
- Callers that do not consume (CLI, remote sessions) leave entries behind; the
  per-session cap bounds that.
"""

from __future__ import annotations

import time

# Copied into a usage record by usage_store.record — keep in sync with the list above.
TIMING_FIELDS = (
    "attempts",
    "wait_ms",
    "total_ms",
    "ttfb_ms",
    "first_token_ms",
    "stream_ms",
    "gap_ms",
    "tool_ms",
)

# Entries nobody consumes must not grow without bound.
_MAX_PENDING = 8

# session_id -> FIFO of in-flight logical requests, oldest first.
_pending: dict[str, list[dict]] = {}
# session_id -> monotonic time the previous logical request returned.
_last_done: dict[str, float] = {}
# session_id -> monotonic time the last ToolMessage reached the engine.
_last_tool_done: dict[str, float] = {}

_now = time.monotonic  # patched in tests


def begin(key: str) -> None:
    """A logical request starts, before any back-off."""
    try:
        queue = _pending.setdefault(key, [])
        while len(queue) >= _MAX_PENDING:
            queue.pop(0)
        queue.append(
            {
                "prev_done": _last_done.get(key),
                "t_request": None,
                "t_first": None,
                "t_first_token": None,
                "t_response": None,
                "attempts": 0,
                "wait_s": 0.0,
            }
        )
    except Exception:  # noqa: BLE001 — observation never breaks the call
        pass


def attempt_start(key: str) -> None:
    """A physical attempt is about to send, after any back-off."""
    try:
        queue = _pending.get(key)
        if not queue:
            return
        cur = queue[-1]
        cur["t_request"] = _now()
        # Chunks of a failed attempt must not count towards the next one.
        cur["t_first"] = None
        cur["t_first_token"] = None
        cur["t_response"] = None
        cur["attempts"] += 1
    except Exception:  # noqa: BLE001
        pass


def attempt_end(key: str) -> None:
    """The attempt returned an AIMessage."""
    try:
        queue = _pending.get(key)
        if not queue:
            return
        done = _now()
        queue[-1]["t_response"] = done
        _last_done[key] = done
    except Exception:  # noqa: BLE001
        pass


def add_wait(key: str, seconds: float) -> None:
    """About to sleep ``seconds`` in a retry back-off."""
    try:
        queue = _pending.get(key)
        if queue and seconds and seconds > 0:
            queue[-1]["wait_s"] += float(seconds)
    except Exception:  # noqa: BLE001
        pass


def note_first_chunk(key: str, *, has_payload: bool) -> None:
    """A streamed model chunk reached the engine — called once per chunk."""
    try:
        queue = _pending.get(key)
        if not queue:
            return
        cur = queue[-1]
        if cur.get("t_request") is None or cur.get("t_response") is not None:
            return  # not sent yet, or already returned
        now = _now()
        if cur["t_first"] is None:
            cur["t_first"] = now
        if has_payload and cur["t_first_token"] is None:
            cur["t_first_token"] = now
    except Exception:  # noqa: BLE001
        pass


def chunk_has_payload(chunk) -> bool:
    """Whether a streamed chunk carries something a user would see starting:
    text, reasoning, or a tool call (its name chunk included — the tool
    bubble opens on it)."""
    try:
        content = getattr(chunk, "content", None)
        if isinstance(content, str) and content:
            return True
        if isinstance(content, (list, tuple)) and any(content):
            return True
        if getattr(chunk, "tool_call_chunks", None):
            return True
        extra = getattr(chunk, "additional_kwargs", None) or {}
        return any(extra.get(k) for k in ("reasoning_content", "reasoning", "thinking"))
    except Exception:  # noqa: BLE001
        return False


def note_tool_done(key: str) -> None:
    """A ToolMessage reached the engine."""
    try:
        _last_tool_done[key] = _now()
    except Exception:  # noqa: BLE001
        pass


def abandon(key: str) -> None:
    """The logical request failed as a whole: no AIMessage will pair with it."""
    try:
        queue = _pending.get(key)
        if queue:
            queue.pop()
    except Exception:  # noqa: BLE001
        pass


def clear(key: str) -> None:
    """Turn segment ended: drop the queue and the gap / tool anchors."""
    try:
        _pending.pop(key, None)
        _last_done.pop(key, None)
        _last_tool_done.pop(key, None)
    except Exception:  # noqa: BLE001
        pass


def _ms(delta: float) -> int:
    return int(round(max(0.0, delta) * 1000))


def collect(key: str) -> dict[str, int] | None:
    """Consume the oldest finished entry and return its ``TIMING_FIELDS``.

    Returns None when there is no finished entry: an in-flight head is left
    alone (its AIMessage has not arrived, and pairing it with this record
    would attribute the wrong numbers), and an empty queue means the call did
    not come through ``graph._ainvoke_rate_limited`` (fake models, replay).
    ``tool_ms`` counts only a ToolMessage that landed inside this gap — a
    tool timestamp from before the previous model step must not leak in.
    """
    try:
        queue = _pending.get(key)
        if not queue:
            return None
        entry = queue[0]
        if entry.get("t_response") is None:
            return None
        queue.pop(0)
        out: dict[str, int] = {"attempts": int(entry.get("attempts") or 0)}
        out["wait_ms"] = _ms(entry.get("wait_s") or 0.0)
        t_req, t_resp = entry["t_request"], entry["t_response"]
        out["total_ms"] = _ms(t_resp - t_req)
        first = entry.get("t_first")
        if first is not None:
            out["ttfb_ms"] = _ms(first - t_req)
            out["stream_ms"] = _ms(t_resp - first)
        first_token = entry.get("t_first_token")
        if first_token is not None:
            out["first_token_ms"] = _ms(first_token - t_req)
        prev = entry.get("prev_done")
        if prev is not None:
            out["gap_ms"] = _ms(t_req - prev)
            last_tool = _last_tool_done.get(key)
            if last_tool is not None and prev <= last_tool <= t_req:
                out["tool_ms"] = _ms(last_tool - prev)
        return out
    except Exception:  # noqa: BLE001
        return None
