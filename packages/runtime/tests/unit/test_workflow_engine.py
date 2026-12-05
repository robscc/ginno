"""Tests for the workflow compiler + engine (P2). Engine runs the real compiled
LangGraph with a scripted fake model and NO tools (steps that only write context)."""

from __future__ import annotations

import pytest

from ginno_runtime.testing.fake_model import ScriptedChatModel, script
from ginno_runtime.workflows import compiler, engine


def _dsl():
    return {
        "name": "w",
        "entry": "a",
        "nodes": [
            {"id": "a", "type": "step", "agent": "dev", "goal": "first"},
            {"id": "b", "type": "step", "agent": "dev", "goal": "second"},
        ],
        "edges": [{"from": "a", "to": "b"}],
    }


async def test_compile_builds_graph_for_step_and_branch():
    d = dict(_dsl())
    d["nodes"].append(
        {"id": "br", "type": "branch", "cases": [{"when": "context.x", "then": "b"}], "default": "b"}
    )
    d["edges"] = [{"from": "a", "to": "br"}]
    # branch routes via cases/default — NO explicit edge from br
    g = compiler.compile_workflow(d, ScriptedChatModel(scripts=[script(text="ok")] * 2), [], {"run_id": "r", "events": []})
    assert _nodes_of(g) == {"a", "b", "br"}
    # br's out-edges are CONDITIONAL (routes via cases/default + the
    # implicit END branch), never a plain edge.
    assert _edges_of(g) == {("__start__", "a"), ("a", "br"), ("br", "b"), ("br", "__end__"), ("b", "__end__")}
    # Running it proves the branch wiring: the structural (non-edge) route
    # from br reaches b — context.x is unset, so the default is taken.
    state = await _run(g)
    assert _visits(state) == ["a", "br", "b"]
    assert _route_taken(state, "br") == "b"


async def test_compile_loop_with_structural_routing():
    d = {
        "name": "w",
        "entry": "a",
        "context": {"initial": {"items": ["x", "y"]}},
        "nodes": [
            {"id": "a", "type": "step", "goal": "first"},
            {"id": "lp", "type": "loop", "over": "context.items", "as": "it", "body": "body", "max_iters": 5},
            {"id": "body", "type": "step", "goal": "per-item"},
        ],
        "edges": [{"from": "a", "to": "lp"}],  # body->lp is synthesized, not declared
    }
    g = compiler.compile_workflow(
        d, ScriptedChatModel(scripts=[script(text="ok")] * 4), [], {"run_id": "r", "events": []}
    )
    assert _nodes_of(g) == {"a", "lp", "body"}
    assert _edges_of(g) == {
        ("__start__", "a"), ("a", "lp"),
        ("lp", "body"), ("body", "lp"),  # synthesized round trip
        ("lp", "__end__"),               # the loop's exit route
    }
    # Two items → body runs exactly twice, then the loop head exits to END
    # (a missing back-edge would run the body 0×; a missing exit would hang).
    state = await _run(g, {"items": ["x", "y"]})
    assert _visits(state) == ["a", "lp", "body", "lp", "body", "lp"]
    assert state["loop_iters"]["lp"]["done"] is True
    assert state["loop_iters"]["lp"]["index"] == 2


def _nodes_of(g) -> set:
    return {n.id for n in g.get_graph().nodes.values()
            if n.id not in ("__start__", "__end__")}


def _edges_of(g) -> set:
    return {(e.source, e.target) for e in g.get_graph().edges}


async def _run(g, context: dict | None = None) -> dict:
    return await g.ainvoke(
        {"context": context or {}, "context_meta": {}, "results": {}, "loop_iters": {},
         "loop_vars": {}, "events": [], "inputs": {}, "outputs": {}},
        {"recursion_limit": 50},
    )


def _visits(state: dict) -> list:
    return [e["node_id"] for e in state["events"] if e.get("kind") == "node_enter"]


def _route_taken(state: dict, node_id: str):
    return next(e["route"] for e in state["events"]
                if e.get("kind") == "node_exit" and e["node_id"] == node_id)


