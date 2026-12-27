"""任务中心：已完成子代理的分页查询 + 批量归档 / 撤销 + 归档策略状态。

原 ``api/tasks_overview.py`` 的「运行中任务总览」半（六源只读聚合 + 统一停止
门面）已拆至 :mod:`ginno_runtime.api.tasks_overview_handles`（纯结构搬移，无
行为变更）；本模块保留 P2 任务中心的子代理归档半（语义注释见下方原注释块）。
总览端点仍挂在 ``api.tasks_overview.router`` 上：路由在 router 建立时先并入
（总览 → 子代理归档，与原文件顺序一致），历史命名空间经 re-export 保持可用。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections import Counter, OrderedDict
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from .. import paths, settings_store
from ..plans import store as plan_store
from ..session_meta import _session_meta_list, _session_meta_update_all
from . import tasks_overview_handles as _handles
from .tasks_overview_handles import (  # noqa: F401  (re-export of the historical namespace)
    HANDLE_PHASES,
    PHASE_RUNNING,
    PHASE_SCHEDULED,
    PHASE_WAITING,
    StopRequest,
    _PARKED_FALLBACK_HINT,
    _PARKED_HINTS,
    _WEEKDAYS_ZH,
    _collect_delegations,
    _collect_goals,
    _collect_overview,
    _collect_runs,
    _collect_scheduled,
    _collect_subagents,
    _goal_progress_label,
    _schedule_label,
    _session_title,
    _snapshot_delegations,
    _snapshot_turns,
    _turn_handle,
    _usage_counter,
    tasks_overview,
    tasks_overview_stop,
)

router = APIRouter()
# 总览端点先并入（原文件顺序：总览 → 子代理归档），再由下方装饰器追加子代理
# 归档端点。这里用 ``routes.extend`` 而不是 ``include_router``：FastAPI 0.139
# 的 include_router 延迟成 ``_IncludedRouter`` 占位对象，``router.routes`` 不再
# 是扁平的 APIRoute 列表，而 OpenAPI 契约测试按 ``router.routes`` 做归属切片。
router.routes.extend(_handles.router.routes)

# ===========================================================================
# P2 任务中心：已完成子代理（分页查询 + 批量归档 / 撤销 + 归档策略只读状态）
# ---------------------------------------------------------------------------
#
# * 产品语义：任务中心「已完成」列表只做**视图元数据**层面的归档——把子代理
# 从默认列表里收起；结果（result_summary）、会话 jsonl、checkpoint、产物
# 一律不动、不读、不删。
#
# * 真源：会话索引（``projects/<slug>/sessions/_index.json``）里 ``type ==
# "subagent"`` 的行；归档标记写在该行 ``subagent`` 字典内（``archived_at`` /
# ``archived_by`` / ``archive_request_id``）。不用会话级 ``archived`` 旗标
# ——那是侧栏归档（maintenance 自动归档规则按它判定），两者互不影响。
# ``gate._finalize_subagent`` 回写时是「拷贝既有 subagent 字典再改键」，
# 归档标记不会被后续回写冲掉。
#
# * 状态词汇：持久化只有 ``done | failed | stopped``（无 cancelled 独立态，
# 服务端不猜测）；对外映射 ``done → success``，``failed``/``stopped`` 原样；
# 过滤词 ``cancelled`` 是 ``stopped`` 的别名，``done`` 亦可直接用。
#
# * 完成时间：``subagent.completed_at``（若将来写入）> 清单条目 ``settled_at``
# （``plans.store.child_settlement_index``）> 会话 ``updated``（近似值，
# ``completed_at_source`` 标明来源，前端可据此降级显示精度）。
#
# * 归档二次校验：快照校验给 skipped reason；真正落盘走
# ``_session_meta_update_all`` 的读-改-写事务，回调里对着**最新索引行**
# 再校验一次（终态 ∧ 未归档）——校验与写之间没有窗口。非终态
# （running/waiting/pending/未知）、有存活后代子代理的，一律 skipped。
#
# * 幂等：``request_id`` 相同且 ``session_ids`` 相同 → 原样重放首次响应
# （附 ``idempotent_replay: true``）；同 id 不同 ids → 409。无 request_id
# 时靠 ``already_archived`` 兜底——跨窗口重复归档同一子代理不会报错也不会
# 重复写。撤销令牌一次性、默认 8 秒有效；撤销只还原「时间戳仍等于本批
# 写入值」的行，已被别的窗口重新归档的不动（``rearchived``）。
# ===========================================================================

_log = logging.getLogger("ginno.api.tasks.subagents")

SUBAGENT_TERMINAL = ("done", "failed", "stopped")  # ≡ subagent_scheduler.TERMINAL_STATUSES（测试钉住）
SUBAGENT_STATUS_PATTERN = r"^(success|failed|cancelled|stopped|done)$"
SUBAGENT_ORIGIN_PATTERN = r"^(agent|member|team|system|unknown)$"
# 持久化状态 → 对外状态
_SUBAGENT_STATUS_API = {"done": "success", "failed": "failed", "stopped": "stopped"}
# 过滤词 → 持久化状态（cancelled ≡ stopped：持久化无独立 cancelled 态，不猜）
_SUBAGENT_STATUS_FILTER = {
    "success": "done", "done": "done", "failed": "failed", "stopped": "stopped", "cancelled": "stopped",
}
SUBAGENT_PAGE_DEFAULT = 50
SUBAGENT_PAGE_MAX = 500
ARCHIVE_BATCH_MAX = 200
ARCHIVE_UNDO_TTL_S = 8.0  # 撤销令牌有效期
ARCHIVE_UNDO_RETAIN_S = 600.0  # 过期令牌保留多久（之后按未知令牌 404）
ARCHIVE_REQUEST_TTL_S = 600.0  # request_id 幂等记录保留
_ARCHIVE_STATE_MAX = 256  # 幂等记录 / 令牌各自上限（超出的最旧记录先丢）
ARCHIVE_BY_USER = "user"
AUTO_ARCHIVE_AFTER_DAYS_DEFAULT = 7
ARCHIVE_RETENTION_DAYS_DEFAULT = 30

_ARCHIVE_LOCK = threading.RLock()
# token → {"entries": [(session_id, archived_at)], "created": float, "request_id": str|None}
_UNDO_TOKENS: OrderedDict[str, dict[str, Any]] = OrderedDict()
# request_id → {"ids": [...], "created": float, "response": dict}
_ARCHIVE_REQUESTS: OrderedDict[str, dict[str, Any]] = OrderedDict()


class SubagentArchiveError(Exception):
    """归档/撤销的协议级错误（端点转 HTTP 状态码）。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def reset_subagent_archive_state_for_tests() -> None:
    """清空幂等记录与撤销令牌（仅测试调用）。"""
    with _ARCHIVE_LOCK:
        _UNDO_TOKENS.clear()
        _ARCHIVE_REQUESTS.clear()


