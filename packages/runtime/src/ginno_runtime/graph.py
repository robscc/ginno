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
from langgraph.errors import GraphBubbleUp
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.prebuilt.tool_node import ToolInvocationError
from langgraph.types import Command, interrupt

from . import agents as agents_reg
from . import jsonx, settings_store, tool_disclosure as disclosure
from . import model_timing
from .hooks import prepare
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
from .tools.todo_tools import ALL_TODO_TOOLS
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

_log = logging.getLogger(__name__)

# permission-node deny messages are tagged so the WS layer can resolve the
# matching "running" tool bubble (the model never streams these).
BLOCK_PREFIX = "[blocked:"


def _blocked_tool_msg(
    tc: dict, name: str, text: str, aid: str | None, *, rejection=None
) -> ToolMessage | AIMessage:
    """blocked/deny 的工具响应（2026-11-08 渲染修复）。

    优先 ToolMessage(tool_call_id, status="error")——作为该次 tool_call
    的配对结果返回：前端把它渲染成独立的工具失败块（同命令行 ✕ 态），
    模型的解说留在正文，两者不再粘连（此前一律 AIMessage 正文形态，
    用户截图实录 "[blocked:bash] hook blocked: …)hook 拦了…" 粘连）。
    无 call id 时退回 AIMessage（防御：结构异常时宁重复旧形态，
    也不悬挂无配对的 ToolMessage）。attribution（agent_id）两态都带。
    """
    tc_id = tc.get("id")
    kw = {"agent_id": aid} if aid else {}
    if tc_id:
        return ToolMessage(
            content=text,
            artifact={"ginno_action": rejection.public()} if rejection else None,
            tool_call_id=str(tc_id),
            name=name,
            status="error",
            additional_kwargs=kw,  # type: ignore[arg-type]
        )
    return AIMessage(content=text, additional_kwargs=kw)


def _resolve_agent(agent_id: str | None):
    if agent_id:
        a = agents_reg.get_agent(agent_id)
        if a:
            return a
    lst = agents_reg.list_agents()
    return lst[0] if lst else None


def _skill_extra_allow(state: dict | None) -> list[str]:
    """Union of `tools:` declared by currently active skills.

    This is a *request*, not a grant: ``tool_allowed`` intersects it with the
    role's tools_allow (P05-04, 权限取交集). A skill needs bash/write
    (e.g. aliyun-bill) → its tools bind only after use_skill (or a slash
    invoke) put it on active_skills this turn **and** the role still allows
    them; a revoked permission is never restored by activating a skill.
    """
    names = list((state or {}).get("active_skills") or [])
    names += [n for n in (state or {}).get("sticky_skills") or [] if n not in names]
    if not names:
        return []
    # Lazy toolset activation (browser-skill design, generalized): a skill
    # marked `sticky: true` rides sticky_skills for the whole session (the WS
    # layer resets active_skills every turn but never re-sends sticky_skills),
    # so ONE use_skill keeps its `tools:` family — browser_*, todo_* — bound.
    # connectors_deny still outranks all of this (tool_allowed checks it
    # BEFORE extra_allow).
    slug = (state or {}).get("project_slug") or None
    from .skills.loader import SkillLoader, SkillScope, session_access_roots

    loader = SkillLoader(
        project_slug=slug,
        extra_dirs=tuple((state or {}).get("skill_dirs") or []),
        access_roots=session_access_roots(state or {}),
        # 无快照时按状态里的角色解析；有快照时上面已按快照过滤。
        scope=SkillScope.from_state(state or {}) if (state or {}).get("agent_id") else None,
    )
    # PERF-01：本次调用共用一份索引与策略决策（不再按技能数重复全量扫描）。
    policy = loader.policy() if loader.scope is not None else None
    # 统一入口重验（agent-product-review v1.3 §5）：追加式 sticky 通道里已被
    # 角色/会话策略关闭或来源变更的技能不再放宽工具——关闭后实际生效 0 次。
    names = [n for n in names if sticky_skill_allowed(n, state, loader=loader, policy=policy)]
    if not names:
        return []
    extra: list[str] = []
    seen: set[str] = set()
    visible = policy.visible() if policy is not None else None
    for name in names:
        if visible is not None:
            entry = visible.get(name)
            skill = entry.skill if entry is not None else None
            if skill is not None and skill.path is not None and not skill.path.exists():
                skill = None  # 索引后文件被删 → 与 loader.get() 同语义
        else:
            skill = loader.get(name)  # 无角色层旧语义：不看策略
        if not skill:
            continue
        for pat in skill.effective_tools():
            if pat and pat not in seen:
                seen.add(pat)
                extra.append(pat)
    return extra


# Degenerate-final-reply recovery (见 agent_node_factory 内注释):thinking 模型
# reasoning-only 收尾时的有界续跑。
_EMPTY_REPLY_MAX_NUDGES = 3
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
_EMPTY_REPLY_NUDGE = (
    "[system] Your last reply was degenerate — it carried reasoning but no "
    "visible answer and no tool calls. Do NOT deliberate further. Either call "
    "the one tool you need next, or output the final answer as normal message "
    "text immediately, in at most a few sentences."
)


def _turn_agent_id(state: AgentState, config) -> str | None:
    # config['configurable'] is injected reliably every step (including after a
    # permission interrupt resume), unlike the input dict on a continued thread.
    cfg = (config or {}).get("configurable") or {}
    return cfg.get("agent_id") or state.get("agent_id")


def _relay_tool_for_session(session_id: str, *, execution: bool = False):
    """relay-answer 条件注入的 bind 点 helper（relay-question 设计 ⑥）。

    pending_relay 非空（本会话被登记为待代答订阅者）才产出工具；惰性
    import 防环（worker_bus.relay → api.stream.resume → graph 顶部已 import
    链）。"""
    if not session_id:
        return None
    try:
        from .worker_bus.relay import build_relay_tool, build_relay_tool_loose

        tool = build_relay_tool(session_id)
        return build_relay_tool_loose(session_id) if execution and tool is None else tool
    except Exception:
        return None


def _disclosed_state(state, config):
    if not state.get("tool_disclosure_enabled"):
        return None
    thread_id = ((config or {}).get("configurable") or {}).get("thread_id")
    current = state.get("tool_disclosure")
    return current if current and current.get("session_id") == thread_id else None


def _disclosure_catalog(catalog, tools, state, config, *, agent=None, extra=None):
    from .mcp.registry import current_disclosed_tools
    from .tool_policy import filter_mcp_tools

    thread_id = ((config or {}).get("configurable") or {}).get("thread_id", "")
    if extra is None:
        agent = _resolve_agent(_turn_agent_id(state, config))
        extra = _skill_extra_allow(state)
    policy = PermissionPolicy.from_settings()
    denied = [] if is_bypass_permissions() else [rule for rule in policy.deny if rule.arg_pattern == "*"]
    available = [tool for tool in filter_mcp_tools(tools, _SESSIONS.get(thread_id))
                 if tool_allowed(agent, tool.name, extra) and not any(rule.matches(tool.name, "") for rule in denied)]
    return catalog.describe(current_disclosed_tools(available, thread_id))


def _disclosure_call_error(name, entries, snapshot):
    if name == disclosure.SEARCH:
        return ""
    entry = entries.get(name)
    binding = next((item for item in snapshot["bindings"] if item["name"] == name), None)
    # The relay's live qid schema can change while approval is parked. Its
    # runtime verifies the original credential and returns the tombstone for
    # an already answered question. Only a previously bound relay gets here.
    if entry is None or (binding and name != "relay_answer" and binding["version"] != entry.version):
        return "Tool is no longer available or its definition changed. Search the current catalog."
    if not binding:
        return "This tool's definition has not been loaded. Use tool_search first."
    return ""


