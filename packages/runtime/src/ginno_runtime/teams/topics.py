"""团队话题 + 投递台账 + 讨论预算（docs/agent-product-review v1.3 P08–P09 / 技术方案 §7）。

团队 = 同级交流空间；话题 = 团队下的一条公共消息流（自己的主会话）。旧群的
``main_session_id`` 即**默认话题**（``store.DEFAULT_TOPIC_ID``）——旧编制没有
``topics`` 字段时按「隐式默认话题、active、generation 0」读取，行为与升级前逐字
一致（兼容旧群）。老工具 / 老 API 不带 topic 时一律落默认话题。

存储全在 ``teams/<id>.json``（复用 store 的锁 + 原子落盘）：

* ``topics[]``  ``{topic_id,title,main_session_id,state,paused_reason,generation,
  budget{max_responses,max_hop,used},member_sessions{iid:{active_sid,sids[]}}}``
* ``deliveries[]`` ``{delivery_id,root_id,reply_to,topic_id,sender,target_instance,
  target_sid,hop,state,evidence_id,seq,action_key,body_hash,generation,chain,created}``
* ``idempotency{}``  ``action_key → {body_hash,topic_id,delivery_ids[]}``

硬纪律（P09 验收）：

1. **同一动作键同一载荷只投一次**：``reserve```` 在锁内查台账，重放返回原回执；
   同键不同载荷拒绝（409 语义），**不另扣预算**。
2. **blocked 零投递 / stalled 零自动重发**：沿用 deliver 的三态回执，这里只记账。
3. **停止边界**：stop 递增 ``generation``、撤销待派发、请求取消在途；迟到的
   成员结果只落记录（delivery→stopped + 成员记录），不进公共流、不激活下一人。
   resume 开新一代并重置预算，**不重放**旧动作。
4. **预算**：成员响应次数 / 转交深度任一触顶 → 话题 paused，等人续开。
"""

from __future__ import annotations

import hashlib
import time
import uuid

from ..lang import t
from ..server_shared import _log, _TURN_STOP
from . import store

MAX_LEDGER = 200  # 每团队保留的投递记录条数（只增不删的审计流水，超限裁最旧）


def _hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# 话题读取
# --------------------------------------------------------------------------- #

def topics_view(team: dict) -> list[dict]:
    """前端用话题列表（含隐式默认话题）。不写盘。"""
    out = []
    seen_main = set()
    for tp in (team or {}).get("topics") or []:
        out.append(dict(tp))
        seen_main.add(tp.get("topic_id"))
    if store.DEFAULT_TOPIC_ID not in seen_main:
        out.insert(0, {
            "topic_id": store.DEFAULT_TOPIC_ID,
            "title": "Main",
            "main_session_id": str((team or {}).get("main_session_id") or ""),
            "state": "active", "paused_reason": "", "generation": 0,
            "budget": {"max_responses": store.DEFAULT_MAX_RESPONSES,
                       "max_hop": store.DEFAULT_MAX_HOP, "used": 0},
            "member_sessions": {}, "implicit": True,
        })
    return out


def state_of(team: dict, topic_id: str) -> tuple[str, int]:
    """(state, generation)。隐式默认话题 = active / 0。"""
    tp = store.get_topic(team, topic_id)
    if tp is None:
        return ("active", 0) if topic_id == store.DEFAULT_TOPIC_ID else ("missing", -1)
    return str(tp.get("state") or "active"), int(tp.get("generation") or 0)


def topic_of_member_session(team: dict, instance_id: str, session_id: str) -> dict | None:
    """成员的这条会话属于哪个话题（话题专属会话 → 该话题；否则默认话题）。"""
    for tp in (team or {}).get("topics") or []:
        ms = (tp.get("member_sessions") or {}).get(instance_id) or {}
        if session_id and session_id in (ms.get("sids") or []):
            return tp
    return next((x for x in topics_view(team) if x.get("topic_id") == store.DEFAULT_TOPIC_ID), None)


# --------------------------------------------------------------------------- #
# 话题写入
# --------------------------------------------------------------------------- #

