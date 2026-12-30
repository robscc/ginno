"""Unit tests for the persistent usage log (usage-stats-design.md §4)."""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths, usage_store

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_store_cache():
    usage_store.reset_cache()
    yield
    usage_store.reset_cache()


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def _record(ts_offset_days: float = 0, **kw) -> None:
    defaults = dict(
        input_tokens=1000,
        output_tokens=100,
        cache_read_tokens=600,
        cache_creation_tokens=0,
        provider="anthropic",
        model="claude-x",
        session_id="s1",
        project_slug="default",
    )
    defaults.update(kw)
    ts = time.time() - ts_offset_days * 86400
    usage_store.record(ts=ts, **defaults)


def test_record_appends_jsonl_line(isolated_home):
    _record()
    _record(output_tokens=200)
    p = paths.usage_dir() / f"requests-{_today()}.jsonl"
    lines = [json.loads(l) for l in p.read_text().splitlines() if l.strip()]
    assert len(lines) == 2
    assert lines[0]["input_tokens"] == 1000
    assert lines[0]["source"] == "chat"
    assert lines[1]["output_tokens"] == 200
    # privacy: no prompt/response content fields
    assert not any(k in lines[0] for k in ("prompt", "content", "messages"))


def test_record_never_raises_on_bad_input(isolated_home):
    # Optional fields left empty must not break a turn — and the record is
    # still persisted with the values the caller did supply (the day's
    # totals come from these lines).
    usage_store.record(
        input_tokens=1, output_tokens=1, provider="p", model="m",
        turn_id=None, latency_ms=None,
    )
    rows = usage_store.load_day(_today())
    assert len(rows) == 1
    row = rows[0]
    assert (row["input_tokens"], row["output_tokens"]) == (1, 1)
    assert (row["provider"], row["model"], row["source"]) == ("p", "m", "chat")
    assert row["turn_id"] is None and row["latency_ms"] is None
    assert row["ok"] is True and row["error"] is None
    # Non-serializable junk in an optional field: swallowed (never raises),
    # and the earlier good line is untouched.
    usage_store.record(
        input_tokens=5, output_tokens=5, provider="p", model="m",
        turn_id=object(),  # type: ignore[arg-type]
    )
    assert [r["input_tokens"] for r in usage_store.load_day(_today())] == [1]


def test_overview_aggregates_window(isolated_home):
    _record(input_tokens=1000, output_tokens=100, cache_read_tokens=600)
    _record(input_tokens=500, output_tokens=50, cache_read_tokens=0,
            provider="custom", model="deepseek-chat", session_id="s2")
    ov = usage_store.aggregate_overview(30)
    assert ov["totals"]["input_tokens"] == 1500
    assert ov["totals"]["output_tokens"] == 150
    assert ov["totals"]["calls"] == 2
    assert ov["totals"]["cache_hit_ratio"] == round(600 / 1500, 4)
    assert ov["today"]["calls"] == 2
    assert len(ov["daily"]) == 30
    assert ov["daily"][-1]["date"] == _today()
    assert ov["sessions_active"] == 2
    # providers + models sorted by tokens desc
    assert ov["providers"][0]["provider"] == "anthropic"
    assert ov["providers"][1]["provider"] == "custom"
    assert ov["models"][0]["model"] == "claude-x"
    assert ov["models"][1]["model"] == "deepseek-chat"


def test_overview_window_clamps_to_data(isolated_home):
    _record(ts_offset_days=10)
    ov7 = usage_store.aggregate_overview(7)
    ov30 = usage_store.aggregate_overview(30)
    assert ov7["totals"]["calls"] == 0          # outside the 7-day window
    assert ov30["totals"]["calls"] == 1         # inside the 30-day window


