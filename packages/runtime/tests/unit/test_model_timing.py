"""model_timing — the latency side channel's state machine (fake clock).

Covers the pairing rules the usage record depends on: what one logical request
reports, how two steps in a row yield ``gap_ms`` / ``tool_ms``, that back-off
is reported as ``wait_ms`` and that chunks of a failed attempt are not billed
to the next one, that a request failing as a whole is dropped, that an
in-flight request is never paired early, that the per-session cap holds, and
that a tool timestamp from an earlier gap cannot leak into a later one.
"""

from __future__ import annotations

import pytest

from ginno_runtime import model_timing
from ginno_runtime.usage_store import TIMING_FIELDS

pytestmark = pytest.mark.unit


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, ms: float) -> None:
        self.t += ms / 1000.0


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(model_timing, "_now", c)
    _reset()
    yield c
    _reset()


def _reset() -> None:
    model_timing._pending.clear()
    model_timing._last_done.clear()
    model_timing._last_tool_done.clear()


def _request(
    clock: _Clock,
    key: str,
    *,
    ttfb: float = 150,
    stream: float = 850,
    first_payload_after: float = 30,
) -> None:
    """One successful request: begin, send, first chunk, first payload, return."""
    model_timing.begin(key)
    model_timing.attempt_start(key)
    clock.advance(ttfb)
    model_timing.note_first_chunk(key, has_payload=False)
    clock.advance(first_payload_after)
    model_timing.note_first_chunk(key, has_payload=True)
    clock.advance(stream)
    model_timing.attempt_end(key)


def test_one_request_reports_its_own_breakdown(clock):
    _request(clock, "s1")
    clock.advance(5)  # time after the return is not part of the request
    timing = model_timing.collect("s1")
    assert timing == {
        "attempts": 1,
        "wait_ms": 0,
        "total_ms": 1030,
        "ttfb_ms": 150,
        "stream_ms": 880,
        "first_token_ms": 180,
    }
    assert set(timing) <= set(TIMING_FIELDS)
    assert model_timing.collect("s1") is None  # consumed exactly once


def test_second_step_reports_gap_and_the_tool_share_of_it(clock):
    _request(clock, "s1")
    assert "gap_ms" not in model_timing.collect("s1")  # a first step has no gap
    clock.advance(100)
    model_timing.note_tool_done("s1")
    clock.advance(40)
    _request(clock, "s1")
    timing = model_timing.collect("s1")
    assert timing["gap_ms"] == 140
    assert timing["tool_ms"] == 100
    # the remainder bounds the graph overhead after the tools finished
    assert timing["gap_ms"] - timing["tool_ms"] == 40


def test_nudge_step_has_a_gap_but_no_tool_share(clock):
    """A step with no tool in between reports the turnaround only."""
    _request(clock, "s1")
    model_timing.collect("s1")
    clock.advance(12)
    _request(clock, "s1")
    timing = model_timing.collect("s1")
    assert timing["gap_ms"] == 12
    assert "tool_ms" not in timing


def test_back_off_is_wait_and_a_failed_attempt_keeps_its_chunks(clock):
    model_timing.begin("s1")
    model_timing.attempt_start("s1")
    clock.advance(2000)
    model_timing.note_first_chunk("s1", has_payload=True)  # chunks of attempt 1
    clock.advance(500)
    model_timing.add_wait("s1", 30.0)
    clock.advance(30_000)
    model_timing.attempt_start("s1")  # attempt 2
    clock.advance(100)
    model_timing.note_first_chunk("s1", has_payload=True)
    clock.advance(400)
    model_timing.attempt_end("s1")
    timing = model_timing.collect("s1")
    assert timing["attempts"] == 2
    assert timing["wait_ms"] == 30_000
    assert timing["total_ms"] == 500
    assert timing["ttfb_ms"] == 100  # measured from the retry, not attempt 1
    assert timing["stream_ms"] == 400


def test_request_failing_as_a_whole_is_dropped_and_does_not_anchor_the_next_gap(clock):
    _request(clock, "s1")
    model_timing.collect("s1")
    clock.advance(50)
    model_timing.begin("s1")
    model_timing.attempt_start("s1")
    clock.advance(7000)
    model_timing.abandon("s1")  # provider error after retries
    assert model_timing.collect("s1") is None
    clock.advance(25)
    _request(clock, "s1")
    timing = model_timing.collect("s1")
    # anchored on the previous *successful* step, not on the failed request
    assert timing["gap_ms"] == 50 + 7000 + 25


