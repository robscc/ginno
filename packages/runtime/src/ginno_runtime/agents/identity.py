"""个人会话的智能体身份守卫（agent 产品/技术方案 v1.3 §2/§4，P03）。

不变量：一个个人会话创建后 ``agent_id`` 固定。旧入口（PATCH /sessions、WS
invoke 的 ``agent_id``、续跑/重试携带的目标）一律不得换绑；显式目标失效时
拒绝而不是静默换人。团队空间（``team`` / ``team-member``）走成员路由，不在此
约束之内；远端会话的执行方在远端节点，本地 ``agent_id`` 只是展示残留。

本模块是纯函数：HTTP、WS、steer、续跑、重试与 ``_run_stream`` 的全部调用方
共用同一判定，任何一处都不允许「默认人接管」，也不允许给旧会话补绑身份。
"""

from __future__ import annotations

from typing import Any

from . import registry

LOCKED_CODE = "SESSION_AGENT_LOCKED"
UNAVAILABLE_CODE = "AGENT_UNAVAILABLE"
UNBOUND_CODE = "SESSION_AGENT_UNBOUND"

TEAM_TYPES = frozenset({"team", "team-member"})

# 有「主体」的个人会话：用户在个人侧栏里发起的主会话（含浮窗 quick / 渠道
# 配对视图 / 代聊）。subagent、定时影子、工作流运行、团队成员等特殊执行上下文
# 没有主体——它们的身份来自父会话 / 任务 / 成员路由，不适用个人身份锁。
SUBJECT_TYPES = frozenset({None, "main", "quick", "channel", "delegation"})


def has_subject(session: dict[str, Any] | None) -> bool:
    """个人侧有主体的会话（创建即落定身份、之后只读的那一类）。"""
    if not is_personal(session) or session is None:
        return False
    if session.get("parent_session_id") or session.get("channel"):
        return False
    return session.get("type") in SUBJECT_TYPES


def readonly_reason(session: dict[str, Any] | None) -> str | None:
    """个人会话当前只读的原因；可续聊返回 None。

    与 ``guard_session_agent`` 同一判定，供会话载荷（展示）与 HTTP 入口使用，
    保证「HTTP / WS / 恢复 / 展示」四处口径一致。
    """
    if not has_subject(session) or is_remote(session):
        return None
    bound = session.get("agent_id")
    if not bound:
        return UNBOUND_CODE
    if registry.get_agent(bound) is None:
        return UNAVAILABLE_CODE
    return None


def is_personal(session: dict[str, Any] | None) -> bool:
    """个人侧会话（含其子代理/委托/定时子树）：不属于团队空间。"""
    if session is None:
        return False
    return session.get("type") not in TEAM_TYPES


def is_remote(session: dict[str, Any] | None) -> bool:
    return bool((session or {}).get("remote_peer"))


def default_agent_id() -> str | None:
    """用户设置的默认智能体（settings.json ``agents.default_agent_id``）。

    缺失或指向已删除的角色时返回 None，由调用方按既有顺序（列表首位）回退。
    """
    try:
        data = registry.settings_store.read_settings()
    except (OSError, ValueError):
        return None
    aid = (data.get("agents") or {}).get("default_agent_id")
    if not isinstance(aid, str) or not aid:
        return None
    return aid if registry.get_agent(aid) is not None else None


def set_default_agent(agent_id: str) -> None:
    """读-改-写 settings.json 的 agents.default_agent_id（与排序同一写法）。"""
    if registry.get_agent(agent_id) is None:
        raise ValueError(f"agent {agent_id} not found")

    def _mut(data: dict) -> dict | None:
        data["agents"] = {**(data.get("agents") or {}), "default_agent_id": agent_id}
        return data

    registry.settings_store.update(_mut)


def guard_session_agent(
    session: dict[str, Any] | None, requested: str | None
) -> tuple[str | None, str | None]:
    """解析本轮/本次写入应使用的智能体。

    返回 ``(agent_id, None)`` 放行，或 ``(None, code)`` 拒绝：

    - 已绑定身份的个人会话：请求目标与绑定不同 → ``SESSION_AGENT_LOCKED``；
      绑定角色已删除/不存在 → ``AGENT_UNAVAILABLE``（只读，恢复后才能续聊）。
    - 未绑定身份的旧会话（升级前创建，v1.3）：只读，``SESSION_AGENT_UNBOUND``。
      不再一次性落定——显式目标、默认人都不得接管；历史可读，续聊请在某个
      智能体名下新建。
    - 团队空间、远端会话与无主体的特殊执行上下文（subagent / 定时 / 工作流
      等）：沿用原路由，不在此约束之内。
    """
    if not has_subject(session) or is_remote(session):
        return (requested or (session or {}).get("agent_id") or default_agent_id(), None)
    bound = session.get("agent_id")
    if bound:
        if requested is not None and requested != bound:
            return (None, LOCKED_CODE)
        if registry.get_agent(bound) is None:
            return (None, UNAVAILABLE_CODE)
        return (bound, None)
    return (None, UNBOUND_CODE)
