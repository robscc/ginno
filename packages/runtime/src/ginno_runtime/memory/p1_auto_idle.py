"""记忆 P1 自动触发 —— 空闲自动提炼与变更通知（auto 组的 idle 半区）。

从 ``p1_auto.py`` 拆出：``idle_state`` / ``maybe_idle_distill``（空闲窗口自动提炼）、池样本与
回合的**可信配对**（``_proven_pair`` / ``_pool_turns``）、以及 ``memory.changed`` 通知
（``_notify_changed`` / ``_notify_proposals`` / ``_notify_auto_saved``）。

``p1_auto.<名字>`` 上的 monkeypatch 与进程内状态读写要保持生效，所以本模块对这些名字一律经
``_pa`` 取用。
"""

from __future__ import annotations

import inspect
import time
from typing import Any

from . import p1_auto as _pa
from .p1_contract import DEFAULT_P1_CONFIG, MIN_AUTO_SAMPLES, TRIGGER_IDLE
from .pool import clear_pool, read_pool, sanitize_for_memory
from .scope import MODE_NATIVE
from .store import valid_agent_id


def idle_state(agent_id: str, *, now: float | None = None) -> dict:
    """空闲自动提炼的当前状态（契约 §2.3）。

    活动时间 = 本人个人会话（含已归档）meta 的最大 ``updated``。blocked 优先级：
    disabled → not_due(无活动) → running → not_due(未到点) → pool_too_small → distill_in_progress。
    在契约枚举之外另给 ``auto_off``：采集模式为 off 或全局自动提炼关闭时同样按 disabled 处理
    （用户关了采集 / 自动提炼，自动路径就不该再把旧样本送去模型）。
    """
    from ..server_shared import _RUNNING_TURNS

    now = time.time() if now is None else float(now)
    cfg = _pa._config(agent_id)
    enabled = bool((cfg or {}).get("idle_distill"))
    minutes = int((cfg or {}).get("idle_minutes") or DEFAULT_P1_CONFIG["idle_minutes"])
    state: dict[str, Any] = {
        "enabled": enabled, "minutes": minutes, "last_activity_at": None, "due_at": None,
        "due": False, "blocked": "", "auto_off": False,
    }

    def _blocked(reason: str) -> dict:
        state["blocked"] = reason
        return state

    policy = _pa.effective_policy(agent_id)
    state["capture_mode"] = policy["capture_mode"]
    if cfg is None:
        state["unavailable"] = "p1_core"
        return _blocked("disabled")
    if not enabled:
        return _blocked("disabled")
    if not _pa._auto_allowed(policy):
        state["auto_off"] = True
        return _blocked("disabled")
    rows = _pa._own_sessions(agent_id, include_archived=True)
    if rows is None:
        state["unavailable"] = "p1_history"
        return _blocked("disabled")
    stamps = [float(r.get("updated") or 0) for r in rows]
    last = max(stamps) if stamps else None
    state["last_activity_at"] = last
    if last is None:
        return _blocked("not_due")
    due_at = last + minutes * 60
    state["due_at"] = due_at
    if any(str(r.get("session_id")) in _RUNNING_TURNS for r in rows):
        return _blocked("running")
    if now < due_at:
        return _blocked("not_due")
    if len(_pa._pool_turns(agent_id, read_pool(agent_id))) < MIN_AUTO_SAMPLES:
        return _blocked("pool_too_small")
    if _pa._distill_running(agent_id) or _pa.auto_turn_pending(agent_id):
        return _blocked("distill_in_progress")  # 后台回合循环正在处理同一批样本：不重复送模型
    if _pa._native_draft_pending(agent_id):
        return _blocked("draft_pending")  # 同一批池样本已是原生待审草稿：不重复提炼、不清池
    state["due"] = True
    return state


def _native_draft_pending(agent_id: str) -> bool:
    """原生私有池阈值提炼已产出**待审草稿**（``maybe_auto_distill_private`` → ``build_agent_draft``）。
    这批池样本正等用户审核，P1 空闲提炼不得把它们再送一次模型，更不能把它们清出池。"""
    try:
        from .agent_drafts import list_agent_drafts

        return bool(list_agent_drafts(agent_id, status="pending"))
    except Exception:  # noqa: BLE001 — 读不出草稿状态 = 按有草稿处理（宁可不动池）
        _pa._log.exception("p1_native_draft_check_failed agent=%s", agent_id)
        return True


