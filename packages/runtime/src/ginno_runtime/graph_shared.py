"""Shared node helpers for the main agent graph.

Split out of ``graph.py`` (structural refactor, no behavior change). Every
name here is re-exported from ``ginno_runtime.graph`` so existing callers and
tests keep importing it from there.
"""

from __future__ import annotations

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from . import agents as agents_reg
from . import jsonx
from . import tool_disclosure as disclosure
from .graph_prompts import tool_allowed
from .permission.policy import PermissionPolicy, is_bypass_permissions
from .server_shared import _SESSIONS
from .skills.policy import sticky_skill_allowed
from .state import AgentState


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
