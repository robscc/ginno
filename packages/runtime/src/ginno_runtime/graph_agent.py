"""Agent node factory for the main agent graph.

Split out of ``graph.py`` (structural refactor, no behavior change). Every
name here is re-exported from ``ginno_runtime.graph`` so existing callers and
tests keep importing it from there.

``_ainvoke_rate_limited`` deliberately stays in ``graph.py`` (its module
globals are monkeypatched through ``ginno_runtime.graph`` by tests), so the
factory takes it as the keyword-only ``ainvoke`` callable.
"""

from __future__ import annotations

import time
import uuid
from copy import deepcopy

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from . import tool_disclosure as disclosure
from .code_mode import contract as cm
from .graph_messages import (
    _annotate_turn_tools,
    _wrap_steered_for_model,
    collect_turn_images,
    focus_mcp_page,
    strip_old_images,
    strip_tool_code_markers,
    strip_tool_image_markers,
    text_of_content,
)
from .graph_models import _is_anthropic_model, _mark_cache_tail, _system_message
from .graph_prompts import _allowed_tool_names, build_stable_system, tool_allowed
from .graph_shared import (
    _EMPTY_REPLY_MAX_NUDGES,
    _EMPTY_REPLY_NUDGE,
    _disclosed_state,
    _disclosure_catalog,
    _relay_tool_for_session,
    _resolve_agent,
    _skill_extra_allow,
    _turn_agent_id,
)
from .reasoning_mode import persistent_chat
from .server_shared import _TURN_IMAGE_BASELINE, steer_drain, steer_messages
from .state import AgentState
from .tokens import estimate_messages_tokens
from .tools import read_snapshot
from .tools.image_tools import IMAGE_TOOL_NAME
from .world_state import context_settings

def agent_node_factory(model_getter, all_tools, router=None, tool_selector=None, code_mode=None, catalog=None, *, ainvoke):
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
        history = focus_mcp_page(history, thread_id)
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
                return await ainvoke(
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
                return await ainvoke(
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
