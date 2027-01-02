"""Lastwords auto-resume turn (headless continuation).

Split out of ``lastwords.py`` (structural refactor, no behavior change).
``lastwords._run_lastwords_turn`` is a thin wrapper around this function: the
name stays in ``lastwords.py`` because tests monkeypatch it there.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

from .checkpointer import CODE_MODE_TURN_KEY
from .lastwords_restore import _publish_receipt, is_subagent_session, recovery_link, render_continuation

_log = logging.getLogger("ginno.turn.lastwords")


async def run_lastwords_turn(session: dict, snap: dict) -> str:
    """auto：headless 续跑 turn（镜像 sessions._run_goal_turn / inject wake）。"""
    from . import server_shared as shared
    from .api.stream import _run_stream
    from .subagent_scheduler import on_turn_settled, revive_subagent_for_recovery

    shared.clear_inherited_llm_context()
    sid = session["session_id"]
    turn_id = snap.get("resume_turn_id") or f"lw-{uuid.uuid4().hex}"
    agent_id = session.get("agent_id")
    if not agent_id:
        from .api.sessions import _first_agent_id

        agent_id = _first_agent_id()
    if not agent_id:
        _log.info("lastwords_auto_dropped_no_agent session=%s", sid)
        return "failed"
    from .api.stream.remote_turn import remote_peer_of

    remote = bool(remote_peer_of(session))
    subagent = not remote and is_subagent_session(session)
    if subagent and snap.get("task_outcome") in ("completed", "failed"):
        # A crash during summary generation needs settlement only, never a second model turn.
        await on_turn_settled(sid, turn_failed=snap["task_outcome"] == "failed")
        return snap["task_outcome"]
    if remote:
        # 远程会话恢复 = **重发最后用户请求原文到远端**（run_remote_turn
        # 经 referenceTaskIds 让对端 resume 停在 input-required 的任务）。
        # 绝不用 lastwords 模板文本：远端没有经历「重启」，模板里的
        # 「从中断处继续」指示对它没有上下文意义，反而误导。
        text = str(snap.get("user_request_head") or "").strip() or render_continuation(snap)
    else:
        text = render_continuation(snap)
    link = recovery_link(snap, turn_id)
    config = {
        "configurable": {
            "thread_id": sid,
            "project_slug": session["project_slug"],
            "agent_id": agent_id,
            "turn_id": turn_id,
            "user_text": text,
            # 用量归因（设计 §4）：遗言续跑在用量面板可辨识。
            "usage_source": "lastwords",
            "_lastwords_recovery": link,
            # echo_user（engine.py turn.start tap 同款）：调度器 wake turn 靠
            # 这个标记让注入信封实时落输入气泡（runner.py 先例）。遗言 auto
            # 续跑此前没设——开着会话页时用户只看到 assistant 流，「续跑」
            # 指令文本和遗言带全靠 history 补，体感「遗言没渲染」
            # （2026-11-19 0897eeeb 实录）。设上后 turn.start 帧带 text，
            # live 立即出用户气泡；task_event 遗言带仍由 turn 结束后的
            # history reconcile 折入（与 subagent wake 同口径）。
            "echo_user": True,
        }
    }
    if type(snap.get(CODE_MODE_TURN_KEY)) is bool:
        config["configurable"][CODE_MODE_TURN_KEY] = snap[CODE_MODE_TURN_KEY]
    task = asyncio.current_task()
    stop = shared._TURN_STOP.setdefault(sid, asyncio.Event())
    shared._TURN_TASKS[sid] = task
    shared._RUNNING_TURNS[sid] = turn_id
    shared._RUNNING_TURNS_AT[sid] = time.time()
    # 2026-11-21 用户决策：遗言 auto 续跑不再标记无人值守。热切换/重启恢复
    # 的 turn 大多发生在用户眼前的会话页——ask_user 正常弹卡片等人（parked
    # turn 可恢复），比「自选默认 + 假设声明」更符合「我在看着它重启」的
    # 直觉。真正无人守的通道（schedule 注入 / A2A 入站 / 无头 CLI）不变。
    outcome = None
    try:
        if subagent:
            await revive_subagent_for_recovery(sid)
        if snap.get("status") == "running":
            await _publish_receipt(snap)
        if stop.is_set():
            outcome = "stopped"
            return outcome
        outcome = await _run_stream(
            None,
            session["graph"],
            config,
            text,
            session,
            agent_id,
            user_extra_kwargs={
                "ginno_task_event": {
                    "task": f"lastwords-{sid[:8]}",
                    "kind": "lastwords",
                    "title": str(snap.get("user_request_head") or "")[:60],
                },
                "ginno_lastwords": {
                    "session_id": sid,
                    "reason": snap.get("reason"),
                    "recovery_id": snap.get("recovery_id"),
                    "recovery": link,
                    "request_head": snap.get("user_request_head", ""),
                },
            },
            origin="lastwords",
        )
        return outcome
    except asyncio.CancelledError:
        if stop.is_set():
            outcome = "stopped"
            return outcome
        raise
    except Exception:
        outcome = "failed"
        raise
    finally:
        if shared._TURN_TASKS.get(sid) is task:
            shared._TURN_TASKS.pop(sid, None)
        if shared._TURN_STOP.get(sid) is stop:
            shared._TURN_STOP.pop(sid, None)
        if shared._RUNNING_TURNS.get(sid) == turn_id and sid not in shared._PENDING_RESUME:
            shared._RUNNING_TURNS.pop(sid, None)
            shared._RUNNING_TURNS_AT.pop(sid, None)
        # A parked turn settles when the user answers. Shutdown cancellation
        # keeps its interruption eligible for the next boot.
        if subagent and outcome in ("completed", "failed", "stopped"):
            if outcome == "stopped":
                stop.set()
            try:
                await on_turn_settled(sid, stop, turn_id, turn_failed=outcome == "failed")
            except Exception:  # noqa: BLE001 — keep the recovery receipt
                _log.exception("lastwords_subagent_settle_failed session=%s", sid)