def agent_node_factory(model_getter, all_tools, router=None, tool_selector=None, code_mode=None, catalog=None):
    """``model_getter``：无参可调用，返回当前模型对象。本节点在每个
    superstep 入口（即每次 LLM 调用前）解析一次真实实例——模型热切
    （model-assignment-design.md §3.2）靠它生效：PATCH 原地换掉会话条目
    的 ``model`` 后，这里下一次解析自然拿到新模型。后续所有用法
    （bind_tools / _is_anthropic_model / ainvoke）都作用于解析出的实例，
    所以类型检查与 provider 特性判断不受影响。

    ``router`` / ``tool_selector``（classifier/middlewares.py）：可选的
    classifier 中间件。router 在解析之后、bind_tools 之前返回（可能不同的）
    模型实例——沿用上面同一契约；tool_selector 在 ``tool_allowed`` 之后
    收窄本 superstep 绑定的工具子集。两者都自带降级语义：任何失败/低置信度
    返回原模型 / 全量列表，绝不抛异常打断 turn。"""

    async def agent_node(state: AgentState, config=None) -> dict:
        model = model_getter()
        sid = ((config or {}).get("configurable") or {}).get("thread_id", "")
        persistent = persistent_chat(sid, model)
        # The image capability belongs to the session's selected connection,
        # including when the router delegates a text step to another model.
        available_tools = all_tools if getattr(model, "image_generation_model", "") else [
            tool for tool in all_tools if tool.name != IMAGE_TOOL_NAME
        ]
        if router is not None and not persistent:
            model = await router.route(model, state, config)
        agent = _resolve_agent(_turn_agent_id(state, config))
        extra = _skill_extra_allow(state)
        allowed = [t for t in available_tools if tool_allowed(agent, t.name, extra)]
        # Worker ask_user 中断透传（relay-question 设计 ⑥）：本会话被登记
        # 为待代答订阅者（pending_relay[sub_sid] 非空）时补绑 relay_answer
        # （qid enum=当前待答）。工具集是 session 级静态构建，而问题运行时
        # 出现/即销——只能在 bind 点（每个 superstep 的 LLM 请求前）动态补。
        # 无登记返回 None，一次 dict 扫描的零开销。
        _relay_sid = ((config or {}).get("configurable") or {}).get("thread_id", "")
        _relay_tool = _relay_tool_for_session(_relay_sid)
        if _relay_tool is not None:
            allowed.append(_relay_tool)
        inner = {}
        scope_hash = None
        if code_mode is not None:
            inner, scope_hash, _ = code_mode.current(state, config)
            if inner and callable(getattr(model, "bind_tools", None)):
                allowed = [tool for tool in allowed if tool.name != cm.REPL_NAME]
                allowed.append(code_mode.repl)
        cfg = ((config or {}).get("configurable") or {})
        thread_id = cfg.get("thread_id", "")
        bind_tools = getattr(model, "bind_tools", None)
        pilot = bool(thread_id and catalog is not None and state.get("tool_disclosure_enabled") and callable(bind_tools))
        snapshot = _disclosed_state(state, config) if pilot else None
        if pilot and snapshot is None:
            snapshot = {"session_id": thread_id, "mode": "full", "bindings": [], "budget": 0}
        if pilot and inner:
            schemas = {name: code_mode.native_schemas[name] for name in inner}
            allowed = [cm.bind_contract(tool, schemas) if tool is code_mode.repl else tool for tool in allowed]
        entries = _disclosure_catalog(catalog, allowed, state, config, agent=agent, extra=extra) if pilot else {}
        if pilot:
            allowed = [entry.tool for entry in entries.values()]
        window = (getattr(model, "ginno_context_window", 0) or 0) if pilot else 0
        deferred = pilot and (snapshot["mode"] == "deferred" or disclosure.should_defer(entries, disclosure.definition_budget(window)))
        tools_filtered = False
        if tool_selector is not None and not deferred:
            selected = await tool_selector.select(state, allowed)
            tools_filtered = len(selected) != len(allowed)
            allowed = selected
        native_bound = code_mode is not None and any(isinstance(tool, cm.NativeRepl) for tool in allowed)
        prompt_tools = [entry.tool for name, entry in entries.items() if name != "relay_answer"] if pilot else available_tools
        if native_bound and not pilot:
            schemas = {name: code_mode.native_schemas[name] for name in inner}
            allowed = [cm.bind_contract(tool, schemas) if tool is code_mode.repl else tool for tool in allowed]
        try:
            bound = bind_tools(allowed) if not pilot and allowed and callable(bind_tools) else model
        except NotImplementedError:
            if code_mode is None:
                raise
            allowed = []
            bound = model
            native_bound = False
        if code_mode is not None and not pilot:
            # Keep the ordinary stable catalog. Its REPL entry must reflect this specific binding.
            prompt_tools = [tool for tool in available_tools if tool.name != cm.REPL_NAME]
            prompt_tools += [tool for tool in allowed if tool.name == cm.REPL_NAME]
        # Stable system layer rebuilt from live WorldState sections (plan C1):
        # byte-identical across turns unless a section actually changed.
        # extra_allow (active skill tools) is the one per-turn exception —
        # listing those tools here is what lets the model call them after
        # use_skill without violating "Never call a tool outside this list".
        sys_msg = _system_message(
            build_stable_system(
                agent,
                state.get("project_slug", ""),
                prompt_tools,
                agent_id=_turn_agent_id(state, config),
                mcp_tool_names=state.get("mcp_tool_names") or [],
                session_id=((config or {}).get("configurable") or {}).get("thread_id", ""),
                workspace=state.get("workspace", "") or "",
                context_dirs=state.get("context_dirs") or [],
                primary_path=state.get("primary_path", "") or "",
                extra_allow=extra,
                tool_policy=state.get("tool_policy") or {},
                skill_dirs=state.get("skill_dirs") or [],
                code_mode_bound=native_bound,
                relay_tool_names=(
                    [_relay_tool.name]
                    if _relay_tool is not None and (not pilot or _relay_tool.name in entries) else None
                ),
            ),
            model,
        )
        # Steering (docs/steering-design.md §3.2). This node runs at the head of
        # every superstep — immediately before a model request — so a message the
        # user sent while the turn was running is absorbed HERE and reaches the
        # model within the SAME turn, positioned right after the tool results
        # that were streaming when they typed it. The superstep boundary IS
        # Claude Code's "as soon as those tool calls finish" moment.
        #
        # Each steer has its own id so add_messages appends it instead of
        # replacing the original user turn. The saver checks content too.
        _drained = steer_drain(sid) if sid else []
        # Attachments were converted to their MODEL-facing shapes at enqueue
        # time (stream._prepare_steer_payload) and ride the entry as
        # ``content_blocks`` / ``context_text``; this node only assembles them.
        # Nothing here may reach for the file registry: a node that ran file IO
        # would block the event loop inside the graph, and importing
        # api.stream from here would be an import cycle (stream imports graph).
        # The one shape both this node and the heal path must produce lives in
        # server_shared.steer_messages.
        steered: list[HumanMessage] = steer_messages(_drained)
        if steered:
            # Acknowledge at DRAIN time, through an emitter the stream layer
            # injects into config (graph.py never touches the WebSocket itself).
            # The timing is load-bearing: the ack positions the transcript band,
            # which belongs at the injection point — right after the tool batch
            # that was running — and this superstep's tokens stream immediately
            # after. Acking at commit instead put the band AFTER the model's
            # continuation (found by driving the real UI), and the replayed view
            # reads the state order, so the two disagreed.
            _ack = ((config or {}).get("configurable") or {}).get("steer_absorbed")
            if callable(_ack):
                await _ack(_drained)
        base = [*state.get("messages", []), *steered]
        history = [m for m in base if not isinstance(m, SystemMessage)]
        history = [
            m.model_copy(update={"additional_kwargs": {
                key: value for key, value in m.additional_kwargs.items() if key not in (cm.META_KEY, cm.AUTH_KEY)
            }}) if m.additional_kwargs.keys() & {cm.META_KEY, cm.AUTH_KEY} else m
            for m in history
        ]
        # Trim old turns' images on a COPY so the LLM context stays bounded while
        # the persisted state keeps every image (UI history / time-travel intact).
        history = strip_old_images(history)
        # Hide code-generated-image markers from the model (display-only); the
        # persisted ToolMessages keep them for the WS layer / history builder.
        history = strip_tool_image_markers(history)
        # Same for the code-panel change trailer (write_file / edit_file):
        # machine metadata, display/transport only.
        history = strip_tool_code_markers(history)
        # Tell the model that these arrived mid-turn (copy-only; see the helper).
        history = _wrap_steered_for_model(history)
        history = read_snapshot.for_model(history, thread_id)
        # Classifier tool-selection narrowed the set below the stable system
        # prompt's declaration — the per-turn truth rides on the tail message
        # (copy-only) so the stable layer stays byte-identical for the cache.
        # B3-tail — rolling cache breakpoints so the growing history caches too
        # (not just system+tools). Same gate as _system_message; the copy
        # semantics match the strip_* steps above (persisted state untouched).
        cache_tail = _is_anthropic_model(model) and context_settings().get("cache_control", True)
        tier = state.get("turn_service_tier")
        remaining = None
        if window:
            reserved = min(4096, getattr(model, "max_tokens", None) or 4096, window // 4)
            remaining = window - reserved - estimate_messages_tokens([sys_msg, *history])
        budget = disclosure.definition_budget(window, remaining)
        if pilot:
            deferred = deferred or disclosure.should_defer(entries, budget)
        roster = _allowed_tool_names(agent, prompt_tools, extra) if pilot else []
        # Keep the directory on this turn's existing user message, so the body
        # stays in the same position between search and follow-up requests.
        turn_id = str(cfg.get("_ui_turn_id") or cfg.get("turn_id") or "")
        user_at = next((i for i, msg in enumerate(history) if turn_id and msg.id == turn_id), None)
        if user_at is None:
            user_at = next((i for i in range(len(history) - 1, -1, -1) if isinstance(history[i], HumanMessage)), -1)
        rendered_history = history

        def prepare_request():
            nonlocal snapshot, bound, rendered_history, native_bound
            rendered_history = history
            if pilot:
                if deferred:
                    bindings = disclosure.bound_entries(entries, snapshot)
                    concrete = [entries[item["name"]].tool for item in bindings]
                    bound = bind_tools([disclosure.SEARCH_DEFINITION, *concrete])
                    directory_budget = disclosure.MAX_DIRECTORY_TOKENS if remaining is None else (
                        remaining - sum(entries[item["name"]].tokens for item in bindings) - disclosure.SEARCH_TOKENS
                    )
                    note = disclosure.request_note(entries, roster, directory_budget)
                    rendered_history = _annotate_turn_tools(history, [], note=note, at=user_at)
                    mode = "deferred"
                else:
                    concrete = allowed
                    bound = bind_tools(allowed) if allowed else model
                    bindings = [{"name": tool.name, "version": entries[tool.name].version,
                                 "tokens": entries[tool.name].tokens, "discovered": False} for tool in allowed if tool.name in entries]
                    mode = "full"
                native_bound = any(isinstance(tool, cm.NativeRepl) for tool in concrete)
                summary = disclosure.visible_summary(entries, bindings, mode, turn_id)
                previous_summary = snapshot.get("summary") or {}
                unchanged = all(previous_summary.get(key) == value for key, value in summary.items())
                summary["updated_at"] = previous_summary["updated_at"] if unchanged else time.time()
                if previous_summary.get("mode", "full") != mode:
                    summary["mode_changed"] = True
                snapshot = {**snapshot, "mode": mode, "budget": budget, "summary": summary,
                            "bindings": bindings if deferred else [], "discoverable": list(entries)}
            if persistent:
                bound = bound.bind(ginno_persistent_session=sid)
            if tools_filtered and not deferred:
                rendered_history = _annotate_turn_tools(rendered_history, allowed)
            if cache_tail:
                rendered_history = _mark_cache_tail(rendered_history)

        async def invoke(tail):
            nonlocal deferred
            try:
                return await _ainvoke_rate_limited(
                    bound, [sys_msg, *rendered_history, *tail], turn_service_tier=tier, timing_key=sid,
                    instinct_ctx={
                        "agent_id": _turn_agent_id(state, config) or "",
                        "session_id": sid,
                        "turn_id": str(((config or {}).get("configurable") or {}).get("turn_id") or ""),
                    },
                )
            except Exception as exc:
                if not pilot or deferred or not entries or not disclosure.explicit_context_limit(exc):
                    raise
                # The provider rejected this request. Retry only this model step,
                # never the earlier tools or the entire turn.
                deferred = True
                prepare_request()
                return await _ainvoke_rate_limited(
                    bound, [sys_msg, *rendered_history, *tail], turn_service_tier=tier, timing_key=sid,
                    instinct_ctx={
                        "agent_id": _turn_agent_id(state, config) or "",
                        "session_id": sid,
                        "turn_id": str(((config or {}).get("configurable") or {}).get("turn_id") or ""),
                    },
                )

        prepare_request()
        response = await invoke([])
        # Degenerate-final-reply recovery (2026-10-16, office-bench 根因):
        # thinking 模型偶尔以「reasoning-only」消息收尾——content 为空、无
        # tool_calls、finish=stop。对图来说这就是正常 END,turn 静默结束、零
        # 可见产出。有界续跑:把空回复 + 提醒注入上下文再问一次,最多
        # _EMPTY_REPLY_MAX_NUDGES 次;全部失败才照旧 END。空回复与提醒一并
        # 落盘(重放一致),只在本次 superstep 的调用输入上追加。
        empty_tail: list = []
        for _ in range(_EMPTY_REPLY_MAX_NUDGES):
            # 退化判定:无 tool_calls 且文本为空或 <2 字符——thinking 模型截断
            # 后除了空 content 还会吐单字符残答("I"),对 benchmark 一样是废答。
            if (getattr(response, "tool_calls", None) or []) or len(
                text_of_content(getattr(response, "content", "")).strip()
            ) >= 2:
                break
            empty_tail += [response, HumanMessage(content=_EMPTY_REPLY_NUDGE)]
            response = await invoke(empty_tail)
        # Attribution tag for history replay (C+ plan): messages_ui reads this
        # to label each bubble with the agent that actually answered. Lives in
        # additional_kwargs because langchain-core 1.x BaseMessage has no
        # metadata field; round-trips through the checkpointer serde and is
        # ignored by provider payload converters.
        aid = _turn_agent_id(state, config)
        if aid:
            response.additional_kwargs["agent_id"] = aid
        # Durable anchor for code-generated images this turn (bash markers):
        # microcompact clears old ToolMessage bodies but never additional_kwargs,
        # so the history builder can still re-emit the images on replay.
        turn_imgs = collect_turn_images(state.get("messages", []))
        # Non-bash producers carry no marker (browser screenshots / MCP image
        # writes / write-then-register): diff the session's registered images
        # against the turn-start baseline (image-emit-universal) and merge the
        # new paths into the SAME anchor, so replay surfaces them too. The
        # baseline lives in server_shared (written by the stream layer at turn
        # start); this is an in-memory dict read — no file IO on the graph
        # thread (the paths are re-validated by the history builder's
        # self-healing lookup).
        try:
            _img_base = _TURN_IMAGE_BASELINE.get(sid) if sid else None
            if _img_base is not None:
                from .files import get_registry as _get_reg

                for _e in _get_reg(state.get("project_slug", "") or "default").list_session(sid):
                    if _e.get("kind") != "image" or not _e.get("path"):
                        continue
                    _mt = float(_e.get("mtime") or 0.0)
                    if _img_base.get(_e.get("id")) == _mt:
                        continue
                    if _e["path"] not in turn_imgs:
                        turn_imgs.append(_e["path"])
        except Exception:  # noqa: BLE001 — anchor 兜底绝不带崩 agent 节点
            pass
        if turn_imgs:
            response.additional_kwargs["ginno_images"] = turn_imgs
        tool_calls = getattr(response, "tool_calls", None) or []
        # Provider-supplied metadata never grants a host capability.
        response.additional_kwargs.pop(cm.META_KEY, None)
        response.additional_kwargs.pop(cm.AUTH_KEY, None)
        if native_bound and isinstance(response, AIMessage):
            call_ids = [tc["id"] for tc in tool_calls if tc.get("name") == cm.REPL_NAME and tc.get("id")]
            if call_ids:
                response.id = response.id or f"code-mode-ai-{uuid.uuid4().hex}"
                cfg = (config or {}).get("configurable") or {}
                response.additional_kwargs[cm.AUTH_KEY] = {
                    "version": cm.CONTRACT_VERSION,
                    "callIds": call_ids,
                    "allowedNames": sorted(inner),
                    "scopeHash": scope_hash,
                    "originTurnId": str(cfg.get("turn_id") or ""),
                }
                response.additional_kwargs[cm.META_KEY] = {call_id: {
                    "runId": cm.run_id_for(code_mode.project_slug, str(cfg["thread_id"]), response.id, call_id),
                    "revision": 0, "innerCount": 0, "detailAvailable": False,
                } for call_id in call_ids}
        # Steered messages ride out WITH the response so they commit to state in
        # one update, ordered before it: [..., tool results, steer, response].
        # empty_tail(空回复+提醒)同样按序落在 response 之前。
        update = {
            "messages": [*steered, *empty_tail, response],
            "pending_tool_calls": deepcopy(tool_calls),
        }
        if code_mode is not None:
            update["code_mode_batch"] = None
        if pilot:
            update["tool_disclosure"] = snapshot
        return update

    return agent_node


def _permission_context(state, config, policy, hook_dispatcher):
    thread_id = str(((config or {}).get("configurable") or {}).get("thread_id") or "")
    plugin_hooks = True
    if thread_id:
        try:
            from .session_meta import session_is_scheduled

            plugin_hooks = not session_is_scheduled(thread_id)
        except Exception:  # noqa: BLE001 — keep ordinary hooks on a failed lookup
            pass
    return dict(
        agent=_resolve_agent(_turn_agent_id(state, config)),
        extra=_skill_extra_allow(state),
        policy=policy,
        hook_dispatcher=hook_dispatcher,
        thread_id=thread_id,
        plugin_hooks=plugin_hooks,
        bypass=is_bypass_permissions(),
    )


def _observe_permission_denial(config, name, args):
    try:
        from .instincts import observe

        cfg = (config or {}).get("configurable") or {}
        observe({
            "type": "tool_denied",
            "tool": name,
            "args_repr": repr(args),
            "static": False,
            "agent_id": str(cfg.get("agent_id") or ""),
            "session": str(cfg.get("session_id") or cfg.get("thread_id") or ""),
            "project": str(cfg.get("project_slug") or ""),
            "turn": str(cfg.get("turn_id") or ""),
        })
    except Exception:
        pass


def _takeover_content(value):
    return value if isinstance(value, str) else jsonx.dumps(value, ensure_ascii=False, default=str)


def _approval_request(name, args, scope):
    value = {"kind": "permission_request", "tool": name, "args": args}
    if scope and name.startswith("browser_"):
        value["browser_scope"] = scope
    return value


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
            if len(pending) > 1 and names & {disclosure.SEARCH, "ask_user", "workflow_propose_edit", "prepare_delegated_chat"}:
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
        physical_batch = any(prepare.covered(tc.get("name"), tc.get("args") or {}) for tc in pending)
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
            if result.decision in ("ask", "allow") and scoped:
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
        if changed or extra_msgs or stamps or approvals:
            return Command(
                goto="permission_wait" if approvals else ("tools" if pending else "agent"),
                update={
                    "messages": ([ai_msg] if changed else []) + extra_msgs, "pending_tool_calls": pending,
                    "dispatch_stamps": stamps, "approval_scopes": approvals,
                },
            )
        return Command(goto="tools")

    return permission_node


def _disclosure_blocked_batch(pending, reason, aid, rejection=None):
    return Command(goto="agent", update={"pending_tool_calls": [], "messages": [
        _blocked_tool_msg(tc, tc.get("name", ""), f"{BLOCK_PREFIX}{tc.get('name', '')}] {reason}", aid, rejection=rejection)
        for tc in pending
    ]})


def _calling_message(state, message_id=None):
    return next((
        m for m in reversed(state.get("messages") or [])
        if isinstance(m, AIMessage) and (m.id == message_id if message_id else m.tool_calls)
    ), None)


def route_after_agent(state: AgentState) -> Literal["permission", "__end__"]:
    return "permission" if state.get("pending_tool_calls") else END


def _route_after_code_mode_agent(state: AgentState) -> str:
    if state.get("pending_tool_calls") and cm.native_call_ids(_calling_message(state)):
        return "code_mode_batch"
    return route_after_agent(state)


def _project_observer(project_slug: str | None, session_id: str | None):
    """Build the project-discovery hook for the file/shell tools (projects.py).

    Returns None without a session (workflow engine, listing endpoints) so
    those callers keep the pre-2026-09 behaviour. The note is emitted ONCE per
    project — ``record`` returns an entry only for a genuinely new root — so
    ordinary repos the agent works in stay quiet, and only a Claude-style
    project (``.claude`` / ``CLAUDE.md``) speaks up, because that is where the
    "install into the repo or into Ginno?" ambiguity actually lives.
    """
    if not (project_slug and session_id):
        return None
    from . import projects as projects_mod

    def _observe(p) -> str | None:
        entry = projects_mod.record(project_slug, session_id, p)
        if not entry or not entry.get("has_claude"):
            return None
        extra = (
            f", .claude/skills×{entry['claude_skills']}"
            if entry.get("claude_skills")
            else ""
        )
        return (
            f"\n\n[project] {entry['path']}"
            + t(
                f" ({', '.join(entry['markers'])}{extra}) recorded as a project root of "
                "this session; for \"import / install into the project\" requests it may "
                "be the target the user means — confirm first, do not default to Ginno's "
                "own directory.",
                f"（{', '.join(entry['markers'])}{extra}）"
                "已记录为本会话的项目根目录；涉及「导入/安装到项目里」时，它可能才是"
                "用户想的目标——先确认，不要默认装进 Ginno 自己的目录。",
            )
        )

    return _observe


def _server_web_search_active() -> bool:
    """True when the *currently selected* provider searches the web itself.

    Kept in lockstep with models.server_web_search_on — both read the same
    provider config, so the tool we skip here is exactly the one the gateway
    replaces. Any failure (no settings yet, provider mid-edit) falls back to
    Gin's own tool: the model can then search, which is the safer default.
    """
    try:
        from . import models as models_mod
        from . import providers as prov_mod

        pid = prov_mod.get_default_config()
        cfg = prov_mod.get_config(pid) if pid else None
        return bool(cfg) and models_mod.server_web_search_on(cfg)
    except Exception:
        return False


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
        + ALL_TODO_TOOLS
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


def _tool_error_reply(exc: Exception) -> str:
    """ToolNode 错误回喂文案(handle_tool_errors handler)。

    默认文案(langgraph 版本各异)是裸异常串——`Error: ToolInvocationError(
    "…path: Field required…") Please fix the error and try again.`——在定时
    任务回放里像出了大事(2026-10-21 用户报告:glm 两次把 read_file 参数发成
    空 {},回放满屏这个)。统一成内置工具的 `[error]` 风格:剥离包装、点名
    缺什么,模型照旧自愈,人看也不吓人。"""
    # ToolNode wrappers route graph control signals through the error handler.
    if isinstance(exc, GraphBubbleUp):
        raise exc
    if isinstance(exc, MCPToolTimeoutError):
        return f"[error] {exc}"
    if isinstance(exc, ToolInvocationError):
        # Never echo the invocation wrapper: it includes raw argument values.
        # Both attributes come from langgraph internals: read them defensively.
        tool_name = getattr(exc, "tool_name", None) or "tool"
        errors = getattr(exc, "filtered_errors", None) or []

        def path_of(err: dict) -> str:
            return ".".join(map(str, err.get("loc", ())))

        missing = [path_of(e) for e in errors if e.get("type") == "missing"]
        if missing:
            fields = ", ".join(missing)
            return t(
                f"[error] {tool_name}: missing required fields {fields}. Supply them and retry.",
                f"[error] {tool_name} 缺少必填参数 {fields}，请补齐后重试。",
            )
        # Report several invalid fields at once so the model can repair them in
        # one retry instead of one round-trip per field.
        details = []
        for err in errors[:3]:
            field = path_of(err)
            reason = err.get("msg") or "Invalid arguments"
            details.append(f"{field}: {reason}" if field else reason)
        return f"[error] {tool_name}: {'; '.join(details) or 'Invalid arguments'}"
    if isinstance(exc, ClosedResourceError):
        return t(
            "[error] Connection closed (ClosedResourceError). Verify the outcome before retrying writes.",
            "[error] 连接已关闭（ClosedResourceError）。写操作请先核实是否已生效，避免重复执行。",
        )
    msg = str(exc).strip()
    first = msg.splitlines()[0] if msg else type(exc).__name__
    return t(f"[error] tool call failed: {first}", f"[error] 工具调用失败:{first}")


def _tools_node_factory(all_tools, catalog=None, offload_dir=None, hook_dispatcher=None):
    """Wrap the prebuilt ToolNode with output truncation (plan E2).

    Oversized tool results are middle-truncated (head+tail kept) BEFORE they
    enter the message history, so one huge read_file/bash can't bloat every
    subsequent request. The persisted history and the model view stay
    identical — truncation is part of the record, marked explicitly.

    ``handle_tool_errors=True``: langgraph's DEFAULT handler only converts
    ToolInvocationError and re-raises everything else — a tool that raises
    (e.g. an OSError from a bad path) killed the entire turn as a 500 (the
    2026-08 skill-install incident). With True, ANY exception becomes an
    error ToolMessage the agent can read and recover from. Builtin tools
    already never raise; this is the safety net for MCP/third-party tools.
    """
    from .mcp.app_results import message_app_result
    from .mcp.background import wrap_tool_call as wrap_mcp
    from .tools.shell_handoff import wrap_tool_call as wrap_shell
    from .tools.action_evidence import ActionEvidence

    async def wrap_tool_call(request, execute):
        wrapper = wrap_shell if request.tool_call.get("name") == "bash" else wrap_mcp
        call = deepcopy(request.tool_call)
        request = request.override(tool_call=call)
        if call["name"] == "render_widget" and "kind" not in call["args"]:
            kind = infer_missing_widget_kind(call["args"].get("data"))
            if kind:
                call = {**call, "args": {**call["args"], "kind": kind}}
                request = request.override(tool_call=call)
        state = request.runtime.state
        if not prepare.covered(call["name"], call["args"]) and not (
            call["name"].startswith("browser_") and (state.get("approval_scopes") or {}).get(call["id"])
        ):
            return await wrapper(request, execute)
        ctx = _permission_context(state, request.runtime.config, None, hook_dispatcher)
        stamp = (state.get("dispatch_stamps") or {}).get(call["id"])
        digest = (state.get("approval_scopes") or {}).get(call["id"])
        with prepare.bind(ctx["thread_id"], hook_dispatcher, ctx["plugin_hooks"], stamp, digest):
            return await wrapper(request, execute)

    node = ToolNode(all_tools, handle_tool_errors=_tool_error_reply, awrap_tool_call=wrap_tool_call)

    async def tools_node(state: AgentState, config=None) -> dict:
        # 遗言 WAL 工具边界写（docs/lastwords-design.md P2）：每个工具执行
        # 边界增量覆盖写遗言（reason=running，节流 1 次/5s）——此刻 checkpoint
        # 已含本 turn 的请求与 pending tool_calls，快照最完整；SIGKILL 最多
        # 丢当前工具执行中的进度。best-effort，绝不拖累工具执行。
        try:
            _cfg = (config or {}).get("configurable") or {}
            from .lastwords import note_tool_boundary

            note_tool_boundary(
                str(_cfg.get("thread_id") or ""),
                str(_cfg.get("turn_id") or ""),
                _cfg.get("project_slug"),
                list(state.get("messages") or []),
            )
        except Exception:  # noqa: BLE001
            pass
        # 工具心跳（2026-10-13 stall 误杀修复·方案 A）：工具执行期间图流完全
        # 安静——messages 只在 LLM 流式时吐字、updates 只在节点完成时发——
        # CHUNK_TIMEOUT_S 看门狗（engine.chunked_stream）会在任何 ≥180s 的
        # 工具跑到一半时误判「模型流断流」（监控 subagent 的 sleep 300 每轮
        # 必死，实测 ae01d586 / 2baf4300）。节点执行期间每 TOOL_HEARTBEAT_S
        # 秒经 get_stream_writer 发一个 custom 心跳，engine 的 stream_mode
        # 已含 "custom"：chunked_stream 对任何 chunk 重置时钟；真断流（无
        # LLM 输出且无工具在跑）照杀不误。writer 不可用（旧 langgraph/非流
        # 式调用）时退化为无心跳，行为同旧版。
        heartbeat: asyncio.Task | None = None
        try:
            writer = None
            try:
                from langgraph.config import get_stream_writer

                writer = get_stream_writer()
            except Exception:  # noqa: BLE001
                writer = None
            if writer is not None:
                async def _beat() -> None:
                    while True:
                        await asyncio.sleep(TOOL_HEARTBEAT_S)
                        try:
                            writer({"ginno_tool_heartbeat": True, "ts": time.time()})
                        except Exception:  # noqa: BLE001
                            return  # 通道关闭：心跳退役，不拖垮工具节点

                heartbeat = asyncio.get_running_loop().create_task(_beat())
            # Worker ask_user 中断透传（relay-question ⑥ 的执行侧对称）：
            # ToolNode 的工具注册表是 graph 构建时的静态 all_tools，而
            # relay_answer 是运行时条件工具——agent_node 每个 superstep 按
            # pending 登记动态补绑给 LLM，执行侧不认识会报 "not a valid
            # tool"，模型按编排指令调了却永远失败（e2e 实录；单测直调
            # helper 覆盖不到这层）。两层取工具：
            #   * pending 登记非空 → enum 版（qid 描述随最新待答重建）；
            #   * 登记已即销但本 superstep 的调用里有 relay_answer → loose
            #     版（bind 成立在先，执行点可能已被 worker 用户直答即销——
            #     晚到的代答走墓碑回执，不是 invalid tool name 死胡同）。
            # 两条都不命中时不注册——静态工具集与会话行为零变化。
            _relay_sid = str(((config or {}).get("configurable") or {}).get("thread_id") or "")
            pending = state.get("pending_tool_calls") or []
            _relay_tool = _relay_tool_for_session(
                _relay_sid, execution=any(tc.get("name") == "relay_answer" for tc in pending),
            )
            snapshot = _disclosed_state(state, config)
            if catalog is not None and snapshot is not None and snapshot["mode"] == "deferred":
                if len(pending) == 1 and pending[0].get("name") == disclosure.SEARCH:
                    names = set(snapshot.get("discoverable", []))
                    entries = _disclosure_catalog(catalog, [tool for tool in all_tools if tool.name in names], state, config)
                    message, updated = disclosure.search(entries, snapshot, pending[0])
                    return {"messages": [message], "tool_disclosure": updated}
                wanted = {tc.get("name", "") for tc in pending}
                candidates = [tool for tool in all_tools if tool.name in wanted]
                if _relay_tool is not None:
                    candidates.append(_relay_tool)
                entries = _disclosure_catalog(catalog, candidates, state, config)
                if any(_disclosure_call_error(name, entries, snapshot) for name in wanted):
                    aid = _turn_agent_id(state, config)
                    return {"messages": [_blocked_tool_msg(
                        tc, tc["name"], f"{BLOCK_PREFIX}{tc['name']}] Tool binding changed before execution.", aid,
                    ) for tc in pending]}
                # Register the original tool objects in a node private to this
                # invocation. MCP and Bash wrappers receive the same metadata
                # and injected args as on the full-catalog path.
                runner = ToolNode([entry.tool for entry in entries.values()], handle_tool_errors=_tool_error_reply,
                                  awrap_tool_call=wrap_tool_call)
            elif _relay_tool is not None:
                runner = ToolNode([*all_tools, _relay_tool], handle_tool_errors=_tool_error_reply, awrap_tool_call=wrap_tool_call)
            else:
                runner = node
            out = await runner.ainvoke(state, config)
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
        max_chars = int(context_settings().get("tool_output_max_chars", 20000))
        msgs = []
        activated: list[str] = []
        pending = state.get("pending_tool_calls") or []
        pending_by_id = {tc.get("id"): tc for tc in pending if tc.get("id")}
        for m in (out or {}).get("messages", []):
            if isinstance(m, ToolMessage):
                raw = getattr(m, "content", "")
                # Experimental (context.tool_output_offload="spill"): save the full
                # output before the cut so the model can page it back. bash already
                # spills its own middle and keeps its existing contract.
                name = getattr(m, "name", None)
                artifact = {"ginno_mcp_app": app} if (app := message_app_result(m)) else {}
                if isinstance(m.artifact, read_snapshot.Receipt) and name in read_snapshot.TOOLS:
                    # Snapshot bodies are request-only. Never spill to disk, truncate
                    # a patch, or persist a second copy in checkpoint messages.
                    content, info = read_snapshot.persist(m, _relay_sid, max_chars, state.get("messages", []))
                    if info:
                        artifact["ginno_snapshot"] = info
                elif (offload_dir is not None and name != "bash" and isinstance(raw, str)
                        and context_settings().get("tool_output_offload") == "spill"):
                    content = offload_truncate(raw, max_chars, base_dir=offload_dir, label=name or "tool")
                else:
                    content = truncate_tool_content(raw, max_chars)
                # Promote only a local typed receipt. Text, images and MCP dictionaries are untrusted.
                if isinstance(m.artifact, ActionEvidence):
                    artifact["ginno_action"] = m.artifact.public()
                    record = ((config or {}).get("configurable") or {}).get("record_file_call")
                    if (callable(record) and name in ("edit_file", "write_file")
                            and m.status == "success" and m.artifact.verified is True):
                        call = pending_by_id.get(m.tool_call_id)
                        if (call and call.get("name") == name and isinstance(call.get("args"), dict)
                                and sum(tc.get("id") == m.tool_call_id for tc in pending) == 1):
                            record(m.tool_call_id, (name, call["args"]))
                msgs.append(
                    ToolMessage(
                        content=content,
                        tool_call_id=getattr(m, "tool_call_id", None),
                        name=getattr(m, "name", None),
                        id=getattr(m, "id", None),
                        status="error" if isinstance(m.artifact, ActionEvidence) and m.artifact.dispatched is False
                        else getattr(m, "status", None),
                        artifact=artifact or None,
                        additional_kwargs={"ginno_background_task": task_id}
                        if (task_id := m.additional_kwargs.get("ginno_background_task")) else {},
                    )
                )
                # A successful use_skill widens this turn's allowlist to the
                # skill's declared tools so the next agent step can actually
                # run them (analyst + aliyun-bill → bash, etc.).
                if getattr(m, "name", None) == "use_skill":
                    raw = str(getattr(m, "content", "") or "")
                    if not raw.startswith("[error]"):
                        tc = pending_by_id.get(getattr(m, "tool_call_id", None)) or {}
                        skill_name = (tc.get("args") or {}).get("name")
                        if skill_name:
                            activated.append(str(skill_name))
            else:
                msgs.append(m)
        update: dict = {"messages": msgs}
        if activated:
            existing = list(state.get("active_skills") or [])
            for n in activated:
                if n not in existing:
                    existing.append(n)
            update["active_skills"] = existing
            # Sticky lazy activation (generalized): a skill declaring
            # `sticky: true` in its SKILL.md also lands on the session-
            # persistent sticky_skills channel — its `tools:` family (lazily
            # gated in tool_allowed) stays bound for the rest of the session
            # after ONE activation. The channel is APPEND-only (operator.add),
            # so the reducer accumulates; send just the new names.
            from .skills.loader import SkillLoader as _Loader, SkillScope as _Scope, session_access_roots

            loader = _Loader(
                project_slug=state.get("project_slug") or None,
                extra_dirs=tuple(state.get("skill_dirs") or []),
                access_roots=session_access_roots(state),
                scope=_Scope.from_state(state),
            )
            sticky_now = [n for n in activated if (sk := loader.get(n)) and sk.sticky]
            if sticky_now:
                update["sticky_skills"] = sticky_now
                # 记录激活时的来源与正文摘要：sticky 为追加式通道，读取时按此重验。
                update["sticky_skill_refs"] = {
                    n: sticky_ref_of(sk) for n in sticky_now
                    if (sk := loader.get(n)) is not None
                }
        return update

    return tools_node



class _CodeModeAuthority:
    def __init__(self, tools, project_slug, workspace, context_dirs, primary_path, hook_dispatcher):
        self.load_shell_env = getattr(tools, "load_shell_env", None)
        self.project_slug = project_slug
        self.workspace = workspace
        self.mounts = getattr(tools, "context_dirs", context_dirs or [])
        self.primary = getattr(tools, "primary_path", primary_path or "")
        self.hooks = hook_dispatcher
        self.restrictions = getattr(tools, "patterns", ())
        self.repl = cm.build_native_repl()
        # The graph owns a fixed set of registered native tool instances. Role and
        # mount checks below remain live, while their provider schemas are immutable.
        self.native_tools = cm.inner_catalog(tools, lambda _: True)
        self.native_schemas = {
            name: tool.tool_call_schema.model_json_schema() for name, tool in self.native_tools.items()
        }
        self._last_scope: tuple[str, str, str] | None = None
        self.registered_location = self.location(self.workspace, self.mounts, self.primary)

    @staticmethod
    def location(workspace, mounts, primary):
        # Track the real directory and its inode. A symlink retarget or replacement
        # invalidates authority even when the settings still contain the same path.
        return (
            cm.path_identity(workspace), cm.path_identity(primary),
            [(
                row.get("access"), bool(row.get("missing")), cm.path_identity(row.get("path")),
            ) for row in mounts],
        )

    def current(self, state, config):
        cfg = (config or {}).get("configurable") or {}
        sid = str(cfg.get("thread_id") or "")
        if not sid or not cm.executor_available():
            return {}, None, None
        if self.restrictions and not any(fnmatch.fnmatch(cm.REPL_NAME, p) for p in self.restrictions):
            return {}, None, None
        agent = _resolve_agent(_turn_agent_id(state, config))
        extra = _skill_extra_allow(state)
        if not tool_allowed(agent, cm.REPL_NAME, extra):
            return {}, None, None
        inner = {name: tool for name, tool in self.native_tools.items() if tool_allowed(agent, name, extra)}
        if not inner:
            return {}, None, None
        live = _SESSIONS.get(sid) or {}
        if live.get("code_mode_enabled") is False:
            return {}, None, None
        location = self.location(
            live.get("workspace") or self.workspace,
            live.get("context_dirs", self.mounts) or [],
            live.get("primary_path", self.primary),
        )
        if location != self.registered_location:
            return {}, None, None
        doc = settings_store.load_doc()
        settings = doc.data
        from .tools.sandbox import sandbox_root

        # A pending approval must still belong to the environment in which
        # it was requested. Use the same live source as the registered bash.
        shell_env = self.load_shell_env() if self.load_shell_env else {}
        scope = {
            "version": cm.CONTRACT_VERSION,
            "role": getattr(agent, "id", None),
            "role_allow": getattr(agent, "tools_allow", None),
            "connector_denies": getattr(agent, "connectors_deny", None),
            "tools": sorted(inner),
            "restrictions": self.restrictions,
            "location": location,
            "policy": settings.get("permissions"),
            "bypass": is_bypass_permissions(settings) if not doc.corrupt else False,
            "shell": settings.get("shell"),
            "shell_env": settings.get("env"),
            "session_env": cm.fingerprint(shell_env) if shell_env else None,
            "sandbox": sandbox_root(),
            "settings_hooks": settings.get("hooks"),
            "mods": settings.get("mods"),
            "active_hooks": (getattr(self.hooks, "settings", None) or {}).get("hooks"),
            "plugin_hooks": getattr(self.hooks, "_plugin_hooks", {}),
            "corrupt_settings": doc.corrupt,
        }
        live_key = cm.fingerprint(scope)
        cached = self._last_scope
        if cached is not None and cached[0] == live_key:
            return inner, cached[1], cached[2]
        # Keep the full fingerprint compatible with existing checkpoints.
        scope["tools"] = {name: self.native_schemas[name] for name in inner}
        digest = cm.fingerprint(scope)
        authority = cm.fingerprint({**scope, "session_env": None}) if shell_env else digest
        self._last_scope = (live_key, digest, authority)
        return inner, digest, authority

    def target_scope(self, name, args):
        cwd = Path(self.primary or self.workspace)
        if not cwd.is_dir():
            cwd = Path(self.workspace)
        return cm.operation_scope(cwd, name, args)


def _code_mode_result(ai, tc, *, content, status="error", header=None):
    call_id = tc["id"]
    public = {**(header or ai.additional_kwargs[cm.META_KEY][call_id]), "status": status}
    return ToolMessage(
        name=cm.REPL_NAME, tool_call_id=call_id, id=f"code-mode-result-{public['runId']}",
        content=content, status=status, additional_kwargs={cm.META_KEY: public},
    )


async def _drive_code_mode_call(authority, hook_dispatcher, state, config, ai, tc, batch, project_slug):
    from langgraph.config import get_stream_writer

    from .code_mode.runner import drive
    from .code_mode.store import error_content
    from .tools.native_result import invoke_native, native_failure

    metadata = ai.additional_kwargs[cm.AUTH_KEY]
    original = deepcopy(tc["args"])
    try:
        cm.ReplArgs.validate_call(original)
        parsed = cm.ReplArgs.model_validate(original)
    except (TypeError, ValueError):
        return {"phase": "terminal", "status": "error", "content": error_content(
            "invalid_arguments", "REPL requires Python source up to 32 KiB and a timeout between 1 and 120 seconds.",
        )}

    cfg = config["configurable"]
    sid = str(cfg["thread_id"])
    granted = list(metadata["allowedNames"])
    scope_hash = metadata["scopeHash"]
    tools, current_scope, authority_hash = authority.current(state, config)
    trusted_target = None

    def scope_current():
        _, current, _ = authority.current(state, config)
        return current == scope_hash

    def operation_scope(name, args):
        # The driver persists this identity alongside the effective argument hash.
        # Keep a copy in this drive to catch a move between claim and native effect.
        nonlocal trusted_target
        trusted_target = authority.target_scope(name, args)
        return trusted_target

    async def decide(name, args, validate):
        result = await evaluate_tool_call(
            name, args, **_permission_context(state, config, PermissionPolicy.from_settings(), hook_dispatcher),
            validate=validate,
        )
        if result.injection is not None:
            batch["injections"].append(result.injection)
        return {"decision": result.decision, "args": result.args, "reason": result.reason,
                "value": result.value, "is_error": result.is_error}

    async def authorize(name, args):
        if name not in granted or name not in tools or not scope_current():
            return {"decision": "deny", "args": args, "reason": "Tool is outside this cell's allowed scope"}
        return await decide(name, args, lambda effective: cm.validate_inner_args(tools[name], effective))

    async def authorize_outer(args):
        return await decide(cm.REPL_NAME, args, cm.ReplArgs.validate_call)

    async def invoke(name, args, timeout_s):
        def guard():
            if not scope_current() or trusted_target != authority.target_scope(name, args):
                raise PermissionError("Code Mode authority or its tool target changed before execution")

        if name not in granted or name not in tools or not scope_current():
            return native_failure("Code Mode authority changed before the tool executed")
        cm.validate_inner_args(tools[name], args)
        try:
            ctx = _permission_context(state, config, None, hook_dispatcher)
            with prepare.bind(ctx["thread_id"], hook_dispatcher, ctx["plugin_hooks"]):
                return await invoke_native(tools[name], deepcopy(args), timeout_s, guard=guard)
        except PermissionError as exc:
            return native_failure(str(exc))

    writer = get_stream_writer()

    async def emit(event, payload):
        if scope_current():
            writer({"ginno_code_mode": {"event": event, "payload": payload}})

    result = await drive(
        project_slug=project_slug, session_id=sid, assistant_message_id=ai.id,
        outer_call_id=tc["id"], origin_turn_id=metadata["originTurnId"],
        code=parsed.code, timeout_s=parsed.timeout_s, allowed_names=granted, scope_hash=scope_hash,
        authority_hash=authority_hash if current_scope == scope_hash else None,
        authorize=authorize, invoke=invoke, emit=emit, scope_check=scope_current,
        outer_authorize=authorize_outer, operation_scope=operation_scope,
        max_result_chars=int(context_settings().get("tool_output_max_chars", 20000)),
    )
    if result.get("status") == "success" and not scope_current():
        result.update(status="error", content=error_content("scope_changed"))
    return result


def _code_mode_batch_nodes(authority, hook_dispatcher, run_tools, project_slug, catalog, all_tools):
    def wait(batch, approval, *, targeted):
        return Command(goto="code_mode_wait", update={"code_mode_batch": {
            **batch, "approval": approval, "targeted": targeted,
        }})

    def commit(batch, ai, update):
        index = batch["index"] + 1
        done = index >= len(ai.tool_calls)
        if done and batch.get("injections"):
            update["messages"] = [*update.get("messages", []), *batch["injections"]]
        update["code_mode_batch"] = None if done else {
            "assistant_id": ai.id, "index": index, "injections": batch.get("injections", []),
        }
        return Command(goto="compact_check" if done else "code_mode_batch", update=update)

    async def wait_node(state: AgentState, config=None):
        batch = state["code_mode_batch"]
        approval = batch["approval"]
        answer = interrupt(approval)
        updated = {key: value for key, value in batch.items() if key not in ("approval", "targeted")}
        keys = ("runId", "parentToolCallId", "innerCallId", "approvalId")
        if batch["targeted"]:
            if isinstance(answer, dict) and all(answer.get(key) == approval[key] for key in keys):
                from .code_mode.store import accept_approval

                sid = str(config["configurable"]["thread_id"])
                accept_approval(project_slug, sid, answer)
        else:
            if not isinstance(answer, dict) or set(keys) & answer.keys() or answer.get("decision") not in ("allow", "deny"):
                return Command(goto="code_mode_wait")
            updated["ordinary_denied"] = answer["decision"] == "deny"
        return Command(goto="code_mode_batch", update={"code_mode_batch": updated})

    async def batch_node(state: AgentState, config=None):
        batch = state.get("code_mode_batch") or {"index": 0, "injections": []}
        ai = _calling_message(state, batch.get("assistant_id"))
        tc = ai.tool_calls[batch["index"]]
        batch = {**batch, "assistant_id": ai.id, "injections": list(batch.get("injections", []))}
        name, args = tc["name"], deepcopy(tc["args"])
        if tc.get("id") not in cm.native_call_ids(ai):
            snapshot = _disclosed_state(state, config)
            deferred = snapshot is not None and snapshot["mode"] == "deferred"
            if deferred:
                sid = config["configurable"]["thread_id"]
                candidates = [tool for tool in all_tools if tool.name == name]
                if name == "relay_answer" and (relay := _relay_tool_for_session(sid, execution=True)) is not None:
                    candidates.append(relay)
                entries = _disclosure_catalog(catalog, candidates, state, config)
                reason = ("Call tool_search on its own." if name == disclosure.SEARCH
                          else _disclosure_call_error(name, entries, snapshot))
                if reason:
                    msg = _blocked_tool_msg(tc, name, f"{BLOCK_PREFIX}{name}] {reason}", _turn_agent_id(state, config))
                    return commit(batch, ai, {"messages": [msg]})
            if "ordinary_args" not in batch:
                active_policy = PermissionPolicy.from_settings()
                result = await evaluate_tool_call(name, args, **_permission_context(state, config, active_policy, hook_dispatcher))
                if result.injection is not None:
                    batch["injections"].append(result.injection)
                if result.decision == "deny":
                    msg = _blocked_tool_msg(tc, name, f"{BLOCK_PREFIX}{name}] {result.reason}", _turn_agent_id(state, config))
                    return commit(batch, ai, {"messages": [msg]})
                if result.decision == "takeover":
                    msg = ToolMessage(
                        content=_takeover_content(result.value), tool_call_id=tc["id"], name=name,
                        status="error" if result.is_error else "success",
                    )
                    return commit(batch, ai, {"messages": [msg]})
                batch["ordinary_args"] = result.args
                if prepare.needs_scope(name, result.args, result.decision):
                    try:
                        sid = config["configurable"]["thread_id"]
                        batch["ordinary_stamp"] = prepare.authority(sid, hook_dispatcher)
                        batch["ordinary_scope"] = await prepare.admission(
                            sid, name, result.args, authority.primary or authority.workspace,
                        )
                    except AccessBlocked as exc:
                        msg = _blocked_tool_msg(tc, name, str(exc), _turn_agent_id(state, config),
                                                rejection=REJECTED.rejection(exc))
                        return commit(batch, ai, {"messages": [msg]})
                    except Exception:
                        msg = _blocked_tool_msg(tc, name, str(prepare.Veto("PREPARE_UNAVAILABLE")),
                                                _turn_agent_id(state, config),
                                                rejection=REJECTED.with_reason("PREPARE_UNAVAILABLE"))
                        return commit(batch, ai, {"messages": [msg]})
                if result.decision == "ask":
                    return wait(batch, _approval_request(name, result.args, batch.get("ordinary_scope")), targeted=False)
                # Checkpoint admission before an ordinary tool's own interrupt.
                return Command(goto="code_mode_batch", update={"code_mode_batch": batch})
            if batch.get("ordinary_denied"):
                _observe_permission_denial(config, name, batch["ordinary_args"])
                msg = _blocked_tool_msg(tc, name, f"{BLOCK_PREFIX}{name}] user denied", _turn_agent_id(state, config))
                return commit(batch, ai, {"messages": [msg]})
            effective_call = {**tc, "args": deepcopy(batch["ordinary_args"])}
            messages = [
                m.model_copy(update={"tool_calls": [effective_call]}) if m.id == ai.id else m
                for m in state.get("messages", [])
            ]
            update = await run_tools({
                **state, "messages": messages, "pending_tool_calls": [deepcopy(effective_call)],
                "dispatch_stamps": {tc["id"]: batch.get("ordinary_stamp")},
                "approval_scopes": {tc["id"]: batch.get("ordinary_scope")},
            }, config)
            if effective_call != tc:
                revised = ai.model_copy(update={"tool_calls": [
                    effective_call if i == batch["index"] else call for i, call in enumerate(ai.tool_calls)
                ]})
                update["messages"] = [revised, *update["messages"]]
            return commit(batch, ai, update)

        result = await _drive_code_mode_call(authority, hook_dispatcher, state, config, ai, tc, batch, project_slug)
        if result["phase"] == "waiting_approval":
            return wait(batch, result["approval"], targeted=True)
        msg = _code_mode_result(ai, tc, content=result["content"], status=result["status"], header=result.get("header"))
        return commit(batch, ai, {"messages": [msg]})

    return batch_node, wait_node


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
    g.add_edge("tools", "compact_check")
    g.add_edge("compact_check", "agent")

    # NOTE: pending_writes intentionally stay hidden from langgraph here (the
    # checkpointer's default) — surfacing them changes resume semantics and,
    # measured, does NOT help the reconnect path anyway: an interrupt raised
    # inside the tools node gets one extra write-less checkpoint committed on
    # top of it, so get_tuple's newest entry carries no `__interrupt__` either
    # way. The reconnect path reads `get_pending_interrupt` instead.
    return g.compile(checkpointer=FileCheckpointer(project_slug=project_slug))
