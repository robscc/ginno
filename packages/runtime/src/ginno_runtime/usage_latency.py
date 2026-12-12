"""Latency percentiles over the usage log — the report behind ``model_latency``.

``usage_store`` appends one JSON line per model call; chat-path calls carry the
``model_timing`` breakdown (``ttfb_ms`` / ``first_token_ms`` / ``stream_ms`` /
``total_ms`` / ``gap_ms`` / ``tool_ms`` / ``wait_ms`` / ``attempts``) and
``cache_hit``. This module turns those lines into per-(source, provider,
model) percentiles so optimisation decisions rest on distributions, not on
one slow request somebody happened to watch.

Reading rules
-------------
- A record counts for a latency key only when that key is an ``int``; records
  from before the instrumentation (no keys), failed calls (``ok`` false) and
  auxiliary sources are simply absent from that key's sample.
- ``gap_ms`` is only meaningful for a step that follows another model step in
  the same turn; first steps have no ``gap_ms`` and drop out on their own.

Pure functions only (no I/O except :func:`iter_records`), so the summary is
unit-testable with hand-built rows.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

LATENCY_KEYS = (
    "ttfb_ms",
    "first_token_ms",
    "stream_ms",
    "total_ms",
    "gap_ms",
    "tool_ms",
    "wait_ms",
)
PERCENTILES = (50, 95)


def percentile(values: list[int], pct: float) -> int | None:
    """Nearest-rank percentile of a small sample (no interpolation)."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, min(len(ordered), math.ceil(pct / 100.0 * len(ordered))))
    return ordered[rank - 1]


def _cache_hit(rec: dict) -> bool:
    """Records written before ``cache_hit`` existed fall back to the counter."""
    if "cache_hit" in rec:
        return bool(rec["cache_hit"])
    return (rec.get("cache_read_tokens") or 0) > 0


def summarize(records) -> list[dict]:
    """Group records by (source, provider, model) and compute the latency table.

    Returns one row per group, busiest first: ``calls``, ``cache_hit_rate`` and,
    per latency key, ``{key}_n`` / ``{key}_p50`` / ``{key}_p95`` / ``{key}_max``.
    """
    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for rec in records:
        if not isinstance(rec, dict):
            continue
        key = (
            str(rec.get("source") or ""),
            str(rec.get("provider") or ""),
            str(rec.get("model") or ""),
        )
        groups[key].append(rec)
    rows: list[dict] = []
    for (source, provider, model), recs in groups.items():
        ok = [r for r in recs if r.get("ok", True)]
        hits = sum(1 for r in ok if _cache_hit(r))
        row: dict = {
            "source": source,
            "provider": provider,
            "model": model,
            "calls": len(recs),
            "cache_hit_rate": round(hits / len(ok), 4) if ok else None,
        }
        for key in LATENCY_KEYS:
            values = [r[key] for r in ok if type(r.get(key)) is int]
            row[f"{key}_n"] = len(values)
            if values:
                for pct in PERCENTILES:
                    row[f"{key}_p{pct}"] = percentile(values, pct)
                row[f"{key}_max"] = max(values)
        rows.append(row)
    rows.sort(key=lambda r: (-r["calls"], r["source"], r["model"]))
    return rows


def iter_records(paths) -> "iter[dict]":
    """Yield usage records from ``.jsonl`` files, skipping unreadable lines."""
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue
        except OSError:
            continue


def recent_files(usage_dir: Path, days: int, today: str | None = None) -> list[Path]:
    """``requests-YYYY-MM-DD.jsonl`` files of the last ``days`` days, oldest first."""
    import datetime

    end = datetime.date.fromisoformat(today) if today else datetime.date.today()
    out = []
    for offset in range(days - 1, -1, -1):
        path = usage_dir / f"requests-{(end - datetime.timedelta(days=offset)).isoformat()}.jsonl"
        if path.exists():
            out.append(path)
    return out


def format_table(rows: list[dict]) -> str:
    """Render the summary as aligned columns, one line per group (ms)."""
    if not rows:
        return "no usage records in range"
    header = [
        "source",
        "model",
        "calls",
        "cache%",
        "ttfb p50/p95",
        "1st-token p50/p95",
        "stream p50/p95",
        "total p50/p95",
        "gap p50/p95",
        "tool p50/p95",
        "wait p95",
    ]

    def pair(r: dict, key: str) -> str:
        if f"{key}_p50" not in r:
            return "-"
        return f"{r[f'{key}_p50']}/{r[f'{key}_p95']}"

    body = []
    for r in rows:
        cache = r["cache_hit_rate"]
        wait = r.get("wait_ms_p95")
        body.append(
            [
                r["source"],
                r["model"],
                str(r["calls"]),
                "-" if cache is None else f"{cache * 100:.0f}",
                pair(r, "ttfb_ms"),
                pair(r, "first_token_ms"),
                pair(r, "stream_ms"),
                pair(r, "total_ms"),
                pair(r, "gap_ms"),
                pair(r, "tool_ms"),
                "-" if wait is None else str(wait),
            ]
        )
    table = [header, *body]
    widths = [max(len(line[i]) for line in table) for i in range(len(header))]

    def render(line: list[str]) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(line)).rstrip()

    return "\n".join(
        [render(header), "  ".join("-" * w for w in widths), *(render(line) for line in body)]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Latency percentiles from the Ginno usage log.")
    parser.add_argument("--days", type=int, default=7, help="window size in days (default 7)")
    parser.add_argument(
        "--today", default=None, help="last day of the window, YYYY-MM-DD (default today)"
    )
    parser.add_argument("--usage-dir", default=None, help="usage directory (default: the app's)")
    parser.add_argument(
        "--sources", default=None, help="comma-separated source filter, e.g. chat,subagent"
    )
    parser.add_argument("--top", type=int, default=20, help="rows to print (default 20)")
    args = parser.parse_args(argv)
    if args.usage_dir:
        usage_dir = Path(args.usage_dir)
    else:
        from ginno_runtime import paths

        usage_dir = Path(paths.usage_dir())
    files = recent_files(usage_dir, max(1, args.days), args.today)
    wanted = {s.strip() for s in args.sources.split(",")} if args.sources else None
    records = (r for r in iter_records(files) if wanted is None or r.get("source") in wanted)
    rows = summarize(records)
    print(f"{len(files)} file(s) under {usage_dir}; {sum(r['calls'] for r in rows)} call(s)")
    print(format_table(rows[: max(1, args.top)]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
