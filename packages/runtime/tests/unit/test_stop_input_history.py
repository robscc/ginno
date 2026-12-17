"""Repair the accepted user input only if the stopped execution never committed it."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from ginno_runtime import compaction
from ginno_runtime.api.stream.heal import _heal_interrupted_turn

pytestmark = pytest.mark.unit


def graph_with(messages):
    return SimpleNamespace(
        aget_state=AsyncMock(return_value=SimpleNamespace(values={"messages": messages})),
        aupdate_state=AsyncMock(),
    )


async def test_missing_input_keeps_identity_files_and_partial_response_after_an_older_answer():
    previous = AIMessage(id="prior", content="previous answer")
    graph = graph_with([previous])
    config = {"configurable": {"thread_id": "stop-history", "turn_id": "turn--a1", "_ui_turn_id": "turn"}}
    submitted = HumanMessage(id="turn", content="new request", additional_kwargs={"origin": "test"})
    inputs = {
        "messages": [HumanMessage(content="context"), submitted, HumanMessage(id="modctx-turn", content="hidden")],
        "attached_files": [{"id": "new-file"}],
    }
    assert await _heal_interrupted_turn(graph, config, "partial", input_state=inputs)
    graph.aupdate_state.assert_awaited_once()
    cfg, update = graph.aupdate_state.await_args.args
    assert cfg["configurable"]["turn_id"] == "turn--a1:stop"
    assert update["attached_files"] == inputs["attached_files"]
    restored, partial = update["messages"]
    assert restored == submitted
    assert isinstance(partial, AIMessage) and partial.content == "partial"
    assert update["pending_tool_calls"] == []


@pytest.mark.parametrize("case", ["committed", "compacted", "resume", "different_turn"])
async def test_stop_does_not_reinsert_committed_or_unrelated_messages(monkeypatch, case):
    sid = "stop-history"
    config = {"configurable": {"thread_id": sid, "turn_id": "turn"}}
    user = HumanMessage(id="other" if case == "different_turn" else "turn", content="request")
    graph = graph_with([user] if case == "committed" else [])
    if case == "compacted":
        monkeypatch.setitem(compaction._MID_STATE, sid, (1, 1.25))
    state = None if case == "resume" else {"messages": [user]}
    assert await _heal_interrupted_turn(graph, config, input_state=state)
    graph.aupdate_state.assert_not_awaited()


def test_queued_pending_writes_cannot_change_the_repaired_checkpoint(isolated_home):
    from langgraph.checkpoint.base import empty_checkpoint

    from ginno_runtime.checkpointer import ABANDONED_TURNS, FileCheckpointer

    saver = FileCheckpointer("default", surface_pending_writes=True)
    original = {"configurable": {"thread_id": "queued-writes", "turn_id": "delayed-turn"}}
    saved = saver.put(original, empty_checkpoint(), {"source": "input", "step": -1}, {})
    saved["configurable"]["turn_id"] = "delayed-turn"
    ABANDONED_TURNS.add("delayed-turn")
    try:
        saver.put_writes(saved, [("context", "stale")], "old")
        assert saver.get_tuple(saved).pending_writes is None
    finally:
        ABANDONED_TURNS.discard("delayed-turn")
