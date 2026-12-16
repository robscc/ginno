"""loop.parallel data parallelism (stability plan P3): DSL validation, doctor
rules, compiler extract-skip, and the gather runtime (index-ordered arrays,
per-item failure policies, flag degradation)."""

import pytest
from pydantic import PrivateAttr

from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_raise
from ginno_runtime.workflows import compiler as wf_compiler
from ginno_runtime.workflows import doctor as wf_doctor
from ginno_runtime.workflows import dsl as wf_dsl
from ginno_runtime.workflows import engine


def _par_dsl(parallel=True, body_extra=None, loop_extra=None):
    return {
        "name": "parallel fixture",
        "entry": "seed",
        "context": {
            "schema": {"type": "object", "properties": {
                "items": {"type": "array", "items": {"type": "object"}},
                "reports": {"type": "array", "items": {"type": "string"}},
            }},
            "initial": {"items": [{"name": "a"}, {"name": "b"}, {"name": "c"}]},
        },
        "nodes": [
            {"id": "seed", "type": "step", "agent": "research", "goal": "seed"},
            {"id": "lp", "type": "loop", "over": "context.items", "as": "it",
             "body": "b", "max_iters": 10, **({"parallel": parallel} if parallel is not None else {}), **(loop_extra or {})},
            {"id": "b", "type": "step", "agent": "research", "goal": "analyze {{it.name}}",
             "writes": {"reports": {"type": "array", "items": {"type": "string"}}},
             **(body_extra or {})},
            {"id": "use", "type": "step", "agent": "writer", "goal": "use {{context.reports}}"},
        ],
        "edges": [{"from": "seed", "to": "lp"}, {"from": "lp", "to": "use"}],
    }


def test_validate_parallel_body_writes_must_be_arrays():
    dsl = _par_dsl(body_extra={"writes": {"reports": {"type": "string"}}})
    # Exactly one error, on the offending key: per-item gathers append in
    # index order, so a scalar write on a parallel body is a contract break.
    assert wf_dsl.validate_dsl(dsl) == [
        'loop \'lp\' is parallel: body writes key \'reports\' must be {"type":"array"} (one element per item)'
    ]


def test_validate_parallel_body_must_be_step():
    dsl = _par_dsl()
    dsl["nodes"][2] = {"id": "b", "type": "llm", "prompt": "x",
                       "writes": {"reports": {"type": "array", "items": {"type": "string"}}}}
    # Not "unknown type 'llm'": llm is a legal type, just not a parallel body.
    assert wf_dsl.validate_dsl(dsl) == [
        "loop 'lp' is parallel but body 'b' is not a step/agent node "
        "(only agent steps run per-item)"
    ]


def test_validate_parallel_shape():
    dsl = _par_dsl(parallel="yes")
    assert any("parallel" in e for e in wf_dsl.validate_dsl(dsl))
    dsl = _par_dsl(parallel={"max_concurrency": 9})
    assert any("max_concurrency" in e for e in wf_dsl.validate_dsl(dsl))
    dsl = _par_dsl(parallel={"max_concurrency": 4})
    assert wf_dsl.validate_dsl(dsl) == []


def test_doctor_flags_parallel_body_contract():
    dsl = _par_dsl(body_extra={"writes": {"reports": {"type": "object"}}})
    doc = wf_doctor.run_doctor(dsl)
    # One finding, attributed to the loop head and naming the key — the
    # doctor is what the UI shows, so node_id/message are user-visible.
    assert [(f["rule"], f["node_id"]) for f in doc["errors"]] == [
        ("loop.parallel.body_writes_not_array", "lp")]
    assert "reports" in doc["errors"][0]["message"]
    assert doc["warnings"] == []


def test_compiler_skips_extract_for_parallel_body():
    d = wf_compiler._inject_extract_nodes(wf_dsl.normalize_dsl(_par_dsl()))
    ids = [n["id"] for n in d["nodes"]]
    assert "b__extract" not in ids
    # sequential control: same DSL without parallel DOES inject
    d2 = wf_compiler._inject_extract_nodes(wf_dsl.normalize_dsl(_par_dsl(parallel=None)))
    assert "b__extract" in [n["id"] for n in d2["nodes"]]
    # step table agrees with the graph
    steps = wf_dsl.steps_from_dsl(d, include_extracts=True)
    assert all(not s["id"].endswith("b__extract") for s in steps)


