"""成员语义态聚合 + 状态上卷（agent-team-design.md §3.3 / §5.3）。

**唯一权威来源**（§5.9 的纪律）：HTTP API、成员面板、总览页、以及将来的
``list_members(wait=True)`` 工具全部读这里，任何一层都不得自己复制一份状态
判断逻辑——herdr 之所以能让「agent 等到另一个 agent 真的 blocked」，正因为
``agent wait`` 和 UI 读的是同一个服务端状态。

判态**零新事件、纯聚合现有信号**：

| 态 | 判据 |
|---|---|
| ``blocked`` | 该 session 停在 permission / ask_user interrupt（``_PENDING_RESUME``） |
| ``working`` | 该 session 有活 turn（``_RUNNING_TURNS`` 或 ``_TURN_TASKS`` 未完成） |
| ``waiting`` | 自己 turn 已结束但还有运行中的子代（subagent 完成门，§5.6） |
| ``done``    | turn 结束且**该客户端尚未 seen**（§3.3 收件箱语义） |
| ``idle``    | 无 turn、无 pending、无子代、已 seen |
| ``unknown`` | 状态不可判定：进程重启后 turn 未愈合（``stop_reason`` 缺失/running） |
| ``error``   | 重试耗尽（``stop_reason == "error"``）；或回帖投递失败（``last_reply_error``，quick-fix D10） |

``status_detail`` 是**纯展示**文本（§3.4），绝不参与任何判断——它会随每个
工具调用变化，若进逻辑状态机会抖动。
"""

from __future__ import annotations

import time

from ..lang import t
from ..server_shared import (
    _PENDING_KIND,
    _PENDING_RESUME,
    _RUNNING_TURNS,
    _SESSIONS,
    _TURN_TASKS,
)
from ..session_meta import _session_meta_children
from . import memory, store

# 上卷优先级（§5.3.1）：blocked 最高——「谁卡住了」必须压过一切；unknown
# 次之（不可判定也需要人看一眼）；working 再次；done（未读）随后。
_PRIORITY = ("blocked", "unknown", "error", "working", "waiting", "done", "idle")

# 子代仍在跑的态（waiting 的判据）。与 subagent 调度器的 LIVE_STATUSES 同义，
# 但这里独立声明：team 不 import subagent_scheduler 的私有常量，避免耦合。
_LIVE_CHILD = ("running", "waiting")


def _has_live_child(slug: str, session_id: str) -> bool:
    """该 session 是否还有运行中的子代（subagent / delegation）。"""
    try:
        for m in _session_meta_children(slug, session_id):
            sa = m.get("subagent") or {}
            if str(sa.get("status") or "") in _LIVE_CHILD:
                return True
            # delegation 用 stop_reason 记态（delegation_sessions.py）。
            if m.get("type") == "delegation" and m.get("stop_reason") == "running":
                return True
    except Exception:  # noqa: BLE001 — 判态失败不该炸整个面板
        return False
    return False


def _is_live_turn(session_id: str) -> bool:
    """有活 turn：在跑，或 turn 任务还没结束（parked 的也算活着，但它会先被
    blocked 判据截走）。"""
    if session_id in _RUNNING_TURNS:
        return True
    task = _TURN_TASKS.get(session_id)
    return task is not None and not task.done()


