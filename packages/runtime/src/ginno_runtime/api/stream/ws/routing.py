"""Plan-route handlers for ``invoke``: @session deliveries and the
AgentTeam mention/plaza routes (batch 4-2 split of ``session_ws``).

These are the invoke branches that answer a message WITHOUT starting a
graph turn in this session — the message belongs elsewhere (another
session, a team member). Each handler returns ``True`` when the invoke is
fully handled (the caller then stops processing); ``False`` falls through
to the normal turn path, preserving the pre-split fallthrough semantics.
"""

from __future__ import annotations

import time
import uuid

from .... import server_shared as shared
from ....server_shared import _PENDING_RESUME, _RUNNING_TURNS, _log, _push_session_event, spawn_bg
from ... import sessions as sessions_mod
from .handshake import WsConn


async def _deliver_turn(
    target_id: str, tsession: dict, text: str, src_turn: str, label: str
) -> None:
    """@session idle 投递的后台 turn（at-session-design §5.1）——scheduler 的
    headless 同款协议：早置 running 标志 + 关交互 ask_user + finally 清理。
    事件广播目标会话 sockets（无 WS 也落 checkpoint，重连可恢复）。"""
    from ..turn import _run_stream
    from ....tools.ask_tools import reset_interactive as _reset_interactive_turn
    from ....tools.ask_tools import set_interactive as _set_interactive_turn

    tslug = tsession.get("project_slug") or "default"
    cfg = {
        "configurable": {
            "thread_id": target_id,
            "project_slug": tslug,
            "agent_id": tsession.get("agent_id"),
            "turn_id": str(uuid.uuid4()),
            "user_text": text[:200],
            "usage_source": "deliver",
        }
    }
    async with shared._turn_lock(target_id):
        tok = _set_interactive_turn(False)
        try:
            await _run_stream(
                None, tsession["graph"], cfg, text, tsession,
                tsession.get("agent_id"), origin="deliver",
            )
        except Exception:
            _log.exception("deliver_turn_failed session=%s src_turn=%s", target_id, src_turn)
        finally:
            _reset_interactive_turn(tok)
            if target_id not in _PENDING_RESUME and _RUNNING_TURNS.get(target_id) in (
                src_turn, cfg["configurable"]["turn_id"],
            ):
                _RUNNING_TURNS.pop(target_id, None)


async def handle_plan_deliveries(
    conn: WsConn, msg: dict, plan, turn_id: str, user_text: str
) -> None:
    session_id = conn.session_id
    session = conn.session
    # @session 投递短路（at-session-design §5.1）：prompt 属于
    # 目标会话，本会话不开 graph turn。目标 working → steer
    # 注入（[来自 X 的投递] 前缀）；idle → 后台 headless turn
    # （create_task——接收循环绝不 await 长任务，/compact 老坑）。
    # P0：投递模式下其余 mention 不随行（回执注明）。
    _body = (user_text or "").strip()
    _src_title = str(session.get("title") or session_id)[:48]
    _report: list[dict] = []
    for _d in plan.deliveries:
        _tid = _d["id"]
        if not _body:
            _report.append({"id": _tid, "label": _d["label"], "state": "no_body"})
            return
        _ts = sessions_mod._ensure_session(_tid)
        if not _ts:
            _report.append({"id": _tid, "label": _d["label"], "state": "missing"})
            return
        # @session delivery into a channel session is the
        # same readonly bypass — refuse that target.
        if sessions_mod.is_channel_session(_ts):
            _report.append({"id": _tid, "label": _d["label"], "state": "channel_readonly"})
            return
        _payload_text = f"[来自 {_src_title} 的投递]\n{_body}"
        if _tid in _PENDING_RESUME or _tid in _RUNNING_TURNS:
            _steer_id = f"deliver-{turn_id[:8]}-{_tid[:8]}"
            shared.steer_enqueue(
                _tid,
                {
                    "steer_id": _steer_id,
                    "turn_id": _RUNNING_TURNS.get(_tid) or "",
                    "text": _payload_text,
                    "injected_at": time.time(),
                },
            )
            _report.append({"id": _tid, "label": _d["label"], "state": "queued"})
        else:
            _RUNNING_TURNS[_tid] = turn_id
            spawn_bg(
                _deliver_turn(_tid, _ts, _payload_text, turn_id, _d["label"])
            )
            _report.append({"id": _tid, "label": _d["label"], "state": "started"})
    _log.info(
        "deliver_report session=%s turn=%s targets=%d ctx_skipped=%d",
        session_id, turn_id, len(_report), len(plan.mention_ctx),
    )
    await _push_session_event(
        session_id,
        "deliver.report",
        {"targets": _report, "context_skipped": len(plan.mention_ctx) > 0},
        turn_id,
    )
    await _push_session_event(session_id, "message.end", {}, turn_id)
    return


