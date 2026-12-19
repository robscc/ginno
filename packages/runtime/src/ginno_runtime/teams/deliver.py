"""@ 投递 + 回帖（agent-team-design.md §5.2 / §5.3.3）。

把「@agent」从**本轮换 persona** 升级为**跨 session 消息投递**：用户在团队
主会话里 @ 某成员，消息进该成员自己的 session（独立上下文/记忆/工具白名单），
成员跑完把**回帖**写回主会话 checkpoint。

三条硬纪律（全部来自 herdr 的生产教训，§5.3.3）：

1. **blocked 时原子拒绝**——一个字都不发。herdr v0.8.2：*"Prompting a
   recognized approval/question dialog now fails atomically with
   ``agent_blocked``: no text and no Enter are sent."* 把消息塞进队列会让它
   和那张卡互相覆盖，且用户以为发出去了。
2. **超时 ≠ 未投递**——回执三态 ``delivered / stalled / failed``。herdr v0.9.0：
   *"A timeout or ``agent_prompt_stalled`` still does not prove that no input
   was sent, so read the agent before retrying to avoid a duplicate prompt."*
   ``stalled`` 时**不提供一键重发**，要求先看成员工作台。
3. **成功要有可验证证据**——以「steer 队列里有这个 steer_id」或「成员
   checkpoint 里出现了这条 HumanMessage」为凭据，不是「函数没抛异常」。

回帖是**结构化消息对象**而非对话内容注入：走 ``AIMessage.additional_kwargs
["agent_id"]``（前端已有 HandoffDivider 渲染），全文留在成员 session，主会话
只落摘要——既不撑爆主会话上下文，又让「谁说了什么」可检索（§5.2 要点 2）。
"""

from __future__ import annotations

import asyncio
import time
import uuid

from langchain_core.messages import AIMessage

from .. import server_shared
from ..lang import t
from ..server_shared import (
    _PENDING_RESUME,
    _RUNNING_TURNS,
    _SESSIONS,
    _TURN_TASKS,
    _log,
    _push_session_event,
    spawn_bg,
    steer_enqueue,
)
from . import status as team_status
from . import store

# 回帖**不截断**（2026-11-15 产品决定）：此前有 REPLY_MAX_CHARS=1200，
# 理由是「回帖是对话消息不是报告，全文永远在成员 session」。实测用户反馈
# 截断反而碍事——评审/分析类产出动辄数千字，截断后主会话里看不到结论，
# 还得跳工作台。改为全文回帖，前端也默认展开。
# 代价：长回帖会增大主会话 checkpoint；成员 session 仍是完整真源。

# 注：此前这里有 DELIVER_WAIT_S=1800 / _POLL_S=0.4 与 _await_turn_end()，
# 供 steer 路径的轮询 waiter 用。回帖改由 teams.lifecycle 钩子在真实终态点
# 触发后，轮询 waiter 整个删除（backlog P1-4：N 次 steer = N 条重复回帖 +
# N 个 30 分钟轮询任务，超时后回帖还会永久丢失）。

# 并发闸（§5.6）：team_id → 排队投递（FIFO）。满了不拒收——排队，turn
# 结束自动 drain（原型语义「队列中还有 1 条待处理投递」）。进程内态：
# 重启丢失可接受（steer stash 同款边界）。
_QUEUES: dict[str, list[dict]] = {}


def queued_position(team_id: str, instance_id: str) -> int:
    """成员在并发闸队列中的位次（1-based；0 = 不在队列）。只读。

    status.idle 呈现用（2026-11-22 巡检 P1）：排队成员语义态是 idle，但
    ``status._idle_detail`` 刻意无视 stored status_detail（probe
    2026-10-24 防御），投递时写入的「排队中」被覆盖成「空闲」→ 面板
    诱导重复投递。队列是本模块私有 ``_QUEUES``，从这里出只读位次查询，
    不用文案锚。drain（含 pop）后自然归零。"""
    for _i, _q in enumerate(_QUEUES.get(team_id) or []):
        if _q.get("instance_id") == instance_id:
            return _i + 1
    return 0

# 并发闸预约位（backlog P1-5）：team_id → 已决定起 turn 但尚未登记
# _RUNNING_TURNS 的 instance_id。闸检查在 spawn 之前、登记在 task 内部，
# 中间这段窗口会让两个并发 deliver 同时通过闸 → 双开 turn / 闸击穿。
# spawn 前同步占位，turn 真起来（或失败）后释放。
_STARTING: dict[str, set[str]] = {}


