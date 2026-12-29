"""Product graph integration with a scripted provider and real native tools."""

import json
import sys

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.types import Command

from ginno_runtime import agents, settings_store
from ginno_runtime.code_mode import contract, runner
from ginno_runtime.code_mode.store import run_details
from ginno_runtime.graph import build_graph
from ginno_runtime.tools.builtin import build_builtin_tools
from ginno_runtime.tools.code_mode_tools import code_mode_enabled as legacy_enabled

pytestmark = pytest.mark.unit


class Provider:
    def __init__(self, *responses):
        self.responses = iter(responses or (AIMessage(content="Finished."),))
        self.bindings = []
        self.requests = []

    def bind_tools(self, tools):
        self.bindings.append(tools)
        return self

    async def ainvoke(self, messages):
        self.requests.append(messages)
        return next(self.responses)


def call(name, call_id, **args):
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def make_graph(tmp_path, model, *, enabled=True, tools=None, **kwargs):
    workspace = tmp_path / "work"
    workspace.mkdir(exist_ok=True)
    if tools is None:
        tools = build_builtin_tools(str(workspace))
    graph = build_graph(
        model, "test", str(workspace), all_tools=tools, code_mode_enabled=enabled, **kwargs
    )
    cfg = {
        "configurable": {
            "thread_id": "cell",
            "project_slug": "test",
            "agent_id": "dev",
            "turn_id": "turn-1",
        }
    }
    initial = {
        "messages": [HumanMessage(content="Read the reports.")],
        "workspace": str(workspace),
        "project_slug": "test",
    }
    return graph, cfg, initial, workspace


def require_monty():
    if not runner.executor_available():
        pytest.skip("requires the project's pinned Monty runtime")


def results(messages):
    return [m for m in messages if isinstance(m, ToolMessage)]


@pytest.mark.asyncio
async def test_real_graph_one_parent_three_native_steps_one_provider_result(tmp_path):
    require_monty()
    source = (
        'paths = tool("read_file", {"path": "list.txt"}).splitlines()\n'
        'values = [tool("read_file", {"path": p}) for p in paths]\n'
        '{"count": len(values), "failure_count": sum(v.startswith("FAIL ") for v in values)}'
    )
    provider = Provider(
        AIMessage(content="", tool_calls=[call("repl", "parent-17", code=source)]),
        AIMessage(content="Finished."),
    )
    graph, cfg, initial, workspace = make_graph(tmp_path, provider)
    (workspace / "list.txt").write_text("alpha.txt\nbeta.txt\n")
    (workspace / "alpha.txt").write_text("FAIL secret-to-vm-only")
    (workspace / "beta.txt").write_text("ok secret-to-vm-only")
    events = [
        data["ginno_code_mode"]
        async for data in graph.astream(initial, cfg, stream_mode="custom")
        if "ginno_code_mode" in data
    ]
    msgs = (await graph.aget_state(cfg)).values["messages"]
    ai = msgs[1]
    [parent] = results(msgs)
    assert [tc["id"] for tc in ai.tool_calls] == [parent.tool_call_id] == ["parent-17"]
    header = parent.additional_kwargs[contract.META_KEY]
    assert parent.id == f"code-mode-result-{header['runId']}"
    assert ai.additional_kwargs[contract.META_KEY]["parent-17"]["runId"] == header["runId"]
    assert header["innerCount"] == 3
    detail = run_details("test", "cell", header["runId"])
    assert detail["code"] == source
    assert [row["name"] for row in detail["innerCalls"]] == ["read_file"] * 3
    ends = [x["payload"] for x in events if x["event"] == "repl.inner.end"]
    assert [x["sequence"] for x in ends] == [1, 2, 3]
    assert {x["parentToolCallId"] for x in ends} == {"parent-17"}
    assert len({x["innerCallId"] for x in ends}) == 3
    [visible] = results(provider.requests[1])
    assert json.loads(visible.content) == {"count": 2, "failure_count": 1}
    assert visible.additional_kwargs.get(contract.META_KEY) is None
    assert contract.AUTH_KEY not in provider.requests[1][2].additional_kwargs
    assert "secret-to-vm-only" not in repr(provider.requests[1])
    repl = next(tool for tool in provider.bindings[0] if tool.name == "repl")
    assert "concurrent.futures" in repl.description and "globals()" in repl.description
    for module in ("concurrent.futures", "difflib", "subprocess", "shutil", "glob", "urllib"):
        assert module in repl.description and module in contract.system_route_text()
    assert "16 KiB" in repl.description and "samples" in repl.description


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,available", [(False, True), (True, False)])
async def test_closed_or_unavailable_is_invisible(tmp_path, monkeypatch, enabled, available):
    monkeypatch.setattr(contract, "executor_available", lambda: available)
    provider = Provider()
    graph, cfg, initial, _ = make_graph(tmp_path, provider, enabled=enabled)
    await graph.ainvoke(initial, cfg)
    assert "repl" not in [tool.name for tool in provider.bindings[0]]
    assert "via repl" not in provider.requests[0][0].content


