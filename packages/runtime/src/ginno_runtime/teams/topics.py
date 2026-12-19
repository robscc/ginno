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
   同键不同载荷拒绝（409 语义），**不另扣预算**。重放**不区分上次结果**——failed
   也只回原回执（断线重放不代表用户意图，不得自动再执行）；要再试走
   :func:`retry_delivery`（``retry:`` 新动作键 + ``retry_of`` 关联旧记录）。
2. **blocked 零投递 / stalled 零自动重发**：沿用 deliver 的三态回执，这里只记账。
3. **停止边界**：stop 递增 ``generation``、撤销待派发、请求取消在途；迟到的
   成员结果只落记录（delivery→stopped + 成员记录），不进公共流、不激活下一人。
   resume 开新一代并重置预算，**不重放**旧动作。
4. **预算**：成员响应次数 / 转交深度任一触顶 → 话题 paused，等人续开。
"""

from __future__ import annotations

import hashlib
import re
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
            "member_sessions": {},
            # 目录与挂载默认**空**：成员会话不继承团队共享目录 / 其它话题的挂载，
            # 只认本话题里明确写给该成员的挂载（P08-03 不跨话题授权）。
            "workspace": _new_topic_workspace(data, tid),
            "mounts": [],
            "created": time.time(), "updated": time.time(),
        }
        data.setdefault("topics", []).append(tp)
        return tp

    data, out = store.mutate_team(team_id, _fn)
    if isinstance(out, store.Reject):
        _log.warning("team_topic_rejected team=%s reason=%s", team_id, out.reason)
        return None
    if out.get("workspace"):
        try:
            from pathlib import Path

            Path(out["workspace"]).mkdir(parents=True, exist_ok=True)
        except OSError:
            _log.warning("team_topic_workspace_mkdir_failed team=%s topic=%s", team_id, tid)
    return out


def _new_topic_workspace(team: dict, topic_id: str) -> str:
    """新话题的独立工作目录：``<团队共享目录>/topics/<topic_id>``（团队没有共享
    目录则留空，由会话侧回落到各成员自己的目录）。"""
    base = str(((team or {}).get("shared_workspace") or {}).get("workspace") or "").rstrip("/")
    return f"{base}/topics/{topic_id}" if base else ""


def topic_workspace(team: dict, tp: dict | None) -> str:
    """话题成员会话的工作目录。默认话题（旧群）沿用团队共享目录；其它话题用
    自己的独立目录（升级前建的话题没有 ``workspace`` 字段 → 现算并按需创建）。"""
    if tp is None or tp.get("topic_id") == store.DEFAULT_TOPIC_ID:
        # 默认话题（含旧群的隐式默认话题）= 团队共享目录。
        return str(((team or {}).get("shared_workspace") or {}).get("workspace") or "")
    ws = str(tp.get("workspace") or _new_topic_workspace(team, str(tp.get("topic_id") or "")))
    if ws:
        try:
            from pathlib import Path

            Path(ws).mkdir(parents=True, exist_ok=True)
        except OSError:
            return ""
    return ws


def member_context_folders(team: dict, tp: dict | None, instance_id: str) -> tuple[list[str], str | None]:
    """ ``(context_folder_ids, primary_folder)``：成员在该话题的会话能挂哪些目录。

    * 默认话题（旧群）：团队级 ``shared_workspace`` 原样继承（升级前行为）；
    * 其它话题：只认 ``tp.mounts[]`` 里**明确写给这个实例**的条目——没写就没有，
       写给别的成员的也不可见（不跨成员、不跨话题）。
    """
    sw = (team or {}).get("shared_workspace") or {}
    if tp is None or tp.get("topic_id") == store.DEFAULT_TOPIC_ID:
        return list(sw.get("context_folders") or []), sw.get("primary_folder") or None
    allowed = set(sw.get("context_folders") or [])
    out: list[str] = []
    for m in tp.get("mounts") or []:
        fid = str(m.get("folder") or "")
        if fid and fid in allowed and instance_id in (m.get("instance_ids") or []) and fid not in out:
            out.append(fid)
    return out, None


def sync_topic_member_context(team: dict, tp: dict | None) -> list[str]:
    """``sync_topic_member_context_report`` 的列表投影：实际改动的 sid。"""
    return sync_topic_member_context_report(team, tp)[0]


def sync_topic_member_context_report(team: dict, tp: dict | None) -> tuple[list[str], dict[str, str]]:
    """话题挂载变化后，把该话题**已有**成员会话（活跃 + 历史 sid）的挂载集与
    primary 收紧到最新有效范围：内存（活跃 graph 的 context_dirs）与持久化
    （会话 meta）一起更新。撤销后旧缓存、重启恢复、按旧 sid 重试都拿不回被
    撤销的目录。只动本话题登记过的会话，不跨成员、不跨话题。

    返回 ``(实际改动的 sid 列表, {sid: 失败原因})``——失败必须带给调用方。"""
    from ..api.sessions.relations import apply_session_context  # lazy: cycle

    changed: list[str] = []
    failed: dict[str, str] = {}
    for instance_id, cur in list(((tp or {}).get("member_sessions") or {}).items()):
        folders, primary = member_context_folders(team, tp, instance_id)
        sids = list(cur.get("sids") or [])
        if cur.get("active_sid") and cur["active_sid"] not in sids:
            sids.append(str(cur["active_sid"]))
        for sid in sids:
            r = apply_session_context(sid, folders, primary)
            if r.get("ok"):
                changed.append(str(sid))
            else:
                # 会话本身未知/拒绝，或它的子代理没同步到：记下来交给调用方回报，
                # 不能只报「已同步 N 个」掩盖失败（撤销未落地就是越权窗口）。
                failed[str(sid)] = str(r.get("error") or "unknown")
    if failed:
        _log.warning("team_topic_member_sync_failed topic=%s failed=%s",
                     (tp or {}).get("topic_id"), failed)
    return changed, failed


def set_topic_mounts(team_id: str, topic_id: str, mounts: list[dict]) -> dict:
    """给话题挂载目录：每条 ``{folder, instance_ids}``，目录必须是团队已授权的
    上下文目录，成员必须是本团队在编实例且至少一个（不许「写给所有人」）。"""
    from pathlib import Path

    team = store.get_team(team_id) or {}
    allowed = set(((team.get("shared_workspace") or {}).get("context_folders") or []))
    members = {str(m.get("instance_id")) for m in team.get("members") or []}
    clean: list[dict] = []
    for m in mounts or []:
        fid = str((m or {}).get("folder") or "").strip()
        iids = [str(x).strip() for x in ((m or {}).get("instance_ids") or []) if str(x).strip()]
        if not fid or fid not in allowed:
            return {"ok": False, "reason": "unknown_folder",
                    "error": t(f"Folder {fid!r} is not authorized for this team",
                               f"目录 {fid!r} 未授权给本团队")}
        bad = [x for x in iids if x not in members]
        if bad:
            return {"ok": False, "reason": "unknown_member",
                    "error": t(f"No member instance {bad[0]}", f"没有成员实例 {bad[0]}")}
        if not iids:
            return {"ok": False, "reason": "no_member",
                    "error": t("A mount must name at least one member instance",
                               "挂载必须明确写给至少一个成员实例")}
        clean.append({"folder": fid, "instance_ids": sorted(set(iids))})
    if topic_id == store.DEFAULT_TOPIC_ID:
        return {"ok": False, "reason": "default_topic",
                "error": t("The default topic inherits the team workspace; mount per-topic instead",
                           "默认话题沿用团队共享目录，请新建话题后按话题挂载")}
    tp = store.get_topic(team, topic_id)
    if tp is None:
        return {"ok": False, "reason": "unknown_topic", "error": t("Unknown topic", "话题不存在")}

    def _fn(data: dict) -> dict:
        for x in data.get("topics") or []:
            if x.get("topic_id") == topic_id:
                x["mounts"] = clean
                x["updated"] = time.time()
                return x
        raise store.Reject("unknown_topic", t("Unknown topic", "话题不存在"))

    data, out = store.mutate_team(team_id, _fn)
    if isinstance(out, store.Reject):
        return {"ok": False, "reason": out.reason, "error": out.message}
    ws = topic_workspace(data, out)
    if ws:
        try:
            Path(ws).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    # 已有成员会话同步跟随（授予与撤销都立即生效，不等新会话）。
    synced, failed = sync_topic_member_context_report(data, out)
    if synced:
        _log.info("team_topic_mounts_synced team=%s topic=%s sessions=%s",
                  team_id, topic_id, ",".join(synced))
    if failed:
        # 挂载已写入、其余会话已同步，但有会话没收紧：显式失败，调用方可重试
        # （同一 PATCH 幂等重同步）。
        return {"ok": False, "reason": "session_sync_failed", "topic": out,
                "synced_sessions": synced, "failed_sessions": failed,
                "error": t("Some member sessions could not be updated to the new mounts",
                           "部分成员会话未能同步到最新目录授权")}
    return {"ok": True, "topic": out, "synced_sessions": synced}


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
    retry_of: str = "",
) -> dict:
    """锁内：幂等检查 → 阻塞/停止检查 → 预算预占 → 落 pending 投递。

    返回 ``{ok, replay?, delivery?, reason?, error?}``。``replay`` 表示同键
    同载荷的重放：调用方应返回原回执，不再投递、不再扣预算。
    ``retry_of`` 只由 :func:`retry_delivery` 传入（显式重试：动作键以 ``retry:``
    开头，不经上面的重放短路）。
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
        if not action_key.startswith("retry:"):
            # 断线重放 / 客户端重试（同一动作键）：**无论上次结果如何**都只回原回执。
            # failed 也不自动再执行——「确定没发」是当时的判断，重放方并不代表用户
            # 的明确意图；要再试必须走 retry_delivery（新动作键 + retry_of 关联旧记录）。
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
                if prior_d:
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
            # 正文截短留档：显式重试（retry_delivery）据此重新投递原消息。
            "body": (body or "")[:4000],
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
        if retry_of:
            delivery["retry_of"] = retry_of
            old_d = next((d for d in ledger if d.get("delivery_id") == retry_of), None)
            if old_d is not None:
                # 新旧互相关联：旧记录可查「已被哪次重试接手」。
                old_d["retried_by"] = delivery["delivery_id"]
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
    failed = state not in ("delivered", "stalled")
    return {
        "ok": state == "delivered", "receipt": "failed" if failed else state,
        # failed 的重放带回**原拒绝原因**（agent_blocked 等），并标 retryable：
        # 重放本身零投递，再试必须由用户显式发起（retry_delivery）。
        "reason": (str(d.get("reason") or "failed") if failed else "replayed"),
        "retryable": failed, "replay": True, "instance_id": instance_id,
        "session_id": d.get("target_sid"), "delivery_id": d.get("delivery_id"),
        "evidence_id": d.get("evidence_id", ""),
    }


