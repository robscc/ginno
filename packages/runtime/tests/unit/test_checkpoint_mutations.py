"""Check durable state via a fresh fold, never via the cache under test."""

import asyncio
import subprocess
import sys

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.graph import END, START, StateGraph

from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.state import AgentState

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def cold_writers(monkeypatch):
    # Each test has a new GINNO_HOME but reuses synthetic project/session ids.
    from collections import OrderedDict

    monkeypatch.setattr(FileCheckpointer, "_HOT", OrderedDict())
    monkeypatch.setattr(FileCheckpointer, "_PARENT", OrderedDict())


def cfg(sid="mut"):
    return {"configurable": {"thread_id": sid}}


def snapshot(messages):
    cp = empty_checkpoint()
    cp["channel_values"]["messages"] = messages
    return cp


def disk(cp, sid="mut"):
    record = cp._read(sid)
    return cp._reconstruct_checkpoint(record, record["checkpoints"][-1])["channel_values"][
        "messages"
    ]


def test_graph_nested_edit_after_replace_survives_restart(isolated_home):
    def replace(state):
        return {"messages": [state["messages"][0].model_copy(update={"content": "revised"})]}

    def step(state):
        state["messages"][0].tool_calls[0]["args"]["items"].append(2)
        return {"messages": [HumanMessage(content="next")]}

    b = StateGraph(AgentState)
    b.add_node("replace", replace)
    b.add_node("step", step)
    b.add_edge(START, "replace")
    b.add_edge("replace", "step")
    b.add_edge("step", END)
    cp = FileCheckpointer("p")
    msg = AIMessage(
        content="initial", tool_calls=[{"id": "tc", "name": "demo", "args": {"items": [1]}}]
    )
    b.compile(checkpointer=cp).invoke({"messages": [msg]}, cfg(), durability="sync")
    assert [e["mode"] for e in cp._read("mut")["checkpoints"]][-2:] == ["full", "full"]
    child = (
        "from ginno_runtime.checkpointer import FileCheckpointer; "
        f"t=FileCheckpointer('p').get_tuple({cfg()!r}); "
        "print(t.checkpoint['channel_values']['messages'][0].tool_calls[0]['args']['items'])"
    )
    assert subprocess.check_output([sys.executable, "-c", child], text=True).strip() == "[1, 2]"


@pytest.mark.parametrize("evict", ["missing", "budget", "cold", "warm"])
@pytest.mark.parametrize("field", ["content", "artifact", "additional_kwargs", "response_metadata"])
def test_direct_nested_edit(evict, field, monkeypatch):
    cp = FileCheckpointer("p")
    if evict == "budget":
        monkeypatch.setattr(FileCheckpointer, "_FP_BUDGET", 1)
    shared = {"items": [1]}
    msg = ToolMessage(
        content=[{"type": "text", "text": "old"}],
        artifact=shared,
        additional_kwargs={"x": shared},
        response_metadata={"x": shared},
        id="m",
        tool_call_id="tc",
    )
    parent = cp.put(cfg(), snapshot([msg]), {}, {})
    history = [msg, HumanMessage(content="tail", id="h")]
    parent = cp.put(parent, snapshot(history), {}, {})
    if evict == "missing":
        cp._PARENT["p", "mut"]["fps"].clear()
    elif evict == "cold":
        cp._drop_caches("mut")
    if field == "content":
        msg.content[0]["text"] = "new"
    elif field == "artifact":
        msg.artifact["items"].append(2)
    else:
        getattr(msg, field)["new"] = [2]
    history.append(HumanMessage(content="end", id="e"))
    cp.put(parent, snapshot(history), {}, {})
    assert disk(cp) == history
    assert cp.get_tuple(parent).checkpoint["channel_values"]["messages"][0] != msg


def test_async_readers_and_pending_policy_are_independent():
    cp = FileCheckpointer("p", surface_pending_writes=True)
    parent = cp.put(cfg(), snapshot([HumanMessage(content="before")]), {}, {})
    cp.put_writes(parent, [("messages", {"items": [1]})], "task")
    first = asyncio.run(cp.aget_tuple(cfg()))
    first.checkpoint["channel_values"]["messages"][0].content = "after"
    first.pending_writes[0][2]["items"].append(2)
    second = asyncio.run(cp.aget_tuple(cfg()))
    assert second.checkpoint["channel_values"]["messages"][0].content == "before"
    assert second.pending_writes[0][2]["items"] == [1]
    assert asyncio.run(FileCheckpointer("p").aget_tuple(cfg())).pending_writes is None


