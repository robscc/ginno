"""智能体私有记忆 P1 —— core 组的审核 / 落库（条目侧车状态、审核、聊天「记住」）。

从 ``p1_core.py`` 拆出：``set_fact_state``（归档 / 还原）、``apply_capture``（聊天「记住」直写）、
``review_proposal``（accept / merge / supersede / reject）与共用的 ``_accept`` / ``_resolve``。

``p1_core.<名字>`` 上的 monkeypatch（``_load_entries`` …）要保持生效，所以本模块对这些名字
一律经 ``_p1c`` 取用。
"""

from __future__ import annotations

import time
from . import p1_contract as C
from . import p1_core as _p1c
from .p1_core_base import MAX_TEXT, Proposal, _dedupe_key, _trim_sources
from .p1_core_store import (
    _fact_exists,
    _load_proposals,
    _save_json,
    _set_record,
    fact_of,
    list_changes,
    record_change,
)
from .pool import sanitize_for_memory
from .store import MemoryStore, _lock, agent_store


def set_fact_state(
    agent_id: str,
    entry_id: str,
    state: str,
    *,
    reason_ref: str | None = None,
    expected_revision: int | None = None,
    request_id: str | None = None,
) -> dict:
    if state not in (C.FACT_STATE_ARCHIVED, C.FACT_STATE_EFFECTIVE):
        return {"ok": False, "code": "invalid_action", "detail": "state must be archived|effective"}
    store = agent_store(agent_id)
    if store.is_deleted(entry_id):
        return {"ok": False, "code": "entry_deleted"}
    with _lock(f"p1:{store.key}"), _lock(store.key):
        entry = store.get(entry_id)
        if entry is None:
            return {"ok": False, "code": "entry_not_found"}
        if expected_revision is not None and expected_revision != store.revision:
            return {"ok": False, "code": "revision_conflict", "current_revision": store.revision}
        fact = fact_of(store, entry)
        if fact.state == state:
            return {"ok": True, "entry": fact.to_dict(), "revision": store.revision}
        if state == C.FACT_STATE_ARCHIVED:
            _set_record(
                store,
                entry_id,
                state=C.FACT_STATE_ARCHIVED,
                reason=C.REASON_ARCHIVED,
                reason_ref=reason_ref,
                archived_at=time.time(),
            )
            action = C.CHANGE_ARCHIVE
        else:
            _set_record(
                store,
                entry_id,
                state=C.FACT_STATE_EFFECTIVE,
                reason="",
                reason_ref=reason_ref,
                archived_at=None,
            )
            action = C.CHANGE_RESTORE
        store._bump(store._state())
        record_change(
            agent_id, action, entry_id=entry_id, detail=entry.summary[:60], request_id=request_id
        )
        return {
            "ok": True,
            "entry": fact_of(store, store.get(entry_id)).to_dict(),
            "revision": store.revision,
        }


# --------------------------------------------------------------------------- #
# 聊天「记住」的落库（与审核共用同一条应用路径）
# --------------------------------------------------------------------------- #


def apply_capture(
    agent_id: str,
    proposal: dict | Proposal,
    *,
    request_id: str | None = None,
    store: MemoryStore | None = None,
) -> dict:
    """``POST …/memory/capture`` 直写分支的唯一落库入口。

    与 ``review_proposal(action="accept")`` **共用** ``_accept``（建条目 + 写 kind / sources /
    reason_ref 侧车）与 ``_resolve``（提案 → accepted），所以：

    * 提案状态随条目一起推进，不会留下「条目已生效、提案仍 pending」的残留候选；
    * 幂等：同 ``request_id`` 重放时按变更记录 ``(request_id, "capture", proposal_id)`` 找到
      上次建的条目原样返回（``reused=True``），**不再第二次写条目**；
    * correction / conflict / duplicate 永不在这里落库（调用方负责，这里再拦一次）。

    返回 ``{"ok": True, "entry": dict, "reused": bool}`` 或 ``{"ok": False, "code"}``。
    """
    store = store or agent_store(agent_id)
    if not isinstance(proposal, Proposal):
        proposal = Proposal.from_dict(proposal)
    if proposal.kind in (C.PROPOSAL_CORRECTION, C.PROPOSAL_CONFLICT, C.PROPOSAL_DUPLICATE):
        return {"ok": False, "code": "invalid_action", "detail": "correction/conflict must go through review"}
    with _lock(f"p1:{store.key}"):
        if request_id:
            row = next(
                (
                    r
                    for r in list_changes(agent_id, limit=10_000)
                    if r.request_id == request_id and r.action == C.CHANGE_CAPTURE and r.proposal_id == proposal.id
                ),
                None,
            )
            if row is not None:
                entry = fact_of(store, store.get(row.entry_id)).to_dict() if row.entry_id and _fact_exists(store, row.entry_id) else None
                if entry is not None:
                    return {"ok": True, "entry": entry, "reused": True}
        pending = (_load_proposals(store).get(proposal.id) or {}).get("status")
        if pending == C.PROPOSAL_ACCEPTED:
            rid = (_load_proposals(store).get(proposal.id) or {}).get("entry_id")
            if rid and _fact_exists(store, rid):
                return {"ok": True, "entry": fact_of(store, store.get(rid)).to_dict(), "reused": True}
        res = _accept(store, agent_id, proposal, None, request_id)
        if not res.get("ok"):
            return res
        _resolve(store, proposal, C.PROPOSAL_ACCEPTED, entry_id=res["entry"]["id"])
        record_change(
            agent_id,
            C.CHANGE_CAPTURE,
            entry_id=res["entry"]["id"],
            proposal_id=proposal.id,
            detail=str(res["entry"].get("text") or "")[:120],
            request_id=request_id,
        )
        return {"ok": True, "entry": res["entry"], "reused": False}


