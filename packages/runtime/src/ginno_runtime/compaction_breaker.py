"""压缩熔断器与 mid-turn 节流状态（从 compaction.py 拆出，纯搬移）。

compaction 继续 re-export 全部符号（note_compaction / _BREAKER_MAX_SESSIONS
留在 compaction：守卫测试 monkeypatch 的是那个模块的属性）。
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from .server_shared import _log as log

# 审计 B（2026-11-21，P0）：mid-turn 压缩节流状态。ContextVar 版已实测
# 失效——langgraph 每个 superstep 在独立 task context 里执行节点，节点内
# set() 的计数/软限抬升不回传（三步工具循环后计数仍是 1），节流形同虚设。
# 改为模块级 dict（key = configurable.thread_id or session_id，与事件路由
# 同 key），由真正发起 turn 的入口（api/stream/turn.py 的 _run_stream /
# _run_resume、ws/control.py 的 checkpoint retry）best-effort 调
# reset_mid_compact_state 归零，防上一 turn 的计数跨 turn 泄漏。
# --------------------------------------------------------------------------- #
# Thrash breaker: stop re-running a compaction that keeps failing or that
# cannot bring the context back under the threshold.
# --------------------------------------------------------------------------- #
# 每个会话连续记录压缩结果：ok 清零；failed（摘要调用抛错）/ empty（摘要为空）/
# ineffective（压完仍在阈值上）累加。连续失败达到 compact_breaker_failures
# 次即「跳闸」：compact_breaker_cooldown_s 内不再自动压缩（turn 外 E3 与
# turn 中压缩都跳过），省掉每轮注定白跑的摘要调用。手动 /compact 不受限制，
# 成功即复位。冷却期满后放行一次尝试，再失败立即重新跳闸。
BREAKER_KIND = "compaction_paused"
_BREAKER: dict[str, dict[str, Any]] = {}


def _breaker_limits(settings: dict) -> tuple[int, float]:
    try:
        failures = max(1, int(settings.get("compact_breaker_failures", 3)))
    except (TypeError, ValueError):
        failures = 3
    try:
        cooldown = max(0.0, float(settings.get("compact_breaker_cooldown_s", 900)))
    except (TypeError, ValueError):
        cooldown = 900.0
    return failures, cooldown



def breaker_open(session_id: str, settings: dict | None = None) -> bool:
    """True while automatic compaction is paused for this session."""
    from .world_state import context_settings

    state = _BREAKER.get(str(session_id or ""))
    if state is None or state.get("opened_at") is None:
        return False
    limit, cooldown = _breaker_limits(settings or context_settings())
    # cooldown 0 = never resume by itself: only a successful manual compaction closes it.
    if cooldown > 0 and time.time() - state["opened_at"] >= cooldown:
        state["opened_at"] = None  # half-open: one attempt; its failure reopens at once
        state["failures"] = limit - 1
        log.info("compaction_breaker_half_open session=%s", session_id)
        return False
    return True


def breaker_state(session_id: str) -> dict | None:
    """Settings/suggestion view of an open breaker (None when closed)."""
    state = _BREAKER.get(str(session_id or ""))
    if state is None or state.get("opened_at") is None:
        return None
    return {"failures": state["failures"], "reason": state["reason"], "since": state["since"]}


def reset_breaker(session_id: str) -> None:
    _BREAKER.pop(str(session_id or ""), None)


def _announce_breaker(project_slug: str, session_id: str, state: dict) -> None:
    """Show the pause in the context panel; best-effort."""
    try:
        from . import context_activity

        context_activity.record(
            str(project_slug or "default"),
            session_id,
            [
                {
                    "id": f"compaction-paused:{uuid.uuid4().hex[:8]}",
                    "kind": BREAKER_KIND,
                    "count": state["failures"],
                    "reason": state["reason"],
                }
            ],
        )
    except Exception:  # noqa: BLE001
        log.debug("compaction_breaker_activity_failed session=%s", session_id, exc_info=True)


_MID_STATE: dict[str, tuple[int, float]] = {}
_MID_FAILURES: dict[str, int] = {}
_MID_LAST_FAILURE_PROJECTED: dict[str, int] = {}


def reset_mid_compact_state(session_id: str) -> None:
    """新 turn 开始时归零 mid-turn 压缩节流（计数 →0 / 软限抬升 →1.0）。

    删除条目即等价置 (0, 1.0)（读侧 get 带同款默认），且陈旧会话不驻留
    dict。空 id 是 no-op。
    """
    sid = str(session_id or "")
    if sid:
        _MID_STATE.pop(sid, None)
        _MID_FAILURES.pop(sid, None)
        _MID_LAST_FAILURE_PROJECTED.pop(sid, None)


def mid_turn_compacted(session_id: str) -> bool:
    """A compacted entry may be absent by design. Reset on every fresh turn."""
    return _MID_STATE.get(session_id, (0, 1.0))[0] > 0
