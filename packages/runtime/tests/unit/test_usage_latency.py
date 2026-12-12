"""usage_latency — percentiles over usage-log records (hand-built rows)."""

from __future__ import annotations

import json

import pytest

from ginno_runtime import usage_latency

pytestmark = pytest.mark.unit


def _rec(i: int, **kw) -> dict:
    row = {
        "source": "chat",
        "provider": "openai",
        "model": "m1",
        "ok": True,
        "cache_hit": i % 2 == 0,
        "ttfb_ms": 100 + i,
        "total_ms": 1000 + i,
        "gap_ms": 40 if i else None,
    }
    row.update(kw)
    return row


def test_percentile_is_nearest_rank():
    values = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    assert usage_latency.percentile(values, 50) == 50
    assert usage_latency.percentile(values, 95) == 100
    assert usage_latency.percentile([7], 95) == 7
    assert usage_latency.percentile([], 50) is None


def test_summary_groups_by_source_provider_model_busiest_first():
    rows = usage_latency.summarize(
        [
            _rec(0),
            _rec(1),
            _rec(2),
            _rec(0, source="subagent", model="m2"),
            _rec(1, source="subagent", model="m2"),
            _rec(0, source="subagent", model="m2", provider="anthropic"),
        ]
    )
    assert [(r["source"], r["provider"], r["model"], r["calls"]) for r in rows] == [
        ("chat", "openai", "m1", 3),
        ("subagent", "openai", "m2", 2),
        ("subagent", "anthropic", "m2", 1),
    ]
    chat = rows[0]
    assert chat["ttfb_ms_n"] == 3
    assert chat["ttfb_ms_p50"] == 101 and chat["ttfb_ms_p95"] == 102 and chat["ttfb_ms_max"] == 102
    assert chat["cache_hit_rate"] == round(2 / 3, 4)
    # gap_ms is null on the first step: it leaves that key's sample, not the row
    assert chat["gap_ms_n"] == 2 and chat["gap_ms_p50"] == 40


def test_failed_calls_are_excluded_from_latency_and_cache_samples():
    rows = usage_latency.summarize(
        [
            _rec(0),
            _rec(900, ok=False, error="APIError", cache_hit=False),
        ]
    )
    assert rows[0]["calls"] == 2
    assert rows[0]["ttfb_ms_n"] == 1 and rows[0]["ttfb_ms_p95"] == 100
    assert rows[0]["cache_hit_rate"] == 1.0


def test_records_without_the_keys_or_with_wrong_types_yield_no_percentiles():
    rows = usage_latency.summarize(
        [{"source": "title", "model": "x", "ttfb_ms": "fast"}, "junk", None]
    )
    assert rows[0]["calls"] == 1  # non-dicts are skipped
    assert rows[0]["ttfb_ms_n"] == 0 and "ttfb_ms_p50" not in rows[0]
    # a record from before ``cache_hit`` existed still counts its cached tokens
    assert (
        usage_latency.summarize([{"source": "t", "cache_read_tokens": 5}, {"source": "t"}])[0][
            "cache_hit_rate"
        ]
        == 0.5
    )
    assert rows[0]["cache_hit_rate"] == 0.0  # ok defaults to True; nothing hit a cache


def test_all_failed_group_reports_no_cache_rate():
    rows = usage_latency.summarize([_rec(0, ok=False), _rec(1, ok=False)])
    assert rows[0]["cache_hit_rate"] is None


def test_format_table_marks_missing_samples():
    lines = usage_latency.format_table(usage_latency.summarize([_rec(0), _rec(1)])).splitlines()
    assert len(lines) == 3  # header, rule, one row per group
    assert lines[0].startswith("source") and lines[1].lstrip().startswith("-")
    row = lines[2]
    assert row.startswith("chat") and "100/101" in row and "1000/1001" in row
    # gap has a sample on the second step; tool / wait have none and render as a dash
    assert "40/40" in row
    assert row.rstrip().endswith("-") and "-             -" in row


def test_recent_files_and_iter_records(tmp_path):
    for day, rows in (
        ("2026-12-10", [{"source": "a"}, {"source": "b"}]),
        ("2026-12-12", [{"source": "c"}, "not json"]),
    ):
        (tmp_path / f"requests-{day}.jsonl").write_text(
            "\n".join(json.dumps(r) if isinstance(r, dict) else r for r in rows) + "\n",
            encoding="utf-8",
        )
    files = usage_latency.recent_files(tmp_path, days=3, today="2026-12-12")
    assert [f.name for f in files] == ["requests-2026-12-10.jsonl", "requests-2026-12-12.jsonl"]
    assert [r["source"] for r in usage_latency.iter_records(files)] == ["a", "b", "c"]
    assert [
        r["source"] for r in usage_latency.iter_records(list(files) + [tmp_path / "missing.jsonl"])
    ] == ["a", "b", "c"]


def test_main_prints_a_table_for_a_given_directory(tmp_path, capsys, monkeypatch):
    import datetime

    fixed = datetime.date(2026, 12, 12)

    class _FakeDate(datetime.date):
        @classmethod
        def today(cls):
            return fixed

    monkeypatch.setattr(datetime, "date", _FakeDate)
    (tmp_path / "requests-2026-12-12.jsonl").write_text(
        json.dumps(_rec(0)) + "\n" + json.dumps(_rec(1, source="subagent")) + "\n", encoding="utf-8"
    )
    assert (
        usage_latency.main(["--usage-dir", str(tmp_path), "--days", "1", "--sources", "chat"]) == 0
    )
    out = capsys.readouterr().out
    assert "1 file(s)" in out and "1 call(s)" in out
    assert "chat" in out and "subagent" not in out


def test_main_reports_an_empty_window(tmp_path, capsys):
    assert (
        usage_latency.main(["--usage-dir", str(tmp_path), "--days", "1", "--today", "2026-12-12"])
        == 0
    )
    assert "no usage records in range" in capsys.readouterr().out
