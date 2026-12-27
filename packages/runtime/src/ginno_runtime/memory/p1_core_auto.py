"""智能体私有记忆 P1 —— core 组的自动保存（trigger=automatic / idle / archive）。

从 ``p1_core.py`` 拆出：``auto_save_permission``（三层许可）、``automate_turns``（自动提炼 +
按许可直写条目）、``undo_auto_change``（撤销）、以及禁写键 / 原句支持等护栏。

``p1_core.<名字>`` 上的 monkeypatch（``_RUNNING`` / ``_load_entries`` / ``auto_save_permission`` /
``_run_extraction`` / ``_load_p1_auto`` …）要保持生效，所以本模块对这些名字一律经 ``_p1c`` 取用。
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any

from . import p1_contract as C
from . import p1_core as _p1c
from .auto_evidence import allow_input, supports_fact
from .p1_core_base import (
    _RUNNING_LOCK,
    _SENSITIVE,
    _UNTRUSTED,
    Proposal,
    _dedupe_key,
    _jaccard,
    _tokens,
    _trim_sources,
)
from .p1_core_extract import (
    _classify,
    _clean_candidate_text,
    _reject_reason,
    _sources_for,
    _turn_count,
    _turn_of,
)
from .p1_core_review import _accept, _resolve
from .p1_core_store import (
    _fact_exists,
    _load_proposals,
    _load_runs,
    _new_id,
    _p1_dir,
    _read_json,
    _save_json,
    _set_record,
    fact_of,
    list_changes,
    record_change,
)
from .store import MemoryStore, MemoryStoreError, _lock, agent_store


_log = logging.getLogger("ginno.memory.p1_core")

# --------------------------------------------------------------------------- #
# 自动保存（trigger=automatic / idle / archive）：提炼 → 按许可直接落条目
# --------------------------------------------------------------------------- #

# 提炼未真正消费样本的跳过原因：不写 runs.json（同一幂等键下次可重试），调度方据此不清池
_AUTO_RETRY_SKIPPED = ("model_unavailable", "distill_in_progress", "auto_save_denied")
_AUTO_SAVED_FILE = "auto-saved.json"


def auto_save_permission(agent_id: str, session_ids: list[str] | None = None) -> dict:
    """此刻是否允许自动落条目。**每次调用都现读**全局开关 / 智能体策略 / 会话元数据，不缓存——
    调用方在调模型前与写入前各复核一次，中途被关掉就不写。

    三层都要过，缺一不可：

    * 全局：知识配置 ``capture`` 开；
    * 智能体：策略 ``capture == "auto-save"`` **且** ``write_target == "agent"``（其余模式一律不
      自动保存），智能体存在且未归档；
    * 会话（``session_ids`` 给出时逐个核）：原生模式、身份可信且绑定本智能体、非团队、类型为
      ``main`` 的本人个人会话。任何一层不过 → ``allowed=False``，``blocker`` 说明是哪一层。

    返回 ``{"allowed", "blocker", "sessions": {sid: bool}}``。auto 组不可用按「不允许」处理。
    """
    out: dict[str, Any] = {"allowed": False, "blocker": "", "sessions": {}}
    try:
        policy = _p1c._load_p1_auto().effective_policy(agent_id)
    except Exception:  # noqa: BLE001 — 问不出策略 = 证据不足，不自动写
        _log.exception("p1_auto_policy_failed agent=%s", agent_id)
        out["blocker"] = "policy_unavailable"
        return out
    pol = policy.get("policy") or {}
    if (policy.get("capture_mode") != C.CAPTURE_MODE_AUTO_SAVE or policy.get("blocker")
            or not policy.get("auto_distill_pool") or not policy.get("global_capture")):
        out["blocker"] = "policy_not_auto_save"   # 含全局 auto_summarize / capture 关闭
        return out
    if str(pol.get("capture") or "") != "auto-save" or str(pol.get("write_target") or "") != "agent":
        out["blocker"] = "policy_not_auto_save"   # 面板显示 auto-save 但原始策略并非双开关齐全
        return out
    out["allowed"] = True
    out["read_private"] = bool(pol.get("read_private"))
    for sid in dict.fromkeys(str(s) for s in (session_ids or []) if s):
        out["sessions"][sid] = _session_auto_allowed(sid, agent_id)
    return out


def _session_auto_allowed(session_id: str, agent_id: str) -> bool:
    """原生可信本人个人 ``main`` 会话才允许自动落条目；任何读不到 / 不符都是否。"""
    try:
        from .scope import MODE_NATIVE, resolve_scope
        from ..session_meta import _resolve_session_meta

        scope = resolve_scope(session_id, actor_agent_id=agent_id)
        if (
            not scope.identity_ok or scope.agent_id != agent_id or scope.is_team
            or scope.mode != MODE_NATIVE or not scope.auto_save
        ):
            return False
        meta = _resolve_session_meta(session_id)
        return isinstance(meta, dict) and meta.get("agent_id") == agent_id and meta.get("type") == "main"
    except Exception:  # noqa: BLE001
        return False


def _auto_saved_path(store: MemoryStore) -> Path:
    return _p1_dir(store) / _AUTO_SAVED_FILE


def _load_auto_saved(store: MemoryStore) -> dict[str, dict[str, Any]]:
    data = _read_json(_auto_saved_path(store), {})
    return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}


def _forbidden_keys(store: MemoryStore, proposals: dict[str, dict[str, Any]]) -> list[tuple[str, set[str]]]:
    """不自动写入、也不再进待审的事实键：用户拒绝过的提案 + 撤销过的自动保存 + 已删除条目
    （墓碑条目不在 ``entries()`` 里，``_classify`` 看不到，靠侧车 dedupe_key 拦）。"""
    banned: list[tuple[str, set[str]]] = []
    for item in proposals.values():
        if item.get("status") == C.PROPOSAL_REJECTED and item.get("kind") != C.PROPOSAL_DUPLICATE:
            text = str(item.get("text") or "")
            banned.append((_dedupe_key(text), _tokens(text)))
    for rec in _load_auto_saved(store).values():
        if rec.get("undone"):
            text = str(rec.get("text") or "")
            banned.append((_dedupe_key(text), _tokens(text)))
    dead = set(store.tombstones())
    # Tombstoned entry files outlive the disposable metadata in entries.json.
    if dead:
        banned.extend((_dedupe_key(e.text), set()) for e in store.entries(include_deleted=True) if e.id in dead)
    for eid, rec in _p1c._load_entries(store).items():
        if eid in dead:
            banned.append((str(rec.get("dedupe_key") or ""), set()))
    return [(k, t) for k, t in banned if k]


def _forbidden(text: str, banned: list[tuple[str, set[str]]]) -> bool:
    key = _dedupe_key(text)
    toks = _tokens(text)
    for bkey, btoks in banned:
        if key and key == bkey:
            return True
        if toks and btoks and _jaccard(toks, btoks) >= C.DEDUPE_JACCARD:
            return True
    return False


_OPT_OUT = re.compile(
    r"(?:不要|不许|不用|无需|不必|别|禁止|请勿|勿).{0,32}?"
    r"(?:记住|记下|保存|记录|存储|存入|写入|记入|留存|记忆)|不(?:想|希望).{0,12}(?:记住|保存|记录)|不留痕|不入库|忘掉这|忘记这"
    r"|\b(?:do\s+not|don['’]?t|never|please\s+don't)\s+(?:ever\s+|automatically\s+)?"
    r"(?:remember|save|store|record|retain|memorize|log)\b|\b(?:off the record|forget this)\b", re.I,
)


def allow_automatic_input(user_text: str, assistant_text: str = "") -> bool:
    """Reject protected input before it reaches the automatic memory extractor."""
    return allow_input(user_text, assistant_text) and not _OPT_OUT.search(user_text) and not any(
        _SENSITIVE.search(value) or _UNTRUSTED.search(value) for value in (user_text, assistant_text)
    )


def _unique_correction_target(quote: str, text: str, target: str, existing: list[tuple[str, str]]) -> bool:
    # A model-supplied ID alone cannot establish which existing rule was corrected.
    shared = _tokens(quote) & _tokens(text)
    shared -= {"用户", "偏好", "要求", "以后", "需要", "决定", "使用", "the", "user", "is", "to", "of", "and"}
    matches = [eid for eid, old in existing if len(shared & _tokens(old)) >= 2]
    return matches == [target]


def _quote_supported(cand: dict, turn: dict) -> bool:
    """候选带有用户**原句**（逐字出现在该回合用户消息里）支持；助手说的 / 无引文的不算。"""
    quote = str(cand.get("excerpt") or "").strip()
    user_text = str(turn.get("user_text") or turn.get("content") or "")
    return len(quote) >= C.MIN_USER_QUOTE_CHARS and quote in user_text


def _auto_correct(store: MemoryStore, proposal: Proposal, body: str, expected_revision: int) -> dict:
    """自动纠正 = 原条目**就地更新**（旧说法被新说法替换），旧版本留在变更记录里可撤销。"""
    old_id = (proposal.related_entry_ids or [None])[0]
    target = store.get(old_id) if old_id else None
    if target is None or target.legacy or store.is_deleted(old_id):
        return {"ok": False, "code": "entry_not_found"}
    try:
        updated = store.update(target.id, text=body, expected_revision=expected_revision)
    except Exception as exc:  # noqa: BLE001 — MemoryStoreError：保留其 code
        return {"ok": False, "code": getattr(exc, "code", "store_error"), "detail": str(exc)}
    previous_record = _p1c._load_entries(store).get(target.id)
    old_sources = (previous_record or {}).get("sources") or []
    _set_record(
        store,
        target.id,
        dedupe_key=_dedupe_key(body),
        sources=_trim_sources([*old_sources, *proposal.sources]),
        state=C.FACT_STATE_EFFECTIVE,
        reason="",
        reason_ref=f"proposal:{proposal.id}",
        archived_at=None,
    )
    return {
        "ok": True,
        "entry": fact_of(store, store.get(target.id)).to_dict(),  # type: ignore[arg-type]
        "prev_record": previous_record,
        "prev_text": target.text,
        "prev_revision": target.revision,
        "revision": updated.revision,
    }


def _later_edited(store: MemoryStore, entry_id: str, since: float) -> bool:
    """自动落条目之后，该条目是否被别的动作动过（编辑 / 合并 / 置顶 / 取代 / 归档 / 还原）。"""
    for row in list_changes(store.agent_id or "", limit=10_000):  # type: ignore[arg-type]
        if row.entry_id == entry_id and row.at > since and row.action not in (
            C.CHANGE_AUTO_SAVED, C.CHANGE_AUTO_UNDO,
        ):
            return True
    return False


def undo_auto_change(agent_id: str, change_id: str, *, request_id: str | None = None) -> dict:
    """撤销一条**自动保存 / 自动纠正**（``action == auto_saved``）。

    * 只认本智能体的自动操作：其它动作（capture / accept / edit …）→ ``invalid_action``；
    * 幂等：同 ``request_id`` 重放、或该变更已被撤销 → ``reused=True`` 原样返回；
    * 条目之后被编辑过（revision 变了、或有别的变更记录）→ ``memory_changed``，不覆盖用户的改动；
    * 自动保存 → 删除条目（墓碑，注入立刻不再生效）；自动纠正 → 条目正文回到旧版本。
      两者都把该事实记为「撤销过」，之后同一事实不再自动重建。
    """
    store = agent_store(agent_id)
    with _lock(f"p1:{store.key}"):
        rows = list_changes(agent_id, limit=10_000)
        change = next((r for r in rows if r.id == str(change_id)), None)
        if change is None:
            return {"ok": False, "code": "change_not_found"}
        if change.action != C.CHANGE_AUTO_SAVED:
            return {"ok": False, "code": "invalid_action", "detail": "only auto_saved changes can be undone here"}
        if request_id and any(
            r.action == C.CHANGE_AUTO_UNDO and r.request_id == request_id and r.entry_id == change.entry_id
            for r in rows
        ):
            return {"ok": True, "reused": True, "action": "none", "entry": None, "undo_of": change.id}
        if any(
            r.action == C.CHANGE_AUTO_UNDO and r.entry_id == change.entry_id
            and r.proposal_id == change.proposal_id and r.at > change.at
            for r in rows
        ):
            return {"ok": True, "reused": True, "action": "none", "entry": None, "undo_of": change.id}
        saved = _load_auto_saved(store).get(change.id)
        entry_id = str(change.entry_id or (saved or {}).get("entry_id") or "")
        if not saved or not entry_id:
            return {"ok": False, "code": "invalid_action", "detail": "auto-saved record missing"}
        entry = store.get(entry_id)
        if entry is None:
            return {"ok": False, "code": "entry_not_found"}
        if entry.revision != int(saved.get("revision") or -1) or _later_edited(store, entry_id, change.at):
            return {"ok": False, "code": "memory_changed", "current_revision": entry.revision}
        restore = saved.get("kind") == "correct" and bool(str(saved.get("prev_text") or "").strip())
        try:
            if restore:
                restored = store.update(entry_id, text=str(saved["prev_text"]), expected_revision=entry.revision)
            else:
                store.delete(entry_id, expected_revision=entry.revision)
        except MemoryStoreError as exc:
            if exc.code == "revision_conflict":
                return {"ok": False, "code": "memory_changed"}
            return {"ok": False, "code": exc.code}
        if restore:
            metadata = _p1c._load_entries(store)
            if isinstance(saved.get("prev_record"), dict):
                metadata[entry_id] = saved["prev_record"]
            else:
                metadata.pop(entry_id, None)
            _save_json(store, "entries.json", metadata)
            action = "restored"
            fact = fact_of(store, restored, metadata).to_dict()
        else:
            action = "deleted"
            fact = None
        records = _load_auto_saved(store)
        records[change.id] = {**records.get(change.id, {}), "undone": True, "undone_at": time.time()}
        _save_json(store, _AUTO_SAVED_FILE, records)
        undo_id = record_change(
            agent_id,
            C.CHANGE_AUTO_UNDO,
            entry_id=entry_id,
            proposal_id=change.proposal_id,
            session_id=change.session_id,
            detail=f"{action} {str(saved.get('text') or '')[:60]}",
            request_id=request_id,
            trigger=C.TRIGGER_AUTOMATIC,
            run_id=change.run_id,
            entry_ids=[entry_id] if action == "deleted" else [],
            undo_of=change.id,
        )
        return {"ok": True, "reused": False, "action": action, "entry": fact, "entry_id": entry_id,
                "change_id": undo_id, "undo_of": change.id}


def automate_turns(
    agent_id: str,
    *,
    turns: list[dict],
    trigger: str,
    idempotency_key: str,
    kinds: list[str] | None = None,
) -> dict:
    """自动路径的提炼 + 落条目（工作线程里同步调用；``asyncio.to_thread`` 友好）。

    与 ``propose_facts`` 共用抽取、清洗、分类、来源，只在最后一步不同：

    * 可靠新事实（置信度 ≥ ``AUTO_SAVE_MIN_CONFIDENCE``、有用户原句支持、非禁写）→ 直接建条目；
    * 纠正：模型指明 ``corrects`` 且**唯一**对应一条现存有效条目，并有用户原句支持 → 就地更新；
    * 其余（置信度不够的、conflict、指向不唯一的纠正）→ 待审提案，绝不直写；
    * 用户拒绝过 / 撤销过 / 已删除（墓碑）/ 重复的事实 → 不写也不进待审。

    许可在调模型前与写入前各复核一次（``auto_save_permission``）；模型失败、已有提炼在跑、许可
    不成立都不写 runs.json —— 同一 ``idempotency_key`` 可重试，调度方据此不清池。

    返回 ``propose_facts`` 的结果字典，另加 ``saved_ids``（新建或就地更新的条目）、
    ``pending_ids``（待审提案）、``corrected_ids``（就地纠正的条目）。
    """
    if trigger not in C.AUTO_SAVE_TRIGGERS:
        return {"ok": False, "code": "invalid_action", "detail": f"trigger {trigger!r} cannot auto-save"}
    turns = [t for t in (turns or []) if isinstance(t, dict)]
    want = [k for k in (kinds or C.DEFAULT_AUTO_KINDS) if k in C.FACT_KINDS] or list(C.DEFAULT_AUTO_KINDS)
    store = agent_store(agent_id)
    pid = f"p1:{store.key}"
    run_key = str(idempotency_key or "")
    samples = _turn_count(turns)
    session_ids = [str(t.get("session_id") or "") for t in turns if t.get("session_id")]

    with _lock(pid):
        if run_key:
            prior = _load_runs(store).get(run_key)
            if prior:
                return _auto_reused(store, prior)
        with _RUNNING_LOCK:
            if agent_id in _p1c._RUNNING:
                return _auto_skipped(store, run_key, trigger, samples, "distill_in_progress")
            _p1c._RUNNING.add(agent_id)

    try:
        if not samples:
            return _auto_finish(store, run_key, trigger, samples, "too_few_samples")
        # 闸 1（调模型前）：许可不成立就不花这次模型调用
        perm = _p1c.auto_save_permission(agent_id, session_ids)
        if not perm["allowed"]:
            return _auto_skipped(store, run_key, trigger, samples, "auto_save_denied")
        turns = [t for t in turns if perm["sessions"].get(str(t.get("session_id") or ""), False)]
        if not _turn_count(turns):
            return _auto_skipped(store, run_key, trigger, samples, "auto_save_denied")
        turns = [t for t in turns if allow_automatic_input(
            str(t.get("user_text") or t.get("content") or ""), str(t.get("assistant_text") or ""))]
        if not turns:
            return _auto_finish(store, run_key, trigger, samples, "nothing_extracted")
        records_now = _p1c._load_entries(store)
        existing = [
            (e.id, e.text)
            for e in store.entries()
            if str((records_now.get(e.id) or {}).get("state") or C.FACT_STATE_EFFECTIVE)
            == C.FACT_STATE_EFFECTIVE
        ][:50]
        if not perm.get("read_private"):
            existing = []
        raw = _p1c._run_extraction(want, turns, existing)
        if raw is None:
            return _auto_skipped(store, run_key, trigger, samples, "model_unavailable")

        with _lock(pid), _lock(store.key):
            # 闸 2（写入前）：策略 / 全局开关 / 会话在模型调用期间可能已改，复核后不再写条目
            perm2 = _p1c.auto_save_permission(agent_id, session_ids)
            if (not perm2["allowed"] or (existing and not perm2.get("read_private"))
                    or not all(perm2["sessions"].get(t["session_id"]) for t in turns)):
                return _auto_skipped(store, run_key, trigger, samples, "auto_save_denied")
            # Validate before any candidate can write a pending proposal or audit row.
            try:
                store._validated_index()
            except MemoryStoreError as exc:
                return {"ok": False, "code": exc.code}
            records = _p1c._load_entries(store)
            proposals = _load_proposals(store)
            banned = _forbidden_keys(store, proposals)
            run_id = _new_id("run")
            base_revision = store.revision
            created: list[Proposal] = []
            seen: dict[str, int] = {}
            pending_index: dict[tuple, str] = {
                (_dedupe_key(item["text"]), item["kind"], tuple(item.get("related_entry_ids") or [])): pid_
                for pid_, item in proposals.items()
                if item.get("status") == C.PROPOSAL_PENDING
            }
            saved: dict[str, dict[str, Any]] = {}
            auto_records = _load_auto_saved(store)
            first_session = session_ids[0] if session_ids else None
            for cand in raw:
                kind = str(cand.get("kind") or "")
                text = _clean_candidate_text(str(cand.get("text") or ""))
                try:
                    confidence = float(cand.get("confidence"))
                except (TypeError, ValueError):
                    continue
                if kind not in want or not C.EXTRACT_MIN_CONFIDENCE <= confidence <= 1 or not text:
                    continue
                if _reject_reason(text, turns):
                    continue
                if cand.get("role") != "user":
                    continue  # 助手说的（臆测 / 复述）不自动写
                turn = _turn_of(cand, turns)
                if turn is None or not perm2["sessions"].get(str(turn.get("session_id") or ""), False):
                    continue
                quoted = _quote_supported(cand, turn)
                correction_id = str(cand.get("corrects") or "")
                supported = quoted and supports_fact(
                    str(turn.get("user_text") or ""), str(cand.get("excerpt") or ""), text,
                    previous=dict(existing).get(correction_id) if kind == C.FACT_KIND_CORRECTION else None,
                )
                key = _dedupe_key(text)
                if key in seen:  # 同批重复：合并来源
                    if not supported:
                        continue
                    prev = created[seen[key]]
                    prev.sources = _trim_sources([*prev.sources, *_sources_for(turn, "user", str(cand.get("excerpt") or "")[:280])])
                    proposals[prev.id]["sources"] = prev.sources
                    accepted_id = proposals[prev.id].get("entry_id")
                    if accepted_id:
                        current = _p1c._load_entries(store).get(accepted_id) or {}
                        refs = current.get("sources") or []
                        _set_record(store, accepted_id, sources=_trim_sources(
                            refs + [src for src in prev.sources if src not in refs]
                        ))
                    continue
                if _forbidden(text, banned):
                    continue
                pkind, related = _classify(text, store, records, str(cand.get("corrects") or "") or None)
                if pkind == C.PROPOSAL_DUPLICATE:
                    banned.append((key, _tokens(text)))
                    prop = Proposal(
                        id=_new_id("prop"), agent_id=agent_id, kind=pkind, fact_kind=kind, text=text,
                        status=C.PROPOSAL_REJECTED, trigger=trigger, confidence=round(confidence, 3),
                        sources=_sources_for(turn, "user", str(cand.get("excerpt") or "")[:280]),
                        related_entry_ids=related, base_revision=base_revision, run_id=run_id,
                        resolved_at=time.time(),
                    )
                    created.append(prop)
                    proposals[prop.id] = prop.to_dict()
                    seen[key] = len(created) - 1
                    continue
                sources = _sources_for(turn, "user", str(cand.get("excerpt") or "")[:280])
                index_key = (key, pkind, tuple(related))
                previous_id = pending_index.get(index_key)
                if previous_id is not None:
                    # 跨触发去重：同一事实已有待审提案 → 只补来源，不再建第二条待审
                    prev_row = proposals[previous_id]
                    refs = prev_row.get("sources") or []
                    prev_row["sources"] = _trim_sources(refs + [r for r in sources if r not in refs])
                    continue
                reliable = supported and confidence >= C.AUTO_SAVE_MIN_CONFIDENCE
                auto_kind = ""
                if pkind == C.PROPOSAL_NEW and kind != C.FACT_KIND_CORRECTION and reliable:
                    auto_kind = "save"   # 模型说是「纠正」却对不上任何现存条目：只进待审，不当新事实直写
                elif pkind == C.PROPOSAL_CORRECTION and kind == C.FACT_KIND_CORRECTION and len(related) == 1 and reliable:
                    target = store.get(related[0])
                    if (target and dict(existing).get(target.id) == target.text
                            and _unique_correction_target(str(cand["excerpt"]), text, target.id, [
                                (e.id, e.text) for e in store.entries()
                                if records.get(e.id, {}).get("state", C.FACT_STATE_EFFECTIVE) == C.FACT_STATE_EFFECTIVE
                            ])):
                        auto_kind = "correct"
                prop = Proposal(
                    id=_new_id("prop"), agent_id=agent_id, kind=pkind, fact_kind=kind, text=text,
                    status=C.PROPOSAL_PENDING, trigger=trigger, confidence=round(confidence, 3),
                    sources=sources, related_entry_ids=related, base_revision=base_revision, run_id=run_id,
                )
                created.append(prop)
                seen[key] = len(created) - 1
                if auto_kind == "save":
                    res = _accept(store, agent_id, prop, None, None)
                elif auto_kind == "correct":
                    res = _auto_correct(store, prop, text, target.revision)
                else:
                    res = {"ok": False}
                if not res.get("ok"):
                    proposals[prop.id] = prop.to_dict()
                    pending_index[index_key] = prop.id
                    if prop.kind != C.PROPOSAL_DUPLICATE:   # 待审提案也进变更记录（与 propose_facts 一致）
                        record_change(
                            agent_id, C.CHANGE_PROPOSE, proposal_id=prop.id,
                            session_id=(sources[0].get("session_id") if sources else None) or first_session,
                            detail=prop.text[:60], request_id=(f"{run_key}:propose:{prop.id}" if run_key else None),
                        )
                    continue
                _save_json(store, "proposals.json", proposals)   # 先落完整提案行，再标记 accepted
                _resolve(store, prop, C.PROPOSAL_ACCEPTED, entry_id=res["entry"]["id"])
                proposals[prop.id] = {**prop.to_dict(), "entry_id": res["entry"]["id"]}
                # 一条 auto_saved 记录 = 一个落库条目（撤销以条目为单位）；trigger/run_id/entry_ids 让面板能
                # 回源与撤销，saved_count 恒为 1、pending_count 恒为 0（整批的待审条数由 auto_saved 事件带）。
                change_id = record_change(
                    agent_id,
                    C.CHANGE_AUTO_SAVED,
                    entry_id=res["entry"]["id"],
                    proposal_id=prop.id,
                    session_id=(sources[0].get("session_id") if sources else None) or first_session,
                    detail=f"{trigger}:{auto_kind}:{prop.fact_kind} {text[:60]}",
                    request_id=run_key or None,
                    trigger=C.TRIGGER_AUTOMATIC,
                    run_id=run_id,
                    entry_ids=[res["entry"]["id"]],
                    saved_count=1,
                )
                saved[prop.id] = {
                    "entry_id": res["entry"]["id"], "proposal_id": prop.id, "kind": auto_kind,
                    "text": text, "prev_text": res.get("prev_text") or "",
                    "prev_record": res.get("prev_record"),
                    "revision": res["entry"].get("revision", 1),
                    "trigger": trigger, "run_id": run_id, "at": time.time(), "undone": False,
                }
                if change_id:
                    auto_records[change_id] = saved[prop.id]
            _save_json(store, "proposals.json", proposals)
            _save_json(store, _AUTO_SAVED_FILE, auto_records)
            saved_ids = [rec["entry_id"] for rec in saved.values()]
            pending_ids = [
                p.id for p in created if p.id not in saved and p.kind != C.PROPOSAL_DUPLICATE
            ]
            skipped = "" if created else "nothing_extracted"
            if run_key:
                _save_json(store, "runs.json", {
                    **_load_runs(store),
                    run_key: {
                        "run_id": run_id, "at": time.time(), "trigger": trigger, "samples": samples,
                        "proposal_ids": [p.id for p in created], "skipped": skipped,
                        "saved_ids": saved_ids, "pending_ids": pending_ids,
                    },
                })
        return {
            "ok": True,
            "run_id": run_id,
            "proposals": [{**p.to_dict(), "entry_id": (proposals.get(p.id) or {}).get("entry_id")} for p in created],
            "samples": samples,
            "skipped": skipped,
            "reused": False,
            "saved_ids": saved_ids,
            "pending_ids": pending_ids,
            "corrected_ids": [rec["entry_id"] for rec in saved.values() if rec["kind"] == "correct"],
        }
    finally:
        with _RUNNING_LOCK:
            _p1c._RUNNING.discard(agent_id)


def _auto_reused(store: MemoryStore, prior: dict) -> dict:
    """同一幂等键重放：返回上次运行（条目被删 / 提案被处理后按现状过滤，不重复写）。"""
    proposals = _load_proposals(store)
    rows = [proposals.get(pid_) for pid_ in prior.get("proposal_ids", [])]
    rows = [{**Proposal.from_dict(r).to_dict(), "entry_id": r.get("entry_id")} for r in rows if r]
    saved = [eid for eid in prior.get("saved_ids", []) if _fact_exists(store, eid)]
    pending = [r["id"] for r in rows if r.get("status") == C.PROPOSAL_PENDING]
    return {
        "ok": True,
        "run_id": prior.get("run_id") or "",
        "proposals": rows,
        "samples": int(prior.get("samples") or 0),
        "skipped": str(prior.get("skipped") or ""),
        "reused": True,
        "saved_ids": saved,
        "pending_ids": pending,
        "corrected_ids": [],
    }


def _auto_skipped(store: MemoryStore, run_key: str, trigger: str, samples: int, why: str) -> dict:
    """可重试的跳过：不写 runs.json（同键下次再来），调用方据此保留输入。"""
    return {"ok": True, "run_id": "", "proposals": [], "samples": samples, "skipped": why,
            "reused": False, "saved_ids": [], "pending_ids": [], "corrected_ids": []}


def _auto_finish(store: MemoryStore, run_key: str, trigger: str, samples: int, why: str) -> dict:
    out = _auto_skipped(store, run_key, trigger, samples, why)
    if run_key:
        with _lock(f"p1:{store.key}"):
            runs = _load_runs(store)
            if run_key not in runs:
                runs[run_key] = {"run_id": "", "at": time.time(), "trigger": trigger, "samples": samples,
                                 "proposal_ids": [], "skipped": why, "saved_ids": [], "pending_ids": []}
                _save_json(store, "runs.json", runs)
    return out
