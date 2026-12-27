"""记忆 P1 自动触发 —— 会话归档触发与条目保管（auto 组的 archive 半区）。

从 ``p1_auto.py`` 拆出：``maybe_archive_distill`` / ``maybe_archive_distill_async``（归档后的一次性
提炼，``p1/archived-done.json`` 打标记）、``snapshot_archive_baseline``、同步包装 ``_run_sync``，
以及 ``sweep_stale_entries`` / ``_sweep_entries_once``（``archive_after_days`` 条目保管）。

``p1_auto.<名字>`` 上的 monkeypatch 与进程内状态读写要保持生效，所以本模块对这些名字一律经
``_pa`` 取用。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

from . import p1_auto as _pa
from .capture import _auto_ids, proven_turns, read_capture_evidence
from .p1_contract import (
    FACT_STATE_ARCHIVED,
    FACT_STATE_EFFECTIVE,
    MAX_HISTORY_TURNS_PER_SESSION,
    MIN_AUTO_SAMPLES,
    TRIGGER_ARCHIVE,
)
from .scope import MODE_NATIVE
from .store import _lock, agent_store, valid_agent_id


def _done_path(agent_id: str) -> Path:
    return agent_store(agent_id).work_dir / "p1" / "archived-done.json"


def _read_done(agent_id: str) -> dict[str, Any]:
    try:
        data = json.loads(_pa._done_path(agent_id).read_text(encoding="utf-8") or "{}")
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _mark_done(agent_id: str, session_id: str, run_id: str | None) -> dict[str, Any]:
    """打归档提炼标记（``{session_id: run_id}``；``None`` = 检查过、无需提炼）。
    在 ``store._lock(f"p1:{agent_id}")`` 内原子写，重复调用结果相同。"""
    with _lock(f"p1:{agent_id}"):
        done = _pa._read_done(agent_id)
        if session_id in done:
            return done
        done[session_id] = run_id
        path = _pa._done_path(agent_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(done, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return done




async def maybe_archive_distill_async(agent_id: str) -> list[dict]:
    """会话归档触发（契约 §2.3）。采集 / 自动提炼关闭、归档提炼未启用、api 不可用或已有一轮在跑 → []。"""
    if not valid_agent_id(agent_id):
        return []
    with _pa._pass_guard() as held:
        if not held:
            return []
        return await _pa._archive_distill_inner(agent_id)


def snapshot_archive_baseline(agent_id: str) -> list[str]:
    """归档提炼从关 → 开的那一刻调用：把**此刻已归档**的本人会话全部打上 ``pre-enable`` 标记。

    归档触发只处理「启用之后新归档」的会话，不默认倒扫历史（历史会话里的回合很可能是在采集关闭 /
    Hindsight 模式下产生的，没有采集证据）。只读会话索引，不读 checkpoint。返回被标记的会话 id。"""
    rows = _pa._own_sessions(agent_id, include_archived=True)
    marked: list[str] = []
    done = _pa._read_done(agent_id)
    for row in rows or []:
        sid = str(row.get("session_id") or "")
        if sid and row.get("archived") and sid not in done:
            _pa._mark_done(agent_id, sid, _pa.BASELINE_MARK)
            marked.append(sid)
    return marked


def _has_explicit_fact(turns: list[dict]) -> bool:
    """短会话是否值得提炼：用户消息里有**明确**的偏好 / 约束 / 纠正说法（见 ``_EXPLICIT_FACT``）。

    系统自动归档的会话本就 ≤2 条消息，永远够不到 ``MIN_AUTO_SAMPLES``；没有这道闸门它们只会
    空转，有了它「有明确可提炼事实」的短会话也能产出待审候选（是否真是事实仍由模型 + 审核决定）。"""
    for turn in turns:
        text = str(turn.get("user_text") or "").strip()
        if len(text) >= _pa.ARCHIVE_MIN_SHORT_FACT_CHARS and _pa._EXPLICIT_FACT.search(text):
            return True
    return False


async def _archive_distill_inner(agent_id: str, *, emit: bool = True) -> list[dict]:
    """归档触发（契约 §2.3）。三道闸都要过才会读 checkpoint、调模型：

    1. 策略闸：有效采集模式不是 off（仅显式 = 不自动）、全局自动提炼开着；
    2. 开关闸：P1 配置 ``archive_distill`` 显式打开（默认关），且该会话在启用**之后**归档
       （启用前已归档的已由 ``snapshot_archive_baseline`` 打 ``pre-enable`` 标记）；
    3. 证据闸：会话有采集证据（``capture-evidence.json``），且只提炼到最后一条**被证明允许采集**
       的用户消息为止——采集关闭 / Hindsight 期间的消息不会被重放。
    """
    policy = _pa.effective_policy(agent_id)
    cfg = _pa._config(agent_id)
    rows = _pa._own_sessions(agent_id, include_archived=True) if _pa._auto_allowed(policy) and (cfg or {}).get("archive_distill") else None
    if not rows:
        return []
    done = _pa._read_done(agent_id)
    out: list[dict] = []
    runs = 0
    candidates = sorted(rows, key=lambda r: -float(r.get("updated") or 0))
    for row in candidates:
        sid = str(row["session_id"])
        if not row.get("archived") or sid in done:
            continue
        if row.get("memory_mode", MODE_NATIVE) != MODE_NATIVE:
            _pa._mark_done(agent_id, sid, _pa.DONE_NO_RUN)  # hindsight 不自动双写；off 不采集也不提炼
            out.append({"session_id": sid, "ok": True, "skipped": "mode_not_native", "samples": 0})
            continue
        if not _pa._own_personal_native(sid, agent_id):
            continue
        evidence = read_capture_evidence(agent_id, sid)
        if not evidence.get("user_message_id"):
            _pa._mark_done(agent_id, sid, _pa.DONE_NO_RUN)   # 没有采集证据：不读 checkpoint、不倒扫
            out.append({"session_id": sid, "ok": True, "skipped": "no_capture_evidence", "samples": 0})
            continue
        all_turns = await _pa._session_turns(sid, agent_id, limit=MAX_HISTORY_TURNS_PER_SESSION)
        turns = proven_turns(evidence, all_turns)
        if not turns:
            _pa._mark_done(agent_id, sid, _pa.DONE_NO_RUN)   # 被证明的消息已不在历史里（已压缩 / 已删）
            out.append({"session_id": sid, "ok": True, "skipped": "evidence_not_in_history", "samples": 0})
            continue
        short = len(turns) < MIN_AUTO_SAMPLES
        if short and not _pa._has_explicit_fact(turns):
            _pa._mark_done(agent_id, sid, _pa.DONE_NO_RUN)   # 检查过、无需提炼：不再每个 tick 重读 checkpoint
            out.append({"session_id": sid, "ok": True, "skipped": "too_few_turns", "samples": len(turns)})
            continue
        if runs >= _pa.MAX_ARCHIVE_RUNS_PER_PASS:
            continue  # 留给下一轮（资源上限）
        runs += 1
        # 同一自动应用规则：证据行 auto_ids 里（采集那一刻就是全自动）的回合逐条核验后走自动写入，
        # 其余（先审期间采集 / 升级前无 auto_ids）照旧只产待审提案。
        proven_auto = set(_auto_ids(evidence))
        auto_ok = _pa._automatic_now(agent_id) and _pa._own_personal_native(sid, agent_id, auto_save=True)
        auto_turns = [t for t in turns if auto_ok and str(t.get("user_message_id") or "") in proven_auto]
        review_turns = [t for t in turns if t not in auto_turns]
        kinds = [str(k) for k in ((cfg or {}).get("auto_kinds") or []) if k] or None
        abase, rbase = f"archive:{sid}", (f"archive:{sid}:review" if auto_turns else f"archive:{sid}")
        result: dict = {}
        auto_result: dict = {}
        review: dict = {}
        if auto_turns and not _pa._retry_exhausted(abase):   # 两条腿各数各的重试：停手的那条不再打模型
            auto_result = result = await _pa._distill(
                agent_id, trigger=TRIGGER_ARCHIVE, turns=auto_turns, key=_pa._attempt_key(abase), kinds=kinds,
                automatic=True)
            _pa._settle_key(abase, auto_result)
            if auto_result.get("skipped") == _pa._DENIED:
                out.append({"session_id": sid, "ok": True, "skipped": _pa._DENIED, "samples": 0})
                break
            elif _pa._finished(auto_result) and emit:
                await _pa._notify_auto_saved(agent_id, auto_result)
        if review_turns and not _pa._retry_exhausted(rbase):
            review = await _pa._distill(
                agent_id, trigger=TRIGGER_ARCHIVE, turns=review_turns, key=_pa._attempt_key(rbase), kinds=kinds,
                automatic=False)
            _pa._settle_key(rbase, review)
            result = review
            if auto_result:   # 对外仍是「一次归档提炼」：run_id 取自动写入那次，其余沿用提案那次
                result = {**review, "run_id": auto_result.get("run_id")}
        if not result:   # 自动腿被拒且没有回合留给先审腿：不结算、不下轮
            continue
        if result.get("ok") and all(r.get("ok") for r in (auto_result, review) if r):
            run_id = result.get("run_id")
            if _pa._finished(result) and all(_pa._finished(r) for r in (auto_result, review) if r):
                _pa._mark_done(agent_id, sid, run_id)   # 含 reused：补上被重启打断的标记
                if emit:
                    if review and _pa._first_proposal_id(review):
                        await _pa._notify_proposals(agent_id, review, session_id=sid)
                    elif not auto_result:
                        await _pa._notify_proposals(agent_id, result, session_id=sid)
            out.append({"session_id": sid, "ok": True, "run_id": run_id, "samples": result.get("samples"),
                        "skipped": result.get("skipped", ""), "reused": bool(result.get("reused")),
                        "proposals": len(result.get("proposals") or []),
                        "proposal_id": _pa._first_proposal_id(result) if result.get("proposals") else None,
                        **({"auto_saved": len(auto_result.get("saved_ids") or [])} if auto_result else {})})
        else:
            failed = next((r for r in (auto_result, review) if r and not r.get("ok")), {})
            out.append({"session_id": sid, "ok": False,
                        "error": failed.get("error") or result.get("error") or "distill_incomplete"})
    return out


def _run_sync(coro_fn: Any, *, wait_s: float) -> Any:
    """在同步上下文里跑 ``coro_fn(emit=...)``：没有运行中的 loop → ``asyncio.run``（关掉事件推送，
    没有 socket 可推）；调用方已在事件循环里 → 另起线程跑（不嵌套 loop），完成后把事件排回主 loop。
    最多等 ``wait_s`` 秒；超时则返回 None——结果落盘幂等，调用方按「本轮无结果」处理。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_fn(emit=False))
    box: list[Any] = []

    def _target() -> None:
        try:
            out = asyncio.run(coro_fn(emit=False))
            for row in out if isinstance(out, list) else []:
                if isinstance(row, dict):
                    row.setdefault("agent_id", getattr(coro_fn, "_agent_id", None))
            box.append(out)
        except Exception:  # noqa: BLE001 — 自动路径绝不抛
            _pa._log.exception("p1_auto_sync_thread_failed")
            box.append(None)

    worker = threading.Thread(target=_target, name="p1-auto-sync", daemon=True)
    worker.start()
    worker.join(wait_s)
    if not box:
        return None
    try:
        loop.call_soon_threadsafe(lambda: loop.create_task(_pa._replay_events(box[0])))
    except RuntimeError:
        pass  # 主 loop 已关：事件只是加速器
    return box[0]


