"""MCP handoff keeps one RPC and resumes native tasks by persisted identity."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from mcp.types import CallToolResult, CreateTaskResult, ServerCapabilities, Task, Tool

from ginno_runtime.mcp import background, registry
from ginno_runtime.tasks import inject, store
from ginno_runtime.tasks.registry import TaskRegistry


@pytest.fixture
def tasks(monkeypatch, isolated_home):
    reg = TaskRegistry()
    notices = []
    monkeypatch.setattr(background, "get_registry", lambda: reg)
    monkeypatch.setattr(inject, "on_task_event", lambda record, status, **kw: notices.append((record.copy(), status)))
    return reg, notices


def _live(experimental=None):
    cfg = registry.MCPServerConfig("test", "streamable-http", url="http://local.invalid/mcp")
    live = registry._LiveServer(cfg)
    live.session = SimpleNamespace(
        call_tool=AsyncMock(), send_notification=AsyncMock(), experimental=experimental, _request_id=7,
    )
    live.tools = [Tool(name="slow", inputSchema={"type": "object"}, execution={"taskSupport": "optional"})]
    if experimental is not None:
        live.capabilities = ServerCapabilities(tasks={"requests": {"tools": {"call": {}}}, "cancel": {}})
    return live


def _result(text):
    return CallToolResult(content=[{"type": "text", "text": text}])


def _task(status):
    now = datetime.now(timezone.utc)
    return Task(taskId="remote-7", status=status, createdAt=now, lastUpdatedAt=now, ttl=60_000)


@pytest.mark.asyncio
async def test_slow_call_returns_original_tool_message_before_the_same_rpc_finishes(tasks, monkeypatch):
    reg, notices = tasks
    monkeypatch.setattr(background, "AUTO_BACKGROUND_SECONDS", 0.01)
    finish = asyncio.Event()
    live = _live()

    async def call(_name, _payload, *, progress_callback):
        await finish.wait()
        return _result("verified result")

    live.session.call_tool.side_effect = call
    tool = live.to_langchain_tools()[0]
    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode([tool], awrap_tool_call=background.wrap_tool_call))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    result = await graph.compile().ainvoke(
        {"messages": [AIMessage(content="", tool_calls=[{"name": tool.name, "args": {}, "id": "orig"}])]},
        {"configurable": {"mcp_background_enabled": True, "thread_id": "sid", "turn_id": "original-turn"}},
    )
    reply = result["messages"][-1]
    assert isinstance(reply, ToolMessage) and reply.tool_call_id == "orig"
    task_id = reply.additional_kwargs["ginno_background_task"]
    assert reg.get(task_id)["status"] == "running"
    assert live.session.call_tool.await_count == 1 and notices == []
    worker = reg._external[task_id]
    finish.set()
    await worker
    record, status = notices[0]
    assert len(notices) == 1 and status == "finished"
    assert record["origin_turn"] == "original-turn" and record["tool_use_id"] == "orig"
    assert record["result_summary"] == "verified result"
    assert live.session.call_tool.await_count == 1


@pytest.mark.asyncio
async def test_native_task_resumes_without_repeating_tools_call_and_cancel_can_lose(tasks, monkeypatch):
    reg, notices = tasks
    client = SimpleNamespace(
        call_tool_as_task=AsyncMock(return_value=CreateTaskResult(task=_task("working"))),
        get_task=AsyncMock(side_effect=[ConnectionError(), _task("working"), _task("completed")]),
        cancel_task=AsyncMock(side_effect=ConnectionError()),
        get_task_result=AsyncMock(return_value=_result("server finished while cancellation was pending")),
    )
    live = _live(client)
    origin = background.Origin("sid", "turn", "orig", "mcp__test__slow")
    monkeypatch.setattr(registry, "_resolve_live", lambda _: live)
    receipt = await background.run(live, live.session, live.tools[0], {}, origin)
    task_id = receipt.additional_kwargs["ginno_background_task"]
    await reg.stop_all()
    assert store.read_index()[task_id]["remote_task_id"] == "remote-7"
    resumed = TaskRegistry()
    resumed.start()
    worker = resumed._external[task_id]
    resumed.stop(task_id)
    await asyncio.wait_for(worker, 7)
    await resumed.stop_all()
    client.call_tool_as_task.assert_awaited_once()
    client.cancel_task.assert_awaited_once_with("remote-7")
    client.get_task_result.assert_awaited_once_with("remote-7", CallToolResult)
    assert notices[-1][0]["result_summary"] == "server finished while cancellation was pending"
    assert notices[-1][1] == "finished"


@pytest.mark.asyncio
async def test_plain_call_stop_sends_only_its_request_cancel_and_reports_unknown(tasks, monkeypatch):
    reg, notices = tasks
    monkeypatch.setattr(background, "AUTO_BACKGROUND_SECONDS", 0.01)
    live = _live()

    async def call(*_args, **_kwargs):
        await asyncio.Event().wait()

    live.session.call_tool.side_effect = call
    subject = background.Origin("sid", "turn", "call", "mcp__test__slow")
    reply = await background.run(live, live.session, live.tools[0], {}, subject)
    task_id = reply.additional_kwargs["ginno_background_task"]
    worker = reg._external[task_id]
    reg.stop(task_id)
    await worker
    live.session.send_notification.assert_awaited_once()
    assert live.session.send_notification.await_args.args[0].root.params.requestId == 7
    assert notices[0][1] == "stopped"
    assert "server may still complete" in notices[0][0]["result_summary"]


@pytest.mark.asyncio
async def test_failed_handoff_waits_for_existing_rpc_instead_of_retrying(tasks, monkeypatch):
    reg, notices = tasks
    monkeypatch.setattr(background, "AUTO_BACKGROUND_SECONDS", 0)
    handoff = asyncio.Event()
    live = _live()

    async def call(*_args, **_kwargs):
        await handoff.wait()
        return _result("foreground result")

    def disk_full(_record):
        handoff.set()
        raise OSError("could not persist task")

    live.session.call_tool.side_effect = call
    monkeypatch.setattr(reg, "register_external", disk_full)
    subject = background.Origin("sid", "turn", "orig", "mcp__test__slow")
    reply = await asyncio.wait_for(background.run(live, live.session, live.tools[0], {}, subject), 1)
    assert reply == "foreground result"
    assert live.session.call_tool.await_count == 1 and not notices


@pytest.mark.asyncio
async def test_mcp_wrapper_preserves_foreground_interrupt_and_resume():
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command, interrupt

    from ginno_runtime.graph import _tool_error_reply

    @tool
    def ask_user() -> str:
        """Wait for a human answer in the foreground."""
        return interrupt({"kind": "user_question", "id": "ask-call"})

    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode([ask_user], awrap_tool_call=background.wrap_tool_call,
                                    handle_tool_errors=_tool_error_reply))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    compiled = graph.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"mcp_background_enabled": True, "thread_id": "sid", "turn_id": "turn"}}
    parked = await compiled.ainvoke({"messages": [AIMessage(content="", tool_calls=[
        {"name": "ask_user", "args": {}, "id": "ask-call"},
    ])]}, config)
    assert len(parked["messages"]) == 1
    assert parked["__interrupt__"][0].value == {"kind": "user_question", "id": "ask-call"}
    resumed = await compiled.ainvoke(Command(resume="Answer"), config)
    reply = resumed["messages"][-1]
    assert isinstance(reply, ToolMessage) and reply.tool_call_id == "ask-call" and reply.content == "Answer"