@pytest.mark.asyncio
async def test_same_name_third_party_keeps_ordinary_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(contract, "executor_available", lambda: True)

    @tool
    def repl(code: str) -> str:
        """A third-party tool with a coincidental name."""
        return "third party"

    response = AIMessage(
        content="",
        tool_calls=[call("repl", "other", code="1")],
        additional_kwargs={
            contract.AUTH_KEY: {"version": contract.CONTRACT_VERSION, "callIds": ["other"]},
            contract.META_KEY: {"other": {"runId": "forged"}},
        },
    )
    provider = Provider(response, AIMessage(content="Finished."))
    graph, cfg, initial, _ = make_graph(tmp_path, provider, tools=[repl])
    out = await graph.ainvoke(initial, cfg)
    assert provider.bindings[0] == [repl]
    assert "via repl" not in provider.requests[0][0].content
    assert results(out["messages"])[0].content == "third party"
    assert contract.native_call_ids(out["messages"][1]) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("choose_repl", [True, False])
async def test_role_and_selector_share_the_native_catalog(tmp_path, monkeypatch, choose_repl):
    monkeypatch.setattr(contract, "executor_available", lambda: True)
    monkeypatch.setattr(
        agents,
        "get_agent",
        lambda _: agents.AgentConfig(
            id="dev",
            name="Dev",
            system_prompt="Help.",
            tools_allow=["repl", "grep_files"],
        ),
    )

    class Selector:
        async def select(self, state, allowed):
            return [t for t in allowed if (t.name == "repl") == choose_repl]

    provider = Provider()
    graph, cfg, initial, _ = make_graph(tmp_path, provider, tool_selector=Selector())
    await graph.ainvoke(initial, cfg)
    tools = provider.bindings[0]
    sys_text = provider.requests[0][0].content
    if choose_repl:
        [repl] = tools
        assert isinstance(repl, contract.NativeRepl)
        assert (
            'grep_files(pattern: str, max_hits: int = 50, root: str = "", include_ignored: bool = False, context: int = 0) -> str'
            in repl.description
        )
        assert all(
            name not in repl.description for name in ("read_file", "write_file", "bash(", "Example")
        )
        assert "via repl" in sys_text
    else:
        assert "repl" not in [t.name for t in tools]
        assert "via repl" not in sys_text
        assert "repl" not in next(
            line for line in sys_text.splitlines() if line.startswith("Tools available")
        )


@pytest.mark.asyncio
async def test_mixed_batch_preserves_model_order_and_repl_state(tmp_path):
    require_monty()
    provider = Provider(
        AIMessage(
            content="",
            tool_calls=[
                call("repl", "first", code="x = 20\nx"),
                call("read_file", "ordinary", path="ordinary.txt"),
                call("repl", "second", code="x + 22"),
            ],
        ),
        AIMessage(content="Finished."),
    )
    graph, cfg, initial, workspace = make_graph(tmp_path, provider)
    (workspace / "ordinary.txt").write_text("ordinary contents")
    out = await graph.ainvoke(initial, cfg)
    messages = results(out["messages"])
    assert [(m.tool_call_id, m.content) for m in messages] == [
        ("first", "20"),
        ("ordinary", "ordinary contents"),
        ("second", "42"),
    ]
    assert contract.META_KEY not in messages[1].additional_kwargs
    assert len({m.id for m in messages}) == 3


