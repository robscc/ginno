"""Recent model throughput for the menubar tray (🔥 token speed).

The desktop tray polls ``GET /api/badge``; this module supplies the
``tok_s`` number: **total token throughput** = (input + output) tokens of
completed model calls divided by their request duration
(``timing.total_ms``, falling back to ``latency_ms``).

Design rules:
* In-memory only, O(1) per call, never raises. Every successful real LLM
  call feeds one sample from ``usage_store.record`` (synthetic rows such as
  ``context_baseline`` are skipped by the caller).
* Rolling window: only the last ``WINDOW_S`` seconds count, so the number
  reflects "what the models are doing right now"; no sample inside the
  window → 0.0 (idle tray shows 0 per product decision 2026-12-26).
* Aggregated by tokens/seconds (not a mean of per-call rates) so one huge
  prefill does not dominate a tiny call.
"""

from __future__ import annotations

import threading
import time
from collections import deque

# Samples older than this stop counting toward the displayed rate.
WINDOW_S = 10.0
# Hard retention bound for the deque (slightly wider than the window so a
# clock nudge / same-timestamp batch never loses a sample mid-read).
_RETAIN_S = 15.0

# (ts, tokens, seconds)
_events: deque[tuple[float, int, float]] = deque()
_lock = threading.Lock()


def reset() -> None:
    """Drop all samples (tests switch time/home between cases)."""
    with _lock:
        _events.clear()


def note_call(
    *,
    ts: float,
    input_tokens: int,
    output_tokens: int,
    duration_ms: int | None,
) -> None:
    """Record one completed model call. Best-effort, never raises."""
    try:
        tokens = max(0, int(input_tokens)) + max(0, int(output_tokens))
        ms = int(duration_ms or 0)
        if tokens <= 0 or ms <= 0:
            return
        t = float(ts)
        with _lock:
            _events.append((t, tokens, ms / 1000.0))
            _prune(t)
    except Exception:  # noqa: BLE001 — telemetry must never break a call
        pass


def current_tok_s(now: float | None = None) -> float:
    """Aggregate (input + output) tokens/second over the recent window."""
    t = time.time() if now is None else float(now)
    with _lock:
        _prune(t)
        cutoff = t - WINDOW_S
        tokens = 0
        secs = 0.0
        for ts, toks, dur in _events:
            if ts >= cutoff:
                tokens += toks
                secs += dur
        if tokens <= 0 or secs <= 0:
            return 0.0
        return tokens / secs


def _prune(now: float) -> None:
    cutoff = now - _RETAIN_S
    while _events and _events[0][0] < cutoff:
        _events.popleft()