def create_topic(team_id: str, title: str, main_session_id: str) -> dict | None:
    """新话题：公共流是独立主会话（空上下文），成员会话按需创建。"""
    title = (title or "").strip()
    if not title or not main_session_id:
        return None
    tid = f"tp_{uuid.uuid4().hex[:8]}"

    def _fn(data: dict) -> dict:
        if len(data.get("topics") or []) >= 20:
            raise store.Reject("topic_limit", t("A team can have at most 20 topics", "一个团队最多 20 个话题"))
        tp = {
            "topic_id": tid, "title": title[:80], "main_session_id": main_session_id,
            "state": "active", "paused_reason": "", "generation": 1,
            "budget": {"max_responses": store.DEFAULT_MAX_RESPONSES,
                       "max_hop": store.DEFAULT_MAX_HOP, "used": 0},
            "member_sessions": {}, "created": time.time(), "updated": time.time(),
        }
        data.setdefault("topics", []).append(tp)
        return tp

    _data, out = store.mutate_team(team_id, _fn)
    if isinstance(out, store.Reject):
        _log.warning("team_topic_rejected team=%s reason=%s", team_id, out.reason)
        return None
    return out


def patch_topic(team_id: str, topic_id: str, patch: dict) -> dict | None:
    title = str((patch or {}).get("title") or "").strip()
    if not title:
        return None

    def _fn(data: dict) -> dict | None:
        for tp in data.get("topics") or []:
            if tp.get("topic_id") == topic_id:
                tp["title"] = title[:80]
                tp["updated"] = time.time()
                return tp
        return None

    _data, out = store.mutate_team(team_id, _fn)
    return out


def _materialize_default(data: dict) -> dict:
    for tp in data.get("topics") or []:
        if tp.get("topic_id") == store.DEFAULT_TOPIC_ID:
            return tp
    tp = {
        "topic_id": store.DEFAULT_TOPIC_ID, "title": "Main",
        "main_session_id": str(data.get("main_session_id") or ""),
        "state": "active", "paused_reason": "", "generation": 0,
        "budget": {"max_responses": store.DEFAULT_MAX_RESPONSES,
                   "max_hop": store.DEFAULT_MAX_HOP, "used": 0},
        "member_sessions": {}, "created": time.time(), "updated": time.time(),
    }
    data.setdefault("topics", []).insert(0, tp)
    return tp


def stop_topic(team_id: str, topic_id: str) -> dict:
    """停止讨论：待派发撤销、在途请求取消、迟到结果只落记录。幂等。"""
    def _fn(data: dict) -> dict:
        tp = (_materialize_default(data) if topic_id == store.DEFAULT_TOPIC_ID
              else store.get_topic(data, topic_id))
        if tp is None:
            raise store.Reject("unknown_topic", t("Unknown topic", "话题不存在"))
        if tp.get("state") == "stopped":
            return {"topic": tp, "changed": False}
        old_gen = int(tp.get("generation") or 0)
        tp["state"] = "stopped"
        tp["paused_reason"] = ""
        tp["generation"] = old_gen + 1
        tp["updated"] = time.time()
        # 待派发（pending / 排队）直接撤销；已送达的在途等迟到结果来标 stopped。
        for d in data.get("deliveries") or []:
            if d.get("topic_id") == topic_id and d.get("generation") == old_gen \
                    and d.get("state") in ("pending", "queued"):
                d["state"] = "stopped"
                d["updated"] = time.time()
        return {"topic": tp, "changed": True, "old_gen": old_gen}

    data, out = store.mutate_team(team_id, _fn)
    if isinstance(out, store.Reject):
        return {"ok": False, "reason": out.reason, "error": out.message}
    assert data is not None and not isinstance(out, store.Reject)
    if out["changed"]:
        _request_cancel(data, topic_id, out["old_gen"])
        _log.info("team_topic_stopped team=%s topic=%s gen=%s", team_id, topic_id, out["old_gen"] + 1)
    return {"ok": True, "topic": out["topic"], "changed": bool(out["changed"])}


def _request_cancel(team: dict, topic_id: str, old_gen: int) -> None:
    """对在途成员 turn 置位协作式停止信号（与用户 ⏹ 同一通道）。只作用于
    本话题、本代已送达的投递所指向的会话。"""
    for d in team.get("deliveries") or []:
        if d.get("topic_id") != topic_id or d.get("generation") != old_gen:
            continue
        if d.get("state") != "delivered":
            continue
        sid = str(d.get("target_sid") or "")
        evt = _TURN_STOP.get(sid)
        if evt is not None and not evt.is_set():
            evt.set()
            _log.info("team_topic_cancel_requested team=%s topic=%s session=%s",
                      team.get("id"), topic_id, sid)


