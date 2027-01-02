"""Prompt-cache friendliness regressions for deferred tool disclosure.

Two properties the provider prefix cache depends on:
1. A completed turn's prompt prefix (system + earlier turns' messages) must be
   byte-identical when the next turn starts. The deferred catalog note must not
   live only in a per-request copy of the current user message.
2. Parallel discovery should load every requested tool in ONE bindings update
   (one tools-array change = one cache rebuild), not one per tool_search call.
"""
from __future__ import annotations

import json

import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool

from ginno_runtime import tool_disclosure as disclosure
from ginno_runtime.graph import build_graph
from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call

pytestmark = pytest.mark.unit

TARGET = "mcp_reports_publish"
SECOND = "mcp_reports_export"


def small_tool(name, description="Read a report.", func=None):
    return StructuredTool.from_function(func or (lambda: "fixture output"), name=name, description=description)


def many_tools(n):
    return [small_tool(f"mcp_demo_read_report_{i}", f"Read fixture report {i}.") for i in range(n)]


def sig(m):
    return {
        "type": getattr(m, "type", ""),
        "content": m.content if isinstance(m.content, str) else json.dumps(m.content, ensure_ascii=False),
        "tool_calls": [(tc.get("name"), tc.get("args"), tc.get("id")) for tc in (getattr(m, "tool_calls", None) or [])],
        "tool_call_id": getattr(m, "tool_call_id", None),
        "name": getattr(m, "name", None),
    }


class RecordingModel(ScriptedChatModel):
    records: list = []
    _tools: list = []

    def bind_tools(self, tools, **kwargs):
        self._tools = [t["function"]["name"] if isinstance(t, dict) else t.name for t in (tools or [])]
        return self

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self.records.append({"tools": list(self._tools), "messages": [sig(m) for m in messages]})
        return await super()._agenerate(messages, stop, run_manager, **kwargs)


def cfg(sid, turn_id):
    return {"configurable": {"thread_id": sid, "turn_id": turn_id, "project_slug": "default"}}


def turn_msg(turn_id, text):
    return {"messages": [HumanMessage(content=text, id=turn_id)], "agent_id": "dev",
            "pending_tool_calls": [], "tool_disclosure_enabled": True}


async def test_deferred_prefix_survives_turn_boundary(isolated_home):
    tools = [small_tool("bash"), small_tool(TARGET, "Publish the report.", lambda destination: "ok"),
             *many_tools(70)]
    model = RecordingModel(scripts=[
        script(tool_calls=[script_tool_call(disclosure.SEARCH, {"query": TARGET, "limit": 1}, "s1")]),
        script(tool_calls=[script_tool_call(TARGET, {"destination": "release"}, "c1")]),
        script(text="Published."),
        script(text="Thanks."),
    ])
    graph = build_graph(model, "default", str(isolated_home), all_tools=tools)
    await graph.ainvoke(turn_msg("turn-1", "Publish the report."), cfg("cache-prefix", "turn-1"), durability="sync")
    turn1_last = model.records[-1]
    await graph.ainvoke(turn_msg("turn-2", "Thanks."), cfg("cache-prefix", "turn-2"), durability="sync")
    turn2_first = model.records[-1]

    # The deferred catalog note lives in the stable system layer (not in a
    # per-request user-message copy that the next turn would lose).
    first_messages = model.records[0]["messages"]
    system = next(m["content"] for m in first_messages if m["type"] == "system")
    assert system.count("[Tool definitions are loaded on demand.") == 1
    assert all(
        "[Tool definitions are loaded on demand." not in m["content"]
        for m in first_messages if m["type"] == "human"
    )

    # The previous turn's exact request prefix (system + user message + tool
    # exchange) must be reused verbatim by the next turn's first request.
    assert turn2_first["tools"] == turn1_last["tools"]
    prefix = turn1_last["messages"]
    assert turn2_first["messages"][:len(prefix)] == prefix


async def test_parallel_tool_search_calls_load_in_one_batch(isolated_home):
    tools = [small_tool("bash"), small_tool(TARGET, "Publish the report."),
             small_tool(SECOND, "Export the report."), *many_tools(70)]
    model = RecordingModel(scripts=[
        script(tool_calls=[
            script_tool_call(disclosure.SEARCH, {"query": TARGET, "limit": 1}, "s1"),
            script_tool_call(disclosure.SEARCH, {"query": SECOND, "limit": 1}, "s2"),
        ]),
        script(tool_calls=[
            script_tool_call(TARGET, {"destination": "release"}, "c1"),
            script_tool_call(SECOND, {}, "c2"),
        ]),
        script(text="Done."),
    ])
    graph = build_graph(model, "default", str(isolated_home), all_tools=tools)
    await graph.ainvoke(turn_msg("turn-1", "Publish and export."), cfg("cache-batch", "turn-1"), durability="sync")

    # Both searches were answered, and the very next model request bound both
    # tools in one shot (tools array changed once).
    assert len(model.records) == 3
    assert TARGET in model.records[1]["tools"] and SECOND in model.records[1]["tools"]
    assert model.records[2]["tools"] == model.records[1]["tools"]
    search_replies = [
        m for m in model.records[1]["messages"]
        if m["type"] == "tool" and m["name"] == disclosure.SEARCH
    ]
    assert sorted(m["tool_call_id"] for m in search_replies) == ["s1", "s2"]


def test_multi_query_search_loads_targets_in_order_and_dedupes(isolated_home):
    entries = disclosure.Catalog().describe([
        small_tool(TARGET, "Publish the report."),
        small_tool(SECOND, "Export the report."),
        small_tool("bash", "Run a shell command."),
    ])
    bash = entries["bash"]
    state = {
        "session_id": "multi-query", "mode": "deferred", "budget": 12_000,
        "bindings": [{"name": "bash", "version": bash.version, "tokens": bash.tokens, "discovered": False}],
    }
    message, updated = disclosure.search(entries, state, {
        "id": "call-multi",
        "args": {"queries": [TARGET, TARGET.upper(), SECOND], "limit": 1},
    })
    assert message.status == "success"
    assert [b["name"] for b in updated["bindings"]] == ["bash", TARGET, SECOND]
    assert updated["bindings"][1]["discovered"] and updated["bindings"][2]["discovered"]
    assert message.content.splitlines() == [
        f"{TARGET}: loaded for the next request",
        f"{SECOND}: loaded for the next request",
    ]

    # Same-tool repeated query returns the cached reply and adds nothing twice.
    again, same = disclosure.search(entries, updated, {
        "id": "call-again",
        "args": {"query": TARGET, "limit": 1},
    })
    assert again.content == f"{TARGET}: already loaded"
    assert [b["name"] for b in same["bindings"]] == ["bash", TARGET, SECOND]

    empty, unchanged = disclosure.search(entries, state, {"id": "call-empty", "args": {}})
    assert empty.status == "error"
    assert "query" in empty.content
    assert unchanged == state