def _reserve(team_id: str, instance_id: str) -> None:
    _STARTING.setdefault(team_id, set()).add(instance_id)


def _release(team_id: str, instance_id: str) -> None:
    s = _STARTING.get(team_id)
    if s is not None:
        s.discard(instance_id)
        if not s:
            _STARTING.pop(team_id, None)


def _running_members(team: dict) -> int:
    """团队里此刻有活 turn 的成员数（按成员计，不按 turn 计——一个成员
    同时只有一条活跃会话在跑，多会话成员也以「任一会话在跑」为 1）。

    含**已预约但尚未登记**的成员（backlog P1-5）：闸检查在 spawn 之前，而
    ``_RUNNING_TURNS`` 要等 task 内部才写，两个并发 deliver 会同时通过闸。
    ``_STARTING`` 在 spawn 前同步占位，把这个窗口堵掉。
    """
    team_id = str((team or {}).get("id") or "")
    starting = _STARTING.get(team_id) or set()
    n = 0
    for m in (team or {}).get("members") or []:
        iid = str(m.get("instance_id") or "")
        sids = {*(m.get("session_ids") or []), m.get("session_id") or ""}
        if iid in starting or any(_is_live(s) for s in sids if s):
            n += 1
    return n


def cancel_queued(team_id: str, topic_id: str, generation: int | None = None) -> int:
    """撤销某话题（某代）的待派发（P09-05 停止边界）。返回撤销条数。"""
    queue = _QUEUES.get(team_id) or []
    keep, dropped = [], 0
    for entry in queue:
        if entry.get("topic_id") == topic_id and (
            generation is None or entry.get("generation") in (None, generation)
        ):
            dropped += 1
            continue
        keep.append(entry)
    if keep:
        _QUEUES[team_id] = keep
    else:
        _QUEUES.pop(team_id, None)
    return dropped


def clear_queue(team_id: str) -> None:
    _QUEUES.pop(team_id, None)
    _STARTING.pop(team_id, None)


async def _drain_queue(team_id: str) -> None:
    """有成员 turn 结束后尝试放行排队投递。逐条走完整 deliver()（成员可能
    已被移除/已 blocked/已自己在跑——各分支 deliver 自己会处理）。"""
    queue = _QUEUES.get(team_id)
    if not queue:
        return
    team = store.get_team(team_id)
    if team is None:
        _QUEUES.pop(team_id, None)
        return
    while queue and _running_members(team) < store.max_concurrent_running():
        entry = queue.pop(0)
        # 成员已被移除 → 丢弃这条（failed 语义，无人可通知也不再有回执通道）。
        if store.get_member(team_id, entry["instance_id"]) is None:
            continue
        # P09-05 停止边界：排队期间讨论被停止 / 续开（generation 变了）→
        # 这条待派发作废，不再自动激活任何人。只对带 generation 的条目生效
        # （老路径的条目没有 → 行为不变）。
        if entry.get("generation") is not None:
            from . import topics as team_topics

            state, gen = team_topics.state_of(team, entry.get("topic_id") or store.DEFAULT_TOPIC_ID)
            if state != "active" or gen != entry["generation"]:
                if entry.get("delivery_id"):
                    team_topics.finalize(team_id, entry["delivery_id"], "stopped")
                _log.info("team_deliver_queue_cancelled team=%s instance=%s topic=%s",
                          team_id, entry["instance_id"], entry.get("topic_id"))
                continue
        _log.info(
            "team_deliver_drained team=%s instance=%s queued=%d",
            team_id, entry["instance_id"], len(queue),
        )
        # 走完整 deliver：此刻额度已空，正常路径是新开 turn。
        drained = await deliver(team_id, entry["instance_id"], entry["text"],
                                client=entry.get("client") or "main",
                                topic_id=entry.get("topic_id") or store.DEFAULT_TOPIC_ID,
                                delivery_id=entry.get("delivery_id") or "",
                                _generation=entry.get("generation"))
        if entry.get("delivery_id"):
            # 台账：排队 → 已送达 / 待核实 / 确定失败（证据同回执）。
            from . import topics as _team_topics

            _team_topics.finalize(
                team_id, entry["delivery_id"], str(drained.get("receipt") or "stalled"),
                evidence_id=str(drained.get("steer_id") or drained.get("session_id") or ""),
                extra={"target_sid": drained.get("session_id") or "",
                       "reason": str(drained.get("reason") or "")},
            )
        team = store.get_team(team_id) or team
    if not queue:
        _QUEUES.pop(team_id, None)