def test_reducer_lineage_branches_and_wire_format():
    from langchain_core.messages import RemoveMessage, AIMessageChunk
    from langgraph.graph.message import REMOVE_ALL_MESSAGES, add_messages
    from ginno_runtime.message_changes import tracked_add_messages as merge, changes_since, revision

    root = merge([], HumanMessage(content="a", id="a"))
    right = AIMessageChunk(content="b", id="b")
    tail = merge(root, right)
    other = merge(root, HumanMessage(content="c", id="c"))
    assert tail == add_messages(root, right)
    assert changes_since(tail, revision(other)) == ("UNKNOWN",)
    assert changes_since(other, revision(root)) == ("APPEND",)
    edited = merge(tail, HumanMessage(content="new", id="a"))
    deleted = merge(edited, RemoveMessage(id="b"))
    rebuilt = merge(deleted, [RemoveMessage(id="a"), HumanMessage(content="c", id="c")])
    reset = merge(rebuilt, RemoveMessage(id=REMOVE_ALL_MESSAGES))
    assert changes_since(reset, revision(root)) == (
        "APPEND",
        "REPLACE",
        "DELETE",
        "REBUILD",
        "RESET",
    )
    with pytest.raises(ValueError):
        merge(root, RemoveMessage(id="missing"))
    serde = FileCheckpointer.serde
    assert serde.dumps_typed(tail) == serde.dumps_typed(list(tail))
    assert revision(serde.loads_typed(serde.dumps_typed(tail))) is None
    for _ in range(17):
        tail = merge(tail, [])
    assert changes_since(tail, revision(root)) == ("UNKNOWN",)


def test_provider_and_mod_do_not_own_history(monkeypatch):
    from ginno_runtime.graph import _request_message
    from ginno_runtime.permission import evaluate

    msg = AIMessage(
        content=[{"type": "text", "text": "old"}],
        tool_calls=[{"name": "probe", "args": {"items": [1]}, "id": "t"}],
    )
    view = _request_message(msg)
    view.content[0]["text"] = "new"
    view.tool_calls[0]["args"]["items"].append(2)
    assert msg.content[0]["text"] == "old"
    args = msg.tool_calls[0]["args"]

    async def rewrite(sid, name, data):
        data["items"].append(3)
        return {"args": data}

    async def check(sid, name, data):
        data["items"].append(4)

    monkeypatch.setattr(evaluate, "tool_allowed", lambda *_: True)
    monkeypatch.setattr(evaluate.events, "dispatch_tool_call", rewrite)
    monkeypatch.setattr(evaluate.events, "dispatch_tool_check", check)
    result = asyncio.run(
        evaluate.evaluate_tool_call(
            "probe",
            args,
            agent=None,
            extra=[],
            policy=None,
            hook_dispatcher=None,
            thread_id="mut",
            plugin_hooks=False,
            bypass=True,
        )
    )
    assert args == {"items": [1]}
    assert result.args == {"items": [1, 3]}


def test_graph_fast_path_and_shadow(monkeypatch):
    monkeypatch.setenv("GINNO_CHECKPOINT_SHADOW", "1")
    monkeypatch.setenv("GINNO_CHECKPOINT_FAST", "1")
    cp = FileCheckpointer("p")
    graph = StateGraph(AgentState)
    graph.add_node("append", lambda s: {"messages": [HumanMessage(content="tail")]})
    graph.add_edge(START, "append")
    graph.add_edge("append", END)
    graph.compile(checkpointer=cp).invoke(
        {
            "messages": [
                HumanMessage(content="text"),
                AIMessage(content="a"),
                ToolMessage(content="out", tool_call_id="tc"),
            ]
        },
        cfg(),
        durability="sync",
    )
    assert cp.stats["reused"] == 3 and cp.stats["shadow_checks"] == 1
    assert cp.stats["shadow_mismatches"] == 0
    assert len(disk(cp)) == 4