def test_validate_loop_explicit_edge_rules():
    from ginno_runtime.workflows import dsl as wf_dsl

    d = _dsl()
    # A dedicated body node with NO out-edge of its own (the body->head return
    # is structural). "a" keeps its a->b edge, so it must not be the body.
    d["nodes"].append({"id": "bd", "type": "step", "goal": "per-item"})
    d["nodes"].append({"id": "lp", "type": "loop", "over": "context.items", "body": "bd", "max_iters": 5})
    d["nodes"].append({"id": "c", "type": "step", "goal": "x"})
    # a single explicit "done/next" out-edge is allowed (loop chaining)
    d["edges"].append({"from": "lp", "to": "b"})
    assert wf_dsl.validate_dsl(d) == []
    # an edge from the loop to its own body is structural -> rejected, and
    # ONLY that rule fires (the loop still has its single legit out-edge)
    d2 = dict(d)
    d2["edges"] = d["edges"] + [{"from": "lp", "to": "bd"}]
    assert wf_dsl.validate_dsl(d2) == [
        "edge from 'lp' to its body not allowed (body returns to loop head)"
    ]
    # more than one explicit out-edge is rejected
    d3 = dict(d)
    d3["edges"] = d["edges"] + [{"from": "lp", "to": "c"}]
    assert wf_dsl.validate_dsl(d3) == [
        "loop 'lp' may have at most one explicit out-edge (the done/next edge)"
    ]
    # a body node carrying its own out-edge is rejected (return is structural)
    d4 = dict(d)
    d4["edges"] = d["edges"] + [{"from": "bd", "to": "c"}]
    assert wf_dsl.validate_dsl(d4) == [
        "edge from 'bd' not allowed (loop body returns to loop head)"
    ]


@pytest.mark.asyncio
async def test_engine_runs_two_steps_and_writes_context():
    model = ScriptedChatModel(
        scripts=[
            script(text='done a\nWRITE_JSON {"x": 1}'),
            script(text='done b\nWRITE_JSON {"y": 2}'),
        ]
    )
    events = []
    async for ev in engine.run_workflow(_dsl(), run_id="r1", model=model, tools=[]):
        events.append(ev)
    kinds = [e["kind"] for e in events]
    # enter/exit per step + final done
    assert kinds.count("node_enter") == 2
    assert kinds.count("node_exit") == 2
    assert kinds[-1] == "done"
    writes = [e for e in events if e["kind"] == "context_write"]
    assert {k for w in writes for k in w["keys"]} == {"x", "y"}
    # node order: a then b
    enters = [e["node_id"] for e in events if e["kind"] == "node_enter"]
    assert enters == ["a", "b"]


@pytest.mark.asyncio
async def test_engine_runs_loop_over_context_list():
    model = ScriptedChatModel(
        scripts=[
            script(text='iter\nWRITE_JSON {"seen": 1}'),
            script(text='iter\nWRITE_JSON {"seen": 2}'),
            script(text='iter\nWRITE_JSON {"seen": 3}'),
        ]
    )
    d = {
        "name": "w",
        "entry": "lp",
        "context": {"schema": {"type": "object"}, "initial": {"items": ["a", "b", "c"]}},
        "nodes": [
            {"id": "lp", "type": "loop", "over": "context.items", "as": "it", "body": "body", "max_iters": 10},
            {"id": "body", "type": "step", "agent": "dev", "goal": "process {{it}}"},
        ],
        "edges": [],
    }
    events = []
    async for ev in engine.run_workflow(d, run_id="rL", model=model, tools=[]):
        events.append(ev)
    iters = [e for e in events if e["kind"] == "loop_iter"]
    assert len(iters) == 3
    assert [e["index"] for e in iters] == [0, 1, 2]
    assert events[-1]["kind"] == "done"


@pytest.mark.asyncio
async def test_engine_surfaces_step_error_as_event():
    class Boom:
        def bind_tools(self, *a, **k):
            return self

        async def ainvoke(self, *a, **k):
            raise RuntimeError("kaboom")

    d = {"name": "w", "entry": "a", "nodes": [{"id": "a", "type": "step", "agent": "dev", "goal": "g"}], "edges": []}
    events = []
    async for ev in engine.run_workflow(d, run_id="r2", model=Boom(), tools=[]):
        events.append(ev)
    assert any(e["kind"] == "error" and "kaboom" in e.get("error", "") for e in events)
    # Localization fields: the failing node is attributed and a trimmed
    # traceback is carried so the UI can hand it to a debugger/Claude.
    err = next(e for e in events if e["kind"] == "error")
    assert err.get("node_id") == "a"
    tb = err.get("traceback") or ""
    assert "Traceback" in tb
    assert "kaboom" in tb
    assert "RuntimeError" in tb