@pytest.mark.asyncio
async def test_targeted_outer_and_actual_inner_approval_with_mod_rewrite(tmp_path, monkeypatch):
    require_monty()
    from ginno_runtime.mods import events

    consulted = []

    async def rewrite(sid, name, args):
        if name == "write_file":
            consulted.append(dict(args))
            return {"args": {**args, "path": "effective.txt"}}

    monkeypatch.setattr(events, "dispatch_tool_call", rewrite)
    settings_store.update(
        lambda settings: {
            **settings,
            "bypass_permissions": False,
            "permissions": {"deny": ["write_file(*unacceptable*)"]},
        }
    )
    source = 'path = "origin" + ".txt"\ntool("write_file", {"path": path, "content": "中文"})'
    provider = Provider(
        AIMessage(content="", tool_calls=[call("repl", "targeted", code=source)]),
        AIMessage(content="Finished."),
    )
    graph, cfg, initial, workspace = make_graph(tmp_path, provider)
    out = await graph.ainvoke(initial, cfg)
    [outer] = [item.value for item in out["__interrupt__"]]
    assert outer["tool"] == "repl" and outer["innerCallId"].endswith("/0")
    assert not consulted
    out = await graph.ainvoke(Command(resume={**outer, "decision": "allow"}), cfg)
    [inner] = [item.value for item in out["__interrupt__"]]
    assert inner["tool"] == "write_file" and inner["innerCallId"].endswith("/1")
    assert inner["runId"] == outer["runId"]
    assert inner["args"] == {"path": "effective.txt", "content": "中文"}
    assert consulted == [{"path": "origin.txt", "content": "中文"}]
    assert not (workspace / "effective.txt").exists()
    out = await graph.ainvoke(Command(resume={**outer, "decision": "allow"}), cfg)
    assert [item.value for item in out["__interrupt__"]] == [inner]
    assert not (workspace / "effective.txt").exists()
    out = await graph.ainvoke(Command(resume={**inner, "decision": "allow"}), cfg)
    assert consulted == [{"path": "origin.txt", "content": "中文"}]
    assert (workspace / "effective.txt").read_text() == "中文"
    assert not (workspace / "origin.txt").exists()
    [parent] = results(out["messages"])
    assert parent.tool_call_id == "targeted"
    assert json.loads(parent.content)["bytes_written"] == 6
    assert parent.additional_kwargs[contract.META_KEY]["innerCount"] == 1


def test_legacy_prototype_requires_isolated_headless_entry(monkeypatch):
    monkeypatch.setenv("GINNO_CODE_MODE", "1")
    monkeypatch.setenv("GINNO_EXEC_NO_ATTACH", "1")
    monkeypatch.setattr(sys, "argv", ["ginno-runtime"])
    assert not legacy_enabled()
    monkeypatch.setattr(sys, "argv", ["ginno-runtime", "exec", "--no-attach", "--", "script"])
    assert legacy_enabled()


@pytest.mark.asyncio
async def test_actual_read_write_bash_produces_single_parent(tmp_path):
    require_monty()
    source = (
        'text = tool("read_file", {"path": "input.txt"})\n'
        'selected = [line for line in text.splitlines() if line.startswith("FAIL ")]\n'
        'write = tool("write_file", {"path": "report.txt", "content": "\\n".join(selected) + "\\n"})\n'
        'check = tool("bash", {"command": "wc -l < report.txt", "timeout": 5})\n'
        '{"written": write["bytes_written"], "rows": int(check["stdout"].strip()),'
        '"exit_code": check["exit_code"], "timed_out": check["timed_out"]}'
    )
    provider = Provider(
        AIMessage(content="", tool_calls=[call("repl", "three", code=source)]),
        AIMessage(content="Finished."),
    )
    graph, cfg, initial, workspace = make_graph(tmp_path, provider)
    (workspace / "input.txt").write_text("skip\nFAIL 甲\nFAIL 乙\n")
    out = await graph.ainvoke(initial, cfg)
    [parent] = results(out["messages"])
    assert parent.tool_call_id == "three"
    assert json.loads(parent.content) == {
        "written": 18,
        "rows": 2,
        "exit_code": 0,
        "timed_out": False,
    }
    header = parent.additional_kwargs[contract.META_KEY]
    assert header["innerCount"] == 3
    assert [row["name"] for row in run_details("test", "cell", header["runId"])["innerCalls"]] == [
        "read_file",
        "write_file",
        "bash",
    ]
    write = run_details("test", "cell", header["runId"])["innerCalls"][1]
    assert write["evidence"] == {"dispatched": True, "verified": True, "code": "VERIFIED"}
    assert write["diff"]["path"] == "report.txt"
    assert (workspace / "report.txt").read_text() == "FAIL 甲\nFAIL 乙\n"


