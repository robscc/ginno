"""Exercise an actual foreground process and continue the original tool graph."""

import asyncio
import json
from pathlib import Path

import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from ginno_runtime.api.tasks import (
    ShellHandoffAuthorize,
    authorize_shell_handoff,
    get_shell_handoff,
    transfer_shell_handoff,
)
from ginno_runtime.tasks import inject, store
from ginno_runtime.tasks.registry import TaskRegistry
from ginno_runtime.tools import shell_handoff
from ginno_runtime.tools.builtin import build_builtin_tools


async def _until(check):
    async with asyncio.timeout(5):
        while not (result := check()):
            await asyncio.sleep(0.02)
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
async def test_original_tool_graph_continues_with_same_process(tmp_path, isolated_home, monkeypatch, stop, registered):
    work = tmp_path / "workspace"
    work.mkdir()
    (work / "Makefile").write_text(
        "test:\n"
        "\t@echo started >> launches; echo begin; while [ ! -f finish ]; do sleep 0.05; done; echo end\n"
    )
    settings = isolated_home / "settings.json"
    settings.write_text(json.dumps({"background_tasks": {"shell_handoff_commands": (
        {str(work.resolve()): ["make test"]} if registered else {})}}))
    monkeypatch.setenv("SHELL", "/bin/sh")
    reg = TaskRegistry()
    monkeypatch.setattr(shell_handoff, "get_registry", lambda: reg)
    notices = []
    monkeypatch.setattr(inject, "on_task_event", lambda record, kind, **_: notices.append((record.copy(), kind)))
    bash = next(tool for tool in build_builtin_tools(workspace=str(work)) if tool.name == "bash")
    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode([bash], awrap_tool_call=shell_handoff.wrap_tool_call))
    next_model = []

    async def agent(state):
        next_model.append(state["messages"][-1])
        return {"messages": [AIMessage(content="Same graph continued")]}

    graph.add_node("agent", agent)
    graph.add_edge(START, "tools")
    graph.add_edge("tools", "agent")
    graph.add_edge("agent", END)
    compiled = graph.compile()
    messages = [AIMessage(content="", tool_calls=[{"name": "bash", "args": {"command": "make test"}, "id": "call"}])]
    config = {"configurable": {"thread_id": "session", "turn_id": "original-turn", "shell_handoff_enabled": True}}
    running = asyncio.create_task(compiled.ainvoke({"messages": messages}, config))
    try:
        await _until((work / "launches").exists)
        handle = shell_handoff.lookup("session", "call")
        assert handle and handle.pid
        foreground_pid = handle.pid
        state = await get_shell_handoff("session", "call")
        assert state["available"] is registered
        assert state["command"] == "make test"
        assert state["cwd"] == str(work.resolve())
        if not registered:
            # An unregistered command is supervised but cannot be handed off until
            # the user registers it; the registration must name the running command.
            with pytest.raises(HTTPException) as error:
                await transfer_shell_handoff("session", "call", "original-turn")
            assert error.value.status_code == 409
            for sid, turn, command in (("session", "original-turn", "make deploy"), ("session", "stale", "make test"),
                                       ("another-session", "original-turn", "make test")):
                with pytest.raises(HTTPException) as error:
                    await authorize_shell_handoff(sid, "call", ShellHandoffAuthorize(command=command), turn)
                assert error.value.status_code == 409
            assert json.loads(settings.read_text())["background_tasks"]["shell_handoff_commands"] == {}
            authorized = await authorize_shell_handoff("session", "call", ShellHandoffAuthorize(command="make test"),
                                                       "original-turn")
            assert authorized == {"ok": True, "command": "make test", "cwd": str(work.resolve())}
            assert json.loads(settings.read_text())["background_tasks"]["shell_handoff_commands"] == {
                str(work.resolve()): ["make test"]}
            assert (await get_shell_handoff("session", "call"))["available"] is True
        with pytest.raises(HTTPException) as error:
            await transfer_shell_handoff("session", "call", "stale-turn")
        assert error.value.status_code == 409
        with pytest.raises(HTTPException):
            await transfer_shell_handoff("another-session", "call", "original-turn")
        receipt = await transfer_shell_handoff("session", "call", "original-turn")
        task_id = receipt["task_id"]
        assert await transfer_shell_handoff("session", "call", "original-turn") == receipt
        state = await asyncio.wait_for(running, 5)
        assert state["messages"][-1].content == "Same graph continued"
        assert next_model[0].tool_call_id == "call"
        assert next_model[0].additional_kwargs == {"ginno_background_task": task_id}
        assert reg.get(task_id)["status"] == "running"
        assert reg.get(task_id)["pid"] == foreground_pid
        assert reg.get(task_id)["origin_turn"] == "original-turn"
        replay = await compiled.ainvoke({"messages": messages}, config)
        assert replay["messages"][-2].additional_kwargs["ginno_background_task"] == task_id
        assert not notices
        if stop:
            reg.stop(task_id)
        else:
            (work / "finish").touch()
        await _until(lambda: notices)
        assert len(notices) == 1
        assert notices[0][1] == ("stopped" if stop else "finished")
        assert "begin" in store.read_log_tail(task_id, 10)
        if not stop:
            assert "end" in store.read_log_tail(task_id, 10)
        assert (work / "launches").read_text().splitlines() == ["started"]
    finally:
        (work / "finish").touch()
        await reg.stop_all()
        await asyncio.gather(running, return_exceptions=True)