def test_fast_guards_and_disable(monkeypatch):
    from ginno_runtime.message_changes import tracked_add_messages as merge

    monkeypatch.setenv("GINNO_CHECKPOINT_FAST", "0")
    cp = FileCheckpointer("p")
    root = merge([], HumanMessage(content="x"))
    parent = cp.put(cfg(), snapshot(root), {}, {})
    second = merge(root, AIMessage(content="next"))
    parent = cp.put(parent, snapshot(second), {}, {})
    assert cp.stats["reused"] == 0 and cp.stats["fallbacks"] == 1
    cp.fast_path = True
    third = merge(second, HumanMessage(content="tail"))
    third[0].content = "edit"
    parent = cp.put(parent, snapshot(third), {}, {})
    assert disk(cp) == third and cp.stats["full"] == 2
    fourth = merge(third, HumanMessage(content="new"))
    fourth[1].additional_kwargs["nested"] = {"items": [1]}
    parent = cp.put(parent, snapshot(fourth), {}, {})
    assert disk(cp) == fourth and cp.stats["full"] == 3
    cp.stats.clear()
    cp.put(parent, snapshot(list(fourth)), {}, {})
    assert cp.stats["fallbacks"] == 1 and cp.stats["reused"] == 0


def test_shared_budget_and_eviction(monkeypatch):
    monkeypatch.setattr(FileCheckpointer, "_FP_BUDGET", 3000)
    cp = FileCheckpointer("p")
    for i in range(6):
        for sid in ["a", "b"]:
            msg = HumanMessage(content="x" * 1200 + str(i), id="same")
            cp.put(cfg(sid), snapshot([msg]), {}, {})
            assert cp.fingerprint_bytes() <= 3000
            assert disk(cp, sid) == [msg]
    assert cp.stats["fp_evictions"] > 0
    cp._drop_caches("a")
    cp._drop_caches("b")
    assert cp.fingerprint_bytes() == 0


def test_async_branches_rollback_and_replay():
    from ginno_runtime.message_changes import tracked_add_messages as merge

    cp = FileCheckpointer("p")
    root = merge([], HumanMessage(content="base"))
    parent = cp.put(cfg(), snapshot(root), {}, {})
    branches = [merge(root, AIMessage(content=str(i))) for i in range(3)]

    async def save():
        return await asyncio.gather(
            *(FileCheckpointer("p").aput(parent, snapshot(b), {}, {}) for b in branches)
        )

    saved = asyncio.run(save())
    for config, b in zip(saved, branches):
        assert cp.get_tuple(config).checkpoint["channel_values"]["messages"] == b
    assert cp.truncate_to("mut", parent["configurable"]["checkpoint_id"])
    restored = cp.get_tuple(cfg()).checkpoint["channel_values"]["messages"]
    assert restored == root
    cp.stats.clear()
    cp.put(parent, snapshot(merge(restored, HumanMessage(content="new"))), {}, {})
    assert cp.stats["fallbacks"] == 1 and cp.stats["reused"] == 0
    assert [m.content for m in disk(cp)] == ["base", "new"]


def test_random_edits_against_full(monkeypatch):
    import random
    from langchain_core.messages import RemoveMessage
    from langgraph.graph.message import REMOVE_ALL_MESSAGES
    from ginno_runtime import checkpointer as ck
    from ginno_runtime.message_changes import tracked_add_messages as merge

    rng = random.Random(428)
    cp = FileCheckpointer("p")
    cp.shadow = True
    cp.fast_path = True
    history = []
    parents = {s: cfg(s) for s in ("mut", "reference")}
    for i in range(100):
        op = (
            rng.choice(
                ["add", "add", "edit", "replace", "delete", "reset", "kwargs", "rebuild", "direct"]
            )
            if history
            else "add"
        )
        new = HumanMessage(content=str(i), id=str(i))
        old = rng.choice(history) if history else None
        if op == "replace":
            new.id = old.id
        if op == "edit":
            old.content = "edited" + str(i)
        if op == "kwargs":
            old.additional_kwargs.setdefault("items", []).append(i)
        if op == "direct":
            history = list(reversed(history))
        if op == "delete":
            history = merge(history, RemoveMessage(id=old.id))
        elif op in ("reset", "rebuild"):
            history = merge(
                history, [RemoveMessage(id=REMOVE_ALL_MESSAGES if op == "reset" else old.id), new]
            )
        else:
            history = merge(history, new)
        if i % 13 == 0:
            cp._drop_caches("mut")
        checkpoint = snapshot(history)
        for sid, mode in [("mut", "delta"), ("reference", "full")]:
            monkeypatch.setattr(ck, "_checkpoint_mode", lambda mode=mode: mode)
            parents[sid] = cp.put(parents[sid], checkpoint, {}, {})
        assert disk(cp) == disk(cp, "reference") == history, (i, op)
    assert cp.stats["hits"] and cp.stats["fallbacks"] and not cp.stats["shadow_mismatches"]