def _num(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _completed_at(meta: dict[str, Any], plan_idx: dict[str, tuple[float, str]]) -> tuple[float | None, str]:
    sa = meta.get("subagent") or {}
    sid = str(meta.get("id") or "")
    v = _num(sa.get("completed_at"))
    if v is not None:
        return v, "meta"
    hit = plan_idx.get(sid)
    if hit is not None:
        return hit[0], "plan_item"
    return _num(meta.get("updated")) or _num(meta.get("created")), "session_updated"


def _subagent_status_api(status: Any) -> str:
    raw = str(status or "")
    return _SUBAGENT_STATUS_API.get(raw, raw)


class _OriginResolver:
    """子代理会话 → 发起身份（与 ``tasks.origin.resolve_from_session`` 同口径，
    但用已加载的索引行代替逐行 ``_find_meta`` 扫盘；团队命中按名册的
    main_session_id / 成员 session_ids 本地判定，一次请求只读一遍目录）。"""

    def __init__(self) -> None:
        from ..tasks import origin as task_origin

        self._task_origin = task_origin
        try:
            self.agents = task_origin._agents_by_id()
        except Exception:  # noqa: BLE001 — 角色目录坏了，身份退回 unknown
            self.agents = {}
        try:
            self.teams = task_origin._teams_by_id()
        except Exception:  # noqa: BLE001
            self.teams = {}

    def _team_hit(self, session_id: str) -> tuple[dict, dict | None] | None:
        for team in self.teams.values():
            if team.get("main_session_id") == session_id:
                return team, None
            for m in team.get("members") or []:
                if session_id in (m.get("session_ids") or []) or m.get("session_id") == session_id:
                    return team, m
        return None

    def resolve(self, meta: dict[str, Any], by_id: dict[str, dict]) -> dict[str, Any]:
        task_origin = self._task_origin
        sid = str(meta.get("id") or "")
        hit = self._team_hit(sid) if self.teams else None
        if hit is not None:
            return task_origin._team_origin(hit[0], hit[1], self.agents)
        agent_id = str(meta.get("agent_id") or "") or None
        parent = by_id.get(str(meta.get("parent_session_id") or "")) if meta.get("parent_session_id") else None
        if not agent_id and parent is not None:
            # 子会话没记 agent_id 时沿 parent_session_id 走一跳（结构字段，不猜默认人）
            agent_id = str(parent.get("agent_id") or "") or None
        if not agent_id:
            return task_origin.unknown_origin()
        return {
            "origin_kind": task_origin.KIND_AGENT,
            "origin_agent_id": agent_id,
            "origin_agent_name_snapshot": task_origin._clip(
                getattr(self.agents.get(agent_id), "name", None)
            ) or None,
            "origin_team_id": None,
            "origin_team_name_snapshot": None,
            "origin_member_id": None,
        }


def _scan_subagents() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, str]]:
    """(子代理行, id → 全部索引行, id → slug)。``_session_meta_list`` 自带
    文件签名缓存：索引未变时不重新解析 JSON（性能回归钉住）。"""
    rows: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    slug_of: dict[str, str] = {}
    projects = paths.home() / "projects"
    if not projects.is_dir():
        return rows, by_id, slug_of
    for idx in sorted(projects.glob("*/sessions/_index.json")):
        slug = idx.parent.parent.name
        for m in _session_meta_list(slug):
            sid = str(m.get("id") or "")
            if not sid:
                continue
            by_id[sid] = m
            slug_of[sid] = slug
            if m.get("type") == "subagent" and isinstance(m.get("subagent"), dict):
                rows.append(m)
    return rows, by_id, slug_of


