"""Menubar token throughput (token_rate) unit tests."""

from __future__ import annotations

import pytest

from ginno_runtime import token_rate, usage_store

pytestmark = pytest.mark.unit


def test_aggregates_input_plus_output_over_window():
    token_rate.note_call(ts=100.0, input_tokens=4_000, output_tokens=1_000, duration_ms=1_000)
    token_rate.note_call(ts=101.0, input_tokens=2_000, output_tokens=0, duration_ms=500)
    # (4000+1000 + 2000) tokens inside the 10s window / 10s = 700 tok/s
    assert token_rate.current_tok_s(101.0) == pytest.approx(700.0)


def test_concurrent_calls_add_up():
    # Four calls running in parallel (same wall span) must show 4x the
    # throughput of one — the old Σtokens/Σdurations formula stayed flat.
    token_rate.note_call(ts=200.0, input_tokens=1_000, output_tokens=0, duration_ms=1_000)
    single = token_rate.current_tok_s(200.0)
    assert single == pytest.approx(1_000.0 / token_rate.WINDOW_S)
    for _ in range(3):
        token_rate.note_call(ts=200.0, input_tokens=1_000, output_tokens=0, duration_ms=1_000)
    assert token_rate.current_tok_s(200.0) == pytest.approx(4 * single)


def test_tokens_are_spread_over_the_call_span():
    # A call that ended 9s ago with a 2s duration only contributes the part of
    # its span still inside the window (1 of 2 seconds → half its tokens).
    token_rate.note_call(ts=100.0, input_tokens=2_000, output_tokens=0, duration_ms=2_000)
    # now = 109 → window [99, 109], overlap with [98, 100] = 1s of 2s → 1000 tok
    assert token_rate.current_tok_s(109.0) == pytest.approx(1_000.0 / token_rate.WINDOW_S)


def test_old_samples_expire_and_idle_is_zero():
    token_rate.note_call(ts=100.0, input_tokens=1_000, output_tokens=0, duration_ms=1_000)
    # Still inside the window at 109.9 → the last 0.1s of the call counts.
    assert token_rate.current_tok_s(100.0 + token_rate.WINDOW_S - 0.1) == pytest.approx(
        1_000.0 * 0.1 / token_rate.WINDOW_S
    )
    assert token_rate.current_tok_s(100.0 + token_rate.WINDOW_S + 0.1) == 0.0
    assert token_rate.current_tok_s(1_000.0) == 0.0


def test_invalid_samples_ignored():
    token_rate.note_call(ts=1.0, input_tokens=0, output_tokens=0, duration_ms=1_000)
    token_rate.note_call(ts=1.0, input_tokens=100, output_tokens=0, duration_ms=0)
    token_rate.note_call(ts=1.0, input_tokens=100, output_tokens=0, duration_ms=None)
    assert token_rate.current_tok_s(1.0) == 0.0


def test_usage_store_record_feeds_rate_but_synthetic_skipped(isolated_home):
    now = 1_700_000_000.0
    usage_store.record(
        input_tokens=9_000, output_tokens=1_000,
        provider="p", model="m", ts=now, timing={"total_ms": 2_000},
    )
    # 10k tokens processed during a 2s call inside the 10s window.
    assert token_rate.current_tok_s(now) == pytest.approx(1_000.0)
    token_rate.reset()
    # context_baseline is synthetic → never feeds throughput
    usage_store.record(
        input_tokens=50_000, output_tokens=0,
        provider="", model="", source="context_baseline", ts=now,
        latency_ms=1_000,
    )
    assert token_rate.current_tok_s(now) == 0.0