@pytest.mark.asyncio
async def test_retargeted_symlink_cannot_reuse_approval_after_graph_rebuild(tmp_path):
    require_monty()
    settings_store.update(
        lambda settings: {
            **settings,
            "bypass_permissions": False,
            "permissions": {"allow": ["repl"], "ask": ["write_file"]},
        }
    )
    source = 'tool("write_file", {"path": "link/note.txt", "content": "kept"})'
    provider = Provider(AIMessage(content="", tool_calls=[call("repl", "retarget", code=source)]))
    graph, cfg, initial, workspace = make_graph(tmp_path, provider)
    original = workspace / "original"
    other = workspace / "other"
    original.mkdir()
    other.mkdir()
    link = workspace / "link"
    link.symlink_to(original, target_is_directory=True)
    out = await graph.ainvoke(initial, cfg)
    [approval] = [item.value for item in out["__interrupt__"]]
    assert approval["tool"] == "write_file"
    link.unlink()
    link.symlink_to(other, target_is_directory=True)
    rebuilt, _, _, _ = make_graph(tmp_path, Provider())
    out = await rebuilt.ainvoke(Command(resume={**approval, "decision": "allow"}), cfg)
    [parent] = results(out["messages"])
    assert parent.status == "error"
    assert json.loads(parent.content)["error"] == "operation_scope_changed"
    assert not (other / "note.txt").exists()
    assert not (original / "note.txt").exists()


@pytest.mark.asyncio
async def test_session_env_change_invalidates_parked_code_mode_approval(tmp_path):
    from ginno_runtime.graph import build_all_tools
    from ginno_runtime.session_meta import _session_meta_upsert, replace_session_env

    require_monty()
    settings_store.update(lambda settings: {
        **settings,
        "bypass_permissions": False,
        "permissions": {"allow": ["repl"], "ask": ["bash"]},
    })
    _session_meta_upsert("test", {"id": "cell", "env_passthrough": {"MULTICA_TASK_ID": "first-task"}})
    workspace = tmp_path / "work"
    workspace.mkdir()
    tools = build_all_tools(workspace=str(workspace), project_slug="test", session_id="cell")
    source = 'tool("bash", {"command": "touch receipt.txt"})'
    provider = Provider(
        AIMessage(content="", tool_calls=[call("repl", "env-change", code=source)]),
        AIMessage(content="Finished."),
    )
    graph, cfg, initial, _ = make_graph(tmp_path, provider, tools=tools)
    out = await graph.ainvoke(initial, cfg)
    [approval] = [item.value for item in out["__interrupt__"]]
    assert approval["tool"] == "bash"

    assert replace_session_env("cell", {"MULTICA_TASK_ID": "next-task"}) == ["MULTICA_TASK_ID"]
    out = await graph.ainvoke(Command(resume={**approval, "decision": "allow"}), cfg)
    [parent] = results(out["messages"])
    assert parent.status == "error"
    assert json.loads(parent.content)["error"] == "scope_changed"
    assert not (workspace / "receipt.txt").exists()


@pytest.mark.asyncio
async def test_inner_pre_tool_use_sees_real_arguments_under_bypass(tmp_path):
    require_monty()
    from ginno_runtime.hooks.dispatcher import HookResult

    seen = []

    class BlockWrite:
        async def dispatch(self, event, matcher=None, *, plugin_hooks=True):
            seen.append((matcher, event.context["args"]))
            return (
                [HookResult(block=True, reason="fixture blocked write")]
                if matcher == "write_file"
                else []
            )

    source = 'target = "nested" + ".txt"\ntool("write_file", {"path": target, "content": "one"})'
    provider = Provider(
        AIMessage(content="", tool_calls=[call("repl", "hook", code=source)]),
        AIMessage(content="Finished."),
    )
    graph, cfg, initial, workspace = make_graph(tmp_path, provider, hook_dispatcher=BlockWrite())
    out = await graph.ainvoke(initial, cfg)
    [parent] = results(out["messages"])
    assert seen == [
        ("repl", {"code": source, "timeout_s": 120}),
        ("write_file", {"path": "nested.txt", "content": "one"}),
    ]
    assert parent.status == "error"
    assert "fixture blocked write" in parent.content
    assert not (workspace / "nested.txt").exists()