def _subagent_row(
    meta: dict[str, Any], slug: str, origin: dict[str, Any], plan_idx: dict[str, tuple[float, str]]
) -> dict[str, Any]:
    sa = meta.get("subagent") or {}
    completed, source = _completed_at(meta, plan_idx)
    try:
        depth = max(0, int(meta.get("depth") or 0))
    except (TypeError, ValueError):
        depth = 0
    return {
        "session_id": str(meta.get("id") or ""),
        "project_slug": slug,
        "parent_session_id": meta.get("parent_session_id"),
        "title": str(meta.get("title") or ""),
        "goal": str(sa.get("goal") or "")[:400],
        "status": _subagent_status_api(sa.get("status")),
        "archived": bool(_num(sa.get("archived_at"))),
        "archived_at": _num(sa.get("archived_at")),
        "archived_by": sa.get("archived_by"),
        "completed_at": completed,
        "completed_at_source": source,
        "created": _num(meta.get("created")),
        "updated": _num(meta.get("updated")),
        "depth": depth,
        "agent_type": str(sa.get("agent_type") or ""),
        "mode": str(sa.get("mode") or "standard"),
        "result_summary": str(sa.get("result_summary") or "")[:280],
        "agent_id": origin.get("origin_agent_id"),
        "team_id": origin.get("origin_team_id"),
        "origin_kind": origin.get("origin_kind") or "unknown",
    }


def list_completed_subagents(
    *,
    status: str | None = None,
    agent_id: str | None = None,
    team_id: str | None = None,
    origin_kind: str | None = None,
    completed_from: float | None = None,
    completed_to: float | None = None,
    include_archived: bool = False,
    limit: int = SUBAGENT_PAGE_DEFAULT,
    offset: int = 0,
) -> dict[str, Any]:
    """已终态子代理的分页查询：先筛选、再按完成时间倒序、再分页。"""
    rows, by_id, slug_of = _scan_subagents()
    plan_idx = plan_store.child_settlement_index()
    want_status = _SUBAGENT_STATUS_FILTER.get(status or "") if status else None
    resolver = _OriginResolver() if rows else None
    out: list[dict[str, Any]] = []
    for meta in rows:
        sa = meta.get("subagent") or {}
        if sa.get("status") not in SUBAGENT_TERMINAL:
            continue  # 只列「已完成」；running/waiting 归运行中视图
        archived = bool(_num(sa.get("archived_at")))
        if archived and not include_archived:
            continue
        if want_status and sa.get("status") != want_status:
            continue
        if resolver is None:  # rows 为空时不会走到这里；防御性兜底
            continue
        origin = resolver.resolve(meta, by_id)
        if agent_id and origin.get("origin_agent_id") != agent_id:
            continue
        if team_id and origin.get("origin_team_id") != team_id:
            continue
        if origin_kind and origin.get("origin_kind") != origin_kind:
            continue
        row = _subagent_row(meta, slug_of[str(meta.get("id") or "")], origin, plan_idx)
        completed = row["completed_at"]
        if completed_from is not None and (completed is None or completed < completed_from):
            continue
        if completed_to is not None and (completed is None or completed > completed_to):
            continue
        out.append(row)
    out.sort(key=lambda r: (-(r["completed_at"] or 0), r["session_id"]))
    counts = Counter(r["status"] for r in out)
    return {
        "ok": True,
        "subagents": out[offset : offset + limit],
        "total": len(out),
        "offset": offset,
        "limit": limit,
        "status_counts": {k: counts.get(k, 0) for k in ("success", "failed", "stopped")},
    }