def _accept(
    store: MemoryStore, agent_id: str, proposal: Proposal, text: str | None, request_id: str | None
) -> dict:
    body = (text if text is not None else proposal.text).strip()
    body = sanitize_for_memory(body)
    if not body:
        return {"ok": False, "code": "content_required"}
    if len(body) > MAX_TEXT:
        return {"ok": False, "code": "invalid_text"}
    first = next(
        (s for s in proposal.sources if s.get("session_id")),
        proposal.sources[0] if proposal.sources else {},
    )
    try:
        entry = store.create(
            body,
            source_session=first.get("session_id") or None,
            turn_id=first.get("turn_id") or None,
            actor="user",
        )
    except Exception as exc:  # MemoryStoreError：保留其 code
        return {"ok": False, "code": getattr(exc, "code", "store_error"), "detail": str(exc)}
    _set_record(
        store,
        entry.id,
        kind=proposal.fact_kind,
        state=C.FACT_STATE_EFFECTIVE,
        dedupe_key=_dedupe_key(body),
        sources=[s for s in proposal.sources if s.get("session_id")],
        reason="",
        reason_ref=f"proposal:{proposal.id}",
        archived_at=None,
        last_used=None,
    )
    return {"ok": True, "entry": fact_of(store, store.get(entry.id)).to_dict()}


def _mark_superseded(store: MemoryStore, entry_id: str, proposal_id: str) -> None:
    _set_record(
        store,
        entry_id,
        state=C.FACT_STATE_SUPERSEDED,
        reason=C.REASON_SUPERSEDED,
        reason_ref=f"proposal:{proposal_id}",
    )


