"""Workflow execution engine (design §5).

``run_workflow`` is an async generator: it compiles the DSL (binding the run's
model + filtered toolset), seeds the WorkflowContext, streams the graph on a
per-run thread, and yields the events the step/branch nodes push into
``run_ctx['events']``. Persistence (events.jsonl + run step status) is the
caller's job (the server runner) so the engine stays pure and unit-testable.

Single-thread model (decided Q2): one compiled graph per run, steps share the
graph but keep separate message histories inside their node closures.
"""

from __future__ import annotations

import asyncio
import time
import traceback
from contextlib import contextmanager
from typing import Any, AsyncIterator

from langgraph.types import Command, interrupt

from ..checkpointer import FileCheckpointer
from . import compiler as wf_compiler
from . import dsl as wf_dsl
from .budget import AgentCallBudget, resolve_limit


def workflow_max_agent_calls_setting() -> int:
    """全局默认预算(0 = 不设限;world_state ``workflow_max_agent_calls``)。"""

    from .. import world_state

    try:
        return max(0, int(world_state.context_settings().get("workflow_max_agent_calls") or 0))
    except (TypeError, ValueError):
        return 0


def _make_agent_budget(
    dsl: dict, max_agent_calls: int | None, agent_calls_spent: int = 0
) -> AgentCallBudget:
    """合成 AgentCallBudget：优先级 run 参数 > DSL > 设置；``spent`` 接续
    跨段已用量（issue #7：resume/continue 必须继承原 run 的预算与计数，
    而不是每段从 0 重新起表——否则预算闸被续跑绕过）。"""
    b = AgentCallBudget(
        resolve_limit(run_override=max_agent_calls, dsl=dsl, setting=workflow_max_agent_calls_setting())
    )
    if agent_calls_spent:
        b.spent = max(0, int(agent_calls_spent))
    return b


def _report_budget(run_ctx: dict, budget_state_out: dict | None) -> None:
    """把本段结束后的预算计数交还驱动层（持久化到 run 行）。"""
    b = run_ctx.get("agent_budget")
    if budget_state_out is not None and b is not None:
        budget_state_out["spent"] = int(b.spent)
        budget_state_out["limit"] = int(b.limit)


def _trimmed_traceback(exc: BaseException, max_chars: int = 4000) -> str:
    """Format ``exc``'s traceback, keeping only the tail when oversized.

    The tail frames are closest to the raise site and therefore the most
    useful for localization; the cap keeps run JSON / WS frames bounded.
    Reused by the API layer for driver-level failures (no engine events)."""
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    if len(tb) <= max_chars:
        return tb
    return "…[traceback trimmed — showing tail]…\n" + tb[-max_chars:]


def _recursion_limit(d: dict) -> int:
    """Explicit superstep budget for a workflow run (stability plan P2).

    langgraph's default (10007 in 1.2.9) is ample, but an explicit bound turns
    a pathological/infinite graph into a fast, attributable ``GraphRecursionError``
    instead of a near-unbounded burn, and makes the cap legible in one place.
    Budget ≈ 20 + 4·nodes + 3·Σ(loop.max_iters): each loop iteration consumes a
    head + body (+ extract) superstep, so 3 per iter is a safe upper bound.
    """
    nodes = d.get("nodes") or []
    node_count = len(nodes)
    loop_iters = 0
    for n in nodes:
        if isinstance(n, dict) and n.get("type") == "loop":
            try:
                loop_iters += max(0, int(n.get("max_iters") or 0))
            except (TypeError, ValueError):
                loop_iters += 100
    budget = 20 + 4 * node_count + 3 * loop_iters
    # Supervisor gates (design B §8.5): each gate adds its own superstep and a
    # retry decision adds a full node+gate cycle — 3 per gated node covers a
    # retry round on every gate simultaneously (retry_limit caps the rest).
    if isinstance(d.get("supervisor"), dict) and d["supervisor"].get("enabled"):
        budget += 3 * node_count
    return max(25, min(2000, budget))


