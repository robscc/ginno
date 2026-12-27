"""Team request models and payload builders (split out of ``api/teams.py``).

Pure structural move — the endpoints in :mod:`ginno_runtime.api.teams` and the
topic/delivery endpoints in :mod:`ginno_runtime.api.teams_topics` share these
models and view builders, so they live in one place to keep the two route
modules free of a circular import. ``api.teams`` re-exports every name here.
"""

from __future__ import annotations

from pydantic import BaseModel

from .. import server_shared as shared
from ..teams import status as team_status
from ..teams import store as team_store


class CreateTeamRequest(BaseModel):
    name: str
    project_slug: str = "default"
    # 主会话 = 用户 @ 成员的协作空间（§5.1）。不传则自动建一个。
    main_session_id: str | None = None
    agent_id: str | None = None          # 主会话的 Lead persona（待决问题 2）
    workspace: str = ""
    context_folders: list[str] = []
    primary_folder: str | None = None
    # 领队实例的显示名与职责说明（backlog P0-6）。缺省回落到主会话标题，
    # 但模板/一句话建队必须能传 spec 里的名字，否则领队名变成「👥 队名」。
    leader_display_name: str = ""
    leader_instructions: str = ""
    # v1.3 P09 交流模式：空 = 旧群（负责人路由 / 广播）；mention / moderator / free。
    mode: str = ""


class AddMemberRequest(BaseModel):
    agent_id: str
    display_name: str = ""
    role: str = "member"                 # "leader" | "member"
    # P08：群昵称 = display_name，职责 = duty。
    duty: str = ""
    # P14：团队收紧项——与成员原 Agent 的工具上限求交（非空才生效）。
    restrict_tools: list[str] = []
    deny_tools: list[str] = []
    # 成员职责说明 → 写实例 notes.md，经既有记忆注入到该成员每个 turn
    # （backlog P0-6：此前生产方有、消费方无，内阁「反糊弄三件套」到不了成员）。
    instructions: str = ""


class DeliverRequest(BaseModel):
    instance_id: str = ""
    # 只给 agent_id 时解析为该 agent 的第一个实例（§5.1 @ 菜单列全部实例）。
    agent_id: str = ""
    text: str
    wait: bool = True
    # v1.3：话题（缺省默认话题）+ 幂等键（同键同载荷返回原回执，不重复投递）。
    topic_id: str = "main"
    action_key: str = ""

def _payload(team: dict, client: str = "main") -> dict:
    payload = team_status.team_payload(team, client)
    # P2-1: a team whose main session was deleted must say so in the payload —
    # otherwise the UI opens an empty chat with no explanation.
    missing = bool(team.get("main_session_missing"))
    main_sid = str(team.get("main_session_id") or "")
    if main_sid:
        try:
            from ..session_meta import _find_meta as _fm

            missing = missing or _fm(main_sid) is None
        except Exception:  # noqa: BLE001 — display-only flag
            pass
    payload["mainSessionMissing"] = bool(missing)
    # v1.3 团队空间：话题列表（含隐式默认话题）、交流模式、已移除成员署名墓碑。
    from ..teams import topics as _team_topics

    payload["topics"] = [
        _topic_with_deliveries(team, tp, payload["member_rows"])
        for tp in _team_topics.topics_view(team)
    ]
    payload["mode"] = str(team.get("mode") or "")
    payload["departed"] = list(team.get("departed") or [])
    return payload

def _topic_with_deliveries(team: dict, tp: dict, member_rows: list[dict] | None = None) -> dict:
    """话题 + 逐人回执（前端话题条 / 回执面板共用；team.changed 全量带上，
    断线重连重拉一次即可对账，不逐话题再请求）。"""
    from ..teams import topics as _team_topics

    team = team or {}
    rows = member_rows if member_rows is not None else team_status.team_payload(team)["member_rows"]
    by_label = {r["instance_id"]: r.get("label") for r in rows}
    for d in team.get("departed") or []:
        by_label.setdefault(
            d.get("instance_id"),
            f"{d.get('display_name')} ·{str(d.get('instance_id') or '')[-4:]}",
        )
    deliveries = [{
        **{k: d.get(k) for k in (
            "delivery_id", "root_id", "reply_to", "topic_id", "sender", "target_instance",
            "target_sid", "hop", "state", "evidence_id", "seq", "reason", "generation",
            "created", "late_result", "retry_of", "retried_by",
        )},
        "target_label": d.get("target_label") or by_label.get(d.get("target_instance"), ""),
        "sender_label": (by_label.get(d.get("sender"), "") if d.get("sender") != "user" else "user"),
    } for d in _team_topics.deliveries_view(team, str(tp.get("topic_id") or ""))]
    return {**tp, "deliveries": deliveries[-60:]}

async def _broadcast(team_id: str, client: str = "main") -> None:
    """推 team.changed 给主会话的所有 socket（成员面板 + 总览页共用）。"""
    team = team_store.get_team(team_id)
    if team is None:
        return
    await shared._push_session_event(
        str(team.get("main_session_id") or ""),
        "team.changed",
        {"team_id": team_id, "team": _payload(team, client)},
    )

class TopicCreateRequest(BaseModel):
    title: str
    # 不传则自动建一条 type="team" 的公共流会话（空上下文，不带团队之外的挂载）。
    main_session_id: str | None = None