def resume_topic(team_id: str, topic_id: str) -> dict:
    """续开：新一代 + 重置预算。不重放任何旧动作（P09-05）。"""
    def _fn(data: dict) -> dict:
        tp = (_materialize_default(data) if topic_id == store.DEFAULT_TOPIC_ID
              else store.get_topic(data, topic_id))
        if tp is None:
            raise store.Reject("unknown_topic", t("Unknown topic", "话题不存在"))
        if tp.get("state") == "active":
            return {"topic": tp, "changed": False}
        old_gen = int(tp.get("generation") or 0)
        tp["state"] = "active"
        tp["paused_reason"] = ""
        tp["generation"] = old_gen + 1
        # 上一代仍在途的投递作废：它们的迟到结果不再算本代回帖。
        for d in data.get("deliveries") or []:
            if d.get("topic_id") == topic_id and d.get("generation") == old_gen \
                    and d.get("state") in ("delivered", "stalled"):
                d["state"] = "stopped"
                d["updated"] = time.time()
        tp["budget"] = {**(tp.get("budget") or {}), "used": 0}
        tp["updated"] = time.time()
        return {"topic": tp, "changed": True}

    data, out = store.mutate_team(team_id, _fn)
    if isinstance(out, store.Reject):
        return {"ok": False, "reason": out.reason, "error": out.message}
    assert data is not None and not isinstance(out, store.Reject)
    return {"ok": True, "topic": out["topic"]}


# --------------------------------------------------------------------------- #
# 投递台账：去重 + 预算预占（锁内）
# --------------------------------------------------------------------------- #