def test_compound_commands_and_nonmatching_workspaces_are_ineligible(tmp_path, monkeypatch):
    settings = {"shell_handoff_commands": {str(tmp_path.resolve()): ["make test", "make test && make publish", "make release"]}}
    monkeypatch.setattr(store, "config", lambda: settings)
    assert shell_handoff.allowed(str(tmp_path), "make test")
    assert not shell_handoff.allowed(str(tmp_path), "make test && make publish")
    assert not shell_handoff.allowed(str(tmp_path), "make release")
    assert not shell_handoff.allowed(str(Path(tmp_path) / "elsewhere"), "make test")


def test_skill_frontmatter_can_block_handoff(tmp_path, monkeypatch):
    from ginno_runtime.skills.loader import _parse_skill_file

    path = tmp_path / "SKILL.md"
    path.write_text("---\nname: build\nbackground: false\n---\nRun tests.\n")
    skill = _parse_skill_file(path, include_body=False)
    assert skill is not None and skill.background is False
    monkeypatch.setattr("ginno_runtime.skills.loader.SkillLoader.get", lambda _loader, name: skill if name == "build" else None)
    assert not shell_handoff._skill_allows({"active_skills": ["build"]})
    assert not shell_handoff._skill_allows({"sticky_skills": ["build"]})


@pytest.mark.asyncio
async def test_shell_wrapper_preserves_foreground_interrupt_and_resume():
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command, interrupt

    from ginno_runtime.graph import _tool_error_reply

    @tool
    def ask_user() -> str:
        """Wait for a human answer in the foreground."""
        return interrupt({"kind": "user_question", "id": "ask-call"})

    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode([ask_user], awrap_tool_call=shell_handoff.wrap_tool_call,
                                    handle_tool_errors=_tool_error_reply))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    compiled = graph.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"shell_handoff_enabled": True, "thread_id": "sid", "turn_id": "turn"}}
    parked = await compiled.ainvoke({"messages": [AIMessage(content="", tool_calls=[
        {"name": "ask_user", "args": {}, "id": "ask-call"},
    ])]}, config)
    assert len(parked["messages"]) == 1
    assert parked["__interrupt__"][0].value == {"kind": "user_question", "id": "ask-call"}
    resumed = await compiled.ainvoke(Command(resume="Answer"), config)
    reply = resumed["messages"][-1]
    assert isinstance(reply, ToolMessage) and reply.tool_call_id == "ask-call" and reply.content == "Answer"


@pytest.mark.asyncio
async def test_unstructured_command_is_neither_supervised_nor_offered(tmp_path, isolated_home, monkeypatch):
    (isolated_home / "settings.json").write_text("{}")
    monkeypatch.setenv("SHELL", "/bin/sh")
    reg = TaskRegistry()
    monkeypatch.setattr(shell_handoff, "get_registry", lambda: reg)
    bash = next(tool for tool in build_builtin_tools(workspace=str(tmp_path)) if tool.name == "bash")
    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode([bash], awrap_tool_call=shell_handoff.wrap_tool_call))
    graph.add_edge(START, "tools")
    compiled = graph.compile()
    messages = [AIMessage(content="", tool_calls=[{"name": "bash", "args": {"command": "echo hi | cat"}, "id": "call"}])]
    config = {"configurable": {"thread_id": "session", "turn_id": "turn", "shell_handoff_enabled": True}}
    state = await asyncio.wait_for(compiled.ainvoke({"messages": messages}, config), 10)
    assert "[exit 0]" in state["messages"][-1].content
    offered = await get_shell_handoff("session", "call")
    assert offered["cwd"] is None and offered["available"] is False
    with pytest.raises(HTTPException) as error:
        await authorize_shell_handoff("session", "call", ShellHandoffAuthorize(command="echo hi | cat"), "turn")
    assert error.value.status_code == 409
    await reg.stop_all()