@pytest.mark.asyncio
async def test_parallel_gather_writes_index_ordered_arrays(monkeypatch):
    monkeypatch.setenv("GINNO_WF_PARALLEL", "1")
    model = ScriptedChatModel(scripts=[
        script(text="seed done"),
        script(text='r0\nWRITE_JSON {"reports": "r0"}'),
        script(text='r1\nWRITE_JSON {"reports": "r1"}'),
        script(text='r2\nWRITE_JSON {"reports": "r2"}'),
        script(text="used"),
    ])
    events = [e async for e in engine.run_workflow(
        _par_dsl(parallel={"max_concurrency": 2}), run_id="p-1", model=model,
        tools=[], project_slug="unit-par")]
    kinds = [e["kind"] for e in events]
    assert kinds[-1] == "done"
    # The gather adapter emits one parallel loop_iter per item as it starts.
    par_iters = [e for e in events if e["kind"] == "loop_iter" and e.get("parallel")]
    assert len(par_iters) == 3
    assert [e["index"] for e in sorted(par_iters, key=lambda e: e["index"])] == [0, 1, 2]
    assert all(e["of"] == 3 for e in par_iters)
    enters = [e for e in events if e["kind"] == "node_enter" and e["node_id"] == "b"]
    assert len(enters) == 1 and enters[0].get("parallel") is True
    ctx_writes = [e for e in events if e["kind"] == "context_write" and "reports" in e.get("keys", [])]
    assert ctx_writes  # the gather committed the assembled array


@pytest.mark.asyncio
async def test_parallel_on_error_continue_nulls_failed_index(monkeypatch):
    monkeypatch.setenv("GINNO_WF_PARALLEL", "1")
    dsl = _par_dsl(parallel={"max_concurrency": 1}, body_extra={
        "on_error": "continue",
        "writes": {"reports": {"type": "array", "items": {"type": "string"}}},
    })
    model = ScriptedChatModel(scripts=[
        script(text="seed done"),
        script(text='WRITE_JSON {"reports": "r0"}'),
        script_raise(RuntimeError("item blew up")),
        script(text='WRITE_JSON {"reports": "r2"}'),
        script(text="used"),
    ])
    events = [e async for e in engine.run_workflow(
        dsl, run_id="p-2", model=model, tools=[], project_slug="unit-par")]
    assert [e["kind"] for e in events][-1] == "done"
    item_errs = [e for e in events if e["kind"] == "loop_item_error"]
    assert len(item_errs) == 1


@pytest.mark.asyncio
async def test_parallel_on_error_stop_fails_run(monkeypatch):
    monkeypatch.setenv("GINNO_WF_PARALLEL", "1")
    model = ScriptedChatModel(scripts=[
        script(text="seed done"),
        script(text='WRITE_JSON {"reports": "r0"}'),
        script_raise(RuntimeError("fatal item")),
        script(text='WRITE_JSON {"reports": "r2"}'),
    ])
    events = [e async for e in engine.run_workflow(
        _par_dsl(parallel={"max_concurrency": 1}), run_id="p-3", model=model,
        tools=[], project_slug="unit-par")]
    kinds = [e["kind"] for e in events]
    # R3 巡检 Q10-②：error 之后紧跟失败节点的 node_exit(failed)（每个
    # node_enter 配对 node_exit 的新契约；旧断言 kinds[-1] == "error"）。
    assert "error" in kinds
    assert kinds[-1] == "node_exit" and events[-1].get("status") == "failed"
    assert "loop_item_error" not in kinds


class _Recording(ScriptedChatModel):
    """ScriptedChatModel that also records every ainvoke message list."""

    _calls: list = PrivateAttr(default_factory=list)

    async def _agenerate(self, messages, *a, **k):
        self._calls.append(list(messages))
        return await super()._agenerate(messages, *a, **k)