async def _plaza_receipts(session_id: str, team_id: str, text: str, turn_id: str,
                          targets: dict[str, dict]) -> list[dict]:
    """广场消息落账 + 逐目标投递。``turn_id`` 即动作键：同一 invoke 重放
    （断线重连 / 客户端重试）在 topics.reserve 的幂等台账里命中 → 返回原回执，
    不重复投递、不重复扣预算（P09-03）。"""
    from ....teams import store as _team_store
    from ....teams import topics as _team_topics
    from ....teams.deliver import record_plaza_message, resolve_agent_mention

    pending = await record_plaza_message(session_id, text, turn_id, targets=targets)
    if pending is None:
        return [{**t, "receipt": "stalled", "reason": "unconfirmed"} for t in targets.values()]
    team = _team_store.get_team(team_id) or {}
    topic = _team_store.topic_of_session(team, session_id) or {}
    topic_id = str(topic.get("topic_id") or _team_store.DEFAULT_TOPIC_ID)
    results = []
    for key, target in pending.items():
        if "receipt" in target:  # 回放重复 invoke，不重复投递
            results.append(target)
            continue
        try:
            if target.get("instance_id"):
                result = await _team_topics.deliver_tracked(
                    team_id, topic_id, str(target["instance_id"]), text,
                    action_key=f"plaza:{turn_id}:{target['instance_id']}",
                )
            else:
                result = await resolve_agent_mention(
                    session_id, target["agent_id"], text,
                    action_key=f"plaza:{turn_id}:{target['agent_id']}",
                )
        except Exception:
            _log.exception("team_plaza_delivery_uncertain session=%s turn=%s target=%s",
                           session_id, turn_id, key)
            result = None
        receipt = {**target, **(result or {"receipt": "stalled", "reason": "unconfirmed"})}
        await record_plaza_message(session_id, text, turn_id, targets={key: receipt}, finalize=True)
        results.append(receipt)
    return results


async def handle_team_mention(
    conn: WsConn, msg: dict, plan, turn_id: str, user_text: str
) -> bool:
    session_id = conn.session_id
    from ....teams import store

    located = store.team_of_session(session_id)
    if not located or located[1] is not None:
        return False  # 非广场走 persona 路径，不抢写用户消息
    # 实例点名优先（P08-02）：被精确点名的身份不再按 agent_id 解析到首个实例。
    targets = {iid: {"instance_id": iid,
                     "agent_id": (store.get_member(located[0]["id"], iid) or {}).get("agent_id", "")}
               for iid in plan.team_instances}
    targets.update({aid: {"agent_id": aid}
                    for aid in (plan.agent_overrides or ([] if plan.team_instances else [plan.agent_override]))
                    if aid})
    receipts = await _plaza_receipts(session_id, located[0]["id"], user_text, turn_id, targets)
    for _r in receipts:
        _aid = _r["agent_id"]
        await _push_session_event(
            session_id,
            "team.delivered",
            {
                "agent_id": _aid,
                "text": user_text,
                **_r,
            },
            turn_id,
        )
    # P0-1：必须收 message.end——投递分支不起主会话
    # turn，没有它前端 busy 恒真、composer 永久锁死。
    # 照上方 mods 命令分支的既有范式（同样 continue
    # 前先 message.end）。
    await _push_session_event(
        session_id, "message.end", {}, turn_id
    )
    return True


async def handle_plaza_route(
    conn: WsConn, msg: dict, turn_id: str, user_text: str
) -> bool:
    session_id = conn.session_id
    from ....teams import store as _team_store
    from ....teams.route import resolve_route, suggestion_notice

    _found_team = _team_store.team_of_session(session_id)
    if _found_team and _found_team[1] is None:
        _team, _ = _found_team
        _route = resolve_route(_team, user_text)
        _targets = _route["targets"]
        _why = _route["reason"]
        team_id = str(_team.get("id"))
        targets = {iid: {
            "instance_id": iid,
            "agent_id": (_team_store.get_member(team_id, iid) or {}).get("agent_id", ""),
        } for iid in _targets}
        # 点名模式无目标 = 仅公告；自由模式无主持人 = 只给建议。两者都要把消息
        # 落进公共流（零调用）——不能让用户的话凭空消失。
        _announce = _why in ("mention_announce", "free_suggest")
        receipts = (
            await _plaza_receipts(session_id, team_id, user_text, turn_id, targets)
            if (targets or _announce) else []
        )
        for _receipt in receipts:
            await _push_session_event(
                session_id,
                "team.delivered",
                {
                    "agent_id": _receipt["agent_id"],
                    "text": user_text,
                    "routed": True,
                    **_receipt,
                },
                turn_id,
            )
        if _why == "moderator_missing":
            # 主持模式但主持人缺席（被移除 / 未选）：不静默换人，提示改选。
            from ....lang import t
            await _push_session_event(
                session_id,
                "notice",
                {"message": t(
                    "No moderator is set (or the moderator left). Pick a moderator or switch "
                    "the discussion mode in team settings.",
                    "未设置主持人（或主持人已退出）。请在团队设置里改选主持人或切换交流模式。",
                )},
                turn_id,
            )
        elif _why == "free_suggest":
            # 自由模式无主持人：不广播（零投递），给可见的建议响应者；notice 带
            # 结构化 suggestions 供前端渲染可点击的 @ 快捷方式。
            await _push_session_event(
                session_id,
                "notice",
                {"message": suggestion_notice(_route["suggestions"]),
                 "suggestions": _route["suggestions"], "kind": "free_suggest"},
                turn_id,
            )
        elif _why == "mention_announce":
            pass  # 点名模式：无目标 = 仅公告，消息已落公共流，不调用任何人。
        elif not _targets:
            # 空团队：广场无对话功能，提示先加成员（不起 turn）。
            from ....lang import t
            await _push_session_event(
                session_id,
                "notice",
                {"message": t(
                    "This team has no members yet — add a member first; "
                    "the main session is a group plaza, not a conversation.",
                    "团队还没有成员——先添加成员；主会话是群聊广场，"
                    "不承担对话功能。")},
                turn_id,
            )
        # 已路由给成员（或空团队提示）——主会话永不自跑 turn。
        # P0-1：同样必须收 message.end，否则 composer 锁死。
        await _push_session_event(
            session_id, "message.end", {}, turn_id
        )
        return True

    return False
