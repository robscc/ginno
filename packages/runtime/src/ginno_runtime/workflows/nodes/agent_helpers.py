"""Shared helpers for agent-style nodes (moved out of ``compiler`` in round 3)."""

from __future__ import annotations

import re

from ginno_runtime import jsonx as json

from ...graph import build_agent_system_prompt
from ...lang import t

# Marker the step system prompt asks the model to use for context write-back.
WRITE_OPEN = "WRITE_JSON"

# Fallback order when a DSL references an agent that doesn't exist (2026-08-10
# incident: an LLM-drafted sample DSL invented role names like
# 'research-planner' and the run died at fork time before the first node).
_FALLBACK_PREFERENCE = ("dev", "research", "writer")

# 可识别的错误码（与会话守卫 sessions.AGENT_ARCHIVED_* 同码，前端 / 日志按码识别）
AGENT_ARCHIVED_CODE = "AGENT_ARCHIVED"


class ArchivedAgentRefused(Exception):
    """A step that **explicitly** names an archived agent refuses to run.

    执行边界（P04-05）：归档角色「可读不可执行」。DSL 里没写 / 写错（不存在的
    id）的角色照旧走 resolve_agent 回退并留警告；但点名了归档角色的步骤既不改派
    别人、也不调用模型，直接以本异常让节点失败——异常从节点包装层抛出，位于
    retry / on_error 边界**之外**，重试与 on_error=continue 都不会稀释它。
    恢复路径：设置 → 智能体 恢复该角色（POST /api/agents/{id}/restore）后，
    对失败运行「从失败步骤重试」或重新运行即可。
    """

    code = AGENT_ARCHIVED_CODE

    def __init__(self, agent_id: str, node_id: str | None = None):
        self.agent_id = agent_id
        self.node_id = node_id
        where = f"step '{node_id}' " if node_id else ""
        super().__init__(
            f"{AGENT_ARCHIVED_CODE}: {where}explicitly references archived agent "
            f"'{agent_id}'; the step did not run, no other agent was substituted "
            f"and no model call was made. Restore the agent in Settings → Agents "
            f"then retry the failed step."
        )
        self.message_zh = (
            f"{AGENT_ARCHIVED_CODE}: {where}明确引用了已归档的角色「{agent_id}」，"
            f"该步骤未执行：未改派其他角色，也未调用模型。"
            f"请到 设置 → 智能体 恢复该角色后重试失败的步骤。"
        )
        # 运行错误是单一字符串（run.error / error 事件），中英并列保证可读。
        self.args = (f"{self.args[0]}\n{self.message_zh}",)


def guard_archived_agent_ref(node: dict) -> None:
    """Raise :class:`ArchivedAgentRefused` when ``node`` explicitly names an
    archived agent. Called by the node dispatcher (BaseNode.make_node) BEFORE
    validation / supervisor / result-cache / retry, so no path (cache replay,
    parallel gather, on_error, supervisor skip) can bypass it. Team-member
    nodes do not use ``agent`` (the goal goes to the member instance) and are
    exempt."""
    aid = node.get("agent")
    if not (isinstance(aid, str) and aid.strip()):
        return
    tm = node.get("team_member")
    if isinstance(tm, dict) and str(tm.get("team_id") or "").strip():
        return
    from ... import agents as agents_reg

    agent = agents_reg.get_agent(aid)
    if agent and getattr(agent, "archived_at", None):
        raise ArchivedAgentRefused(aid, node.get("id"))