def _proven_pair(sample: dict) -> dict | None:
    """池样本自带的**可信**配对证据（采集时由 finalize 写入，契约 §9.5）。

    只有 ``user_message_id`` 与 ``capture_proof`` 齐全、且证明写明「采集时全局开关开着、策略不是
    off、会话是原生模式」才返回成对回合（用户行 id == turn_id，用户原文来自样本自身，不读
    checkpoint、不比时间窗、不比文本）。缺任何一项 → ``None``：**没有证据就不配对**。"""
    proof = sample.get("capture_proof")
    umid = sample.get("user_message_id")
    if not isinstance(proof, dict) or not umid:
        return None
    if not proof.get("global") or proof.get("policy") not in {"auto", "auto-save"}:
        return None
    if str(proof.get("mode") or "") != MODE_NATIVE:
        return None
    try:
        at = float(sample.get("timestamp") or 0)
    except (TypeError, ValueError):
        at = 0.0
    return {
        "turn_id": str(umid),
        "user_message_id": str(umid),
        "user_text": sanitize_for_memory(str(sample.get("user_text") or "")),
        "assistant_text": sanitize_for_memory(str(sample.get("content") or "")),
        "at": at,
    }


def _pool_turns(agent_id: str, samples: list[dict]) -> list[dict]:
    """Only pair proven samples from sessions that still allow native capture."""
    turns: list[dict] = []
    allowed: dict[str, bool] = {}
    busy = _pa.auto_turn_busy(agent_id)
    for sample in sorted(samples, key=lambda s: float(s.get("timestamp") or 0), reverse=True):
        sid = str(sample.get("session_id") or "")
        pair = _pa._proven_pair(sample)
        if not sid or pair is None:
            continue
        if f"{sid}:{pair['user_message_id']}" in busy:
            continue  # 后台回合循环正在处理这条样本
        if sid not in allowed:
            allowed[sid] = _pa._own_personal_native(sid, agent_id)
        if allowed[sid]:
            turns.append({**pair, "session_id": sid, "pool_ids": [str(sample.get("id") or "")]})
            if len(turns) >= _pa.MAX_IDLE_SAMPLES:
                break
    turns.reverse()
    return turns


async def _notify_changed(agent_id: str, draft: bool, **extra: Any) -> None:
    """``memory.changed``：契约要求统一经 ``api.memory._notify_memory_changed(draft, **extra)``；
    api 组的关键字透传未合并时退化为同 payload 的 ``_push_global_event``。"""
    payload = {
        "draft": bool(draft), "agent_id": agent_id, "action": extra.get("action"), "entry_id": None,
        "proposal_id": None, "session_id": None, "turn_id": None, "request_id": None, **extra,
    }
    try:
        from ..api.memory import _notify_memory_changed

        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in inspect.signature(_notify_memory_changed).parameters.values()):
            await _notify_memory_changed(draft=bool(draft), **{k: v for k, v in payload.items() if k != "draft"})
            return
    except ImportError:
        pass
    try:
        from ..server_shared import _push_global_event

        await _push_global_event("memory.changed", payload)
    except Exception:  # noqa: BLE001 — 事件只是加速器，发不出去不影响已落盘的结果
        _pa._log.debug("memory_changed_push_failed", exc_info=True)




async def maybe_idle_distill(agent_id: str, *, now: float | None = None) -> dict | None:
    """空闲自动提炼（契约 §2.3）。不到点 / 被阻断 / 已有一轮在跑 → None 且零写入。"""
    if not valid_agent_id(agent_id):
        return None
    with _pa._pass_guard() as held:
        if not held:
            return None
        return await _pa._idle_distill_inner(agent_id, now=now)


