"""Tool-node factory for the main agent graph.

Split out of ``graph.py`` (structural refactor, no behavior change). Every
name here is re-exported from ``ginno_runtime.graph`` so existing callers and
tests keep importing it from there.

``TOOL_HEARTBEAT_S`` deliberately stays in ``graph.py`` (tests shrink it
through ``ginno_runtime.graph.TOOL_HEARTBEAT_S``), so the factory takes the
interval as the keyword-only ``heartbeat_s`` argument.
"""

from __future__ import annotations

import asyncio
import time
from copy import deepcopy

from anyio import ClosedResourceError
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.prebuilt import ToolNode
from langgraph.prebuilt.tool_node import ToolInvocationError

from . import tool_disclosure as disclosure
from .graph_shared import (
    BLOCK_PREFIX,
    _blocked_tool_msg,
    _disclosed_state,
    _disclosure_call_error,
    _disclosure_catalog,
    _permission_context,
    _relay_tool_for_session,
    _turn_agent_id,
)
from .hooks import prepare
from .lang import t
from .mcp.registry import MCPToolTimeoutError
from .skills.policy import sticky_ref_of
from .state import AgentState
from .tool_offload import truncate as offload_truncate
from .tools import read_snapshot
from .tools.render_tools import infer_missing_widget_kind
from .truncation import truncate_tool_content
from .world_state import context_settings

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


def _tools_node_factory(all_tools, catalog=None, offload_dir=None, hook_dispatcher=None, *, heartbeat_s=30.0):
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
        digest = (state.get("approval_scopes") or {}).get(call["id"])
        browser = call["name"].startswith("browser_")
        if browser and not digest:
            digest = (state.get("cua_scopes") or {}).get(call["id"])
        if not prepare.covered(call["name"], call["args"]) and not (browser and digest):
            return await wrapper(request, execute)
        ctx = _permission_context(state, request.runtime.config, None, hook_dispatcher)
        stamp = (state.get("dispatch_stamps") or {}).get(call["id"])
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
                        await asyncio.sleep(heartbeat_s)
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
                if pending and all(tc.get("name") == disclosure.SEARCH for tc in pending):
                    names = set(snapshot.get("discoverable", []))
                    entries = _disclosure_catalog(catalog, [tool for tool in all_tools if tool.name in names], state, config)
                    messages = []
                    updated = snapshot
                    for tc in pending:
                        message, updated = disclosure.search(entries, updated, tc)
                        messages.append(message)
                    return {"messages": messages, "tool_disclosure": updated}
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