def test_daily_models_and_grid_cells(isolated_home):
    """Bar-hover breakdown: per-day model×SKU rows with exact counters
    (incl. cache_creation, which the old hourly aggregate dropped)."""
    _record(input_tokens=1000, output_tokens=100, cache_read_tokens=600,
            cache_creation_tokens=50, provider="anthropic", model="claude-x")
    _record(input_tokens=500, output_tokens=50, cache_read_tokens=0,
            provider="custom", model="glm-flash")

    ov = usage_store.aggregate_overview(7)
    day = ov["daily"][-1]
    assert [m["model"] for m in day["models"]] == ["claude-x", "glm-flash"]  # tokens desc
    top = day["models"][0]
    assert top["provider"] == "anthropic"
    assert top["input_tokens"] == 1000
    assert top["output_tokens"] == 100
    assert top["cache_read_tokens"] == 600
    assert top["cache_creation_tokens"] == 50
    assert top["calls"] == 1
    assert top["cache_hit_ratio"] == 0.6
    # a day without records still carries an empty breakdown (stable shape)
    assert ov["daily"][0]["models"] == []

    # 点格图：今天的 2h 桶汇总了两条记录，cell = [gross, net, out, cache, calls]
    # （两条记录几乎同时写入，落在同一个桶；跨桶边界时按整行求和验证）
    g = usage_store.aggregate_grid()
    slot = time.localtime().tm_hour // 2
    row = g["grid"][-1]
    summed = [sum(row[i][k] for i in range(12)) for k in range(5)]
    assert summed == [1650, 1000, 150, 650, 2]
    assert row[slot][4] in (1, 2)
    # 空桶保持稳定形状（全 0）
    assert row[(slot + 6) % 12] == [0, 0, 0, 0, 0]


def test_grid_buckets_by_local_two_hour_slot(isolated_home):
    _record()
    _record()
    g = usage_store.aggregate_grid()
    # 默认窗口 = 今天往回 30 天（含），每天一行 12 个桶
    assert len(g["days"]) == len(g["grid"]) == 30
    assert g["days"][-1] == _today()
    assert all(len(row) == 12 for row in g["grid"])
    slot = time.localtime().tm_hour // 2
    assert g["grid"][-1][slot][4] == 2
    assert sum(cell[4] for row in g["grid"] for cell in row) == 2


def test_grid_missing_days_are_all_zero(isolated_home):
    """无 jsonl 文件的日子照样出现在 days 里，整行全 0，且不带任何
    have/have_file 标记——前端两者渲染相同。"""
    _record(ts_offset_days=0)
    today = datetime.now().strftime("%Y-%m-%d")
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    g = usage_store.aggregate_grid(yesterday, today)
    assert g["days"] == [yesterday, today]
    assert g["grid"][0] == [[0, 0, 0, 0, 0]] * 12
    assert "have" not in repr(g)


def test_grid_window_clamps_to_retention(isolated_home):
    long_ago = (datetime.now() - timedelta(days=120)).strftime("%Y-%m-%d")
    g = usage_store.aggregate_grid(long_ago, _today())
    # 超长窗口从 from 侧砍掉，to 不动
    assert len(g["days"]) == usage_store.RETENTION_DAYS
    assert g["days"][-1] == _today()
    # from > to 会被对调（不报错，窗口为 1 天）
    g2 = usage_store.aggregate_grid(_today(), long_ago)
    assert len(g2["days"]) == usage_store.RETENTION_DAYS


def test_grid_rejects_bad_dates(isolated_home):
    _record()
    g = usage_store.aggregate_grid("not-a-date", _today())
    # 非法 from 退回默认 30 天窗口
    assert len(g["days"]) == 30 and g["days"][-1] == _today()


def test_sessions_aggregate_and_sort(isolated_home):
    _record(input_tokens=1000, session_id="s1")
    _record(input_tokens=3000, session_id="s2", provider="custom", model="m2")
    rows = usage_store.aggregate_sessions(None, None)
    assert [r["session_id"] for r in rows] == ["s2", "s1"]  # sorted by total desc
    assert rows[1]["input_tokens"] == 1000
    assert rows[1]["calls"] == 1
    by_input = usage_store.aggregate_sessions(None, None, sort="input")
    assert by_input[0]["session_id"] == "s2"