def member_status(
    slug: str, session_id: str, member: dict, client: str | None = "main"
) -> tuple[str, str]:
    """算一个成员实例的 ``(语义态, 展示文本)``。

    ``client`` 是 seen 的键（§3.3：主窗口与 pin 浮窗各自记，徽标可以不同）。
    ``client=None`` = **规范客户端（主窗口）**，供落盘用（backlog P1-7：
    按调用方客户端落盘会让 pin 端 seen 抹掉 main 端未读，Dock 徽标失真）。
    """
    if not session_id:
        return "unknown", "无 session"

    # 1) blocked 优先：停在 interrupt 等人回答。这是最有价值的一态——
    #    Ginno 用结构化事件判，不是 herdr 那样读屏幕猜，所以零误判（§3.3）。
    if session_id in _PENDING_RESUME:
        kind = str(_PENDING_KIND.get(session_id) or "permission")
        detail = {
            "permission": t("Waiting for permission confirmation", "等待权限确认"),
            "ask_user": t("Waiting for your answer", "等你回答问题"),
            "version_propose": t("Waiting for version confirmation", "等待版本确认"),
        }.get(kind, t(f"Waiting for confirmation ({kind})", f"等待确认（{kind}）"))
        return "blocked", detail

    # 2) working：有活 turn。展示文本取最后一条工具调用的可读标签（§5.3）。
    if _is_live_turn(session_id):
        return "working", _working_detail(session_id)

    # 3) error / unknown：读**真实存在**的终态数据源（backlog P0-4）。
    #    此前读 _SESSIONS[sid]["stop_reason"]，但全 runtime 只有 delegation
    #    写该字段，chat/team-member 会话从无写入方 → 两个分支是死代码，
    #    重启后正在干活的成员显示 idle/done，设计 §3.3 头号纪律失效。
    #    现改用：① engine 真实写入 meta 的 last_error；② roster 持久化的
    #    status=working 但进程里已无活 turn（= 被重启打断且未愈合）。
    from ..session_meta import _find_meta

    _found = _find_meta(session_id)
    meta = _found[0] if _found else {}
    if meta.get("last_error"):
        return "error", t("Retries exhausted", "重试耗尽")
    # Quick-fix D10：turn 成功但回帖投递失败（post_reply 返回 False：主会话
    # 缺失 / checkpoint 写失败等）。on_turn_settled 写入 sticky 的
    # last_reply_error，这里判 error（红点 + detail 直读该文本），下一次
    # 成功回帖或新投递开始时清除。必须排在「working→unknown」检查之前：
    # 回帖失败的成员 stored status 仍是 working，先判 unknown 会把它吞掉。
    if str(member.get("last_reply_error") or ""):
        return "error", str(member["last_reply_error"])
    # 进程重启后 turn 未愈合：编制还写着 working，但没有任何活 turn。
    # → 状态不可判定。绝不 fallback 到 idle（§3.3，herdr 同款纪律：
    #   unknown = present but unclassifiable, not proof of completion）。
    if str(member.get("status") or "") == "working":
        return "unknown", t(
            "Turn unhealed after restart — status unknown",
            "重启时 turn 未愈合 — 状态不可判定",
        )

    # 4) waiting：自己没 turn 了，但还有子代在跑（完成门，§5.6）。
    if _has_live_child(slug, session_id):
        return "waiting", "子任务仍在运行"

    # 5) done vs idle：**有一次完成的产出**且本客户端还没看过 → done（收件箱
    #    语义，§3.3）。判据是 last_completed 而不是 last_active：刚加入、从没
    #    跑过 turn 的成员必须读作 idle，否则每个新成员一上来就顶着「完成待
    #    查看」的未读徽标，needs_action 恒真，上卷信号就废了。
    completed = float(member.get("last_completed") or 0)
    seen_map = member.get("seen") or {}
    # 落盘视角（backlog P1-7）：client=None 表示**规范客户端 = 主窗口**。
    # Dock 徽标属于桌面主窗口，必须按 main 的 seen 判定；此前按调用方传入的
    # client 落盘，pin 端一查看就把 main 端的未读抹掉 → 未读信号丢失。
    # 注意不能用「任一客户端未读」：seen map 里缺席的客户端无法枚举，
    # 且那会让徽标永远亮着。按客户端区分的行由 member_row 读取时计算。
    seen_at = float(seen_map.get(client or "main") or 0)
    if completed and seen_at < completed:
        return "done", _done_detail(member)

    return "idle", _idle_detail(member)


