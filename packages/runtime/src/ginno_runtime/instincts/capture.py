"""Instincts 捕获管道（P12：按智能体分区，agent-product-review §8.1 第 2 点）。

观察事件 → ``agents/<agent_id>/instincts/observations.jsonl``（脱敏）；turn 收尾
``maybe_analyze(agent_id)`` 做模板化规则生成：同类 tool_denied 观察 ≥
template_threshold 次 → pending 条目（trigger/behavior 全模板，不调模型）。

分区不变量：采样、聚合、置信度、衰减、归因全部只在本人的观察流与规则库内
进行。没有身份（agent_id）、团队实例、记忆关闭或 policy.learn=false 的事件在
``observe`` 入口即丢弃——不落盘，别人也读不到。
"""

from __future__ import annotations

import json
import re
import threading
from collections import Counter
from datetime import datetime, timezone
from typing import Any

import re as _re

from ..memory.pool import sanitize_for_memory

# 敏感串脱敏（密钥类；注入类模式由 sanitize_for_memory 清洗）。
_SECRET_RE = _re.compile(
    r"(Bearer\s+)[\w.\-]+|(sk|pk|rk)-[\w\-]{8,}|(api[_-]?key|token|password"
    r"|secret)([\s=:']+)[^\s',;]+",
    _re.IGNORECASE,
)
from .store import (
    get_instinct,
    iter_agent_ids_with_instincts,
    list_instincts,
    lock_for,
    observations_path,
    save_instinct,
)
from .types import Instinct, InstinctsConfig, load_instincts_config

_LOCK = threading.Lock()

# 模板化 pattern：工具名 + 参数前 40 字符（脱敏后）作为同类签名。
_SIG_LEN = 40
_SIG_ID_LEN = 32


def _ts() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _learning_on() -> bool:
    cfg = load_instincts_config()
    return bool(cfg.enabled and cfg.capture)


