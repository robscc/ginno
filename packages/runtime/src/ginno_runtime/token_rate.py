"""Recent model throughput for the menubar tray (🔥 token speed).

The desktop tray polls ``GET /api/badge``; this module supplies the
``tok_s`` number: **aggregate token throughput** — the (input + output)
tokens processed by model calls during the last ``WINDOW_S`` seconds,
divided by the wall-clock length of that window.

Design rules:
* In-memory only, O(1) per call, never raises. Every successful real LLM
  call feeds one sample from ``usage_store.record`` (synthetic rows such as
  ``context_baseline`` are skipped by the caller).
* A sample covers the call's wall span ``[ts - duration, ts]`` and its
  tokens are spread evenly over that span, so overlapping calls add up.
* Rolling window: only the last ``WINDOW_S`` seconds count, so the number
  reflects "what the models are doing right now"; no sample overlapping the
  window → 0.0 (idle tray shows 0 per product decision 2026-12-26).
"""

from __future__ import annotations

import threading
import time
from collections import deque

# Samples overlapping this window count toward the displayed rate.
WINDOW_S = 10.0
# Hard retention bound for the deque (slightly wider than the window so a
# clock nudge / same-timestamp batch never loses a sample mid-read).
_RETAIN_S = 15.0

# (start_ts, end_ts, tokens)
_events: deque[tuple[float, float, int]] = deque()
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
        end = float(ts)
        start = end - ms / 1000.0
        with _lock:
            _events.append((start, end, tokens))
            _prune(end)
    except Exception:  # noqa: BLE001 — telemetry must never break a call
        pass


def current_tok_s(now: float | None = None) -> float:
    """Aggregate (input + output) tokens per wall-clock second."""
    t = time.time() if now is None else float(now)
    with _lock:
        _prune(t)
        lo = t - WINDOW_S
        tokens = 0.0
        for start, end, toks in _events:
            span = end - start
            if span <= 0:
                continue
            # Only the part of the call that falls inside [lo, t] counts.
            overlap = min(end, t) - max(start, lo)
            if overlap <= 0:
                continue
            tokens += toks * (overlap / span)
        if tokens <= 0:
            return 0.0
        return tokens / WINDOW_S


def _prune(now: float) -> None:
    cutoff = now - _RETAIN_S
    while _events and _events[0][1] < cutoff:
        _events.popleft()
