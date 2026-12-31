"""轻量计数路径 ``GET /api/tasks/counts`` —— 常驻徽标的六源计数。

与 ``tasks_overview`` 的分工（2026-11-21 性能修复）：

* ``/api/tasks/overview``：完整枚举（句柄 + 标题 join + 进度 detail），面板
  打开时按 30s 轮询走这里——它要做 ``_find_meta`` 逐句柄扫索引和
  ``list_runs``/``all_active_plans`` 全历史 JSON 解析，属于「打开面板才付」
  的成本；
* ``/api/tasks/counts``：右栏「运行」tab 徽标常驻
  轮询复用磁盘计数快照。内部写入提交后登记路径，下一次读取更新变更文件。
  冷启动和每五分钟的首次请求扫描目录，校准进程外写入。内存源始终实时读取。

事件循环纪律：端点是 async；一切磁盘 I/O（schedule config、四类索引刷新）
在 ``asyncio.to_thread`` 里跑，徽标轮询不再阻塞并发请求与 WS 帧。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from anyio.lowlevel import RunVar
from fastapi import APIRouter

from .. import paths, schedule_store, server_shared, task_count_changes
from ..goals import store as goal_store
from ..plans import store as plan_store
from ..workflows import store as wf_store

router = APIRouter()

# 解析入口做了一层间接（``_loads``）而非直呼 ``json.loads``：单测靠 monkeypatch
# 这个名字统计「本轮刷新真实发生了几次 JSON 解析」，验证增量索引不重解析未变
# 文件（读取次数回归钉）。全局 json.loads 不能 patch——FastAPI 自己也用。
_loads = json.loads


class _PerFileIndex:
    """Full reconciliation prunes vanished files. Deltas touch only committed paths."""

    def __init__(self, parse: Callable[[Path, str], Any]) -> None:
        self._parse = parse
        self._entries: dict[Path, tuple[tuple[int, ...], Any]] = {}

    def refresh(self, files: Iterable[Path], *, full: bool) -> None:
        paths_seen = set(files)
        if full:
            for stale in self._entries.keys() - paths_seen:
                del self._entries[stale]
        for p in paths_seen:
            try:
                st = p.stat()
                sig = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                hit = self._entries.get(p)
                if full and hit and hit[0] == sig:
                    continue
                value = self._parse(p, p.read_text(encoding="utf-8"))
            except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
                self._entries.pop(p, None)
                continue
            except ValueError:
                value = None  # Bad JSON is skipped, just like overview.
            self._entries[p] = (sig, value)

    def values(self):
        return (value for _, value in self._entries.values())

    def clear(self) -> None:
        """重启重建语义的测试入口：清空后下一次 refresh 即冷启动全量解析。"""
        self._entries.clear()


# ---- 文件枚举（与 overview 侧各 store 的扫描范围逐一对齐） ------------------


def _children(path: Path, *, dirs: bool = False) -> list[Path]:
    # glob suppresses permission/I/O errors, which would publish a partial count.
    try:
        with os.scandir(path) as entries:
            return [
                Path(e.path) for e in entries if (e.is_dir() if dirs else e.name.endswith(".json"))
            ]
    except (FileNotFoundError, NotADirectoryError):
        return []


def _run_files() -> list[Path]:
    return _children(wf_store._runs_dir())


def _projects() -> list[Path]:
    return _children(plan_store._projects_root(), dirs=True)


def _plan_files() -> list[Path]:
    return [
        p
        for project in _projects()
        for session in _children(project / "sessions", dirs=True)
        for p in _children(session / "plans")
    ]


def _session_index_files() -> list[Path]:
    return [project / "sessions" / "_index.json" for project in _projects()]


def _goal_files() -> list[Path]:
    return [project / "goals.json" for project in _projects()]


# ---- 四类索引（模块级单例；进程生命周期 = 缓存生命周期） --------------------


def _parse_run(_p: Path, text: str) -> int:
    # list_runs(status="running") 的过滤字段：顶层 "status" == "running"。
    data = _loads(text)
    return 1 if isinstance(data, dict) and data.get("status") == "running" else 0


def _parse_plan(p: Path, text: str) -> tuple[str, bool]:
    # 返回 (session_id, is_open)；is_open 口径 = PLAN_OPEN（active/pending_confirm）。
    # session_id 以 JSON 字段为准（create_plan 落盘），缺省回退目录名
    # （.../sessions/<sid>/plans/<plan_id>.json）——与 all_active_plans 的
    # sdir.name 同源。
    data = _loads(text)
    if not isinstance(data, dict):
        return ("", False)
    sid = str(data.get("session_id") or p.parent.parent.name)
    return (sid, data.get("status") in plan_store.PLAN_OPEN)


def _parse_session_ids(_p: Path, text: str) -> frozenset[str]:
    data = _loads(text)
    if not isinstance(data, list):
        return frozenset()
    return frozenset(str(m.get("id")) for m in data if isinstance(m, dict) and m.get("id"))


def _parse_goal(_p: Path, text: str) -> int:
    # list_goals(slug) → 只数 STATUS_ACTIVE（与 overview._collect_goals 同口径）。
    data = _loads(text)
    if not isinstance(data, dict):
        return 0
    return sum(
        1
        for g in data.values()
        if isinstance(g, dict) and g.get("status") == goal_store.STATUS_ACTIVE
    )


_RUN_IDX = _PerFileIndex(_parse_run)
_PLAN_IDX = _PerFileIndex(_parse_plan)
_SESSION_IDX = _PerFileIndex(_parse_session_ids)
_GOAL_IDX = _PerFileIndex(_parse_goal)


def reset_counts_cache_for_tests() -> None:
    """模拟重启：清空全部增量索引（仅测试调用）。"""
    global _snapshot, _home
    with _INDEX_LOCK:
        _snapshot = _home = None
        task_count_changes.invalidate()
        for idx in (_RUN_IDX, _PLAN_IDX, _SESSION_IDX, _GOAL_IDX):
            idx.clear()


# ---- 计数器 -----------------------------------------------------------------


def _count_turns() -> int:
    """内存快照（事件循环上读，无磁盘）：running ∪ parked，同会话去重——
    overview._collect_turns 的 seen 去重 + parked 覆盖语义在计数上就是
    集合并集的大小。"""
    return len(set(server_shared._RUNNING_TURNS) | set(server_shared._PENDING_RESUME))


def _count_phases(total: int, scheduled: int, waiting: int) -> dict[str, int]:
    """三档分类计数（2026-11-21，与 overview 的 handle.phase 同口径）的
    O(1) 推导，零额外 I/O：

    * waiting = ``|_PENDING_RESUME|``——overview 侧每个 parked sid 恰好产出
      一个 phase=waiting 的句柄（并集去重保证同 sid 只出现一次）；
    * running = total − waiting − scheduled——waiting 只出自 turns 组、
      scheduled 只出自 schedule 组，其余五组与 running turn 全是 running；
    * scheduled 即 scheduled 组计数（磁盘源已有）。

    ``total`` 传六组合计（含 scheduled 自己），不是 turns 单组计数。
    """
    return {
        "running": max(0, total - waiting - scheduled),
        "waiting": waiting,
        "scheduled": scheduled,
    }


def _count_delegations() -> int:
    """内存快照：in-flight 真源 _ACTIVE_DELEGATIONS，proc=None 的并发闸预占槽
    不算（overview._collect_delegations 同口径）。"""
    from ..tools.external_agent import _ACTIVE_DELEGATIONS, _ACTIVE_LOCK

    with _ACTIVE_LOCK:
        return sum(1 for e in _ACTIVE_DELEGATIONS.values() if e.get("proc") is not None)


_INDEX_LOCK = threading.Lock()
_RECONCILE_SECONDS = 300
_home: Path | None = None
_snapshot: dict[str, int] | None = None
_deadline = 0.0


def _count_scheduled() -> int:
    cfg = schedule_store.load_config(strict_io=True)
    if not cfg.get("enabled", True):
        return 0
    return sum(1 for task in cfg.get("tasks") or [] if task.get("enabled"))


def _collect_disk_counts() -> dict[str, int]:
    """One worker refreshes, queued readers reuse its snapshot unless a write intervened."""
    global _snapshot, _deadline, _home
    with _INDEX_LOCK:
        home = paths.home()
        changes = task_count_changes.take()
        full = (
            changes is None or home != _home or time.monotonic() >= _deadline or _snapshot is None
        )
        if not full and not changes:
            return _snapshot.copy()
        try:
            result = _refresh_disk_counts(None if full else changes)
        except OSError:
            task_count_changes.invalidate()
            if home != _home or _snapshot is None:
                raise
            logging.getLogger(__name__).warning(
                "task count refresh failed, using previous snapshot", exc_info=True
            )
            return _snapshot.copy()
        except Exception:
            task_count_changes.invalidate()
            raise
        _snapshot = result
        _home = home
        if full:
            _deadline = time.monotonic() + _RECONCILE_SECONDS
        return result.copy()


def _refresh_disk_counts(changes: dict | None) -> dict[str, int]:
    full = changes is None
    dirty = changes or {}
    result = dict(_snapshot or {})
    if full or "scheduled" in dirty:
        result["scheduled"] = _count_scheduled()
    for name, idx, discover in (
        ("sessions", _SESSION_IDX, _session_index_files),
        ("plans", _PLAN_IDX, _plan_files),
        ("runs", _RUN_IDX, _run_files),
        ("goals", _GOAL_IDX, _goal_files),
    ):
        if full or name in dirty:
            idx.refresh(discover() if full else dirty[name], full=full)
            if name in ("runs", "goals"):
                result[name] = sum(v for v in idx.values() if isinstance(v, int))
    if full or "sessions" in dirty or "plans" in dirty:
        session_ids = frozenset().union(
            *(v for v in _SESSION_IDX.values() if isinstance(v, frozenset))
        )
        result["subagents"] = sum(
            1 for v in _PLAN_IDX.values() if isinstance(v, tuple) and v[1] and v[0] in session_ids
        )
    return result


def reconcile_overview(version: int, counts: dict) -> None:
    """Use the panel's existing enumeration to detect external changes early."""
    snapshot = _snapshot  # published by replacement, never mutated
    if snapshot and any(counts.get(name) != value for name, value in snapshot.items()):
        task_count_changes.reconcile_if_clean(version)