# --------------------------------------------------------------------------- #
# Manual pause control channel (workflow-ux-redesign #14)
# --------------------------------------------------------------------------- #
# The API's POST /pause endpoint flags the LIVE run's run_ctx; the node wrapper
# (nodes/base.py) and the AgentNode tool-iteration boundary (nodes/builtin.py)
# check the flag via check_pause() and suspend via langgraph interrupt() — so
# the rewind/resume mechanics are identical to the human-node pause path and
# the checkpoint (persisted by FileCheckpointer) survives runtime restarts.
_RUN_CONTROLS: dict[str, dict] = {}  # run_id -> live run_ctx


def request_pause(run_id: str) -> bool:
    """Flag a RUNNING run to pause at the next safe boundary. Returns False
    when no live execution loop is registered for run_id (not started yet,
    already paused/finished, or the sidecar restarted)."""
    ctx = _RUN_CONTROLS.get(run_id)
    if ctx is None:
        return False
    ctx["pause_requested"] = True
    return True


def check_pause(run_ctx: dict, node_id: str) -> dict | None:
    """Suspend the graph if a manual pause was requested (one-shot: the flag is
    cleared before suspending so the re-executed node on resume does not
    re-pause). Emits an interrupt event with nature="manual" so the API/UI can
    tell it apart from a human question, then raises GraphInterrupt via
    langgraph interrupt(). No-op when no pause was requested.

    Replay after a manual-pause RESUME (design B P2): ``resume_workflow`` presets
    ``pause_requested + manual_resume`` so the re-executed node lands here again.
    This time ``interrupt()`` RETURNS the resume value instead of suspending
    (langgraph delivers resume values by interrupt call order — this is the
    first call in the re-executed task). Its ``context_patch`` is returned so
    the node wrapper (nodes/base.py) merges it into the state and the update —
    previously the value was dropped on the floor and「改 context 后继续」was a
    silent no-op."""
    if not run_ctx.get("pause_requested"):
        return None
    run_ctx.pop("pause_requested", None)
    if run_ctx.pop("manual_resume", None):
        value = interrupt({"kind": "manual", "node": node_id})
        if isinstance(value, dict) and isinstance(value.get("context_patch"), dict):
            return value["context_patch"]
        return None
    run_ctx["events"].append({
        "ts": time.time(),
        "run_id": run_ctx["run_id"],
        "node_id": node_id,
        "kind": "interrupt",
        "nature": "manual",
    })
    interrupt({"kind": "manual", "node": node_id})
    return None


@contextmanager
def _run_control(run_id: str, run_ctx: dict):
    """Register run_ctx so request_pause() can reach it; identity-guarded pop
    so a finishing generator never clobbers a successor run's entry."""
    _RUN_CONTROLS[run_id] = run_ctx
    try:
        yield
    finally:
        if _RUN_CONTROLS.get(run_id) is run_ctx:
            _RUN_CONTROLS.pop(run_id, None)


async def _drain(run_ctx: dict, ctr: dict):
    """Yield every event appended since the last drain (shared counter)."""
    evs = run_ctx["events"]
    while ctr["i"] < len(evs):
        yield evs[ctr["i"]]
        ctr["i"] += 1


def _append_run_error(run_ctx: dict, run_id: str, exc: BaseException) -> None:
    """Append the run-level ``error`` event + a paired ``node_exit(failed)``.

    R3 巡检 Q10-②：失败路径此前只发 error 事件，节点没有配对的
    node_exit——run driver 的 step 终态回写挂在 node_exit 上，缺了它失败
    节点永远停在「运行中」（API 层的 error 兜底只在 driver 路径存在，
    事件流本身不自洽：每个 node_enter 都应有 node_exit）。

    顺序约束：node_exit 必须排在 error **之后**。API 层的 error 分支先把
    run 标 failed；node_exit 随后到达时 update_step 只改 step。若顺序
    反过来，最后一个 step 的 failed 终态会把仍为 "running" 的 run 在
    update_step 里重算成 "done"，error 分支的 only_from=("running",
    "paused") 就再也写不进 failed 了。
    """
    run_ctx["events"].append({
        "run_id": run_id,
        "kind": "error",
        "error": f"{type(exc).__name__}: {exc}",
        # 结构化错误码（如 AgentArchivedRefused → AGENT_ARCHIVED），便于前端
        # 与日志按码识别；普通异常不带该字段。
        "code": getattr(exc, "code", None),
        # current_node is stamped by BaseNode.make_node (None → dropped by
        # append_event); traceback keeps error localization past the one-liner.
        "node_id": run_ctx.get("current_node"),
        "traceback": _trimmed_traceback(exc),
    })
    failed_node = run_ctx.get("current_node")
    if failed_node:
        run_ctx["events"].append({
            "ts": time.time(),
            "run_id": run_id,
            "node_id": failed_node,
            "kind": "node_exit",
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
        })


