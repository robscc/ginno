"""History replay of an in-flight tool call inside a LIVE turn.

Regression for the 2026-12-19 incident: the checkpoint is written as soon as
agent_node returns, so while a (long) bash tool is still executing the
transcript ends with an AIMessage whose tool call has no ToolMessage yet.
``/history`` rendered that call as ``pending=false`` with empty content, so
after a force-refresh the running command showed as finished-with-no-output.
"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ginno_runtime import server_shared as shared
from ginno_runtime.api.messages_ui import _messages_to_ui

pytestmark = pytest.mark.unit

SID = "s-live"


def _bash(tid: str, cmd: str = "sleep 300") -> dict:
    return {"name": "bash", "args": {"command": cmd}, "id": tid, "type": "tool_call"}


def _tools(msgs, session_id: str = SID) -> list[dict]:
    out = _messages_to_ui(msgs, None, None, project_slug="default", session_id=session_id)
    return [b for m in out for b in (m.get("blocks") or []) if b.get("kind") == "tool"]


def _live(monkeypatch) -> None:
    monkeypatch.setitem(shared._RUNNING_TURNS, SID, "turn-live")


def test_inflight_call_in_live_turn_is_pending(monkeypatch):
    _live(monkeypatch)
    msgs = [
        HumanMessage(id="u1", content="盯着 CI"),
        AIMessage(id="a1", content="", tool_calls=[_bash("c1", cmd="python3 -u -")]),
    ]
    (block,) = _tools(msgs)
    assert block["pending"] is True
    assert block["content"] == ""
    assert block["argsPreview"] == "python3 -u -"


def test_finished_call_in_live_turn_is_not_pending(monkeypatch):
    _live(monkeypatch)
    msgs = [
        HumanMessage(id="u1", content="跑一下"),
        AIMessage(id="a1", content="", tool_calls=[_bash("c1")]),
        ToolMessage(id="r1", tool_call_id="c1", name="bash", content="[exit 0]\nok"),
        AIMessage(id="a2", content="", tool_calls=[_bash("c2")]),
    ]
    first, second = _tools(msgs)
    assert first["pending"] is False and first["content"].startswith("[exit 0]")
    assert second["pending"] is True


def test_dangling_call_in_idle_session_stays_not_pending():
    # Crash leftover: same transcript, but no turn is running — must not spin forever.
    msgs = [
        HumanMessage(id="u1", content="x"),
        AIMessage(id="a1", content="", tool_calls=[_bash("c1")]),
    ]
    (block,) = _tools(msgs)
    assert block["pending"] is False


def test_only_the_session_owning_the_live_turn_is_pending(monkeypatch):
    _live(monkeypatch)
    msgs = [
        HumanMessage(id="u1", content="x"),
        AIMessage(id="a1", content="", tool_calls=[_bash("c1")]),
    ]
    (block,) = _tools(msgs, session_id="s-other")
    assert block["pending"] is False


def test_older_dangling_call_in_live_turn_is_not_pending(monkeypatch):
    # The dangling call was superseded by a later user message → it is a leftover,
    # not the in-flight one, even though the session is running a (new) turn.
    _live(monkeypatch)
    msgs = [
        HumanMessage(id="u1", content="x"),
        AIMessage(id="a1", content="", tool_calls=[_bash("c1")]),
        HumanMessage(id="u2", content="继续"),
        AIMessage(id="a2", content="好"),
    ]
    (block,) = _tools(msgs)
    assert block["pending"] is False