def reserve(
    team_id: str,
    topic_id: str,
    target_instance: str,
    *,
    body: str,
    action_key: str,
    sender: str = "user",
    hop: int = 0,
    root_id: str = "",
    reply_to: str = "",
    chain: list[str] | None = None,
) -> dict:
    """锁内：幂等检查 → 阻塞/停止检查 → 预算预占 → 落 pending 投递。

    返回 ``{ok, replay?, delivery?, reason?, error?}``。``replay`` 表示同键
    同载荷的重放：调用方应返回原回执，不再投递、不再扣预算。
    """
    body_hash = _hash(body)
    seq = uuid.uuid4().hex[:6]

    def _fn(data: dict) -> dict:
        # 老群首次使用话题能力时补默认话题（不改旧行为，只落一条记录）。
        if topic_id == store.DEFAULT_TOPIC_ID:
            tp = _materialize_default(data)
        else:
            tp = store.get_topic(data, topic_id)
        if tp is None:
            raise store.Reject("unknown_topic", t("Unknown topic", "话题不存在"))
        if tp.get("main_session_id") in (None, ""):
            raise store.Reject("no_topic_session", t("This topic has no public stream", "该话题没有公共流"))

        idem = data.setdefault("idempotency", {})
        prior = idem.get(action_key)
        if prior is not None:
            if prior.get("body_hash") != body_hash or prior.get("topic_id") != topic_id:
                raise store.Reject(
                    "idempotency_conflict",
                    t("This action key was already used with different content",
                      "该操作键已用于不同内容"),
                )
            prior_d = [d for d in data.get("deliveries") or []
                       if d.get("action_key") == action_key and d.get("target_instance") == target_instance]
            # 确定没发（failed：blocked 原子拒绝等）的投递，修复后**同一动作重试**
            # 允许再试一次（新记录）；delivered / stalled / stopped 一律回原回执。
            if prior_d and not all(d.get("state") == "failed" for d in prior_d):
                return {"ok": True, "replay": True, "deliveries": prior_d}

        member = next((m for m in data.get("members") or []
                       if m.get("instance_id") == target_instance), None)
        if member is None:
            raise store.Reject("unknown_member",
                               t(f"No member instance {target_instance}", f"没有成员实例 {target_instance}"))
        if sender != "user" and sender == target_instance:
            raise store.Reject("self_trigger",
                               t("A member cannot address itself", "成员不能点名自己"))

        state, gen = str(tp.get("state") or "active"), int(tp.get("generation") or 0)
        if state == "stopped":
            raise store.Reject("topic_stopped",
                               t("Discussion is stopped; resume to continue", "讨论已停止，续开后才能继续"))
        budget = dict(tp.get("budget") or {})
        max_hop = int(budget.get("max_hop") or store.DEFAULT_MAX_HOP)
        max_resp = int(budget.get("max_responses") or store.DEFAULT_MAX_RESPONSES)
        if state == "paused":
            raise store.Reject("paused",
                               t("Discussion is paused; resume to continue", "讨论已暂停，续开后才能继续"))
        if hop > max_hop:
            tp["state"] = "paused"
            tp["paused_reason"] = "hop_exhausted"
            raise store.Reject("hop_exhausted",
                               t(f"Hand-off depth limit reached ({max_hop}); resume to continue",
                                 f"转交深度已达上限（{max_hop}），续开后才能继续"), persist=True)
        if int(budget.get("used") or 0) >= max_resp:
            tp["state"] = "paused"
            tp["paused_reason"] = "budget_exhausted"
            raise store.Reject("budget_exhausted",
                               t(f"Member response budget exhausted ({max_resp}); resume to continue",
                                 f"成员响应预算已用尽（{max_resp}），续开后才能继续"), persist=True)

        # 循环 / 重复边：同一根消息上，边 (sender→target) 只允许出现一次，
        # 且目标不得出现在祖先链里（A→B→A）。
        ancestry = list(chain or [])
        if target_instance in ancestry:
            raise store.Reject("cycle",
                               t(f"{target_instance} is already in this hand-off chain", f"{target_instance} 已在本次转交链上"))
        root = root_id or ""
        if root and any(
            d.get("root_id") == root and d.get("sender") == sender
            and d.get("target_instance") == target_instance
            and d.get("state") in ("pending", "queued", "delivered")
            for d in data.get("deliveries") or []
        ):
            raise store.Reject("duplicate_edge",
                               t("This hand-off was already delivered in this thread", "本次讨论里已投递过这条转交"))

        budget["used"] = int(budget.get("used") or 0) + 1
        tp["budget"] = budget
        tp["updated"] = time.time()

        delivery = {
            "delivery_id": f"dl_{uuid.uuid4().hex[:10]}",
            "root_id": root,
            "reply_to": reply_to,
            "topic_id": topic_id,
            "sender": sender,
            "sender_label": (store.member_label(next(
                (m for m in data.get("members") or [] if m.get("instance_id") == sender), {},
            )) if sender != "user" else "user"),
            "target_instance": target_instance,
            "target_label": store.member_label(member),
            "target_agent_id": str(member.get("agent_id") or ""),
            "hop": hop,
            "state": "pending",
            "evidence_id": "",
            "seq": seq,
            "action_key": action_key,
            "body_hash": body_hash,
            "generation": gen,
            "chain": [*ancestry, target_instance],
            "created": time.time(),
            "updated": time.time(),
        }
        ledger = data.setdefault("deliveries", [])
        ledger.append(delivery)
        if len(ledger) > MAX_LEDGER:
            del ledger[: len(ledger) - MAX_LEDGER]
        idem[action_key] = {"body_hash": body_hash, "topic_id": topic_id,
                           "delivery_ids": [*(idem.get(action_key, {}).get("delivery_ids") or []),
                                            delivery["delivery_id"]]}
        return {"ok": True, "delivery": delivery, "topic": dict(tp)}

    data, out = store.mutate_team(team_id, _fn)
    if isinstance(out, store.Reject):
        return {"ok": False, "reason": out.reason, "error": out.message}
    assert out is not None
    return out


def finalize(team_id: str, delivery_id: str, state: str, evidence_id: str = "", extra: dict | None = None) -> None:
    """回执落账：delivered / stalled / failed / stopped。幂等（同值重写无害）。"""
    def _fn(data: dict) -> None:
        for d in data.get("deliveries") or []:
            if d.get("delivery_id") == delivery_id:
                refunded = d.get("state") != "failed" and state == "failed"
                d["state"] = state
                if refunded and d.get("topic_id"):
                    # 确定没发 → 退回这次预算预占（成员没有响应，不该计数）。
                    tp = store.get_topic(data, str(d["topic_id"]))
                    if tp is not None:
                        b = dict(tp.get("budget") or {})
                        b["used"] = max(0, int(b.get("used") or 0) - 1)
                        tp["budget"] = b
                if evidence_id:
                    d["evidence_id"] = evidence_id
                for k, v in (extra or {}).items():
                    d[k] = v
                d["updated"] = time.time()
                return

    store.mutate_team(team_id, _fn)