async def _pump_events(graph, input_, config: dict, run_ctx: dict, ctr: dict):
    """Consume the graph stream while yielding ``run_ctx['events']`` at ≤1s
    latency (design B P2 observability fix, 2026-09-25).

    Events used to be yielded only when astream produced a chunk — and one
    step node = ONE superstep, so during a multi-minute model call its
    node_enter/tool_call events sat in the buffer: the run JSON never flipped
    the step to running, nothing was pushed, and the observer looked dead
    (user-visible as「运行中的节点没有运行的标志」→ runs got cancelled as
    stuck). This pump drains the buffer on a 1s beat between chunks.

    ``asyncio.wait(..., timeout)`` is used deliberately: it does NOT cancel
    the pending ``__anext__`` (a cancelled __anext__ can kill the underlying
    astream generator). Raises whatever the stream raises; callers keep their
    existing error handling. ``ctr`` is the shared yield counter the caller's
    post-loop drains also use."""
    aiter = graph.astream(input_, config=config, stream_mode=["updates"]).__aiter__()
    task: asyncio.Task | None = None
    while True:
        async for ev in _drain(run_ctx, ctr):
            yield ev
        if task is None:
            task = asyncio.ensure_future(aiter.__anext__())
        done, _pending = await asyncio.wait({task}, timeout=1.0)
        if not done:
            continue  # mid-step: drain again on the next beat
        try:
            task.result()
        except StopAsyncIteration:
            return  # stream exhausted; the buffer was drained above
        task = None  # chunk consumed — loop drains whatever it appended


async def run_workflow(
    dsl: dict,
    *,
    run_id: str,
    model,
    tools: list,
    context_override: dict | None = None,
    project_slug: str = "default",
    usage_attr: dict | None = None,
    transcript_session: str | None = None,
    result_cache: Any = None,
    max_agent_calls: int | None = None,
    budget_state_out: dict | None = None,
) -> AsyncIterator[dict]:
    d = wf_dsl.normalize_dsl(dsl)
    initial = dict((d.get("context") or {}).get("initial") or {})
    if context_override:
        initial.update(context_override)
    # usage_attr (provider/model/session/run attribution) is read by the LLM
    # nodes when they record per-call usage into the global usage log
    # (source=workflow, usage-stats-design §3.6).
    run_ctx: dict[str, Any] = {
        "run_id": run_id,
        "events": [],
        "usage_attr": dict(usage_attr or {}),
        # Replayable-transcript session (transcript.py): agent steps mirror
        # their full dialogue here so workflow runs read like scheduled tasks.
        "transcript_session": transcript_session,
        "project_slug": project_slug,
        # Cross-run result cache (result_cache.py): None = disabled (resume /
        # retry_from_checkpoint never set it — the checkpoint is authoritative).
        "result_cache": result_cache,
        # LLM 调用预算(odw-comparison P1-③):agent/llm 每次尝试 spend 一次,
        # 超限 BudgetExceeded 硬失败(不被 retry 吃掉)。limit=0 不设限。
        # 合成优先级:run 参数 > DSL budget.maxAgentCalls > 全局设置。
        "agent_budget": _make_agent_budget(d, max_agent_calls),
    }
    ctr = {"i": 0}
    with _run_control(run_id, run_ctx):
        graph = wf_compiler.compile_workflow(
            d, model, tools, run_ctx, checkpointer=FileCheckpointer(project_slug, surface_pending_writes=True)
        )

        state = {
            "context": initial,
            "context_meta": {k: "initial" for k in initial},
            "results": {},
            "loop_iters": {},
            "loop_vars": {},
            "events": [],
            "inputs": {},
            "outputs": {},
        }
        config = {"configurable": {"thread_id": run_id}, "recursion_limit": _recursion_limit(d)}
        try:
            async for ev in _pump_events(graph, state, config, run_ctx, ctr):
                yield ev
            _report_budget(run_ctx, budget_state_out)
        except Exception as exc:  # surface graph/step failures as an event, don't crash
            _report_budget(run_ctx, budget_state_out)
            _append_run_error(run_ctx, run_id, exc)
            async for ev in _drain(run_ctx, ctr):
                yield ev
            return
        # flush anything appended by the last node
        async for ev in _drain(run_ctx, ctr):
            yield ev
        # Defence in depth: workflow_* tools are now stripped from steps, but if the
        # graph is nonetheless paused on an interrupt, astream ends *normally* while
        # the step is incomplete — report an error instead of falsely marking the run
        # done (which would lose the step's output with no resume path).
        paused = False
        try:
            snap = await graph.aget_state(config)
            paused = bool(getattr(snap, "next", None)) or any(
                getattr(t, "interrupts", None) for t in (getattr(snap, "tasks", ()) or ())
            )
        except Exception:
            paused = False
        if paused:
            # A human/manual/supervisor interrupt suspended the graph — this is a
            # *pause*, not an error. The checkpoint is persisted; resume via
            # resume_workflow().
            ev = {"run_id": run_id, "kind": "paused"}
            run_ctx["events"].append(ev)
            yield ev
            return
        yield {"run_id": run_id, "kind": "done"}


