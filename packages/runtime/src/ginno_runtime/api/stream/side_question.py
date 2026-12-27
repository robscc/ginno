"""侧问（side question，docs/design/side-question-design.md）。

用户「顺便问一下」：从最近一个**已提交的会话边界**（主回合运行中时 = 主回合
开始时刻的 checkpoint 快照；空闲时 = 提问时刻的整份已提交历史）分叉出一个
一次性、只读的旁路回合作答。入口常驻，只有压缩中 / 远程 / 只读会话 / 已有
另一个侧问在跑时不可用（见 :func:`gate`）。

刻意**不**走 ``dispatch_stream_graph`` / ``run_turn``：staged 引擎与全局注册表
（``_RUNNING_TURNS`` / ``_TURN_STOP`` / 遗言 / 停车登记 / steer stash）深度
耦合，第二个图回合会把主回合的这些登记项改写掉。这里是一个独立的轻量循环：

- **不写回**：没有任何 checkpointer 参与——快照按值读出，侧问的消息只活在
  本函数的局部列表里；主会话的 messages 通道 / checkpoint / state 不变。
- **只读**：只绑定 ``BTW_READ_TOOLS``（纯读取工具），且每次调用仍过既有权限
  系统 ``evaluate_tool_call``——``ask`` 在侧问里一律按拒绝处理（绝不弹审批）。
- **不阻塞主回合**：独立 task，事件全部走独立事件名（``btw.*``），与主回合
  事件流互不干涉；主回合停止时随之取消（经 ``_TURN_STOP`` 事件观察）。
- **归账**：用量记录 ``source="btw"``、``turn_id=<btw_id>``，不计入主回合。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from collections.abc import Callable
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode

from ... import server_shared as shared
from ... import usage
from ...graph import _resolve_agent, _tool_error_reply
from ...lang import t
from ...permission.evaluate import evaluate_tool_call
from ...permission.policy import PermissionPolicy
from ...service_tier import request_options
from ...session_meta import resolve_session_model
from ...tools.builtin import build_builtin_tools
from ...truncation import truncate_tool_content
from ...world_state import context_settings

#: 用量归账来源标记（usage log 的 ``source`` 列；usage.NON_CONTEXT_SOURCES 同步收录）。
BTW_SOURCE = "btw"

#: 侧问可见并可调用的**纯读取**工具白名单。写类（write_file / edit_file）、
#: 执行类（bash）、外部副作用类（MCP / 浏览器 / web_search / 渲染输出）一律不绑定。
BTW_READ_TOOLS: tuple[str, ...] = ("read_file", "glob_files", "grep_files")

#: 侧问回合的工具循环步数上限——旁路问答不该变成长任务。
BTW_MAX_STEPS = 8

_DENIED_EN = (
    "[blocked:{tool}] Side questions are read-only: this operation needs approval or "
    "is outside the read-only tool set (read_file, glob_files, grep_files). "
    "Tell the user to ask for it in the main conversation instead."
)
_DENIED_ZH = (
    "[blocked:{tool}] 侧问是只读旁路：该操作需要审批或不在只读工具集"
    "（read_file、glob_files、grep_files）内。请告诉用户改在主对话中提出。"
)

_SYSTEM_EN = (
    "You are answering a SIDE QUESTION the user asked about this conversation. "
    "You see the conversation as it stood when the question was asked; the main "
    "turn may still be running, and you cannot see or affect what it is doing now.\n"
    "Rules:\n"
    "1. Answer the side question directly and concisely, in the user's language.\n"
    "2. You may only READ, using: read_file, glob_files, grep_files. Never modify "
    "files, run commands, or do anything with side effects — if asked to, say it is "
    "out of scope for a side question.\n"
    "3. Your answer is NOT added to the main conversation, so state facts fully "
    "rather than referring to things 'above'."
)
_SYSTEM_ZH = (
    "你正在回答用户提出的一个「侧问」。你看到的是提问时刻的对话快照；主回合"
    "可能仍在运行，你看不到、也不能影响它此刻在做的事。\n"
    "规则：\n"
    "1. 用用户的语言直接、简洁地回答侧问。\n"
    "2. 你只能读取，可用工具：read_file、glob_files、grep_files。不要修改文件、"
    "执行命令或做任何有副作用的操作——若被要求，请说明这超出侧问范围。\n"
    "3. 你的回答不会进入主对话，请把事实说完整，不要引用「上文」。"
)


@dataclass
class BtwRun:
    """一个进行中的侧问回合（每会话同时最多一个）。"""

    btw_id: str
    session_id: str
    question: str
    main_turn_id: str
    task: asyncio.Task | None = None
    #: 主回合的协作停止事件（按对象引用观察；主回合被停止时置位）。
    stop_evt: asyncio.Event | None = None
    #: 取消原因："user"（用户取消侧问）| "main_stopped"（主回合被停止）。
    cancel_reason: str = "user"
    #: 侧问自身产生的 token 用量（btw.end 回执带上，便于测试与展示）。
    usage: dict = field(default_factory=dict)


#: session_id → 进行中的侧问。注册与注销都校验对象同一性（旧回合的 finally
#: 不得误删新回合）。并发安全：仅在事件循环内读写。
_ACTIVE: dict[str, BtwRun] = {}


def active_btw(session_id: str) -> BtwRun | None:
    run = _ACTIVE.get(session_id)
    if run is not None and run.task is not None and run.task.done():
        return None
    return run


def active_btw_count() -> int:
    """Count live side questions, ignoring finished tasks awaiting cleanup."""
    return sum(active_btw(sid) is not None for sid in _ACTIVE)


def _unregister(run: BtwRun) -> None:
    if _ACTIVE.get(run.session_id) is run:
        _ACTIVE.pop(run.session_id, None)


def _readonly(session: dict, session_id: str) -> bool:
    """只读会话（跨设备镜像 / 角色归档 / 身份失效）不接受侧问。"""
    if session.get("agent_readonly"):
        return True
    try:
        from ...api.sessions._base import archived_session_agent

        if archived_session_agent(session):
            return True
    except Exception:  # noqa: BLE001 — 守卫自身不拖垮侧问
        pass
    try:
        from ...session_sync import authority

        return authority.readonly_reason(session_id) is not None
    except Exception:  # noqa: BLE001 — 索引读不到时不否决
        return False


def gate(session: dict | None, session_id: str) -> str | None:
    """侧问是否可用。返回拒绝原因的 i18n key，``None`` 表示可用。

    入口常驻：主回合空闲、等待确认（停车）时同样可用，快照取当时已提交的
    历史；只有远程 / 渠道 / 只读会话、正在压缩、已有另一个侧问在进行时拒绝。
    """
    if not session_id:
        return "stream.btw_unavailable"
    session = session or {}
    if (
        session.get("remote_peer")
        or session.get("type") not in (None, "", "main")
        or session.get("channel")
        or _readonly(session, session_id)
    ):
        return "stream.btw_unavailable"
    if session_id in shared._COMPACTING:
        return "stream.busy_compacting"
    if active_btw(session_id) is not None:
        return "stream.btw_busy"
    return None


async def fork_messages(session: dict, session_id: str, main_turn_id: str) -> list[BaseMessage]:
    """主回合开始时刻的会话消息（只读快照，按值返回，绝不写回）。

    checkpoint 每个 superstep 提交一次，所以最新 checkpoint 已含主回合进行中
    的消息；「最近一个已提交的会话边界」= 主回合入口那条 HumanMessage
    （id == 运行中 turn id）**之前**的全部消息。找不到该条（入口尚未提交 /
    续跑段）则取整个已提交历史——两种情况下都不含主回合自己的产出。
    """
    graph = session.get("graph")
    saver = getattr(graph, "checkpointer", None)
    aget = getattr(saver, "aget_tuple", None)
    if aget is None:
        return []
    saved = await aget({"configurable": {"thread_id": session_id}})
    values = (getattr(saved, "checkpoint", None) or {}).get("channel_values") or {}
    msgs: list[BaseMessage] = [m for m in (values.get("messages") or []) if isinstance(m, BaseMessage)]
    cut = next((i for i, m in enumerate(msgs) if main_turn_id and m.id == main_turn_id), None)
    if cut is not None:
        msgs = msgs[:cut]
    return [m for m in msgs if not isinstance(m, SystemMessage)]


def build_read_tools(session: dict) -> list:
    """按会话的工作区 / 挂载目录构造只读工具，并再次按白名单收窄。"""
    tools = build_builtin_tools(
        session.get("workspace") or None,
        context_dirs=session.get("context_dirs") or None,
        primary_path=session.get("primary_path") or None,
        # 绑定会话作用域（tools/session_scope）：侧问与主回合同一份授权，回合中
        # 撤销的目录侧问也立即读不到；无 session_id 的调用方行为不变。
        session_id=session.get("session_id") or None,
    )
    return [tool for tool in tools if tool.name in BTW_READ_TOOLS]


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"
        )
    return "" if content is None else str(content)


async def _emit(session_id: str, event: str, data: dict) -> None:
    await shared._push_session_event(session_id, event, data)


class _BtwState(TypedDict):
    """侧问小图的状态：只活在内存（InMemorySaver + 每次侧问独立的 thread）。"""

    messages: Annotated[list, add_messages]
    #: 被权限系统 / 白名单拒绝的调用回执——排在获准工具的结果之后一并交给模型。
    blocked: list[ToolMessage]


def _build_btw_graph(
    tools: list,
    *,
    session_id: str,
    btw_id: str,
    model_step: Callable,
    deny_reason: Callable,
    runner: ToolNode,
    max_chars: int,
) -> Any:
    """agent → guard → tools → agent 的最小只读循环。

    为什么还要一张图：ToolNode 必须在 langgraph 运行时内执行（它从 config 取
    runtime/store），图外直接 ainvoke 会抛 ``Missing required config key``。
    这张图用 InMemorySaver、每个侧问一个独立 thread_id，没有任何磁盘写入，
    也没有 permission 节点——审批在 guard 里一律转拒绝。"""

    async def agent(state: _BtwState) -> dict:
        return {"messages": [await model_step(list(state["messages"]))], "blocked": []}

    async def guard(state: _BtwState) -> dict:
        last = state["messages"][-1]
        kept, blocked = [], []
        for tc in getattr(last, "tool_calls", None) or []:
            name, args, call_id = tc.get("name", ""), tc.get("args") or {}, tc.get("id") or ""
            await _emit(session_id, "btw.tool", {
                "btw_id": btw_id, "id": call_id, "name": name, "args": args, "status": "running",
            })
            reason = await deny_reason(name, args)
            if reason is None:
                kept.append(tc)
                continue
            blocked.append(ToolMessage(
                content=reason, tool_call_id=call_id, name=name, status="error",
            ))
            await _emit(session_id, "btw.tool", {
                "btw_id": btw_id, "id": call_id, "name": name, "status": "blocked",
            })
        if not blocked:
            decision["next"] = "tools" if kept else END
            return {}
        # 全部调用被拒：跳过 tools，把拒绝回执交回模型让它改口作答。
        ai = last.model_copy(update={"tool_calls": kept})
        if kept:
            decision["next"] = "tools"
            return {"messages": [ai], "blocked": blocked}
        # tools 节点被跳过：拒绝回执在这里直接交给模型。
        decision["next"] = "agent"
        return {"messages": [ai, *blocked], "blocked": []}

    async def tools(state: _BtwState) -> dict:
        out = await runner.ainvoke(state)
        msgs: list[ToolMessage] = []
        for m in (out or {}).get("messages", []):
            content = truncate_tool_content(_text_of(getattr(m, "content", "")), max_chars)
            if isinstance(m, ToolMessage):
                msgs.append(ToolMessage(
                    content=content, tool_call_id=m.tool_call_id, name=m.name,
                    status=getattr(m, "status", None),
                ))
            else:
                msgs.append(m)
        for m in msgs:
            if isinstance(m, ToolMessage):
                await _emit(session_id, "btw.tool", {
                    "btw_id": btw_id, "id": m.tool_call_id, "name": m.name,
                    "status": "error" if m.status == "error" else "done",
                })
        return {"messages": [*msgs, *state.get("blocked", [])], "blocked": []}

    # 路由决定写在闭包里而不是 state：条件边的路由函数读到的是 guard **之前**
    # 的通道值（实测：guard 把被拒调用剔掉后路由仍看见原 tool_calls），
    # 而 guard 与路由在同一条线性图上顺序执行，闭包即本次调用的真值。
    decision = {"next": END}

    def after_guard(_state: _BtwState) -> str:
        return decision["next"]

    g = StateGraph(_BtwState)
    g.add_node("agent", agent)
    g.add_node("guard", guard)
    g.add_node("tools", tools)
    g.add_edge(START, "agent")
    g.add_edge("agent", "guard")
    g.add_conditional_edges("guard", after_guard, {"tools": "tools", "agent": "agent", END: END})
    g.add_edge("tools", "agent")
    return g.compile(checkpointer=InMemorySaver())


async def run_side_question(
    session: dict,
    session_id: str,
    btw_id: str,
    question: str,
    main_turn_id: str,
) -> None:
    """执行一个侧问回合并广播 ``btw.*`` 事件。调用方负责 gate + 注册 + spawn。"""
    run = _ACTIVE.get(session_id)
    model = session.get("model")
    # 主回合没在跑（空闲 / 停车）时 _TURN_STOP 可能残留上一回合的停止信号：
    # 它不是这次侧问的伴生回合，不能被它立刻取消。
    stop_evt = shared._TURN_STOP.get(session_id) if main_turn_id else None
    if stop_evt is not None and stop_evt.is_set():
        stop_evt = None
    if run is not None:
        run.stop_evt = stop_evt
    if model is None:
        if run is not None:
            _unregister(run)
        await _emit(session_id, "btw.end", {
            "btw_id": btw_id, "status": "error",
            "message": "session model unavailable", "i18n_key": "stream.btw_no_model",
        })
        return

    turn_usage: dict = {}
    main_stopped = False

    async def _deny_reason(name: str, args: dict) -> str | None:
        """None = 可执行；否则是回给模型的拒绝原因。白名单之外的调用根本
        没有绑定，模型幻觉出来的名字同样落这里。"""
        if name not in by_name:
            return t(_DENIED_EN, _DENIED_ZH).format(tool=name)
        decision = await evaluate_tool_call(
            name, args,
            agent=agent, extra=[], policy=PermissionPolicy.from_settings(),
            hook_dispatcher=shared._hooks, thread_id=session_id,
            plugin_hooks=True, bypass=False, can_takeover=False,
        )
        if decision.decision == "allow":
            return None
        return (
            f"[blocked:{name}] {decision.reason}"
            if decision.reason else t(_DENIED_EN, _DENIED_ZH).format(tool=name)
        )

    async def model_step(msgs: list) -> AIMessage:
        nonlocal turn_usage
        final: Any = None
        async for chunk in bound.astream(msgs, **opts):
            final = chunk if final is None else final + chunk
            delta = _text_of(getattr(chunk, "content", None))
            if delta:
                await _emit(session_id, "btw.delta", {"btw_id": btw_id, "content": delta})
        if final is None:
            return AIMessage(content="")
        u = usage.extract_usage(final)
        if u:
            for k, v in u.items():
                turn_usage[k] = int(turn_usage.get(k, 0)) + int(v or 0)
        return final if isinstance(final, AIMessage) else AIMessage(
            content=_text_of(getattr(final, "content", "")),
            tool_calls=list(getattr(final, "tool_calls", None) or []),
            id=getattr(final, "id", None),
        )

    # 主回合被停止 → 侧问随之取消（观察同一个 stop 事件对象；主回合正常
    # 结束只 pop 不 set，侧问继续答完）。
    this_task = asyncio.current_task()

    async def watch_main_stop() -> None:
        nonlocal main_stopped
        if stop_evt is None:
            return
        await stop_evt.wait()
        main_stopped = True
        if run is not None:
            run.cancel_reason = "main_stopped"
        if this_task is not None:
            this_task.cancel()

    watcher = asyncio.create_task(watch_main_stop())

    async def finish(data: dict) -> None:
        """终态帧：先注销再发——客户端收到 btw.end 时槽位必然已释放（紧随其后的
        新侧问不会再撞到 stale 的 busy）。"""
        if run is not None:
            _unregister(run)
        await _emit(session_id, "btw.end", {"btw_id": btw_id, **data})

    try:
        tools = build_read_tools(session)
        by_name = {tool.name: tool for tool in tools}
        bound = model
        if tools and callable(getattr(model, "bind_tools", None)):
            bound = model.bind_tools(tools)
        opts = request_options(bound, session.get("turn_service_tier"))
        agent = _resolve_agent(session.get("agent_id") or "")
        max_chars = int(context_settings().get("tool_output_max_chars", 20000))
        runner = ToolNode(tools, handle_tool_errors=_tool_error_reply)
        graph = _build_btw_graph(
            tools, session_id=session_id, btw_id=btw_id, model_step=model_step,
            deny_reason=_deny_reason, runner=runner, max_chars=max_chars,
        )
        snapshot = [
            SystemMessage(content=t(_SYSTEM_EN, _SYSTEM_ZH)),
            *(await fork_messages(session, session_id, main_turn_id)),
            HumanMessage(content=question, id=f"{btw_id}-q"),
        ]

        config = {
            "configurable": {"thread_id": f"{session_id}::btw::{btw_id}"},
            "recursion_limit": BTW_MAX_STEPS * 3 + 2,
        }
        final_state = await graph.ainvoke({"messages": snapshot, "blocked": []}, config)
        if turn_usage:
            _record_usage(session, session_id, btw_id, turn_usage)
        last = (final_state.get("messages") or [None])[-1]
        if getattr(last, "tool_calls", None):
            raise RuntimeError("side question ended with pending tool calls")
        await finish({
            "status": "completed",
            **({"usage": turn_usage} if turn_usage else {}),
        })
    except asyncio.CancelledError:
        if turn_usage:
            _record_usage(session, session_id, btw_id, turn_usage)
        await finish({
            "status": "stopped",
            "i18n_key": "stream.btw_main_stopped" if main_stopped else "stream.btw_stopped",
        })
        raise
    except Exception as exc:  # noqa: BLE001 — 旁路失败只回报给侧问卡片
        if turn_usage:
            _record_usage(session, session_id, btw_id, turn_usage)
        shared._log.warning("side_question_failed session=%s btw=%s err=%r", session_id, btw_id, exc)
        step_limit = type(exc).__name__ == "GraphRecursionError"
        await finish({
            **({"i18n_key": "stream.btw_step_limit"} if step_limit else {
                "i18n_key": "stream.btw_failed", "params": {"error": f"{type(exc).__name__}: {exc}"[:200]},
            }),
            "status": "error",
        })
    finally:
        watcher.cancel()


def _record_usage(session: dict, session_id: str, btw_id: str, u: dict) -> None:
    """侧问用量落 usage log：source="btw"、turn_id=侧问 id，与主回合可区分。"""
    provider, model = resolve_session_model(session_id, session)
    from ... import usage_store

    usage_store.record(
        input_tokens=u.get("input_tokens", 0),
        output_tokens=u.get("output_tokens", 0),
        cache_read_tokens=u.get("cache_read_tokens", 0),
        cache_creation_tokens=u.get("cache_creation_tokens", 0),
        reasoning_tokens=u.get("reasoning_tokens", 0),
        provider=provider, model=model, source=BTW_SOURCE,
        session_id=session_id, project_slug=session.get("project_slug") or None,
        agent_id=session.get("agent_id") or None, turn_id=btw_id,
    )


def cancel(session_id: str) -> bool:
    """取消进行中的侧问（用户点取消 / 主回合停止的显式入口）。幂等。"""
    run = active_btw(session_id)
    if run is None or run.task is None:
        return False
    run.task.cancel()
    return True
