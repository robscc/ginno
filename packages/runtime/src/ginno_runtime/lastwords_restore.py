"""Lastwords consume / restore / receipt helpers.

Split out of ``lastwords.py`` (structural refactor, no behavior change). Every
name here is re-exported from ``ginno_runtime.lastwords`` so existing callers
and tests keep importing it from there.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

from . import paths
from .lastwords_store import (
    DEFAULT_MIN_TOOL_CALLS,
    DEFAULT_MIN_TURN_S,
    EXPLICIT_REASONS,
    REASON_RUNNING,
    RUNNING_TTL_S,
    TTL_S,
    _MARKER_NAME,
    _WRITE_LOCK,
    _path,
    _read_object,
    _write_atomic,
    lastwords_dir,
)

_log = logging.getLogger("ginno.turn.lastwords")

# --------------------------------------------------------------------------- #
# 消费（启动扫描）
# --------------------------------------------------------------------------- #


def min_effort() -> tuple[int, float]:
    """settings.json → devswap.lastwords.min_effort（缺省回落默认门槛）。

    ``tool_calls=0`` 显式关闭工具维度门槛（时长维度仍生效）。
    """
    try:
        raw = json.loads(paths.settings_path().read_text() or "{}")
        me = ((raw.get("devswap") or {}).get("lastwords") or {}).get("min_effort") or {}
        tc = int(me.get("tool_calls", DEFAULT_MIN_TOOL_CALLS))
        ts = float(me.get("turn_seconds", DEFAULT_MIN_TURN_S))
        return max(tc, 0), max(ts, 0.0)
    except Exception:  # noqa: BLE001 — 设置读取绝不炸消费侧
        return DEFAULT_MIN_TOOL_CALLS, DEFAULT_MIN_TURN_S


def _worth_restoring(snap: dict) -> bool:
    """恢复价值门槛（2026-11-07 首跑质量修）：低工作量 turn 静默丢弃。

    - 信号：WAL 写点维护的 ``effort``（turn 累计工具调用数 + turn 起始
      时间戳）；快照缺该字段（旧版本文件 / 信号丢失）时**保守放行**——
      门槛只用来过滤「明确低价值」的（首跑实况：闲聊感叹被当待恢复
      工作注入），不可判定的不误杀。
    - 保守阈值（默认）：工具调用 ≥3 **或** turn 时长 ≥120s——多轮工具
      循环或长思考 turn 必须保留。
    - 显式优雅关闭（dev-swap/signal）门槛减半（向上取整）：明确的
      重启场景更值得恢复。
    """
    if snap.get("bg_tasks"):
        return True
    eff = snap.get("effort")
    if not isinstance(eff, dict) or not eff:
        return True
    tool_calls = int(eff.get("tool_calls") or 0)
    started = float(eff.get("started_at") or 0)
    elapsed = max(0.0, float(snap.get("ts") or 0) - started)
    min_tc, min_s = min_effort()
    if str(snap.get("reason") or "") in EXPLICIT_REASONS:
        min_tc = (min_tc + 1) // 2
        min_s = min_s / 2.0
    return (min_tc > 0 and tool_calls >= min_tc) or elapsed >= min_s


def _elapsed(snap: dict) -> float:
    started = (snap.get("effort") or {}).get("started_at")
    return max(0.0, float(snap.get("ts") or 0) - float(started)) if started else 0.0


def consume_lastwords(*, now: float | None = None) -> list[dict]:
    """Collect valid candidates and discard only the snapshot examined."""
    from . import server_shared as shared

    now = time.time() if now is None else now
    out: list[dict] = []
    for path in sorted(lastwords_dir().glob("*.json")):
        with _WRITE_LOCK:
            snap = _read_object(path)
            if snap is None:
                _log.warning("lastwords_corrupt_dropped file=%s", path.name)
                _drop(path)
                continue
            if path.name == _MARKER_NAME:
                _log.info("lastwords_marker_consumed reason=%s", snap.get("reason"))
                _drop(path)
                continue
            if snap.get("session_id") != path.stem or snap.get("terminal"):
                _drop(path)
                continue
            # The delayed startup scan may overlap the first live turn. Its
            # running snapshot belongs to the engine until the turn releases it.
            registered = snap.get("registered_turn_id") or snap.get("turn_id")
            if (snap.get("reason") == REASON_RUNNING and registered
                    and shared._RUNNING_TURNS.get(path.stem) == registered
                    and shared.turn_gate_busy(path.stem, _heal=False)):
                continue
            if snap.get("failed_recovery_id"):
                continue
            try:
                receipt = _receipt_for_snapshot(snap)
                if receipt and receipt["status"] == "failed":
                    continue
                pending_at = receipt.get("pending_at") if receipt and receipt["status"] == "pending" else None
                freshness = float(pending_at) if pending_at else float(snap.get("ts") or 0)
                ttl = RUNNING_TTL_S if not pending_at and snap.get("reason") == REASON_RUNNING else TTL_S
                task = bool(snap.get("task_attempt"))
                if not task and now - freshness > ttl:
                    _log.info("lastwords_expired_dropped session=%s age=%.0fs", path.stem, now - freshness)
                    _drop(path)
                    continue
                if not task and not receipt and not _worth_restoring(snap):
                    eff = snap.get("effort") or {}
                    _log.info(
                        "lastwords_low_effort_dropped session=%s reason=%s tool_calls=%s elapsed=%.0fs",
                        path.stem, snap.get("reason"), eff.get("tool_calls"), _elapsed(snap),
                    )
                    _drop(path)
                    continue
            except (TypeError, ValueError, KeyError, AttributeError):
                _log.warning("lastwords_corrupt_dropped file=%s", path.name)
                _drop(path)
                continue
            out.append(snap)
    return out


def _drop(p: Path) -> None:
    try:
        p.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        _log.exception("lastwords_drop_failed file=%s", p.name)


def drop_lastwords(session_id: str) -> None:
    """恢复流程的 exactly-once 收口：注入终态后删文件。"""
    _drop(_path(session_id))


def is_subagent_session(session: dict | None) -> bool:
    """会话是否 subagent 型（headless 子会话，2026-11-07 追加放宽的判据）。

    判据 = 会话元数据 ``type == "subagent"``（sessions.py 创建/重启重建
    session dict 时从落盘 meta 恢复，与 subagent-design.md §4 的
    parent_session_id/depth 同源——勿凭会话名/标题猜测）。重建 dict 缺
    字段时回落磁盘 meta 双保险。
    """
    if not session:
        return False
    if str(session.get("type") or "") == "subagent":
        return True
    sid = str(session.get("session_id") or "")
    if not sid:
        return False
    try:
        from .session_meta import _find_meta

        found = _find_meta(sid)
        return bool(found and str((found[0] or {}).get("type") or "") == "subagent")
    except Exception:  # noqa: BLE001
        return False


def reconcile_bg_tasks(snap: dict) -> None:
    """注入前实时核对 bg_tasks（2026-11-07 首跑质量修）。

    首跑实况：「1 个可收割」的后台任务实际早已完成——快照是重启前
    某个工具边界写的，bg 任务状态在快照落盘与注入之间继续演化。
    对照 /api/tasks 的数据源（tasks/store index）：已结束的移除；全部
    结束则清空（render 侧自然省略该段）。核对源不可达时保留原列表并
    打 ``bg_tasks_unknown`` 标（render 加「状态未知」后缀）——宁可多
    提示收割一次，不静默吞掉可能在跑的任务。
    """
    bg = snap.get("bg_tasks") or []
    if not bg and not snap.get("bg_interrupted") and not snap.get("bg_finished"):
        return
    try:
        from .tasks import store as task_store

        idx = task_store.read_index()
    except Exception:  # noqa: BLE001 — 核对失败降级，不拦注入
        _log.warning(
            "lastwords_bg_reconcile_unavailable session=%s tasks=%d",
            snap.get("session_id"),
            len(bg),
        )
        snap["bg_tasks_unknown"] = True
        return
    snap.pop("bg_tasks_unknown", None)
    live, dead, finished = [], [], []
    for tid in dict.fromkeys([*bg, *snap.get("bg_interrupted", []), *snap.get("bg_finished", [])]):
        rec = idx.get(tid) or {}
        if rec.get("origin_session") not in (None, snap.get("session_id")) or not rec.get("notify", True):
            continue
        status = rec.get("status")
        if status == task_store.STATUS_RUNNING and tid in bg:
            live.append(tid)
        elif status == task_store.STATUS_INTERRUPTED:
            dead.append(tid)
        elif status == task_store.STATUS_FINISHED and tid in snap.get("bg_finished", []):
            finished.append(tid)
    snap.update(bg_tasks=live, bg_interrupted=dead, bg_finished=finished)


def render_band(snap: dict) -> str:
    """注入文本首行（``[task finished]`` 同族格式，前端折叠识别）。"""
    head = str(snap.get("user_request_head") or "").strip().replace("\n", " ")
    summary = head[:80] + ("…" if len(head) > 80 else "")
    reason = str(snap.get("reason") or "")
    fp = str(snap.get("fingerprint_old") or "")
    fp_note = f" · 旧指纹 {fp[:12]}" if fp else ""
    bg = snap.get("bg_tasks") or []
    bg_note = ""
    if bg:
        suffix = "，状态未知" if snap.get("bg_tasks_unknown") else ""
        bg_note = f" · 后台任务 {len(bg)} 个可收割(bg_logs{suffix})"
    dead = snap.get("bg_interrupted") or []
    dead_note = f" · {len(dead)} 个后台任务被中断(可重跑)" if dead else ""
    if snap.get("bg_finished"):
        bg_note += f" · {len(snap['bg_finished'])} 个后台任务已结束，可查看日志"
    return f"[lastwords] {reason} 重启恢复：{summary}{fp_note}{bg_note}{dead_note}"


def render_continuation(snap: dict) -> str:
    """auto 模式 headless 续跑 turn 的用户侧输入（设计 §3 模板）。"""
    head = str(snap.get("user_request_head") or "").strip()
    agent = str(snap.get("last_agent_message") or "").strip()
    bg = snap.get("bg_tasks") or []
    lines = [
        "[lastwords] 热切换重启后的自动续跑：runtime 进程在你上次工作中被重启，"
        "以下是遗留上下文快照，请从中断处继续完成任务（先核对已完成部分，不要重做）。",
        "",
        f"原始请求：{head or '（快照缺失）'}",
        f"最后进展：{agent or '（尚无回复）'}",
    ]
    if snap.get("background_only"):
        lines = [
            "[lastwords] 重启后核对以下后台任务。主回合已经结束，仅检查任务状态和日志，"
            "报告结果及未完成部分。不要重放主回合或自行重跑命令。",
        ]
    if snap.get("bg_finished"):
        lines.append(f"重启期间已结束的任务 {', '.join(snap['bg_finished'])}，用 bg_logs 核对结果。")
    if bg:
        lines.append(
            f"后台任务 {', '.join(map(str, bg))} 可能仍在跑或已结束，用 bg_logs 收割结果。"
        )
    dead = snap.get("bg_interrupted") or []
    if dead:
        lines.append(
            f"另有 {len(dead)} 个后台任务被本次重启中断（{', '.join(map(str, dead))}）："
            "本地监控已不在运行，先用 bg_logs 核对进度和外部执行结果，需要时先问用户是否重跑，不要擅自重启。"
        )
    if snap.get("task_brief"):
        from .subagent_scheduler.task_recovery import append_task_context
        append_task_context(lines, snap)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 恢复流程（server.py lifespan 启动段后台 task 调用）
# --------------------------------------------------------------------------- #



_TERMINAL_RECEIPTS = {"completed", "failed", "stopped", "dismissed", "stale", "notified"}


def _receipt_path(session_id: str) -> Path:
    return lastwords_dir() / "receipts" / f"{session_id}.json"


def recovery_link(snap: dict, resume_turn_id: str | None = None) -> dict:
    """Only a real continuation gets a destination. Receipts can span restarts."""
    link = {
        "recoveryId": snap.get("recovery_id"),
        "sourceTurnId": snap.get("registered_turn_id") or snap.get("turn_id"),
    }
    if resume_turn_id:
        link["resumeTurnId"] = resume_turn_id
    if snap.get("background_only"):
        link["backgroundOnly"] = True
    return link


def _source_id(snap: dict) -> str:
    turn = (snap.get("task_attempt") or snap.get("registered_turn_id") or snap.get("turn_id")
            or f"legacy-{snap.get('ts')}")
    return uuid.uuid5(uuid.NAMESPACE_URL, f"ginno/lastwords/{snap['session_id']}/{turn}").hex


def _receipt_for_snapshot(snap: dict) -> dict | None:
    receipt = _read_object(_receipt_path(snap["session_id"]))
    if receipt and receipt.get("recovery_id") and receipt.get("status"):
        turn = snap.get("registered_turn_id") or snap.get("turn_id")
        recovery_id = str(receipt["recovery_id"])
        if len(recovery_id) != 32 or any(c not in "0123456789abcdef" for c in recovery_id):
            return None
        if receipt.get("source_id") == _source_id(snap) or (turn and receipt.get("resume_turn_id") == turn):
            return receipt
    return None


def _same_snapshot(snap: dict) -> bool:
    current = _read_object(_path(snap["session_id"]))
    return bool(
        current and current.get("session_id") == snap["session_id"] and not current.get("terminal")
        and current.get("turn_id") == snap.get("turn_id") and _source_id(current) == _source_id(snap)
    )


def _drop_candidate(snap: dict) -> None:
    with _WRITE_LOCK:
        if _same_snapshot(snap):
            drop_lastwords(snap["session_id"])


def _save_receipt(snap: dict, status: str, **fields: Any) -> dict:
    sid = snap["session_id"]
    old = _receipt_for_snapshot(snap) or {}
    source = _source_id(snap)
    receipt = {
        **old,
        "session_id": sid,
        "recovery_id": old.get("recovery_id") or source,
        "source_id": source,
        "reason": snap.get("reason", ""),
        "status": status,
        "updated_at": max(time.time(), float(old.get("updated_at") or 0) + 0.000001),
        **fields,
    }
    if old and all(old.get(key) == value for key, value in receipt.items() if key != "updated_at"):
        return old
    _write_atomic(_receipt_path(sid), receipt)
    _log.info(
        "lastwords_recovery session=%s recovery=%s status=%s reason=%s diagnostic=%s",
        sid, receipt["recovery_id"], status, receipt["reason"], receipt.get("diagnostic") or "-",
    )
    return receipt


def list_receipts() -> list[dict]:
    cutoff = time.time() - TTL_S
    receipts = []
    for path in (lastwords_dir() / "receipts").glob("*.json"):
        receipt = _read_object(path)
        if not receipt or receipt.get("session_id") != path.stem:
            continue
        updated = receipt.get("updated_at")
        if not isinstance(updated, (int, float)) or updated < cutoff:
            continue
        if receipt.get("recovery_id") and receipt.get("status") not in (None, "pending"):
            receipts.append(_public_receipt(receipt))
    return sorted(receipts, key=lambda item: item["updated_at"])[-32:]


def _public_receipt(receipt: dict) -> dict:
    return {key: receipt[key] for key in ("session_id", "recovery_id", "status", "updated_at")}


def _retained_path(receipt: dict) -> Path:
    return lastwords_dir() / "retained" / f"{receipt['recovery_id']}.json"


def _retain_source(snap: dict, receipt: dict) -> None:
    with _WRITE_LOCK:
        path = _retained_path(receipt)
        if not path.exists():
            stored = _read_object(_path(snap["session_id"])) if _same_snapshot(snap) else None
            _write_atomic(path, stored or snap)


async def _finish_recovery(snap: dict, outcome: str, diagnostic: str = "") -> bool:
    receipt = _save_receipt(snap, outcome, diagnostic=diagnostic)
    retained = _retained_path(receipt)
    if outcome == "failed":
        # The attempt's WAL may have replaced the source and then been cleaned
        # by the turn itself. Keep the original even when another turn owns WAL.
        with _WRITE_LOCK:
            original = _read_object(retained)
            live = _read_object(_path(snap["session_id"]))
            if original and (live is None or _same_snapshot(snap)
                             or live.get("turn_id") == receipt.get("resume_turn_id")):
                _write_atomic(_path(snap["session_id"]), {
                    **original, "failed_recovery_id": receipt["recovery_id"],
                })
    elif outcome != "awaiting_input":
        _drop_candidate(snap)
        _drop(retained)
    await _publish_receipt(receipt)
    return outcome == "completed"


async def _publish_receipt(receipt: dict) -> None:
    from . import server_shared as shared

    event = ("runtime.lastwords_restored" if receipt["status"] in ("completed", "notified")
             else "runtime.lastwords_status")
    try:
        await shared._push_global_event(event, _public_receipt(receipt))
    except Exception:  # noqa: BLE001 — REST can rehydrate the durable receipt
        _log.exception("lastwords_receipt_broadcast_failed session=%s", receipt["session_id"])


def _pending_payload(snap: dict) -> dict:
    head = str(snap.get("user_request_head") or "")[:160]
    return {
        "session_id": snap["session_id"],
        "recovery_id": snap.get("recovery_id"),
        "head": head,
        "user_request_head": head,
        "reason": snap.get("reason", ""),
        "remote": bool(snap.get("remote")),
        "uncertain": bool(snap.get("uncertain")),
        "bg_running": len(snap.get("bg_tasks") or []),
        "bg_interrupted": len(snap.get("bg_interrupted") or []),
        "bg_interrupted_ids": list(snap.get("bg_interrupted") or []),
        "tool_calls": (snap.get("effort") or {}).get("tool_calls", 0),
        "elapsed_s": _elapsed(snap),
        "pending_at": float(snap.get("pending_at") or 0),
        "updated_at": float(snap.get("updated_at") or 0),
    }


def _parked(session: dict) -> bool:
    saver = getattr(session.get("graph"), "checkpointer", None)
    get_pending = getattr(saver, "get_pending_interrupt", None)
    return bool(get_pending and get_pending({"configurable": {"thread_id": session["session_id"]}}))


def awaiting_recovery_snapshot(session_id: str) -> dict | None:
    snap = _read_object(_path(session_id))
    receipt = _receipt_for_snapshot(snap) if snap else None
    if snap and receipt and receipt["status"] == "awaiting_input":
        return {**snap, "resume_turn_id": receipt.get("resume_turn_id")}
    return None


async def finish_awaiting_recovery(snap: dict, outcome: str) -> None:
    try:
        await _finish_recovery(snap, outcome, "execution_failed" if outcome == "failed" else "")
    except Exception:  # noqa: BLE001 — the normal interrupt resume has already settled
        _log.exception("lastwords_parked_receipt_failed session=%s", snap.get("session_id"))


def _legacy_snapshot_superseded(snap: dict) -> bool:
    """Older builds could leave a WAL behind after the session last finished."""
    if snap.get("registered_turn_id"):
        return False
    from .session_meta import _find_meta

    found = _find_meta(snap["session_id"])
    return bool(found and float(found[0].get("last_finished") or 0) >= float(snap.get("ts") or 0) + 1)