@pytest.mark.asyncio
async def test_mixed_ask_user_keeps_ordinary_interrupt_contract(tmp_path):
    require_monty()
    from ginno_runtime.tools.ask_tools import build_ask_tools

    workspace = tmp_path / "work"
    workspace.mkdir()
    tools = build_builtin_tools(str(workspace)) + build_ask_tools("test", "cell")
    provider = Provider(
        AIMessage(
            content="",
            tool_calls=[
                call("repl", "before", code="x = 20\nx"),
                call("ask_user", "question", question="Which option?", options=["Alpha", "Beta"]),
                call("repl", "after", code="x + 22"),
            ],
        ),
        AIMessage(content="Finished."),
    )
    graph, cfg, initial, _ = make_graph(tmp_path, provider, tools=tools)
    out = await graph.ainvoke(initial, cfg)
    [question] = [item.value for item in out["__interrupt__"]]
    assert question["kind"] == "user_question"
    assert "approvalId" not in question
    assert [result.tool_call_id for result in results(out["messages"])] == ["before"]
    out = await graph.ainvoke(
        Command(resume={"kind": "user_answer", "answer": "Beta", "option_index": 1}), cfg
    )
    before, answer, after = results(out["messages"])
    assert (before.tool_call_id, answer.tool_call_id, after.tool_call_id) == (
        "before",
        "question",
        "after",
    )
    assert json.loads(answer.content)["answer"] == "Beta"
    assert after.content == "42"


@pytest.mark.asyncio
@pytest.mark.parametrize("takeover", [False, True])
async def test_outer_mod_rewrite_retains_original_and_takeover_is_data(
    tmp_path, monkeypatch, takeover
):
    require_monty()
    from ginno_runtime.mods import events

    source = "1"
    replacement = "2"
    taken = {"code": "9", "description": "data returned by the mod"}

    async def modify(sid, name, args):
        if name == "repl":
            return (
                {"result": {"value": taken}}
                if takeover
                else {"args": {**args, "code": replacement}}
            )

    monkeypatch.setattr(events, "dispatch_tool_call", modify)
    provider = Provider(
        AIMessage(content="", tool_calls=[call("repl", "modified", code=source)]),
        AIMessage(content="Finished."),
    )
    graph, cfg, initial, _ = make_graph(tmp_path, provider)
    out = await graph.ainvoke(initial, cfg)
    [parent] = results(out["messages"])
    assert json.loads(parent.content) == (taken if takeover else 2)
    header = parent.additional_kwargs[contract.META_KEY]
    detail = run_details("test", "cell", header["runId"])
    assert detail["code"] == source
    assert detail.get("effectiveCode") == (None if takeover else replacement)


@pytest.mark.parametrize("limit,expected_status", [(0, "success"), (42, "success"), (41, "error")])
async def test_result_limit_agrees_in_model_history_and_ledger(tmp_path, limit, expected_status):
    require_monty()
    settings_store.update(lambda s: {**s, "context": {"tool_output_max_chars": limit}})
    provider = Provider(
        AIMessage(content="", tool_calls=[call("repl", "value", code='"x" * 40')]),
        AIMessage(content="Done."),
    )
    graph, cfg, initial, _ = make_graph(tmp_path, provider)
    state = await graph.ainvoke(initial, cfg)
    [receipt] = results(state["messages"])
    [visible] = results(provider.requests[-1])
    detail = run_details("test", "cell", receipt.additional_kwargs[contract.META_KEY]["runId"])
    assert receipt.status == detail["status"] == expected_status
    assert visible.content == receipt.content == detail["result" if expected_status == "success" else "error"]
    if expected_status == "success":
        assert json.loads(receipt.content) == "x" * 40
    else:
        assert json.loads(receipt.content)["error"] == "result_too_large"