def test_session_totals_and_empty(isolated_home):
    _record(input_tokens=1000, cache_read_tokens=700, session_id="s1")
    st = usage_store.session_totals("s1")
    assert st["input_tokens"] == 1000
    assert st["cache_hit_ratio"] == 0.7
    assert usage_store.session_totals("missing") is None


def test_aggregates_skip_synthetic_context_baseline(isolated_home):
    """聚合排除合成基线（2026-11-21 实测定罪）：真实 30k/3k + 基线 60k，
    修复前 session_totals（TopBar 会话计数）与 aggregate_overview（用量页
    KPI）均报 input 90000/calls 2——每压缩一次虚增一次调用和整个压后上下文。
    SYNTHETIC_SOURCES 行级过滤后聚合只含真实调用；latest_record 等原始行
    读取继续看得到基线。"""
    import time as _time

    t0 = _time.time()
    usage_store.record(
        input_tokens=30_000, output_tokens=3_000, cache_read_tokens=0,
        cache_creation_tokens=0, provider="anthropic", model="claude-x",
        session_id="audit-agg", turn_id="t1", ts=t0 - 2,
    )
    usage_store.record(
        input_tokens=60_000, output_tokens=0, cache_read_tokens=0,
        cache_creation_tokens=0, provider="", model="",
        session_id="audit-agg", source="context_baseline", ts=t0 - 1,
    )

    st = usage_store.session_totals("audit-agg")
    assert st["input_tokens"] == 30_000
    assert st["output_tokens"] == 3_000
    assert st["calls"] == 1
    many = usage_store.session_totals_many({"audit-agg"})
    assert many is not None
    assert many["input_tokens"] == 30_000 and many["calls"] == 1

    ov = usage_store.aggregate_overview(7)
    assert ov["totals"]["input_tokens"] == 30_000
    assert ov["totals"]["calls"] == 1
    assert ov["today"]["input_tokens"] == 30_000  # today 循环同样排除
    assert ov["today"]["calls"] == 1
    # providers/models/sources 分解里 context_baseline 一并消失（预期）
    assert "context_baseline" not in {s["source"] for s in ov["sources"]}
    assert {p["provider"] for p in ov["providers"]} == {"anthropic"}
    # 原始行不过滤：latest_record 仍返回基线（last_chat_input_tokens 同源）
    latest = usage_store.latest_record("audit-agg")
    assert latest is not None and latest["source"] == "context_baseline"


def test_baseline_only_session_not_counted(isolated_home):
    """只有基线行：会话/树合计不计（None），overview 零计数。"""
    _record(input_tokens=60_000, output_tokens=0, provider="", model="",
            session_id="audit-base-only", source="context_baseline")
    assert usage_store.session_totals("audit-base-only") is None
    assert usage_store.session_totals_many({"audit-base-only"}) is None
    ov = usage_store.aggregate_overview(7)
    assert ov["totals"]["calls"] == 0
    assert ov["totals"]["input_tokens"] == 0
    # sessions_active 也不把只有基线的会话计入
    assert ov["sessions_active"] == 0


def test_session_totals_many_aggregates_a_tree(isolated_home):
    """集合版单趟聚合：一棵子会话树（父 + 多子）的合计，None 当且仅当
    整棵树无记录（2026-10-12：TopBar 改全树口径的底座）。"""
    _record(input_tokens=1000, session_id="parent")
    _record(input_tokens=3000, session_id="kid-a")
    _record(input_tokens=500, output_tokens=50, session_id="kid-b")
    _record(input_tokens=999, session_id="unrelated")
    tree = usage_store.session_totals_many({"parent", "kid-a", "kid-b"})
    assert tree is not None
    assert tree["input_tokens"] == 4500
    # _record 的 output 默认 100：parent/kid-a 各 100 + kid-b 显式 50
    assert tree["output_tokens"] == 250
    assert tree["calls"] == 3
    assert usage_store.session_totals_many({"nope"}) is None
    assert usage_store.session_totals_many(set()) is None


