"""usage_store — the optional latency breakdown on a record.

``record(timing=…)`` copies integer values of ``TIMING_FIELDS`` and nothing
else, derives ``cache_hit`` from the counters, and leaves the pre-existing
record shape untouched when no timing is given (readers built before the
instrumentation must keep working).
"""

from __future__ import annotations

import time

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths, usage_store

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_store_cache():
    usage_store.reset_cache()
    yield
    usage_store.reset_cache()


def _rows(isolated_home) -> list[dict]:
    path = paths.usage_dir() / f"requests-{time.strftime('%Y-%m-%d')}.jsonl"
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _base(**kw) -> dict:
    return {
        "input_tokens": 1000,
        "output_tokens": 100,
        "cache_read_tokens": 0,
        "provider": "openai",
        "model": "m",
        **kw,
    }


def test_timing_fields_are_copied_as_ints(isolated_home):
    usage_store.record(
        **_base(
            latency_ms=1030,
            timing={
                "attempts": 1,
                "wait_ms": 0,
                "total_ms": 1030,
                "ttfb_ms": 150,
                "stream_ms": 880,
                "gap_ms": 140,
                "tool_ms": 100,
                "first_token_ms": 180,
            },
        )
    )
    row = _rows(isolated_home)[-1]
    assert {k: row[k] for k in usage_store.TIMING_FIELDS} == {
        "attempts": 1,
        "wait_ms": 0,
        "total_ms": 1030,
        "ttfb_ms": 150,
        "stream_ms": 880,
        "gap_ms": 140,
        "tool_ms": 100,
        "first_token_ms": 180,
    }
    assert row["latency_ms"] == 1030


def test_unknown_or_non_integer_values_never_grow_the_record(isolated_home):
    usage_store.record(
        **_base(
            timing={
                "ttfb_ms": "150",  # wrong type
                "attempts": True,  # bool is not an int for the record
                "wait_ms": 12.5,  # float
                "prompt": "must not land in the log",
                "tool_ms": None,
                "total_ms": 7,
            }
        )
    )
    row = _rows(isolated_home)[-1]
    assert "ttfb_ms" not in row and "attempts" not in row and "wait_ms" not in row
    assert "prompt" not in row and "tool_ms" not in row
    assert row["total_ms"] == 7
    assert set(row) == {
        "ts",
        "session_id",
        "project_slug",
        "agent_id",
        "turn_id",
        "source",
        "provider",
        "model",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "reasoning_tokens",
        "latency_ms",
        "ok",
        "error",
        "cache_hit",
        "total_ms",
    }


def test_record_without_timing_keeps_the_old_shape(isolated_home):
    usage_store.record(**_base())
    row = _rows(isolated_home)[-1]
    assert not set(usage_store.TIMING_FIELDS) & set(row)
    assert row["latency_ms"] is None


@pytest.mark.parametrize(
    ("cache_read", "ok", "expected"),
    [(0, True, False), (600, True, True), (600, False, False)],
)
def test_cache_hit_is_derived_and_never_true_for_a_failed_call(
    isolated_home, cache_read, ok, expected
):
    usage_store.record(**_base(cache_read_tokens=cache_read, ok=ok, error=None if ok else "boom"))
    assert _rows(isolated_home)[-1]["cache_hit"] is expected


def test_timing_fields_match_the_side_channel(isolated_home):
    """The two lists are maintained separately; a drift would silently drop data."""
    from ginno_runtime import model_timing

    assert usage_store.TIMING_FIELDS == model_timing.TIMING_FIELDS
    assert set(model_timing.TIMING_FIELDS) == {
        "attempts",
        "wait_ms",
        "total_ms",
        "ttfb_ms",
        "first_token_ms",
        "stream_ms",
        "gap_ms",
        "tool_ms",
    }