async def run_state(run_id: str, dsl: dict, model, tools: list, project_slug: str = "default"):
    """Introspect whether a run is currently paused at an interrupt (for UI/status)."""
    d = wf_dsl.normalize_dsl(dsl)
    run_ctx: dict[str, Any] = {"run_id": run_id, "events": []}
    graph = wf_compiler.compile_workflow(d, model, tools, run_ctx, checkpointer=FileCheckpointer(project_slug, surface_pending_writes=True))
    config = {"configurable": {"thread_id": run_id}}
    try:
        snap = await graph.aget_state(config)
    except Exception:
        return {"paused": False}
    paused = bool(getattr(snap, "next", None)) or any(
        getattr(t, "interrupts", None) for t in (getattr(snap, "tasks", ()) or ())
    )
    return {"paused": paused, "next": list(getattr(snap, "next", ()) or ())}


async def resume_workflow(
    dsl: dict,
    *,
    run_id: str,
    model,
    tools: list,
    resume_value: dict,
    project_slug: str = "default",
    usage_attr: dict | None = None,
    resume_nature: str | None = None,
    transcript_session: str | None = None,
    # Issue #7: 续跑段继承原 run 的预算与跨段已用量（整个逻辑 run 累计语义）。
    max_agent_calls: int | None = None,
    agent_calls_spent: int = 0,
    budget_state_out: dict | None = None,
) -> AsyncIterator[dict]:
    """Continue a paused run by resuming the persisted interrupt on its thread.

    ``resume_nature``: set by the driver when the pending interrupt is NOT
    self-reported by a node (manual pause, workflow-ux-redesign #14). The
    interrupted node re-executes from scratch and this time skips its
    interrupt() call, so nothing would emit the resume event HumanNode would —
    the engine emits it here instead (``nature`` marks it so the API layer does
    not flip the re-executing step to "done")."""
    d = wf_dsl.normalize_dsl(dsl)
    run_ctx: dict[str, Any] = {
        "run_id": run_id,
        "events": [],
        "usage_attr": dict(usage_attr or {}),
        # Transcript mirroring continues on the SAME session pinned on the run
        # row (drivers read run.transcript_session) — without it every step
        # after a resume silently stopped appearing in the replay session.
        "transcript_session": transcript_session,
        # Issue #7: 续跑段接续原 run 预算（跨段累计），不再从 0 重开。
        "agent_budget": _make_agent_budget(d, max_agent_calls, agent_calls_spent),
    }
    ctr = {"i": 0}
    with _run_control(run_id, run_ctx):
        graph = wf_compiler.compile_workflow(d, model, tools, run_ctx, checkpointer=FileCheckpointer(project_slug, surface_pending_writes=True))
        config = {"configurable": {"thread_id": run_id}, "recursion_limit": _recursion_limit(d)}
        if resume_nature:
            pending_node = None
            try:
                snap = await graph.aget_state(config)
                pending_node = next(iter(getattr(snap, "next", ()) or ()), None)
            except Exception:
                pass
            run_ctx["events"].append({
                "ts": time.time(),
                "run_id": run_id,
                "node_id": pending_node,
                "kind": "resume",
                "nature": resume_nature,
            })
            if resume_nature == "manual":
                # Route the re-executed node through check_pause's REPLAY branch
                # so the resume value (context_patch) is consumed instead of
                # dropped — see check_pause.
                run_ctx["pause_requested"] = True
                run_ctx["manual_resume"] = True
        try:
            async for ev in _pump_events(graph, Command(resume=resume_value), config, run_ctx, ctr):
                yield ev
            _report_budget(run_ctx, budget_state_out)
        except Exception as exc:
            _report_budget(run_ctx, budget_state_out)
            _append_run_error(run_ctx, run_id, exc)
            async for ev in _drain(run_ctx, ctr):
                yield ev
            return
        async for ev in _drain(run_ctx, ctr):
            yield ev
        # After resuming, the graph may reach another interrupt (pause again) or finish.
        paused = (await run_state(run_id, d, model, tools, project_slug))["paused"]
        if paused:
            yield {"run_id": run_id, "kind": "paused"}
        else:
            yield {"run_id": run_id, "kind": "done"}