class DeliveryError(Exception):
    """投递失败（带机器可读的 reason，供 API 原样返回）。"""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def _is_live(session_id: str) -> bool:
    if session_id in _RUNNING_TURNS:
        return True
    task = _TURN_TASKS.get(session_id)
    return task is not None and not task.done()


async def _final_text(slug: str, session_id: str, team_id: str = "") -> str:
    """成员 checkpoint 里最后一条 assistant 文本 = 回帖正文。

    与 subagent 的 ``_final_report_text`` 同一取法（读 FileCheckpointer 的最后
    一条 AIMessage），但独立实现：team 不依赖 subagent_scheduler 的私有函数。
    """
    from ..checkpointer import FileCheckpointer
    from ..graph import text_of_content

    try:
        ckpt = FileCheckpointer(slug)
        tup = ckpt.get_tuple({"configurable": {"thread_id": session_id}})
        values = (getattr(tup, "checkpoint", None) or {}).get("channel_values") or {}
        for m in reversed(list(values.get("messages") or [])):
            if isinstance(m, AIMessage):
                text = text_of_content(m.content).strip()
                if text:
                    return text
    except Exception:  # noqa: BLE001 — 取不到正文不该炸投递
        _log.exception("team_reply_text_failed team=%s session=%s", team_id or "?", session_id)
    return ""


def _truncate(text: str) -> tuple[str, bool]:
    """**已停用**（2026-11-15）：回帖改为全文，不截断。

    保留函数签名仅为兼容可能的外部调用；恒返回原文 + False。
    产品决定见文件头 REPLY_MAX_CHARS 处的注释。
    """
    return (text or "").strip(), False


