"""聚合徽标端点 — Dock 数字 = 未读会话 + 未读定时任务 run + 团队 needs。

桌面壳（apps/desktop/src/badge.rs）每 5s 轮询本端点并把 ``needs`` 镜像到
macOS Dock。纪律与 /api/teams/badge 相同：零刷新直读已持久化状态——徽标
轮询要的是廉价，不是新鲜（三个分量各自的写入方负责落盘）：

- sessions   session_unread.unread_count()（直读各 project _index.json）
- schedule_runs schedule_store.unseen_summary()（mtime 键控 memo）
- teams      teams/status.rollup（roster 持久化语义态，blocked + done 未读）
- running    活跃侧问数 + live_running_turns()（进程内登记表经三信号活性验证直读：
  leaked 条目就地 heal——纯内存 O(n)，n=并发 turn 数，无磁盘 IO）
- pinned_sessions session_unread.pinned_sessions()（同源 _index.json 直读，
  ≤8 条 id+title，menubar 托盘「置顶会话」快速导航区专用——见 desktop tray.rs）

``needs`` 字段名沿用 /api/teams/badge 的契约，Rust 壳的字符串 scrape 不变。
分层纪律：Dock badge 只管 ``needs``（要人看的），``running``（正在流式的
turn 数，主会话、侧问、子代理和团队成员分别计数，>1 是正常值）只进 macOS
menubar（badge.rs → tray set_title）——working stays inside the app。
"""

from __future__ import annotations

from fastapi import APIRouter

from .. import schedule_store, server_shared, session_unread, token_rate
from ..tasks import get_registry
from ..tasks import store as task_store
from ..teams import status as team_status
from ..teams import store as team_store
from .stream import side_question
from .stream.side_question import active_btw_count

router = APIRouter()


def running_session_ids(*, side_only: set[str] | None = None) -> set[str]:
    """Distinct sessions currently running a turn (去重：主回合/侧问/子代理
    同属一个 sid 只算一个；等待用户应答的 parked 会话不在注册表内，天然不算)。

    与 ``badge.running`` 的区别：``running`` 沿用历史口径 = 活跃 turn 数 +
    侧问数（侧问会重复计同一会话）；menubar 的「会话数」按去重 sid 计。
    与 ``running_work_report`` 同源：``live_running_turns`` 经活性验证读
    （自愈僵死条目，O(n) 纯内存），并补上仍占着发送闸门的 ``_TURN_TASKS``。
    """
    running = set(server_shared.live_running_turns(via="badge"))
    for sid, task in list(server_shared._TURN_TASKS.items()):
        if task is not None and not task.done():
            running.add(sid)
    # 侧问（btw）挂在所属会话上：主回合已在 running 里的自然去重；只有侧问
    # 还活着的会话（主回合刚好收尾）也要算「这个会话在跑」。
    for sid in list(side_question._ACTIVE):
        if side_question.active_btw(sid) is not None:
            if side_only is not None and sid not in running:
                side_only.add(sid)
            running.add(sid)
    # Interrupts can overlap the outgoing task until it releases its gate.
    return running.difference(server_shared._PENDING_RESUME)


def running_tasks() -> list[dict]:
    """The menu bar and panel both include detached commands."""
    try:
        records = get_registry().list()
    except Exception:  # noqa: BLE001
        return []
    return [rec for rec in records if rec.get("status") == task_store.STATUS_RUNNING]


@router.get("/api/badge")
async def badge() -> dict:
    sessions = session_unread.unread_count()
    schedule_runs = schedule_store.unseen_summary().get("total", 0)
    blocked = 0
    done_unread = 0
    for t in team_store.list_teams():
        # 归档团队不计入全局徽标（backlog P2-8，与 /api/teams/badge 同口径）。
        if t.get("archived"):
            continue
        r = team_status.rollup(t)
        blocked += r.get("blocked", 0)
        done_unread += r.get("done_unread", 0)
    teams = blocked + done_unread
    return {
        "ok": True,
        "needs": sessions + schedule_runs + teams,
        "sessions": sessions,
        "schedule_runs": schedule_runs,
        "teams": teams,
        "blocked": blocked,
        "done_unread": done_unread,
        # 侧问与主回合并行时各计一次，侧问不占主回合登记表。
        # 经活性验证读（2026-11-22 僵死 turn 事故）：泄漏条目就地 heal，
        # 僵死 turn 不再永久计入 menubar「运行中」。O(n) 纯内存，无磁盘 IO。
        "running": len(server_shared.live_running_turns(via="badge")) + active_btw_count(),
        # Menubar 多指标（2026-12-26 托盘升级）：运行中会话数（去重 sid）、
        # 后台任务数（bg_run registry running，含 detached）、最近窗口
        # (input+output) token 吞吐 tok/s（空闲 0）。老壳不认识这些字段，
        # 新壳对老 sidecar 用 serde default=0 兼容。
        "running_sessions": len(running_session_ids()),
        "running_tasks": len(running_tasks()),
        "tok_s": round(token_rate.current_tok_s(), 1),
        # 置顶会话（id+title ≤8 条）：托盘菜单快速导航用；老壳不认识该字段，
        # serde 端 default 兼容。见 session_unread.pinned_sessions。
        "pinned_sessions": session_unread.pinned_sessions(8),
    }