@pytest.mark.asyncio
async def test_parallel_downstream_step_consumes_assembled_array(monkeypatch):
    monkeypatch.setenv("GINNO_WF_PARALLEL", "1")
    model = _Recording(scripts=[
        script(text="seed done"),
        script(text='WRITE_JSON {"reports": "r0"}'),
        script(text='WRITE_JSON {"reports": "r1"}'),
        script(text='WRITE_JSON {"reports": "r2"}'),
        script(text="used"),
    ])
    events = [e async for e in engine.run_workflow(
        _par_dsl(), run_id="p-5", model=model, tools=[], project_slug="unit-par")]
    assert [e["kind"] for e in events][-1] == "done"
    # The final "use" step's rendered goal must see the index-ordered array.
    last_human = str(model._calls[-1][-1].content)
    assert "r0" in last_human and "r2" in last_human
    assert last_human.index("r0") < last_human.index("r1") < last_human.index("r2")


@pytest.mark.asyncio
async def test_parallel_flag_off_degrades_to_sequential_with_warning(monkeypatch):
    monkeypatch.delenv("GINNO_WF_PARALLEL", raising=False)  # settings default off
    model = ScriptedChatModel(scripts=[
        script(text="seed done"),
        script(text='WRITE_JSON {"reports": "r0"}'),
        script(text='WRITE_JSON {"reports": "r1"}'),
        script(text='WRITE_JSON {"reports": "r2"}'),
        script(text="used"),
    ])
    events = [e async for e in engine.run_workflow(
        _par_dsl(), run_id="p-4", model=model, tools=[], project_slug="unit-par")]
    kinds = [e["kind"] for e in events]
    assert kinds[-1] == "done"
    assert any(e["kind"] == "warning" and "parallel" in e.get("message", "") for e in events)
    seq_iters = [e for e in events if e["kind"] == "loop_iter" and not e.get("parallel")]
    assert len(seq_iters) == 3  # sequential passes, not a gather


@pytest.mark.asyncio
async def test_parallel_flag_off_keeps_body_on_error_continue(monkeypatch):
    """Regression (wiki-compile run e8f8d4a5dc, 2026-12-16): a ``parallel`` loop
    degraded to sequential by the flag must let the body's ``on_error: continue``
    soft-fail one item. Previously _execute_resilient forced on_error="stop" for
    any parallel-loop body, so one failed item failed the whole run."""
    monkeypatch.delenv("GINNO_WF_PARALLEL", raising=False)
    dsl = _par_dsl(parallel=True, body_extra={
        "on_error": "continue",
        "writes": {"reports": {"type": "array", "items": {"type": "string"}}},
    })
    model = ScriptedChatModel(scripts=[
        script(text="seed done"),
        script(text='WRITE_JSON {"reports": "r0"}'),
        script_raise(RuntimeError("item blew up")),
        script(text='WRITE_JSON {"reports": "r2"}'),
        script(text="used"),
    ])
    events = [e async for e in engine.run_workflow(
        dsl, run_id="p-5", model=model, tools=[], project_slug="unit-par")]
    assert [e["kind"] for e in events][-1] == "done"
    seq_iters = [e for e in events if e["kind"] == "loop_iter" and not e.get("parallel")]
    assert len(seq_iters) == 3  # sequential passes, not a gather
    handled = [e for e in events if e["kind"] == "error" and e.get("handled") is True]
    assert len(handled) == 1


@pytest.mark.asyncio
async def test_parallel_flag_off_keeps_body_retry(monkeypatch):
    """Same regression for ``retry``: the per-item gather adapter is not involved
    in the sequential fallback, so the node-level retry policy must stay."""
    monkeypatch.delenv("GINNO_WF_PARALLEL", raising=False)
    dsl = _par_dsl(parallel=True, body_extra={
        "retry": {"max_attempts": 2, "backoff_ms": 0},
        "writes": {"reports": {"type": "array", "items": {"type": "string"}}},
    })
    model = ScriptedChatModel(scripts=[
        script(text="seed done"),
        script(text='WRITE_JSON {"reports": "r0"}'),
        script_raise(RuntimeError("transient")),
        script(text='WRITE_JSON {"reports": "r1"}'),
        script(text='WRITE_JSON {"reports": "r2"}'),
        script(text="used"),
    ])
    events = [e async for e in engine.run_workflow(
        dsl, run_id="p-6", model=model, tools=[], project_slug="unit-par")]
    assert [e["kind"] for e in events][-1] == "done"
    assert sum(1 for e in events if e["kind"] == "error") == 0
