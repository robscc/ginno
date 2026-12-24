import pytest
from anyio import ClosedResourceError
from langchain_core.messages import AIMessage
from langgraph.graph import MessagesState, StateGraph
from langgraph.prebuilt.tool_node import ToolInvocationError

from ginno_runtime.graph import _tool_error_reply, _tools_node_factory
from ginno_runtime.tools.render_tools import attach_ref, render_widget, widget_event

pytestmark = pytest.mark.unit

LIST = {"title": "Status", "items": [{"label": "Ready"}]}
CHART = {"type": "bar", "x": "a", "y": "b", "data": [{"a": "A", "b": 1}]}


async def invoke(args, tool=render_widget):
    node = _tools_node_factory([tool])
    message = AIMessage(content="", tool_calls=[{"name": tool.name, "id": "tc", "args": args}])
    builder = StateGraph(MessagesState)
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


def _validation_exc(tool_name="render_widget", errors=None):
    return ToolInvocationError(tool_name, None, {}, filtered_errors=errors)


def test_invalid_arguments_lists_distinct_fields_and_dedups():
    """多个字段同时校验失败：按 field 去重列出，而不是只回第一条。"""
    exc = _validation_exc(
        errors=[
            {"loc": ("data",), "msg": "bad literal", "type": "literal_error"},
            {"loc": ("data",), "msg": "duplicate msg", "type": "literal_error"},
            {"loc": ("summary",), "msg": "too long", "type": "string_too_long"},
        ]
    )
    out = _tool_error_reply(exc)
    assert out == "[error] render_widget data: bad literal; summary: too long"
    assert "duplicate msg" not in out


def test_invalid_arguments_caps_listed_fields():
    """字段很多时截断到前 N 条，避免整串 pydantic 错误撑爆上下文。"""
    errors = [
        {"loc": (f"f{i}",), "msg": "bad", "type": "string_type"} for i in range(6)
    ]
    out = _tool_error_reply(_validation_exc("t", errors))
    assert out == "[error] t f0: bad; f1: bad; f2: bad"
    assert "f3" not in out


def test_missing_fields_dedup_and_fallback_shape():
    errors = [
        {"loc": ("data",), "msg": "Field required", "type": "missing"},
        {"loc": ("data",), "msg": "Field required", "type": "missing"},
        {"loc": ("summary",), "msg": "Field required", "type": "missing"},
    ]
    out = _tool_error_reply(_validation_exc("render_widget", errors))
    assert "missing required fields data, summary" in out


def test_tool_invocation_error_without_internal_attrs_does_not_crash():
    """langgraph 升级改了内部属性名：getattr 兜底，不再 AttributeError 炸 turn。"""
    bare = ToolInvocationError.__new__(ToolInvocationError)
    out = _tool_error_reply(bare)
    assert out.startswith("[error] ")
    assert "Invalid arguments" in out
