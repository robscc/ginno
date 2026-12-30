"""Persistent token-usage telemetry (usage-stats-design.md §4/§5).

Every LLM call appends ONE line to an append-only per-day JSONL log under
``~/.ginno/usage/requests-YYYY-MM-DD.jsonl`` (local-time dates). These logs
are the single source of truth for the Settings → 用量统计 page: overview
trends, per-session aggregates, and the request log all stream-aggregate them
on demand. No precomputed tables — a heavy day is ~hundreds of KB, and
completed past days are cached in-process keyed by (path, mtime, size).

Design invariants:

* Recording NEVER blocks or breaks the conversation: every public entry point
  swallows its own errors (log-and-continue).
* Privacy: only counters and metadata are stored — never prompt/response
  content (design §4.4).
* Retention: logs older than ``RETENTION_DAYS`` are deleted at startup and
  opportunistically on the first write of a new day (design §4.3).
"""

from __future__ import annotations

import copy
import logging
import os
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from ginno_runtime import jsonx as json

from . import paths
from . import pricing
from .usage import IMAGE_GENERATION_SOURCE, cache_hit_ratio, logical_turn_id

_log = logging.getLogger("ginno.usage")

RETENTION_DAYS = 90

# Latency-breakdown keys a record may carry (see model_timing for semantics).
TIMING_FIELDS = (
    "attempts", "wait_ms", "total_ms", "ttfb_ms", "first_token_ms", "stream_ms", "gap_ms", "tool_ms",
)
_GRID_BINS = 12          # 24h / 2h 一桶，点格图的固定行数（设计 §2）
_GRID_DEFAULT_DAYS = 30  # 与 /api/usage/overview 的默认窗口一致
_FILE_PREFIX = "requests-"
# 来源不校验（2026-10-13 用户定稿：自然统计）——写入端只做空值兜底，未知值
# 照单全收，web 端对未知名退回显示原名。已知来源（供参考，非约束）：
# chat / goal / compaction / workflow / memory / kb / probe / external /
# schedule / mods / subagent / other。此前按白名单强转 other 的做法把
# subagent 用量误归了一整天才被发现——静默改写比可见的未知名更糟。


def _norm_source(s: str | None) -> str:
    """空值兜底 + 防御性截长；不做任何白名单校验。"""
    return (s or "").strip().lower()[:24] or "other"


# 合成记录（非真实 LLM 调用）：token 数是本地估算的占位、无 provider 上报、
# latency/calls 语义均不成立，不能进任何「用量/调用次数」聚合。首个成员
# context_baseline（f5e441b）是压缩成功后落下的水位基线（input=压后全量、
# output=0、无 turn_id）——只给 last_chat_input_tokens / TopBar 圆环做即时
# 校正。2026-11-21 实测毒化：真实 30k/3k + 基线 60k → session_totals（TopBar
# 会话计数）与 aggregate_overview（用量页 KPI）均报 input 90000/calls 2——
# 每压缩一次虚增一次调用和整个压后上下文。原始行读取（iter_range /
# query_requests / latest_record / last_chat_input_tokens）不做过滤。
SYNTHETIC_SOURCES = frozenset({"context_baseline"})


def _is_synthetic(e: dict) -> bool:
    """行级过滤谓词：聚合统计里跳过合成记录。"""
    return (e.get("source") or "") in SYNTHETIC_SOURCES


# Parsed COMPLETED days are immutable, so cache them. Today's file is always
# re-read (it keeps growing). Key: (path, mtime_ns, size).
_DAY_CACHE: dict[tuple, list[dict]] = {}
_LAST_CLEANUP_DAY: str | None = None
# Short-lived aggregate cache for the Settings → usage page. Aggregates fold
# every record of the window on each call (~0.3-0.5s on a heavy ledger); the
# page polls every 60s and switches panels/sorts quickly, so a 10s memo makes
# repeats instant. Every record() write and reset_cache() clears it.
_AGG_CACHE: dict[tuple, tuple[float, object]] = {}
_AGG_TTL_S = 10.0


def reset_cache() -> None:
    """Drop in-process caches (tests switch $GINNO_HOME between cases)."""
    global _LAST_CLEANUP_DAY
    _DAY_CACHE.clear()
    _AGG_CACHE.clear()
    _LAST_CLEANUP_DAY = None