def _working_detail(session_id: str) -> str:
    """正在干什么：取 session 里最后记录的工具名（若有）。

    不额外调 LLM、不读 checkpoint——只取内存里现成的字段。拿不到就返回通用
    文案，前端可以再用 ``toolLabels`` 映射美化（§5.3）。
    """
    entry = _SESSIONS.get(session_id) or {}
    tool = str(entry.get("last_tool") or "").strip()
    return t(f"Calling {tool}", f"正在调用 {tool}") if tool else t("Running", "正在运行")


def _done_detail(member: dict) -> str:
    detail = str(member.get("status_detail") or "").strip()
    return detail or t("Done, ready to review", "已完成，待查看")


def _idle_detail(member: dict) -> str:
    """Idle text — deliberately ignores the stored ``status_detail``.

    The stored value belongs to the PREVIOUS state ("正在运行", "正在处理投递"…)
    and is not cleared when the member goes quiet, so reusing it made an idle
    member claim it was still working (probe 2026-10-24: DDD/开发甲). Working
    and done keep their own stored detail; idle always reads 空闲.
    """
    return t("Idle", "空闲")


def mark_seen(team_id: str, instance_id: str, client: str = "main") -> dict | None:
    """用户查看了该成员工作台 → 记 seen（done → idle，§3.3）。

    只有**显式聚焦**才算 seen（herdr：*"explicit pane focus / agent focus mark
    it seen, reads do not"*）——后台拉一次状态不算看过。
    """
    return store.patch_member(team_id, instance_id, {"seen": {client: time.time()}})


def refresh_team(team_id: str, client: str | None = None) -> dict | None:
    """重算全部成员语义态并落盘，返回更新后的团队。

    落盘是为了让「重启后仍能显示 done 未读」成立（§5.8）——纯内存态一重启
    就没了，收件箱语义会丢。

    **落盘一律用主窗口视角**（``client=None`` → main，backlog P1-7）：此前
    按调用方传入的 client 落盘，pin 端一 seen 就把 main 端的未读抹掉，而
    Dock 徽标读的是落盘态 → 未读信号丢失。按客户端区分的行由 ``member_row``
    在**读取时**计算，不落盘。
    """
    team = store.get_team(team_id)
    if team is None:
        return None
    slug = str(team.get("project_slug") or "default")
    changed = False
    for m in team.get("members") or []:
        status, detail = member_status(slug, m.get("session_id") or "", m, None)
        if m.get("status") != status or m.get("status_detail") != detail:
            store.patch_member(team_id, m["instance_id"], {
                "status": status,
                "status_detail": detail,
            })
            changed = True
    return store.get_team(team_id) if changed else team


def rollup(team: dict, client: str = "main") -> dict:
    """状态上卷（§5.3.1）：团队级摘要。

    返回 ``{status, counts, needs_action, working, blocked, done_unread}``。
    ``status`` 取全部成员的最高优先级态；``needs_action`` 是「该不该打扰用户」
    的判据——只有 blocked 与 done 为真（working 止于团队行，不冒泡到 Dock）。
    """
    members = (team or {}).get("members") or []
    counts: dict[str, int] = {}
    for m in members:
        s = str(m.get("status") or "idle")
        counts[s] = counts.get(s, 0) + 1

    top = "idle"
    for s in _PRIORITY:
        if counts.get(s):
            top = s
            break

    blocked = counts.get("blocked", 0)
    done_unread = counts.get("done", 0)
    return {
        "status": top,
        "counts": counts,
        "total": len(members),
        "working": counts.get("working", 0),
        "blocked": blocked,
        "done_unread": done_unread,
        # 只有需要用户行动的态才向上冒泡到全局徽标（§5.3.1 纪律 2）。
        "needs_action": bool(blocked or done_unread),
    }


