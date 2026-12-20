"""记忆 P1 路由（docs/memory-p1/contract.md §4）。

本模块只做三件事：**核验**（agent / 本人个人会话 / 有效策略）、**转译**（core·auto 的
``{"ok": False, "code"}`` 返回值 → HTTP 状态码 + 错误体）、**通知**（成功写盘后推送
``memory.changed``）。不含任何提炼逻辑，也不直接写条目——唯一的例外是 capture 的
``target:"agent"`` 分支按契约 §4.3 第 9 步调 ``MemoryStore.create``（原生 ``memory_save``
直写语义）。

判定顺序（capture）逐条照 §4.3，顺序不可换：先证明「是本人的个人会话」，再谈策略。
任何核验失败对客户端都是同形的 404 / 403，不泄露会话存在性。

错误体沿用 ``api/agent_memory.py`` 的机制：``HTTPException(detail={"code", "message", ...extra})``。
注意 server.py 的 ``_unwrap_structured_http_error`` 会把 dict detail 原样作为响应体，
所以**线上实际是扁平的** ``{code, message, ...}``（与既有 ``/memories`` 系列一致）。
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query

from ..agents import registry as agents_reg
from ..memory.p1_contract import (
    FACT_KINDS,
    INEFFECTIVE_REASONS,
    MAX_HISTORY_SESSIONS_PER_RUN,
    MAX_HISTORY_TURNS_PER_SESSION,
    PROPOSAL_ACTIONS,
    PROPOSAL_STATUSES,
    REASON_MEMORY_OFF,
    REASON_MODE,
    CHANGE_UNDO_AUTO_SAVED,
    REASON_POLICY_PRIVATE_OFF,
    TRIGGER_HISTORY,
    TRIGGER_POOL,
)
from ..memory.p1_history import (
    check_excerpt,
    locate_turn,
    own_sessions,
    session_turns,
    _count_turns,
)
from ..memory.pool import read_pool
from ..memory.store import MemoryStoreError, MemoryStore, agent_store, valid_agent_id

router = APIRouter()

# 契约 §4.2 错误码表（唯一来源；未列出的码不得由 P1 路由返回）
CODE_STATUS: dict[str, int] = {
    "agent_not_found": 404,
    "session_not_found": 404,
    "turn_not_found": 404,
    "entry_not_found": 404,
    "proposal_not_found": 404,
    "change_not_found": 404,
    "invalid_if_match": 400,
    "revision_conflict": 412,
    "memory_changed": 409,
    "entry_deleted": 409,
    "confirm_required": 400,
    "content_required": 400,
    "invalid_text": 422,
    "excerpt_mismatch": 422,
    "empty_selection": 422,
    "too_many_sessions": 422,
    "invalid_config": 422,
    "invalid_action": 422,
    "capture_off": 403,
    "memory_off": 403,
    "not_personal_session": 403,
    "identity_denied": 403,
    "hindsight_choose_target": 409,
    "hindsight_write_denied": 403,
    "hindsight_unavailable": 503,
    "idle_distill_disabled": 409,
    "distill_in_progress": 409,
    "nothing_to_distill": 422,
}
MESSAGES: dict[str, str] = {
    "invalid_if_match": "If-Match must be a revision",
    "revision_conflict": "changed since it was read",
    "memory_changed": "memory changed since it was read",
    "entry_deleted": "entry was deleted and cannot be revived",
    "excerpt_mismatch": "excerpt is not part of the selected message",
    "empty_selection": "session_ids is empty",
    "too_many_sessions": f"session_ids exceeds {MAX_HISTORY_SESSIONS_PER_RUN}",
    "invalid_action": "invalid action or trigger",
    "invalid_config": "invalid memory config",
    "session_not_found": "session not found",
    "turn_not_found": "turn not found",
    "entry_not_found": "entry not found",
    "proposal_not_found": "proposal not found",
    "change_not_found": "change not found",
    "capture_off": "memory capture is off",
    "memory_off": "session memory is off",
    "not_personal_session": "not a personal session",
    "identity_denied": "session identity could not be verified",
    "hindsight_choose_target": "choose where to store this memory",
    "hindsight_write_denied": "writing to Hindsight is not allowed by policy",
    "hindsight_unavailable": "Hindsight is unavailable",
    "distill_in_progress": "a distill run is already in progress",
    "nothing_to_distill": "nothing to distill",
    "content_required": "content is required",
    "confirm_required": "confirm:true is required",
}


# ---------------------------------------------------------------- helpers ----

def _core():
    """core 组模块（memory/p1_core.py）。延迟导入：路由注册不依赖它是否已就位。"""
    from ..memory import p1_core

    return p1_core


def _auto():
    """auto 组模块（memory/p1_auto.py）。"""
    from ..memory import p1_auto

    return p1_auto


def _fail(code: str, message: str | None = None, **extra: Any) -> None:
    raise HTTPException(status_code=CODE_STATUS.get(code, 422),
                        detail={"code": code, "message": message or MESSAGES.get(code, code), **extra})


def _unwrap(result: dict) -> dict:
    """core 返回值 → 失败转 HTTPException；``memory_changed`` 固定带 ``retryable``。"""
    if isinstance(result, dict) and result.get("ok") is False:
        extra = {k: v for k, v in result.items() if k not in ("ok", "code", "message", "error")}
        if result.get("code") == "memory_changed":
            extra.setdefault("retryable", True)
        _fail(str(result.get("code") or "invalid_action"), result.get("message"), **extra)
    return result


def _run(fn, *args, **kw):
    """store / p1_history 的 ``MemoryStoreError`` → HTTPException（同 agent_memory._run）。"""
    try:
        return fn(*args, **kw)
    except MemoryStoreError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.payload()) from None


def _as_dict(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return value


def _store(agent_id: str) -> MemoryStore:
    if not valid_agent_id(agent_id) or agents_reg.get_agent(agent_id) is None:
        raise HTTPException(status_code=404, detail={"code": "agent_not_found", "message": "agent not found"})
    return agent_store(agent_id)


def _if_match(if_match: str | None) -> int | None:
    if not if_match:
        return None
    raw = if_match.strip()
    raw = raw[2:].strip() if raw.startswith("W/") else raw
    raw = raw.strip('"')
    try:
        return int(raw)
    except ValueError:
        _fail("invalid_if_match")


def _body(data: dict | None) -> dict:
    return dict(data or {})


def _new_key() -> str:
    return uuid.uuid4().hex


async def _notify(draft: bool, agent_id: str, action: str, **extra: Any) -> None:
    """成功写盘之后推送 ``memory.changed``（契约 §5；字段齐全，缺省为 null）。"""
    from .memory import _notify_memory_changed

    payload = {"agent_id": agent_id, "action": action, "entry_id": None, "proposal_id": None,
               "session_id": None, "turn_id": None, "request_id": None}
    payload.update({k: v for k, v in extra.items()})
    await _notify_memory_changed(draft=draft, **payload)


def _own_session(agent_id: str, session_id: str) -> dict:
    """本人个人会话核验：不通过 → 404 session_not_found（团队 / 他人 / 身份不明同形）。"""
    from ..memory.p1_history import _find_own

    meta, slug = _run(_find_own, agent_id, session_id)
    return {**meta, "project_slug": slug}


def _live_entry(store: MemoryStore, entry_id: str) -> Any:
    entry = store.get(entry_id)
    if entry is None or store.is_deleted(entry_id):
        _fail("entry_not_found")
    return entry


# ---------------------------------------------------------------- capture ----

@router.post("/api/agents/{agent_id}/memory/capture")
async def capture_memory(agent_id: str, data: dict | None = None) -> dict:
    """聊天里对某条消息点「记住」。判定顺序逐条照契约 §4.3，不可换。"""
    body = _body(data)
    store = _store(agent_id)  # 1
    session_id = str(body.get("session_id") or "")
    turn_id = str(body.get("turn_id") or "")
    role = body.get("role") or "user"
    if not isinstance(role, str):
        _fail("invalid_action", "role must be user or assistant")
    request_id = (str(body["request_id"]).strip() if body.get("request_id") is not None else "") or None

    from ..memory.scope import MODE_HINDSIGHT, MODE_OFF, resolve_scope

    _own_session(agent_id, session_id)  # 2（不存在 / 不可读 → 404 session_not_found）
    scope = resolve_scope(session_id, actor_agent_id=agent_id)
    if not scope.identity_ok or scope.agent_id != agent_id:  # 3
        _fail("identity_denied")
    if scope.is_team:
        _fail("not_personal_session")
    mode = scope.mode
    if mode == MODE_OFF:  # 4
        _fail("memory_off")
    native_confirm = body.get("native_confirm") is True
    if mode == MODE_HINDSIGHT and not native_confirm:
        _fail("hindsight_choose_target", targets=["native", "hindsight"])
    policy = _unwrap(_auto().effective_policy(agent_id))  # 6
    if policy.get("capture_mode") == "off":
        _fail("capture_off", blocker=policy.get("blocker") or "")

    turn, source, full_text = await asyncio.to_thread(_run, locate_turn, session_id, turn_id, role, agent_id)  # 7
    _run(check_excerpt, full_text, body.get("excerpt"))

    turn = {**turn, "session_id": session_id}
    if body.get("excerpt"):  # 只记选中片段：子串已校验，提炼正文与 excerpt 改用选区
        picked = str(body["excerpt"])
        turn = {**turn, "user_text": picked if role == "user" else "",
                "assistant_text": picked if role == "assistant" else ""}
        source = {**source, "excerpt": picked[:280]}

    result = _unwrap(await asyncio.to_thread(_core().propose_facts,  # 8
        agent_id, trigger="chat", turns=[turn], idempotency_key=request_id or _new_key(),
        kinds=body.get("kinds"), request_id=request_id))
    if result.get("skipped") == "distill_in_progress":
        _fail("distill_in_progress")
    proposals = [_as_dict(p) for p in (result.get("proposals") or [])]
    session_ref = {"session_id": session_id, "turn_id": source["turn_id"], "request_id": request_id}

    # 9 落点：恰 1 条 new 且个人会话 × write_target=agent → 直写；其余一律进审核。
    direct = (len(proposals) == 1 and proposals[0].get("kind") == "new" and scope.direct_save
              and bool(str(proposals[0].get("text") or "").strip()))
    if direct:
        # 共用幂等应用路径（p1_core.apply_capture）：与审核 accept 同一条 _accept + _resolve，
        # 提案随条目一起变 accepted；同 request_id 重放按变更记录回放，不第二次写条目。
        applied = _unwrap(_core().apply_capture(agent_id, proposals[0], request_id=request_id, store=store))
        fact = applied["entry"]
        await _notify(False, agent_id, "capture", entry_id=fact.get("id"), proposal_id=proposals[0].get("id"),
                      **session_ref)
        return {"ok": True, "target": "agent", "entry": fact, "request_id": request_id,
                "reused": bool(applied.get("reused"))}

    if not proposals or result.get("skipped") or all(p.get("kind") == "duplicate" for p in proposals):
        return {"ok": True, "target": "review", "proposals": proposals, "fallback": not scope.direct_save,
                "skipped": result.get("skipped") or "", "request_id": request_id}
    proposal_id = proposals[0].get("id") if len(proposals) == 1 else None
    _core().record_change(agent_id, "capture", proposal_id=proposal_id, session_id=session_id,
                          detail=str((proposals[0].get("text") if proposals else "") or "")[:120], request_id=request_id)
    await _notify(True, agent_id, "capture", proposal_id=proposal_id, **session_ref)
    return {"ok": True, "target": "review", "proposals": proposals, "fallback": not scope.direct_save,
            "request_id": request_id}


# ---------------------------------------------------------------- status ----
# 让条目「整体」不生效的原因：不按条目数重复，各计 1 次
WHOLE_REASONS = frozenset({REASON_MEMORY_OFF, REASON_MODE, REASON_POLICY_PRIVATE_OFF})



@router.get("/api/agents/{agent_id}/memory/status")
def memory_status(agent_id: str, session_id: str | None = None) -> dict:
    """有效状态 / 计数 / 上次提炼 / 不生效原因（主体由 core.fact_status 提供）。"""
    store = _store(agent_id)
    status = dict(_unwrap(_core().fact_status(agent_id)))
    status["ok"] = True
    status.setdefault("agent_id", agent_id)
    status.setdefault("revision", store.revision)
    if session_id:
        _own_session(agent_id, session_id)  # 不是本人 → 404
        reasons = _session_reasons(agent_id, session_id)
        if reasons is not None:
            status["reasons"] = reasons
            status["session_id"] = session_id
    return {"ok": True, "status": status}


def _session_reasons(agent_id: str, session_id: str) -> list[dict] | None:
    """``?session_id=`` 时 reasons 取该会话的注入清单；没有清单（该会话还没跑过回合）→ None，
    沿用 agent 级 reasons。只认契约词表内原因，0 也出现。"""
    from ..memory.inject import compute_manifest, last_manifest
    from ..memory.scope import resolve_scope

    try:
        scope = resolve_scope(session_id, actor_agent_id=agent_id)
        manifest = last_manifest(session_id) or compute_manifest(scope)
        skipped = [s for s in (manifest.get("skipped") or []) if isinstance(s, dict)]
    except Exception:  # noqa: BLE001 — 清单是辅助视图
        return None
    counts = {reason: 0 for reason in INEFFECTIVE_REASONS}
    for row in skipped:
        reason = str(row.get("reason") or "")
        if reason in INEFFECTIVE_REASONS:
            counts[reason] = 1 if reason in WHOLE_REASONS else counts[reason] + 1  # 整体原因只计 1 次
    return [{"reason": reason, "count": count} for reason, count in counts.items()]


# ------------------------------------------------------------- proposals ----

@router.get("/api/agents/{agent_id}/memory/proposals")
def list_proposals(agent_id: str, status: str | None = None) -> dict:
    _store(agent_id)
    if status is not None and status not in PROPOSAL_STATUSES:
        _fail("invalid_action", "status must be one of proposal statuses")
    rows = [_as_dict(p) for p in _core().list_proposals(agent_id)]
    pending = sum(1 for p in rows if p.get("status") == "pending")
    if status:
        rows = [p for p in rows if p.get("status") == status]
    return {"ok": True, "proposals": rows, "pending": pending}


@router.post("/api/agents/{agent_id}/memory/proposals/{proposal_id}/review")
async def review_proposal(agent_id: str, proposal_id: str, data: dict | None = None) -> dict:
    _store(agent_id)
    body = _body(data)
    action = str(body.get("action") or "")
    if action not in PROPOSAL_ACTIONS:
        _fail("invalid_action", "action must be one of accept|reject|merge|supersede")
    for key in ("text", "merge_into"):
        if body.get(key) is not None and not isinstance(body[key], str):
            _fail("invalid_action", f"{key} must be a string")
    request_id = (str(body["request_id"]).strip() if body.get("request_id") is not None else "") or None
    result = dict(_unwrap(_core().review_proposal(
        agent_id, proposal_id, action, text=body.get("text"), merge_into=body.get("merge_into"),
        force=bool(body.get("force")), request_id=request_id)))
    result["ok"] = True
    result["proposal"] = _as_dict(result.get("proposal"))
    result["entry"] = _as_dict(result.get("entry"))
    entry_id = (result.get("entry") or {}).get("id") if isinstance(result.get("entry"), dict) else None
    await _notify(False, agent_id, action, entry_id=entry_id, proposal_id=proposal_id, request_id=request_id)
    return result


# ---------------------------------------------------------------- changes ----

@router.get("/api/agents/{agent_id}/memory/changes")
def list_changes(agent_id: str, limit: int = Query(default=50, ge=1, le=200),
                 before_id: str | None = None) -> dict:
    _store(agent_id)
    rows = [_as_dict(c) for c in _core().list_changes(agent_id, limit=limit + 1, before_id=before_id or None)]
    has_more = len(rows) > limit
    return {"ok": True, "changes": rows[:limit], "has_more": has_more}


@router.post("/api/agents/{agent_id}/memory/changes/{change_id}/undo")
async def undo_change(agent_id: str, change_id: str, data: dict | None = None) -> dict:
    """撤销一条**自动保存 / 自动纠正**（``action == auto_saved``；全自动记忆唯一的撤销入口）。

    * 找不到 / 不是 ``auto_saved`` 记录 → 404 ``change_not_found`` / 422 ``invalid_action``；
    * 条目之后被编辑过（revision 变了、或有别的变更记录）→ 409 ``memory_changed``，不覆盖用户的改动；
    * 自动保存 → 条目删除（墓碑，注入立刻不再生效）；自动纠正 → 正文回到旧版本；
    * 幂等：同 ``request_id`` 重放、或该记录已被撤销 → ``reused=True``，不第二次写。
    请求体 ``{"request_id"}`` 可省略（省略即只按「已撤销过」去重）。
    返回 ``{ok, change_id, undo_of, removed, restored, skipped, reused, action, entry}``；
    成功后推 ``memory.changed(action="undo_auto_saved", undo_of=change_id)``（面板据此刷新）。"""
    _store(agent_id)
    body = _body(data)
    request_id = (str(body["request_id"]).strip() if body.get("request_id") is not None else "") or None
    result = dict(_unwrap(await asyncio.to_thread(
        _core().undo_auto_change, agent_id, change_id, request_id=request_id)))
    result["ok"] = True
    result["entry"] = _as_dict(result.get("entry"))
    entry_id = str(result.get("entry_id") or (result["entry"] or {}).get("id") or "") or None
    removed: list[str] = []
    restored: list[str] = []
    if not result.get("reused") and entry_id:
        # 自动纠正的撤销 = 正文还原（restored）；自动保存的撤销 = 条目删除（removed）
        (restored if result.get("action") == "restored" else removed).append(entry_id)
    if not result.get("reused"):
        await _notify(False, agent_id, CHANGE_UNDO_AUTO_SAVED, entry_id=entry_id,
                      undo_of=change_id, request_id=request_id)
    return {
        "ok": True, "change_id": result.get("change_id"), "undo_of": change_id,
        "removed": removed, "restored": restored, "skipped": [],
        "reused": bool(result.get("reused")), "action": result.get("action"), "entry": result["entry"],
    }


# ---------------------------------------------------------------- history ----


@router.get("/api/agents/{agent_id}/memory/history/sessions")
def history_sessions(agent_id: str, project_slug: str | None = None,
                     include_archived: bool = True, limit: int = Query(default=200, ge=1, le=200),
                     offset: int = Query(default=0, ge=0)) -> dict:
    """本人历史会话（分页）：按 updated 倒序，``offset`` / ``limit`` 翻页；多取一条判断 ``has_more``。
    回合计数只对返回的这一页现算（不在列表里的会话不读 checkpoint）。"""
    _store(agent_id)
    rows = _run(own_sessions, agent_id, project_slug=project_slug or None, include_archived=bool(include_archived),
                limit=limit + 1, offset=offset, with_counts=False)
    has_more = len(rows) > limit
    rows = rows[:limit]
    if rows:
        for row in rows:
            row["turns"] = _run(_count_turns, row["session_id"])
    return {"ok": True, "sessions": rows, "has_more": has_more, "offset": offset}


@router.get("/api/agents/{agent_id}/memory/history/sessions/{session_id}/turns")
async def history_turns(agent_id: str, session_id: str,
                        limit: int = Query(default=MAX_HISTORY_TURNS_PER_SESSION, ge=1,
                                           le=MAX_HISTORY_TURNS_PER_SESSION)) -> dict:
    _store(agent_id)
    try:
        rows = await session_turns(session_id, agent_id, limit=limit)
    except MemoryStoreError as exc:  # 不是本人 / 不存在 → 404 session_not_found
        raise HTTPException(status_code=exc.status, detail=exc.payload()) from None
    return {"ok": True, "turns": rows}


# ----------------------------------------------------------------- distill ----

@router.post("/api/agents/{agent_id}/memory/distill")
async def distill_memory(agent_id: str, data: dict | None = None) -> dict:
    """``trigger="history"``（多选本人历史会话）/ ``"pool"``（私有池）。idle / archive 不开放 HTTP。"""
    _store(agent_id)
    body = _body(data)
    trigger = str(body.get("trigger") or "")
    if trigger not in (TRIGGER_HISTORY, TRIGGER_POOL):
        _fail("invalid_action", "trigger must be history or pool")
    # 与 capture §4.3 第 6 步同闸：有效采集模式为 off（仅显式 / 策略关 / 全局关 / 智能体归档）时，
    # 手动提炼同样不采集——「仅显式」指用户自己写条目，不是把历史批量送进模型。
    policy = _unwrap(_auto().effective_policy(agent_id))
    if policy.get("capture_mode") == "off":
        _fail("capture_off", blocker=policy.get("blocker") or "")
    kinds = body.get("kinds")
    if kinds is not None and (not isinstance(kinds, list) or any(k not in FACT_KINDS for k in kinds)):
        _fail("invalid_action", "kinds must be a list of fact kinds")
    request_id = (str(body["request_id"]).strip() if body.get("request_id") is not None else "") or None
    idempotency_key = str(body.get("idempotency_key") or "") or (f"distill:{trigger}:{request_id}" if request_id else _new_key())

    if trigger == TRIGGER_POOL:
        samples = read_pool(agent_id)
        if not samples:
            _fail("nothing_to_distill")
        turns = [_pool_turn(s) for s in samples if isinstance(s, dict)]
        session_ids: list[str] = []
        skipped_sessions: list[str] = []
    else:
        raw_ids = body.get("session_ids")
        if raw_ids is None or not isinstance(raw_ids, list):
            _fail("empty_selection", "session_ids must be a list")
        session_ids = list(dict.fromkeys(str(s) for s in raw_ids if isinstance(s, str) and s))  # 重复勾选算一次
        if not session_ids:
            _fail("empty_selection")
        if len(session_ids) > MAX_HISTORY_SESSIONS_PER_RUN:
            _fail("too_many_sessions", ids=session_ids[:MAX_HISTORY_SESSIONS_PER_RUN])
        # 混选：非本人 / 团队 / 身份不明的会话与其不存在同形 → 整次拒绝并列出被拒 id，
        # 不静默丢弃（否则用户以为那些会话也被提炼了）。
        from ..memory.p1_history import _blocker, _find_own

        # 权限只取自所选会话的可信元数据，列表分页不参与授权。
        blockers = {}
        foreign = []
        for sid in session_ids:
            try:
                meta, _ = _find_own(agent_id, sid)
            except MemoryStoreError:
                foreign.append(sid)
            else:
                blockers[sid] = _blocker(meta)
        if foreign:
            _fail("session_not_found", ids=foreign)
        turns = []
        skipped_sessions = []
        for sid in session_ids:
            if blockers[sid]:  # memory_mode=off / hindsight 的会话不进原生提炼
                skipped_sessions.append(sid)
                continue
            try:
                rows = await session_turns(sid, agent_id)
                turns.extend({**row, "session_id": sid} for row in rows)
            except MemoryStoreError:
                skipped_sessions.append(sid)  # 单条读不出不拖垮整次；照实报告
            except Exception:  # noqa: BLE001 — checkpoint 损坏等：跳过并报告
                skipped_sessions.append(sid)

    result = dict(_unwrap(await asyncio.to_thread(_core().propose_facts,
        agent_id, trigger=trigger, turns=turns, idempotency_key=idempotency_key,
        kinds=kinds, request_id=request_id)))
    result["ok"] = True
    result.setdefault("trigger", trigger)
    result["proposals"] = [_as_dict(p) for p in (result.get("proposals") or [])]
    if skipped_sessions:
        result["skipped_session_ids"] = skipped_sessions
    if not result.get("skipped") and not result.get("reused"):
        _core().record_change(agent_id, "distill", session_id=(session_ids[0] if len(session_ids) == 1 else None),
                              detail=f"{result.get('run_id', '')} {len(result.get('proposals') or [])} proposals"[:120],
                              request_id=request_id or str(result.get("run_id") or _new_key()))
    # 事件只用于刷新面板（上次提炼时间）。draft 只在真的产出待审提案时为 true；
    # 被跳过的运行（模型不可用 / 已有提炼在跑 / 样本太少）带 skipped 原样返回，前端据此不报成功。
    await _notify(bool(result.get("proposals")), agent_id, "distill",
                  proposal_id=(result["proposals"][0].get("id") if result.get("proposals") else None),
                  session_id=session_ids[0] if len(session_ids) == 1 else None, request_id=request_id)
    return result


def _pool_turn(sample: dict) -> dict:
    """私有池样本 → propose_facts 的回合形状（HistoryTurn + pool_ids + session_id）。

    池样本没有 message_id（契约 §9.5）：``turn_id`` 退化为样本 id，回源按 turn_id 再试。"""
    content = str(sample.get("content") or "")
    return {
        "turn_id": str(sample.get("turn_id") or sample.get("id") or ""),
        "user_message_id": None,
        "user_text": "",
        "assistant_text": content,
        "at": float(sample.get("timestamp") or 0.0),
        "session_id": str(sample.get("session_id") or ""),
        "pool_ids": [str(sample["id"])] if sample.get("id") else [],
    }


# ------------------------------------------------------------------ config ----

@router.get("/api/agents/{agent_id}/memory/config")
def get_p1_config(agent_id: str) -> dict:
    _store(agent_id)
    return {"ok": True, "config": _config_of(_unwrap(_core().get_p1_config(agent_id)))}


def _config_of(result: Any) -> dict:
    """core 的配置返回值既可能是配置本身，也可能包在 ``{"ok", "config"}`` 里。"""
    if isinstance(result, dict) and isinstance(result.get("config"), dict):
        return dict(result["config"])
    return dict(result)


@router.put("/api/agents/{agent_id}/memory/config")
async def put_p1_config(agent_id: str, data: dict | None = None, if_match: str | None = Header(default=None)) -> dict:
    _store(agent_id)
    config = _config_of(_unwrap(_core().set_p1_config(agent_id, _body(data), expected_version=_if_match(if_match))))
    return {"ok": True, "config": config}


# --------------------------------------------------------------- hindsight ----

@router.post("/api/agents/{agent_id}/memory/hindsight/import")
async def import_hindsight(agent_id: str, data: dict | None = None) -> dict:
    """明确授权的单次导入：Hindsight 项目库 → 待审提案（永不直接生效）。"""
    _store(agent_id)
    body = _body(data)
    session_id = str(body.get("session_id") or "")
    if not session_id:
        _fail("session_not_found")
    meta = _own_session(agent_id, session_id)
    from ..memory.hindsight import target as hindsight_target

    # 与 core.import_hindsight 同一口径（hindsight.target(project)）：只读这条会话所属项目的库
    bound_bank = str(hindsight_target(str(meta.get("project_slug") or "default"))[1] or "")
    bank = str(body.get("bank") or "") or bound_bank
    if bank != bound_bank:
        # 只允许读「这条会话所属项目」的 Hindsight 库：换一个 bank 等于跨项目读取
        _fail("invalid_action", "bank must be the session's project bank")
    if body.get("confirm") is not True:
        _fail("confirm_required")
    request_id = (str(body["request_id"]).strip() if body.get("request_id") is not None else "") or None
    result = dict(_unwrap(await asyncio.to_thread(_core().import_hindsight,
        agent_id, session_id=session_id, bank=bank, confirm=True, request_id=request_id)))
    proposals = [_as_dict(p) for p in (result.get("proposals") or [])]
    await _notify(bool(proposals), agent_id, "import_hindsight", session_id=session_id,
                  proposal_id=proposals[0].get("id") if len(proposals) == 1 else None, request_id=request_id)
    return {"ok": True, "proposals": proposals, "bank": str(result.get("bank") or bank)}


# ---------------------------------------------------------------- entries ----

@router.get("/api/agents/{agent_id}/memories/{entry_id}/sources")
def entry_sources(agent_id: str, entry_id: str) -> dict:
    store = _store(agent_id)
    entry = _live_entry(store, entry_id)
    fact = _as_dict(_core().fact_of(store, entry))
    return {"ok": True, "entry_id": entry.id, "sources": list((fact or {}).get("sources") or [])}


@router.post("/api/agents/{agent_id}/memories/{entry_id}/archive")
async def archive_entry(agent_id: str, entry_id: str, if_match: str | None = Header(default=None)) -> dict:
    return await _set_state(agent_id, entry_id, "archived", if_match)


@router.post("/api/agents/{agent_id}/memories/{entry_id}/restore")
async def restore_entry(agent_id: str, entry_id: str, if_match: str | None = Header(default=None)) -> dict:
    return await _set_state(agent_id, entry_id, "effective", if_match)


async def _set_state(agent_id: str, entry_id: str, state: str, if_match: str | None) -> dict:
    store = _store(agent_id)
    _live_entry(store, entry_id)  # 墓碑 / 不存在 → 404 entry_not_found
    result = dict(_unwrap(_core().set_fact_state(
        agent_id, entry_id, state, expected_revision=_if_match(if_match), request_id=None)))
    entry = _as_dict(result.get("entry"))
    if not isinstance(entry, dict):
        entry = _as_dict(_core().fact_of(store, _live_entry(store, entry_id)))
    action = "archive" if state == "archived" else "restore"
    await _notify(False, agent_id, action, entry_id=entry_id)
    return {"ok": True, "entry": entry}