def _reconcile_member_session(team: dict, tp: dict, instance_id: str, sid: str) -> bool:
    """单条成员会话的挂载对账；与最新有效范围一致则不动。"""
    from ..api.sessions.relations import apply_session_context  # lazy: cycle
    from ..session_meta import _find_meta

    folders, primary = member_context_folders(team, tp, instance_id)
    live = _live_sessions().get(sid)
    found = None if live else _find_meta(sid)
    meta = live if live is not None else (found[0] if found else None)
    if meta is None:
        return False
    if list(meta.get("context_folders") or []) == folders and \
            (meta.get("primary_folder") or None) == primary:
        return False
    r = apply_session_context(sid, folders, primary)
    if not r.get("ok"):
        _log.warning("team_member_session_sync_failed sid=%s error=%s failed=%s",
                     sid, r.get("error"), r.get("failed"))
    return bool(r.get("ok"))


def _live_sessions() -> dict:
    from .. import server_shared

    return server_shared._SESSIONS


async def ensure_topic_member_session(team: dict, topic_id: str, instance_id: str) -> str:
    """保证成员在该话题有一条专属会话（新话题从空上下文开始）；返回 sid。"""
    tp = store.get_topic(team, topic_id)
    if tp is None:
        return ""
    ms = (tp.get("member_sessions") or {}).get(instance_id) or {}
    sid = str(ms.get("active_sid") or "")
    if sid:
        # 重用已有会话前对账：持久化/meta 与最新有效范围不一致（旧缓存、升级前
        # 数据、被绕过 PATCH 的写入）就收紧，保证派发与文件工具按最新范围。
        _reconcile_member_session(team, tp, instance_id, sid)
        return sid
    member = store.get_member(str(team["id"]), instance_id) or {}
    from ..api.sessions import CreateSessionRequest, create_session  # lazy: cycle

    folders, primary = member_context_folders(team, tp, instance_id)
    resp = await create_session(CreateSessionRequest(
        project_slug=str(team.get("project_slug") or "default"),
        workspace=topic_workspace(team, tp),
        agent_id=str(member.get("agent_id") or ""),
        title=f"{member.get('display_name') or member.get('agent_id')} · {tp.get('title') or topic_id}",
        type="team-member",
        # 话题目录独立、挂载默认空：只有本话题里明确写给该成员的挂载才带进来。
        context_folders=folders,
        primary_folder=primary,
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
    retry_of: str = "",
) -> dict:
    """带去重 / 预算 / 回执台账的投递。返回 :func:`deliver` 的回执 + delivery_id。"""
    from .deliver import deliver

    team = store.get_team(team_id)
    if team is None:
        return {"ok": False, "receipt": "failed", "reason": "unknown_team"}
    r = reserve(team_id, topic_id, target_instance, body=text, action_key=action_key,
                sender=sender, hop=hop, root_id=root_id, reply_to=reply_to, chain=chain,
                retry_of=retry_of)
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


def _retry_action_key(team: dict, delivery_id: str, request_id: str = "") -> str:
    """显式重试的动作键：``retry:<旧 delivery_id>:<request_id>``。

    ``request_id`` 由客户端每次点击生成（uuid）：同一次点击的重放（断线重连 /
    客户端重试）键相同 → 被幂等台账合并成一次；用户真的再点一次才是新键。
    没给 request_id 时退化为「第几次重试」序号——只保证并发合并，不保证
    跨请求合并。"""
    rid = re.sub(r"[^A-Za-z0-9_-]", "", str(request_id or ""))[:64]
    if not rid:
        rid = str(sum(1 for d in (team or {}).get("deliveries") or []
                      if d.get("retry_of") == delivery_id))
    return f"retry:{delivery_id}:{rid}"


async def retry_delivery(team_id: str, delivery_id: str, client: str = "main",
                         request_id: str = "") -> dict:
    """用户**明确**重试一条 failed 投递：新动作键（``retry:`` 前缀，不吃重放短路）、
    新投递记录 ``retry_of=旧 id``，旧记录标 ``retried_by``。非 failed 一律拒绝——
    stalled 要先到成员工作台核实，delivered / stopped 没有重试语义；已被一次
    **成功**重试接手的旧记录也不重复重试（``already_retried``）。

    重试是用户的动作：``sender="user"``、hop 0（不沿用成员间的转交链）。
    """
    team = store.get_team(team_id)
    if team is None:
        return {"ok": False, "receipt": "failed", "reason": "unknown_team"}
    old = next((d for d in team.get("deliveries") or [] if d.get("delivery_id") == delivery_id), None)
    if old is None:
        return {"ok": False, "receipt": "failed", "reason": "unknown_delivery",
                "error": t("No such delivery", "没有这条投递")}
    if old.get("state") != "failed":
        return {"ok": False, "receipt": "failed", "reason": "not_retryable",
                "error": t("Only deliveries that certainly did not send can be retried",
                           "只有确定没发出的投递可以重试")}
    # 同一次点击的重放（request_id 相同 → 动作键相同）：先查幂等台账回原回执，
    # 不走到下面的 already_retried 拒绝（那是对「新一次点击」说的）。
    key = _retry_action_key(team, delivery_id, request_id)
    if key in (team.get("idempotency") or {}):
        prior_d = [d for d in team.get("deliveries") or [] if d.get("action_key") == key]
        if prior_d:
            return {**_replay_result(team, prior_d, str(old.get("target_instance") or "")),
                    "retry_of": delivery_id}
    taken = next((d for d in team.get("deliveries") or []
                  if d.get("delivery_id") == old.get("retried_by")), None)
    if taken is not None and taken.get("state") != "failed":
        return {"ok": False, "receipt": "failed", "reason": "already_retried",
                "delivery_id": taken.get("delivery_id"), "retry_of": delivery_id,
                "error": t("This delivery was already retried", "这条投递已重试过")}
    body = str(old.get("body") or "")
    if not body:
        return {"ok": False, "receipt": "failed", "reason": "no_body",
                "error": t("The original message was not stored; send it again instead",
                           "原消息正文未留档，请重新发送")}
    result = await deliver_tracked(
        team_id, str(old.get("topic_id") or store.DEFAULT_TOPIC_ID),
        str(old.get("target_instance") or ""), body,
        action_key=key, client=client,
        retry_of=delivery_id,
    )
    result["retry_of"] = delivery_id
    return result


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