def _purge_archive_state(now: float) -> None:
    for token, rec in list(_UNDO_TOKENS.items()):
        if now - rec["created"] > ARCHIVE_UNDO_RETAIN_S:
            _UNDO_TOKENS.pop(token, None)
    for rid, rec in list(_ARCHIVE_REQUESTS.items()):
        if now - rec["created"] > ARCHIVE_REQUEST_TTL_S:
            _ARCHIVE_REQUESTS.pop(rid, None)


def _put_bounded(store: OrderedDict, key: str, value: dict[str, Any]) -> None:
    store[key] = value
    store.move_to_end(key)
    while len(store) > _ARCHIVE_STATE_MAX:
        store.popitem(last=False)


def archive_subagents(
    session_ids: list[str], *, request_id: str | None = None, now: float | None = None
) -> dict[str, Any]:
    """批量归档（只改索引元数据）。调用方（端点）在线程里跑；全程持
    ``_ARCHIVE_LOCK``——幂等判定、校验、落盘在同一临界区内。"""
    now = time.time() if now is None else now
    ids = list(dict.fromkeys(str(s) for s in session_ids))
    with _ARCHIVE_LOCK:
        _purge_archive_state(now)
        if request_id:
            rec = _ARCHIVE_REQUESTS.get(request_id)
            if rec is not None:
                if rec["ids"] != ids:
                    raise SubagentArchiveError(
                        409, "REQUEST_ID_CONFLICT", "request_id 已用于另一组 session_ids"
                    )
                return {**rec["response"], "idempotent_replay": True}

        rows, by_id, slug_of = _scan_subagents()
        children: dict[str, list[dict[str, Any]]] = {}
        for m in rows:
            pid = m.get("parent_session_id")
            if pid:
                children.setdefault(str(pid), []).append(m)

        # ---- 第一道：快照校验（给 skipped reason）-----------------------------
        candidates: dict[str, list[str]] = {}  # slug → ids
        skipped: list[dict[str, Any]] = []
        already: list[dict[str, Any]] = []
        for sid in ids:
            meta = by_id.get(sid)
            if meta is None or meta.get("type") != "subagent" or not isinstance(meta.get("subagent"), dict):
                skipped.append({"session_id": sid, "reason": "not_found"})
                continue
            sa = meta["subagent"]
            archived_at = _num(sa.get("archived_at"))
            if archived_at:
                already.append({
                    "session_id": sid, "archived_at": archived_at, "archived_by": sa.get("archived_by"),
                })
                continue
            if sa.get("status") not in SUBAGENT_TERMINAL:
                skipped.append({
                    "session_id": sid, "reason": "not_terminal", "status": str(sa.get("status") or "unknown"),
                })
                continue
            live_ids: list[str] = []
            stack = [str(c.get("id")) for c in children.get(sid, ())]
            seen_children: set[str] = set()
            while stack:
                child_id = stack.pop()
                if child_id in seen_children:
                    continue
                seen_children.add(child_id)
                child = by_id.get(child_id) or {}
                child_sa = child.get("subagent") or {}
                if child_sa.get("status") not in SUBAGENT_TERMINAL:
                    live_ids.append(child_id)
                stack.extend(str(c.get("id")) for c in children.get(child_id, ()))
            live = sorted(live_ids)
            if live:
                skipped.append({"session_id": sid, "reason": "has_live_children", "children": live[:20]})
                continue
            candidates.setdefault(slug_of[sid], []).append(sid)

        # ---- 第二道：写事务内对最新索引行再校验并落盘 -------------------------
        stamp = float(now)  # 整批同一时间戳：撤销按「仍等于本批写入值」识别
        outcome: dict[str, tuple[str, Any]] = {}

        def _update(item: dict[str, Any]) -> dict[str, Any] | None:
            sid = str(item.get("id") or "")
            if sid not in wanted:
                return None
            sa = item.get("subagent")
            if item.get("type") != "subagent" or not isinstance(sa, dict):
                outcome[sid] = ("not_found", None)
                return None
            if _num(sa.get("archived_at")):
                outcome[sid] = ("already_archived", _num(sa.get("archived_at")))
                return None
            if sa.get("status") not in SUBAGENT_TERMINAL:
                outcome[sid] = ("not_terminal", str(sa.get("status") or "unknown"))
                return None
            new_sa = dict(sa)
            new_sa.update({"archived_at": stamp, "archived_by": ARCHIVE_BY_USER, "archive_request_id": request_id})
            outcome[sid] = ("archived", sa.get("status"))
            return {"subagent": new_sa}

        for slug, slug_ids in candidates.items():
            wanted = set(slug_ids)
            try:
                _session_meta_update_all(slug, _update)
            except OSError as exc:
                _log.error("subagent_archive_write_failed slug=%s err=%s", slug, exc)
                for sid in slug_ids:
                    outcome.setdefault(sid, ("write_failed", None))

        archived: list[dict[str, Any]] = []
        for sid in ids:
            result = outcome.get(sid)
            if result is None:
                continue  # 第一道已归入 skipped / already
            kind, extra = result
            if kind == "archived":
                archived.append({"session_id": sid, "archived_at": stamp})
            elif kind == "already_archived":
                already.append({"session_id": sid, "archived_at": extra, "archived_by": None})
            elif kind == "not_terminal":
                skipped.append({"session_id": sid, "reason": "not_terminal", "status": extra, "rechecked": True})
            else:
                skipped.append({"session_id": sid, "reason": kind})

        undo_token: str | None = None
        if archived:
            undo_token = uuid.uuid4().hex
            _put_bounded(
                _UNDO_TOKENS,
                undo_token,
                {
                    "entries": [(a["session_id"], stamp) for a in archived],
                    "created": now,
                    "request_id": request_id,
                },
            )
        response: dict[str, Any] = {
            "ok": True,
            "request_id": request_id,
            "archived": archived,
            "already_archived": already,
            "skipped": skipped,
            "archived_count": len(archived),
            "undo_token": undo_token,
            "undo_expires_at": now + ARCHIVE_UNDO_TTL_S if undo_token else None,
        }
        if request_id and archived:
            # 只有真正产生了归档的请求才留幂等记录——全部 skipped/already 的
            # 请求无副作用可重放，同 request_id 重试应按最新状态重新执行
            # （例：上一次因 not_terminal 被跳过，终态后重试要能归档成功）。
            _put_bounded(
                _ARCHIVE_REQUESTS, request_id, {"ids": ids, "created": now, "response": response}
            )
        return response