def deliveries_view(team: dict, topic_id: str | None = None) -> list[dict]:
    out = [dict(d) for d in (team or {}).get("deliveries") or []]
    if topic_id:
        out = [d for d in out if d.get("topic_id") == topic_id]
    return out


def inbound_for(team: dict, instance_id: str, session_id: str) -> dict | None:
    """该成员会话**当前这一代**收到的最近一条已送达投递（成员转发的依据）。"""
    topic = topic_of_member_session(team, instance_id, session_id)
    gen = int((topic or {}).get("generation") or 0)
    tid = (topic or {}).get("topic_id")
    best = None
    for d in (team or {}).get("deliveries") or []:
        if d.get("target_instance") != instance_id or d.get("topic_id") != tid:
            continue
        if d.get("generation") != gen or d.get("state") != "delivered":
            continue
        if session_id and d.get("target_sid") and d["target_sid"] != session_id:
            continue
        if best is None or float(d.get("created") or 0) >= float(best.get("created") or 0):
            best = d
    return best


def delivery_for_target(team: dict, session_id: str) -> dict | None:
    """回帖落点：最近一条指向该会话、仍属**当前代**的已送达 / 待核实投递。

    话题已停止 → 仍返回它（调用方据此把迟到结果只落记录，P09-05）。
    没有命中（用户直接在成员工作台起 turn / 旧群 / 续开后的旧投递）→ None，
    调用方走旧群语义。"""
    best = None
    for d in (team or {}).get("deliveries") or []:
        if d.get("target_sid") == session_id and d.get("state") in ("delivered", "stalled"):
            if best is None or float(d.get("created") or 0) >= float(best.get("created") or 0):
                best = d
    if best is None:
        return None
    state, gen = state_of(team, str(best.get("topic_id") or store.DEFAULT_TOPIC_ID))
    if state == "stopped":
        return best
    return best if int(best.get("generation") or 0) == gen else None


def set_member_session(team_id: str, topic_id: str, instance_id: str, session_id: str) -> dict | None:
    """登记话题专属成员会话（active_sid + 历史列表）。"""
    def _fn(data: dict) -> dict | None:
        tp = (_materialize_default(data) if topic_id == store.DEFAULT_TOPIC_ID
              else store.get_topic(data, topic_id))
        if tp is None:
            return None
        ms = tp.setdefault("member_sessions", {})
        cur = ms.get(instance_id) or {"active_sid": "", "sids": []}
        if session_id not in cur["sids"]:
            cur["sids"].append(session_id)
        cur["active_sid"] = session_id
        ms[instance_id] = cur
        tp["updated"] = time.time()
        return cur

    _data, out = store.mutate_team(team_id, _fn)
    return out


def record_late(team_id: str, delivery_id: str, text: str = "") -> None:
    """迟到结果只落记录：投递标 stopped，正文截短存进投递记录（成员记录可查）。"""
    finalize(team_id, delivery_id, "stopped", extra={
        "late_result": (text or "")[:2000], "late_at": time.time(),
    })


# --------------------------------------------------------------------------- #
# 统一投递入口（用户 @ / API / 成员转发都走这里：去重 → 预占 → 投递 → 落账）
# --------------------------------------------------------------------------- #

def _replay_result(team: dict, deliveries: list[dict], instance_id: str) -> dict:
    """重放：把台账里的原回执按原样返回（不再投递、不扣预算）。"""
    d = next((x for x in deliveries if x.get("target_instance") == instance_id), None)
    if d is None:
        return {"ok": False, "receipt": "failed", "reason": "no_receipt",
                "instance_id": instance_id}
    state = str(d.get("state") or "stalled")
    return {
        "ok": state == "delivered", "receipt": state if state in ("delivered", "stalled") else "failed",
        "reason": "replayed", "replay": True, "instance_id": instance_id,
        "session_id": d.get("target_sid"), "delivery_id": d.get("delivery_id"),
        "evidence_id": d.get("evidence_id", ""),
    }