def _agg_get(key: tuple):
    hit = _AGG_CACHE.get(key)
    if hit is not None and time.monotonic() - hit[0] < _AGG_TTL_S:
        return hit[1]
    return None


def _agg_put(key: tuple, value: object) -> None:
    if len(_AGG_CACHE) > 64:
        _AGG_CACHE.pop(next(iter(_AGG_CACHE)))
    _AGG_CACHE[key] = (time.monotonic(), value)


def _date_str(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _day_path(date_str: str) -> Path:
    return paths.usage_dir() / f"{_FILE_PREFIX}{date_str}.jsonl"


def _today() -> str:
    return _date_str(time.time())


# --------------------------------------------------------------------------- #
# Record
# --------------------------------------------------------------------------- #
def record(
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    reasoning_tokens: int = 0,
    provider: str,
    model: str,
    source: str = "chat",
    session_id: str | None = None,
    project_slug: str | None = None,
    agent_id: str | None = None,
    turn_id: str | None = None,
    latency_ms: int | None = None,
    ok: bool = True,
    error: str | None = None,
    ts: float | None = None,
    timing: dict | None = None,
) -> None:
    """Append one LLM-call record. Token fields must already be normalized
    (whole-prompt input; see usage.py). Never raises.

    ``timing`` is the optional latency breakdown of a chat-path call
    (``model_timing.TIMING_FIELDS``); only integer values of those keys are
    copied, so a stray or malformed entry cannot grow the record schema.
    ``cache_hit`` is derived from the cache counters so the log can be
    filtered without token arithmetic.
    """
    try:
        ts = float(ts if ts is not None else time.time())
        entry = {
            "ts": ts,
            "session_id": session_id,
            "project_slug": project_slug,
            "agent_id": agent_id,
            "turn_id": turn_id,
            "source": _norm_source(source),
            "provider": provider or "",
            "model": model or "",
            "input_tokens": int(input_tokens),
            "output_tokens": int(output_tokens),
            "cache_read_tokens": int(cache_read_tokens),
            "cache_creation_tokens": int(cache_creation_tokens),
            "reasoning_tokens": int(reasoning_tokens),
            "latency_ms": latency_ms,
            "ok": bool(ok),
            "error": (error or None) if not ok else None,
            "cache_hit": bool(ok) and cache_read_tokens > 0,
        }
        for field in TIMING_FIELDS:
            value = (timing or {}).get(field)
            if type(value) is int:
                entry[field] = value
        day = _date_str(ts)
        paths.usage_dir().mkdir(parents=True, exist_ok=True)
        with open(_day_path(day), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _AGG_CACHE.clear()
        _maybe_cleanup(day)
        # Menubar throughput (🔥 tok/s): (input + output) tokens over the
        # request's wall duration. Synthetic rows are not real calls.
        if ok and not _is_synthetic(entry):
            from . import token_rate

            duration_ms = (timing or {}).get("total_ms")
            if type(duration_ms) is not int or duration_ms <= 0:
                duration_ms = latency_ms
            token_rate.note_call(
                ts=ts,
                input_tokens=entry["input_tokens"],
                output_tokens=entry["output_tokens"],
                duration_ms=duration_ms,
            )
    except Exception:  # noqa: BLE001 — telemetry must never break a turn
        _log.warning("usage record failed", exc_info=True)


def _maybe_cleanup(today: str) -> None:
    """Cleanup at most once per day, piggy-backed on the first write."""
    global _LAST_CLEANUP_DAY
    if _LAST_CLEANUP_DAY == today:
        return
    _LAST_CLEANUP_DAY = today
    try:
        cleanup(RETENTION_DAYS)
    except Exception:  # noqa: BLE001
        _log.warning("usage cleanup failed", exc_info=True)


def cleanup(retention_days: int = RETENTION_DAYS) -> int:
    """Delete per-day logs older than ``retention_days``. Returns count."""
    cutoff = (datetime.now() - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    removed = 0
    udir = paths.usage_dir()
    if not udir.is_dir():
        return 0
    for p in udir.glob(f"{_FILE_PREFIX}*.jsonl"):
        day = p.name[len(_FILE_PREFIX):-len(".jsonl")]
        if day < cutoff:
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    return removed


# --------------------------------------------------------------------------- #
# Read / iterate
# --------------------------------------------------------------------------- #
def load_day(date_str: str) -> list[dict]:
    """All records of one day (empty when the file is absent). Corrupt lines
    are skipped, never fatal. Completed days are cached in-process."""
    p = _day_path(date_str)
    if not p.exists():
        return []
    try:
        st = p.stat()
    except OSError:
        return []
    key = (str(p), st.st_mtime_ns, st.st_size)
    cached = _DAY_CACHE.get(key)
    if cached is not None:
        return cached
    entries: list[dict] = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(e, dict):
                    entries.append(e)
    except OSError:
        return []
    if date_str != _today():
        # bounded cache: drop oldest when it grows beyond ~120 days of data
        if len(_DAY_CACHE) > 130:
            _DAY_CACHE.pop(next(iter(_DAY_CACHE)))
        _DAY_CACHE[key] = entries
    return entries


def _parse_date(s: str | None, default: str) -> str:
    if not s:
        return default
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return s
    except ValueError:
        return default


def iter_range(from_date: str, to_date: str):
    """Yield records for each day in [from_date, to_date] (inclusive)."""
    d = datetime.strptime(from_date, "%Y-%m-%d")
    end = datetime.strptime(to_date, "%Y-%m-%d")
    while d <= end:
        ds = d.strftime("%Y-%m-%d")
        yield from load_day(ds)
        d += timedelta(days=1)


def _acc() -> dict[str, int]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        # 思考 token 拆分(thinking-effort-design §8,计入 output 的其中一部分;
        # 老记录无此键按 0 累加)。
        "reasoning_tokens": 0,
        # 自动压缩次数（source=compaction 的调用数，2026-11-04 需求：
        # usage 统计展示 compact 过几次；同时也是「上下文为什么变小了」的
        # 解释口径）。老记录无 source 键不计。
        "compactions": 0,
        "calls": 0,
        # V2 P1-1: money, when a pricing table is configured (0 otherwise).
        "est_cost": 0.0,
        "cache_saving": 0.0,
    }


def _add(acc: dict[str, int], e: dict) -> None:
    acc["input_tokens"] += int(e.get("input_tokens") or 0)
    acc["output_tokens"] += int(e.get("output_tokens") or 0)
    acc["cache_read_tokens"] += int(e.get("cache_read_tokens") or 0)
    acc["cache_creation_tokens"] += int(e.get("cache_creation_tokens") or 0)
    acc["reasoning_tokens"] += int(e.get("reasoning_tokens") or 0)
    acc["calls"] += 1
    if e.get("source") == "compaction":
        acc["compactions"] += 1
    # Pricing is optional: when no table is configured (the common case) skip
    # the per-record lookup entirely. Aggregation folds tens of thousands of
    # records, so the import/rate lookup per record was the dominant cost.
    if pricing.table():
        try:
            cost, saving = pricing.cost_of(e)
            acc["est_cost"] = round(float(acc.get("est_cost") or 0.0) + cost, 6)
            acc["cache_saving"] = round(float(acc.get("cache_saving") or 0.0) + saving, 6)
        except Exception:  # noqa: BLE001 — cost is display-only
            pass


def _with_ratio(acc: dict[str, int]) -> dict:
    return {**acc, "cache_hit_ratio": cache_hit_ratio(acc)}


def _grid_cell(acc: dict[str, int]) -> list[int]:
    """One 点格图 cell as the flat 5-tuple the frontend consumes:
    ``[gross, net, out, cache, calls]``."""
    inp = acc["input_tokens"]
    out = acc["output_tokens"]
    cache = acc["cache_read_tokens"] + acc["cache_creation_tokens"]
    return [inp + out, inp - cache + out, out, cache, acc["calls"]]


def _model_rows(models: dict[str, dict]) -> list[dict]:
    """Per-model SKU rows sorted by total tokens desc. The acc dicts carry
    provider/model keys stuffed in by the caller (same trick as the global
    model breakdown in aggregate_overview)."""
    return [
        _with_ratio(a)
        for _, a in sorted(
            models.items(), key=lambda kv: -(kv[1]["input_tokens"] + kv[1]["output_tokens"])
        )
    ]


def _model_key(e: dict) -> str:
    return f"{e.get('provider') or '?'}/{e.get('model') or '?'}"


# --------------------------------------------------------------------------- #
# Aggregates (design §5)
# --------------------------------------------------------------------------- #
# Only publish known product features. An arbitrary source may contain private
# data. Keep channel variants separate so the keys match the usage ledger.
_PRODUCT_SOURCES = frozenset(
    {
        "chat",
        "subagent",
        "schedule",
        "task",
        "goal",
        IMAGE_GENERATION_SOURCE,
        "btw",
        "channel_resume",
        "channel",
        "wecom",
        "wecom_voice",
        "wecom_file",
        "wecom_salvage",
        "dingtalk",
        "dingtalk_menu",
        "dingtalk_salvage",
        "team",
        "agents",
        "workflow",
        "deliver",
        "exec",
        "mods",
        "external",
        "a2a",
        "a2a-inbound",
        "sync-remote",
    }
)


def aggregate_product(days: int) -> dict:
    """Count recorded calls once, deduplicating chat identities at both scopes."""
    key = ("product", str(paths.usage_dir()), _today(), int(days))
    cached = _agg_get(key)
    if cached is not None:
        return copy.deepcopy(cached)
    end = datetime.strptime(_today(), "%Y-%m-%d").date()
    start = end - timedelta(days=days - 1)
    sessions: set[str] = set()
    turns: set[tuple[str, str]] = set()
    active: Counter[str] = Counter()
    requests: Counter[str] = Counter()
    daily = []
    for offset in range(days):
        day = (start + timedelta(days=offset)).isoformat()
        day_sessions: set[str] = set()
        day_turns: set[tuple[str, str]] = set()
        counts: Counter[str] = Counter()
        for row in load_day(day):
            source = row.get("source")
            if not isinstance(source, str) or source not in _PRODUCT_SOURCES or _is_synthetic(row):
                continue
            counts[source] += 1
            if source != "chat":
                continue
            sid = row.get("session_id")
            if not isinstance(sid, str) or not sid.strip():
                continue
            day_sessions.add(sid)
            tid = row.get("turn_id")
            if isinstance(tid, str) and (logical := logical_turn_id(tid)).strip():
                day_turns.add((sid, logical))

        active.update(counts.keys())
        requests.update(counts)
        sessions.update(day_sessions)
        turns.update(day_turns)
        daily.append(
            {
                "date": day,
                "sessions": len(day_sessions),
                "turns": len(day_turns),
                "requests": counts["chat"],
            }
        )

    result = {
        "days": days,
        "from_date": start.isoformat(),
        "to_date": end.isoformat(),
        "totals": {
            "active_days": active["chat"],
            "sessions": len(sessions),
            "turns": len(turns),
            "requests": requests["chat"],
        },
        "daily": daily,
        "sources": [
            {"source": key, "active_days": active[key], "requests": requests[key]}
            for key in sorted(requests, key=lambda k: (-active[k], -requests[k], k))
        ],
    }
    _agg_put(key, result)
    return copy.deepcopy(result)


def aggregate_overview(days: int) -> dict:
    """KPI + daily series + provider/model/source breakdown for the trailing window."""
    key = ("overview", str(paths.usage_dir()), _today(), int(days))
    cached = _agg_get(key)
    if cached is not None:
        return copy.deepcopy(cached)
    today = datetime.now()
    dates = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
    daily: list[dict] = []
    totals = _acc()
    providers: dict[str, dict] = {}
    models: dict[str, dict] = {}
    sources: dict[str, dict] = {}
    sessions_seen: set[str] = set()
    today_ratio: dict = {}
    for ds in dates:
        day_acc = _acc()
        day_models: dict[str, dict] = {}
        for e in load_day(ds):
            if _is_synthetic(e):
                continue
            _add(day_acc, e)
            _add(totals, e)
            p = e.get("provider") or "?"
            pa = providers.setdefault(p, _acc())
            _add(pa, e)
            mkey = _model_key(e)
            for bucket in (models, day_models):
                ma = bucket.setdefault(mkey, _acc())
                _add(ma, e)
                ma["provider"] = p  # type: ignore[assignment]
                ma["model"] = e.get("model") or "?"  # type: ignore[assignment]
            # source split (design §3.6): totals stay whole-account; the
            # breakdown answers chat vs workflow vs background work.
            sa = sources.setdefault(e.get("source") or "other", _acc())
            _add(sa, e)
            if e.get("session_id"):
                sessions_seen.add(e["session_id"])
        day_ratio = _with_ratio(day_acc)
        if ds == dates[-1]:
            today_ratio = day_ratio
        # per-day model×SKU rows power the bar-hover breakdown in the UI
        daily.append({"date": ds, **day_ratio, "models": _model_rows(day_models)})
    result = {
        "window": {"days": days, "from": dates[0], "to": dates[-1]},
        "today": today_ratio,
        "totals": _with_ratio(totals),
        "sessions_active": len(sessions_seen),
        "daily": daily,
        "providers": [
            {"provider": p, **_with_ratio(a)}
            for p, a in sorted(providers.items(), key=lambda kv: -(kv[1]["input_tokens"] + kv[1]["output_tokens"]))
        ],
        "models": _model_rows(models),
        "sources": [
            {"source": s, **_with_ratio(a)}
            for s, a in sorted(sources.items(), key=lambda kv: -(kv[1]["input_tokens"] + kv[1]["output_tokens"]))
        ],
    }
    _agg_put(key, result)
    return copy.deepcopy(result)


def aggregate_grid(from_: str | None = None, to: str | None = None) -> dict:
    """点格图数据（usage-cadence-design.md §7）：连续日历 × 每天 12 个 2h 桶。

    ``days`` 是连续日历（含没有 jsonl 文件的日子），``grid[i][j]`` 对应
    ``days[i]`` 当天 ``j*2`` 点到 ``j*2+2`` 点的桶，每个格子是
    ``[gross, net, out, cache, calls]`` 五个整数。空格子全 0——前端不区分
    「无文件」和「零请求」，两者渲染相同，所以这里不返回 have 之类的标记。

    口径沿用 usage.py 的归一化约定：``input_tokens`` 是整段提示词（langchain
    1.x 已把 cache 加回 input），因此 gross = in + out 会把缓存重复计入，
    这是有意的（缓存热度本身是图上要表达的信息）；net 则扣掉缓存部分。
    """
    to_str = _parse_date(to, _today())
    default_from = (
        datetime.strptime(to_str, "%Y-%m-%d") - timedelta(days=_GRID_DEFAULT_DAYS - 1)
    ).strftime("%Y-%m-%d")
    frm = _parse_date(from_, default_from)
    start = datetime.strptime(frm, "%Y-%m-%d")
    end = datetime.strptime(to_str, "%Y-%m-%d")
    if start > end:
        start, end = end, start
    if (end - start).days + 1 > RETENTION_DAYS:
        # 窗口上限对齐保留期，多出来的从 from 侧砍掉
        start = end - timedelta(days=RETENTION_DAYS - 1)
    key = ("grid", str(paths.usage_dir()), start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
    cached = _agg_get(key)
    if cached is not None:
        return copy.deepcopy(cached)
    days: list[str] = []
    grid: list[list[list[int]]] = []
    d = start
    while d <= end:
        ds = d.strftime("%Y-%m-%d")
        accs = [_acc() for _ in range(_GRID_BINS)]
        for e in load_day(ds):
            if _is_synthetic(e):
                continue
            # 本地时间分桶，与 aggregate_overview 的 daily 一样按本地日历日
            slot = int(time.localtime(float(e.get("ts") or 0)).tm_hour) // 2
            if 0 <= slot < _GRID_BINS:
                _add(accs[slot], e)
        days.append(ds)
        grid.append([_grid_cell(a) for a in accs])
        d += timedelta(days=1)
    result = {"days": days, "grid": grid}
    _agg_put(key, result)
    return copy.deepcopy(result)


def aggregate_sessions(from_date: str | None, to_date: str | None, sort: str = "total", limit: int = 200) -> list[dict]:
    frm = _parse_date(from_date, _date_str(time.time() - 86400 * (RETENTION_DAYS - 1)))
    to = _parse_date(to_date, _today())
    key = ("sessions_base", str(paths.usage_dir()), frm, to)
    base = _agg_get(key)
    if base is None:
        by_session: dict[str, dict] = {}
        for e in iter_range(frm, to):
            if _is_synthetic(e):
                continue
            sid = e.get("session_id") or ""
            s = by_session.setdefault(sid, _acc() | {"last_ts": 0.0, "project_slug": e.get("project_slug"), "agent_id": e.get("agent_id")})
            _add(s, e)
            s["last_ts"] = max(s["last_ts"], float(e.get("ts") or 0))
        base = []
        for sid, s in by_session.items():
            base.append({
                "session_id": sid,
                "project_slug": s.get("project_slug"),
                "agent_id": s.get("agent_id"),
                "last_active": s["last_ts"],
                **_with_ratio({k: s[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "calls", "compactions")}),
            })
        _agg_put(key, base)
    rows = [dict(r) for r in base]
    keymap = {
        "total": lambda r: r["input_tokens"] + r["output_tokens"],
        "input": lambda r: r["input_tokens"],
        "output": lambda r: r["output_tokens"],
        "calls": lambda r: r["calls"],
        "hit": lambda r: r["cache_hit_ratio"],
        "updated": lambda r: r["last_active"],
    }
    rows.sort(key=keymap.get(sort, keymap["total"]), reverse=True)
    return rows[: max(1, min(limit, 500))]


def session_totals(session_id: str, from_date: str | None = None, to_date: str | None = None) -> dict | None:
    """Aggregate one session's recorded usage; None when nothing was logged."""
    frm = _parse_date(from_date, _date_str(time.time() - 86400 * RETENTION_DAYS))
    to = _parse_date(to_date, _today())
    acc = _acc()
    found = False
    for e in iter_range(frm, to):
        if e.get("session_id") == session_id and not _is_synthetic(e):
            _add(acc, e)
            found = True
    return _with_ratio(acc) if found else None


def latest_record(session_id: str, from_date: str | None = None, to_date: str | None = None) -> dict | None:
    """Newest record logged for one session; None when nothing was logged.

    Its ``input_tokens`` is the whole prompt of the most recent LLM call —
    the only per-session number that tracks *current* context occupancy.
    """
    frm = _parse_date(from_date, _date_str(time.time() - 86400 * RETENTION_DAYS))
    to = _parse_date(to_date, _today())
    latest: dict | None = None
    latest_ts = float("-inf")
    for e in iter_range(frm, to):
        if e.get("session_id") != session_id:
            continue
        ts = float(e.get("ts") or 0.0)
        if ts >= latest_ts:
            latest, latest_ts = e, ts
    return latest



def session_totals_many(
    session_ids: set, from_date: str | None = None, to_date: str | None = None
) -> dict | None:
    """多个会话（一棵子会话树）的合计。一次扫描按集合匹配——对 N 个
    子会话求和不能逐个调 session_totals（每次都是全日期段扫描，
    2026-10-12 ae01d586 实测 127 个子会话）。None 当且仅当整棵树都没记账。"""
    if not session_ids:
        return None
    frm = _parse_date(from_date, _date_str(time.time() - 86400 * RETENTION_DAYS))
    to = _parse_date(to_date, _today())
    acc = _acc()
    found = False
    for e in iter_range(frm, to):
        if e.get("session_id") in session_ids and not _is_synthetic(e):
            _add(acc, e)
            found = True
    return _with_ratio(acc) if found else None


def query_requests(
    date_str: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    source: str | None = None,
    session_id: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict:
    ds = _parse_date(date_str, _today())
    page = max(1, page)
    page_size = max(1, min(page_size, 200))
    rows = []
    for e in load_day(ds):
        if provider and e.get("provider") != provider:
            continue
        if model and e.get("model") != model:
            continue
        if source and e.get("source") != source:
            continue
        if session_id and e.get("session_id") != session_id:
            continue
        rows.append(e)
    rows.sort(key=lambda e: e.get("ts") or 0, reverse=True)
    total = len(rows)
    start = (page - 1) * page_size
    return {"date": ds, "total": total, "page": page, "page_size": page_size, "rows": rows[start:start + page_size]}