_inflight = RunVar[tuple[int, asyncio.Task]]("task_counts_refresh")


async def _shared_counts() -> dict[str, int]:
    # Avoid tying up a worker per window. Never join a read started before
    # the latest write, and don't let one cancelled request cancel the others.
    generation = task_count_changes.generation()
    current = _inflight.get(None)
    if current is None or current[0] != generation or current[1].done():
        task = asyncio.create_task(asyncio.to_thread(_collect_disk_counts))
        _inflight.set((generation, task))
    else:
        task = current[1]
    return await asyncio.shield(task)


@router.get("/api/tasks/counts")
async def tasks_counts() -> dict:
    """六源计数（``counts`` 形状与 ``/api/tasks/overview`` 的 ``counts`` 一致）。

    内存源（turns/delegations）在事件循环上快照；磁盘源（scheduled/subagents/
    runs/goals）丢线程池——徽标 30s 轮询 never blocks the loop。
    """
    disk = await _shared_counts()
    turns = _count_turns()
    waiting = len(server_shared._PENDING_RESUME)
    delegations = _count_delegations()
    counts: dict[str, Any] = {
        "turns": turns,
        "scheduled": disk["scheduled"],
        "subagents": disk["subagents"],
        "runs": disk["runs"],
        "goals": disk["goals"],
        "delegations": delegations,
    }
    counts["total"] = sum(counts.values())
    counts["phases"] = _count_phases(counts["total"], disk["scheduled"], waiting)
    return {"ok": True, "counts": counts}
