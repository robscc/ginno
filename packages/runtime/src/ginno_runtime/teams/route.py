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
  ``free``      主持人（若有）；**没有主持人不广播**，改为按职责   有限轮次，不自触发
               给出可见的响应者建议，由用户 @ 后再投递
  ============  =========================================  =========================

返回值是**成员 instance_id 数组**：空数组在点名模式 = 公告；在主持模式 =
主持人缺席（调用方据 ``missing_moderator`` 提示）；自由模式无主持人 = 只给
建议（:func:`suggest_responders`），零投递。
"""

from __future__ import annotations

import re

from ..lang import t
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
        # 自由模式：有主持人交给主持人；没有主持人**不广播**（无条件广播 = 一次
        # 消息扣全员预算、全员同时起 turn）。建议见 suggest_responders。
        return [leader] if leader else []
    # 旧群 v1 规则（保留）：领队判定双保险见 resolve_moderator；无领队 → 广播。
    return [leader] if leader else [str(m["instance_id"]) for m in members if m.get("instance_id")]


_CJK = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"[A-Za-z0-9_]{2,}")
_STOP = {"the", "and", "for", "with", "this", "that", "please", "help", "look", "review",
         "一下", "一个", "这个", "那个", "看看", "请", "帮", "帮忙"}


def _terms(text: str) -> set[str]:
    """用户消息的匹配词：英文 / 数字词 + 中文双字滑窗（无分词器也能命中职责词）。"""
    out = {w.lower() for w in _WORD.findall(text or "") if w.lower() not in _STOP}
    for run in _CJK.findall(text or ""):
        if len(run) == 1:
            out.add(run)
        for i in range(len(run) - 1):
            gram = run[i:i + 2]
            if gram not in _STOP:
                out.add(gram)
    return out


def suggest_responders(team: dict, text: str, limit: int = 3) -> list[dict]:
    """按职责（``member.duty``）与消息的相关度排序，给出可见的响应者建议。

    得分 = 职责词与消息词的交集大小（职责里的英文词整词、中文双字）；全部 0 分
    时按编制顺序列出前 ``limit`` 个成员（仍只是建议，不投递）。每条带
    ``{instance_id, agent_id, label, duty, score}``。
    """
    members = team_store.list_members(str(team.get("id") or ""))
    if not members:
        return []
    msg = _terms(text or "")
    scored: list[tuple[int, int, dict]] = []
    for idx, m in enumerate(members):
        duty = str(m.get("duty") or "").strip()
        hit = len(msg & _terms(duty)) if duty and msg else 0
        scored.append((-hit, idx, {"instance_id": str(m.get("instance_id") or ""),
                                   "agent_id": str(m.get("agent_id") or ""),
                                   "label": team_store.member_label(m),
                                   "duty": duty, "score": hit}))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [x[2] for x in scored[: max(1, limit)]]


def suggestion_notice(suggestions: list[dict]) -> str:
    """建议文案（公共流 notice，双语由 t() 取）。"""
    names = "、".join(
        f"@{s['label']}" + (f"（{s['duty']}）" if s.get("duty") else "") for s in suggestions[:3]
    )
    if not names:
        names = "—"
    return t(
        f"Free mode without a moderator does not broadcast. Suggested responders: {names}. "
        "Address one with @ to deliver, or pick a moderator in team settings.",
        f"自由模式未设主持人时不广播。建议响应者：{names}。用 @ 点名后再投递，或在团队设置里指定主持人。",
    )


def resolve_route(team: dict, text: str = "") -> dict:
    """广场无点名消息的完整路由结果（调用方唯一入口）：
    ``{targets, suggestions, reason}``，``reason`` ∈ ``"" | free_suggest |
    moderator_missing | mention_announce | empty_team``。旧群（mode 为空）与
    :func:`route_targets` 逐字一致。"""
    targets = route_targets(team)
    mode = str((team or {}).get("mode") or "")
    members = team_store.list_members(str(team.get("id") or ""))
    if targets:
        return {"targets": targets, "suggestions": [], "reason": ""}
    if mode == "mention":
        return {"targets": [], "suggestions": [], "reason": "mention_announce"}
    if mode == "moderator":
        return {"targets": [], "suggestions": [], "reason": "moderator_missing"}
    if not members:
        return {"targets": [], "suggestions": [], "reason": "empty_team"}
    sugg = suggest_responders(team, text)
    return {"targets": [], "suggestions": sugg, "reason": "free_suggest"}
