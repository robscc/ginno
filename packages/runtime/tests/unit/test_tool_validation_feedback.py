import pytest
from anyio import ClosedResourceError
from langchain_core.messages import AIMessage
from langgraph.graph import StateGraph

from ginno_runtime.graph import _tool_error_reply, _tools_node_factory
from ginno_runtime.state import AgentState
from ginno_runtime.tools.render_tools import attach_ref, render_widget, widget_event

pytestmark = pytest.mark.unit

LIST = {"title": "Status", "items": [{"label": "Ready"}]}
CHART = {"type": "bar", "x": "a", "y": "b", "data": [{"a": "A", "b": 1}]}


async def invoke(args, tool=render_widget):
    node = _tools_node_factory([tool])
    message = AIMessage(content="", tool_calls=[{"name": tool.name, "id": "tc", "args": args}])
    # Match the tool node's production messages reducer, including checkpoint tracking.
    builder = StateGraph(AgentState)
    builder.add_node("tools", node)
    builder.set_entry_point("tools")
    out = await builder.compile().ainvoke({"messages": [message]})
    assert message.tool_calls[0]["args"] == args
    return out["messages"][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("data,kind", [(LIST, "stat_list"), (CHART, "chart")])
async def test_missing_widget_kind_matches_replay(isolated_home, data, kind):
    args = {"data": data}
    result = await invoke(args)
    assert result.status == "success"
    assert result.content == f"[rendered widget: {kind}]"
    assert widget_event(args)["kind"] == kind
    assert (await invoke({**args, "summary": "ok"})).content == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [{}, {**LIST, **CHART}, {"items": [1]},
                                  {**CHART, "data": [{"a": "A", "b": True}]}])
async def test_unrecognized_kind_still_requires_correction(isolated_home, data):
    result = await invoke({"data": data, "summary": "private-value"})
    assert result.status == "error"
    assert "render_widget" in result.content and "kind" in result.content
    assert "private-value" not in result.content


@pytest.mark.asyncio
async def test_explicit_kind_and_other_tools(isolated_home):
    assert (await invoke({"kind": "chart", "data": LIST})).content == "[rendered widget: chart]"
    result = await invoke({"name": "private-value"}, attach_ref)
    assert result.status == "error"
    assert "attach_ref" in result.content and "kind" in result.content
    assert "private-value" not in result.content


def test_transport_error_is_not_a_missing_parameter():
    assert "ClosedResourceError" in _tool_error_reply(ClosedResourceError())
    assert _tool_error_reply(RuntimeError("offline")).endswith("offline")


def test_invocation_error_lists_multiple_invalid_fields():
    from langgraph.prebuilt.tool_node import ToolInvocationError
    from pydantic import BaseModel, ValidationError

    class Args(BaseModel):
        count: int
        label: str

    try:
        Args(count="x", label=1)
    except ValidationError as ve:
        exc = ToolInvocationError(
            "render_widget", ve, {"count": "private-value"}, filtered_errors=ve.errors()
        )

    reply = _tool_error_reply(exc)
    assert reply.startswith("[error] render_widget:")
    assert "count:" in reply and "label:" in reply
    assert "private-value" not in reply
