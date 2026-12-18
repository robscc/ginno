"""个人会话的智能体身份守卫（agent 产品/技术方案 v1.3 §2/§4，P03）。

不变量：一个个人会话创建后 ``agent_id`` 固定。旧入口（PATCH /sessions、WS
invoke 的 ``agent_id``、续跑/重试携带的目标）一律不得换绑；显式目标失效时
拒绝而不是静默换人。团队空间（``team`` / ``team-member``）走成员路由，不在此
约束之内；远端会话的执行方在远端节点，本地 ``agent_id`` 只是展示残留。

本模块是纯函数：HTTP、WS、steer、续跑、重试与 ``_run_stream`` 的全部调用方
共用同一判定，任何一处都不允许「默认人接管」。
"""

from __future__ import annotations

from typing import Any

from . import registry

LOCKED_CODE = "SESSION_AGENT_LOCKED"
UNAVAILABLE_CODE = "AGENT_UNAVAILABLE"

TEAM_TYPES = frozenset({"team", "team-member"})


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
    - 未绑定身份的旧会话（升级前创建）：允许一次性落定身份（显式目标须存在，
      否则 ``AGENT_UNAVAILABLE``），落定后即受上述约束。
    - 团队空间与远端会话：沿用原路由，不拦。
    """
    if not is_personal(session) or is_remote(session):
        return (requested or (session or {}).get("agent_id") or None, None)
    bound = session.get("agent_id")
    if bound:
        if requested is not None and requested != bound:
            return (None, LOCKED_CODE)
        if registry.get_agent(bound) is None:
            return (None, UNAVAILABLE_CODE)
        return (bound, None)
    if requested:
        if registry.get_agent(requested) is None:
            return (None, UNAVAILABLE_CODE)
        return (requested, None)
    return (default_agent_id(), None)