async def ensure_topic_member_session(team: dict, topic_id: str, instance_id: str) -> str:
    """保证成员在该话题有一条专属会话（新话题从空上下文开始）；返回 sid。"""
    tp = store.get_topic(team, topic_id)
    if tp is None:
        return ""
    ms = (tp.get("member_sessions") or {}).get(instance_id) or {}
    sid = str(ms.get("active_sid") or "")
    if sid:
        return sid
    member = store.get_member(str(team["id"]), instance_id) or {}
    from ..api.sessions import CreateSessionRequest, create_session  # lazy: cycle

    resp = await create_session(CreateSessionRequest(
        project_slug=str(team.get("project_slug") or "default"),
        workspace=str((team.get("shared_workspace") or {}).get("workspace") or ""),
        agent_id=str(member.get("agent_id") or ""),
        title=f"{member.get('display_name') or member.get('agent_id')} · {tp.get('title') or topic_id}",
        type="team-member",
        # 话题目录独立：不继承其它话题的挂载，只带团队共享 workspace。
        parent_session_id=str(tp.get("main_session_id") or "") or None,
    ))
    if not resp.get("ok"):
        return ""
    sid = str(resp["id"])
    set_member_session(str(team["id"]), topic_id, instance_id, sid)
    # 历史会话列表登记（供 team_of_session / 状态 / 用量反查）；**不改**活跃会话。
    store.mutate_team(str(team["id"]), lambda data: [
        m.setdefault("session_ids", []).append(sid)
        for m in data.get("members") or []
        if m.get("instance_id") == instance_id and sid not in (m.get("session_ids") or [])
    ])
    return sid


async def deliver_tracked(
    team_id: str,
    topic_id: str,
    target_instance: str,
    text: str,
    *,
    action_key: str,
    sender: str = "user",
    hop: int = 0,
    root_id: str = "",
    reply_to: str = "",
    chain: list[str] | None = None,
    client: str = "main",
) -> dict:
    """带去重 / 预算 / 回执台账的投递。返回 :func:`deliver` 的回执 + delivery_id。"""
    from .deliver import deliver

    team = store.get_team(team_id)
    if team is None:
        return {"ok": False, "receipt": "failed", "reason": "unknown_team"}
    r = reserve(team_id, topic_id, target_instance, body=text, action_key=action_key,
                sender=sender, hop=hop, root_id=root_id, reply_to=reply_to, chain=chain)
    if not r.get("ok"):
        return {**r, "receipt": "failed", "instance_id": target_instance}
    if r.get("replay"):
        return _replay_result(team, r.get("deliveries") or [], target_instance)
    d = r["delivery"]
    team = store.get_team(team_id) or team
    if topic_id != store.DEFAULT_TOPIC_ID:
        sid = await ensure_topic_member_session(team, topic_id, target_instance)
        if not sid:
            finalize(team_id, d["delivery_id"], "failed", extra={"reason": "no_topic_session"})
            return {"ok": False, "receipt": "failed", "reason": "no_topic_session",
                    "instance_id": target_instance, "delivery_id": d["delivery_id"]}
    result = await deliver(team_id, target_instance, text, client=client,
                           topic_id=topic_id, delivery_id=d["delivery_id"])
    # 台账状态：排队中记 queued（停止时可整批撤销；drain 后再落 delivered/stalled），
    # 其余与回执同词。
    ledger_state = ("queued" if result.get("channel") == "queue"
                    else str(result.get("receipt") or "stalled"))
    finalize(team_id, d["delivery_id"], ledger_state,
             evidence_id=str(result.get("steer_id") or result.get("session_id") or ""),
             extra={"target_sid": result.get("session_id") or "",
                    "reason": str(result.get("reason") or "")})
    return {**result, "delivery_id": d["delivery_id"], "topic_id": topic_id,
            "target_label": d.get("target_label")}


def _is_moderator(team: dict, member: dict) -> bool:
    mod = str((team or {}).get("moderator_instance_id") or "")
    if not mod:
        mod = str((team or {}).get("leader_instance_id") or "")
    return bool(mod) and mod == str((member or {}).get("instance_id") or "")


