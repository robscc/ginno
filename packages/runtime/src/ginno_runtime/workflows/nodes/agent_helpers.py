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


def resolve_agent(agent_id: str | None):
    """Resolve a DSL agent reference to an existing agent, with fallback.

    Returns ``(agent, warning)`` — ``warning`` is a human-readable string when
    the reference had to be substituted (callers surface it as a run event /
    log line), or None on exact resolution. ``(None, msg)`` only when NO
    agents exist at all; callers decide how to fail then.
    """
    from ... import agents as agents_reg

    if agent_id:
        agent = agents_reg.get_agent(agent_id)
        # 归档角色视同不存在（P04-05：归档后暂停新调用）。工作流**定义**里的
        # 引用只是静态引用，不阻塞归档；真正执行到该节点时走下方回退并留警告。
        if agent and not getattr(agent, "archived_at", None):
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