def member_row(team: dict, member: dict, client: str = "main") -> dict:
    """成员面板 / 总览卡的一行（前端直接渲染，不再二次计算）。"""
    slug = str((team or {}).get("project_slug") or "default")
    status, detail = member_status(
        slug, member.get("session_id") or "", member, client
    )
    # 并发闸排队呈现（2026-11-22 巡检 P1）：排队成员语义态 idle，但
    # _idle_detail 刻意无视 stored detail（probe 2026-10-24 防御），投递
    # 时写入的「排队中」被覆盖成「空闲」→ 用户重复投递。队列是 deliver
    # 私有 _QUEUES（文本锚不可靠），这里出只读位次查询；drain 后自然归零。
    if status == "idle":
        from .deliver import queued_position

        _q = queued_position(
            str((team or {}).get("id") or ""),
            str(member.get("instance_id") or ""),
        )
        if _q:
            detail = t(
                f"Queued (#{_q} — team concurrency is full)",
                f"排队中（第 {_q} 位，团队并发已满）",
            )
    last_active = float(member.get("last_active") or member.get("created") or 0)
    # 总览状态卡（设计稿视图 2）展示用：活跃会话的模型。
    try:
        from ..session_meta import _find_meta as _fm
        _meta, _ = _fm(member.get("session_id") or "") or ({}, None)
        model = (_meta or {}).get("model") or ""
    except Exception:  # noqa: BLE001
        model = ""
    return {
        "instance_id": member.get("instance_id"),
        "model": model,
        "agent_id": member.get("agent_id"),
        "display_name": member.get("display_name") or member.get("agent_id"),
        # v1.3 P08-02：群内标签「昵称 ·短ID」（同身份多实例可区分）+ 职责 + 收紧项。
        "label": store.member_label(member),
        "short_id": store.short_id(str(member.get("instance_id") or "")),
        "duty": str(member.get("duty") or ""),
        "restrict_tools": list(member.get("restrict_tools") or []),
        "deny_tools": list(member.get("deny_tools") or []),
        "session_id": member.get("session_id"),
        # 成员全部会话（P2 多会话）：活跃条在前端由 session_id 区分，
        # status/elapsed 只跟活跃会话走。
        "session_ids": list(member.get("session_ids") or []),
        "role": member.get("role") or "member",
        "machine": member.get("machine") or "local",
        "status": status,
        "status_detail": detail,
        "last_active": last_active,
        "elapsed_s": round(max(0.0, time.time() - last_active), 1),
        "unread": status == "done",
        # 记忆分层（§5.4）：前端「📝 实例记忆」chip 的有无判据。
        "has_notes": bool(memory.member_notes(
            str((team or {}).get("id") or ""), str(member.get("instance_id") or "")
        )),
    }


def team_payload(team: dict, client: str = "main") -> dict:
    """团队的完整前端载荷：编制 + 成员行 + 上卷摘要 + 领队 persona。"""
    members = [member_row(team, m, client) for m in (team or {}).get("members") or []]
    payload = dict(team or {})
    # 团队共享记忆（§5.4）：前端「👥 TEAM.md」chip / 编辑入口的有无判据。
    payload["has_team_md"] = bool(memory.team_md(str((team or {}).get("id") or "")))
    # 领队 persona（主会话的 agent）：成员面板置顶展示「领队 · 主会话」
    # （2026-10-14 用户需求）。读主会话 meta，坏/缺按空串。
    main_sid = str((team or {}).get("main_session_id") or "")
    try:
        from ..session_meta import _find_meta
        meta, _ = _find_meta(main_sid) or ({}, None)
        payload["main_agent_id"] = (meta or {}).get("agent_id") or ""
    except Exception:  # noqa: BLE001 — 展示字段，绝不带崩 payload
        payload["main_agent_id"] = ""
    payload["member_rows"] = members
    payload["rollup"] = rollup({**payload, "members": [
        {"status": r["status"]} for r in members
    ]}, client)
    return payload
