"""遗言模式（lastwords，docs/lastwords-design.md）。

sidecar 在被热切换重启**前**把进行中 turn 的关键上下文写成「遗言」落盘
（``<GINNO_HOME>/lastwords/<session_id>.json``）；重启**后**启动扫描按
mode（notify|auto|off）注入回原 session——agent 被唤醒接着干，用户无感
或收到恢复通知。

写入方（三个，层层兜底）：
- ``POST /api/devswap/lastwords/prepare`` — dev_swap.sh switch 段显式预告
  （首选，sidecar 有充分时间落盘，reason="dev-swap"）；
- lifespan finally（SIGTERM 优雅关闭）— 防漏兜底（reason="signal"），
  只做同步快速 IO（<2s 预算）；
- P2 WAL：turn 启动（engine._stream_graph）与工具边界（graph.tools_node）
  增量覆盖写（reason="running"）——SIGKILL 场景最多丢最后一次增量。

消费方：``recover_lastwords()``（server.py lifespan 启动段后台 task）。
恢复回执按恢复 ID 持久化。已失败的原始快照留作诊断，启动扫描会跳过。

快照不调 LLM（重启窗口宝贵）；注入走 tasks/inject 的 ``[task …]`` 首行
族格式（``[lastwords] …`` 前缀），前端 foldTaskEventBlocks 家族识别折叠。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .checkpointer import CODE_MODE_TURN_KEY
from . import paths

from .lastwords_store import (  # noqa: F401  (re-export: moved constants/paths/snapshot IO)
    DEFAULT_MIN_TOOL_CALLS,
    DEFAULT_MIN_TURN_S,
    DEFAULT_MODE,
    EXPLICIT_REASONS,
    HEAD_CHARS,
    MODES,
    REASON_DEV_SWAP,
    REASON_RUNNING,
    REASON_SIGNAL,
    RUNNING_TTL_S,
    STARTUP_RECOVERY_CONCURRENCY,
    TOOL_WRITE_MIN_INTERVAL_S,
    TTL_S,
    _MARKER_NAME,
    _WRITE_LOCK,
    _bg_tasks_by_status,
    _interrupted_bg_tasks,
    _is_injected,
    _is_task_session,
    _messages_from_turn,
    _path,
    _progress_snapshot,
    _read_object,
    _running_bg_tasks,
    _text_of,
    _write_atomic,
    lastwords_dir,
    mode,
    snapshot_from_messages,
)
from .lastwords_restore import (  # noqa: F401  (re-export: consume/restore/receipts)
    _TERMINAL_RECEIPTS,
    _drop,
    _drop_candidate,
    _elapsed,
    _finish_recovery,
    _legacy_snapshot_superseded,
    _parked,
    _pending_payload,
    _public_receipt,
    _publish_receipt,
    _receipt_for_snapshot,
    _receipt_path,
    _retain_source,
    _retained_path,
    _same_snapshot,
    _save_receipt,
    _source_id,
    _worth_restoring,
    awaiting_recovery_snapshot,
    consume_lastwords,
    drop_lastwords,
    finish_awaiting_recovery,
    is_subagent_session,
    list_receipts,
    min_effort,
    reconcile_bg_tasks,
    recovery_link,
    render_band,
    render_continuation,
)
from .lastwords_turn import run_lastwords_turn as _run_lastwords_turn_impl

_log = logging.getLogger("ginno.turn.lastwords")


# 每 session 的上次 WAL 写时间（节流状态，进程内）。
_LAST_WRITE_AT: dict[str, float] = {}

# 出站远程会话（A2A peer）在途 turn 的真实请求头（2026-11-18 修复）：
# sid → {"turn_id", "user_text", "peer", "agent_tail", "last_tool"}。
# 为什么需要它：远端 turn 进行中，本地 checkpoint **没有**当前请求
# （run_remote_turn 只在 turn 结束时 _persist_exchange 落盘问答对），
# snapshot_from_messages 倒序读到的恒是**上一轮**的消息——实锤：
# dev-swap 遗言抓到过期「hi」（user_request_head='hi'、turn_id 是上一轮
# 的），真正在途的 Linux 任务对遗言完全不可见。write_lastwords 组装后
# 用本表按 turn_id 匹配覆盖，账本与快照才指向同一个 turn。
_REMOTE_HEADS: dict[str, dict] = {}
# auto 模式人工会话的「待确认续跑」注册表（2026-11-10 产品化）：
# sid → snap + pending_at。用户点通知进会话后经 resume_pending 确认。
_PENDING_RESUME: dict[str, dict] = {}

# 每 session 的 turn 工作量信号（进程内计数，WAL 写点维护）：
# {"turn_id": str, "started_at": wall-clock ts, "tool_calls": int}。
# 计数在节流**之外**每次更新——节流只丢写文件频率，绝不丢计数。
_EFFORT: dict[str, dict] = {}

# 进程优雅关闭进行中（server.py lifespan finally 首段置位）：此后的
# note_turn_end 不删遗言——asyncio loop teardown 会 cancel 残余 turn
# 协程触发 engine finally 的删除路径，把刚写好的 signal 遗言抹掉。
# （详见模块尾「SIGTERM 兜底诊断」。）
_SHUTTING_DOWN = False


def mark_shutdown() -> None:
    """server.py lifespan finally 首段调用：进入优雅关闭，保护已写遗言。"""
    global _SHUTTING_DOWN
    _SHUTTING_DOWN = True


def _load_thread_messages(project_slug: str, session_id: str) -> list[Any]:
    """同步读 checkpoint 消息历史（FileCheckpointer.get_tuple，读一个 JSONL）。"""
    try:
        from .checkpointer import FileCheckpointer

        tup = FileCheckpointer(project_slug).get_tuple({"configurable": {"thread_id": session_id}})
        if not tup or not tup.checkpoint:
            return []
        return list((tup.checkpoint.get("channel_values") or {}).get("messages") or [])
    except Exception:  # noqa: BLE001 — 快照 best effort
        return []


def _resolve_slug(session_id: str) -> str | None:
    """活跃 session 的 project_slug：内存 session 表优先，回落磁盘 index。"""
    from . import server_shared as shared

    s = shared._SESSIONS.get(session_id)
    if s and s.get("project_slug"):
        return str(s["project_slug"])
    try:
        from .session_meta import _find_meta

        found = _find_meta(session_id)
        if found and found[1]:
            return found[1]
    except Exception:  # noqa: BLE001
        pass
    return None


def _publish_snapshot(sid: str, snap: dict, effort: dict | None) -> bool:
    """Publish under _WRITE_LOCK after the caller verifies ownership."""
    from .exec_access import MOUNT_KEY
    from .server_shared import _SESSIONS

    # The external delivery receipt owns recovery for these sessions. Automatic
    # lastwords recovery could repeat an effect after an ambiguous shutdown.
    if (_SESSIONS.get(sid) or {}).get(MOUNT_KEY):
        return False
    if effort:
        snap["turn_id"] = effort["turn_id"]
        snap["registered_turn_id"] = effort["registered_turn_id"]
        snap["effort"] = {key: effort[key] for key in ("turn_id", "started_at", "tool_calls")}
        if "request_head" in effort:
            snap["user_request_head"] = effort["request_head"]
        if CODE_MODE_TURN_KEY in effort:
            snap[CODE_MODE_TURN_KEY] = effort[CODE_MODE_TURN_KEY]
    _write_atomic(_path(sid), snap)
    _LAST_WRITE_AT[sid] = time.monotonic()
    return True


def note_local_progress(session_id: str, turn_id: str, event: str, data: dict) -> None:
    """Cache bounded visible output only. Never persist reasoning, arguments or tool results."""
    with _WRITE_LOCK:
        effort = _EFFORT.get(session_id)
        if not effort or effort["turn_id"] != turn_id or "progress" not in effort:
            return
        progress = effort["progress"]
        if event == "token.delta":
            text = data.get("content")
            if isinstance(text, str) and text:
                previous = "" if progress.pop("new_answer", False) else progress["last_agent_message"]
                progress["last_agent_message"] = (previous + text[-HEAD_CHARS:])[-HEAD_CHARS:]
            return
        call_id = data.get("id")
        if not isinstance(call_id, str) or not call_id:
            return
        tools = progress["tools"]
        if event == "tool.end":
            tools.pop(call_id, None)
            progress["new_answer"] = True
        elif event == "tool.start" and isinstance(data.get("name"), str):
            tools[call_id] = data["name"]


def record_background_tasks(records: dict[str, dict], reason: str, fingerprint_old: str = "") -> int:
    """按原会话合并本次重启涉及的任务。启动对账也调用，覆盖强杀和 WAL 节流窗口。"""
    from . import server_shared as shared
    from .exec_access import MOUNT_KEY
    from .service_tier import local_chat
    from .session_meta import _find_meta, is_readonly_sync_copy
    from .tasks import store

    groups: dict[str, list[str]] = {}
    for tid, rec in records.items():
        if not isinstance(rec, dict) or not rec.get("notify", True):
            continue
        sid = rec.get("origin_session")
        if not isinstance(sid, str) or not sid or Path(sid).name != sid or sid == "_marker":
            continue
        if reason != REASON_RUNNING and rec.get("status") != store.STATUS_RUNNING:
            continue
        groups.setdefault(sid, []).append(tid)

    count = 0
    for sid, ids in groups.items():
        try:
            session = shared._SESSIONS.get(sid)
            if session:
                slug = session.get("project_slug")
            else:
                found = _find_meta(sid)
                if not found:
                    continue
                session, slug = found
            if not local_chat(session) or session.get(MOUNT_KEY) or is_readonly_sync_copy(session):
                continue
            with _WRITE_LOCK:
                path = _path(sid)
                old = _read_object(path)
                if old and (old.get("terminal") or old.get("failed_recovery_id") or _receipt_for_snapshot(old)):
                    continue
                if sid in shared._RUNNING_TURNS:
                    # 活跃回合由自己的快照负责，禁止覆盖刚开始的回合。
                    continue
                if reason == REASON_RUNNING and not old and all(
                    records[tid]["status"] == store.STATUS_RUNNING for tid in ids
                ):
                    continue
                snap = old or {
                    "session_id": sid, "project": slug, "reason": reason,
                    "fingerprint_old": fingerprint_old, "ts": time.time(),
                    "turn_id": f"bg-{uuid.uuid4().hex}", "background_only": True,
                    "last_agent_message": "", "running_tools": [], "bg_interrupted": [],
                }
                snap["bg_tasks"] = sorted(set(snap.get("bg_tasks", [])) | set(ids))
                if reason == REASON_RUNNING:
                    # 仅认领时读到退出码的任务缺少正常完成通知。
                    snap["bg_finished"] = [tid for tid in ids if records[tid]["status"] == store.STATUS_FINISHED]
                if snap.get("background_only"):
                    snap["user_request_head"] = "后台任务 " + ", ".join(snap["bg_tasks"])
                _write_atomic(path, snap)
                if snap.get("background_only"):
                    count += 1
        except Exception:
            _log.exception("lastwords_background_failed session=%s", sid)
    return count


def write_lastwords(
    reason: str,
    *,
    fingerprint_old: str = "",
    sessions: dict[str, str] | None = None,
    messages_for=None,
) -> int:
    """为活跃回合和仅有后台任务的会话写遗言，返回会话数。

    ``sessions`` 缺省取 ``server_shared._RUNNING_TURNS``（session_id →
    turn_id）；``messages_for`` 可注入消息加载器（测试用）。无活跃 turn
    且 reason 是显式预告（dev-swap/signal）时写空标记 ``_marker.json``
    ——reason 字段仍记，消费侧见之即删。
    """
    from . import server_shared as shared

    live = sessions if sessions is not None else dict(shared._RUNNING_TURNS)
    loader = messages_for or _load_thread_messages
    count = 0
    for sid, turn_id in live.items():
        try:
            with _WRITE_LOCK:
                effort = _EFFORT.get(sid)
                remote = _REMOTE_HEADS.get(sid)
                if (messages_for is None and not remote and effort and "progress" in effort
                        and effort["registered_turn_id"] == turn_id):
                    if sessions is not None or shared._RUNNING_TURNS.get(sid) == turn_id:
                        snap = _progress_snapshot(sid, effort, reason, fingerprint_old)
                        if _publish_snapshot(sid, snap, effort):
                            count += 1
                    continue
            slug = _resolve_slug(sid)
            if not slug:
                _log.info("lastwords_skip_no_slug session=%s", sid)
                continue
            msgs = [] if remote and remote["turn_id"] == turn_id else loader(slug, sid)
            if effort and effort["registered_turn_id"] == turn_id:
                if "request_head" in effort:
                    msgs = _messages_from_turn(msgs, effort["turn_id"], turn_id)
            elif not remote or remote["turn_id"] != turn_id:
                # A WS invoke registers before entering the engine. Use a
                # matching checkpoint when opening has not yet supplied input.
                msgs = _messages_from_turn(msgs, turn_id, turn_id)
                if not msgs:
                    continue
            snap = snapshot_from_messages(
                sid, slug, msgs, reason=reason, fingerprint_old=fingerprint_old,
            )
            snap["turn_id"] = turn_id
            with _WRITE_LOCK:
                # The checkpoint read above can race a finish or another start.
                if sessions is None and shared._RUNNING_TURNS.get(sid) != turn_id:
                    continue
                if _EFFORT.get(sid) is not effort or _REMOTE_HEADS.get(sid) is not remote:
                    continue
                if remote and remote["turn_id"] == turn_id:
                    snap.update(
                        user_request_head=remote["user_text"][:HEAD_CHARS],
                        last_agent_message=remote["agent_tail"][-HEAD_CHARS:],
                        running_tools=[remote["last_tool"]] if remote["last_tool"] else [],
                        remote=True,
                        peer=remote["peer"],
                    )
                owned_effort = effort if effort and effort["registered_turn_id"] == turn_id else None
                if _publish_snapshot(sid, snap, owned_effort):
                    count += 1
        except Exception:  # noqa: BLE001 — 单 session 失败不拖累其余
            _log.exception("lastwords_write_failed session=%s", sid)
    if sessions is None and reason in EXPLICIT_REASONS:
        from .tasks import store

        count += record_background_tasks(store.read_index(), reason, fingerprint_old)
    if not count and reason in (REASON_DEV_SWAP, REASON_SIGNAL):
        try:
            _write_atomic(
                lastwords_dir() / _MARKER_NAME,
                {
                    "reason": reason,
                    "sessions": [],
                    "fingerprint_old": fingerprint_old,
                    "ts": int(time.time()),
                },
            )
        except Exception:  # noqa: BLE001
            _log.exception("lastwords_marker_write_failed")
    if count or reason in (REASON_DEV_SWAP, REASON_SIGNAL):
        _log.info(
            "lastwords_written reason=%s count=%d sessions=%s",
            reason,
            count,
            ",".join(sorted(live)) or "-",
        )
    return count


# --------------------------------------------------------------------------- #
# P2 WAL：turn 生命周期钩子（engine._stream_graph / graph.tools_node 调用）
# --------------------------------------------------------------------------- #


def _reset_effort(session_id: str, turn_id: str, registered_turn_id: str) -> dict:
    effort = {
        "turn_id": turn_id,
        "registered_turn_id": registered_turn_id,
        "started_at": time.time(),
        "tool_calls": 0,
    }
    _EFFORT[session_id] = effort
    return effort


def _write_remote_snapshot(session_id: str, reason: str) -> None:
    """从执行器注册表拼远端 turn 快照并落盘（best-effort，绝不抛）。"""
    reg = _REMOTE_HEADS.get(session_id) or {}
    slug = str(reg.get("project_slug") or "") or _resolve_slug(session_id)
    if not slug:
        return
    snap = {
        "session_id": session_id,
        "project": slug,
        "reason": reason,
        "fingerprint_old": "",
        "user_request_head": str(reg.get("user_text") or "")[:HEAD_CHARS],
        "last_agent_message": str(reg.get("agent_tail") or "")[-HEAD_CHARS:],
        "running_tools": [str(reg["last_tool"])] if reg.get("last_tool") else [],
        "bg_tasks": [],
        "bg_interrupted": [],
        "ts": int(time.time()),
        "remote": True,
    }
    if reg.get("peer"):
        snap["peer"] = str(reg["peer"])
    snap["turn_id"] = str(reg.get("turn_id") or "")
    _publish_snapshot(session_id, snap, _EFFORT.get(session_id))


def note_remote_turn_start(
    session_id: str,
    turn_id: str,
    project_slug: str | None,
    user_text: str,
    *,
    peer: str = "",
) -> None:
    """出站远程 turn 启动：注册真实请求头 + 写初始 WAL 遗言（reason=running）。

    与本地 ``note_turn_start`` 对位——本地版从 checkpoint 回落上一条用户
    消息，远端版**必须**用执行器手里的 user_text：本地 checkpoint 在 turn
    结束前没有它（见 ``_REMOTE_HEADS`` 注释）。幂等：同 turn 重复调用
    只刷新；新 turn 直接覆盖旧注册（顺带收编残留）。
    """
    if not session_id or not user_text:
        return
    try:
        with _WRITE_LOCK:
            _REMOTE_HEADS[session_id] = {
                "turn_id": turn_id,
                "user_text": user_text,
                "peer": peer,
                "agent_tail": "",
                "last_tool": "",
                "project_slug": project_slug,
            }
            _reset_effort(session_id, turn_id, turn_id)
            _write_remote_snapshot(session_id, REASON_RUNNING)
    except Exception:  # noqa: BLE001 — 遗言绝不拖累 turn 本体
        _log.exception("lastwords_remote_turn_start_failed session=%s", session_id)


def note_remote_progress(
    session_id: str,
    turn_id: str,
    *,
    tool_name: str | None = None,
    agent_tail: str | None = None,
) -> None:
    """远端 turn 进行中：工具边界计数 + 流式尾部累积，节流写盘。

    与本地 ``note_tool_boundary`` 对位。token.delta 只更新内存尾部（零
    IO，每帧都调）；tool 边界 bump effort 并按 ``TOOL_WRITE_MIN_INTERVAL_S``
    节流覆盖写 WAL——计数每次都加，节流只限写盘频率。
    """
    try:
        with _WRITE_LOCK:
            reg = _REMOTE_HEADS.get(session_id)
            if reg is None or reg["turn_id"] != turn_id:
                return
            if agent_tail is not None:
                reg["agent_tail"] = (reg["agent_tail"] + agent_tail)[-2000:]
            if tool_name:
                _EFFORT[session_id]["tool_calls"] += 1
                reg["last_tool"] = tool_name
                last = _LAST_WRITE_AT.get(session_id, -float("inf"))
                if time.monotonic() - last >= TOOL_WRITE_MIN_INTERVAL_S:
                    _write_remote_snapshot(session_id, REASON_RUNNING)
    except Exception:  # noqa: BLE001
        _log.exception("lastwords_remote_progress_failed session=%s", session_id)


def note_remote_turn_end(
    session_id: str, turn_id: str, *, outcome: str | None = None, interrupted: bool = False,
) -> None:
    with _WRITE_LOCK:
        reg = _REMOTE_HEADS.get(session_id)
        if reg is not None and reg["turn_id"] != turn_id:
            return
        _REMOTE_HEADS.pop(session_id, None)
        note_turn_end(session_id, turn_id, outcome=outcome, interrupted=interrupted)


def note_turn_start(
    session_id: str,
    turn_id: str,
    project_slug: str | None,
    *,
    input_messages: list[Any] | None = None,
    registered_turn_id: str | None = None,
    code_mode: bool | None = None,
) -> None:
    """Capture the submitted input before the first checkpoint is committed."""
    if not session_id:
        return
    try:
        slug = project_slug or _resolve_slug(session_id)
        if not slug:
            return
        logical_id = registered_turn_id or turn_id
        messages = input_messages
        if messages is None:
            messages = _load_thread_messages(slug, session_id)
            if registered_turn_id is not None:
                messages = _messages_from_turn(messages, turn_id, logical_id)
        snap = snapshot_from_messages(session_id, slug, messages, reason=REASON_RUNNING)
        for msg in reversed(messages):
            if getattr(msg, "id", None) not in (turn_id, logical_id):
                continue
            if getattr(msg, "type", None) != "human":
                continue
            marker = (getattr(msg, "additional_kwargs", None) or {}).get("ginno_lastwords") or {}
            snap["user_request_head"] = str(
                marker.get("request_head", _text_of(msg.content))
            )[:HEAD_CHARS]
            break
        with _WRITE_LOCK:
            if _is_task_session(session_id):
                from .subagent_scheduler.task_recovery import begin_turn

                begin_turn(session_id)
            prior = _EFFORT.get(session_id)
            effort = _reset_effort(session_id, turn_id, logical_id)
            effort["request_head"] = snap["user_request_head"]
            if type(code_mode) is bool:
                effort[CODE_MODE_TURN_KEY] = code_mode
            if prior and prior["registered_turn_id"] == logical_id:
                effort["started_at"] = prior["started_at"]
                effort["tool_calls"] = prior["tool_calls"]
                if not messages and "request_head" in prior:
                    effort["request_head"] = prior["request_head"]
            if prior and prior["registered_turn_id"] == logical_id and not messages and "progress" in prior:
                effort["progress"] = prior["progress"]
                snap.update(last_agent_message=prior["progress"]["last_agent_message"],
                            running_tools=list(prior["progress"]["tools"].values()))
            elif input_messages and effort["request_head"]:
                effort["progress"] = {"project": slug, "last_agent_message": snap["last_agent_message"], "tools": {}}
            _publish_snapshot(session_id, snap, effort)
    except Exception:  # noqa: BLE001 — 遗言绝不拖累 turn 本体
        _log.exception("lastwords_turn_start_failed session=%s", session_id)


def note_tool_boundary(
    session_id: str, turn_id: str, project_slug: str | None, messages: list[Any]
) -> None:
    """Count every tool batch and coalesce writes for the current attempt."""
    if not session_id:
        return
    try:
        with _WRITE_LOCK:
            effort = _EFFORT.get(session_id)
            if effort is not None and effort["turn_id"] != turn_id:
                return
            if effort is None:
                effort = _reset_effort(session_id, turn_id, turn_id)
            effort["tool_calls"] += 1
            if "progress" in effort and messages:
                message = messages[-1]
                if getattr(message, "type", None) == "ai":
                    progress = effort["progress"]
                    progress["tools"] = {
                        tc.get("id") or str(i): tc["name"]
                        for i, tc in enumerate(getattr(message, "tool_calls", None) or []) if tc.get("name")
                    }
                    progress["new_answer"] = True
                    text = _text_of(message.content)
                    if text:
                        progress["last_agent_message"] = text[-HEAD_CHARS:]
            last = _LAST_WRITE_AT.get(session_id)
            if last is not None and time.monotonic() - last < TOOL_WRITE_MIN_INTERVAL_S:
                return
            if "progress" in effort:
                snap = _progress_snapshot(session_id, effort, REASON_RUNNING)
                _publish_snapshot(session_id, snap, effort)
                return
            slug = project_slug or _resolve_slug(session_id)
            if slug:
                snap = snapshot_from_messages(session_id, slug, messages, reason=REASON_RUNNING)
                _publish_snapshot(session_id, snap, effort)
    except Exception:  # noqa: BLE001
        _log.exception("lastwords_tool_boundary_failed session=%s", session_id)


def note_turn_end(
    session_id: str, turn_id: str, *, outcome: str | None = None, interrupted: bool = False
) -> None:
    """Mark a proven terminal attempt before cleanup, or retain its WAL."""
    if not session_id:
        return
    try:
        with _WRITE_LOCK:
            effort = _EFFORT.get(session_id)
            if effort and effort["turn_id"] != turn_id:
                return
            _EFFORT.pop(session_id, None)
            if interrupted or (_SHUTTING_DOWN and outcome is None):
                try:
                    if effort and "progress" in effort:
                        # Cancellation can unregister the turn before lifespan shutdown.
                        previous = _read_object(_path(session_id)) or {}
                        if previous.get("turn_id") == turn_id:
                            snap = _progress_snapshot(session_id, effort, previous["reason"],
                                                      previous.get("fingerprint_old", ""))
                            _publish_snapshot(session_id, snap, effort)
                finally:
                    _LAST_WRITE_AT.pop(session_id, None)
                return
            _LAST_WRITE_AT.pop(session_id, None)
            if outcome and _is_task_session(session_id):
                from .subagent_scheduler.task_recovery import record_outcome

                record_outcome(session_id, outcome)
            path = _path(session_id)
            snap = _read_object(path)
            if snap and snap.get("turn_id") == turn_id:
                if outcome:
                    _write_atomic(path, {**snap, "terminal": outcome})
                _drop(path)
    except Exception:  # noqa: BLE001
        _log.exception("lastwords_turn_end_failed session=%s", session_id)


def pending_resume_snapshot(session_id: str) -> dict | None:
    snap = _PENDING_RESUME.get(session_id)
    if not snap:
        return None
    expired = not snap.get("task_attempt") and time.time() - float(snap.get("pending_at") or 0) > TTL_S
    if expired or (snap.get("recovery_id") and not _same_snapshot(snap)):
        _PENDING_RESUME.pop(session_id, None)
        if expired:
            _drop_candidate({**snap, "session_id": session_id})
        return None
    return snap


def list_pending(*, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    out = []
    for sid, snap in list(_PENDING_RESUME.items()):
        if not snap.get("task_attempt") and now - float(snap.get("pending_at") or 0) > TTL_S:
            _PENDING_RESUME.pop(sid, None)
            _drop_candidate({**snap, "session_id": sid})
        elif not snap.get("recovery_id") or _same_snapshot(snap):
            out.append(_pending_payload({**snap, "session_id": sid}))
        else:
            _PENDING_RESUME.pop(sid, None)
    return sorted(out, key=lambda item: item["pending_at"])


async def note_parked_stop(session_id: str, turn_id: str) -> None:
    """Retire the parked WAL from the existing stop path under the turn lock."""
    try:
        with _WRITE_LOCK:
            snap = _read_object(_path(session_id))
            if not snap or snap.get("session_id") != session_id or snap.get("failed_recovery_id"):
                return
            if turn_id and turn_id not in (snap.get("turn_id"), snap.get("registered_turn_id")):
                return
            receipt = _receipt_for_snapshot(snap)
            if exec_id := snap.get("turn_id"):
                note_turn_end(session_id, exec_id, outcome="stopped")
            else:
                _drop_candidate(snap)
        if receipt and receipt["status"] == "awaiting_input":
            await _finish_recovery(snap, "stopped")
    except Exception:  # noqa: BLE001 — stop was already applied to the checkpoint
        _log.exception("lastwords_parked_stop_failed session=%s", session_id)


async def _run_recovery_job(snap: dict) -> bool:
    from . import server_shared as shared
    from .api.sessions import _ensure_session
    from .api.stream.remote_turn import remote_peer_of
    from .subagent_scheduler import subagent_recovery_blocked, task_recovery

    sid = snap["session_id"]
    async with shared._turn_lock(sid):
        receipt = _receipt_for_snapshot(snap)
        if not receipt or receipt["status"] != "queued":
            return False
        diagnostic = ""
        try:
            if not _same_snapshot(snap) or (session := _ensure_session(sid)) is None:
                outcome = "stale"
            elif is_subagent_session(session) and subagent_recovery_blocked(sid):
                outcome = "stale"
            elif snap.get("task_attempt") and not task_recovery.current(snap):
                await task_recovery.abandon(sid)
                outcome = "stale"
            elif _parked(session):
                outcome = "awaiting_input"
            elif shared.turn_gate_busy(sid):
                outcome = "stale"
            else:
                snap = {**snap, "remote": bool(remote_peer_of(session))}
                if snap["remote"] and receipt.get("via") == "auto":
                    await _register_pending(session, snap, receipt)
                    return False
                _retain_source(snap, receipt)
                current = _save_receipt(snap, "running", resume_turn_id=f"lw-{uuid.uuid4().hex}")
                outcome = await _run_lastwords_turn(session, {**snap, **current})
                if outcome not in ("completed", "failed", "stopped", "awaiting_input"):
                    outcome = "failed"
                if outcome == "failed":
                    diagnostic = "remote_execution_failed" if snap.get("remote") else "execution_failed"
        except asyncio.CancelledError:
            _save_receipt(snap, "interrupted")
            raise
        except Exception as exc:  # noqa: BLE001 — retain the failure receipt
            _log.exception("lastwords_run_failed session=%s", sid)
            outcome = "failed"
            diagnostic = type(exc).__name__
        return await _finish_recovery(snap, outcome, diagnostic)


async def resume_pending(session_id: str, recovery_id: str | None = None) -> dict:
    from . import server_shared as shared
    from .api.sessions import _ensure_session

    lock = shared._turn_lock(session_id)
    if lock.locked():
        return {"ok": False, "error": "session_busy"}
    async with lock:
        snap = pending_resume_snapshot(session_id)
        if not snap:
            return {"ok": False, "error": "no_pending"}
        if recovery_id is not None and recovery_id != snap.get("recovery_id"):
            return {"ok": False, "error": "stale_recovery"}
        session = _ensure_session(session_id)
        if not session:
            return {"ok": False, "error": "no_session"}
        if _parked(session):
            receipt = _save_receipt(snap, "awaiting_input")
            _retain_source(snap, receipt)
            _PENDING_RESUME.pop(session_id, None)
            await _publish_receipt(receipt)
            return {"ok": False, "error": "awaiting_input"}
        if shared.turn_gate_busy(session_id):
            return {"ok": False, "error": "session_busy"}
        receipt = _save_receipt(snap, "queued", via="manual")
        _PENDING_RESUME.pop(session_id, None)
        shared.spawn_bg(_run_recovery_job(snap))
        return {
            "ok": True, "recovery_id": receipt["recovery_id"],
            "status": "queued", "updated_at": receipt["updated_at"],
        }


def dismiss_pending(session_id: str, recovery_id: str | None = None) -> dict:
    snap = pending_resume_snapshot(session_id)
    if not snap:
        return {"ok": True, "had": False}
    if recovery_id is not None and recovery_id != snap.get("recovery_id"):
        return {"ok": False, "error": "stale_recovery"}
    receipt = _save_receipt(snap, "dismissed")
    _drop(_retained_path(receipt))
    _PENDING_RESUME.pop(session_id, None)
    _drop_candidate(snap)
    return {"ok": True, "had": True, **_public_receipt(receipt)}


async def confirm_dismissal(session_id: str, recovery_id: str) -> dict:
    snap = pending_resume_snapshot(session_id)
    result = dismiss_pending(session_id, recovery_id)
    if result.get("had"):
        if snap and snap.get("task_attempt"):
            from .subagent_scheduler.task_recovery import abandon

            await abandon(session_id)
        await _publish_receipt(result)
    return result


async def _register_pending(session: dict, snap: dict, prior: dict) -> None:
    from . import server_shared as shared

    uncertain = bool(prior.get("uncertain") or prior.get("status") in ("running", "interrupted"))
    receipt = _save_receipt(
        snap, "pending", pending_at=prior.get("pending_at") or time.time(), uncertain=uncertain,
    )
    snap = {**snap, **receipt}
    await _inject_lastwords_message(session, snap)
    _PENDING_RESUME[snap["session_id"]] = snap
    await shared._push_global_event("runtime.lastwords_pending", _pending_payload(snap))


async def recover_lastwords() -> int:
    """Register all candidates before running automatic recoveries in parallel.

    The lifespan owns this background task, so shutdown cancels its children.
    Queued candidates keep their snapshots and can be picked up on the next start.
    """
    from . import server_shared as shared
    from .api.sessions import _ensure_session
    from .api.stream.remote_turn import remote_peer_of
    from .subagent_scheduler import subagent_recovery_blocked

    selected_mode = mode()
    restored = 0
    jobs: list[tuple[dict, dict]] = []
    for snap in consume_lastwords():
        sid = snap["session_id"]
        try:
            prior = _receipt_for_snapshot(snap) or {}
            if selected_mode == "off" or prior.get("status") in _TERMINAL_RECEIPTS:
                _drop_candidate(snap)
                continue
            if _legacy_snapshot_superseded(snap):
                _drop_candidate(snap)
                _log.info("lastwords_superseded session=%s", sid)
                continue
            session = _ensure_session(sid)
            if session is None:
                if snap.get("task_attempt"):
                    from .subagent_scheduler.task_recovery import abandon
                    await abandon(sid)
                _drop_candidate(snap)
                _log.info("lastwords_dropped_no_session session=%s", sid)
                continue
            lock = shared._turn_lock(sid)
            if lock.locked():
                continue
            async with lock:
                if not _same_snapshot(snap):
                    continue
                reconcile_bg_tasks(snap)
                if snap.get("background_only") and not (snap.get("bg_interrupted") or snap.get("bg_finished")):
                    # 存活的任务由 registry 接管，完成时走原通知，避免重复唤醒。
                    _drop_candidate(snap)
                    continue
                subagent = is_subagent_session(session)
                if subagent and subagent_recovery_blocked(sid):
                    await _finish_recovery(snap, "stale")
                    continue
                if _parked(session):
                    receipt = _save_receipt(snap, "awaiting_input")
                    _retain_source(snap, receipt)
                    _PENDING_RESUME.pop(sid, None)
                    await _publish_receipt(receipt)
                    continue
                if shared.turn_gate_busy(sid):
                    continue
                remote = bool(remote_peer_of(session))
                snap["remote"] = remote
                prior_status = prior.get("status")
                manual_claim = prior_status == "queued" and prior.get("via") == "manual"
                if prior_status in ("pending", "running", "interrupted", "awaiting_input"):
                    await _register_pending(session, snap, prior)
                elif manual_claim or (selected_mode == "auto" and not remote):
                    receipt = _save_receipt(snap, "queued", via="manual" if manual_claim else "auto")
                    jobs.append((snap, receipt))
                elif remote or not subagent or snap.get("task_attempt"):
                    await _register_pending(session, snap, prior)
                else:
                    await _inject_lastwords_message(session, {**snap, "recovery_id": _source_id(snap)})
                    receipt = _save_receipt(snap, "notified")
                    _drop_candidate(snap)
                    await _publish_receipt(receipt)
                    restored += 1
        except Exception:  # noqa: BLE001 — isolate one broken candidate
            _log.exception("lastwords_recover_failed session=%s", sid)

    if not jobs:
        return restored

    slots = asyncio.Semaphore(STARTUP_RECOVERY_CONCURRENCY)

    async def run(snap: dict, receipt: dict) -> bool:
        await _publish_receipt(receipt)
        async with slots:
            try:
                return await _run_recovery_job(snap)
            except Exception:  # noqa: BLE001 — another session must still recover
                _log.exception("lastwords_recover_failed session=%s", snap["session_id"])
                return False

    async with asyncio.TaskGroup() as group:
        dispatched = [group.create_task(run(snap, receipt)) for snap, receipt in jobs]
    return restored + sum(task.result() for task in dispatched if not task.cancelled())


async def _inject_lastwords_message(session: dict, snap: dict) -> bool:
    """notify：把 ``[lastwords]`` 折叠带追加进 session 历史（不跑 turn）。

    消息带 ``ginno_task_event`` 戳（task/lastwords）——messages_ui 投影折成
    task_event block，重放与 live 同折不露长原文。
    """
    from langchain_core.messages import HumanMessage

    sid = session["session_id"]
    text = render_band(snap)
    config = {
        "configurable": {
            "thread_id": sid,
            "project_slug": session["project_slug"],
            "turn_id": f"lastwords-{snap.get('turn_id') or 'x'}",
        }
    }
    message_id = f"lastwords-{snap['recovery_id']}"
    if any(getattr(msg, "id", None) == message_id for msg in _load_thread_messages(session["project_slug"], sid)):
        return True
    await session["graph"].aupdate_state(
        config,
        {
            "messages": [
                HumanMessage(
                    content=text,
                    id=message_id,
                    additional_kwargs={
                        "ginno_task_event": {
                            "task": f"lastwords-{sid[:8]}",
                            "kind": "lastwords",
                            "title": str(snap.get("user_request_head") or "")[:60],
                            "reason": str(snap.get("reason") or ""),
                        },
                        "ginno_lastwords": {
                            "session_id": sid, "reason": snap.get("reason"),
                            "recovery": recovery_link(snap),
                        },
                    },
                )
            ]
        },
        as_node="agent",
    )
    return True


async def _run_lastwords_turn(session: dict, snap: dict) -> str:
    """auto：headless 续跑 turn；实现见 ``lastwords_turn.run_lastwords_turn``。

    保留在 ``lastwords.py``：测试经 ``lastwords._run_lastwords_turn`` 注入慢 turn。
    """
    return await _run_lastwords_turn_impl(session, snap)


# --------------------------------------------------------------------------- #
# SIGTERM 兜底诊断（2026-11-07 首跑实况复盘：reason=running 残留的根因）
# --------------------------------------------------------------------------- #
# 桌面壳（apps/desktop/src/sidecar.rs）有两条杀 sidecar 的路径：
#
# 1. 优雅退出（stop_child_gracefully，Cmd+Q/重启 runtime）：SIGTERM →
#    最多等 6s。uvicorn timeout_graceful_shutdown=3：等 in-flight 3s →
#    取消剩余任务 → **继续走 lifespan shutdown**（write_lastwords(signal)
#    在此执行）→ asyncio loop teardown 取消残余 turn 协程 → engine
#    finally 的 note_turn_end。两个坑：
#    a) loop teardown 会把刚写好的 signal 遗言**删掉**——已由
#       mark_shutdown()（server.py lifespan finally 首段置位）修复：
#       关闭中的 note_turn_end 不再删遗言；
#    b) turn 协程被取消时 checkpoint 已含本 turn 全部进展，遗言注入
#       与 checkpoint 恢复语义重叠，可接受。
# 2. **退出后立即重启（kill_stale_sidecar）**：SIGTERM 后仅 ~100ms
#    就对端口未释放的进程升级 SIGKILL（escalate 在等待循环第一个
#    tick 就触发），而 uvicorn 优雅关闭全程需要 ≥3s——lifespan finally
#    的 write_lastwords(signal) **结构性来不及执行**，这是首跑实况
#    reason=running 残留的根因。属壳的有意设计（防端口被僵死进程占
#    死、保启动速度），Python 侧无法补救。
#
# 结论：**reason=running 的 WAL 遗言是重启场景（尤其退出后立即重开）
# 的唯一防线**；consume 侧的低价值门槛过滤与 15min TTL 是对 WAL
# 「无差别快照」的补偿闸。若未来要堵死 2)，需放宽 kill_stale_sidecar
# 的 escalate 窗口到 ≥3.5s（Rust 侧改动，影响启动时序，另行评估）。
