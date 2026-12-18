"""协作空间消息路由（agent-team-design 路由模块，2026-10-14 用户定稿；
v1.3 P09 扩展为按**交流模式**路由）。

团队主会话（公共流）里用户发消息时，由本模块决定**谁来响应**：

* 有结构化点名 → 被点名的成员实例响应（调用方 ws.py 的投递分支；mentions
  入参即已解析的目标——同身份多实例按 instance_id 精确寻址，不按 agent_id 猜首个）；
* 无点名 → 看 ``team.mode``（P09 表格）：

  ============  =========================================  =========================
  模式          用户未点名                                成员互相交流
  ============  =========================================  =========================
  ``""``(旧群)  负责人；无负责人 → 广播全部成员（升级前行为）  不开放（一切经广场）
  ``mention``   不调用任何人（仅公告）                       只响应显式结构化点名
  ``moderator`` 交给主持人；主持人缺席 → 空（调用方提示改选）  主持人邀请 / 汇总
  ``free``      主持人（若有）否则全体成员；受预算约束         有限轮次，不自触发
  ============  =========================================  =========================

返回值是**成员 instance_id 数组**：空数组在点名模式 = 公告；在主持模式 =
主持人缺席（调用方据 ``missing_moderator`` 提示）。
"""

from __future__ import annotations

from . import store as team_store


def resolve_moderator(team: dict) -> str:
    """主持人实例 id：``moderator_instance_id`` → 负责人 ``leader_instance_id``
    → ``role == leader`` 的成员；都没有返回空串（允许没有负责人，P08）。"""
    members = team_store.list_members(str(team.get("id") or ""))
    if not members:
        return ""
    for key in ("moderator_instance_id", "leader_instance_id"):
        cand = str(team.get(key) or "")
        if cand and any(m.get("instance_id") == cand for m in members):
            return cand
    return next((str(m["instance_id"]) for m in members if m.get("role") == "leader"), "")


def _dedup(ids: list[str]) -> list[str]:
    out: list[str] = []
    for iid in ids:
        if iid and iid not in out:
            out.append(iid)
    return out


def route_targets(
    team: dict,
    mentioned_instance_ids: list[str] | None = None,
) -> list[str]:
    """决定响应成员。返回 instance_id 数组（可能为空）。

    有点名 → 原样返回（去重保序，且只保留仍在编制里的实例）。
    无点名 → 按 ``team.mode``（见模块 docstring）；旧群（mode 为空）与 v1
    行为逐字一致：[负责人] / 无负责人广播 / 空团队空数组。
    """
    members = team_store.list_members(str(team.get("id") or ""))
    known = {str(m.get("instance_id")) for m in members}
    if mentioned_instance_ids:
        return _dedup([str(i) for i in mentioned_instance_ids if str(i) in known])

    mode = str((team or {}).get("mode") or "")
    if mode == "mention":
        return []  # 公告：不调用任何人
    leader = resolve_moderator(team)
    if mode == "moderator":
        return [leader] if leader else []
    if mode == "free":
        return [leader] if leader else [str(m["instance_id"]) for m in members if m.get("instance_id")]
    # 旧群 v1 规则（保留）：领队判定双保险见 resolve_moderator；无领队 → 广播。
    return [leader] if leader else [str(m["instance_id"]) for m in members if m.get("instance_id")]