def test_requests_filter_and_paginate(isolated_home):
    for i in range(7):
        _record(session_id=f"s{i % 2}", provider="anthropic" if i % 2 else "openai")
    all_rows = usage_store.query_requests(page_size=50)
    assert all_rows["total"] == 7
    page1 = usage_store.query_requests(page=1, page_size=3)
    page2 = usage_store.query_requests(page=2, page_size=3)
    assert len(page1["rows"]) == 3 and len(page2["rows"]) == 3
    # newest first
    ts = [r["ts"] for r in page1["rows"]]
    assert ts == sorted(ts, reverse=True)
    anthro = usage_store.query_requests(provider="anthropic")
    assert anthro["total"] == 3
    s0 = usage_store.query_requests(session_id="s0")
    assert s0["total"] == 4
    assert usage_store.query_requests(source="goal")["total"] == 0


def test_records_landed_on_their_own_day(isolated_home):
    _record(ts_offset_days=3, input_tokens=777)
    past = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
    assert usage_store.load_day(past)[0]["input_tokens"] == 777
    assert all(e["input_tokens"] != 777 for e in usage_store.load_day(_today()))


def test_cleanup_removes_old_files_only(isolated_home):
    udir = paths.usage_dir()
    udir.mkdir(parents=True, exist_ok=True)
    old_day = (datetime.now() - timedelta(days=91)).strftime("%Y-%m-%d")
    keep_day = (datetime.now() - timedelta(days=89)).strftime("%Y-%m-%d")
    (udir / f"requests-{old_day}.jsonl").write_text("{}\n")
    (udir / f"requests-{keep_day}.jsonl").write_text("{}\n")
    (udir / f"requests-{_today()}.jsonl").write_text("{}\n")
    # a decoy the cleanup must NOT touch: a non-matching name in the same dir
    (udir / "summary-old.jsonl").write_text("{}\n")
    (udir / f"requests-{old_day}.jsonl.bak").write_text("{}\n")
    removed = usage_store.cleanup(90)
    assert removed == 1, "only the expired requests-*.jsonl may be removed"
    names = sorted(p.name for p in udir.iterdir())
    assert names == sorted([
        f"requests-{keep_day}.jsonl", f"requests-{_today()}.jsonl",
        "summary-old.jsonl", f"requests-{old_day}.jsonl.bak",
    ])


def test_corrupt_lines_skipped(isolated_home):
    _record()
    p = paths.usage_dir() / f"requests-{_today()}.jsonl"
    with open(p, "a", encoding="utf-8") as f:
        # 三类坏行：语法坏、合法 JSON 但非 object、空行
        f.write("{not json}\n[1, 2]\nnull\n\n")
    _record(input_tokens=7, output_tokens=3)  # 坏行之后的好行也必须保留
    rows = usage_store.load_day(_today())
    assert [r["input_tokens"] for r in rows] == [1000, 7]
    assert [r["output_tokens"] for r in rows] == [100, 3]
    assert all(r["model"] == "claude-x" for r in rows)


