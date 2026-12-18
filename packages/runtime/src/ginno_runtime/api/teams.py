"""AgentTeam 端点（agent-team-design.md §5.1 / §6 P0）。

- GET    /api/teams                       — 团队列表（可按 slug 过滤，带上卷摘要）
- POST   /api/teams                       — 建团队（同时建主会话 session）
- GET    /api/teams/{id}                  — 团队详情（成员行 + rollup）
- PATCH  /api/teams/{id}                  — 改名 / 换 leader / 改共享 workspace
- DELETE /api/teams/{id}                  — 解散（成员 session 级联删）
- POST   /api/teams/{id}/members          — 加成员实例（建其独立 session）
- PATCH  /api/teams/{id}/members/{iid}    — 改显示名 / 角色
- DELETE /api/teams/{id}/members/{iid}    — 移除成员（停 turn + 删 session）
- POST   /api/teams/{id}/members/{iid}/seen   — 标记已查看（done → idle）
- POST   /api/teams/{id}/deliver          — @ 投递（三态回执，§5.3.3）
- GET/PUT /api/teams/{id}/team-md        — 团队共享记忆 TEAM.md（§5.4）
- GET/PUT /api/teams/{id}/members/{iid}/notes — 实例记忆 notes.md（§5.4）
- GET    /api/teams/badge                — 全局徽标摘要（Dock 冒泡，§5.3.1）

v1.3 团队空间（docs/agent-product-review P08–P09 / 技术方案 §7）：

- PATCH  /api/teams/{id}                 — 新增 mode（mention/moderator/free）、moderator_instance_id
- PATCH  /api/teams/{id}/members/{iid}   — 新增 duty / restrict_tools / deny_tools（只会收紧）
- GET/POST /api/teams/{id}/topics        — 话题列表 / 新建话题（独立公共流，空上下文）
- PATCH  /api/teams/{id}/topics/{tid}    — 改话题标题
- DELETE /api/teams/{id}/topics/{tid}    — 删话题（默认话题不可删）
- POST   /api/teams/{id}/topics/{tid}/stop | resume — 停止 / 续开讨论（generation 递增）
- GET    /api/teams/{id}/topics/{tid}/deliveries — 投递回执台账（逐人三态）
- POST   /api/teams/{id}/deliver         — 新增 topic_id、action_key（幂等键；同键同载荷返回原回执）

状态一律经 :mod:`..teams.status` 计算（§5.9 唯一权威来源），本模块不自己判态。
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import server_shared as shared
from ..lang import t
from ..server_shared import _log
from ..teams import deliver as team_deliver
from ..teams import status as team_status
from ..teams import store as team_store

router = APIRouter()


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


async def appoint_leader(team: dict, agent_id: str, display_name: str = "") -> dict | None:
    """给团队任命实体领队（leader 成员实例，有自己的会话）。已有领队/满员/
    agent 空 → None。建队端点与启动回填共用（2026-10-14 用户定稿：创建
    Team 选了 Leader 就必须有实体 Leader——服务端保证，不依赖前端）。"""
    from .sessions import CreateSessionRequest, create_session, archived_session_agent

    # 归档角色不能被任命为领队（P04-05：暂停新调用，且不换人顶替）。
    if not agent_id or archived_session_agent(None, agent_id):
        return None
    if len(team.get("members") or []) >= team_store.MAX_MEMBERS:
        return None
    if team.get("leader_instance_id") or any(
        m.get("role") == "leader" for m in team.get("members") or []
    ):
        return None
    sw = team.get("shared_workspace") or {}
    resp = await create_session(CreateSessionRequest(
        project_slug=str(team.get("project_slug") or "default"),
        workspace=str(sw.get("workspace") or ""),
        agent_id=agent_id,
        title=f"{display_name or agent_id} · {team.get('name') or ''}".strip(),
        type="team-member",
        context_folders=list(sw.get("context_folders") or []),
        primary_folder=sw.get("primary_folder"),
        parent_session_id=str(team.get("main_session_id") or "") or None,
    ))
    if not resp.get("ok"):
        return None
    member = team_store.add_member(
        str(team["id"]), agent_id, str(resp["id"]),
        display_name=display_name or agent_id, role="leader",
    )
    if member is None:
        from .sessions import delete_session
        try:
            await delete_session(str(resp["id"]), force=True)
        except Exception:  # noqa: BLE001
            pass
        return None
    team_store.update_team(str(team["id"]), {"leader_instance_id": member["instance_id"]})
    _log.info("team_leader_appointed team=%s agent=%s session=%s",
              team["id"], agent_id, resp["id"])
    return member


async def recover_teams() -> None:
    """启动恢复（2026-10-14）：

    1. **领队回填**：领队实体化模型落地前建的存量团队没有 leader 实例——
       路由模块（无 @ 默认路由领队）会回退旧语义。这里按主会话 persona
       自动补一个 leader 成员实例（有自己的会话），行为与新团队对齐。
    2. **孤儿团队会话清理**：type=team/team-member 但不被任何 roster 引用
       的会话（旧解散只删 roster 漏删会话时期的遗留）——侧栏过滤 + /team
       无 roster 都够不着它们，纯属泄漏，删除并留痕。
    """
    from ..session_meta import _find_meta, _session_meta_list
    from .sessions import CreateSessionRequest, create_session, delete_session

    for team in team_store.list_teams():
        has_leader = team.get("leader_instance_id") or any(
            m.get("role") == "leader" for m in team.get("members") or []
        )
        if has_leader:
            continue
        if len(team.get("members") or []) >= team_store.MAX_MEMBERS:
            _log.warning("team_leader_backfill_skipped_full team=%s", team.get("id"))
            continue
        main_sid = str(team.get("main_session_id") or "")
        meta, _ = _find_meta(main_sid) or ({}, None)
        agent_id = str((meta or {}).get("agent_id") or "")
        if not agent_id:
            continue
        try:
            member = await appoint_leader(
                team, agent_id,
                display_name=str((meta or {}).get("title") or agent_id)[:24] or agent_id,
            )
            if member:
                _log.info("team_leader_backfilled team=%s agent=%s", team["id"], agent_id)
        except Exception:  # noqa: BLE001 — 恢复不因单队失败中断
            _log.exception("team_leader_backfill_failed team=%s", team.get("id"))

    # 孤儿清理：roster 引用集之外的所有团队类会话。
    #
    # ⚠️ 数据安全守卫（backlog P0-5）：list_teams 对坏文件静默跳过（读函数契约），
    # 若直接拿它当引用集，**读不出的 roster 会被当成「不存在」**，其全部会话被
    # 当孤儿 force 删除——不可逆。所以任何删除前先探测不可读编制，非空即放弃
    # 本轮清理：宁可留下孤儿，不可误删数据。
    _bad = team_store.unreadable_rosters()
    if _bad:
        _log.warning(
            "team_orphan_cleanup_skipped unreadable_rosters=%s — "
            "编制文件损坏，跳过孤儿清理以免误删其会话（请修复后重启）", _bad,
        )
        return
    referenced: set[str] = set()
    for team in team_store.list_teams():
        referenced.add(str(team.get("main_session_id") or ""))
        # v1.3 话题公共流主会话（type=team）同属编制引用集。
        referenced.update(str(tp.get("main_session_id") or "")
                          for tp in team.get("topics") or [] if tp.get("main_session_id"))
        for m in team.get("members") or []:
            referenced.update(str(x) for x in (m.get("session_ids") or []))
            if m.get("session_id"):
                referenced.add(str(m["session_id"]))
    # slug 集要覆盖**所有项目**，不只是现存团队的 slug（backlog P2-27）：
    # 某 slug 的团队被全删后，它遗留的团队类会话仍须被清理，否则永久残留。
    slugs = {str(t.get("project_slug") or "default") for t in team_store.list_teams()} | {"default"}
    try:
        from .. import paths as _paths
        for _p in (_paths.home() / "projects").iterdir():
            if _p.is_dir():
                slugs.add(_p.name)
    except OSError:
        pass
    for slug in sorted(slugs):
        for s in _session_meta_list(slug):
            if s.get("type") in ("team", "team-member") and s.get("id") not in referenced:
                try:
                    await delete_session(str(s["id"]), force=True)
                    _log.info("team_orphan_session_removed type=%s session=%s",
                              s.get("type"), s.get("id"))
                except Exception:  # noqa: BLE001
                    _log.exception("team_orphan_remove_failed session=%s", s.get("id"))


# --------------------------------------------------------------------------- #
# 全局徽标（§5.3.1：只有 blocked / done 冒泡到 Dock；桌面壳轮询本端点）。
# 必须注册在 /api/teams/{team_id} 之前，否则 "badge" 会被当成 team_id。
# --------------------------------------------------------------------------- #

@router.get("/api/teams/badge")
async def teams_badge() -> dict:
    """全部团队的 needs_action 计数（blocked + done 未读）。零刷新直读
    roster 里已持久化的语义态——徽标轮询要的是廉价，不是新鲜。"""
    blocked = 0
    done_unread = 0
    for t in team_store.list_teams():
        # 归档团队不点亮徽标（backlog P2-8）：与前端行徽标行为一致
        # （TeamShell 对 archived 团队不亮）。归档 ≠ 解散，仍可路由，
        # 但「需要用户行动」的信号不该来自已收起的团队。
        if t.get("archived"):
            continue
        r = team_status.rollup(t)
        blocked += r.get("blocked", 0)
        done_unread += r.get("done_unread", 0)
    return {"ok": True, "needs": blocked + done_unread,
            "blocked": blocked, "done_unread": done_unread}


# --------------------------------------------------------------------------- #
# 团队 CRUD
# --------------------------------------------------------------------------- #

@router.get("/api/teams/{team_id}/usage")
async def team_usage(team_id: str, days: int = 30):
    """团队成本聚合（backlog P2-5，设计 §5.6 硬要求「成本可见」）。

    **独立端点而非塞进 member_row**：member_row 是状态刷新热路径，每次都读
    usage 日志文件会拖慢整个团队面板。这里按需/低频拉取。

    归因前提：runner 已把 team-member 的 usage_source 标为 "team"（此前记为
    "chat"，团队成本无从统计）。返回每实例 + 团队合计。
    """
    team = team_store.get_team(team_id)
    if team is None:
        return {"ok": False, "error": "not found"}
    from .. import usage_store

    # 注意不能用 `days or 30`：那会把显式的 0 吞成 30。0/负数 clamp 到 1。
    try:
        days = max(1, min(int(days), 90))
    except (TypeError, ValueError):
        days = 30
    import time as _time

    frm = _time.strftime("%Y-%m-%d", _time.localtime(_time.time() - 86400 * (days - 1)))
    rows = []
    total_in = total_out = total_calls = 0
    for m in team.get("members") or []:
        # 多会话成员：全部会话都算进该实例（换会话 = 换上下文，成本仍归它）
        sids = list(dict.fromkeys(
            [str(m.get("session_id") or "")] + [str(s) for s in (m.get("session_ids") or [])]
        ))
        i_in = i_out = i_calls = 0
        for sid in sids:
            if not sid:
                continue
            tot = usage_store.session_totals(sid, from_date=frm)
            if not tot:
                continue
            i_in += int(tot.get("input_tokens") or 0)
            i_out += int(tot.get("output_tokens") or 0)
            i_calls += int(tot.get("calls") or 0)
        rows.append({
            "instance_id": m.get("instance_id"),
            "display_name": m.get("display_name") or m.get("agent_id"),
            "agent_id": m.get("agent_id"),
            "input_tokens": i_in,
            "output_tokens": i_out,
            "total_tokens": i_in + i_out,
            "calls": i_calls,
        })
        total_in += i_in
        total_out += i_out
        total_calls += i_calls
    return {
        "ok": True,
        "days": days,
        "members": rows,
        "total": {
            "input_tokens": total_in,
            "output_tokens": total_out,
            "total_tokens": total_in + total_out,
            "calls": total_calls,
        },
    }


@router.get("/api/teams")
async def list_teams_endpoint(project_slug: str | None = None, client: str = "main") -> dict:
    teams = []
    for t in team_store.list_teams(project_slug):
        team_status.refresh_team(t["id"], client)
        teams.append(_payload(team_store.get_team(t["id"]) or t, client))
    return {"ok": True, "teams": teams}


@router.post("/api/teams")
async def create_team_endpoint(req: CreateTeamRequest) -> dict:
    from .sessions import CreateSessionRequest, create_session  # lazy: cycle

    name = (req.name or "").strip()
    if not name:
        return {"ok": False, "error": t("Team name cannot be empty", "团队名不能为空")}

    main_sid = (req.main_session_id or "").strip()
    if not main_sid:
        # 自动建主会话。type="team" 让侧栏把它和成员 session 归到团队分区
        # （§3.2），并复用 parent_session_id 树的级联删除。
        resp = await create_session(CreateSessionRequest(
            project_slug=req.project_slug or "default",
            workspace=req.workspace or "",
            agent_id=req.agent_id or None,
            title=f"👥 {name}",
            type="team",
            context_folders=list(req.context_folders or []),
            primary_folder=req.primary_folder,
        ))
        if not resp.get("ok"):
            return {"ok": False, "error": str(resp.get("error") or t("Failed to create the main session", "主会话创建失败"))}
        main_sid = str(resp["id"])

    team = team_store.create_team(
        name=name,
        project_slug=req.project_slug or "default",
        main_session_id=main_sid,
        workspace=req.workspace or "",
        context_folders=list(req.context_folders or []),
        primary_folder=req.primary_folder,
    )
    if team is None:
        return {"ok": False, "error": t("Failed to write the team roster", "团队编制写入失败")}
    # v1.3：新群可选交流模式（非法值 422，不静默忽略）；不传 = 旧行为。
    mode = (req.mode or "").strip()
    if mode:
        if mode not in team_store.MODES:
            return JSONResponse(status_code=422, content={
                "ok": False, "code": "INVALID_MODE", "field": "mode", "retryable": False,
                "error": t("mode must be one of mention / moderator / free",
                           "mode 只能是 mention / moderator / free")})
        team = team_store.update_team(str(team["id"]), {"mode": mode}) or team
    # 建队即任命实体领队（用户选的 Lead persona → leader 成员实例）。
    # 失败不阻塞建队（可后补），但正常路径必有。
    if req.agent_id:
        from ..session_meta import _find_meta as _fm
        _meta, _ = _fm(main_sid) or ({}, None)
        # 显示名优先用调用方给的（模板/一句话建队的 spec 名），否则回落主会话标题。
        _lname = (req.leader_display_name or "").strip() or str((_meta or {}).get("title") or "")[:24]
        _leader = await appoint_leader(team, str(req.agent_id), display_name=_lname)
        # 领队职责说明 → 实例 notes.md（与普通成员同一落点，P0-6）。
        if _leader and (req.leader_instructions or "").strip():
            from ..teams import memory as _team_memory
            _team_memory.set_member_notes(
                str(team["id"]), str(_leader["instance_id"]),
                req.leader_instructions.strip(),
            )
    _log.info("team_created id=%s name=%r main=%s", team["id"], name, main_sid)
    return {"ok": True, "team": _payload(team_store.get_team(team["id"]) or team)}


@router.get("/api/teams/{team_id}")
async def get_team_endpoint(team_id: str, client: str = "main") -> dict:
    team_status.refresh_team(team_id, client)
    team = team_store.get_team(team_id)
    if team is None:
        return {"ok": False, "error": "not found"}
    return {"ok": True, "team": _payload(team, client)}


@router.patch("/api/teams/{team_id}")
async def patch_team_endpoint(team_id: str, data: dict):
    """改名 / 换 leader / 改共享 workspace。

    校验失败的分支返回 JSONResponse(422)（带 ok/error 体，前端 json() 兼容），
    故不写返回注解——FastAPI 会把 ``dict | JSONResponse`` 联合当 response model。"""
    allowed = {k: v for k, v in (data or {}).items()
               if k in ("name", "leader_instance_id", "shared_workspace", "archived",
                        "mode", "moderator_instance_id")}
    # v1.3：mode 显式校验（非法值 422）；主持人必须是编制里的实例（store 再守一道）。
    if "mode" in allowed:
        mode = str(allowed["mode"] or "").strip()
        if mode and mode not in team_store.MODES:
            return JSONResponse(status_code=422, content={
                "ok": False, "code": "INVALID_MODE", "field": "mode", "retryable": False,
                "error": t("mode must be one of mention / moderator / free",
                           "mode 只能是 mention / moderator / free")})
        allowed["mode"] = mode
    if "moderator_instance_id" in allowed and allowed["moderator_instance_id"] is None:
        allowed["moderator_instance_id"] = ""
    # 防呆（R3 巡检 Q4）：显式带 name 时服务端校验非空非空白。UI 的输入框
    # 只是第一道闸——直连 API / 未来新前端都不该能把队名改没（空名团队在
    # 侧栏/投递菜单/徽标里全都显示成无名行）。只拦显式提供 name 的请求，
    # 不影响其它字段的 PATCH。
    if "name" in allowed:
        raw_name = allowed["name"]
        if not isinstance(raw_name, str) or not raw_name.strip():
            return JSONResponse(
                status_code=422,
                content={"ok": False, "error": t("Team name cannot be empty", "团队名不能为空")},
            )
        # 与建队路径对齐：落库的是 strip 后的名字。
        allowed["name"] = raw_name.strip()
    team = team_store.update_team(team_id, allowed)
    if team is None:
        return {"ok": False, "error": "not found"}
    _log.info("team_patched team=%s fields=%s", team_id, ",".join(sorted(allowed)))
    await _broadcast(team_id)
    return {"ok": True, "team": _payload(team)}


@router.delete("/api/teams/{team_id}")
async def delete_team_endpoint(team_id: str, force: int = 0) -> dict:
    """解散团队（防呆三重，2026-10-13 用户要求）：

    1. **运行中拒绝**：任何成员（任意会话）或主会话有活 turn → 拒绝并点名
       是谁，``?force=1`` 才放行。误删一个正在干活的团队是最贵的事故。
    2. **主会话一并删**：roster 删掉后 type=team 的主会话会被主侧栏过滤、
       /team 也找不到它——不删就永久搁浅。成员会话 parent=主会话，级联删
       主会话即覆盖全部成员会话（多会话成员也含在内）。
    3. 归档≠删除：只想收起用 PATCH archived=true（数据全保留）。
    """
    from ..teams import status as team_status
    from .sessions import delete_session  # lazy: cycle

    team = team_store.get_team(team_id)
    if team is None:
        return {"ok": False, "error": "not found"}

    # 防呆 1：活 turn 检查（成员全部会话 + 主会话）。
    live: list[str] = []
    main_sid = str(team.get("main_session_id") or "")
    for m in team_store.list_members(team_id):
        # 成员的**全部**会话都要查（多会话成员可能在非活跃会话里跑着）。
        sids = {*(m.get("session_ids") or []), m.get("session_id") or ""}
        if any(team_status._is_live_turn(s) for s in sids if s):
            live.append(str(m.get("display_name") or m.get("agent_id") or "?"))
    if team_status._is_live_turn(main_sid):
        live.append("(main)")
    if live and not force:
        _log.warning("team_delete_refused_running team=%s live=%s", team_id, live)
        return {"ok": False, "error": "team has running members", "live": live}

    # 防呆 2：级联删主会话 = 成员会话（含多会话）全删；roster 最后删。
    try:
        if main_sid:
            await delete_session(main_sid, cascade=True, force=True)
    except Exception:  # noqa: BLE001 — 主会话删不掉也不留孤儿 roster
        _log.exception("team_main_delete_failed team=%s main=%s", team_id, main_sid)
    # v1.3：话题公共流主会话一并删（其成员话题会话以它为 parent，级联覆盖）。
    for tp in team.get("topics") or []:
        _tsid = str(tp.get("main_session_id") or "")
        if not _tsid or _tsid == main_sid or tp.get("topic_id") == team_store.DEFAULT_TOPIC_ID:
            continue
        try:
            await delete_session(_tsid, cascade=True, force=True)
        except Exception:  # noqa: BLE001
            _log.exception("team_topic_main_delete_failed team=%s session=%s", team_id, _tsid)
    team_deliver.clear_queue(team_id)
    ok = team_store.delete_team(team_id)
    _log.info("team_deleted id=%s ok=%s force=%s", team_id, ok, force)
    return {"ok": ok}


# --------------------------------------------------------------------------- #
# 成员实例
# --------------------------------------------------------------------------- #

@router.post("/api/teams/{team_id}/members")
async def add_member_endpoint(team_id: str, req: AddMemberRequest) -> dict:
    """加成员实例：建它自己的 session（独立 checkpoint / 上下文 / 记忆，§3.1）。

    同一 agent 可多次加入，每次都是独立实例（``instance_id`` 不同）。
    """
    from .sessions import CreateSessionRequest, create_session  # lazy: cycle

    team = team_store.get_team(team_id)
    if team is None:
        return {"ok": False, "error": "not found"}
    agent_id = (req.agent_id or "").strip()
    if not agent_id:
        return {"ok": False, "error": t("agent_id is required", "agent_id 必填")}
    from .sessions import archived_session_agent  # lazy: cycle

    if archived_session_agent(None, agent_id):
        return {"ok": False, "code": "AGENT_ARCHIVED", "error": t(
            f"agent '{agent_id}' is archived; restore it before adding it to a team",
            f"角色「{agent_id}」已归档，恢复后才能加入团队")}
    if len(team_store.list_members(team_id)) >= team_store.MAX_MEMBERS:
        return {"ok": False, "error": t(
            f"Member limit reached ({team_store.MAX_MEMBERS}); archive inactive members first",
            f"成员数已达上限（{team_store.MAX_MEMBERS}），请先归档不活跃成员")}
    # 一个团队只能有一个领队（2026-10-14 用户需求）：已有领队再任命 → 拒绝，
    # 先把现任改回 member。
    if req.role == "leader" and (
        team.get("leader_instance_id")
        or any(m.get("role") == "leader" for m in team_store.list_members(team_id))
    ):
        return {"ok": False, "error": t(
            "The team already has a lead; change the current lead to a member before appointing a new one",
            "团队已有领队；先把现任领队改为成员，再任命新领队")}

    sw = team.get("shared_workspace") or {}
    slug = str(team.get("project_slug") or "default")
    main_sid = str(team.get("main_session_id") or "")
    display = (req.display_name or "").strip() or agent_id

    # 成员 session 的 parent 指向主会话 → 复用 _session_meta_descendants 的
    # 级联删除与侧栏树（§3.2），零新机制。
    resp = await create_session(CreateSessionRequest(
        project_slug=slug,
        workspace=str(sw.get("workspace") or ""),
        agent_id=agent_id,
        title=f"{display} · {team.get('name') or ''}".strip(),
        type="team-member",
        context_folders=list(sw.get("context_folders") or []),
        primary_folder=sw.get("primary_folder"),
        parent_session_id=main_sid or None,
    ))
    if not resp.get("ok"):
        return {"ok": False, "error": str(resp.get("error") or t("Failed to create the member session", "成员 session 创建失败"))}

    member = team_store.add_member(
        team_id, agent_id, str(resp["id"]),
        display_name=display,
        role=("leader" if req.role == "leader" else "member"),
        duty=req.duty,
        restrict_tools=_clean_patterns(req.restrict_tools),
        deny_tools=_clean_patterns(req.deny_tools),
    )
    if member is None:
        # 编制写不进去就把刚建的 session 收掉，别留孤儿。
        try:
            from .sessions import delete_session
            await delete_session(str(resp["id"]), force=True)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "error": t(
            "Failed to write the member roster (member limit may have been reached)",
            "成员编制写入失败（可能已达上限）")}

    if req.role == "leader" and not team.get("leader_instance_id"):
        team_store.update_team(team_id, {"leader_instance_id": member["instance_id"]})

    # 职责说明 → 实例 notes.md（backlog P0-6）。走既有记忆注入链路，
    # 该成员每个 turn 都会读到；上限由 memory._clip 兜（4000 字符）。
    if (req.instructions or "").strip():
        from ..teams import memory as _team_memory
        _team_memory.set_member_notes(
            team_id, str(member["instance_id"]), req.instructions.strip(),
        )

    _log.info(
        "team_member_added team=%s instance=%s agent=%s session=%s",
        team_id, member["instance_id"], agent_id, resp["id"],
    )
    await _broadcast(team_id)
    return {"ok": True, "member": member, "team": _payload(team_store.get_team(team_id) or team)}


def _clean_patterns(values: list[str] | None) -> list[str]:
    """工具名 / fnmatch 模式清洗：去空白、去重、排序（空 = 不收紧）。"""
    return sorted({str(v).strip() for v in (values or []) if str(v).strip()})


@router.patch("/api/teams/{team_id}/members/{instance_id}")
async def patch_member_endpoint(team_id: str, instance_id: str, data: dict) -> dict:
    allowed = {k: v for k, v in (data or {}).items()
               if k in ("display_name", "role", "session_id")}
    # v1.3 P08/P14：昵称之外的群设置——职责与收紧项。只走这个入口（store.patch_member
    # 对 agent_id / 收紧项只读），保证「群设置不复制模型/技能，限制只会收紧」。
    limits = {k: v for k, v in (data or {}).items() if k in ("duty", "restrict_tools", "deny_tools")}
    if limits:
        for key in ("restrict_tools", "deny_tools"):
            if key in limits and not isinstance(limits[key], list):
                return JSONResponse(status_code=422, content={
                    "ok": False, "code": "INVALID_TOOLS", "field": key, "retryable": False,
                    "error": t(f"{key} must be a list of tool names", f"{key} 必须是工具名列表")})
        fixed = {"duty": str(limits.get("duty") or "").strip()[:400]}
        if "restrict_tools" in limits:
            fixed["restrict_tools"] = _clean_patterns(limits["restrict_tools"])
        if "deny_tools" in limits:
            fixed["deny_tools"] = _clean_patterns(limits["deny_tools"])
        if team_store.set_member_limits(team_id, instance_id, fixed) is None:
            return {"ok": False, "error": "not found"}
        _log.info("team_member_limits_set team=%s instance=%s fields=%s",
                  team_id, instance_id, ",".join(sorted(fixed)))
        if not allowed:
            await _broadcast(team_id)
            return {"ok": True, "member": team_store.get_member(team_id, instance_id)}
    if allowed.get("role") == "leader":
        team = team_store.get_team(team_id)
        cur = team_store.get_member(team_id, instance_id)
        already = (team or {}).get("leader_instance_id") or any(
            m.get("role") == "leader"
            for m in team_store.list_members(team_id)
            if m.get("instance_id") != instance_id
        )
        if already and cur and cur.get("role") != "leader":
            return {"ok": False, "error": t(
                "The team already has a lead; change the current lead to a member before appointing a new one",
                "团队已有领队；先把现任领队改为成员，再任命新领队")}
    # 切换活跃会话（P2 多会话）：session_id 必须在该成员的 session_ids 里。
    if "session_id" in allowed:
        member = team_store.get_member(team_id, instance_id)
        if member is None:
            return {"ok": False, "error": "not found"}
        if allowed["session_id"] not in (member.get("session_ids") or []):
            return {"ok": False, "error": t("The session does not belong to this member", "session 不属于该成员")}
    member = team_store.patch_member(team_id, instance_id, allowed)
    if member is None:
        return {"ok": False, "error": "not found"}
    # role 变更必须同步 leader_instance_id（backlog P1-8）：否则把领队改回
    # member 后，route.py 仍优先按 leader_instance_id 把全部无 @ 消息投给
    # 已降级的成员，且「已有领队」校验挡住新任命 → 双保险判据互相打架。
    if "role" in allowed:
        team_now = team_store.get_team(team_id) or {}
        cur_leader = str(team_now.get("leader_instance_id") or "")
        if allowed["role"] == "leader":
            if cur_leader != instance_id:
                team_store.update_team(team_id, {"leader_instance_id": instance_id})
        elif cur_leader == instance_id:
            # 降级：清空冗余指针，回落到 role 扫描（route.py 的双保险第二支）。
            team_store.update_team(team_id, {"leader_instance_id": ""})
    await _broadcast(team_id)
    return {"ok": True, "member": member}


@router.delete("/api/teams/{team_id}/members/{instance_id}")
async def remove_member_endpoint(team_id: str, instance_id: str) -> dict:
    from .sessions import delete_session  # lazy: cycle

    member = team_store.get_member(team_id, instance_id)
    if member is None:
        return {"ok": False, "error": "not found"}
    for sid in {*(member.get("session_ids") or []), member.get("session_id") or ""}:
        if sid:
            try:
                await delete_session(sid, force=True)   # 内部含 stop 级联
            except Exception:  # noqa: BLE001
                _log.exception("team_member_session_delete_failed session=%s", sid)
    ok = team_store.remove_member(team_id, instance_id)
    # 移除的若是领队，清掉冗余指针（backlog P1-8）：否则 route.py 仍按它路由，
    # 而该实例已不存在 → 无 @ 消息投给幽灵成员。
    if ok:
        team_now = team_store.get_team(team_id) or {}
        if str(team_now.get("leader_instance_id") or "") == instance_id:
            team_store.update_team(team_id, {"leader_instance_id": ""})
    _log.info("team_member_removed team=%s instance=%s ok=%s", team_id, instance_id, ok)
    await _broadcast(team_id)
    return {"ok": ok}


# ---- 成员多会话（P2 产品重构 2026-10-13）------------------------------------

async def _create_member_session(team: dict, agent_id: str, display: str) -> dict:
    """按编制给成员建一条新会话（与 add_member 同参，供「新会话」复用）。"""
    from .sessions import CreateSessionRequest, create_session  # lazy: cycle

    sw = team.get("shared_workspace") or {}
    return await create_session(CreateSessionRequest(
        project_slug=str(team.get("project_slug") or "default"),
        workspace=str(sw.get("workspace") or ""),
        agent_id=agent_id,
        title=f"{display} · {team.get('name') or ''}".strip(),
        type="team-member",
        context_folders=list(sw.get("context_folders") or []),
        primary_folder=sw.get("primary_folder"),
        parent_session_id=str(team.get("main_session_id") or "") or None,
    ))


@router.post("/api/teams/{team_id}/members/{instance_id}/sessions")
async def add_member_session_endpoint(team_id: str, instance_id: str) -> dict:
    """给成员开新会话（新上下文）：建 session + 设为活跃。编制不动。"""
    team = team_store.get_team(team_id)
    member = team_store.get_member(team_id, instance_id)
    if team is None or member is None:
        return {"ok": False, "error": "not found"}
    resp = await _create_member_session(
        team, str(member.get("agent_id") or ""), str(member.get("display_name") or "")
    )
    if not resp.get("ok"):
        return {"ok": False, "error": str(resp.get("error") or t("Failed to create the session", "会话创建失败"))}
    updated = team_store.member_add_session(team_id, instance_id, str(resp["id"]))
    if updated is None:
        try:
            from .sessions import delete_session
            await delete_session(str(resp["id"]), force=True)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "error": t("Failed to write the roster", "编制写入失败")}
    _log.info("team_member_session_added team=%s instance=%s session=%s",
              team_id, instance_id, resp["id"])
    await _broadcast(team_id)
    return {"ok": True, "session_id": resp["id"], "member": updated}


@router.delete("/api/teams/{team_id}/members/{instance_id}/sessions/{session_id}")
async def delete_member_session_endpoint(team_id: str, instance_id: str, session_id: str) -> dict:
    """删成员的一条会话。最后一条被删时成员一并移除（无会话的实例无意义）。"""
    from .sessions import delete_session  # lazy: cycle

    member = team_store.get_member(team_id, instance_id)
    if member is None:
        return {"ok": False, "error": "not found"}
    if session_id not in {*(member.get("session_ids") or []), member.get("session_id") or ""}:
        return {"ok": False, "error": t("The session does not belong to this member", "session 不属于该成员")}
    try:
        await delete_session(session_id, force=True)   # 内部含 stop 级联
    except Exception:  # noqa: BLE001
        _log.exception("team_member_session_delete_failed team=%s instance=%s session=%s", team_id, instance_id, session_id)
    updated = team_store.member_remove_session(team_id, instance_id, session_id)
    if updated is None:
        # 一条不剩：移除成员实例本身。
        team_store.remove_member(team_id, instance_id)
    _log.info("team_member_session_deleted team=%s instance=%s session=%s member_gone=%s",
              team_id, instance_id, session_id, updated is None)
    await _broadcast(team_id)
    return {"ok": True, "member": updated}


@router.post("/api/teams/{team_id}/members/{instance_id}/seen")
async def mark_seen_endpoint(team_id: str, instance_id: str, client: str = "main") -> dict:
    """用户打开了该成员工作台 → done 转 idle（§3.3 收件箱语义）。

    只有**显式聚焦**才算 seen；后台拉状态不算（herdr：*"reads do not"*）。
    """
    member = team_status.mark_seen(team_id, instance_id, client)
    if member is None:
        return {"ok": False, "error": "not found"}
    team_status.refresh_team(team_id, client)
    await _broadcast(team_id, client)
    return {"ok": True, "member": member}


# --------------------------------------------------------------------------- #
# 记忆分层（§5.4）
# --------------------------------------------------------------------------- #

@router.get("/api/teams/{team_id}/team-md")
async def get_team_md(team_id: str) -> dict:
    if team_store.get_team(team_id) is None:
        return {"ok": False, "error": "not found"}
    from ..teams import memory

    return {"ok": True, "text": memory.team_md(team_id)}


@router.put("/api/teams/{team_id}/team-md")
async def put_team_md(team_id: str, data: dict) -> dict:
    if team_store.get_team(team_id) is None:
        return {"ok": False, "error": "not found"}
    from ..teams import memory

    text = str((data or {}).get("text") or "")
    if not memory.set_team_md(team_id, text):
        return {"ok": False, "error": t("Failed to write TEAM.md", "TEAM.md 写入失败")}
    _log.info("team_md_saved team=%s len=%d", team_id, len(text))
    await _broadcast(team_id)
    return {"ok": True, "text": memory.team_md(team_id)}


@router.get("/api/teams/{team_id}/members/{instance_id}/notes")
async def get_member_notes(team_id: str, instance_id: str) -> dict:
    if team_store.get_member(team_id, instance_id) is None:
        return {"ok": False, "error": "not found"}
    from ..teams import memory

    return {"ok": True, "text": memory.member_notes(team_id, instance_id)}


@router.put("/api/teams/{team_id}/members/{instance_id}/notes")
async def put_member_notes(team_id: str, instance_id: str, data: dict) -> dict:
    if team_store.get_member(team_id, instance_id) is None:
        return {"ok": False, "error": "not found"}
    from ..teams import memory

    text = str((data or {}).get("text") or "")
    if not memory.set_member_notes(team_id, instance_id, text):
        return {"ok": False, "error": t("Failed to write notes.md", "notes.md 写入失败")}
    _log.info("team_member_notes_saved team=%s instance=%s len=%d",
              team_id, instance_id, len(text))
    await _broadcast(team_id)
    return {"ok": True, "text": memory.member_notes(team_id, instance_id)}


# --------------------------------------------------------------------------- #
# @ 投递
# --------------------------------------------------------------------------- #

class TopicCreateRequest(BaseModel):
    title: str
    # 不传则自动建一条 type="team" 的公共流会话（空上下文，不带团队之外的挂载）。
    main_session_id: str | None = None


def _topic_or_none(team_id: str, topic_id: str) -> dict | None:
    from ..teams import topics as _team_topics

    team = team_store.get_team(team_id)
    if team is None:
        return None
    return next((tp for tp in _team_topics.topics_view(team) if tp.get("topic_id") == topic_id), None)


def _topic_payload(team_id: str, topic_id: str) -> dict | None:
    """话题 + 预算 + 逐人回执摘要（前端话题条 / 回执面板共用）。"""
    from ..teams import topics as _team_topics

    tp = _topic_or_none(team_id, topic_id)
    if tp is None:
        return None
    team = team_store.get_team(team_id)
    if team is None:
        return None
    return _topic_with_deliveries(team, tp)


@router.get("/api/teams/{team_id}/topics")
async def list_topics_endpoint(team_id: str) -> dict:
    from ..teams import topics as _team_topics

    team = team_store.get_team(team_id)
    if team is None:
        return {"ok": False, "error": "not found"}
    return {"ok": True, "topics": [_topic_payload(team_id, tp["topic_id"]) for tp in _team_topics.topics_view(team)]}


@router.post("/api/teams/{team_id}/topics")
async def create_topic_endpoint(team_id: str, req: TopicCreateRequest) -> dict:
    """新话题：独立公共流（空上下文，只带团队共享信息）。成员会话按需创建。"""
    from .sessions import CreateSessionRequest, create_session  # lazy: cycle
    from ..teams import topics as _team_topics

    team = team_store.get_team(team_id)
    if team is None:
        return {"ok": False, "error": "not found"}
    title = (req.title or "").strip()
    if not title:
        return JSONResponse(status_code=422, content={
            "ok": False, "code": "INVALID_TITLE", "field": "title", "retryable": False,
            "error": t("Topic title cannot be empty", "话题标题不能为空")})
    main_sid = (req.main_session_id or "").strip()
    if not main_sid:
        resp = await create_session(CreateSessionRequest(
            project_slug=str(team.get("project_slug") or "default"),
            title=f"👥 {team.get('name') or ''} / {title}"[:80],
            type="team",
            workspace="",
        ))
        if not resp.get("ok"):
            return {"ok": False, "error": str(resp.get("error") or t("Failed to create the topic stream", "话题公共流创建失败"))}
        main_sid = str(resp["id"])
    tp = _team_topics.create_topic(team_id, title, main_sid)
    if tp is None:
        try:
            from .sessions import delete_session

            await delete_session(main_sid, force=True)
        except Exception:  # noqa: BLE001
            pass
        return JSONResponse(status_code=422, content={
            "ok": False, "code": "TOPIC_LIMIT", "retryable": False,
            "error": t("A team can have at most 20 topics", "一个团队最多 20 个话题")})
    _log.info("team_topic_created team=%s topic=%s main=%s", team_id, tp["topic_id"], main_sid)
    await _broadcast(team_id)
    return {"ok": True, "topic": _topic_payload(team_id, tp["topic_id"])}


@router.patch("/api/teams/{team_id}/topics/{topic_id}")
async def patch_topic_endpoint(team_id: str, topic_id: str, data: dict) -> dict:
    """改标题 / 挂载目录。``mounts=[{folder, instance_ids}]``：目录必须是团队已授权
    的上下文目录，且必须明确写给本团队在编实例——对该成员在**本话题**已登记的
    会话（含已建的）立即生效，撤销同样即时收紧；不跨话题、不跨成员。"""
    from ..teams import topics as _team_topics

    if _topic_or_none(team_id, topic_id) is None:
        return {"ok": False, "error": "not found", "code": "UNKNOWN_TOPIC"}
    if "mounts" in (data or {}):
        r = _team_topics.set_topic_mounts(team_id, topic_id, list(data.get("mounts") or []))
        if not r.get("ok"):
            if r.get("reason") == "session_sync_failed":
                # 挂载已落盘但部分成员会话未收紧：500 + 可重试，不当作校验失败。
                return JSONResponse(status_code=500, content={
                    "ok": False, "code": "SESSION_SYNC_FAILED", "reason": r.get("reason"),
                    "retryable": True, "error": r.get("error"),
                    "synced_sessions": r.get("synced_sessions") or [],
                    "failed_sessions": r.get("failed_sessions") or {}})
            return JSONResponse(status_code=422, content={
                "ok": False, "code": "INVALID_MOUNT", "reason": r.get("reason"),
                "retryable": False, "error": r.get("error")})
        synced = list(r.get("synced_sessions") or [])
        if not (data.get("title") or "").strip():
            await _broadcast(team_id)
            return {"ok": True, "topic": _topic_payload(team_id, topic_id),
                    "synced_sessions": synced}
    else:
        synced = []
    tp = _team_topics.patch_topic(team_id, topic_id, data)
    if tp is None:
        return JSONResponse(status_code=422, content={
            "ok": False, "code": "INVALID_TITLE", "field": "title", "retryable": False,
            "error": t("Topic title cannot be empty", "话题标题不能为空")})
    await _broadcast(team_id)
    return {"ok": True, "topic": _topic_payload(team_id, topic_id),
            "synced_sessions": synced}


@router.delete("/api/teams/{team_id}/topics/{topic_id}")
async def delete_topic_endpoint(team_id: str, topic_id: str) -> dict:
    """删话题：公共流 + 其成员话题会话级联删；成员默认会话与编制不动。"""
    from .sessions import delete_session  # lazy: cycle

    if topic_id == team_store.DEFAULT_TOPIC_ID:
        return JSONResponse(status_code=409, content={
            "ok": False, "code": "DEFAULT_TOPIC", "retryable": False,
            "error": t("The default topic cannot be deleted", "默认话题不可删除")})

    def _fn(data: dict) -> dict | None:
        tps = data.get("topics") or []
        tp = next((x for x in tps if x.get("topic_id") == topic_id), None)
        if tp is None:
            return None
        data["topics"] = [x for x in tps if x.get("topic_id") != topic_id]
        gone = {sid for ms in (tp.get("member_sessions") or {}).values() for sid in (ms.get("sids") or [])}
        for m in data.get("members") or []:
            m["session_ids"] = [x for x in (m.get("session_ids") or []) if x not in gone]
        return {"main": str(tp.get("main_session_id") or "")}

    _data, out = team_store.mutate_team(team_id, _fn)
    if out is None:
        return {"ok": False, "error": "not found", "code": "UNKNOWN_TOPIC"}
    try:
        await delete_session(out["main"], cascade=True, force=True)
    except Exception:  # noqa: BLE001
        _log.exception("team_topic_delete_failed team=%s topic=%s", team_id, topic_id)
    _log.info("team_topic_deleted team=%s topic=%s", team_id, topic_id)
    await _broadcast(team_id)
    return {"ok": True}


@router.post("/api/teams/{team_id}/topics/{topic_id}/stop")
async def stop_topic_endpoint(team_id: str, topic_id: str) -> dict:
    """停止讨论：待派发撤销、在途请求取消、迟到结果只落记录。幂等。"""
    from ..teams import topics as _team_topics

    r = _team_topics.stop_topic(team_id, topic_id)
    if not r.get("ok"):
        return JSONResponse(status_code=404, content={
            "ok": False, "code": "UNKNOWN_TOPIC", "retryable": False, "error": r.get("error")})
    # 待派发撤销：并发闸队列里属于本话题本代的条目直接出队（不再自动激活任何人）。
    cancelled = team_deliver.cancel_queued(team_id, topic_id) if r.get("changed") else 0
    _log.info("team_topic_stop team=%s topic=%s queue_cancelled=%s", team_id, topic_id, cancelled)
    await _broadcast(team_id)
    return {"ok": True, "topic": _topic_payload(team_id, topic_id), "queue_cancelled": cancelled}


@router.post("/api/teams/{team_id}/topics/{topic_id}/resume")
async def resume_topic_endpoint(team_id: str, topic_id: str) -> dict:
    """续开：新一代 + 重置预算；不重放旧动作。"""
    from ..teams import topics as _team_topics

    r = _team_topics.resume_topic(team_id, topic_id)
    if not r.get("ok"):
        return JSONResponse(status_code=404, content={
            "ok": False, "code": "UNKNOWN_TOPIC", "retryable": False, "error": r.get("error")})
    _log.info("team_topic_resume team=%s topic=%s", team_id, topic_id)
    await _broadcast(team_id)
    return {"ok": True, "topic": _topic_payload(team_id, topic_id)}


@router.get("/api/teams/{team_id}/topics/{topic_id}/deliveries")
async def list_topic_deliveries_endpoint(team_id: str, topic_id: str) -> dict:
    tp = _topic_payload(team_id, topic_id)
    if tp is None:
        return {"ok": False, "error": "not found", "code": "UNKNOWN_TOPIC"}
    return {"ok": True, "deliveries": tp["deliveries"], "topic": {k: v for k, v in tp.items() if k != "deliveries"}}


@router.post("/api/teams/{team_id}/deliveries/{delivery_id}/retry")
async def retry_delivery_endpoint(team_id: str, delivery_id: str, data: dict | None = None,
                                  client: str = "main") -> dict:
    """用户显式重试一条 failed 投递（P09-03）：新动作键 + ``retry_of`` 关联旧记录。
    body 可带 ``request_id``（客户端每次点击一个 uuid）：同一点击的重放被幂等
    台账合并。非 failed → 拒绝。"""
    from ..teams import topics as _team_topics

    result = await _team_topics.retry_delivery(
        team_id, delivery_id, client=client, request_id=str((data or {}).get("request_id") or ""))
    team_status.refresh_team(team_id, client)
    await _broadcast(team_id, client)
    return result


@router.post("/api/teams/{team_id}/deliver")
async def deliver_endpoint(team_id: str, req: DeliverRequest, client: str = "main") -> dict:
    """投递一条消息给成员。返回三态回执（§5.3.3）。

    ``receipt``：``delivered``（有证据）/ ``stalled``（发了但没进 working，
    **不要自动重发**）/ ``failed``（确定没发，含 blocked 原子拒绝 / 话题已停止 /
    预算用尽）。v1.3：带 ``action_key`` 时同键同载荷返回原回执（``replay``），
    同键不同载荷 409 ``IDEMPOTENCY_CONFLICT``。
    """
    from ..teams import topics as _team_topics

    instance_id = (req.instance_id or "").strip()
    if not instance_id:
        agent_id = (req.agent_id or "").strip()
        if not agent_id:
            return {"ok": False, "receipt": "failed", "reason": "no_target",
                    "error": t("instance_id or agent_id is required", "需要 instance_id 或 agent_id")}
        target = team_store.member_of_agent(team_id, agent_id)
        if target is None:
            return {"ok": False, "receipt": "failed", "reason": "not_a_member",
                    "error": t(f"\"{agent_id}\" is not a member of this team",
                               f"「{agent_id}」不是本团队成员")}
        instance_id = str(target.get("instance_id"))

    topic_id = (req.topic_id or "").strip() or team_store.DEFAULT_TOPIC_ID
    if _topic_or_none(team_id, topic_id) is None:
        return JSONResponse(status_code=404, content={
            "ok": False, "receipt": "failed", "code": "UNKNOWN_TOPIC", "retryable": False,
            "error": t("Unknown topic", "话题不存在")})
    action_key = (req.action_key or "").strip() or f"api:{uuid.uuid4().hex[:12]}"
    result = await _team_topics.deliver_tracked(
        team_id, topic_id, instance_id, req.text, action_key=action_key, client=client,
    )
    if result.get("reason") == "idempotency_conflict":
        return JSONResponse(status_code=409, content={
            **result, "ok": False, "code": "IDEMPOTENCY_CONFLICT", "retryable": False})
    # 预算触顶 / 停止都会改话题状态 → 无论回执如何都回流一次（面板显示原因与续开）。
    team_status.refresh_team(team_id, client)
    await _broadcast(team_id, client)
    return result
