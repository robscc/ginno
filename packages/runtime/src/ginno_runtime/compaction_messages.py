"""压缩用消息辅助：转录序列化、来源判定、消息复制（从 compaction.py 拆出，纯搬移）。

compaction 继续 re-export 全部符号，外部调用方零改动。
"""

from __future__ import annotations

import re
import uuid

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from . import jsonx
from .context_activity import LEGACY_WS_UPDATE_MARKERS
from .graph_messages import text_of_content
from .server_shared import STEER_CONTEXT_KEY
from .tools.ask_tools import ASK_TOOL_NAMES
from .world_state import ALL_CONTEXT_PREFIXES, MID_COMPACT_PREFIX, SUMMARY_MSG_PREFIX


_HANDOFF_ENVELOPE = re.compile(
    r"<ginno_(?:worker_assign|worker_result|subagent_brief|subagent_result|plan_update)(?=[\s>])"
)


def _human_source(message: HumanMessage, text: str) -> str:
    metadata = message.additional_kwargs
    # Machine receipts can also use the steer queue. Read their own markers first.
    if any(
        metadata.get(key) for key in ("ginno_task_event", "ginno_task_events", "ginno_lastwords")
    ):
        return "background_task"
    if any(
        metadata.get(key)
        for key in ("ginno_worker_msg", "ginno_subagent_result", "ginno_subagent_fork")
    ):
        return "agent_handoff"
    team = metadata.get("ginno_team_delivery")
    if isinstance(team, dict) and team.get("instance_id"):
        return "agent_handoff"  # member copy; the plaza retains the original user message
    if text.startswith((SUMMARY_MSG_PREFIX, MID_COMPACT_PREFIX)):
        return "prior_summary"
    if metadata.get(STEER_CONTEXT_KEY) or text.startswith(
        (*ALL_CONTEXT_PREFIXES, *LEGACY_WS_UPDATE_MARKERS)
    ):
        return "runtime_context"
    if _HANDOFF_ENVELOPE.match(text):
        return "agent_handoff"
    steer = metadata.get("ginno_steer")
    if isinstance(steer, dict) and isinstance(steer_id := steer.get("steer_id"), str) and steer_id:
        # These generated steers are distinguished by their runtime IDs.
        if steer_id.startswith(("recursion-warn-", "goal-set-")):
            return "runtime_context"
        if steer_id.startswith("deliver-"):
            return "agent_handoff"
        return "user_followup"
    return "human"


def _msg_line(m: BaseMessage) -> str:
    """Serialize a bounded excerpt with its source outside the message text."""
    text = text_of_content(m.content).strip()
    source = _human_source(m, text) if isinstance(m, HumanMessage) else m.type
    tool = m.name if isinstance(m, ToolMessage) else None
    # Preserve earlier summaries through re-compaction and enough of a multi-
    # question receipt to carry forward later answers. Keep other outputs short.
    limit = 20000 if text.startswith(ALL_CONTEXT_PREFIXES) or tool in ASK_TOOL_NAMES else 1500
    if len(text) > limit:
        text = text[:limit] + "…"
    record = {"source": source, "text": text}
    if tool:
        record["tool"] = tool
    if isinstance(m, AIMessage) and m.tool_calls:
        record["tools_called"] = [call["name"] for call in m.tool_calls]
    return jsonx.dumps(record)


def is_steered(m: BaseMessage) -> bool:
    """True for a mid-turn steered message (docs/steering-design.md §3.6).

    Such a message is absorbed INSIDE a running turn, so it does not start one.
    Both compaction and microcompact keep the last ``compact_keep_turns`` user
    turns verbatim, and counting a steer as a turn boundary would drag that
    window forward by one turn per steer — a chatty user would watch their
    older context get compacted sooner than they asked for.
    """
    return bool((getattr(m, "additional_kwargs", None) or {}).get("ginno_steer"))


def _is_machine_context_msg(m: BaseMessage) -> bool:
    """机器注入的 HumanMessage（审计 E，2026-11-21）。

    [turn context] / [world state update] / [conversation summary] /
    [world state re-injection] / [goal context] / [compact] 都是系统脚手架
    而非用户轮次：此前 find_split_index 只排 steer，这类消息照常计入
    keep_turns——用户实际保不住配置的轮数，保留窗口还被脚手架顶得前滑
    （机器注入紧跟在用户消息后，每注入一条就多「占」一轮）。历史消息按
    content startswith 兼容识别（老 checkpoint 无额外标记可依赖）。
    """
    c = getattr(m, "content", "")
    return isinstance(c, str) and bool(c) and c.startswith(ALL_CONTEXT_PREFIXES)


def _receipt_artifact(message: ToolMessage) -> dict | None:
    """Keep canonical receipts across rewrites without retaining arbitrary tool artifacts."""
    from .tools.action_evidence import message_evidence
    from .tools.read_snapshot import summary

    result = {}
    if evidence := message_evidence(message):
        result["ginno_action"] = evidence
    if snapshot := summary(message):
        result["ginno_snapshot"] = snapshot
    return result or None


def _copy_with_new_id(m: BaseMessage) -> BaseMessage:
    new_id = f"keep_{uuid.uuid4().hex[:10]}"
    if isinstance(m, HumanMessage):
        # The reducer needs fresh storage IDs after removal. Retain the first
        # trace ID outside provider kwargs, including across repeated rewrites.
        metadata = dict(m.response_metadata)
        if m.id:
            metadata.setdefault("ginno_original_turn_id", m.id)
        return m.model_copy(update={"id": new_id, "additional_kwargs": dict(m.additional_kwargs),
                                    "response_metadata": metadata})
    if isinstance(m, ToolMessage):
        task_id = m.additional_kwargs.get("ginno_background_task")
        return ToolMessage(
            content=m.content,
            tool_call_id=getattr(m, "tool_call_id", None),
            name=getattr(m, "name", None),
            status=m.status,
            additional_kwargs={"ginno_background_task": task_id} if isinstance(task_id, str) else {},
            artifact=_receipt_artifact(m),
            id=new_id,
        )
    if isinstance(m, AIMessage):
        return AIMessage(
            content=m.content,
            tool_calls=list(getattr(m, "tool_calls", None) or []),
            # Preserve additional_kwargs — carries the agent_id attribution
            # tag (graph.py) among provider extras like reasoning_content;
            # dropping it would lose per-turn attribution after compaction.
            additional_kwargs=dict(getattr(m, "additional_kwargs", None) or {}),
            id=new_id,
        )
    return m