def resolve_agent(agent_id: str | None):
    """Resolve a DSL agent reference to an existing agent, with fallback.

    Returns ``(agent, warning)`` — ``warning`` is a human-readable string when
    the reference had to be substituted (callers surface it as a run event /
    log line), or None on exact resolution. ``(None, msg)`` only when NO
    agents exist at all; callers decide how to fail then.

    An **archived** agent is not "missing": naming one raises
    :class:`ArchivedAgentRefused` instead of falling back to somebody else.
    Only an unknown id (old typo / invented role) keeps the fallback below.
    """
    from ... import agents as agents_reg

    if agent_id:
        agent = agents_reg.get_agent(agent_id)
        # P04-05：归档后暂停新调用。工作流**定义**里的引用只是静态引用，不阻塞
        # 归档；执行到该节点时点名归档角色 → 拒绝执行（不改派、不调模型）。
        if agent and getattr(agent, "archived_at", None):
            raise ArchivedAgentRefused(agent_id)
        if agent:
            return agent, None
    for cand in _FALLBACK_PREFERENCE:
        fb = agents_reg.get_agent(cand)
        if fb and getattr(fb, "archived_at", None):
            continue
        if fb:
            if agent_id:
                return fb, t(
                    f"agent '{agent_id}' not found, fell back to '{cand}'",
                    f"agent '{agent_id}' 不存在，已回退到 '{cand}'",
                )
            return fb, t(
                f"no agent specified, using default '{cand}'",
                f"未指定 agent，使用默认 '{cand}'",
            )
    lst = agents_reg.list_agents()  # 默认排除归档
    if lst:
        fb = lst[0]
        if agent_id:
            return fb, t(
                f"agent '{agent_id}' not found, fell back to '{fb.id}'",
                f"agent '{agent_id}' 不存在，已回退到 '{fb.id}'",
            )
        return fb, t(
            f"no agent specified, using default '{fb.id}'",
            f"未指定 agent，使用默认 '{fb.id}'",
        )
    return None, (
        t(
            f"agent '{agent_id}' not found and the system has no agents at all",
            f"agent '{agent_id}' 不存在且系统中没有任何 agent",
        )
        if agent_id
        else t("the system has no agents at all", "系统中没有任何 agent")
    )


def build_system(goal: str, context: dict, agent) -> str:
    base = build_agent_system_prompt(agent, "default", [], query="")
    return (
        f"{base}\n\n"
        "## Your step goal\n"
        f"{goal}\n\n"
        "## Current workflow context\n"
        f"{json.dumps(context, ensure_ascii=False)}\n\n"
        "Use your tools as needed to achieve the goal. When you are done, if this "
        "step must update the workflow context, end your reply with a single JSON "
        "object on its own line prefixed by WRITE_JSON containing ONLY the fields to "
        "write, e.g. `WRITE_JSON {\"drafts\": [\"...\"]}`. Do not wrap it in code fences."
    )


def extract_write_json(text: str) -> str | None:
    """Return the first brace-balanced JSON object following WRITE_OPEN (string-aware)."""
    i = text.find(WRITE_OPEN)
    if i < 0:
        return None
    j = text.find("{", i + len(WRITE_OPEN))
    if j < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for k in range(j, len(text)):
        c = text[k]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[j : k + 1]
    return None


def record_model_usage(resp, usage_attr: dict | None, model_override: str | None = None) -> dict:
    """Record one workflow LLM call into the global usage log and return the
    normalized usage dict (``{}`` when the response carries no usage_metadata).

    Workflow execution is part of the whole-account usage (usage-stats-design
    §3.6, source=workflow); attribution (provider/model/session/run) comes from
    ``usage_attr`` — run nodes pass ``run_ctx["usage_attr"]`` (stamped by the
    API-layer driver before the engine starts), synthesis passes its own dict.
    Best-effort like all telemetry: the store never raises.
    """
    from ... import usage as usage_mod
    from ... import usage_store

    u = usage_mod.extract_usage(resp)
    if not u:
        return {}
    attr = usage_attr or {}
    usage_store.record(
        input_tokens=u["input_tokens"],
        output_tokens=u["output_tokens"],
        cache_read_tokens=u["cache_read_tokens"],
        cache_creation_tokens=u["cache_creation_tokens"],
        provider=attr.get("provider") or "",
        model=model_override or attr.get("model") or "",
        source="workflow",
        session_id=attr.get("session_id") or None,
        agent_id=attr.get("agent_id") or None,
        turn_id=attr.get("run_id") or None,
    )
    return u


def parse_writes(text: str) -> dict:
    if not text:
        return {}
    frag = extract_write_json(text)
    if not frag:
        return {}
    try:
        data = json.loads(frag)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}