async def post_reply(
    team_id: str,
    instance_id: str,
    text: str = "",
    truncated: bool = False,
    *,
    source_session_id: str = "",
    topic: dict | None = None,
    delivery: dict | None = None,
    stopped: bool = False,
) -> bool:
    """把成员的产出作为**回帖**写进主会话 checkpoint（§5.2 步骤 6）。

    走 ``graph.aupdate_state(..., as_node="agent")``——与 ``_heal_interrupted_turn``
    同一范式（turn 外写 checkpoint 的既有先例），用派生 turn_id 避开
    FileCheckpointer 对已放弃 turn 的拒绝。

    绝不抛异常：回帖失败只记日志，成员的成果仍完整保留在它自己的 session 里。
    """
    team = store.get_team(team_id)
    if team is None:
        return False
    member = store.get_member(team_id, instance_id)
    if member is None:
        return False
    # P09 话题：公共流 = 该投递所在话题的主会话；没有投递记录（用户直接在
    # 成员工作台起 turn / 旧群）→ 团队主会话（= 默认话题），行为不变。
    main_sid = str((topic or {}).get("main_session_id") or team.get("main_session_id") or "")
    slug = str(team.get("project_slug") or "default")
    agent_id = str(member.get("agent_id") or "")

    # 读**真正跑完那个 turn 的会话**（backlog P2-21）：此前一律读
    # member.session_id（当前活跃会话），多会话成员在 turn 期间切换活跃会话后，
    # 回帖会读到另一条会话的产出（张冠李戴）。调用方（lifecycle 钩子）知道
    # 真实 session_id，传进来优先用；缺省回落活跃会话（兼容旧调用）。
    _src_sid = source_session_id or str(member.get("session_id") or "")
    body = text if text else await _final_text(slug, _src_sid, team_id=team_id)
    body, cut = _truncate(body)
    truncated = truncated or cut
    if not body:
        body = t("(no text output this turn; see the member workspace for details)",
                 "（本轮无文本产出，详见成员工作台）")

    session = _SESSIONS.get(main_sid)
    if session is None or session.get("graph") is None:
        # 兜底加载（backlog P1-6）：重启后用户没打开过团队主会话时，_SESSIONS
        # 里没有它 → 此前直接 warning+return，成员跑完的回帖**静默丢失**。
        # 成员会话侧本来就有 _ensure_session 兜底，主会话侧漏了。
        try:
            from ..api.sessions import _ensure_session  # lazy: cycle

            session = _ensure_session(main_sid)
        except Exception:  # noqa: BLE001
            _log.exception("team_reply_ensure_failed team=%s main=%s", team_id, main_sid)
            session = None
    if session is None or session.get("graph") is None:
        _log.warning("team_reply_no_session team=%s main=%s", team_id, main_sid)
        return False

    # P09-03：回帖 id 按 delivery_id 确定 → 同一回执事件重复到达时
    # add_messages 原位替换，公共流里永远只有一条。
    _did = str((delivery or {}).get("delivery_id") or "")
    reply_id = (f"team-reply-{_did}" if _did
                else f"team-reply-{instance_id}-{uuid.uuid4().hex[:8]}")
    if stopped:
        body = t("(Stopped: a late member result was recorded in the member's work log only)",
                 "（已停止：迟到的成员结果只记录在成员工作记录里）")
    msg = AIMessage(
        content=body,
        id=reply_id,
        additional_kwargs={
            # 前端凭这个渲染「谁说的」（graph.py 同一约定）。
            "agent_id": agent_id,
            # team 专属标记：区分「本会话内 agent 交接」与「成员回帖」，
            # 前端据此折叠成回帖卡而不是普通气泡。
            "ginno_team_reply": {
                "team_id": team_id,
                "instance_id": instance_id,
                "member_session_id": _src_sid,
                "display_name": member.get("display_name") or agent_id,
                "truncated": truncated,
                # P08-02 / P09：署名带昵称 + 短 ID；回帖可定位到话题与上文。
                "instance_label": store.member_label(member),
                "topic_id": str((topic or {}).get("topic_id") or store.DEFAULT_TOPIC_ID),
                "delivery_id": _did,
                "reply_to": str((delivery or {}).get("reply_to") or ""),
                "hop": int((delivery or {}).get("hop") or 0),
                "stopped": bool(stopped),
            },
        },
    )
    try:
        config = {
            "configurable": {
                "thread_id": main_sid,
                "project_slug": slug,
                "agent_id": agent_id,
                # 派生 id：原始 turn 可能已在 ABANDONED_TURNS 里被拒。
                "turn_id": f"{reply_id}:reply",
            }
        }
        async with server_shared._turn_lock(main_sid):
            await session["graph"].aupdate_state(config, {"messages": [msg]}, as_node="agent")
    except Exception:  # noqa: BLE001
        _log.exception("team_reply_write_failed team=%s main=%s", team_id, main_sid)
        return False

    # 广播给主会话的所有 socket（断线重连不丢，2026-10-05 起是会话级广播）。
    await _push_session_event(
        main_sid,
        "team.reply",
        {
            "team_id": team_id,
            "instance_id": instance_id,
            "agent_id": agent_id,
            "display_name": member.get("display_name") or agent_id,
            "message_id": reply_id,
            "text": body,
            "truncated": truncated,
            "member_session_id": _src_sid,
            "instance_label": store.member_label(member),
            "topic_id": str((topic or {}).get("topic_id") or store.DEFAULT_TOPIC_ID),
            "delivery_id": _did,
            "reply_to": str((delivery or {}).get("reply_to") or ""),
            "hop": int((delivery or {}).get("hop") or 0),
            "stopped": bool(stopped),
        },
    )
    _log.info(
        "team_reply_posted team=%s instance=%s main=%s len=%d truncated=%s",
        team_id, instance_id, main_sid, len(body), truncated,
    )
    return True