async def _replay_events(result: Any) -> None:
    """线程里跑完的归档提炼：有提案的会话补发 memory.changed（回到主 loop 再碰 socket）。"""
    if not isinstance(result, list):
        return
    for row in result:
        if isinstance(row, dict) and row.get("agent_id") and row.get("proposal_id"):
            await _pa._notify_changed(row["agent_id"], True, action="propose", session_id=row.get("session_id"),
                                  proposal_id=row.get("proposal_id"))


def maybe_archive_distill(agent_id: str) -> list[dict]:
    """会话归档触发（契约 §2.3 同步签名）。只处理「归档提炼启用后新归档」、原生模式、
    有采集证据的本人个人会话；回合数 ≥ MIN_AUTO_SAMPLES，或短会话含明确可提炼事实。"""
    if not valid_agent_id(agent_id):
        return []
    def _run(*, emit: bool = True) -> Any:
        return _pa._archive_distill_inner(agent_id, emit=emit)

    _run._agent_id = agent_id  # type: ignore[attr-defined]
    rows = _pa._run_sync(_run, wait_s=_pa.SYNC_WAIT_S)
    return rows if isinstance(rows, list) else []


# ----------------------------------------------------- entry keepership ----

def _field(fact: Any, key: str) -> Any:
    return fact.get(key) if isinstance(fact, dict) else getattr(fact, key, None)