def observe(event: dict[str, Any]) -> bool:
    """幂等追加观察事件到**本人**观察流。异常全吞——观察失败绝不影响主 turn。

    ``event["agent_id"]`` 为必填所有者（由执行端从受信上下文填入，不接受请求体
    自报）。暂停学习（全局 capture 关 / 本人 learn=false）、团队实例、记忆关闭、
    身份不明：直接丢弃并返回 False。
    """
    try:
        from .scope import resolve_scope

        if not _learning_on():
            return False
        scope = resolve_scope(str(event.get("agent_id") or ""), str(event.get("session") or ""))
        if scope is None or not scope.learn:
            return False
        p = observations_path(scope.agent_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        line = dict(event)
        line["agent_id"] = scope.agent_id
        line["ts"] = line.get("ts") or _ts()
        for k in ("args_repr", "before", "after", "action"):
            if isinstance(line.get(k), str):
                v = sanitize_for_memory(line[k])
                line[k] = _SECRET_RE.sub(
                    lambda m: (m.group(1) or m.group(3) or "") + "***", v
                )[:400]
        with _LOCK, lock_for(scope.agent_id), p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def recent_observations(agent_id: str, limit: int = 50) -> list[dict[str, Any]]:
    """本人观察 feed（管理页只读；尾部 limit 条）。"""
    from .store import check_agent_id

    check_agent_id(agent_id)
    p = observations_path(agent_id)
    if not p.exists():
        return []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    out = []
    for ln in lines[-limit:]:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def _tool_denied_signature(ev: dict[str, Any]) -> str:
    tool = str(ev.get("tool") or "?")
    args = str(ev.get("args_repr") or "")[:_SIG_LEN]
    return f"{tool}:{args}"


_TEMPLATE_BEHAVIOR = (
    "执行前先向用户说明将做什么并获得确认；该操作模式此前被用户拒绝过多次"
)


def _ref(ev: dict[str, Any]) -> dict[str, str]:
    return {
        "session_id": str(ev.get("session") or "")[:64],
        "turn_id": str(ev.get("turn") or "")[:64],
        "at": str(ev.get("ts") or ""),
    }


def _load_events(agent_id: str) -> list[dict[str, Any]]:
    p = observations_path(agent_id)
    if not p.exists():
        return []
    events: list[dict[str, Any]] = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        try:
            events.append(json.loads(ln))
        except Exception:
            continue
    return events


def _reinforce(cur: Instinct, n: int, cfg: InstinctsConfig, ev: dict[str, Any]) -> None:
    # 强化（P0 幂等口径）：observed = 全量计数；置信度按观察档位确定性映射
    # （threshold→0.5，每多 1 次 +0.1 封顶 0.9）。后台 worker 重新校验所有者：
    # 条目目录即本人根，写入前 agent_id 再钉一次。
    cur.agent_id = ev.get("_agent_id") or cur.agent_id
    cur.evidence["observed"] = n
    cur.evidence["last_seen"] = _ts()
    if cur.status != "evolved":
        cur.confidence = _confidence_for(n, cfg.template_threshold)
    ref = _ref(ev)
    if ref not in cur.evidence_refs:
        cur.evidence_refs = [*cur.evidence_refs, ref][-20:]


def _maybe_save(inst: Instinct, cfg: InstinctsConfig) -> None:
    """模板规则写盘前复核：本人 learn 仍开着才落盘（暂停学习 = 停止采样与分析）。"""
    from .scope import resolve_scope

    if not (cfg.enabled and cfg.capture):
        return
    scope = resolve_scope(inst.agent_id)
    if scope is None or not scope.learn:
        return
    save_instinct(inst)


def maybe_analyze(agent_id: str, project_slug: str = "", session_id: str = "") -> int:
    """turn 收尾钩子（同步、确定性、零 LLM）：只聚合**本人**观察流。

    同类 tool_denied 签名出现 ≥ template_threshold 次且尚无对应条目 →
    生成 pending 条目；已有条目 → observed 全量重算（幂等）。
    返回本次新建/强化的条目数；异常全吞。
    """
    try:
        cfg = load_instincts_config()
        if not cfg.enabled:
            return 0
        from .scope import resolve_scope

        scope = resolve_scope(agent_id, session_id)
        if scope is None or not scope.learn:
            return 0
        aid = scope.agent_id
        events = _load_events(aid)
        denied = [e for e in events if e.get("type") == "tool_denied"]
        if not denied:
            return 0
        counts: Counter[str] = Counter()
        last_by_sig: dict[str, dict[str, Any]] = {}
        for e in denied:
            sig = _tool_denied_signature(e)
            counts[sig] += 1
            last_by_sig[sig] = e

        existing = {i.id: i for i in list_instincts(aid)}
        touched = 0
        with lock_for(aid):
            for sig, n in counts.items():
                if n < cfg.template_threshold:
                    continue
                ev = {**last_by_sig[sig], "_agent_id": aid}
                slug = ev.get("project") or project_slug or "default"
                iid = _id_for_sig(sig, slug)
                cur = existing.get(iid) or get_instinct(aid, iid)
                if cur is not None and cur.status in ("active", "evolved", "pending"):
                    _reinforce(cur, n, cfg, ev)
                    _maybe_save(cur, cfg)
                    touched += 1
                elif cur is None:
                    tool = str(ev.get("tool") or "?")
                    args = str(ev.get("args_repr") or "")[:120]
                    inst = Instinct(
                        id=iid,
                        trigger=f"即将执行 {tool}（参数形如「{args}」类）时",
                        behavior=_TEMPLATE_BEHAVIOR,
                        confidence=_confidence_for(n, cfg.template_threshold),
                        domain="tool-usage",
                        scope="project",
                        project_slug=slug,
                        source="permission-deny",
                        status="pending",
                        agent_id=aid,
                        evidence={
                            "observed": n,
                            "applied": 0,
                            "uncorrected": 0,
                            "corrected": 0,
                            "last_seen": _ts(),
                        },
                    )
                    _reinforce(inst, n, cfg, ev)
                    _maybe_save(inst, cfg)
                    touched += 1
        return touched
    except Exception:
        return 0


def _confidence_for(observed: int, threshold: int) -> float:
    """观察次数 → 置信度档（threshold 次=0.5，每多 1 次 +0.1，封顶 0.9）。"""
    return min(0.9, round(0.5 + 0.1 * max(0, observed - threshold), 2))


def decay_scan(cfg: InstinctsConfig | None = None) -> int:
    """衰减治理（§9 prune + §6 防停摆）：按智能体分区，幂等。

    - active 条目 last_seen/updated 超 decay_days 且未再观察 → 置信度 -0.1，
      低于 0.3 自动转 pruned（软删，管理页可找回）；
    - pending 滞留 > 14 天 → 自动过期转 pruned。
    返回处理条数。异常由调用方吞（维护失败不挡启动）。
    """
    from datetime import datetime, timedelta

    c = cfg or load_instincts_config()
    now = datetime.now().astimezone()
    n = 0
    for aid in iter_agent_ids_with_instincts():
        for inst in list_instincts(aid):
            stamp = inst.evidence.get("last_seen") or inst.updated or ""
            try:
                ts = datetime.fromisoformat(stamp)
            except (ValueError, TypeError):
                continue
            if inst.status in ("active", "pending"):
                age = now - ts
                if inst.status == "pending" and age > timedelta(days=14):
                    inst.status = "pruned"
                    save_instinct(inst)
                    n += 1
                elif inst.status == "active" and age > timedelta(days=c.decay_days) and not inst.unscored_manual:
                    # 人手写且无分数的规则不自动衰减 / 修剪：停用由人决定。
                    inst.confidence = round(max(0.0, (inst.confidence or 0.0) - 0.1), 2)
                    if inst.confidence < 0.3:
                        inst.status = "pruned"
                    save_instinct(inst)
                    n += 1
    return n


def _id_for_sig(sig: str, project_slug: str = "") -> str:
    """模板规则 ID = deny-<项目>-<签名>：在本人库内唯一（项目进 ID，避免同名互吞）。"""
    proj = re.sub(r"[^a-z0-9]+", "-", (project_slug or "default").lower()).strip("-")[:16] or "default"
    slug = re.sub(r"[^a-z0-9]+", "-", sig.lower()).strip("-")[:_SIG_ID_LEN] or "x"
    return f"deny-{proj}-{slug}"


# ── 归因（§7 confidence 引擎数据源，P12 改为「按当轮实际注入 ID 结算」）──────
#
# 旧实现收尾时用同一 query 重新选一遍全库再记账——规则在 turn 中途被改/删、
# 或归属变化时会记到没注入过的条目上。现在注入管道把当轮真实注入的
# (agent_id, id) 登记到 turn 键下，收尾只结算这些 ID；没有登记就零结算。

_INJECTED: dict[tuple[str, str], tuple[str, list[str]]] = {}
_INJECTED_GUARD = threading.Lock()
_INJECTED_MAX = 512


def record_injection(agent_id: str, session_id: str, turn_id: str, ids: list[str]) -> None:
    """注入管道调用：登记本 turn 实际写入提示词的规则 ID。"""
    key = (str(session_id or ""), str(turn_id or ""))
    if not key[1] or not ids:
        return
    with _INJECTED_GUARD:
        if len(_INJECTED) >= _INJECTED_MAX:
            _INJECTED.clear()
        _INJECTED[key] = (agent_id, list(dict.fromkeys(ids)))


def take_injection(session_id: str, turn_id: str) -> tuple[str, list[str]] | None:
    """收尾取走登记（单次结算；没有 turn_id 或未登记返回 None）。"""
    key = (str(session_id or ""), str(turn_id or ""))
    if not key[1]:
        return None
    with _INJECTED_GUARD:
        return _INJECTED.pop(key, None)


def note_injection_feedback(
    user_query: str,
    agent_id: str = "",
    *,
    session_id: str = "",
    turn_id: str = "",
    had_correction: bool = False,
) -> int:
    """turn 收尾归因（只结算当轮实际注入的 ID）。

    - 无纠偏：applied+1、uncorrected+1（行为被放行的证据）；
    - 有纠偏：corrected+1 且置信度 -0.2，归因到登记 ID 中与纠偏文本词汇重叠
      最高的一条（重叠 <0.2 不归因）。
    返回归因条数；异常由调用方吞。
    """
    try:
        recorded = take_injection(session_id, turn_id)
        if recorded is None:
            return 0
        aid, ids = recorded
        if agent_id and aid != agent_id:
            return 0  # 执行身份与注入身份不一致：宁缺毋滥
        # P12-02：暂停学习 = 停止反馈更新（applied / corrected 计数与降分都不写）。
        from .scope import resolve_scope

        scope = resolve_scope(aid, session_id)
        if scope is None or not scope.learn:
            return 0
        from .inject import _relevance

        items = [i for i in (get_instinct(aid, x) for x in ids) if i is not None]
        if not items:
            return 0
        if not had_correction:
            for inst in items:
                inst.evidence["applied"] = int(inst.evidence.get("applied", 0)) + 1
                inst.evidence["uncorrected"] = int(inst.evidence.get("uncorrected", 0)) + 1
                save_instinct(inst)
            return len(items)
        best, best_score = None, 0.2
        for inst in items:
            sc = _relevance(inst.trigger, inst.behavior, user_query)
            if sc > best_score:
                best, best_score = inst, sc
        if best is None:
            return 0
        best.evidence["corrected"] = int(best.evidence.get("corrected", 0)) + 1
        if best.confidence is not None:  # 无分数的人工规则：只记证据，不编分数
            best.confidence = max(0.1, round(best.confidence - 0.2, 2))
        save_instinct(best)
        return 1
    except Exception:
        return 0


# ── P1 收尾：LLM trigger 泛化增强档（默认关，§14.3）───────────────────


async def distill_trigger_llm(tool: str, args_repr: str) -> str | None:
    """小模型把 ``rm -rf build`` 这类 args_repr 改写成泛化 trigger。

    仅当 settings ``instincts.trigger_distill=true``（默认 false）且配置了
    observer_model；一次调用、失败/超时返回 None（调用方回退模板原文）。
    """
    from .types import load_instincts_config

    cfg = load_instincts_config()
    if not (cfg.trigger_distill and cfg.observer_model):
        return None
    try:
        from ..providers import get_provider

        prov = get_provider(cfg.observer_model)
        if prov is None:
            return None
        prompt = (
            "Rewrite the following tool-call pattern into ONE short Chinese "
            "trigger phrase (max 20 chars), generalized (drop volatile paths/"
            "names, keep the tool & shape). Output ONLY the phrase.\n"
            f"tool: {tool}\nargs: {args_repr[:200]}"
        )
        resp = await prov.chat(
            [{"role": "user", "content": prompt}],
            model_id=cfg.observer_model_id or None,
            max_tokens=60,
        )
        text = (resp.get("text") or "").strip().strip('"“”「」')
        # 防注入：改写结果含包装伪造模式 → 弃用（回退模板）
        from ..knowledge.injection import _INJECTION_PATTERNS

        if not text or len(text) > 60 or any(p.search(text) for p in _INJECTION_PATTERNS):
            return None
        return text
    except Exception:
        return None