def undo_subagent_archive(undo_token: str, *, now: float | None = None) -> dict[str, Any]:
    """撤销一次批量归档。令牌一次性；只还原 ``archived_at`` 仍等于本批写入
    值的行（别的窗口已撤销后重新归档的不动）。"""
    now = time.time() if now is None else now
    with _ARCHIVE_LOCK:
        _purge_archive_state(now)
        rec = _UNDO_TOKENS.get(undo_token)
        if rec is None:
            raise SubagentArchiveError(404, "UNDO_UNKNOWN", "undo_token 不存在或已使用")
        if now - rec["created"] > ARCHIVE_UNDO_TTL_S:
            _UNDO_TOKENS.pop(undo_token, None)
            raise SubagentArchiveError(409, "UNDO_EXPIRED", "undo_token 已过期")
        _UNDO_TOKENS.pop(undo_token, None)
        # 撤销后同一 request_id 重试应重新执行，而不是重放「已归档」响应
        if rec.get("request_id"):
            _ARCHIVE_REQUESTS.pop(rec["request_id"], None)

        _rows, _by_id, slug_of = _scan_subagents()
        by_slug: dict[str, dict[str, float]] = {}
        for sid, stamp in rec["entries"]:
            slug = slug_of.get(sid)
            if slug is not None:
                by_slug.setdefault(slug, {})[sid] = stamp
        outcome: dict[str, str] = {}

        def _update(item: dict[str, Any]) -> dict[str, Any] | None:
            sid = str(item.get("id") or "")
            stamp = wanted.get(sid)
            if stamp is None:
                return None
            sa = item.get("subagent")
            if not isinstance(sa, dict):
                outcome[sid] = "not_archived"
                return None
            current = _num(sa.get("archived_at"))
            if current is None:
                outcome[sid] = "not_archived"
                return None
            if current != stamp:
                outcome[sid] = "rearchived"
                return None
            new_sa = dict(sa)
            for key in ("archived_at", "archived_by", "archive_request_id"):
                new_sa.pop(key, None)
            outcome[sid] = "unarchived"
            return {"subagent": new_sa}

        for slug, wanted in by_slug.items():
            try:
                _session_meta_update_all(slug, _update)
            except OSError as exc:
                _log.error("subagent_unarchive_write_failed slug=%s err=%s", slug, exc)
        unarchived: list[str] = []
        skipped: list[dict[str, Any]] = []
        for sid, _stamp in rec["entries"]:
            kind = outcome.get(sid, "not_found")
            if kind == "unarchived":
                unarchived.append(sid)
            else:
                skipped.append({"session_id": sid, "reason": kind})
        return {"ok": True, "undo_token": undo_token, "unarchived": unarchived, "skipped": skipped}


