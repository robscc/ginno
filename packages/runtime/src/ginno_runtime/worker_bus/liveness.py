"""Worker 花名册的活性回收（2026-12-20）：定期检查、重启扫描、刷新/清理契约。

事故形状：worker registry 的 ``project_status`` 以 ``_RUNNING_TURNS`` /
``_MANAGED_TURNS`` 的**成员资格**投影 ``working``；执行器（turn 任务 / 委托
CLI 子进程）退出后登记若未摘（泄漏），花名册永远「working」，而 badge /
闸门 / ``/api/running`` 走的 ``running_turn_alive`` 早就判死并 heal。
runtime 重启后内存表为空，只剩 meta 可凭——此前没有任何扫描把「退出时
仍在跑、无法确认完成」的 worker 标出来。

本模块是注册表的**唯一写手**（投影在 ``registry``，活性判定在
``server_shared.worker_live``）：

* :func:`sweep_workers` — 定期检查（startup ``worker_watch`` 每 30s）：
  活的刷新心跳（内存 + 节流落盘 ``last_hb``）；登记在但执行器已退出的
  回收登记并**强制终态**——subagent 走完成闸门（checkpoint 有终稿 → done
  并回传父级；无终稿 → failed 点名「执行器已退出」），delegation 的 CLI
  子进程已死 → error；无终态语义的 scheduled / team-member 只持久化
  ``worker_stale`` 标记。
* :func:`reconcile_worker_registry` — 重启扫描（startup
  ``worker_registry_reconcile``，排在既有 subagent / delegation 对账之后）：
  内存表为空，凭 meta 兜底；``last_hb > last_finished`` 判定「退出时仍在
  跑」→ 标 stale；终态行上的旧标记清掉。
* :func:`clear_stale_workers` — 清理契约（``POST /api/workers/clear``）：
  指定 worker 或全部 stale → 强制终态 / 清标记；活着的拒绝。

``stale`` 只给「无心跳 / 重启后无法确认完成」的 task-typed worker；
main 会话无终态语义，不参与标记（投影忽略其标记）。持久化全部复用
session_meta 的 ``_index.json``（``touch=False`` 不改侧栏排序）。
"""

from __future__ import annotations

import os
import time
from typing import Any

from .. import paths
from ..lang import t
from ..server_shared import (
    _MANAGED_TURNS,
    _RUNNING_TURNS,
    _WORKER_HB,
    _log,
    forget_worker_hb,
    heal_stale_running_turn,
    worker_hb_age,
    worker_hb_touch,
    worker_live,
)
from ..session_meta import (
    _IDX_LOCK,
    _find_meta,
    _session_meta_list,
    _session_meta_patch,
    _write_index,
)
from .registry import (
    HB_META_KEY,
    STALE,
    STALE_META_KEY,
    TASK_TYPES,
    TERMINAL_PROJECTED,
    _mtype,
    _stale_marker_active,
    list_worker_rows,
    project_status,
)

#: 定期检查间隔（startup ``worker_watch`` 轮询）。
WORKER_SWEEP_S = 30.0
#: ``last_hb`` 落盘节流：活 worker 至多每分钟写一次索引。
HB_PERSIST_MIN_S = 60.0
#: 重启扫描认定「退出时仍在跑」的心跳上限——更旧的 last_hb 是历史残留。
RESTART_STALE_MAX_AGE_S = 7 * 86400.0

_EXECUTOR_GONE = "executor_gone"
_RESTART = "restart"


# --------------------------------------------------------------------------- #
# meta 小工具（_session_meta_patch 跳过 None 值，删键只能整表重写）
# --------------------------------------------------------------------------- #

def _meta_pop(slug: str, sid: str, *keys: str) -> bool:
    """Remove keys from one meta row (same lock + atomic write as every patch)."""
    with _IDX_LOCK:
        items = _session_meta_list(slug)
        target = next((m for m in items if m.get("id") == sid), None)
        if target is None or not any(k in target for k in keys):
            return False
        for k in keys:
            target.pop(k, None)
        _write_index(slug, items)
        return True