async def continue_workflow(
    dsl: dict,
    *,
    run_id: str,
    model,
    tools: list,
    project_slug: str = "default",
    usage_attr: dict | None = None,
    result_cache: Any = None,
    transcript_session: str | None = None,
    # Issue #7: retry-from-checkpoint 段同样继承原 run 预算（跨段累计）。
    max_agent_calls: int | None = None,
    agent_calls_spent: int = 0,
    budget_state_out: dict | None = None,
) -> AsyncIterator[dict]:
    """Retry-from-failure (workflow-ux-redesign P2): stream the graph with
    input=None on the run's thread so LangGraph re-executes the pending node
    from the last committed superstep instead of re-running the whole graph.

    The caller copies the source run's checkpoint file under this run's id
    before starting; if the checkpoint is missing/empty the graph has nothing
    to continue and this yields an error event."""
    d = wf_dsl.normalize_dsl(dsl)
    run_ctx: dict[str, Any] = {"run_id": run_id, "events": [], "usage_attr": dict(usage_attr or {}),
                               "result_cache": result_cache,
                               # same-session transcript continuation as resume_workflow
                               "transcript_session": transcript_session,
                               # Issue #7: 续跑段接续原 run 预算（跨段累计）。
                               "agent_budget": _make_agent_budget(d, max_agent_calls, agent_calls_spent)}
    ctr = {"i": 0}
    with _run_control(run_id, run_ctx):
        graph = wf_compiler.compile_workflow(d, model, tools, run_ctx, checkpointer=FileCheckpointer(project_slug, surface_pending_writes=True))
        config = {"configurable": {"thread_id": run_id}, "recursion_limit": _recursion_limit(d)}
        try:
            snap = await graph.aget_state(config)
            has_state = snap is not None and (
                bool(getattr(snap, "next", None))
                or bool((getattr(snap, "values", None) or {}))
            )
        except Exception:
            has_state = False
        if not has_state:
            yield {
                "run_id": run_id,
                "kind": "error",
                "error": "no resumable checkpoint for this run (retry from the start instead)",
                "node_id": None,
            }
            return
        try:
            async for ev in _pump_events(graph, None, config, run_ctx, ctr):
                yield ev
            _report_budget(run_ctx, budget_state_out)
        except Exception as exc:
            _report_budget(run_ctx, budget_state_out)
            _append_run_error(run_ctx, run_id, exc)
            async for ev in _drain(run_ctx, ctr):
                yield ev
            return
        async for ev in _drain(run_ctx, ctr):
            yield ev
        paused = (await run_state(run_id, d, model, tools, project_slug))["paused"]
        if paused:
            yield {"run_id": run_id, "kind": "paused"}
        else:
            yield {"run_id": run_id, "kind": "done"}