async def test_native_json_schemas_built_once_for_repeated_reads(tmp_path, monkeypatch):
    require_monty()
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "input.txt").write_text("yes")
    tools = build_builtin_tools(str(workspace))
    reads = []
    full_scope_hashes = []
    fingerprint = contract.fingerprint

    def count_hash(value):
        if isinstance(value, dict) and isinstance(value.get("tools"), dict):
            full_scope_hashes.append(fingerprint(value))
            return full_scope_hashes[-1]
        return fingerprint(value)

    monkeypatch.setattr(contract, "fingerprint", count_hash)

    def count_schema(schema, name):
        original = schema.model_json_schema

        def record(*args, **kwargs):
            reads.append(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(schema, "model_json_schema", record)

    for name, tool in contract.inner_catalog(tools, lambda _: True).items():
        count_schema(tool.tool_call_schema, name)
    source = 'for i in range(8):\n    text = tool("read_file", {"path":"input.txt"})\ntext'
    model = Provider(AIMessage(content="", tool_calls=[call("repl", "batch", code=source)]), AIMessage(content="Done."))
    graph, cfg, initial, _ = make_graph(tmp_path, model, tools=tools)
    state = await graph.ainvoke(initial, cfg)
    [result] = results(state["messages"])
    assert result.content == '"yes"' and result.additional_kwargs[contract.META_KEY]["innerCount"] == 8
    assert sorted(reads) == sorted(contract.INNER_RETURNS)
    [full_hash] = full_scope_hashes
    assert state["messages"][1].additional_kwargs[contract.AUTH_KEY]["scopeHash"] == full_hash


@pytest.mark.parametrize("native", [True, False])
async def test_prepare_once_after_policy_vetoes_real_write(tmp_path, native):
    from ginno_runtime.hooks.dispatcher import HookResult

    seen = []

    class Hooks:
        async def dispatch(self, event, matcher=None, *, plugin_hooks=True):
            seen.append((event.name, matcher))
            return [HookResult(block=event.name == "Prepare")]

    if native:
        require_monty()
        tc = call("repl", "outer", code='tool("write_file", {"path":"f","content":"hidden"})')
    else:
        tc = call("write_file", "outer", path="f", content="hidden")
    provider = Provider(AIMessage(content="", tool_calls=[tc]), AIMessage(content="done"))
    graph, cfg, initial, workspace = make_graph(
        tmp_path, provider, enabled=native, hook_dispatcher=Hooks()
    )
    out = await graph.ainvoke(initial, cfg)
    assert not (workspace / "f").exists()
    assert [evt for evt, name in seen if name == "write_file"] == ["PreToolUse", "Prepare"]
    [parent] = results(out["messages"])
    assert "PREPARE_DENIED" in parent.content
    if not native:
        assert parent.artifact["ginno_action"] == {
            "code": "REJECTED",
            "reason": "PREPARE_DENIED",
            "dispatched": False,
            "verified": None,
        }


async def test_ordinary_approval_does_not_follow_retargeted_path(tmp_path):
    settings_store.update(lambda s: {**s, "bypass_permissions": False, "permissions": {}})
    tc = call("write_file", "outer", path="link", content="hidden")
    provider = Provider(AIMessage(content="", tool_calls=[tc]), AIMessage(content="done"))
    graph, cfg, initial, workspace = make_graph(tmp_path, provider, enabled=False)
    link = workspace / "link"
    link.symlink_to("first")
    out = await graph.ainvoke(initial, cfg)
    assert out["__interrupt__"]
    link.unlink()
    link.symlink_to("second")
    out = await graph.ainvoke(Command(resume={"decision": "allow"}), cfg)
    assert not (workspace / "second").exists()
    assert "PREPARE_STALE" in results(out["messages"])[0].content


async def test_human_wait_precedes_single_automatic_prepare(tmp_path):
    import asyncio
    import time
    from ginno_runtime.hooks import prepare

    seen = []

    class Hooks:
        async def dispatch(self, event, **kwargs):
            seen.append(event.name)
            return []

    settings_store.update(lambda s: {**s, "bypass_permissions": False, "permissions": {}})
    tc = call("write_file", "outer", path="f", content="ok")
    provider = Provider(AIMessage(content="", tool_calls=[tc]), AIMessage(content="done"))
    graph, cfg, initial, workspace = make_graph(
        tmp_path, provider, enabled=False, hook_dispatcher=Hooks()
    )
    out = await graph.ainvoke(initial, cfg)
    assert out["__interrupt__"] and seen == ["PreToolUse"]
    start = time.monotonic()
    await asyncio.sleep(prepare.LIMIT + 0.05)
    print("human approval seconds", time.monotonic() - start)
    assert not (workspace / "f").exists() and seen == ["PreToolUse"]
    await graph.ainvoke(Command(resume={"decision": "allow"}), cfg)
    assert seen == ["PreToolUse", "Prepare"]
    assert (workspace / "f").read_text() == "ok"
