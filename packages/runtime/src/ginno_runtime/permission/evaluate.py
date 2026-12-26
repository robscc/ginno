"""Shared per-call admission for graph tools and Code Mode host requests."""

from __future__ import annotations

import logging
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Callable, Literal

from langchain_core.messages import HumanMessage
from pydantic import ValidationError

from ..graph_prompts import tool_allowed
from ..hooks.dispatcher import HookEvent
from ..lang import t
from ..mods import events
from ..server_shared import STEER_CONTEXT_KEY
from ..tools.artifact_tools import ARTIFACT_TOOL_NAMES
from ..tools.ask_tools import ASK_TOOL_NAMES
from ..tools.goal_tools import GOAL_TOOL_NAMES
from ..tools.render_tools import RENDER_TOOL_NAMES
from ..tools.skill_tools import SKILL_TOOL_NAMES
from ..tools.todo_tools import TODO_TOOL_NAMES
from ..tools.workflow_tools import WORKFLOW_DEV_TOOL_NAMES, WORKFLOW_TOOL_NAMES
from .policy import PermissionPolicy

log = logging.getLogger("ginno.mods")


@dataclass
class ToolDecision:
    decision: Literal["allow", "deny", "ask", "takeover"]
    args: dict
    reason: str = ""
    value: Any = None
    is_error: bool = False
    injection: HumanMessage | None = None


async def evaluate_tool_call(
    name: str,
    args: dict,
    *,
    agent,
    extra: list[str],
    policy: PermissionPolicy,
    hook_dispatcher,
    thread_id: str,
    plugin_hooks: bool,
    bypass: bool,
    can_takeover: bool = True,
    validate: Callable[[dict], None] | None = None,
) -> ToolDecision:
    if name in RENDER_TOOL_NAMES:
        return ToolDecision("allow", args)
    # 角色 tools_allow ∩ 技能 extra 是能力边界，不是「要不要弹窗问用户」的权限模式：
    # bypass 只跳过 ask/deny 规则，不跳过它。请求清单里没有的工具（例如角色已撤销、
    # 技能激活也恢复不了的 write_file），模型硬调时在 bypass 下同样拒绝，否则仍会真执行。
    if not tool_allowed(agent, name, extra):
        role = agent.name if agent else None
        return ToolDecision(
            "deny",
            args,
            t(
                f"{name} is not available to {role or 'this agent'}. "
                "Use one of your available tools, or answer directly.",
                f"{name} 不可用于 {role or '此角色'}。请改用你可用的工具，或直接回答。",
            ),
        )
    if name == "install_skills" and "agent_id" in args:
        return ToolDecision("deny", args, "install_skills cannot select an agent")
    skill_owned = name in SKILL_TOOL_NAMES and not (
        name == "install_skills" and str(args.get("target") or "") in ("repo", "agent")
    )
    if skill_owned or name in (
        TODO_TOOL_NAMES
        | GOAL_TOOL_NAMES
        | WORKFLOW_TOOL_NAMES
        | ARTIFACT_TOOL_NAMES
        | WORKFLOW_DEV_TOOL_NAMES
        | ASK_TOOL_NAMES
    ):
        return ToolDecision("allow", args)
    if validate:
        try:
            validate(deepcopy(args))
        except (ValidationError, TypeError, ValueError):
            return ToolDecision("deny", args, "arguments do not match the tool schema")

    if hook_dispatcher:
        results = await hook_dispatcher.dispatch(
            HookEvent(name="PreToolUse", context={"tool": name, "args": deepcopy(args)}),
            matcher=name,
            plugin_hooks=plugin_hooks,
        )
        for result in results:
            if result.block:
                return ToolDecision("deny", args, f"hook blocked: {result.reason}")

    mod_args = deepcopy(args)
    try:
        action = await events.dispatch_tool_call(thread_id, name, mod_args)
    except Exception:
        action = None
    injection = None
    if isinstance(action, dict):
        if action.get("deny"):
            return ToolDecision("deny", args, f"mod denied: {action['deny']}")
        result = action.get("result")
        if can_takeover and isinstance(result, dict) and "value" in result:
            return ToolDecision(
                "takeover", args, value=result["value"], is_error=bool(result.get("isError"))
            )
        rewritten = action.get("args")
        if isinstance(rewritten, dict) and rewritten and rewritten != args:
            args = deepcopy(rewritten)
            if validate:
                try:
                    validate(deepcopy(args))
                except (ValidationError, TypeError, ValueError):
                    return ToolDecision("deny", args, "mod arguments do not match the tool schema")
        text = action.get("inject")
        if isinstance(text, str) and text.strip():
            mod = action.get("mod") or ""
            injection = HumanMessage(
                content=f'Message from the "{mod}" mod:\n{text}' if mod else text,
                additional_kwargs={STEER_CONTEXT_KEY: {"origin": "mod", "mod": mod}},
            )

    check_args = deepcopy(args)
    try:
        check = await events.dispatch_tool_check(thread_id, name, check_args)
    except Exception:
        check = None
    if isinstance(check, dict) and check.get("decision") in ("deny", "ask"):
        reason = check.get("reason") or "denied by mod (tool.check)"
        if check["decision"] == "ask":
            log.warning(
                "mods tool.check ask treated as deny session=%s tool=%s reason=%s",
                thread_id,
                name,
                reason,
            )
        return ToolDecision("deny", args, f"mod denied: {reason}")

    decision = "allow" if bypass else policy.decide(name, repr(args))
    return ToolDecision(
        decision, args, "policy denied" if decision == "deny" else "", injection=injection
    )