@pytest.mark.asyncio
async def test_engine_times_out_hung_llm_call(monkeypatch):
    """A model that never answers must fail the step (error event), NOT hang the
    run forever. Regression for wf_b4ee9936 (2026-08-10): a workflow step's
    ``await model.ainvoke`` had no timeout, so a stalled provider stranded the
    run in "running" for hours."""
    import asyncio as _asyncio

    from ginno_runtime.workflows.nodes import base as nodes_base

    monkeypatch.setattr(nodes_base, "WORKFLOW_LLM_TIMEOUT_S", 0.2)

    class Hang:
        def bind_tools(self, *a, **k):
            return self

        async def ainvoke(self, *a, **k):
            await _asyncio.sleep(5)  # far beyond the patched timeout
            raise AssertionError("should have been cancelled by the timeout")

    d = {
        "name": "w",
        "entry": "a",
        "nodes": [{"id": "a", "type": "step", "agent": "dev", "goal": "g"}],
        "edges": [],
    }
    events = []
    async for ev in engine.run_workflow(d, run_id="r-timeout", model=Hang(), tools=[]):
        events.append(ev)
    err = next((e for e in events if e["kind"] == "error"), None)
    assert err is not None, f"no error event in {[e['kind'] for e in events]}"
    assert "timed out" in err.get("error", "")
    assert err.get("node_id") == "a"


@pytest.mark.asyncio
async def test_llm_invoke_with_timeout_helper():
    """Direct helper contract: fast calls return, slow calls raise descriptively."""
    import asyncio as _asyncio

    from ginno_runtime.workflows.nodes import base as nodes_base

    async def fast():
        return "ok"

    assert await nodes_base.llm_invoke_with_timeout(fast(), timeout=1.0) == "ok"

    async def slow():
        await _asyncio.sleep(5)

    with pytest.raises(RuntimeError, match="timed out"):
        await nodes_base.llm_invoke_with_timeout(slow(), timeout=0.1)


@pytest.mark.asyncio
async def test_engine_error_attributes_failing_node_in_chain():
    """A two-step chain where the SECOND step raises: the error event must name
    node "b", and — because events flush incrementally — the footprint of the
    failed node (its node_enter) plus the whole of node "a" must already be in
    the stream. A batch flush would have lost all of it."""
    from langchain_core.messages import AIMessage

    class BoomSecond:
        def __init__(self):
            self.calls = 0

        def bind_tools(self, *a, **k):
            return self

        async def ainvoke(self, *a, **k):
            self.calls += 1
            if self.calls == 1:
                return AIMessage(content="done a")
            raise ValueError("boom-b")

    events = []
    async for ev in engine.run_workflow(_dsl(), run_id="r3", model=BoomSecond(), tools=[]):
        events.append(ev)

    enters = [e["node_id"] for e in events if e["kind"] == "node_enter"]
    exits = [(e["node_id"], e.get("status")) for e in events if e["kind"] == "node_exit"]
    # node a completed fully; node b entered (footprint kept) then raised.
    assert enters == ["a", "b"]
    # R3 巡检 Q10-② 契约更新：失败节点也有配对 node_exit(failed)——每个
    # node_enter 都必须有 node_exit，失败不是例外（旧断言 exits == ["a"]）。
    assert exits == [("a", "done"), ("b", "failed")]
    err = next(e for e in events if e["kind"] == "error")
    assert err.get("node_id") == "b"
    assert "boom-b" in (err.get("error") or "")
    assert "boom-b" in (err.get("traceback") or "")


# --------------------------------------------------------------------------- #
# Workflow run 的 provider 解析（2026-10-29 unknown provider: "" 修复）
# --------------------------------------------------------------------------- #

def test_wf_resolve_provider_falls_back_to_default(monkeypatch):
    """Agent provider 为空/占位时回落到已启用的全局默认；全不可用时报
    可行动的错误（此前 fork.provider="" 直喂 build_model 瞬炸）。"""
    import ginno_runtime.api.workflows  # noqa: F401 — 建立正向导入序（既有环）
    from types import SimpleNamespace as NS

    from ginno_runtime.api import workflows_runs as wr

    monkeypatch.setattr(wr.prov_mod, "load_providers",
                        lambda: {"p1": {"enabled": True}, "p2": {"enabled": False}})
    monkeypatch.setattr(wr.prov_mod, "get_default_provider", lambda: "p1")
    empty = NS(provider="", model="", provider_explicit=True)
    assert wr._wf_resolve_provider(empty) == "p1"
    deliberate = NS(provider="p1", model="m", provider_explicit=True)
    assert wr._wf_resolve_provider(deliberate) == "p1"
    # 刻意绑定的 provider 被停用 → 回落默认
    disabled_deliberate = NS(provider="p2", model="m", provider_explicit=True)
    assert wr._wf_resolve_provider(disabled_deliberate) == "p1"
    # 默认也被停用 → 原样返回，启用性校验交给 build_model（同样抛
    # "provider … is disabled (enable it in Settings)"，提示语等价；
    # 2026-10-31 起 resolve 不再提前 raise——那会绕开 build_model 这个
    # 测试注入缝，55 个 api workflow 用例被绕开 patch 后集体失败）。
    monkeypatch.setattr(wr.prov_mod, "get_default_provider", lambda: "p2")
    assert wr._wf_resolve_provider(empty) == "p2"