def _sync_readonly(meta: dict) -> bool:
    from ..session_relations import sync_readonly

    return sync_readonly(meta)


def _pid_alive(pid: Any) -> bool | None:
    """``os.kill(pid, 0)`` probe: True alive / False gone / None unknown
    (no pid, or an OSError that is neither)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # another user's process: exists
    except OSError:
        return None
    return True


def _stale_info(reason: str, now: float, meta: dict, turn_id: str = "") -> dict:
    info: dict[str, Any] = {"reason": reason, "at": float(now)}
    hb = meta.get(HB_META_KEY)
    if isinstance(hb, (int, float)):
        info["last_hb"] = float(hb)
    if turn_id:
        info["turn_id"] = turn_id
    return info


def _in_flight_at_exit(meta: dict, now: float) -> bool:
    """Persisted evidence that the worker was RUNNING when the previous
    process died: a heartbeat newer than the last completion, and not so old
    that it is merely a pre-existing row the sweep never got to clear."""
    hb = meta.get(HB_META_KEY)
    if isinstance(hb, bool) or not isinstance(hb, (int, float)):
        return False
    if now - float(hb) > RESTART_STALE_MAX_AGE_S:
        return False
    try:
        finished = float(meta.get("last_finished") or 0)
    except (TypeError, ValueError):
        finished = 0.0
    return float(hb) > finished


# --------------------------------------------------------------------------- #
# 活 worker：心跳刷新（内存 + 节流落盘）
# --------------------------------------------------------------------------- #

def _persist_alive(sid: str, now: float) -> None:
    found = _find_meta(sid)
    if not found or _sync_readonly(found[0]):
        return
    meta, slug = found
    hb = meta.get(HB_META_KEY)
    if not isinstance(hb, (int, float)) or now - float(hb) >= HB_PERSIST_MIN_S:
        _session_meta_patch(slug, sid, {HB_META_KEY: now}, touch=False)
    if isinstance(meta.get(STALE_META_KEY), dict):
        _meta_pop(slug, sid, STALE_META_KEY)  # alive now → the marker is obsolete


# --------------------------------------------------------------------------- #
# 强制终态
# --------------------------------------------------------------------------- #

async def _settle_subagent_via_gate(slug: str, sid: str, *, turn_id: str, now: float) -> str:
    """Run the real completion gate for a subagent whose executor is gone.

    A final report in the checkpoint means the turn DID finish and only the
    registration leaked → the gate finalizes ``done`` and injects the report
    into the parent exactly as a normal settle would. No report → the turn
    died mid-work: record ``last_error`` for the turn and settle ``failed``.
    """
    from .. import subagent_scheduler as sched

    report = ""
    try:
        report = str(await sched._final_report_text(slug, sid) or "").strip()
    except Exception:  # noqa: BLE001 — 读不到 checkpoint 按无终稿处理
        _log.exception("worker_final_report_read_failed session=%s", sid)
    turn_failed = not report
    if turn_failed:
        _session_meta_patch(slug, sid, {
            "last_error": {
                "turn_id": turn_id,
                "at": now,
                "message": t(
                    "Worker executor exited before the turn settled (no final "
                    "report in the checkpoint); finalized by the worker registry.",
                    "执行器在回合收口前已退出（checkpoint 无终稿）；由 worker 花名册强制收口。",
                ),
            },
        })
    try:
        await sched.on_turn_settled(sid, None, turn_id, turn_failed=turn_failed)
    except Exception:  # noqa: BLE001 — 终态写入失败不炸检查循环
        _log.exception("worker_force_settle_failed session=%s", sid)
        return ""
    found = _find_meta(sid)
    return str(((found[0].get("subagent") or {}).get("status") or "")) if found else ""


def _settle_delegation(slug: str, sid: str, meta: dict, *, now: float, reason: str) -> None:
    """Child CLI process gone (or runtime restarted past it): the coroutine
    that would have recorded its result died with the previous process, so
    ``stop_reason`` can never flip by itself — finalize ``error`` + transcript
    note (same shape as ``reconcile_running_delegations``)."""
    _session_meta_patch(slug, sid, {"stop_reason": "error"})
    alive = _pid_alive(meta.get("pid"))
    note = (
        "[error] delegation interrupted: the external agent process exited "
        "before its result was recorded"
        + (" (runtime restarted while it was running)" if reason == _RESTART else "")
        + (f"; stale pid {meta.get('pid')} is still alive but unowned" if alive else "")
        + ". Finalized by the worker registry."
    )
    try:
        from ..delegation_sessions import _append_interrupt_note

        _append_interrupt_note(slug, sid, note)
    except Exception:  # noqa: BLE001
        _log.exception("worker_delegation_note_failed session=%s", sid)
    _log.warning(
        "worker_delegation_forced_error session=%s reason=%s pid=%s pid_alive=%s",
        sid, reason, meta.get("pid"), alive,
    )


async def _settle_dead_worker(
    sid: str,
    meta: dict,
    slug: str,
    *,
    reason: str,
    now: float,
    turn_id: str = "",
    mark: bool = True,
) -> str | None:
    """Force the terminal state of a worker whose executor is gone.

    Returns the resulting status (``done`` / ``failed`` / ``stopped`` for
    subagents, ``error`` for delegations), ``stale`` when only the marker
    could be written (no terminal semantics), ``cleared`` when a marker was
    removed, or ``None`` when nothing applied (terminal already / parked /
    child process still alive / readonly / main)."""
    if _sync_readonly(meta):
        return None
    mtype = _mtype(meta)
    if mtype == "subagent":
        sa = meta.get("subagent") or {}
        if str(sa.get("status") or "") in TERMINAL_PROJECTED:
            _meta_pop(slug, sid, STALE_META_KEY)
            return None
        from ..server_shared import _PENDING_RESUME

        if sid in _PENDING_RESUME:
            return None  # parked at an interrupt: its resume machinery owns it
        status = await _settle_subagent_via_gate(slug, sid, turn_id=turn_id, now=now)
        _meta_pop(slug, sid, STALE_META_KEY)  # terminal written → marker obsolete
        if status in TERMINAL_PROJECTED:
            _log.info("worker_forced_terminal session=%s status=%s reason=%s", sid, status, reason)
            return status
        _log.info("worker_force_settle_nonterminal session=%s status=%s", sid, status)
        return None
    if mtype == "delegation":
        if str(meta.get("stop_reason") or "") != "running":
            _meta_pop(slug, sid, STALE_META_KEY)
            return None
        if reason != _RESTART and _pid_alive(meta.get("pid")) is True:
            return None  # the child process is alive; its own coroutine may still land
        _settle_delegation(slug, sid, meta, now=now, reason=reason)
        return "error"
    if mtype not in TASK_TYPES:
        return None  # main: no terminal semantics, never stale-marked
    # scheduled / team-member: no terminal meta — the stale marker IS the state
    if not mark:
        return "cleared" if _meta_pop(slug, sid, STALE_META_KEY) else None
    if not _stale_marker_active(meta):
        _session_meta_patch(
            slug, sid, {STALE_META_KEY: _stale_info(reason, now, meta, turn_id)}, touch=False
        )
        _log.warning(
            "worker_stale_marked session=%s type=%s reason=%s last_hb=%s",
            sid, mtype, reason, meta.get(HB_META_KEY),
        )
    return STALE


def _release_registration(sid: str, *, now: float) -> str:
    """Pop a leaked registration (RUNNING/AT/CTX via the shared heal, which
    also warns) + its managed marker + heartbeat. Returns the leaked turn id."""
    turn_id = str(_RUNNING_TURNS.get(sid) or _MANAGED_TURNS.get(sid) or "")
    age = worker_hb_age(sid, now)
    if sid in _RUNNING_TURNS:
        heal_stale_running_turn(sid, age if age is not None else 0.0, via="registry")
    if _MANAGED_TURNS.get(sid) in (None, turn_id):
        _MANAGED_TURNS.pop(sid, None)
    forget_worker_hb(sid)
    return turn_id


# --------------------------------------------------------------------------- #
# 定期检查
# --------------------------------------------------------------------------- #

async def _sweep_delegations(now: float, res: dict[str, int]) -> None:
    """Delegations never register in _RUNNING_TURNS (they run as a tool-side
    background job), so their liveness is the child CLI pid."""
    for p in paths.home().glob("projects/*/sessions/_index.json"):
        slug = p.parent.parent.name
        for m in _session_meta_list(slug):
            if _mtype(m) != "delegation" or str(m.get("stop_reason") or "") != "running":
                continue
            sid = str(m.get("id") or "")
            if _pid_alive(m.get("pid")) is True:
                _persist_alive(sid, now)
                continue
            if await _settle_dead_worker(sid, m, slug, reason=_EXECUTOR_GONE, now=now) is not None:
                res["forced"] += 1


async def sweep_workers(now: float | None = None) -> dict[str, int]:
    """One liveness pass over every registered worker (``{checked, alive,
    stale, forced}``; ``forced`` ≤ ``stale`` = dead registrations that reached
    a terminal state). Never raises per worker; safe to call from the API."""
    now = time.time() if now is None else float(now)
    res = {"checked": 0, "alive": 0, "stale": 0, "forced": 0}
    sids = list(_RUNNING_TURNS) + [s for s in _MANAGED_TURNS if s not in _RUNNING_TURNS]
    for sid in sids:
        res["checked"] += 1
        if worker_live(sid, now):
            res["alive"] += 1
            worker_hb_touch(sid, now)
            _persist_alive(sid, now)
            continue
        turn_id = _release_registration(sid, now=now)
        res["stale"] += 1
        found = _find_meta(sid)
        if not found:
            _log.warning("worker_stale_no_meta session=%s turn=%s", sid, turn_id)
            continue
        try:
            outcome = await _settle_dead_worker(
                sid, found[0], found[1], reason=_EXECUTOR_GONE, now=now, turn_id=turn_id,
            )
        except Exception:  # noqa: BLE001
            _log.exception("worker_sweep_settle_failed session=%s", sid)
            continue
        if outcome in TERMINAL_PROJECTED or outcome == "error":
            res["forced"] += 1
    # Heartbeats of unregistered sessions have no reader (age is only consulted
    # for registered workers) — drop them so the table tracks live turns only.
    for sid in list(_WORKER_HB):
        if sid not in _RUNNING_TURNS and sid not in _MANAGED_TURNS:
            forget_worker_hb(sid)
    try:
        await _sweep_delegations(now, res)
    except Exception:  # noqa: BLE001
        _log.exception("worker_sweep_delegations_failed")
    if res["stale"]:
        _log.info(
            "worker_sweep checked=%d alive=%d stale=%d forced=%d",
            res["checked"], res["alive"], res["stale"], res["forced"],
        )
    return res


# --------------------------------------------------------------------------- #
# 重启扫描
# --------------------------------------------------------------------------- #

def _reserved_for_recovery(sid: str) -> bool:
    """lastwords left a durable dispatch for this subagent: the recovery
    task (2s after startup) is about to revive it — not stale."""
    try:
        from ..subagent_scheduler.task_recovery import _path

        return _path(sid).exists()
    except Exception:  # noqa: BLE001
        return False


def reconcile_worker_registry(now: float | None = None) -> dict[str, int]:
    """Startup scan (``{scanned, stale, forced, cleared}``). Runs after the
    subagent / delegation reconciles, so normally only their leftovers and
    the heartbeat-backed scheduled / team-member rows remain. Sync + meta
    writes only: no gate, no wake turn at boot."""
    from ..subagent_scheduler import LIVE_STATUSES, settle_orphan_meta

    now = time.time() if now is None else float(now)
    res = {"scanned": 0, "stale": 0, "forced": 0, "cleared": 0}
    for p in paths.home().glob("projects/*/sessions/_index.json"):
        slug = p.parent.parent.name
        for m in _session_meta_list(slug):
            mtype = _mtype(m)
            if mtype not in TASK_TYPES or _sync_readonly(m):
                continue
            sid = str(m.get("id") or "")
            res["scanned"] += 1
            if project_status(sid, m, now=now) in TERMINAL_PROJECTED or worker_live(sid, now):
                if isinstance(m.get(STALE_META_KEY), dict) and _meta_pop(slug, sid, STALE_META_KEY):
                    res["cleared"] += 1
                continue
            if mtype == "subagent":
                sa = m.get("subagent") or {}
                if str(sa.get("status") or "") in LIVE_STATUSES and not _reserved_for_recovery(sid):
                    # reconcile_orphan_subagents normally got here; backstop for its
                    # failure — same quiet "stopped" semantics, no wake turn.
                    if settle_orphan_meta(slug, m):
                        res["forced"] += 1
                continue
            if mtype == "delegation":
                if str(m.get("stop_reason") or "") == "running":
                    _settle_delegation(slug, sid, m, now=now, reason=_RESTART)
                    res["forced"] += 1
                continue
            # scheduled / team-member: no terminal meta — a heartbeat newer
            # than the last completion proves "was running when we died".
            if _stale_marker_active(m):
                res["stale"] += 1
            elif _in_flight_at_exit(m, now):
                _session_meta_patch(slug, sid, {STALE_META_KEY: _stale_info(_RESTART, now, m)}, touch=False)
                _log.warning(
                    "worker_stale_marked session=%s type=%s reason=restart last_hb=%s",
                    sid, mtype, m.get(HB_META_KEY),
                )
                res["stale"] += 1
    if res["stale"] or res["forced"] or res["cleared"]:
        _log.info(
            "worker_registry_reconciled scanned=%d stale=%d forced=%d cleared=%d",
            res["scanned"], res["stale"], res["forced"], res["cleared"],
        )
    return res


# --------------------------------------------------------------------------- #
# 刷新 / 清理契约（api/workers.py；P2 任务中心 / 作战室复用同一函数）
# --------------------------------------------------------------------------- #

async def refresh_workers(now: float | None = None) -> dict[str, Any]:
    """``POST /api/workers/refresh``：立即跑一次定期检查，回花名册快照。"""
    result = await sweep_workers(now=now)
    return {"ok": True, **result, "rows": list_worker_rows(limit=50)}


async def clear_stale_workers(session_id: str | None = None, now: float | None = None) -> dict:
    """``POST /api/workers/clear``：指定 worker（或全部当前 stale）→
    强制终态 / 清标记。活着的、不存在的、非 stale 的进 ``failed``。"""
    now = time.time() if now is None else float(now)
    if session_id:
        targets = [session_id]
    else:
        targets = [r["session_id"] for r in list_worker_rows(limit=50, status_filter=STALE)]
    cleared: list[str] = []
    failed: list[dict] = []
    for sid in targets:
        found = _find_meta(sid)
        if not found:
            failed.append({"session_id": sid, "error": "missing"})
            continue
        meta, slug = found
        st = project_status(sid, meta, now=now)
        if st != STALE:
            failed.append({"session_id": sid, "error": "not stale", "status": st})
            continue
        turn_id = ""
        if sid in _RUNNING_TURNS or sid in _MANAGED_TURNS:
            turn_id = _release_registration(sid, now=now)
        marker = meta.get(STALE_META_KEY)
        reason = str(marker.get("reason") or _RESTART) if isinstance(marker, dict) else _EXECUTOR_GONE
        try:
            outcome = await _settle_dead_worker(
                sid, meta, slug, reason=reason, now=now, turn_id=turn_id, mark=False,
            )
        except Exception as exc:  # noqa: BLE001
            _log.exception("worker_clear_failed session=%s", sid)
            failed.append({"session_id": sid, "error": str(exc)})
            continue
        cleared.append(sid)
        _log.info("worker_cleared session=%s outcome=%s", sid, outcome)
    return {"ok": True, "cleared": cleared, "failed": failed}