async def record_plaza_message(
    main_sid: str, text: str, turn_id: str, *, targets: dict[str, dict],
    finalize: bool = False,
) -> dict[str, dict] | None:
    """先占位，再逐目标回填。返回本轮目标和已知状态，记账失败返回 None。

    重试沿用 turn_id。读改写与回帖共用主会话锁，投递等待期间不持锁。
    add_messages 按同一 ID 原位替换，绝不写回整个历史或清空 pending 工具。
    """
    from langchain_core.messages import HumanMessage

    from ..api.sessions import _ensure_session
    from ..session_meta import _find_meta

    msg_id = f"team-plaza-{turn_id}"
    try:
        session = _SESSIONS.get(main_sid)
        if not session or not session.get("graph"):
            session = _ensure_session(main_sid)
        graph = session["graph"]
        found = _find_meta(main_sid)
        config = {"configurable": {
            "thread_id": main_sid, "project_slug": found[1] if found else "default",
            "turn_id": f"{msg_id}:plaza",
        }}
        async with server_shared._turn_lock(main_sid):
            state = await graph.aget_state(config)
            old = next((m for m in reversed(state.values.get("messages", []))
                        if m.id == msg_id), None)
            if old and (old.content != text or "ginno_team_delivery" not in old.additional_kwargs):
                return None
            envelope = old.additional_kwargs["ginno_team_delivery"] if old else {}
            receipts = dict(envelope.get("receipts", {}))
            if finalize:
                for key, result in targets.items():
                    if receipts.get(key, {}).get("reason") != "unconfirmed":
                        return None  # 不复活已压缩的消息，不用迟到回执改写终态
                    receipts[key] = result
            else:
                if old:
                    # 同一个 agent 可有多个实例。重试按原回执中的实例定向，
                    # 不能重新解析为同名的第一个成员，也不能扩大接收范围。
                    agents = {item["agent_id"] for item in targets.values()}
                    matching = {k: r for k, r in receipts.items() if r["agent_id"] in agents}
                    targets = {k: {field: r[field] for field in ("agent_id", "instance_id") if field in r}
                               for k, r in matching.items() if r["receipt"] == "failed"}
                    if not targets:
                        return matching or None
                for key, target in targets.items():
                    receipts[key] = {**target, "receipt": "stalled", "reason": "unconfirmed"}
            msg = HumanMessage(content=text, id=msg_id, additional_kwargs={
                **(old.additional_kwargs if old else {}),
                "ginno_team_delivery": {
                    "message_id": msg_id, "turn_id": turn_id, "receipts": receipts,
                    "routed_to": ",".join(receipts),
                },
            })
            await graph.aupdate_state(config, {"messages": [msg]}, as_node="agent")
            return targets
    except Exception:  # noqa: BLE001
        _log.exception("team_plaza_write_failed main=%s turn=%s", main_sid, turn_id)
        return None


async def _run_member_turn(team_id: str, instance_id: str, text: str,
                          topic_id: str = store.DEFAULT_TOPIC_ID,
                          delivery_id: str = "", target_sid: str = "") -> None:
    """跑成员的一个 turn。

    复用 subagent 调度器的 ``_run_managed_turn``（它已经把 managed turn 的
    全部脏活做对了：清 LLM run context 防串线、_MANAGED_TURNS 标记、turn lock、
    stop 事件、settle 钩子）。

    **回帖 / 置 done / 状态回流 / 排队 drain 全部由 teams.lifecycle 钩子在
    engine/resume 的真实终态点触发**（backlog P0-7 / P1-2 / P1-3 / P1-4）。
    这里不再自己做——否则：
      · parked（撞权限/ask_user 卡）时 ``_run_managed_turn`` 的返回只是挂起，
        当成结束就会提前回帖半截话，而代答后的真正结果永不回帖；
      · 与钩子双触发 → 重复回帖。
    """
    from ..subagent_scheduler import _run_managed_turn  # lazy: 避免 import 环

    team = store.get_team(team_id)
    member = store.get_member(team_id, instance_id)
    if team is None or member is None:
        # 编制已变（解散/移除）→ 释放预约位，否则额度永久少一个。
        _release(team_id, instance_id)
        return
    # 与启动回执使用同一条已选会话。话题失效时绝不回退成员默认会话。
    sid = str(member.get("session_id") or "")
    if topic_id != store.DEFAULT_TOPIC_ID:
        topic = store.get_topic(team, topic_id) or {}
        ms = (topic.get("member_sessions") or {}).get(instance_id) or {}
        sid = str(ms.get("active_sid") or "")
    if not sid or (target_sid and target_sid != sid):
        _release(team_id, instance_id)
        return
    stop_evt = _TURN_STOP_setdefault(sid)
    store.patch_member(team_id, instance_id, {
        "status": "working",
        "status_detail": t("Delivering", "正在处理投递"),
        # 新投递开始即清 sticky 回帖失败标记（quick-fix D10）——
        # 这次投递自带的终态钩子会重新裁决成功/失败。
        "last_reply_error": "",
    })
    await _broadcast_status(team_id)
    try:
        # 溯源信封（backlog P2-11）：steer 路径一直带 ginno_team_delivery，
        # 新 turn 路径此前传 None → 成员收到的消息无从判断「这是团队投递、
        # 来自哪个团队/实例」。两条路径必须同口径。
        await _run_managed_turn(
            sid, text,
            {"ginno_team_delivery": {
                "team_id": team_id, "instance_id": instance_id,
                "topic_id": topic_id, "delivery_id": delivery_id,
            }},
            stop_evt,
        )
    except Exception:  # noqa: BLE001
        _log.exception("team_member_turn_failed team=%s instance=%s", team_id, instance_id)
        # 托管 turn 自身抛异常（engine 终态点可能没走到）→ 兜底触发一次终态钩子，
        # 保证主会话不会永远等不到回帖。turn_id 去重使其与钩子不冲突。
        from .lifecycle import on_turn_settled

        await on_turn_settled(sid, "")
    finally:
        # 释放并发闸预约位（P1-5）。turn 已结束，_running_members 改由
        # 活 turn 判据计数；此处不释放会让额度永久少一个。
        _release(team_id, instance_id)