def test_hot_log_pressure_restores_two_session_limit(monkeypatch):
    monkeypatch.setattr(FileCheckpointer, "_LOG_BUDGET", 1)
    cp = FileCheckpointer("p")
    for sid in ("one", "two", "three"):
        cp.put(cfg(sid), snapshot([HumanMessage(content=sid)]), {}, {})
    assert list(cp._HOT) == list(cp._PARENT) == [("p", "two"), ("p", "three")]
    assert cp.get_tuple(cfg("one")).checkpoint["channel_values"]["messages"][0].content == "one"


def test_full_parent_without_fp_retains_original_artifact():
    cp = FileCheckpointer("p")
    history = [ToolMessage(content="text", artifact={"nested": [1]}, tool_call_id="tc", id="m")]
    base = cp.put(cfg(), snapshot(history), {}, {})
    cache = cp._PARENT["p", "mut"]
    cache["fps"].clear()
    history[0].artifact["nested"].append(2)
    assert cache["cps"][base["configurable"]["checkpoint_id"]]["channel_values"]["messages"][
        0
    ].artifact == {"nested": [1]}
    cp.put(base, snapshot(history + [HumanMessage(content="tail")]), {}, {})
    assert disk(cp)[0].artifact == {"nested": [1, 2]}


def test_tool_node_does_not_mutate_source_calls():
    from langchain_core.tools import tool
    from ginno_runtime.graph import _tools_node_factory

    touched = []

    @tool
    def mutate(payload: dict) -> str:
        """Change a nested list in the execution arguments."""
        payload["items"].append(2)
        touched.extend(payload["items"])
        return "ok"

    msg = AIMessage(
        content="", tool_calls=[{"name": "mutate", "args": {"payload": {"items": [1]}}, "id": "t"}]
    )
    graph = StateGraph(AgentState)
    graph.add_node("tools", _tools_node_factory([mutate]))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    asyncio.run(
        graph.compile().ainvoke({"messages": [msg], "pending_tool_calls": msg.tool_calls}, cfg())
    )
    assert touched == [1, 2]
    assert msg.tool_calls[0]["args"]["payload"]["items"] == [1]


def test_shadow_disagreement_forces_full_and_disables_fast(monkeypatch):
    from ginno_runtime.message_changes import tracked_add_messages as merge

    cp = FileCheckpointer("p")
    cp.shadow = cp.fast_path = True
    history = merge([], HumanMessage(content="text"))
    parent = cp.put(cfg(), snapshot(history), {}, {})
    # Inject a disagreement without changing the submitted values.
    monkeypatch.setattr(cp, "_msgs_fingerprint", lambda messages: [object()])
    current = merge(history, HumanMessage(content="next"))
    cp.put(parent, snapshot(current), {}, {})
    assert cp.stats["shadow_mismatches"] == 1 and not cp.fast_path
    assert cp._read("mut")["checkpoints"][-1]["mode"] == "full"
    assert disk(cp) == current


def test_post_commit_edit_before_seed(monkeypatch):
    cp = FileCheckpointer("p")
    msg = HumanMessage(content="first", id="m")
    original = cp._append

    def commit(*args):
        bracket = original(*args)
        msg.content = "changed while flushing"
        return bracket

    monkeypatch.setattr(cp, "_append", commit)
    parent = cp.put(cfg(), snapshot([msg]), {}, {})
    assert disk(cp)[0].content == "first"
    cp.put(parent, snapshot([msg, HumanMessage(content="tail")]), {}, {})
    assert disk(cp)[0].content == "changed while flushing"
