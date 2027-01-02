"""Main LangGraph: START → agent → permission → tools → agent (loop).

One compiled graph per session carries the UNION toolset. The per-turn
agent (state['agent_id']) selects: the persona system prompt, the tool
subset bound to the model, and the tools_allow enforcement in the
permission node. The system prompt is rebuilt every turn and is NOT
persisted into the checkpoint, so switching agents mid-session (manual
"Ask X" routing) takes effect on the very next turn while the message
history stays shared across agents in the same conversation.
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import time
import uuid
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import Literal
from xml.sax.saxutils import escape as _xml_escape

from anyio import ClosedResourceError
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphBubbleUp
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.prebuilt.tool_node import ToolInvocationError
from langgraph.types import Command, interrupt

from . import agents as agents_reg
from . import jsonx, settings_store, tool_disclosure as disclosure
from . import model_timing
from .hooks import prepare
from . import cua_wait
from .cua_access import Blocked as AccessBlocked
from .permission.evaluate import evaluate_tool_call
from .checkpointer import FileCheckpointer
from .code_mode import contract as cm
from .graph_messages import (
    IMAGE_KEEP_TURNS,
    STEER_HEAD,
    _annotate_turn_tools,
    _is_image_block,
    _latest_human_text,
    _steer_wrapped_text,
    _wrap_steered_for_model,
    collect_turn_images,
    is_midturn_injected,
    strip_old_images,
    strip_tool_code_markers,
    strip_tool_image_markers,
    text_of_content,
)
from .graph_models import (
    _CACHE_MARK,
    CACHE_TAIL_MARKS,
    _is_anthropic_model,
    _is_rate_limit_error,
    _is_stream_chunk_timeout,
    _llm_call_meta,
    _llm_usage_of,
    _mark_cache_tail,
    _system_message,
    _with_cache_mark,
    is_retryable_error,
)
from .graph_prompts import (
    _LAZY_TOOL_PREFIXES,
    _allowed_tool_names,
    _format_bound_workflow,
    _read_global_memory,
    build_agent_system_prompt,
    build_stable_system,
    build_turn_context,
    tool_allowed,
)
from .lang import response_lang_directive, t
from .mcp.registry import MCPToolTimeoutError
from .model_history import stamp_model_origin
from .permission.policy import PermissionPolicy, is_bypass_permissions
from .server_shared import _SESSIONS, _TURN_IMAGE_BASELINE, steer_drain, steer_messages
from .reasoning_mode import persistent_chat, record_response
from .service_tier import request_options
from .skills.policy import sticky_ref_of, sticky_skill_allowed
from .state import AgentState
from .tokens import estimate_messages_tokens
from .tools.artifact_tools import ALL_ARTIFACT_TOOLS
from .tools.ask_tools import build_ask_tools
from .tools.builtin import build_builtin_tools
from .tools.image_tools import IMAGE_TOOL_NAME, build_image_tools
from .tools.tasks import build_task_tools
from .tools.document_tools import ALL_DOCUMENT_TOOLS
from .tools.render_tools import attach_ref, infer_missing_widget_kind, render_widget
from .tools.skill_tools import build_skill_tools
from .tools.workflow_tools import (
    ALL_WORKFLOW_DEV_TOOLS,
    ALL_WORKFLOW_TOOLS,
)
from .tool_offload import base_dir as offload_base_dir
from .tool_offload import truncate as offload_truncate
from .tools import read_snapshot
from .tools.action_evidence import REJECTED
from .truncation import truncate_tool_content
from .world_state import SessionCtx, WorldState, context_settings

from .graph_shared import (  # noqa: F401  (re-export: helpers moved out, callers import from graph)
    BLOCK_PREFIX,
    _EMPTY_REPLY_MAX_NUDGES,
    _EMPTY_REPLY_NUDGE,
    _approval_request,
    _blocked_tool_msg,
    _calling_message,
    _disclosed_state,
    _disclosure_blocked_batch,
    _disclosure_call_error,
    _disclosure_catalog,
    _observe_permission_denial,
    _permission_context,
    _relay_tool_for_session,
    _resolve_agent,
    _skill_extra_allow,
    _takeover_content,
    _turn_agent_id,
)
from .graph_agent import agent_node_factory as _agent_node_factory_impl
from .graph_tools_node import (
    _tool_error_reply,  # noqa: F401  (re-export: api/stream/side_question.py)
    _tools_node_factory as _tools_node_factory_impl,
)
from .graph_code_mode import (  # noqa: F401  (re-export: code-mode nodes)
    _CodeModeAuthority,
    _code_mode_batch_nodes,
    _code_mode_result,
    _drive_code_mode_call,
)
from .graph_observer import (  # noqa: F401  (re-export: toolset observers)
    _project_observer,
    _server_web_search_active,
)

_log = logging.getLogger(__name__)
# Rate-limit backoff(2026-10-16,office-bench run4/5):429 类错误不该杀死
# turn——SDK/代理侧重试耗尽后异常仍会冒到 agent_node,这里再兜一层指数
# 退避,把「限流即失败」变成「限流即变慢」。
_RATE_LIMIT_MAX_WAITS = 5
_RATE_LIMIT_WAIT_S = 30.0  # 30/60/120/240/480s,共 ~15 分钟
# 流中途停顿(chunk 看门狗)重试:历史不变重发,服务端重新生成该轮;≤2 次、
# 60/120s 线性退避——比限流更克制,避免对真死连接白等三轮长退避(见
# graph_models._is_stream_chunk_timeout 的 2026-10-31 实录)。首等 60s
# 是用户决策(2026-11-18 更正:保持既有体感,不缩短),测试钉住常量。
_STREAM_STALL_MAX_RETRIES = 2
_STREAM_STALL_WAIT_S = 60.0

# T3 — LLM 请求级可观测事件（llm.request / llm.response）的字段白名单。
# graph 层造帧、engine 层翻译下发时共用同一份清单：只允许计数与元数据，
# prompt 正文/密钥在两层都进不了事件（第二道防线在 engine 的 custom 分支）。
_LLM_EVENT_FIELDS = (
    "req_id", "model", "provider", "messages_count",
    "attempt", "elapsed_ms", "usage", "ok", "error",
)


def _emit_llm_event(kind, req_id, attempt, meta, *, t0=None, result=None, exc=None):
    """T3：经既有 custom 流总线发一帧 LLM 请求级元数据（ginno_llm_event）。

    与 ginno_model_error / ginno_tool_heartbeat 同一通道（get_stream_writer）：
    engine 的 stream_mode 已含 "custom"，custom 分支把它翻译成 llm.request /
    llm.response 经 emit/safe_send 下发——远端节点的事件汇自动拿到，无需
    额外管线。writer 不可用（非图上下文/旧 langgraph）时退化 no-op。
    整个助手吞掉一切异常：可观测性绝不影响主 turn。error 只带异常**类型
    名**，不带消息文本（可能含 prompt 片段/密钥）。
    """
    try:
        from langgraph.config import get_stream_writer

        writer = get_stream_writer()
        if writer is None:
            return
        data = {"kind": kind, "req_id": req_id, "attempt": attempt, **(meta or {})}
        if t0 is not None:
            data["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        if kind == "response":
            data["ok"] = exc is None
            if exc is not None:
                data["error"] = type(exc).__name__
            else:
                usage = _llm_usage_of(result)
                if usage is not None:
                    data["usage"] = usage
        writer({"ginno_llm_event": data})
    except Exception:  # noqa: BLE001 — 埋点失败绝不影响主 turn
        pass


async def _ainvoke_rate_limited(
    bound, msgs, *, turn_service_tier=None, timing_key=None, instinct_ctx: dict | None = None,
):
    """Invoke with rate-limit / stream-stall back-off (see the inner function).

    ``timing_key`` (a session id) turns on the latency side channel
    (``model_timing``): one entry per logical request, dropped when the whole
    request fails because no AIMessage will pair with it. Without a key the
    call is passed straight through — no state, no cost.
    """
    if not timing_key:
        return await _ainvoke_rate_limited_inner(bound, msgs, turn_service_tier=turn_service_tier)
    model_timing.begin(timing_key)
    try:
        return await _ainvoke_rate_limited_inner(
            bound, msgs, turn_service_tier=turn_service_tier, timing_key=timing_key,
            instinct_ctx=instinct_ctx,
        )
    except BaseException:
        model_timing.abandon(timing_key)
        raise


def _request_message(msg):
    """Detach mutable provider inputs. Large text/bytes remain shared."""
    if not isinstance(msg, (AIMessage, HumanMessage, SystemMessage, ToolMessage)):
        return deepcopy(msg)
    view = msg.model_copy()
    for key, value in vars(msg).items():
        if type(value) not in (str, bytes, int, float, bool, type(None)):
            view.__dict__[key] = value.copy() if type(value) in (dict, list) and not value else deepcopy(value)
    if msg.model_extra:
        view.__pydantic_extra__ = deepcopy(msg.model_extra)
    return view


async def _ainvoke_rate_limited_inner(
    bound, msgs, *, turn_service_tier=None, timing_key=None, instinct_ctx: dict | None = None,
):
    waited = 0
    stalled = 0
    _instinct_retry: dict | None = None  # instincts L1：记录退避形态，成功后捕获
    # T3 可观测埋点：req_id 在同一次逻辑请求的多次重试间保持稳定，attempt
    # 每次物理尝试递增；前端按 (req_id, attempt) 配对 request/response。
    # 元数据提取失败退化为空——不影响调用本身。
    try:
        _obs_req_id = uuid.uuid4().hex
    except Exception:  # noqa: BLE001
        _obs_req_id = ""
    try:
        _obs_meta = _llm_call_meta(bound, msgs)
    except Exception:  # noqa: BLE001
        _obs_meta = {}
    _obs_attempt = 0
    persistent_sid = (getattr(bound, "kwargs", {}) or {}).get("ginno_persistent_session")
    while True:
        _obs_attempt += 1
        _obs_t0 = time.monotonic()
        if timing_key:
            model_timing.attempt_start(timing_key)
        _emit_llm_event("request", _obs_req_id, _obs_attempt, _obs_meta)
        try:
            from .browser.activity import take

            if timing_key and (notice := take(timing_key)):
                request_msgs = [*msgs, HumanMessage(content=notice)]
            else:
                request_msgs = msgs
            request_msgs = [_request_message(m) for m in request_msgs]
            result = await bound.ainvoke(request_msgs, **request_options(bound, turn_service_tier))
            if timing_key:
                model_timing.attempt_end(timing_key)
            stamp_model_origin(bound, result)
            if persistent_sid:
                record_response(result, persistent_sid)
            _emit_llm_event(
                "response", _obs_req_id, _obs_attempt, _obs_meta,
                t0=_obs_t0, result=result,
            )
            # instincts L1 捕获（docs/instincts-design.md §5）：重试自救成功
            # 事件（曾退避后成功）——观察失败绝不影响主 turn。
            if _instinct_retry is not None:
                try:
                    from .instincts import observe as _instinct_observe

                    # P12：所有者取调用方传入的受信执行上下文（turn 的 agent_id）；
                    # 没有身份的 retry 事件在 observe 入口即丢弃。
                    _rcfg = instinct_ctx or {}
                    _instinct_observe(
                        {
                            "type": "retry_recovered",
                            "retry_kind": _instinct_retry.get("kind"),
                            "attempts": _instinct_retry.get("attempts"),
                            "tool": "llm",
                            "args_repr": "",
                            "static": False,
                            "agent_id": str(_rcfg.get("agent_id") or ""),
                            "session": str(_rcfg.get("session_id") or persistent_sid or ""),
                            "project": "",
                            "turn": str(_rcfg.get("turn_id") or ""),
                        }
                    )
                except Exception:
                    pass
            return result
        except Exception as exc:  # noqa: BLE001 — 只吞限流,其余照抛
            # T3：失败尝试也发 response（ok=False + 异常类型名），重试的每
            # 一次 attempt 都可见；发完再走既有退避/上抛判定，语义不变。
            _emit_llm_event(
                "response", _obs_req_id, _obs_attempt, _obs_meta,
                t0=_obs_t0, exc=exc,
            )
            if persistent_sid and (
                getattr(exc, "status_code", None) in (400, 404, 422) or isinstance(exc, ValueError)
            ):
                raise ValueError(
                    f"持续推理失败，请确认网关支持 Responses persistent、clock 和响应续接，或切回标准模式。{exc}"
                ) from exc
            if _is_stream_chunk_timeout(exc):
                # 停顿重试（2026-11-18 去重修复）：这里曾有两个重复的
                # `if _is_stream_chunk_timeout(exc):` 块——每次异常 stalled
                # 被双倍 +1（0→2），首等退避变 WAIT_S×2、第 2 次停顿即触
                # 顶 raise（名义重试 2 次实际仅 1 次）。合并为单块后恢复
                # 「初次 + 2 次重试、线性退避 60/120s」的设计语义。
                if stalled >= _STREAM_STALL_MAX_RETRIES:
                    raise
                stalled += 1
                _instinct_retry = {"kind": "stream_stall", "attempts": stalled}
                delay = _STREAM_STALL_WAIT_S * stalled
                _log.warning(
                    "stream_stall_retry wait=%.0fs attempt=%d/%d err=%.200s",
                    delay, stalled, _STREAM_STALL_MAX_RETRIES, exc,
                )
                if timing_key:
                    model_timing.add_wait(timing_key, delay)
                await asyncio.sleep(delay)
                continue
            if waited >= _RATE_LIMIT_MAX_WAITS or not _is_rate_limit_error(exc):
                raise
            delay = _RATE_LIMIT_WAIT_S * (2 ** waited)
            waited += 1
            _instinct_retry = {"kind": "rate_limited", "attempts": waited}
            _log.warning(
                "rate_limited_backoff wait=%.0fs attempt=%d/%d err=%.200s",
                delay, waited, _RATE_LIMIT_MAX_WAITS, exc,
            )
            # 每轮等待把 provider 原始错误全文透传前端（同心跳的 custom 通道，
            # e48be8a3 实录：静默退避让「套餐无权限」看起来像卡死）。用户
            # 看着原始错误决定要不要 ⏹ 中断换模型。writer 不可用时退化静默。
            try:
                from langgraph.config import get_stream_writer

                writer = get_stream_writer()
                if writer is not None:
                    writer(
                        {
                            "ginno_model_error": {
                                "error": f"{type(exc).__name__}: {exc}"[:500],
                                "wait_s": delay,
                                "attempt": waited,
                                "max": _RATE_LIMIT_MAX_WAITS,
                            }
                        }
                    )
            except Exception:  # noqa: BLE001 — 透传失败不影响退避本身
                pass
            if timing_key:
                model_timing.add_wait(timing_key, delay)
            await asyncio.sleep(delay)


async def _permission_wait(state: AgentState, config=None):
    # This node may replay on resume. Policy, PreToolUse and target capture must not.
    for tc in state["pending_tool_calls"]:
        if tc.get("id") not in state["approval_scopes"]:
            continue
        answer = interrupt(_approval_request(tc["name"], tc["args"], state["approval_scopes"][tc["id"]]))
        if not isinstance(answer, dict) or answer.get("decision") != "allow":
            _observe_permission_denial(config, tc["name"], tc["args"])
            return _disclosure_blocked_batch(state["pending_tool_calls"], "user denied", _turn_agent_id(state, config))
    return Command(goto="tools")


def permission_node_factory(policy: PermissionPolicy, hook_dispatcher, all_tools, catalog=None):
    async def permission_node(state: AgentState, config=None) -> Command:
        snapshot = _disclosed_state(state, config)
        deferred = catalog is not None and snapshot is not None and snapshot["mode"] == "deferred"
        context = _permission_context(state, config, PermissionPolicy.from_settings() if catalog else policy, hook_dispatcher)
        aid = _turn_agent_id(state, config)
        pending = deepcopy(state.get("pending_tool_calls") or [])
        if deferred:
            names = {tc.get("name", "") for tc in pending}
            if (len(pending) > 1
                    and names & {disclosure.SEARCH, "ask_user", "workflow_propose_edit", "prepare_delegated_chat"}
                    and names != {disclosure.SEARCH}):
                return _disclosure_blocked_batch(pending, "Call search or an interactive tool separately.", aid)
            candidates = [tool for tool in all_tools if tool.name in names]
            if "relay_answer" in names and (relay := _relay_tool_for_session(context["thread_id"], execution=True)) is not None:
                candidates.append(relay)
            entries = _disclosure_catalog(catalog, candidates, state, config, agent=context["agent"], extra=context["extra"])
            for tc in pending:
                if reason := _disclosure_call_error(tc.get("name", ""), entries, snapshot):
                    return _disclosure_blocked_batch(pending, reason, aid)
            if names == {disclosure.SEARCH}:
                return Command(goto="tools")
        ai_msg = _calling_message(state)
        changed = False
        stamps, approvals = {}, {}
        browser_calls = []
        physical_batch = any(
            cua_wait.candidate(tc.get("name")) or prepare.covered(tc.get("name"), tc.get("args") or {})
            for tc in pending
        )
        extra_msgs = []
        for tc in list(pending):
            name = tc.get("name", "")
            args = tc.get("args", {})
            call_id = tc.get("id")
            editable = bool(ai_msg is not None and call_id)
            sid = context["thread_id"]
            stamp = prepare.authority(sid, hook_dispatcher) if prepare.covered(name, args) else None
            result = await evaluate_tool_call(name, args, **context, can_takeover=editable)
            reason = result.reason if result.decision == "deny" else None
            # Resolve resource access before parking even for an ask-policy read.
            # Otherwise the user sees two approvals and cannot grant while parked.
            scoped = prepare.needs_scope(name, result.args, result.decision)
            if result.decision == "ask":
                if physical_batch or scoped:
                    approvals[call_id] = None
                else:
                    answer = interrupt({"kind": "permission_request", "tool": name, "args": result.args})
                    if not isinstance(answer, dict) or answer.get("decision") != "allow":
                        _observe_permission_denial(config, name, result.args)
                        reason = "user denied"
            if result.decision in ("ask", "allow") and cua_wait.candidate(name) and cua_wait.eligible(sid):
                stamps[call_id] = stamp or prepare.authority(sid, hook_dispatcher)
                browser_calls.append({**tc, "args": result.args})
            elif result.decision in ("ask", "allow") and scoped:
                stamps[call_id] = stamp or prepare.authority(sid, hook_dispatcher)
                if result.decision == "ask":
                    try:
                        cwd = getattr(all_tools, "primary_path", None) or state.get("workspace") or "."
                        approvals[call_id] = await prepare.admission(sid, name, result.args, cwd)
                    except AccessBlocked as exc:
                        return _disclosure_blocked_batch(pending, str(exc), aid, REJECTED.rejection(exc))
                    except Exception:
                        return _disclosure_blocked_batch(pending, str(prepare.Veto("PREPARE_UNAVAILABLE")), aid,
                                                         REJECTED.with_reason("PREPARE_UNAVAILABLE"))
            if reason is not None:
                if deferred:
                    return _disclosure_blocked_batch(pending, reason, aid)
                return Command(goto="agent", update={"messages": [
                    _blocked_tool_msg(tc, name, f"{BLOCK_PREFIX}{name}] {reason}", aid)
                ]})
            if result.decision == "takeover":
                extra_msgs.append(ToolMessage(
                    content=_takeover_content(result.value), tool_call_id=call_id,
                    name=name, status="error" if result.is_error else "success",
                ))
                pending = [p for p in pending if p.get("id") != call_id]
                ai_msg = ai_msg.model_copy(update={"tool_calls": [
                    c for c in ai_msg.tool_calls if c.get("id") != call_id
                ]})
                changed = True
            elif editable and result.args != args:
                pending = [{**p, "args": deepcopy(result.args)} if p.get("id") == call_id else p for p in pending]
                ai_msg = ai_msg.model_copy(update={"tool_calls": [
                    {**c, "args": result.args} if c.get("id") == call_id else c for c in ai_msg.tool_calls
                ]})
                changed = True
            if result.injection is not None:
                extra_msgs.append(result.injection)
        wait_id = None
        if browser_calls:
            ids = [tc.get("id") for tc in pending]
            if not all(ids) or len(set(ids)) != len(ids):
                return _disclosure_blocked_batch(pending, "CUA_IDENTITY_UNAVAILABLE", aid)
            try:
                wait_id = await cua_wait.capture(sid, browser_calls, stamps, approvals, hook_dispatcher)
            except AccessBlocked as exc:
                return _disclosure_blocked_batch(pending, str(exc), aid, REJECTED.rejection(exc))
            except Exception:
                return _disclosure_blocked_batch(pending, "CUA_IDENTITY_UNAVAILABLE", aid,
                                                 REJECTED.with_reason("CUA_IDENTITY_UNAVAILABLE"))
        if changed or extra_msgs or stamps or approvals:
            return Command(
                goto="cua_wait" if wait_id else "permission_wait" if approvals else ("tools" if pending else "agent"),
                update={
                    "messages": ([ai_msg] if changed else []) + extra_msgs, "pending_tool_calls": pending,
                    "dispatch_stamps": stamps, "approval_scopes": approvals, "cua_wait_id": wait_id, "cua_scopes": {},
                },
            )
        return Command(goto="tools")

    return permission_node


def route_after_agent(state: AgentState) -> Literal["permission", "__end__"]:
    return "permission" if state.get("pending_tool_calls") else END


def _route_after_code_mode_agent(state: AgentState) -> str:
    if state.get("pending_tool_calls") and cm.native_call_ids(_calling_message(state)):
        return "code_mode_batch"
    return route_after_agent(state)


class _SessionTools(list):
    def __init__(self, tools, patterns, context_dirs, primary_path, load_shell_env):
        super().__init__(tools)
        self.patterns = tuple(patterns)
        self.context_dirs = [dict(row) for row in (context_dirs or [])]
        self.primary_path = primary_path or ""
        self.load_shell_env = load_shell_env


def build_all_tools(
    mcp_tools: list | None = None,
    workspace: str | None = None,
    project_slug: str | None = None,
    session_id: str | None = None,
    context_dirs: list[dict] | None = None,
    primary_path: str | None = None,
    subagent_depth: int | None = None,
    restrict_tools: list[str] | None = None,
    skill_dirs: list[str] | None = None,
    *,
    include_browser: bool = True,
    memory_mode: str = "native",
    agent_id: str | None = None,
) -> list:
    """The union toolset shared by the main chat graph and the workflow engine.

    ``agent_id`` anchors the skill tools (use_skill / list_skills) to the
    session's agent so they resolve the same skill policy as the index, the
    slash menu and sticky activation (agent-product-review v1.3 §5). Callers
    without an agent (listing endpoints) keep the legacy unscoped behaviour.

    ``workspace`` / ``project_slug`` are bound into the file and skill tools
    at construction (plan F1) — sessions pass their own values; callers
    without a session context (workflow runs, listing endpoints) pass none
    and those tools keep the process-cwd fallback.

    ``session_id`` (with ``project_slug``) additionally binds the per-session
    goal tools (goal-design.md §4.2) and the subagent tools; callers without a
    session omit them.

    ``subagent_depth`` is THIS session's subagent depth (None = main
    conversation). At depth >= 2 ``spawn_subagent`` is structurally absent
    (subagent-design.md §4.2) — the cap is the toolset, not a runtime error.

    ``context_dirs`` / ``primary_path`` bind the session's mounted context
    folders into the builtin file/shell tools (context-folders-design.md).

    ``restrict_tools`` (P3 contract 1): fnmatch patterns a matched subagent
    type imposes on top of the parent persona's tools_allow — filtered from
    the BOUND toolset here (the persona filter itself keeps running at
    request time in agent_node/permission_node), so a restricted child never
    binds, advertises, or can reach the excluded tools at all.
    """
    from .exec_access import MOUNT_KEY
    from .session_meta import load_session_env

    dispatch_mount = next((d[MOUNT_KEY] for d in (context_dirs or []) if MOUNT_KEY in d), None)
    if dispatch_mount is not None:
        tools = build_builtin_tools(workspace, context_dirs=context_dirs, primary_path=primary_path,
                                    session_id=session_id)
        if dispatch_mount["access"] == "ro":
            tools = [tool for tool in tools if tool.name != "bash"]
        tools += build_ask_tools(project_slug, session_id)
        return _SessionTools(tools, [tool.name for tool in tools], context_dirs, primary_path, None)

    from .delegated_chat.owner_tool import build_owner_tools
    from .tools.a2a_tools import build_a2a_tools
    from .desktop_cua import tools as desktop_tools
    from .tools.browser_tools import build_browser_tools
    from .tools.code_mode_tools import build_code_mode_tools
    from .tools.external_agent import build_external_agent_tools
    from .tools.goal_tools import build_goal_tools
    from .tools.memory_tools import build_memory_tools
    from .tools.mod_tools import build_mod_tools
    from .tools.plan_tools import build_plan_tools
    from .tools.subagent import build_subagent_tools
    from .tools.team import build_team_tools
    from .worker_bus.tools import build_worker_tools
    from .tools.web_tools import build_web_tools

    # Anthropic-protocol providers may search on the gateway itself (the
    # server-side web_search tool bound in models.py). Leave Gin's own
    # web_search unbound then: the public engines it scrapes are unreachable on
    # networks that need the gateway's search in the first place, and offering
    # both just makes the model search twice and fail once.
    web_tools = [] if _server_web_search_active() else build_web_tools(session_id)
    goal_tools = (
        build_goal_tools(project_slug, session_id)
        if (project_slug and session_id)
        else []
    )
    load_shell_env = partial(load_session_env, project_slug, session_id) if project_slug and session_id else None
    tools = (
        build_builtin_tools(
            workspace,
            context_dirs=context_dirs,
            primary_path=primary_path,
            observe_path=_project_observer(project_slug, session_id),
            session_id=session_id,
            load_shell_env=load_shell_env,
        )
        # bg_* 后台任务工具（background-tasks-design.md §4）：与文件/shell
        # 工具同 workspace/挂载绑定；session_id 是完成注入的 origin。
        + build_task_tools(
            workspace,
            context_dirs=context_dirs,
            primary_path=primary_path,
            session_id=session_id,
        )
        + build_skill_tools(project_slug, session_id, primary_path,
                            skill_dirs=skill_dirs,
                            skill_access_roots=tuple([d["path"] for d in (context_dirs or []) if d.get("path") and not d.get("missing")] + ([workspace] if workspace else [])),
                            agent_id=agent_id)
        # Code Mode repl（code-mode-design.md，原型 opt-in env GINNO_CODE_MODE=1）：
        # 默认 [] 不影响生产；启用后 agent 可一步编排多工具、return-only。
        + build_code_mode_tools(
            workspace, context_dirs=context_dirs, primary_path=primary_path, load_shell_env=load_shell_env,
            session_id=session_id,
        )
        # [] without a session_id (workflow engine / listing endpoints): no
        # socket to answer over, and a workflow has its own `human` node.
        + build_ask_tools(project_slug, session_id)
        + build_image_tools(project_slug, session_id)
        + (mcp_tools or [])
        + [render_widget, attach_ref]
        + goal_tools
        + (build_owner_tools(project_slug, session_id) if project_slug and session_id else [])
        + ALL_WORKFLOW_TOOLS
        + ALL_WORKFLOW_DEV_TOOLS
        + ALL_ARTIFACT_TOOLS
        + ALL_DOCUMENT_TOOLS
        # Web search/fetch (citations-design.md §4.2) — [] when disabled in
        # settings; session_id binds citation source registration. Also [] when
        # the provider searches server-side (see _server_web_search_active).
        + web_tools
        + build_memory_tools(session_id, memory_mode, project_slug or "default")
        # Browser tools (browser-companion-extension-design.md §4) — [] when
        # disabled in settings; extension relay preferred, dedicated-profile
        # Chrome as fallback. browser_js / browser_file_upload deliberately
        # NOT in the permission exempt set (default ask).
        + desktop_tools(session_id)
        + (build_browser_tools(session_id, workspace, context_dirs) if include_browser else [])
        # Mod-registered tools (claude-code-mods-design.md §5.4 P1) — [] when
        # no mod registered anything or no session (same socket convention as
        # the skill tools; broker's grant gate already vetted the registration).
        + build_mod_tools(session_id)
        # Delegation to external coding agents (external-agents-design.md) —
        # [] when disabled in settings; session_id/project_slug bind usage
        # attribution. Deliberately NOT in the permission exempt set.
        + build_external_agent_tools(workspace, session_id, project_slug)
        # A2A outbound delegation (a2a-connector-design.md §7.4) — [] when
        # disabled (settings.context.a2a_enabled / GINNO_A2A) or no enabled
        # peer; session_id/project_slug bind context mapping + usage.
        # Deliberately NOT in the permission exempt set (confirm_mode=every
        # default: the user approves each dispatch).
        + build_a2a_tools(session_id=session_id, project_slug=project_slug)
        # Subagent lifecycle tools (subagent-design.md §5) — [] without a
        # session_id (workflow engine / listing endpoints); spawn_subagent is
        # dropped at depth >= 2 (structural cap). Also deliberately NOT in the
        # permission exempt set, same delegate_agent precedent: the user
        # approves the goal itself (policy default "ask").
        + build_subagent_tools(session_id, project_slug, subagent_depth=subagent_depth)
        # Lead 自主分派工具（agent-team-design §6 P3）——只绑团队主会话
        # （meta type == "team"），其余会话为空表。不进权限豁免集（同
        # spawn_subagent 先例：默认 ask，用户批准的是分派本身）。
        + build_team_tools(session_id)
        # Worker 协议（worker-protocol-design.md）：跨 session 派活/订阅的
        # 四工具——list_workers / assign_worker / watch_worker /
        # worker_status。无 session（workflow/列举端点）为空表。同样不进
        # 权限豁免集（用户批准的是派活本身）。
        + build_worker_tools(session_id, project_slug)
        # 任务清单编排（plan-orchestration §5）：建单/改单/取消。无
        # session（workflow/列举端点）时为空，与 ask/subagent 同语义。
        + build_plan_tools(session_id, project_slug)
    )
    patterns = [p for p in (restrict_tools or []) if isinstance(p, str) and p.strip()]
    if patterns:
        tools = [tool for tool in tools if any(fnmatch.fnmatch(tool.name, pattern) for pattern in patterns)]
    return _SessionTools(tools, patterns, context_dirs, primary_path, load_shell_env)


# 工具心跳间隔（tools_node 内的 custom 心跳，见 _tools_node_factory 的
# 注释）：远小于 engine.CHUNK_TIMEOUT_S（180s），留足余量；模块级常量
# 供测试缩小。
TOOL_HEARTBEAT_S = 30.0


def agent_node_factory(model_getter, all_tools, router=None, tool_selector=None, code_mode=None, catalog=None):
    """Build the agent node; see ``graph_agent.agent_node_factory``.

    Thin wrapper: the rate-limit retry loop lives in this module because tests
    monkeypatch its module globals through ``ginno_runtime.graph``.
    """
    return _agent_node_factory_impl(
        model_getter, all_tools, router, tool_selector, code_mode, catalog,
        ainvoke=_ainvoke_rate_limited,
    )


def _tools_node_factory(all_tools, catalog=None, offload_dir=None, hook_dispatcher=None):
    """Build the tools node; see ``graph_tools_node._tools_node_factory``.

    Thin wrapper: ``TOOL_HEARTBEAT_S`` lives in this module because tests
    shrink it through ``ginno_runtime.graph.TOOL_HEARTBEAT_S``.
    """
    return _tools_node_factory_impl(
        all_tools, catalog, offload_dir, hook_dispatcher, heartbeat_s=TOOL_HEARTBEAT_S,
    )


def build_graph(
    model,
    project_slug: str,
    workspace: str,
    mcp_tools: list | None = None,
    hook_dispatcher=None,
    all_tools: list | None = None,
    context_dirs: list[dict] | None = None,
    primary_path: str | None = None,
    model_getter=None,
    router=None,
    tool_selector=None,
    code_mode_enabled: bool = False,
):
    """Compose the main agent graph (single graph, union toolset).

    Callers may pass a pre-built ``all_tools`` list so the session can keep
    the exact tool names for WorldState sections (mcp/agent snapshots).
    ``model_getter``（模型热切）：agent 节点每次 LLM 调用前调用它取当前模
    型；缺省退化为静态 ``model``。会话构建方应传
    ``server_shared.make_session_model_getter(session_id, model)``，让运行中
    的 turn 也能跟随 PATCH 换模型（model-assignment-design.md §3.2）。
    ``router`` / ``tool_selector``：classifier 中间件（classifier 包），
    由 ``classifier.build_middlewares(session_id)`` 构造；mode=off 时为
    (None, None)，graph 行为与从前逐字节一致。
    """
    from .compaction import compact_check_node_factory

    if all_tools is None:
        all_tools = build_all_tools(
            mcp_tools,
            workspace=workspace,
            project_slug=project_slug,
            context_dirs=context_dirs,
            primary_path=primary_path,
        )
    policy = PermissionPolicy.from_settings()

    resolve_model = model_getter or (lambda: model)
    authority = _CodeModeAuthority(all_tools, project_slug, workspace, context_dirs, primary_path, hook_dispatcher) if code_mode_enabled else None
    catalog = disclosure.Catalog()
    run_tools = _tools_node_factory(all_tools, catalog, hook_dispatcher=hook_dispatcher, offload_dir=offload_base_dir(workspace, primary_path))
    g = StateGraph(AgentState)
    g.add_node(
        "agent",
        agent_node_factory(resolve_model, all_tools, router, tool_selector, authority, catalog),
    )
    g.add_node("permission", permission_node_factory(policy, hook_dispatcher, all_tools, catalog))
    g.add_node("cua_wait", cua_wait.wait_node)
    g.add_node("permission_wait", _permission_wait)
    g.add_node("tools", run_tools)

    g.add_edge(START, "agent")
    routes = {"permission": "permission", END: END}
    if authority is not None:
        batch_node, wait_node = _code_mode_batch_nodes(
            authority, hook_dispatcher, run_tools, project_slug, catalog, all_tools,
        )
        g.add_node("code_mode_batch", batch_node)
        g.add_node("code_mode_wait", wait_node)
        routes["code_mode_batch"] = "code_mode_batch"
    g.add_conditional_edges("agent", _route_after_code_mode_agent if authority else route_after_agent, routes)
    # NO static permission→tools edge: permission routes exclusively via its
    # Command(goto=...) returns. langgraph 1.2.x fires a node's static edges
    # IN ADDITION to a returned Command's goto — with the edge present, a
    # block (goto="agent") ALSO scheduled tools, forking the graph into two
    # concurrent task lanes: a shadow agent re-sampled before the tools
    # superstep committed (orphaning the previous round's tool_calls →
    # endless spinners) and tools ran twice per round (non-idempotent tools
    # like bg_run spawned duplicate tasks — 2026-11-03 session 1a0c1d77,
    # four pytest/cargo spawns from two calls). Verified by
    # test_permission_block_does_not_fork_lanes.
    g.add_node("compact_check", compact_check_node_factory(resolve_model))
    # turn 中压缩（P1）：工具循环每轮回 agent 前过一遍软限检查——
    # 未超时直通零开销（本地估算 <1ms），超软限做「摘要旧轮次 + 保留
    # 当前 turn 尾窗」的部分压缩（全量重建仍归 turn 边界 E3）。
    def after_tools(state, config: RunnableConfig):
        cfg = config["configurable"]
        if call := cfg.get("_relay_only_call"):
            from .server_shared import _STEER_STASH

            last = state["messages"][-1]
            if (isinstance(last, ToolMessage) and last.tool_call_id == call
                    and not _STEER_STASH.get(cfg["thread_id"])):
                return "relay_done"
        return "compact_check"

    # Commit an ordinary write after the interrupt, even without a model step.
    g.add_node("relay_done", lambda state: {"pending_tool_calls": []})
    g.add_edge("relay_done", END)
    g.add_conditional_edges("tools", after_tools, ["compact_check", "relay_done"])
    g.add_edge("compact_check", "agent")

    # NOTE: pending_writes intentionally stay hidden from langgraph here (the
    # checkpointer's default) — surfacing them changes resume semantics and,
    # measured, does NOT help the reconnect path anyway: an interrupt raised
    # inside the tools node gets one extra write-less checkpoint committed on
    # top of it, so get_tuple's newest entry carries no `__interrupt__` either
    # way. The reconnect path reads `get_pending_interrupt` instead.
    return g.compile(checkpointer=FileCheckpointer(project_slug=project_slug))
