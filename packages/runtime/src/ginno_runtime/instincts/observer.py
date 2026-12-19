"""Instincts Observer 分析器（docs/instincts-design.md §6，P1 子集；P12 按智能体分区）。

位点管理（``agents/<id>/instincts/observer-state.json``）+ 分型节流（纠偏 ≥
correction_min_observations 默认 3；其余 ≥ min_observations 默认 20；距上次 ≥
analyze_gap_min；force=True 全跳过）+ 分派：确定性 tool_denied 走模板（不调
LLM，复用 maybe_analyze）；user_correction 走 observer 模型起草 trigger/behavior
（provider 空 = 跟随主模型；构建失败 → model-error 不前进位点）。
- 匹配本人既有条目（trigger 互含）→ 强化，不新建；
- usage 记账 source="instincts"（照 memory 蒸馏 source="memory" 先例）；
- 失败保留位点可重试（防停摆：成功才前进）。

P12 不变量：位点、锁、节流、匹配范围全部按 agent_id 分区——后台 worker 只读
本人的观察流、只写本人的规则库，并在落盘前重新校验所有者与 learn 策略。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import usage as usage_mod
from ..graph_messages import text_of_content
from ..lang import t
from ..models import build_model
from .capture import _confidence_for, _id_for_sig, _ref, _tool_denied_signature, _ts, observe
from .prefilter import is_system_injected
from .store import get_instinct, list_instincts, observations_path, save_instinct
from .types import Instinct, load_instincts_config

_STATE_VERSION = 2
_OBSERVER_LOCKS: dict[str, asyncio.Lock] = {}
_OBSERVER_LOCKS_GUARD = asyncio.Lock()


async def _lock_for(agent_id: str) -> asyncio.Lock:
    async with _OBSERVER_LOCKS_GUARD:
        lk = _OBSERVER_LOCKS.get(agent_id)
        if lk is None:
            lk = _OBSERVER_LOCKS[agent_id] = asyncio.Lock()
        return lk


def _state_path(agent_id: str):
    from .store import agent_instincts_root

    return agent_instincts_root(agent_id) / "observer-state.json"


def _load_state(agent_id: str) -> dict[str, Any]:
    p = _state_path(agent_id)
    try:
        d = json.loads(p.read_text() or "{}")
    except Exception:
        d = {}
    return {
        "version": _STATE_VERSION,
        "agent_id": agent_id,
        "offset": int(d.get("offset", 0)),
        "last_analyze_ts": float(d.get("last_analyze_ts", 0.0)),
        "last_error": str(d.get("last_error", "")),
    }


def _save_state(agent_id: str, st: dict[str, Any]) -> None:
    p = _state_path(agent_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


_OBSERVER_PROMPT_EN = (
    "You distill ONE user-correction into a behavioral rule for an AI agent. "
    "Input: what the agent did (before), what the user then said (after). "
    'Reply STRICT JSON: {"is_rule": bool, "trigger": str, "behavior": str, '
    '"domain": "tool-usage|code-style|workflow|security|user-preference", '
    '"scope": "project|global"}. If the correction is too vague to generalize, '
    "is_rule=false."
)
_OBSERVER_PROMPT = (
    "你把一次用户纠偏蒸馏为 AI agent 的行为规则。输入：agent 之前做了什么"
    "（before）、用户随后说了什么（after）。只回复 JSON："
    '{"is_rule": bool, "trigger": str, "behavior": str, '
    '"domain": "tool-usage|code-style|workflow|security|user-preference", '
    '"scope": "project|global"}。若纠偏太具体/不可泛化，is_rule=false。'
)


def _resolve_observer_provider(cfg) -> str:
    """provider 空 = 跟随主模型（默认 provider，设计 §10.1 语义）。"""
    prov = (cfg.observer_model or "").strip()
    if not prov:
        from .. import providers as prov_mod

        prov = prov_mod.get_default_provider()
    return prov


def _build_observer_model(cfg):
    """构建 observer 模型。无可用 provider / 构建失败 → 抛异常，由
    run_observer 转成 model-error 跳过（不前进位点，配置修好后可重试）。"""
    prov = _resolve_observer_provider(cfg)
    if not prov:
        raise ValueError("no default provider configured")
    return build_model(prov, (cfg.observer_model_id or "").strip() or None)


async def _judge_correction(
    model, before: str, after: str, session_id: str, provider: str = ""
) -> dict[str, Any] | None:
    """Return a rule, or None when the model explicitly declines to create one."""
    from langchain_core.messages import HumanMessage, SystemMessage

    resp = await model.ainvoke(
        [
            SystemMessage(content=t(_OBSERVER_PROMPT_EN, _OBSERVER_PROMPT)),
            HumanMessage(content=f"## Before\n{before[:600]}\n\n## After\n{after[:600]}"),
        ]
    )
    usage_mod.record_message(resp, source="instincts", provider=provider,
                             session_id=session_id)
    raw = text_of_content(resp.content)
    # 提取 JSON 对象（模型可能裹 markdown 代码块）。
    s, e = raw.find("{"), raw.rfind("}")
    invalid = t("The judge model did not return a valid rule response.", "判定模型没有返回有效的规则结果。")
    if s < 0 or e <= s:
        raise ValueError(invalid)
    try:
        d = json.loads(raw[s : e + 1])
    except ValueError as exc:
        raise ValueError(invalid) from exc
    if d.get("is_rule") is False:
        return None
    trigger = str(d.get("trigger") or "").strip()
    behavior = str(d.get("behavior") or "").strip()
    if d.get("is_rule") is not True or not (trigger and behavior):
        raise ValueError(invalid)
    return {
        "trigger": trigger[:200],
        "behavior": behavior[:300],
        "domain": d.get("domain") if d.get("domain") in (
            "tool-usage", "code-style", "workflow", "security", "user-preference"
        ) else "tool-usage",
        "scope": d.get("scope") if d.get("scope") in ("project", "global") else "project",
    }


def _matches_existing(agent_id: str, trigger: str) -> Instinct | None:
    """trigger 互含（一方包含另一方）即视为同条目——强化而非新建。只在本人库内找。"""
    for inst in list_instincts(agent_id):
        if inst.status not in ("active", "pending", "evolved"):
            continue
        a, b = inst.trigger.strip(), trigger.strip()
        if a and b and (a in b or b in a):
            return inst
    return None


def _read_pending_observations(path: Path) -> tuple[int, int, list[tuple[int, dict]]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    events = []
    for index, line in enumerate(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append((index, event))
    return len(lines), len(lines), events


async def _record_analysis(agent_id: str, state: dict[str, Any], offset: int, error: str) -> None:
    state.update(version=_STATE_VERSION, agent_id=agent_id, offset=offset,
                 last_analyze_ts=time.time(), last_error=error)
    await asyncio.to_thread(_save_state, agent_id, state)


def _analysis_error(exc: Exception) -> str:
    from ..workflows.secret_redact import redact_text

    return (redact_text(str(exc)).strip() or type(exc).__name__)[:200]


def _fresh_events(agent_id: str, st: dict[str, Any]) -> list[tuple[int, dict]]:
    """本人观察流中位点之后的全部事件（坏行跳过，索引保持文件行号）。"""
    p = observations_path(agent_id)
    if not p.exists():
        return []
    total, _n, events = _read_pending_observations(p)
    start = min(st["offset"], total)
    return [(i, e) for i, e in events if i >= start]


def _learn_allowed(agent_id: str) -> bool:
    from .scope import resolve_scope

    scope = resolve_scope(agent_id)
    return scope is not None and scope.learn


async def run_observer(
    agent_id: str, session_id: str = "", force: bool = False
) -> dict[str, Any]:
    """按智能体分区的一次分析（手动重试与后台运行共用同一位点）。"""
    from .scope import resolve_scope

    scope = resolve_scope(agent_id, session_id)
    if scope is None:
        return {"ok": False, "skipped": "no-owner"}
    lk = await _lock_for(scope.agent_id)
    async with lk:
        return await _run_observer(scope.agent_id, session_id, force)


async def _run_observer(agent_id: str, session_id: str, force: bool) -> dict[str, Any]:
    """位点驱动的一次分析（自动分析在会话事件循环上后台执行）。

    force=True（管理页「立即分析」）跳过数量门槛与时间间隔；暂停学习
    （policy.learn=false / 全局 capture 关）时连 force 也不采样分析。
    门槛分型：纠偏观察 ≥ correction_min_observations（默认 3）即触发；其余
    观察仍走 min_observations（默认 20）。
    """
    cfg = load_instincts_config()
    if not cfg.enabled:
        return {"ok": False, "skipped": "disabled"}
    if not _learn_allowed(agent_id):
        return {"ok": False, "skipped": "learn-disabled"}
    try:
        st = await asyncio.to_thread(_load_state, agent_id)
        events = await asyncio.to_thread(_fresh_events, agent_id, st)
    except OSError:
        return {"ok": False, "skipped": "no-observations"}
    if not observations_path(agent_id).exists():
        return {"ok": False, "skipped": "no-observations"}
    total = (events[-1][0] + 1) if events else st["offset"]
    n_corr = sum(1 for _, e in events if e.get("type") == "user_correction")
    n_other = len(events) - n_corr
    if not force:
        if n_corr < cfg.correction_min_observations and n_other < cfg.min_observations:
            return {"ok": False, "skipped": "few-observations", "fresh": len(events)}
        if time.time() - st["last_analyze_ts"] < cfg.analyze_gap_min * 60:
            return {"ok": False, "skipped": "gap"}

    # 纠偏判定模型：批前构建一次，失败 → model-error 且不前进位点
    # （配置修好后重试；避免整批纠偏被静默跳过——管理页状态行可见）。
    model = None
    provider = ""
    if n_corr > 0:
        try:
            provider = _resolve_observer_provider(cfg)
            model = _build_observer_model(cfg)
        except Exception as exc:  # noqa: BLE001
            error = _analysis_error(exc)
            await _record_analysis(agent_id, st, st["offset"], error)
            return {"ok": False, "skipped": "model-error", "error": error}

    created = reinforced = 0
    last_error = ""
    next_offset = total
    processed = len(events)
    for index, (line_offset, ev) in enumerate(events):
        try:
            if not _learn_allowed(agent_id):
                last_error = ""
                next_offset = line_offset
                processed = index
                break  # 中途被暂停学习：停在这里，不前进位点
            if ev.get("type") == "tool_denied":
                sig = _tool_denied_signature(ev)
                count = sum(
                    1 for _, x in events if x.get("type") == "tool_denied"
                    and _tool_denied_signature(x) == sig
                )
                if count < cfg.template_threshold:
                    continue
                slug = ev.get("project") or "default"
                iid = _id_for_sig(sig, slug)
                cur = get_instinct(agent_id, iid)
                if cur is not None and cur.status in ("active", "pending", "evolved"):
                    cur.evidence["observed"] = count
                    cur.evidence["last_seen"] = _ts()
                    cur.confidence = _confidence_for(count, cfg.template_threshold)
                    save_instinct(cur)
                    reinforced += 1
                elif cur is None:
                    save_instinct(Instinct(
                        id=iid, agent_id=agent_id,
                        trigger=f"即将执行 {ev.get('tool') or '?'}（参数形如「{str(ev.get('args_repr') or '')[:120]}」类）时",
                        behavior="执行前先向用户说明将做什么并获得确认；该操作模式此前被用户拒绝过多次",
                        confidence=_confidence_for(count, cfg.template_threshold),
                        domain="tool-usage", scope="project", project_slug=slug,
                        source="permission-deny", status="pending",
                        evidence={"observed": count, "applied": 0, "uncorrected": 0,
                                  "corrected": 0, "last_seen": _ts()},
                        evidence_refs=[_ref(ev)] if ev.get("session") else [],
                    ))
                    created += 1
            elif ev.get("type") == "user_correction":
                after = str(ev.get("after") or "")
                # 存量噪声同口径过滤（子代理 brief/结果回注/角色 prompt）
                if is_system_injected(after):
                    continue
                draft = await _judge_correction(
                    model, str(ev.get("before") or ""), after,
                    session_id or str(ev.get("session") or ""), provider,
                )
                if draft is None:
                    continue
                existing = _matches_existing(agent_id, draft["trigger"])
                if existing is not None:
                    existing.evidence["observed"] = int(existing.evidence.get("observed", 0)) + 1
                    existing.evidence["last_seen"] = _ts()
                    save_instinct(existing)
                    reinforced += 1
                else:
                    save_instinct(Instinct(
                        id=f"corr-{int(time.time() * 1000) % 10**10}",
                        agent_id=agent_id,
                        trigger=draft["trigger"], behavior=draft["behavior"],
                        confidence=0.5, domain=draft["domain"], scope=draft["scope"],
                        project_slug=(ev.get("project") or "default") if draft["scope"] == "project" else "",
                        source="user-correction", status="pending",
                        evidence={"observed": 1, "applied": 0, "uncorrected": 0,
                                  "corrected": 0, "last_seen": _ts()},
                        evidence_refs=[_ref(ev)] if ev.get("session") else [],
                    ))
                    created += 1
        except Exception as exc:  # noqa: BLE001 — retry starting at this observation
            last_error = _analysis_error(exc)
            next_offset = line_offset
            processed = index
            break

    await _record_analysis(agent_id, st, next_offset, last_error)
    return {"ok": not last_error, "created": created, "reinforced": reinforced,
            "processed": processed, "error": last_error}


def capture_correction_signal(
    user_text: str, agent_id: str = "", session_id: str = "", *, turn_id: str = ""
) -> bool:
    """turn 收尾预筛：命中纠偏 → observe(user_correction)。返回是否捕获。

    事件所有者取受信 ``agent_id``；本人/近期观察流只读本人分区。
    """
    try:
        from .prefilter import correction_reason
        from .scope import resolve_scope

        scope = resolve_scope(agent_id, session_id)
        if scope is None:
            return False
        cfg = load_instincts_config()
        if not (cfg.enabled and cfg.capture and scope.learn):
            return False
        recent: list[dict[str, Any]] = []
        p = observations_path(scope.agent_id)
        if p.exists():
            for ln in p.read_text(encoding="utf-8").splitlines()[-10:]:
                try:
                    recent.append(json.loads(ln))
                except ValueError:
                    continue
        reason = correction_reason(user_text, recent)
        if not reason:
            return False
        before = ""
        for ev in reversed(recent):
            if ev.get("type") == "tool_denied":
                before = f"tool {ev.get('tool')} args={str(ev.get('args_repr') or '')[:120]} 被拒"
                break
        observe({
            "type": "user_correction",
            "agent_id": scope.agent_id,
            "reason": reason,
            "before": before,
            "after": (user_text or "")[:300],
            "session": session_id,
            "project": "",
            "turn": turn_id,
        })
        return True
    except Exception:
        return False


def maybe_run_observer(
    agent_id: str = "",
    session_id: str = "",
    force: bool = False,
    *,
    prepare: Callable[[], None] | None = None,
) -> None:
    """Run the observer on the session loop, with optional sync work offloaded."""
    from ..server_shared import spawn_bg

    async def analyze() -> None:
        try:
            if prepare is not None:
                await asyncio.to_thread(prepare)
            if agent_id:
                await run_observer(agent_id, session_id, force=force)
        except Exception:
            pass  # The observer must never fail the turn or its closeout.

    # Anthropic models can share a pooled async transport. A temporary loop
    # in a worker thread would leave that pool with sockets on a closed loop.
    spawn_bg(analyze())
