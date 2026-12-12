"""Model-request latency breakdown, end to end through the real engine.

A scripted-model turn with one tool call is driven through ``_run_stream``
(the path every real turn takes). The usage log must then carry, per model
step, the breakdown the side channel measured — and nothing about the turn's
own events may change (``test_event_contract.py`` and the engine golden pin
that; they run alongside).
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths, server
from ginno_runtime.api.stream import turn as turn_mod
from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call

pytestmark = pytest.mark.unit


@pytest.fixture
def bypass_on(isolated_home):
    """bash is "ask" in the seeded policy; the turn should run it, not park."""
    sp = isolated_home / "settings.json"
    s = json.loads(sp.read_text())
    s["bypass_permissions"] = True
    sp.write_text(json.dumps(s))


def _usage(inp: int, out: int, cached: int = 0) -> dict:
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": inp + out,
        "input_token_details": {"cache_read": cached},
    }


def _chat_rows(sid: str) -> list[dict]:
    path = paths.usage_dir() / f"requests-{time.strftime('%Y-%m-%d')}.jsonl"
    rows = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    return [r for r in rows if r.get("source") == "chat" and r.get("session_id") == sid]


def test_tool_turn_writes_the_latency_breakdown_per_model_step(
    client, create_session, bypass_on, caplog
):
    model = ScriptedChatModel(
        scripts=[
            script(
                tool_calls=[script_tool_call("bash", {"command": "echo LATENCY_OK"})],
                usage=_usage(1200, 30),
            ),
            script(text="done", usage=_usage(1300, 20, cached=1100)),
        ]
    )
    sid = create_session(model, agent_id="dev")
    session = server._SESSIONS[sid]
    cfg = {
        "configurable": {
            "thread_id": sid,
            "project_slug": "default",
            "agent_id": "dev",
            "turn_id": "t-latency",
            "user_text": "跑一下",
        }
    }

    with caplog.at_level(logging.INFO, logger="ginno.turn"):
        asyncio.run(turn_mod._run_stream(None, session["graph"], cfg, "跑一下", session, "dev"))

    rows = _chat_rows(sid)
    assert len(rows) == 2, "one usage record per model step"
    first, second = rows

    # Step 1: the request's own numbers. It is the first step of the turn, so
    # there is no inter-step gap to report.
    assert first["attempts"] == 1
    assert first["wait_ms"] == 0
    for key in ("total_ms", "ttfb_ms", "first_token_ms", "stream_ms"):
        assert type(first[key]) is int, key
    assert first["latency_ms"] == first["total_ms"]  # the old field now carries data
    assert 0 <= first["ttfb_ms"] <= first["first_token_ms"] <= first["total_ms"]
    assert first["cache_hit"] is False

    # Step 2: follows a tool call, so the gap is tool execution + graph
    # overhead, and the tool share can never exceed the gap.
    assert 0 <= second["gap_ms"]
    assert 0 <= second["tool_ms"] <= second["gap_ms"]
    assert second["cache_hit"] is True
    assert second["input_tokens"] == 1300 and second["cache_read_tokens"] == 1100

    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("model_latency ")]
    assert len(lines) == 2
    for line, row in zip(lines, rows):
        assert f"session={sid} " in line and "turn=t-latency " in line
        assert "source=chat " in line and f"model={row['model']} " in line
        assert f"total_ms={row['total_ms']} " in line and f"attempts={row['attempts']} " in line
        assert f"cache_read={row['cache_read_tokens']} cache_hit={row['cache_hit']}" in line
    assert "gap_ms=" not in lines[0]
    assert f"gap_ms={second['gap_ms']} " in lines[1]
    assert lines[1].endswith(f"tool_ms={second['tool_ms']}")

    # The turn really ran the tool and answered: instrumentation is not all it did.
    assert any(
        "LATENCY_OK" in str(m.content)
        for m in session["graph"].get_state({"configurable": {"thread_id": sid}}).values["messages"]
    )


def test_turn_leaves_no_timing_state_behind(client, create_session, caplog):
    """The per-session queue is released when the turn segment ends."""
    from ginno_runtime import model_timing

    model = ScriptedChatModel(scripts=[script(text="plain answer", usage=_usage(500, 10))])
    sid = create_session(model, agent_id="dev")
    session = server._SESSIONS[sid]
    cfg = {
        "configurable": {
            "thread_id": sid,
            "project_slug": "default",
            "agent_id": "dev",
            "turn_id": "t-clean",
        }
    }
    asyncio.run(turn_mod._run_stream(None, session["graph"], cfg, "你好", session, "dev"))

    assert len(_chat_rows(sid)) == 1
    assert model_timing._pending.get(sid) in (None, [])
    assert sid not in model_timing._last_done and sid not in model_timing._last_tool_done
