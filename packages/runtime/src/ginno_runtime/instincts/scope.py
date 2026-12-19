"""执行作用域（P12 §8.1 第 2 点）：本 turn 的本能不能学、能不能注。

作用域只从**受信执行上下文**派生：固定 session.agent_id（服务端）+ 会话的
记忆模式 + 团队归属。请求体自报的 agent_id 不参与。以下情况一律跳过学习和
注入（返回 ``None``）：

- 身份不明（agent_id 为空或该智能体已不存在）；
- 团队实例会话（团队走成员路由，不采个人样本）；
- 长期记忆关闭（memory_mode == "off"）；
- 全局 instincts.enabled 为 false。

智能体自身的 ``instinct_policy``（learn / apply）再分别收紧。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class InstinctScope:
    agent_id: str
    session_id: str = ""
    learn: bool = False
    apply: bool = False
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.learn or self.apply


def _memory_mode(session_id: str) -> str:
    if not session_id:
        return "native"
    try:
        from ..memory.hindsight import session_mode

        return session_mode(session_id) or "native"
    except Exception:
        return "native"


def _is_team_session(session_id: str) -> bool:
    if not session_id:
        return False
    try:
        from ..teams.store import team_of_session

        return team_of_session(session_id) is not None
    except Exception:
        # 判定不了归属 → 默认拒绝（不在个人上下文里采/注）。
        return True


def policy_of(agent) -> dict[str, bool]:
    """归一化 AgentConfig.instinct_policy；缺省/畸形 → 全开（沿用旧行为）。"""
    raw = getattr(agent, "instinct_policy", None)
    if not isinstance(raw, dict):
        raw = {}
    return {"learn": raw.get("learn", True) is not False, "apply": raw.get("apply", True) is not False}


def resolve_scope(agent_id: str, session_id: str = "") -> InstinctScope | None:
    """个人请求 → 本能作用域；不满足前提返回 None（调用方零采样零注入）。"""
    aid = str(agent_id or "").strip()
    if not aid:
        return None
    try:
        from ..agents.registry import get_agent

        agent = get_agent(aid)
    except Exception:
        return None
    if agent is None or getattr(agent, "archived_at", None):
        return None  # 身份失效/归档冻结：恢复原身份前只读
    if _is_team_session(session_id):
        return None
    if _memory_mode(session_id) == "off":
        return None
    pol = policy_of(agent)
    return InstinctScope(
        agent_id=aid,
        session_id=session_id,
        learn=pol["learn"],
        apply=pol["apply"],
    )
