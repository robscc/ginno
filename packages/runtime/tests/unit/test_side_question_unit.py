"""运行中侧问的纯单测（docs/design/side-question-design.md §2/§3/§8）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from ginno_runtime import usage, usage_store
from ginno_runtime.api.stream import side_question

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# §2 fork point
# --------------------------------------------------------------------------- #
def _session_with(messages):
    async def aget_tuple(_config):
        return SimpleNamespace(checkpoint={"channel_values": {"messages": list(messages)}})

    return {"graph": SimpleNamespace(checkpointer=SimpleNamespace(aget_tuple=aget_tuple))}


async def test_fork_cuts_at_the_running_turn_entry_message():
    history = [HumanMessage(content="earlier", id="u0"), AIMessage(content="a0", id="m0")]
    in_flight = [
        HumanMessage(content="main job", id="turn-1"),
        AIMessage(content="", id="m1", tool_calls=[{"name": "bash", "args": {}, "id": "c1"}]),
        ToolMessage(content="partial output", tool_call_id="c1", id="t1"),
        HumanMessage(content="a steer inside the main turn", id="steer-1"),
    ]
    msgs = await side_question.fork_messages(_session_with([*history, *in_flight]), "s", "turn-1")
    assert [m.id for m in msgs] == ["u0", "m0"]


async def test_fork_without_a_matching_entry_takes_the_committed_history_and_strips_system():
    msgs = await side_question.fork_messages(
        _session_with([SystemMessage(content="sys"), HumanMessage(content="q", id="u1")]), "s", "turn-x"
    )
    assert [m.id for m in msgs] == ["u1"]


async def test_fork_is_a_copy_and_tolerates_a_missing_checkpointer():
    source = [HumanMessage(content="q", id="u1")]
    msgs = await side_question.fork_messages(_session_with(source), "s", "turn-x")
    msgs.append(HumanMessage(content="side"))
    assert len(source) == 1  # the caller's list is untouched
    assert await side_question.fork_messages({"graph": None}, "s", "t") == []


# --------------------------------------------------------------------------- #
# §3 read-only tool set
# --------------------------------------------------------------------------- #
def test_read_tool_allowlist_excludes_every_write_exec_or_external_tool(isolated_home):
    tools = side_question.build_read_tools({"workspace": str(isolated_home)})
    names = {tool.name for tool in tools}
    assert names == {"read_file", "glob_files", "grep_files"}
    for banned in ("bash", "write_file", "edit_file"):
        assert banned not in names
    # the constant itself must never grow a write/exec tool
    assert not set(side_question.BTW_READ_TOOLS) & {"bash", "write_file", "edit_file"}


# --------------------------------------------------------------------------- #
# §8 usage attribution
# --------------------------------------------------------------------------- #
def test_btw_usage_is_not_context_and_is_tagged(isolated_home):
    assert "btw" in usage.NON_CONTEXT_SOURCES
    side_question._record_usage({"project_slug": "default"}, "s-u", "btw-1", {
        "input_tokens": 900, "output_tokens": 10, "cache_read_tokens": 0,
        "cache_creation_tokens": 0, "reasoning_tokens": 0,
    })
    rows = usage_store.query_requests(session_id="s-u")["rows"]
    assert [(r["source"], r["turn_id"], r["input_tokens"]) for r in rows] == [("btw", "btw-1", 900)]
    # the side question's prompt must not become the session's context reading
    assert usage.last_chat_input_tokens("s-u") is None
