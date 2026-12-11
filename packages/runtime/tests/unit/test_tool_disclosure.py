"""Tool discovery using the actual agent graph, checkpointer and model adapters."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import openai
import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.types import Command
from mcp.types import CallToolResult, CreateTaskResult, ServerCapabilities, Task, Tool

from ginno_runtime import providers, settings_store, tool_disclosure as disclosure
from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.graph import build_graph
from ginno_runtime.mcp import background, registry
from ginno_runtime.models import build_model
from ginno_runtime.tasks.registry import TaskRegistry
from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call

pytestmark = pytest.mark.unit
MODEL = "fixture-chat-model"
TARGET = "mcp_reports_publish"


def small_tool(name, description="Read a report.", func=None):
    return StructuredTool.from_function(func or (lambda: "fixture output"), name=name, description=description)


def many_tools(n, *, description="Read a report."):
    return [small_tool(f"mcp_demo_read_report_{i}", description) for i in range(n)]


def config(sid, turn="turn-1", **kwargs):
    return {"configurable": {"thread_id": sid, "turn_id": turn, "project_slug": "default", **kwargs}}


def turn(turn_id="turn-1", *, enabled=True, agent="dev"):
    return {"messages": [HumanMessage(content="Publish the report.", id=turn_id)],
            "agent_id": agent, "pending_tool_calls": [], "tool_disclosure_enabled": enabled}


def allow_only(*, ask=(), deny=()):
    settings_store.update(lambda data: {
        **data, "bypass_permissions": False, "permissions": {"allow": [], "ask": list(ask), "deny": list(deny)},
    })


class RecordingModel(ScriptedChatModel):
    bindings: list[list[str]] = []
    system_prompts: list[str] = []
    ginno_context_window: int = 0

    def bind_tools(self, tools, **kwargs):
        self.bindings.append([tool["function"]["name"] if isinstance(tool, dict) else tool.name for tool in tools])
        return self

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self.system_prompts.append(str(messages[0].content))
        return await super()._agenerate(messages, stop, run_manager, **kwargs)


@pytest.mark.parametrize(('n', 'window', 'description', 'deferred'), [
    (64, 0, "Read document.", False),
    (65, 0, "Read document.", True),
    (1, 0, "x" * 50_000, True),
    (1, 16_000, "x" * 7_000, True),
])
async def test_catalog_thresholds_on_graph(isolated_home, n, window, description, deferred):
    model = RecordingModel(scripts=[script(text="Good answer")], ginno_context_window=window)
    graph = build_graph(model, "default", str(isolated_home), all_tools=many_tools(n, description=description))
    result = await graph.ainvoke(turn(), config("threshold"))
    assert result["tool_disclosure"]["mode"] == ("deferred" if deferred else "full")
    assert model.bindings[0] == ([disclosure.SEARCH] if deferred else [tool.name for tool in many_tools(n)])


def install_http_model(client, protocol):
    providers.save_configs([{
        "id": "mock", "name": "Fixture", "enabled": True, "api_key": "test-key",
        "protocol": protocol, "base_url": "https://mock.invalid/v1", "default_model": MODEL,
    }], "mock")
    model = build_model("mock", max_retries=0)
    model.streaming = False
    model.disable_streaming = True
    sdk = openai.AsyncOpenAI(api_key="test-key", base_url="https://mock.invalid/v1", http_client=client)
    model.root_async_client = sdk
    model.async_client = sdk.chat.completions
    return model


def respond(protocol, *, text="Done", name=None, args=None, ident="fixture"):
    if protocol == "openai-responses":
        output = ([{"type": "function_call", "id": f"fc_{ident}", "call_id": ident,
                    "name": name, "arguments": json.dumps(args or {}), "status": "completed"}]
                  if name else [{"type": "message", "id": f"msg_{ident}", "role": "assistant", "status": "completed",
                                 "content": [{"type": "output_text", "text": text, "annotations": []}]}])
        return httpx.Response(200, json={"id": f"resp_{ident}", "object": "response", "created_at": 0,
                                         "status": "completed", "model": MODEL, "output": output})
    message = {"role": "assistant", "content": "" if name else text}
    if name:
        message["tool_calls"] = [{"id": ident, "type": "function", "function": {"name": name, "arguments": json.dumps(args or {})}}]
    return httpx.Response(200, json={"id": f"chatcmpl_{ident}", "object": "chat.completion", "created": 0,
                                     "model": MODEL, "choices": [{"index": 0, "message": message,
                                                                  "finish_reason": "tool_calls" if name else "stop"}]})


def names(body):
    return [tool.get("function", tool)["name"] for tool in body.get("tools", [])]


@pytest.mark.parametrize('protocol', ['openai-compatible', 'openai-responses'])
async def test_wire_search_approval_reconnect_and_session_order(isolated_home, protocol):
    allow_only(ask=[TARGET])
    actions = []
    calls = []
    second = "mcp_reports_export"

    def publish(destination: str) -> str:
        actions.append(destination)
        return "Report published"

    tools = [small_tool("bash"), small_tool(TARGET, "Publish the report to destination.", publish),
             small_tool(second, "Export the report."), *many_tools(62)]

    def serve(request):
        calls.append(json.loads(request.content))
        n = len(calls)
        if n == 1:
            return respond(protocol, name=disclosure.SEARCH, args={"query": TARGET, "limit": 1}, ident="search")
        if n == 2:
            return respond(protocol, name=TARGET, args={"destination": "release"}, ident="publish")
        if n == 4:
            return respond(protocol, name=disclosure.SEARCH, args={"query": second, "limit": 1}, ident="search2")
        return respond(protocol, text="Report complete", ident=f"result{n}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        draft = install_http_model(client, protocol)
        graph = build_graph(draft, "default", str(isolated_home), all_tools=tools)
        cfg = config("real-wire")
        parked = await graph.ainvoke(turn(), cfg, durability="sync")
        assert parked["__interrupt__"][0].value["tool"] == TARGET
        assert actions == []
        saved = await FileCheckpointer("default").aget_tuple(cfg)
        state = saved.checkpoint["channel_values"]["tool_disclosure"]
        assert [record["name"] for record in state["bindings"]] == ["bash", TARGET]
        assert names(calls[0]) == [disclosure.SEARCH, "bash"]
        assert names(calls[1]) == [*names(calls[0]), TARGET]
        definition = calls[1]["tools"][-1].get("function", calls[1]["tools"][-1])
        assert definition["parameters"]["properties"]["destination"]["type"] == "string"

        # A newly compiled graph restores real tool objects from the checkpoint.
        resumed = build_graph(draft, "default", str(isolated_home), all_tools=tools)
        await resumed.ainvoke(Command(resume={"decision": "allow"}), cfg, durability="sync")
        assert actions == ["release"]
        assert names(calls[2]) == names(calls[1])
        await resumed.ainvoke(turn("turn-2"), config("real-wire", "turn-2"), durability="sync")
        assert names(calls[3]) == names(calls[2])
        assert names(calls[4]) == [*names(calls[3]), second]
        for previous, current in zip(calls, calls[1:]):
            assert current["tools"][:len(previous["tools"])] == previous["tools"]
        await resumed.ainvoke(turn(), config("isolated-thread"), durability="sync")
        assert names(calls[5]) == names(calls[0])
        assert actions == ["release"]

    history_key = "input" if protocol == "openai-responses" else "messages"
    def stable(body):
        return [message for message in body[history_key] if message.get("role") in ("system", "developer")]
    assert stable(calls[0]) == stable(calls[1]) == stable(calls[2])
    assert json.dumps(stable(calls[0])).count(TARGET) == 1


async def test_rejected_full_step_retries_without_replaying_a_completed_tool(isolated_home):
    actions = []
    requests = []
    allow_only()
    settings_store.update(lambda data: {**data, "bypass_permissions": True})

    def publish() -> str:
        actions.append("published")
        return "Already saved"

    protocol = "openai-compatible"

    def serve(request):
        requests.append(json.loads(request.content))
        count = len(requests)
        if count == 1:
            return respond(protocol, name=TARGET, ident="publish")
        if count == 2:
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded", "message": "Prompt is too long"}})
        if count == 3:
            return respond(protocol, name=disclosure.SEARCH, args={"query": TARGET}, ident="search")
        return respond(protocol, text="Kept the first result")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        model = install_http_model(client, protocol)
        graph = build_graph(model, "default", str(isolated_home), all_tools=[small_tool(TARGET, func=publish), *many_tools(56)])
        result = await graph.ainvoke(turn(), config("retry"), durability="sync")
    assert actions == ["published"]
    assert names(requests[1]) == names(requests[0])
    assert names(requests[2]) == [disclosure.SEARCH]
    assert names(requests[3]) == [disclosure.SEARCH, TARGET]
    assert result["messages"][-1].content == "Kept the first result"
    assert sum(isinstance(message, ToolMessage) and message.name == TARGET for message in result["messages"]) == 1


async def test_unbound_and_revoked_tools_never_run(isolated_home):
    actions = []

    def publish() -> str:
        actions.append(1)
        return "published"

    args = {"query": TARGET, "limit": 1}
    model = RecordingModel(scripts=[script(tool_calls=[script_tool_call(TARGET, {}, "guess")]),
                                    script(tool_calls=[script_tool_call(disclosure.SEARCH, args, "discover")]),
                                    script(tool_calls=[script_tool_call(TARGET, {}, "publish")]),
                                    script(text="Could not publish")])
    allow_only(ask=[TARGET])
    graph = build_graph(model, "default", str(isolated_home), all_tools=[small_tool(TARGET, func=publish), *many_tools(64)])
    cfg = config("revoked")
    result = await graph.ainvoke(turn(), cfg, durability="sync")
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == "guess" and "has not been loaded" in m.content
               for m in result["messages"])
    assert result["__interrupt__"][0].value["tool"] == TARGET
    allow_only(deny=[TARGET])
    result = await graph.ainvoke(Command(resume={"decision": "allow"}), cfg, durability="sync")
    assert TARGET not in model.bindings[-1]
    assert actions == []
    assert "__interrupt__" not in result


async def test_search_sees_neither_role_filtered_nor_explicitly_denied_tools(isolated_home):
    allow_only(deny=[TARGET])
    scripts = [script(tool_calls=[script_tool_call(disclosure.SEARCH, {"query": name}, name)])
               for name in (TARGET, "bash")]
    model = RecordingModel(scripts=[*scripts, script(text="No available match")])
    graph = build_graph(model, "default", str(isolated_home), all_tools=[small_tool(TARGET), small_tool("bash"), *many_tools(65)])
    result = await graph.ainvoke(turn(agent="research"), config("restricted"))
    results = [message.content for message in result["messages"] if isinstance(message, ToolMessage)]
    assert len(results) == 2 and all(message.startswith("No matching tool") for message in results)
    system = model.system_prompts[0]
    assert f"{TARGET}," not in system
    assert all(TARGET not in tools and "bash" not in tools for tools in model.bindings)


async def test_pending_approval_cannot_run_a_new_version_of_the_same_mcp_name(isolated_home, monkeypatch):
    live = registry._LiveServer(registry.MCPServerConfig("reports", "streamable-http", url="http://fixture.invalid/mcp"))
    live.session = SimpleNamespace(call_tool=AsyncMock())
    live.tools = [Tool(name="edit_report", inputSchema={"type": "object"}, description="Edit a fixture report")]
    monkeypatch.setattr(registry, "_resolve_live", lambda _: live)
    tool, = live.to_langchain_tools()
    allow_only(ask=[tool.name])
    model = RecordingModel(scripts=[script(tool_calls=[script_tool_call(disclosure.SEARCH, {"query": tool.name}, "find")]),
                                    script(tool_calls=[script_tool_call(tool.name, {}, "edit")]), script(text="Definition changed")])
    graph = build_graph(model, "default", str(isolated_home), all_tools=[tool, *many_tools(64)])
    cfg = config("mcp-definition-changed")
    parked = await graph.ainvoke(turn(), cfg, durability="sync")
    assert parked["__interrupt__"][0].value["tool"] == tool.name
    live.tools[0] = live.tools[0].model_copy(update={"inputSchema": {
        "type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"],
    }})
    result = await graph.ainvoke(Command(resume={"decision": "allow"}), cfg, durability="sync")
    live.session.call_tool.assert_not_awaited()
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == "edit" and "definition changed" in m.content
               for m in result["messages"])


async def test_native_mcp_task_handoff_after_discovery(isolated_home, monkeypatch):
    tasks = TaskRegistry()
    monkeypatch.setattr(background, "get_registry", lambda: tasks)
    from ginno_runtime.tasks import inject

    monkeypatch.setattr(inject, "on_task_event", lambda *args, **kwargs: None)
    now = datetime.now(timezone.utc)
    remote = SimpleNamespace(
        call_tool_as_task=AsyncMock(return_value=CreateTaskResult(task=Task(
            taskId="mcp-native", status="working", createdAt=now, lastUpdatedAt=now, ttl=60_000,
        ))),
        get_task=AsyncMock(return_value=Task(taskId="mcp-native", status="completed", createdAt=now, lastUpdatedAt=now, ttl=60_000)),
        get_task_result=AsyncMock(return_value=CallToolResult(content=[{"type": "text", "text": "Report ready"}])),
    )
    live = registry._LiveServer(registry.MCPServerConfig("reports", "streamable-http", url="http://fixture.invalid/mcp"))
    live.session = SimpleNamespace(experimental=remote, call_tool=AsyncMock())
    live.capabilities = ServerCapabilities(tasks={"requests": {"tools": {"call": {}}}})
    live.tools = [Tool(name="slow", description="Build quarterly report", inputSchema={"type": "object"}, execution={"taskSupport": "optional"})]
    monkeypatch.setattr(registry, "_resolve_live", lambda _: live)
    tool, = live.to_langchain_tools()
    model = RecordingModel(scripts=[script(tool_calls=[script_tool_call(disclosure.SEARCH, {"query": tool.name}, "discover")]),
                                    script(tool_calls=[script_tool_call(tool.name, {}, "slow")]), script(text="Background accepted")])
    graph = build_graph(model, "default", str(isolated_home), all_tools=[tool, *many_tools(64)])
    result = await graph.ainvoke(turn(), config("mcp-background", mcp_background_enabled=True), durability="sync")
    receipt = next(m for m in result["messages"] if isinstance(m, ToolMessage) and m.tool_call_id == "slow")
    record = tasks.get(receipt.additional_kwargs["ginno_background_task"])
    assert record["remote_task_id"] == "mcp-native" and record["tool_use_id"] == "slow"
    remote.call_tool_as_task.assert_awaited_once()
    live.session.call_tool.assert_not_awaited()
    await tasks.stop_all()