def test_in_flight_request_is_not_paired_early(clock):
    model_timing.begin("s1")
    model_timing.attempt_start("s1")
    clock.advance(10)
    assert model_timing.collect("s1") is None
    model_timing.attempt_end("s1")
    assert model_timing.collect("s1")["total_ms"] == 10


def test_per_session_queue_is_capped_and_sessions_are_independent(clock):
    for _ in range(12):
        model_timing.begin("s1")
    assert len(model_timing._pending["s1"]) == model_timing._MAX_PENDING
    assert model_timing._pending["s1"][0]["attempts"] == 0  # oldest were dropped
    _request(clock, "s2")
    assert model_timing.collect("s2")["attempts"] == 1
    assert model_timing._pending["s2"] == []  # consumed, nothing left to pair
    assert len(model_timing._pending["s1"]) == model_timing._MAX_PENDING


def test_tool_timestamp_from_an_earlier_gap_does_not_leak(clock):
    _request(clock, "s1")
    model_timing.collect("s1")
    clock.advance(80)
    model_timing.note_tool_done("s1")
    clock.advance(20)
    _request(clock, "s1")
    assert model_timing.collect("s1")["tool_ms"] == 80
    clock.advance(15)  # no new tool in this gap
    _request(clock, "s1")
    timing = model_timing.collect("s1")
    assert timing["gap_ms"] == 15
    assert "tool_ms" not in timing


def test_clear_ends_the_segment_so_no_gap_spans_a_park(clock):
    _request(clock, "s1")
    model_timing.collect("s1")
    model_timing.note_tool_done("s1")
    model_timing.clear("s1")  # turn parked at an approval
    clock.advance(3_600_000)  # the user goes for lunch
    _request(clock, "s1")
    timing = model_timing.collect("s1")
    assert "gap_ms" not in timing
    assert "tool_ms" not in timing
    # …and the stale tool anchor is gone: it cannot become a later gap's tool_ms
    clock.advance(9)
    _request(clock, "s1")
    follow = model_timing.collect("s1")
    assert follow["gap_ms"] == 9 and "tool_ms" not in follow


def test_collect_of_an_unknown_session_is_none_and_add_wait_needs_a_queue(clock):
    assert model_timing.collect("nope") is None
    model_timing.add_wait("nope", 5.0)  # must not create state
    model_timing.abandon("nope")
    model_timing.note_first_chunk("nope", has_payload=True)
    model_timing.note_tool_done("nope")
    assert model_timing.collect("nope") is None


def test_every_entry_point_survives_a_broken_clock(monkeypatch):
    _reset()
    monkeypatch.setattr(model_timing, "_now", _boom)
    for call in (
        lambda: model_timing.begin("s"),
        lambda: model_timing.attempt_start("s"),
        lambda: model_timing.attempt_end("s"),
        lambda: model_timing.add_wait("s", 1.0),
        lambda: model_timing.note_first_chunk("s", has_payload=True),
        lambda: model_timing.note_tool_done("s"),
        lambda: model_timing.abandon("s"),
        lambda: model_timing.collect("s"),
        lambda: model_timing.clear("s"),
    ):
        call()
    assert model_timing.collect("s") is None
    _reset()


def _boom() -> float:
    raise RuntimeError("clock exploded")


def test_records_with_missing_attempts_do_not_raise_in_collect(clock):
    model_timing.begin("s1")
    model_timing._pending["s1"][-1]["t_response"] = model_timing._now()
    assert model_timing.collect("s1") is None  # t_request missing → swallowed


# --------------------------------------------------------------------------- #
# chunk_has_payload
# --------------------------------------------------------------------------- #


class _Chunk:
    def __init__(self, content=None, tool_call_chunks=None, **extra):
        self.content = content
        self.tool_call_chunks = tool_call_chunks
        self.additional_kwargs = extra


@pytest.mark.parametrize(
    "chunk",
    [
        _Chunk(content="你"),
        _Chunk(content=[{"type": "text", "text": "hi"}]),
        _Chunk(content="", tool_call_chunks=[{"name": "bash", "args": "", "index": 0}]),
        _Chunk(reasoning_content="thinking…"),
        _Chunk(thinking="…"),
    ],
)
def test_chunk_with_visible_start_counts_as_payload(chunk):
    assert model_timing.chunk_has_payload(chunk) is True


@pytest.mark.parametrize(
    "chunk",
    [
        _Chunk(content=""),
        _Chunk(content=[]),
        _Chunk(finish_reason=None),
        _Chunk(reasoning_content=""),
        object(),
    ],
)
def test_empty_or_foreign_chunk_is_not_payload(chunk):
    assert model_timing.chunk_has_payload(chunk) is False
