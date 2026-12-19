"""In-flight turn stats for the ``turn_state`` reconnect probe.

Regression for the 2026-12-19 incident: a subagent 37 tool ops deep showed
"1m42s · ↑3.35k · ↓1.4k · ⚡3" in the turn footer. The live turn-meta is
accumulated client-side from ``turn.start`` / ``usage`` frames only, so a view
attached mid-turn (force-refresh, opening the subagent session late) counted
the turn from the moment it attached. The server owns the authoritative tally
(``ctx._turn_usage``) and start time (``ctx._mods_t0``) and now ships both on
the probe.
"""

from __future__ import annotations

import inspect
import re
import time

import pytest

from ginno_runtime import server_shared as shared
from ginno_runtime.api.stream.stages import run as stages_run
from ginno_runtime.api.stream.ws import loop as ws_loop

pytestmark = pytest.mark.unit

SID = "s-live-meta"


class _Ctx:
    def __init__(self, elapsed_s: float = 0.0, **usage) -> None:
        self._mods_t0 = time.monotonic() - elapsed_s
        self._turn_usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 0,
            **usage,
        }


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch):
    shared._RUNNING_TURNS.pop(SID, None)
    shared._LIVE_TURN_CTX.pop(SID, None)
    yield
    shared._RUNNING_TURNS.pop(SID, None)
    shared._LIVE_TURN_CTX.pop(SID, None)


def _running(ctx) -> None:
    shared._RUNNING_TURNS[SID] = "turn-1"
    shared._LIVE_TURN_CTX[SID] = ctx


def test_idle_session_has_no_meta():
    assert shared.live_turn_meta(SID) is None


def test_ctx_without_running_registration_is_not_reported():
    # A pop path that cleared _RUNNING_TURNS but not the ctx entry must not
    # surface stats: the running flag is the gate.
    shared._LIVE_TURN_CTX[SID] = _Ctx(elapsed_s=5, input_tokens=10, calls=1)
    assert shared.live_turn_meta(SID) is None


def test_running_turn_reports_accumulated_usage_and_origin():
    ctx = _Ctx(
        elapsed_s=100.0,
        input_tokens=3350,
        output_tokens=1400,
        calls=12,
        cache_read_tokens=2000,
        reasoning_tokens=300,
        last_input_tokens=900,
    )
    _running(ctx)
    before = time.time()
    meta = shared.live_turn_meta(SID)
    assert meta is not None
    assert meta["input_tokens"] == 3350
    assert meta["output_tokens"] == 1400
    assert meta["calls"] == 12
    assert meta["cache_read_tokens"] == 2000
    assert meta["reasoning_tokens"] == 300
    assert meta["context_tokens"] == 900
    # started_at derives from the ctx clock (survives internal retries), not
    # from _RUNNING_TURNS_AT (re-armed per execution).
    assert before - 100.5 <= meta["started_at"] <= before - 99.5
    assert "cache_creation_tokens" not in meta


def test_meta_is_read_only_towards_the_registry():
    ctx = _Ctx(elapsed_s=1, cache_creation_tokens=77)
    _running(ctx)
    meta = shared.live_turn_meta(SID)
    assert meta["cache_creation_tokens"] == 77
    meta["calls"] = 999
    assert ctx._turn_usage.get("calls") in (None, 0)
    assert shared.live_turn_meta(SID)["calls"] == 0


def test_engine_chokepoint_registers_the_ctx_next_to_the_running_stamp():
    src = inspect.getsource(stages_run._setup_identity)
    assert re.search(
        r"_RUNNING_TURNS_AT\[ctx\.session_id\] = .*?\n.*?_LIVE_TURN_CTX\[ctx\.session_id\] = ctx",
        src,
        re.DOTALL,
    )


def test_turn_state_probe_ships_the_meta_only_while_running():
    src = inspect.getsource(ws_loop)
    block = src[src.index('kind == "turn_state"') : src.index('kind == "reasoning_summary_state"')]
    assert "_meta = live_turn_meta(session_id) if _running else None" in block
    assert '**({"turn_meta": _meta} if _meta else {})' in block
