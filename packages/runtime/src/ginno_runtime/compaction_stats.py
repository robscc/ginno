"""Local history for estimating conversation summarization time."""

from __future__ import annotations

import asyncio
import json
import math
import statistics
import time
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from .paths import home

_HISTORY = "compaction_history.jsonl"
_KEEP = 50
_MIN_SAMPLES = 2
_NEAREST_SAMPLES = 9
_LOCK = Lock()


def _path() -> Path:
    return home() / _HISTORY


def _load() -> list[dict]:
    try:
        lines = _path().read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    rows = []
    for line in lines[-_KEEP:]:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            duration = row.get("d")
            if type(duration) in (int, float) and 0 < duration < math.inf:
                rows.append(row)
    return rows


def record(
    duration_s: float, n_messages: int, *, input_chars: int | None = None,
    total_s: float | None = None, completed: bool = True,
) -> None:
    """Record summarizer time, input size and, when measured, the full operation time."""
    if not math.isfinite(duration_s) or duration_s <= 0:
        return
    sample = {"d": max(0.0001, round(duration_s, 4)), "n": n_messages}
    if input_chars is not None and input_chars > 0:
        sample["input_chars"] = input_chars
    if total_s is not None and math.isfinite(total_s) and total_s >= duration_s:
        sample["total_s"] = max(sample["d"], round(total_s, 4))
    if not completed:
        sample["completed"] = False
    path = _path()
    tmp = None
    with _LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            rows = [*_load(), sample][-_KEEP:]
            with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as file:
                tmp = Path(file.name)
                for row in rows:
                    file.write(json.dumps(row) + "\n")
            tmp.replace(path)
        except OSError:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


@asynccontextmanager
async def measure(n_messages: int, input_chars: int):
    # Incomplete attempts are retained but never used as estimates.
    started = time.perf_counter()
    summary_s = None
    completed = False

    def summarized():
        nonlocal summary_s
        summary_s = time.perf_counter() - started

    try:
        yield summarized
        completed = summary_s is not None
    finally:
        total_s = time.perf_counter() - started
        await asyncio.to_thread(
            record, summary_s if summary_s is not None else total_s, n_messages,
            input_chars=input_chars, total_s=total_s, completed=completed,
        )


def _scaled(duration: float, size_ratio: float) -> float:
    return duration * max(0.5, min(2.0, size_ratio))


def predict(n_messages: int, *, input_chars: int | None = None) -> float | None:
    """Estimate from similar input lengths. Old samples can still use message count."""
    hist = [row for row in _load() if row.get("completed", True) is True]
    if len(hist) < _MIN_SAMPLES:
        return None
    comparable = [row for row in hist if type(row.get("input_chars")) is int and row["input_chars"] > 0]
    if input_chars is not None and input_chars > 0 and len(comparable) >= _MIN_SAMPLES:
        similar = [row for row in comparable if input_chars / 2 <= row["input_chars"] <= input_chars * 2]
        candidates = similar if len(similar) >= _MIN_SAMPLES else comparable
        log_size = math.log(input_chars)
        nearest = sorted(candidates, key=lambda row: abs(log_size - math.log(row["input_chars"])))
        seconds = statistics.median(
            _scaled(row["d"], input_chars / row["input_chars"]) for row in nearest[:_NEAREST_SAMPLES]
        )
    else:
        seconds = statistics.median(row["d"] for row in hist)
        sizes = [row["n"] for row in hist if type(row.get("n")) is int and row["n"] > 0]
        if sizes and n_messages > 0:
            seconds = _scaled(seconds, n_messages / statistics.median(sizes))
    return max(0.1, round(seconds, 1))


def stats() -> dict:
    """Summarizer timing diagnostics."""
    hist = _load()
    if not hist:
        return {"samples": 0}
    durs = [r["d"] for r in hist]
    return {
        "samples": len(durs),
        "median_s": round(statistics.median(durs), 1),
        "min_s": round(min(durs), 1),
        "max_s": round(max(durs), 1),
    }