async def send_to_member(session_id: str, target_instance_ids: list[str], body: str,
                         reply_to: str = "") -> dict:
    """成员 → 成员的结构化点名（P09「成员互相交流」）。发件人由运行态 session
    决定，调用方不能伪造；自然语言里的 @ / 引用永远不会走到这里。"""
    from ..server_shared import _RUNNING_TURNS

    body = (body or "").strip()
    located = store.team_of_session(session_id)
    if located is None or located[1] is None:
        return {"ok": False, "reason": "not_a_member",
                "error": t("This session is not a team member instance", "本会话不是团队成员实例")}
    team, sender = located
    team_id = str(team.get("id"))
    sid_iid = str(sender.get("instance_id"))
    mode = str(team.get("mode") or "")
    if mode not in store.MODES:
        return {"ok": False, "reason": "mode_not_allowed",
                "error": t("Member-to-member addressing is disabled in this team's mode",
                           "本团队当前交流模式未开启成员互相点名")}
    if not body:
        return {"ok": False, "reason": "empty_body",
                "error": t("Message body is required", "消息正文必填")}
    targets: list[str] = []
    for iid in target_instance_ids or []:
        iid = str(iid or "").strip()
        if iid and iid not in targets:
            targets.append(iid)
    if not targets:
        return {"ok": False, "reason": "no_target",
                "error": t("target_instance_ids is required", "需要目标成员实例")}

    topic = topic_of_member_session(team, sid_iid, session_id) or {}
    topic_id = str(topic.get("topic_id") or store.DEFAULT_TOPIC_ID)
    inbound = inbound_for(team, sid_iid, session_id)
    if mode == "mention" and inbound is None:
        return {"ok": False, "reason": "not_addressed",
                "error": t("You were not addressed in this topic; in mention mode members "
                           "only act on explicit addressing", "你在本话题未被点名；点名模式下成员只响应显式点名")}
    if mode == "moderator" and inbound is None and not _is_moderator(team, sender):
        return {"ok": False, "reason": "not_invited",
                "error": t("Only the moderator can open a hand-off; wait to be invited",
                           "只有主持人可以主动发起转交，请等待被邀请")}
    hop = (int(inbound.get("hop") or 0) + 1) if inbound else 0
    root_id = str(inbound.get("root_id") or inbound.get("delivery_id") or "") if inbound else ""
    chain = list(inbound.get("chain") or []) if inbound else [sid_iid]
    if reply_to:
        ok_rt = any(d.get("delivery_id") == reply_to and d.get("target_instance") == sid_iid
                    and d.get("topic_id") == topic_id
                    for d in (team.get("deliveries") or []))
        if not ok_rt:
            return {"ok": False, "reason": "bad_reply_to",
                    "error": t("reply_to must be a delivery addressed to you in this topic",
                               "reply_to 必须是本话题里点名你的一条投递")}
    else:
        reply_to = str(inbound.get("delivery_id") or "") if inbound else ""

    prefix = t(f"[{store.member_label(sender)} → you] ", f"[{store.member_label(sender)} → 你] ")
    text = prefix + body
    turn_id = str(_RUNNING_TURNS.get(session_id) or "")
    key_base = f"member:{session_id}:{turn_id}:{_hash(body)}:{','.join(targets)}"
    results: list[dict] = []
    for iid in targets:
        res = await deliver_tracked(
            team_id, topic_id, iid, text, action_key=f"{key_base}:{iid}", sender=sid_iid,
            hop=hop, root_id=root_id, reply_to=reply_to, chain=chain,
        )
        res["target_instance"] = iid
        results.append(res)
    team_now = store.get_team(team_id) or team
    tp = store.get_topic(team_now, topic_id) or {}
    budget = dict(tp.get("budget") or {})
    ok_all = all(r.get("receipt") == "delivered" for r in results)
    return {
        "ok": ok_all,
        "topic_id": topic_id,
        "hop": hop,
        "results": results,
        "budget": {"used": int(budget.get("used") or 0),
                   "max_responses": int(budget.get("max_responses") or store.DEFAULT_MAX_RESPONSES),
                   "max_hop": int(budget.get("max_hop") or store.DEFAULT_MAX_HOP)},
        "topic_state": str(tp.get("state") or "active"),
        "paused_reason": str(tp.get("paused_reason") or ""),
    }