def _TURN_STOP_setdefault(session_id: str):
    from ..server_shared import _TURN_STOP

    return _TURN_STOP.setdefault(session_id, asyncio.Event())


async def _broadcast_status(team_id: str, client: str = "main") -> None:
    """推 ``team.changed``：成员面板与总览页共用这一个事件（§5.3）。"""
    team = store.get_team(team_id)
    if team is None:
        return
    await _push_session_event(
        str(team.get("main_session_id") or ""),
        "team.changed",
        {"team_id": team_id, "team": team_status.team_payload(team, client)},
    )


async def deliver(
    team_id: str,
    instance_id: str,
    text: str,
    client: str = "main",
    wait: bool = True,
    topic_id: str = store.DEFAULT_TOPIC_ID,
    delivery_id: str = "",
    _generation: int | None = None,
) -> dict:
    """投递一条消息给成员实例。返回三态回执（纪律 2）。

    ``{ok, receipt: delivered|stalled|failed, reason?, instance_id, session_id}``

    - ``delivered`` — 有可验证证据：steer 队列里有 steer_id，或成员 turn 已由
      我们启动。
    - ``stalled``   — 发出去了但成员没进入 working（可能已生效）。**不要自动
      重发**，先看成员工作台。
    - ``failed``    — 确定没发（blocked 原子拒绝 / 成员不存在 / 无 session）。
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "receipt": "failed", "reason": "empty_text",
                "error": t("Delivery content is empty", "投递内容不能为空")}

    team = store.get_team(team_id)
    if team is None:
        return {"ok": False, "receipt": "failed", "reason": "unknown_team",
                "error": t(f"Unknown team {team_id}", f"未知团队 {team_id}")}
    member = store.get_member(team_id, instance_id)
    if member is None:
        return {"ok": False, "receipt": "failed", "reason": "unknown_member",
                "error": t(f"No member instance in team {instance_id}",
                           f"团队里没有成员实例 {instance_id}")}

    sid = str(member.get("session_id") or "")
    if not sid:
        return {"ok": False, "receipt": "failed", "reason": "no_session",
                "error": t("This member has no bound session",
                           "该成员没有绑定 session")}

    # ── P09 话题：非默认话题用成员在**该话题**的专属会话（空上下文，不混入
    # 其它话题的工作记录）；停止 / 暂停 / 代际不符 → 零投递。──
    from . import topics as team_topics

    if topic_id != store.DEFAULT_TOPIC_ID:
        _tp = store.get_topic(team, topic_id)
        if _tp is None:
            return {"ok": False, "receipt": "failed", "reason": "unknown_topic",
                    "instance_id": instance_id,
                    "error": t("Unknown topic", "话题不存在")}
        _ms = ((_tp.get("member_sessions") or {}).get(instance_id) or {})
        sid = str(_ms.get("active_sid") or "")
        if not sid:
            return {"ok": False, "receipt": "failed", "reason": "no_topic_session",
                    "instance_id": instance_id,
                    "error": t("This member has no session in this topic yet",
                               "该成员在本话题还没有工作会话")}
    _state, _gen = team_topics.state_of(team, topic_id)
    if _state != "active":
        return {"ok": False, "receipt": "failed", "reason": f"topic_{_state}",
                "instance_id": instance_id, "session_id": sid,
                "error": t("Discussion is stopped or paused; resume to continue",
                           "讨论已停止或暂停，续开后才能继续")}
    if _generation is not None and _generation != _gen:
        return {"ok": False, "receipt": "failed", "reason": "topic_stale",
                "instance_id": instance_id, "session_id": sid,
                "error": t("The discussion moved on; this delivery was cancelled",
                           "讨论已进入新一代，这条投递已取消")}

    # ── 纪律 1：blocked 时原子拒绝，一个字都不发 ──
    if sid in _PENDING_RESUME:
        _log.info(
            "team_deliver_refused_blocked team=%s instance=%s", team_id, instance_id
        )
        return {
            "ok": False,
            "receipt": "failed",
            "reason": "agent_blocked",
            "instance_id": instance_id,
            "session_id": sid,
            "error": t(
                "This member is stopped on a permission/question confirmation; "
                "delivery was atomically refused (nothing was sent). "
                "Answer its question first.",
                "该成员正停在权限/提问确认上，投递已原子拒绝（未发送任何内容）。"
                "请先回答它的问题。"
            ),
        }

    slug = str(team.get("project_slug") or "default")

    # ── 成员在跑 → steer（不打断，下个超步边界吸收）──
    if _is_live(sid):
        steer_id = f"team-{instance_id}-{uuid.uuid4().hex[:8]}"
        steer_enqueue(sid, {
            "steer_id": steer_id,
            "turn_id": _RUNNING_TURNS.get(sid) or "",
            "text": text,
            "injected_at": time.time(),
            # origin="team"：段末清场（steer_keep_channel）保留本条目，等成员
            # 下一个 turn 排水。团队投递没有「客户端重发」兜底方，清场即永久
            # 丢失而回执已报 delivered——与 channel/task/worker 同待遇。
            "origin": "team",
            "extra_kwargs": {"ginno_team_delivery": {
                "team_id": team_id, "instance_id": instance_id,
                "topic_id": topic_id, "delivery_id": delivery_id,
            }},
        })
        # 纪律 3：证据 = steer 队列里确实有这个 id。
        from ..server_shared import _STEER_STASH

        queued = any(
            e.get("steer_id") == steer_id for e in (_STEER_STASH.get(sid) or [])
        )
        receipt = "delivered" if queued else "stalled"
        _log.info(
            "team_deliver_steered team=%s instance=%s steer=%s receipt=%s",
            team_id, instance_id, steer_id, receipt,
        )
        if wait:
            # 回帖由 teams.lifecycle 钩子在该 turn 的**真实终态点**触发
            # （engine/resume），不再 spawn 轮询 waiter。
            # 此前每条 steer 各 spawn 一个 waiter → N 次 steer = N 条重复回帖
            # + N 个 0.4s×1800s 轮询任务，且 30 分钟超时后回帖永久丢失
            # （backlog P1-4）。钩子按 turn_id 去重，一个 turn 只回一帖。
            pass
        return {"ok": receipt == "delivered", "receipt": receipt,
                "instance_id": instance_id, "session_id": sid,
                "steer_id": steer_id, "channel": "steer"}

    # ── 并发闸（§5.6）：满员排队，turn 结束自动 drain ──
    if _running_members(team) >= store.max_concurrent_running():
        _QUEUES.setdefault(team_id, []).append({
            "instance_id": instance_id, "text": text, "client": client,
            "topic_id": topic_id, "generation": _gen, "delivery_id": delivery_id,
        })
        store.patch_member(team_id, instance_id, {
            "status_detail": t("Queued (team concurrency is full)",
                               "排队中（团队并发已满）"),
        })
        await _broadcast_status(team_id, client)
        _log.info(
            "team_deliver_queued team=%s instance=%s running=%d queue=%d",
            team_id, instance_id, store.max_concurrent_running(),
            len(_QUEUES.get(team_id) or []),
        )
        # 证据 = 队列里确实有这条（纪律 3 的队列版）。
        return {"ok": True, "receipt": "delivered", "channel": "queue",
                "instance_id": instance_id, "session_id": sid,
                "queued": len(_QUEUES.get(team_id) or [])}

    # ── 成员空闲 → 起一个 managed turn ──
    session = _SESSIONS.get(sid)
    if session is None:
        from ..api.sessions import _ensure_session  # lazy: cycle

        session = _ensure_session(sid)
    if session is None:
        return {"ok": False, "receipt": "failed", "reason": "session_unavailable",
                "error": t(f"Member session {sid} unavailable",
                           f"成员 session {sid} 不可用")}

    # 同步占位后再 spawn：堵住「闸检查 → task 内登记 _RUNNING_TURNS」的窗口
    # （backlog P1-5：两个并发 deliver 否则可同时通过闸）。
    _reserve(team_id, instance_id)
    # ack 通道先于 spawn 注册（方案②）：runner 登记即 notify，事件驱动确认
    # 取代 50ms 盲轮询——慢启动 turn 不再被固定窗口误报 stalled。
    ack_fut = asyncio.get_running_loop().create_future()
    server_shared._TURN_START_ACKS[sid] = ack_fut
    # 老路径（默认话题、无台账）保持三参调用——测试 / 外部 patch 的签名契约不变。
    if topic_id == store.DEFAULT_TOPIC_ID and not delivery_id:
        spawn_bg(_run_member_turn(team_id, instance_id, text))
    else:
        spawn_bg(_run_member_turn(team_id, instance_id, text,
                                  topic_id=topic_id, delivery_id=delivery_id, target_sid=sid))
    try:
        started = await _await_turn_start(sid)
    finally:
        if server_shared._TURN_START_ACKS.get(sid) is ack_fut:
            server_shared._TURN_START_ACKS.pop(sid, None)
    receipt = "delivered" if started else "stalled"
    _log.info(
        "team_deliver_new_turn team=%s instance=%s session=%s receipt=%s slug=%s",
        team_id, instance_id, sid, receipt, slug,
    )
    return {"ok": receipt == "delivered", "receipt": receipt,
            "instance_id": instance_id, "session_id": sid, "channel": "turn"}


# ack 等待超时（秒）：worker 前置（graph 构建/checkpoint IO/turn lock 排队）
# 的合理上限——超过即按老语义回查 stalled。测试可 monkeypatch（见
# test_team_deliver_ack.py）。
_ACK_TIMEOUT_S = 15.0


async def _await_turn_start(session_id: str, timeout_s: float | None = None) -> bool:
    """等 managed turn 登记进 _RUNNING_TURNS（投递证据，纪律 3）。

    方案②事件驱动（2026-11-18 待决策项 b）：优先等 ``notify_turn_started``
    的推式 ack——登记无论多晚（graph 构建/checkpoint IO/事件循环拥堵），
    事件一到即确认，不再被固定轮询窗口误报。fail-safe：ack 超时（默认
    ``_ACK_TIMEOUT_S``）后回查 ``_is_live``（老语义兜底）——真死信仍报
    stalled；ack 机制故障但 turn 真起来了时不冤枉。
    """
    fut = server_shared._TURN_START_ACKS.get(session_id)
    if (fut is not None and fut.done()) or _is_live(session_id):
        return True  # 事件已到（或 turn 早已 live）——竞态保险
    timeout = _ACK_TIMEOUT_S if timeout_s is None else timeout_s
    try:
        if fut is not None:
            await asyncio.wait_for(asyncio.shield(fut), timeout)
            return True
    except asyncio.TimeoutError:
        pass
    return _is_live(session_id)


async def resolve_agent_mention(
    main_session_id: str, agent_id: str, text: str, action_key: str = "",
) -> dict | None:
    """@agent 在**团队主会话**里的投递解析（§5.2 步骤 2）。

    返回 None 表示「这不是团队主会话，走旧的 persona 覆盖语义」——普通会话
    行为完全不变（向后兼容，零回归）。
    """
    found = store.team_of_session(main_session_id)
    if found is None:
        return None
    team, member = found
    if member is not None:
        # 在成员工作台里 @ 别的 agent：本期不支持成员间直连（§5.2 要点 3，
        # 一切经主会话，可解释性优先）。按旧语义处理。
        return None
    team_id = str(team.get("id"))
    target = store.member_of_agent(team_id, agent_id)
    if target is None:
        return {
            "ok": False,
            "receipt": "failed",
            "reason": "not_a_member",
            "error": t(f'"{agent_id}" is not a member of this team. @ can only '
                        "deliver to joined members.",
                       f"「{agent_id}」不是本团队成员。@ 只能投递给已加入的成员。"),
        }
    # v1.3：走带台账的统一入口（去重 / 预算 / 回执落账），话题 = 这条广场
    # 会话所属话题（旧群主会话 = 默认话题）。无动作键时每次调用都是新动作。
    from . import topics as team_topics

    topic = store.topic_of_session(team, main_session_id) or {}
    return await team_topics.deliver_tracked(
        team_id, str(topic.get("topic_id") or store.DEFAULT_TOPIC_ID),
        str(target.get("instance_id")), text,
        action_key=action_key or f"mention:{uuid.uuid4().hex[:12]}",
    )