async def _idle_distill_inner(agent_id: str, *, now: float | None = None, emit: bool = True) -> dict | None:
    """幂等键 ``idle:{agent_id}:{int(due_at)}``：重启后同一空闲窗口复用上一次运行；
    可重试跳过后的第 n 次重试用 ``…#retry<n>``（否则永远 reused 上次的失败）。

    运行真正完成（非复用、非模型不可用、非已有提炼在跑）后，只清掉这次带去的池样本——
    避免每个 tick 把同一批样本再送一次模型；
    需重试的跳过原因下样本原样保留。永不直写：auto-save 模式也只产提案。
    """
    state = _pa.idle_state(agent_id, now=now)
    if not state["due"]:
        return None
    base = f"idle:{agent_id}:{int(state['due_at'])}"
    samples = read_pool(agent_id)
    if len(samples) < MIN_AUTO_SAMPLES:
        return None
    turns = _pa._pool_turns(agent_id, samples)
    automatic = _pa._automatic_now(agent_id)
    # 同一自动应用规则：有「采集时即全自动」证明的回合走自动写入；先审期间采集的回合照旧只产提案。
    strict = {str(s.get("id") or "") for s in samples if _pa._auto_proof(s)}
    auto_sessions = {str(t["session_id"]) for t in turns if all(i in strict for i in t["pool_ids"])}
    still_auto = {sid: _pa._own_personal_native(sid, agent_id, auto_save=True) for sid in auto_sessions}
    auto_turns = [t for t in turns if automatic and all(i in strict for i in t["pool_ids"])
                  and still_auto[str(t["session_id"])]]
    review_turns = [t for t in turns if t not in auto_turns]
    if len(auto_turns) < MIN_AUTO_SAMPLES and len(review_turns) < MIN_AUTO_SAMPLES:
        return None
    kinds = [str(k) for k in ((_pa._config(agent_id) or {}).get("auto_kinds") or []) if k] or None
    result: dict | None = None
    rbase = f"{base}:review" if auto_turns else base
    if auto_turns and not _pa._retry_exhausted(base):   # 两条腿各数各的重试：停手的那条不再打模型
        result = await _pa._distill(agent_id, trigger=TRIGGER_IDLE, turns=auto_turns, key=_pa._attempt_key(base),
                                kinds=kinds, automatic=True)
        _pa._settle_key(base, result)
        if result.get("skipped") == _pa._DENIED:
            # Permission changed mid-run. Do not send the same inputs down a second path.
            return result
        elif _pa._finished(result) and result.get("skipped") != "too_few_samples":
            clear_pool(agent_id=agent_id, entry_ids={i for turn in auto_turns for i in turn["pool_ids"] if i})
            if emit:
                await _pa._notify_auto_saved(agent_id, result)
    if review_turns and not _pa._retry_exhausted(rbase):
        review = await _pa._distill(agent_id, trigger=TRIGGER_IDLE, turns=review_turns,
                                key=_pa._attempt_key(rbase), kinds=kinds, automatic=False)
        _pa._settle_key(rbase, review)
        if _pa._finished(review) and review.get("skipped") != "too_few_samples":
            # 只清这次真正带去、且被运行消费的样本；证明不成立的样本原样留在池里（不重放、也不静默丢弃）
            clear_pool(agent_id=agent_id, entry_ids={i for turn in review_turns for i in turn["pool_ids"] if i})
            if emit:
                await _pa._notify_proposals(agent_id, review, session_id=None)
        result = review if result is None else result
    return result


def _first_proposal_id(result: dict) -> str | None:
    for proposal in result.get("proposals") or []:
        if isinstance(proposal, dict):
            if proposal.get("kind") == "duplicate" or proposal.get("status", "pending") != "pending":
                continue
            if proposal.get("id"):
                return str(proposal["id"])
        elif proposal:
            return str(proposal)
    return None


async def _notify_proposals(agent_id: str, result: dict, *, session_id: str | None) -> None:
    """只有**运行成功且有提案**才算「有变更」：失败（``ok`` 非 True / ``error``）、被跳过（模型不可用、
    没提取出东西、样本太少）都不发成功通知。复用旧运行仍有提案时照发——那是重启前没来得及
    通知的真实变更，补发一次。"""
    if result.get("ok") and not result.get("error") and not result.get("skipped") and _pa._first_proposal_id(result):
        await _pa._notify_changed(agent_id, True, action="propose", proposal_id=_pa._first_proposal_id(result),
                              session_id=session_id)


async def _notify_auto_saved(agent_id: str, result: dict, *, batch: str | None = None) -> None:
    """全自动提炼成功后的 ``memory.changed``：``action=auto_saved``、agent_id、entry_id、saved_count、
    pending_count、run_id——**不带正文**。没有保存也没有待审（``nothing_extracted`` 等）= 无变化，
    不打扰。有待审提案时沿用 ``propose``。同一批（``batch``）本进程只通知一次。"""
    if not result.get("ok") or not _pa._finished(result):
        return
    saved = [str(i) for i in (result.get("saved_ids") or []) if i]
    pending = [str(i) for i in (result.get("pending_ids") or []) if i]
    if batch:
        with _pa._AUTO_LOCK:
            if batch in _pa._AUTO_NOTIFIED:
                return
            if len(_pa._AUTO_NOTIFIED) > 1000:
                _pa._AUTO_NOTIFIED.clear()
            _pa._AUTO_NOTIFIED.add(batch)
    if saved:
        await _pa._notify_changed(agent_id, False, action="auto_saved", entry_id=saved[0], saved_count=len(saved),
                              pending_count=len(pending), run_id=result.get("run_id"))
    if pending:
        await _pa._notify_proposals(agent_id, result, session_id=None)