def review_proposal(
    agent_id: str,
    proposal_id: str,
    action: str,
    *,
    text: str | None = None,
    merge_into: str | None = None,
    force: bool = False,
    request_id: str | None = None,
) -> dict:
    if action not in C.PROPOSAL_ACTIONS:
        return {"ok": False, "code": "invalid_action"}
    store = agent_store(agent_id)
    with _lock(f"p1:{store.key}"):
        proposals = _load_proposals(store)
        raw = proposals.get(str(proposal_id))
        proposal = Proposal.from_dict(raw) if raw else None
        if proposal is None or proposal.status != C.PROPOSAL_PENDING:
            # 重试幂等：同 request_id 的已处理动作原样回放
            if request_id and proposal is not None:
                row = next(
                    (
                        r
                        for r in list_changes(agent_id, limit=10_000)
                        if r.request_id == request_id
                        and r.action == action
                        and r.proposal_id == proposal.id
                    ),
                    None,
                )
                if row is not None:
                    entry = None
                    if proposal.kind and row.entry_id and _fact_exists(store, row.entry_id):
                        entry = fact_of(store, store.get(row.entry_id)).to_dict()  # type: ignore[arg-type]
                    return {
                        "ok": True,
                        "proposal": proposal.to_dict(),
                        "entry": entry,
                        "superseded_ids": [],
                        "revision": store.revision,
                        "reused": True,
                    }
            return {"ok": False, "code": "proposal_not_found"}
        # Reject 不写条目、不依赖当前记忆内容：提案过期也能直接拒绝（不再要求 force）。
        # 乐观锁只保护会落库的 accept / merge / supersede。
        if action != C.PROPOSAL_REJECT and proposal.base_revision != store.revision and not force:
            return {
                "ok": False,
                "code": "memory_changed",
                "current_revision": store.revision,
                "retryable": True,
            }
        if action == C.PROPOSAL_REJECT:
            # rejected 记录保留在 proposals.json 里只作「用户拒绝过的事实不再自动重建」的台账
            # （_forbidden_keys），待审列表（status=pending）里立即消失。
            _resolve(store, proposal, C.PROPOSAL_REJECTED)
            record_change(
                agent_id,
                C.CHANGE_REJECT,
                proposal_id=proposal.id,
                detail=proposal.text[:60],
                request_id=request_id,
            )
            return {
                "ok": True,
                "proposal": proposal.to_dict(),
                "entry": None,
                "superseded_ids": [],
                "revision": store.revision,
            }
        superseded: list[str] = []
        entry_dict = None
        if action == C.PROPOSAL_ACCEPT:
            res = _accept(store, agent_id, proposal, text, request_id)
            if not res.get("ok"):
                return res
            entry_dict = res["entry"]
            # 接受「纠正」= 旧说法作废：被纠正的条目标 superseded（reason_ref 指向提案）
            if proposal.kind == C.PROPOSAL_CORRECTION:
                for eid in proposal.related_entry_ids:
                    if _fact_exists(store, eid):
                        _mark_superseded(store, eid, proposal.id)
                        superseded.append(eid)
            _resolve(store, proposal, C.PROPOSAL_ACCEPTED, entry_id=entry_dict["id"])
            record_change(
                agent_id,
                C.CHANGE_ACCEPT,
                entry_id=entry_dict["id"],
                proposal_id=proposal.id,
                detail=entry_dict["text"][:60], before=proposal.text, after=entry_dict["text"],
                request_id=request_id,
            )
        elif action == C.PROPOSAL_MERGE:
            target_id = merge_into or (
                proposal.related_entry_ids[0] if proposal.related_entry_ids else None
            )
            target = store.get(target_id) if target_id else None
            if target is None:
                return {"ok": False, "code": "entry_not_found"}
            body = (text if text is not None else proposal.text).strip()
            if not sanitize_for_memory(body):
                return {"ok": False, "code": "content_required"}
            merged_text = f"{target.text.rstrip()}\n{sanitize_for_memory(body)}".strip()
            if len(merged_text) > MAX_TEXT:
                return {"ok": False, "code": "invalid_text"}
            try:
                store.update(target.id, text=merged_text)
            except Exception as exc:
                return {
                    "ok": False,
                    "code": getattr(exc, "code", "store_error"),
                    "detail": str(exc),
                }
            old = (_p1c._load_entries(store).get(target.id) or {}).get("sources") or []
            sources = _trim_sources([*old, *proposal.sources])
            _set_record(
                store,
                target.id,
                sources=sources,
                state=C.FACT_STATE_EFFECTIVE,
                reason="",
                reason_ref=f"proposal:{proposal.id}",
            )
            entry_dict = fact_of(store, store.get(target.id)).to_dict()
            _resolve(store, proposal, C.PROPOSAL_MERGED, entry_id=target.id)
            record_change(
                agent_id,
                C.CHANGE_MERGE,
                entry_id=target.id,
                proposal_id=proposal.id,
                detail=proposal.text[:60],
                request_id=request_id,
            )
        else:  # supersede
            old_id = (proposal.related_entry_ids or [None])[0]
            if not old_id or not _fact_exists(store, old_id):
                return {"ok": False, "code": "entry_not_found"}
            if store.is_deleted(old_id):
                return {"ok": False, "code": "entry_deleted"}
            res = _accept(store, agent_id, proposal, text, request_id)
            if not res.get("ok"):
                return res
            entry_dict = res["entry"]
            _mark_superseded(store, old_id, proposal.id)
            superseded.append(old_id)
            _resolve(store, proposal, C.PROPOSAL_SUPERSEDED, entry_id=entry_dict["id"])
            record_change(
                agent_id,
                C.CHANGE_SUPERSEDE,
                entry_id=entry_dict["id"],
                proposal_id=proposal.id,
                detail=f"superseded {old_id}",
                request_id=request_id,
            )
        return {
            "ok": True,
            "proposal": proposal.to_dict(),
            "entry": entry_dict,
            "superseded_ids": superseded,
            "revision": store.revision,
        }


def _resolve(
    store: MemoryStore, proposal: Proposal, status: str, *, entry_id: str | None = None
) -> None:
    proposals = _load_proposals(store)
    row = proposals.get(proposal.id) or {}
    row.update(status=status, resolved_at=time.time(), entry_id=entry_id)
    proposals[proposal.id] = row
    _save_json(store, "proposals.json", proposals)
    proposal.status = status
    proposal.resolved_at = row["resolved_at"]


# --------------------------------------------------------------------------- #
# 自动保存（trigger=automatic / idle / archive）：提炼 → 按许可直接落条目
# --------------------------------------------------------------------------- #

# 提炼未真正消费样本的跳过原因：不写 runs.json（同一幂等键下次可重试），调度方据此不清池
_AUTO_RETRY_SKIPPED = ("model_unavailable", "distill_in_progress", "auto_save_denied")
_AUTO_SAVED_FILE = "auto-saved.json"