def sweep_stale_entries(agent_id: str, *, now: float | None = None) -> dict:
    """``archive_after_days`` 条目保管：生效条目超过 N 天未更新 → ``set_fact_state(archived)``
    （由 core 写侧车记录与 ``changes(action="archive")``）。默认 0 = 关。置顶 / legacy / 墓碑不动。"""
    now = time.time() if now is None else float(now)
    cfg = _pa._config(agent_id)
    if cfg is None:
        return {"ok": False, "agent_id": agent_id, "error": "p1_core_unavailable", "archived": []}
    days = int(cfg.get("archive_after_days") or 0)
    out: dict[str, Any] = {"ok": True, "agent_id": agent_id, "archived": []}
    if days <= 0:
        return out
    cutoff = now - days * 86400
    try:
        facts = _pa._core().list_facts(agent_id)
        pinned_or_legacy = {e.id for e in agent_store(agent_id).entries() if e.pinned or e.legacy}
        for fact in facts:
            fid = str(_pa._field(fact, "id") or "")
            if not fid or fid in pinned_or_legacy or _pa._field(fact, "state") != FACT_STATE_EFFECTIVE:
                continue
            if float(_pa._field(fact, "updated") or 0) >= cutoff:
                continue
            res = _pa._core().set_fact_state(
                agent_id, fid, FACT_STATE_ARCHIVED, request_id=f"{_pa.ARCHIVE_TAG}:{fid}",
            )
            if res.get("ok"):
                out["archived"].append(fid)
    except ImportError:
        return {**out, "ok": False, "error": "p1_core_unavailable"}
    except Exception as exc:  # noqa: BLE001
        _pa._log.exception("p1_entry_sweep_failed agent=%s", agent_id)
        return {**out, "ok": False, "error": str(exc) or exc.__class__.__name__}
    return out