def test_product_local_window_and_chat_identities(monkeypatch):
    end = datetime(2026, 1, 2, 23, 59)
    # Fixed historical fixtures would otherwise expire on the next write.
    monkeypatch.setattr(usage_store, "_maybe_cleanup", lambda day: None)
    monkeypatch.setattr(usage_store, "_today", lambda: "2026-01-02")

    def write(ago, sid="s", tid="t", **kwargs):
        usage_store.record(
            ts=(end - timedelta(days=ago)).timestamp(),
            session_id=sid,
            turn_id=tid,
            provider="p",
            model="m",
            input_tokens=1,
            output_tokens=1,
            **kwargs,
        )

    write(7, "outside")
    write(-1, "future")
    write(6)
    write(6, tid="t--a1-abcdef", ok=False)
    write(6, tid="t--s2-a12b34")
    write(3, source="task")
    write(0)
    write(0)
    write(0, "other")
    write(0, tid="t--r123456")
    write(0, tid="t--a1-abc")
    write(0, "no-turn", None)
    write(0, None)
    write(0, " ", " ")
    write(0, tid="--a1-abcdef")
    write(0, source="task")
    calls = []
    load = usage_store.load_day

    def track(day):
        calls.append(day)
        return load(day)

    monkeypatch.setattr(usage_store, "load_day", track)
    data = usage_store.aggregate_product(7)
    assert calls == [(end - timedelta(days=i)).date().isoformat() for i in range(6, -1, -1)]
    assert [row["date"] for row in data["daily"]] == calls
    assert data["from_date"] == "2025-12-27" and data["to_date"] == "2026-01-02"
    assert data["totals"] == dict(active_days=2, sessions=3, turns=4, requests=12)
    assert data["daily"][0] == dict(date=calls[0], sessions=1, turns=1, requests=3)
    assert data["daily"][-1] == dict(date=calls[-1], sessions=3, turns=4, requests=9)
    for row in data["daily"][1:-1]:
        assert row == dict(date=row["date"], sessions=0, turns=0, requests=0)
    assert data["sources"] == [
        dict(source=s, active_days=2, requests=n) for s, n in [("chat", 12), ("task", 2)]
    ]


def test_product_features_without_chat(monkeypatch):
    features = set(
        "subagent schedule task goal wecom image_generation btw channel_resume "
        "channel wecom_voice wecom_file wecom_salvage dingtalk dingtalk_menu "
        "dingtalk_salvage team agents workflow deliver exec mods external a2a "
        "a2a-inbound sync-remote".split()
    )
    hidden = "title compaction memory probe classifier context_baseline instincts subagent_gate subagent_plan other".split()
    rows = [{"source": s} for s in [*features, *hidden, "secret", None, []]] + [{}]
    monkeypatch.setattr(usage_store, "load_day", lambda day: rows if day == "2026-02-01" else [])
    monkeypatch.setattr(usage_store, "_today", lambda: "2026-02-01")
    data = usage_store.aggregate_product(14)
    assert data["totals"] == dict(active_days=0, sessions=0, turns=0, requests=0)
    assert data["sources"] == [dict(source=s, active_days=1, requests=1) for s in sorted(features)]


def test_aggregate_cache_isolated_and_cleared_by_record(isolated_home):
    _record(input_tokens=100, output_tokens=10)
    ov = usage_store.aggregate_overview(7)
    assert ov["totals"]["calls"] == 1
    # callers may mutate the returned dict; the cached copy must stay intact
    ov["totals"]["calls"] = 999
    assert usage_store.aggregate_overview(7)["totals"]["calls"] == 1
    # a new record invalidates the aggregate cache immediately
    _record(input_tokens=100, output_tokens=10)
    assert usage_store.aggregate_overview(7)["totals"]["calls"] == 2


def test_aggregate_sessions_reuses_base_rows_across_sorts(monkeypatch, isolated_home):
    _record(session_id="a", input_tokens=1000, output_tokens=1)
    _record(session_id="b", input_tokens=10, output_tokens=2000)
    calls: list[str] = []

    real_load = usage_store.load_day

    def track(day: str):
        calls.append(day)
        return real_load(day)

    monkeypatch.setattr(usage_store, "load_day", track)
    by_total = usage_store.aggregate_sessions(None, None, sort="total")
    after_first = len(calls)
    assert [r["session_id"] for r in by_total] == ["b", "a"]
    by_input = usage_store.aggregate_sessions(None, None, sort="input")
    assert [r["session_id"] for r in by_input] == ["a", "b"]
    # re-sorting reuses the cached per-session aggregate (no second full scan)
    assert len(calls) == after_first