def auto_archive_policy() -> dict[str, Any]:
    """7 天自动归档 / 30 天保留：策略只读自 settings ``subagent.auto_archive``
    （``{enabled, after_days, retention_days}``），缺省关闭；本模块不执行自动
    归档也不清理——只提供状态与候选计数（``retention_purge: hint_only``）。"""
    cfg: Any = None
    try:
        cfg = (settings_store.read_settings().get("subagent") or {}).get("auto_archive")
    except Exception:  # noqa: BLE001 — settings 损坏按默认策略
        cfg = None
    cfg = cfg if isinstance(cfg, dict) else {}
    source = "settings" if cfg else "default"

    def _days(key: str, default: int) -> int:
        try:
            raw = cfg.get(key)
            v = int(default if raw is None else raw)
        except (TypeError, ValueError):
            v = default
        return max(1, min(3650, v))

    return {
        "auto_archive_enabled": cfg.get("enabled") is True,
        "auto_archive_after_days": _days("after_days", AUTO_ARCHIVE_AFTER_DAYS_DEFAULT),
        "retention_days": _days("retention_days", ARCHIVE_RETENTION_DAYS_DEFAULT),
        "retention_purge": "hint_only",
        "source": source,
    }


def subagent_archive_status(*, now: float | None = None) -> dict[str, Any]:
    """归档策略 + 只读统计（30 天保留提示所需）。不写任何文件。"""
    now = time.time() if now is None else now
    policy = auto_archive_policy()
    rows, by_id, slug_of = _scan_subagents()
    plan_idx = plan_store.child_settlement_index()
    after_s = policy["auto_archive_after_days"] * 86400
    retain_s = policy["retention_days"] * 86400
    stats = {"archived_total": 0, "retention_expiring": 0, "past_retention": 0, "auto_archive_candidates": 0}
    for meta in rows:
        sa = meta.get("subagent") or {}
        if sa.get("status") not in SUBAGENT_TERMINAL:
            continue
        archived_at = _num(sa.get("archived_at"))
        if archived_at is not None:
            stats["archived_total"] += 1
            age = now - archived_at
            if age >= retain_s:
                stats["past_retention"] += 1
            elif age >= max(0.0, retain_s - 7 * 86400):
                stats["retention_expiring"] += 1
            continue
        completed, _src = _completed_at(meta, plan_idx)
        if completed is not None and now - completed >= after_s:
            stats["auto_archive_candidates"] += 1
    return {
        "ok": True,
        "policy": policy,
        "stats": stats,
        "undo_ttl_s": ARCHIVE_UNDO_TTL_S,
    }


class SubagentArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 子代理会话 id（任务中心行的 session_id）。单批上限 200。
    session_ids: list[str] = Field(min_length=1, max_length=ARCHIVE_BATCH_MAX)
    # 调用方生成的幂等键（建议 UUID）：同键同 ids 重放首次响应，同键不同 ids 409。
    request_id: str | None = Field(default=None, min_length=1, max_length=128)


class SubagentUndoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    undo_token: str = Field(min_length=1, max_length=128)


def _archive_error(exc: SubagentArchiveError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail={"ok": False, "code": exc.code, "error": exc.message})


@router.get("/api/tasks/subagents")
async def list_subagents_endpoint(
    status: str | None = Query(default=None, pattern=SUBAGENT_STATUS_PATTERN),
    agent_id: str | None = Query(default=None, max_length=128),
    team_id: str | None = Query(default=None, max_length=128),
    origin_kind: str | None = Query(default=None, pattern=SUBAGENT_ORIGIN_PATTERN),
    completed_from: float | None = Query(default=None, ge=0),
    completed_to: float | None = Query(default=None, ge=0),
    include_archived: bool = False,
    limit: int = Query(default=SUBAGENT_PAGE_DEFAULT, ge=1, le=SUBAGENT_PAGE_MAX),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """已完成子代理分页列表。

    * 只含终态子代理（success/failed/stopped）；默认不含已归档
      （``include_archived=true`` 一并返回，行上 ``archived`` 可区分）；
    * 先筛选后分页，按完成时间倒序；``total`` 是筛选后的总数；
      ``status_counts`` 是同一集合内各状态计数；
    * ``status`` 过滤词：success | failed | cancelled | stopped | done
      （cancelled ≡ stopped——持久化没有独立的 cancelled 态）；
    * ``completed_from`` / ``completed_to``：epoch 秒，闭区间；无完成时间的行
      在给了任一边界时被排除；
    * ``agent_id`` / ``team_id`` / ``origin_kind``：发起身份，口径同
      ``GET /api/tasks`` 的同名筛选。
    """
    if completed_from is not None and completed_to is not None and completed_from > completed_to:
        raise HTTPException(
            422, detail={"ok": False, "code": "RANGE_INVALID", "error": "completed_from > completed_to"}
        )
    return await asyncio.to_thread(
        list_completed_subagents,
        status=status,
        agent_id=agent_id or None,
        team_id=team_id or None,
        origin_kind=origin_kind,
        completed_from=completed_from,
        completed_to=completed_to,
        include_archived=include_archived,
        limit=limit,
        offset=offset,
    )


@router.get("/api/tasks/subagents/archive/status")
async def subagent_archive_status_endpoint() -> dict:
    """归档策略（默认关闭的 7 天自动归档、30 天保留）与只读统计。

    ``stats.past_retention`` = 已归档且超过保留期的条数（前端据此提示
    「可清理」，服务端不自动删）；``retention_expiring`` = 7 天内到期；
    ``auto_archive_candidates`` = 满足自动归档时限的未归档终态条数。
    """
    return await asyncio.to_thread(subagent_archive_status)


@router.post("/api/tasks/subagents/archive")
async def archive_subagents_endpoint(req: SubagentArchiveRequest) -> dict:
    """批量归档已完成子代理——只改会话索引元数据。

    * 服务端二次校验：仅终态可归档；active/running/waiting/pending 一律进
      ``skipped``（``reason: not_terminal`` + 当前 ``status``），有存活后代
      子代理的 ``has_live_children``，不存在的 ``not_found``；非终态的
      「pending」没有会话行，天然落在 ``not_found``；
    * 已归档的进 ``already_archived``（跨窗口重复提交不报错不重写）；
    * ``request_id`` 幂等（仅对产生了归档的请求生效）；有归档成功时返回一次性 ``undo_token``
      （``undo_expires_at`` 前有效，默认 8 秒）。
    """
    try:
        return await asyncio.to_thread(archive_subagents, req.session_ids, request_id=req.request_id)
    except SubagentArchiveError as exc:
        raise _archive_error(exc) from exc


@router.post("/api/tasks/subagents/archive/undo")
async def undo_subagent_archive_endpoint(req: SubagentUndoRequest) -> dict:
    """撤销一次批量归档（令牌一次性；过期 409 ``UNDO_EXPIRED``，未知 404）。

    只还原仍由该批归档的行；已被撤销后别的窗口重新归档的进 ``skipped``
    （``rearchived``），本来就不在归档态的 ``not_archived``，会话已删除的
    ``not_found``。"""
    try:
        return await asyncio.to_thread(undo_subagent_archive, req.undo_token)
    except SubagentArchiveError as exc:
        raise _archive_error(exc) from exc