def _sweep_entries_once(*, now: float, on_archived: Any = None) -> dict:
    """条目保管巡检的同步实现（每天最多一轮；所有可用 agent）。``on_archived(agent_id, ids)``
    只在有条目被归档时调用（用来推事件）。"""
    global _LAST_ENTRY_SWEEP_AT
    if 0 <= now - _pa._LAST_ENTRY_SWEEP_AT < _pa.ENTRY_SWEEP_INTERVAL_S:
        return {"skipped": "throttled"}
    _pa._LAST_ENTRY_SWEEP_AT = now
    from ..agents.registry import list_agents

    archived: list[str] = []
    errors: list[str] = []
    for cfg in list_agents():
        try:
            res = _pa.sweep_stale_entries(cfg.id, now=now)
        except Exception as exc:  # noqa: BLE001 — 一个 agent 失败不挡其它
            res = {"ok": False, "error": str(exc)}
        if not res.get("ok"):
            errors.append(f"{cfg.id}:{res.get('error')}")
        elif res["archived"]:
            archived.extend(res["archived"])
            if on_archived is not None:
                on_archived(cfg.id, res["archived"])
    return {"ok": not errors, "archived": archived, "errors": errors}


async def _sweep_all_entries(*, now: float) -> dict:
    async def _emit(agent_id: str, ids: list[str]) -> None:
        await _pa._notify_changed(agent_id, False, action="archive", entry_id=ids[0])

    loop = asyncio.get_running_loop()

    def _on_archived(agent_id: str, ids: list[str]) -> None:
        loop.call_soon_threadsafe(lambda: loop.create_task(_emit(agent_id, ids)))  # noqa: B023

    return await asyncio.to_thread(_pa._sweep_entries_once, now=now, on_archived=_on_archived)
