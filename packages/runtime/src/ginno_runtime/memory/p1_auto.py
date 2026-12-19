"""记忆 P1 自动触发（auto 组，docs/memory-p1/contract.md §2.3）。

四件事，全部**只产待审提案**、绝不接受提案、绝不直写条目：

* ``effective_policy`` —— 面板「实际采集模式」的唯一推导（策略 × 全局开关 × 归档）。
* ``idle_state`` / ``maybe_idle_distill`` —— 可配置的空闲自动提炼：本人名下个人会话
  距最近一次活动满 ``idle_minutes`` 且无进行中回合时，把私有池样本交给 ``propose_facts``。
* ``maybe_archive_distill`` —— 会话归档后的一次性提炼，``p1/archived-done.json`` 打标记。
* ``sweep_stale_entries`` —— ``archive_after_days`` 条目保管（与归档触发无关）。

生产触发只有两个入口：``scheduler_tick``（调度循环每 tick 调一次，内部 60s 节流）与
``startup_sweep``（启动维护调一次，只做不需要模型的条目保管）。模型调用一律在
``asyncio.to_thread`` 里，绝不在请求线程里跑。

尚未合并的 core / api 模块按契约隔离：``p1_core``（配置、提炼、条目状态）与
``p1_history``（本人会话、回合折算）只经 ``_core()`` / ``_history()`` 惰性取用，
缺模块时各入口降级为零写入返回，测试用 ``monkeypatch`` 换成假实现。

红线（与契约一致）：

* Hindsight 会话（``memory_mode == "hindsight"``）不被任何自动路径处理——原生既不注入
  也不采集，自动提炼更不能替用户决定写哪边（不自动双写）。
* 团队会话 / 身份核验不过的会话一律跳过（``resolve_scope`` 复核，不只信列表）。
* 采集模式为 off、或全局自动提炼（``KnowledgeConfig.auto_summarize``）关闭时不跑。
* 样本数 < ``MIN_AUTO_SAMPLES`` 不调模型；``capture_mode == "auto-save"`` 也不直写。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .p1_contract import (
    BLOCK_AGENT_ARCHIVED,
    BLOCK_GLOBAL_OFF,
    BLOCK_NONE,
    BLOCK_POLICY_OFF,
    BLOCK_WRITE_TARGET_REVIEW,
    CAPTURE_MODE_AUTO_SAVE,
    CAPTURE_MODE_OFF,
    CAPTURE_MODE_REVIEW,
    DEFAULT_P1_CONFIG,
    FACT_STATE_ARCHIVED,
    FACT_STATE_EFFECTIVE,
    MAX_HISTORY_TURNS_PER_SESSION,
    MIN_AUTO_SAMPLES,
    TRIGGER_ARCHIVE,
    TRIGGER_IDLE,
)
from .capture import proven_turns, read_capture_evidence
from .pool import clear_pool, read_pool, sanitize_for_memory
from .scope import MODE_NATIVE, resolve_scope
from .store import MemoryStoreError, _lock, agent_store, valid_agent_id

_log = logging.getLogger("ginno.memory.p1_auto")

AUTO_PASS_INTERVAL_S = 60.0        # 调度 tick 30s 一次；自动提炼每 60s 最多巡检一轮
ENTRY_SWEEP_INTERVAL_S = 86400.0   # 条目保管每天最多一轮
MAX_ARCHIVE_RUNS_PER_PASS = 3      # 每轮每 agent 最多对 3 个归档会话调模型（资源上限）
MAX_IDLE_SAMPLES = 200             # 空闲提炼一次最多带最近 200 条池样本
PROOF_POLICY_OFF = "off"        # 采集时策略已是 off / 全局关 → 样本不可用于任何自动路径
ARCHIVE_MIN_SHORT_FACT_CHARS = 8  # 短会话「明确可提炼事实」判定的最短用户文本
# 短会话（系统自动归档本就 ≤2 条消息）里，用户**明确要求记住 / 纠正偏好**的说法。只是保守的
# 「值得花一次模型调用」闸门：真正的识别仍由 propose_facts 完成，结果一律进待审。
_EXPLICIT_FACT = re.compile(
    r"记住|请?以后|今后|从今往后|以后请|务必|一律|统一(用|按|走)|必须(用|按|走)|不要(再)?用|别再|请始终|"
    r"\balways\b|\bnever\b|\bfrom now on\b|\bremember\b|\bprefer(?:rence)?s?\b|\bdo not\b|\bdon't\b",
    re.I,
)
BASELINE_MARK = "pre-enable"     # 启用归档提炼之前就已归档的会话：只打标、不倒扫
DONE_NO_RUN: str | None = None   # 检查过、无需提炼
DISTILL_TIMEOUT_S = 300.0          # 单次提炼（含模型调用）的等待上限
SYNC_WAIT_S = 600.0                # 同步包装等待异步完成的上限
ARCHIVE_TAG = "auto-archive"       # 条目保管写 changes 的 request_id 前缀

# 提炼未真正消费样本的跳过原因：池 / 归档标记都不动，下轮重试
_RETRY_SKIPPED = ("model_unavailable", "distill_in_progress")

_PASS_GUARD = threading.Lock()
_LAST_PASS_AT = 0.0        # 最近一轮自动巡检（进程内；重启归零 → 启动后首个 tick 即巡检）
_LAST_ENTRY_SWEEP_AT = 0.0  # 最近一轮条目保管（同上）


# 可重试跳过（模型不可用 / 已有提炼在跑）的重试次数：{幂等键: 已重试次数}。
# core 会把 skipped 的运行也记进 runs.json，同一幂等键再来只会 reused——不改键就永远
# 重试不了，所以第 n 次重试用 ``<key>#retry<n>``；进程内状态，重启后从原键重新开始。
_RETRIES: dict[str, int] = {}
MAX_RETRIES = 20   # 同一空闲窗口 / 同一归档会话最多尝试 20 次（首次 + 19 次重试），然后停手等下一次活动 / 人工处理；重试计数只在进程内


def _reset_schedule_state() -> None:
    """清掉进程内节流与重试状态（测试用；生产不调用）。"""
    global _LAST_PASS_AT, _LAST_ENTRY_SWEEP_AT
    _LAST_PASS_AT = 0.0
    _LAST_ENTRY_SWEEP_AT = 0.0
    _RETRIES.clear()


def _attempt_key(base: str) -> str:
    n = _RETRIES.get(base, 0)
    return base if n == 0 else f"{base}#retry{n}"


def _settle_key(base: str, result: dict) -> None:
    """运行可结算 → 忘掉重试；可重试跳过 → 记一次重试（``_retry_exhausted`` 到顶后入口直接返回）。"""
    if _finished(result):
        _RETRIES.pop(base, None)
    elif result.get("ok"):
        _RETRIES[base] = _RETRIES.get(base, 0) + 1


def _retry_exhausted(base: str) -> bool:
    return _RETRIES.get(base, 0) >= MAX_RETRIES

# ---------------------------------------------------------------- deps ----

def _core():
    """core 组模块（惰性）：未合并时抛 ImportError，各入口自行降级。"""
    from . import p1_core

    return p1_core


def _history():
    """api 组模块（惰性）：未合并时抛 ImportError，各入口自行降级。"""
    from . import p1_history

    return p1_history


def _config(agent_id: str) -> dict | None:
    """该 agent 的 P1 配置；core 不可用 → None（调用方按「不可用」处理，不按默认开）。"""
    try:
        cfg = _core().get_p1_config(agent_id)
    except ImportError:
        return None
    except Exception:  # noqa: BLE001 — 配置读不出 = 不可用，绝不猜默认值去跑模型
        _log.exception("p1_config_read_failed agent=%s", agent_id)
        return None
    out = dict(DEFAULT_P1_CONFIG)
    if isinstance(cfg, dict):
        out.update(cfg)
    return out


def _own_sessions(agent_id: str, *, include_archived: bool = True) -> list[dict] | None:
    """本人个人会话行（api 组 ``own_sessions`` 同一口径）；api 不可用 → None。"""
    try:
        # ``with_counts=False``：调度每 tick 都会走这里，只读会话索引的轻量元数据；
        # 回合计数要逐会话读 checkpoint（上限 200 个），只有设置页列表（HTTP）才现算。
        rows = _history().own_sessions(agent_id, include_archived=include_archived, with_counts=False)
    except ImportError:
        return None
    except Exception:  # noqa: BLE001
        _log.exception("p1_own_sessions_failed agent=%s", agent_id)
        return None
    return [r for r in rows if isinstance(r, dict) and r.get("session_id")]


def _auto_on(agent_id: str) -> bool:
    """自动提炼的两个总闸：有效采集模式不是 off，且全局自动提炼开着。"""
    return _auto_allowed(effective_policy(agent_id))


async def _session_turns(session_id: str, agent_id: str, *, limit: int = MAX_HISTORY_TURNS_PER_SESSION) -> list[dict]:
    """一个会话的回合（api 组 ``session_turns`` 同一投影，保证 message_id 与前端一致）。

    身份核验不过 / 会话读不出 → 空列表：单个会话失败不拖累其它会话。
    """
    try:
        turns = await _history().session_turns(session_id, agent_id, limit=limit)
    except ImportError:
        return []
    except MemoryStoreError as exc:
        _log.info("p1_session_turns_denied agent=%s session=%s code=%s", agent_id, session_id, exc.code)
        return []
    except Exception:  # noqa: BLE001
        _log.exception("p1_session_turns_failed agent=%s session=%s", agent_id, session_id)
        return []
    return [t for t in turns if isinstance(t, dict)]


def _distill_running(agent_id: str) -> bool:
    """core 是否有该 agent 的提炼在跑。契约未给查询函数；core 提供 ``is_distill_running``
    时用之，否则按「没有」处理（真正的并发保护仍是 ``propose_facts`` 的 distill_in_progress）。"""
    try:
        fn = getattr(_core(), "is_distill_running", None)
    except ImportError:
        return False
    return bool(fn(agent_id)) if callable(fn) else False


@contextmanager
def _pass_guard():
    """一轮自动巡检的进程内互斥：非阻塞，已在跑就直接跳过（重复触发幂等）。
    只由对外入口持有；内部 ``_*_inner`` 不再取锁，所以 auto_pass → inner 不会自我互斥。"""
    if not _PASS_GUARD.acquire(blocking=False):
        yield False
        return
    try:
        yield True
    finally:
        _PASS_GUARD.release()


# ------------------------------------------------------- effective policy ----

_MODE_TEXT = {
    CAPTURE_MODE_OFF: "不采集新记忆",
    CAPTURE_MODE_REVIEW: "新记忆先进入待审，由你确认后才生效",
    CAPTURE_MODE_AUTO_SAVE: "新记忆自动保存到本人的私有记忆",
}
_BLOCKER_TEXT = {
    BLOCK_POLICY_OFF: "记忆策略已关闭采集",
    BLOCK_GLOBAL_OFF: "全局记忆采集开关已关闭",
    BLOCK_WRITE_TARGET_REVIEW: "策略为自动保存，但写入目标仍是先审",
    BLOCK_AGENT_ARCHIVED: "智能体已归档",
}


def effective_policy(agent_id: str) -> dict:
    """面板「实际采集模式」的唯一推导（契约 §2.3）。

    ``capture`` 策略先定模式，再被全局 ``KnowledgeConfig.capture`` 与智能体归档依次压低；
    会话级阻断（hindsight / off / 团队 / 身份）不在这里，由调用方按会话报告。
    """
    from ..agents.registry import DEFAULT_MEMORY_POLICY, get_agent
    from ..knowledge.config import load_knowledge_config

    agent = get_agent(agent_id) if valid_agent_id(agent_id) else None
    policy = dict(getattr(agent, "memory_policy", None) or DEFAULT_MEMORY_POLICY)
    capture = str(policy.get("capture") or "auto")
    write_target = str(policy.get("write_target") or "review")

    capture_mode, blocker = CAPTURE_MODE_REVIEW, BLOCK_NONE
    if capture == "off":
        capture_mode, blocker = CAPTURE_MODE_OFF, BLOCK_POLICY_OFF
    elif capture == "auto-save":
        if write_target == "agent":
            capture_mode = CAPTURE_MODE_AUTO_SAVE
        else:
            blocker = BLOCK_WRITE_TARGET_REVIEW  # 想自动保存但被降为先审，不算关

    try:
        cfg = load_knowledge_config()
        global_capture = bool(cfg.capture)
        auto_distill_pool = bool(cfg.auto_summarize)
        pool_threshold = int(cfg.pool_flush_threshold)
    except Exception:  # noqa: BLE001 — 设置读不出按「总闸关」处理：证据不足不采集
        global_capture, auto_distill_pool, pool_threshold = False, False, 0
    if not global_capture:
        capture_mode, blocker = CAPTURE_MODE_OFF, BLOCK_GLOBAL_OFF
    agent_found = agent is not None
    if not agent_found:
        capture_mode, blocker = CAPTURE_MODE_OFF, BLOCK_NONE
    elif agent.archived_at:
        capture_mode, blocker = CAPTURE_MODE_OFF, BLOCK_AGENT_ARCHIVED

    reason = _MODE_TEXT[capture_mode]
    if blocker:
        reason = f"{reason}（{_BLOCKER_TEXT.get(blocker, blocker)}）"
    elif not agent_found:
        reason = "智能体不存在，不采集新记忆"
    return {
        "capture_mode": capture_mode,
        "blocker": blocker,
        "reason": reason,
        "reason_key": f"memory.capture.mode.{capture_mode}",
        "blocker_key": f"memory.capture.blocker.{blocker}" if blocker else "",
        "policy": dict(policy),
        "global_capture": global_capture,
        "auto_distill_pool": auto_distill_pool,
        "pool_threshold": pool_threshold,
        "hindsight_write": bool(policy.get("hindsight_write")),
        "agent_found": agent_found,
    }


# ------------------------------------------------------------------ idle ----

def idle_state(agent_id: str, *, now: float | None = None) -> dict:
    """空闲自动提炼的当前状态（契约 §2.3）。

    活动时间 = 本人个人会话（含已归档）meta 的最大 ``updated``。blocked 优先级：
    disabled → not_due(无活动) → running → not_due(未到点) → pool_too_small → distill_in_progress。
    在契约枚举之外另给 ``auto_off``：采集模式为 off 或全局自动提炼关闭时同样按 disabled 处理
    （用户关了采集 / 自动提炼，自动路径就不该再把旧样本送去模型）。
    """
    from ..server_shared import _RUNNING_TURNS

    now = time.time() if now is None else float(now)
    cfg = _config(agent_id)
    enabled = bool((cfg or {}).get("idle_distill"))
    minutes = int((cfg or {}).get("idle_minutes") or DEFAULT_P1_CONFIG["idle_minutes"])
    state: dict[str, Any] = {
        "enabled": enabled, "minutes": minutes, "last_activity_at": None, "due_at": None,
        "due": False, "blocked": "", "auto_off": False,
    }

    def _blocked(reason: str) -> dict:
        state["blocked"] = reason
        return state

    policy = effective_policy(agent_id)
    state["capture_mode"] = policy["capture_mode"]
    if cfg is None:
        state["unavailable"] = "p1_core"
        return _blocked("disabled")
    if not enabled:
        return _blocked("disabled")
    if policy["capture_mode"] == CAPTURE_MODE_OFF or not policy["auto_distill_pool"]:
        state["auto_off"] = True
        return _blocked("disabled")
    rows = _own_sessions(agent_id, include_archived=True)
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
    if len(read_pool(agent_id)) < MIN_AUTO_SAMPLES:
        return _blocked("pool_too_small")
    if _distill_running(agent_id):
        return _blocked("distill_in_progress")
    if _native_draft_pending(agent_id):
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
        _log.exception("p1_native_draft_check_failed agent=%s", agent_id)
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
    if not proof.get("global") or str(proof.get("policy") or PROOF_POLICY_OFF) == PROOF_POLICY_OFF:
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


def _sample_usable(sample: dict) -> bool:
    """带 了证明但证明不成立（采集时其实不允许）的样本一律不进自动提炼；完全没有证明的旧样本
    只以「无配对」的形式参与（与升级前行为一致）。"""
    proof = sample.get("capture_proof")
    if not isinstance(proof, dict) or not proof:
        return True
    return bool(proof.get("global")) and str(proof.get("policy") or "") != PROOF_POLICY_OFF \
        and str(proof.get("mode") or "") == MODE_NATIVE


def _orphan_turn(sample: dict, at: float) -> dict:
    return {
        "turn_id": f"pool:{sample.get('id') or int(at)}", "user_message_id": None, "user_text": "",
        "assistant_text": sanitize_for_memory(str(sample.get("content") or "")), "at": at,
        "session_id": str(sample.get("session_id") or ""),
        "pool_ids": [str(sample.get("id") or "")],
    }


def _pool_turns(agent_id: str, samples: list[dict]) -> list[dict]:
    """把私有池样本折成 propose_facts 的回合：**只按样本自带的证据配对**（``_proven_pair``）。

    * 有可信证据 → 带成对的用户消息（``user_message_id`` / ``turn_id`` = 历史投影里的用户行 id）；
    * 没有证据（升级前的旧样本、非回合入口写入）→ 只带助手文本，不猜用户消息。

    不读任何会话 checkpoint：相同回复对应不同用户消息、新旧模式切换都不会配错。"""
    samples = sorted(samples, key=lambda s: float(s.get("timestamp") or 0))
    if len(samples) > MAX_IDLE_SAMPLES:
        samples = samples[-MAX_IDLE_SAMPLES:]
    turns: list[dict] = []
    for sample in samples:
        sid = str(sample.get("session_id") or "")
        if not _sample_usable(sample):
            continue
        pair = _proven_pair(sample)
        if pair is not None:
            turns.append({**pair, "session_id": sid, "pool_ids": [str(sample.get("id") or "")]})
        else:
            turns.append(_orphan_turn(sample, float(sample.get("timestamp") or 0)))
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
        _log.debug("memory_changed_push_failed", exc_info=True)


async def _propose(agent_id: str, *, trigger: str, turns: list[dict], key: str, kinds: list[str] | None) -> dict:
    """同步 propose_facts 放到线程里跑并限时；core 不可用 / 崩溃 → ok=False。"""
    def _run() -> dict:
        return dict(_core().propose_facts(agent_id, trigger=trigger, turns=turns, idempotency_key=key, kinds=kinds))

    try:
        return await asyncio.wait_for(asyncio.to_thread(_run), timeout=DISTILL_TIMEOUT_S)
    except ImportError:
        return {"ok": False, "error": "p1_core_unavailable"}
    except asyncio.TimeoutError:
        return {"ok": False, "error": "distill_timeout"}
    except Exception as exc:  # noqa: BLE001 — 自动路径绝不抛
        _log.exception("p1_propose_failed agent=%s trigger=%s", agent_id, trigger)
        return {"ok": False, "error": str(exc) or exc.__class__.__name__}


def _finished(result: dict) -> bool:
    """这次运行是否可以结算输入（清池样本 / 打归档标记）。

    复用已有运行也算：同一幂等键意味着输入没变（空闲键含 due_at，池只随会话活动增长；
    归档键按会话），上次运行在结算前崩溃 / 被重启打断时，这次把结算补上。"""
    return bool(result.get("ok")) and result.get("skipped") not in _RETRY_SKIPPED


async def maybe_idle_distill(agent_id: str, *, now: float | None = None) -> dict | None:
    """空闲自动提炼（契约 §2.3）。不到点 / 被阻断 / 已有一轮在跑 → None 且零写入。"""
    if not valid_agent_id(agent_id):
        return None
    with _pass_guard() as held:
        if not held:
            return None
        return await _idle_distill_inner(agent_id, now=now)


async def _idle_distill_inner(agent_id: str, *, now: float | None = None, emit: bool = True) -> dict | None:
    """幂等键 ``idle:{agent_id}:{int(due_at)}``：重启后同一空闲窗口复用上一次运行；
    可重试跳过后的第 n 次重试用 ``…#retry<n>``（否则永远 reused 上次的失败）。

    运行真正完成（非复用、非模型不可用、非已有提炼在跑）后，只清掉这次带去的池样本——
    与原生 ``auto_save_private`` 的结算方式一致，避免每个 tick 把同一批样本再送一次模型；
    需重试的跳过原因下样本原样保留。永不直写：auto-save 模式也只产提案。
    """
    state = idle_state(agent_id, now=now)
    if not state["due"]:
        return None
    base = f"idle:{agent_id}:{int(state['due_at'])}"
    if _retry_exhausted(base):
        return None
    samples = read_pool(agent_id)
    if len(samples) < MIN_AUTO_SAMPLES:
        return None
    turns = _pool_turns(agent_id, samples)
    if not turns:
        return None
    kinds = [str(k) for k in ((_config(agent_id) or {}).get("auto_kinds") or []) if k] or None
    result = await _propose(agent_id, trigger=TRIGGER_IDLE, turns=turns, key=_attempt_key(base), kinds=kinds)
    _settle_key(base, result)
    if _finished(result) and result.get("ok"):
        # 只清这次真正带去、且被运行消费的样本；证明不成立的样本原样留在池里（不重放、也不静默丢弃）
        clear_pool(agent_id=agent_id, entry_ids={i for turn in turns for i in turn["pool_ids"] if i})
        if emit:
            await _notify_proposals(agent_id, result, session_id=None)
    return result


def _first_proposal_id(result: dict) -> str | None:
    proposals = result.get("proposals") or []
    first = proposals[0] if proposals else None
    return str(first.get("id")) if isinstance(first, dict) else (str(first) if first else None)


async def _notify_proposals(agent_id: str, result: dict, *, session_id: str | None) -> None:
    """只有**运行成功且有提案**才算「有变更」：失败（``ok`` 非 True / ``error``）、被跳过（模型不可用、
    没提取出东西、样本太少）都不发成功通知。复用旧运行仍有提案时照发——那是重启前没来得及
    通知的真实变更，补发一次。"""
    if result.get("ok") and not result.get("error") and not result.get("skipped") and result.get("proposals"):
        await _notify_changed(agent_id, True, action="propose", proposal_id=_first_proposal_id(result),
                              session_id=session_id)


# --------------------------------------------------------------- archive ----

def _done_path(agent_id: str) -> Path:
    return agent_store(agent_id).work_dir / "p1" / "archived-done.json"


def _read_done(agent_id: str) -> dict[str, Any]:
    try:
        data = json.loads(_done_path(agent_id).read_text(encoding="utf-8") or "{}")
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _mark_done(agent_id: str, session_id: str, run_id: str | None) -> dict[str, Any]:
    """打归档提炼标记（``{session_id: run_id}``；``None`` = 检查过、无需提炼）。
    在 ``store._lock(f"p1:{agent_id}")`` 内原子写，重复调用结果相同。"""
    with _lock(f"p1:{agent_id}"):
        done = _read_done(agent_id)
        if session_id in done:
            return done
        done[session_id] = run_id
        path = _done_path(agent_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(done, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return done


def _own_personal_native(session_id: str, agent_id: str) -> bool:
    """复核这个会话确实是该 agent 的本人个人原生会话（不只信列表；团队 / 他人 / 身份不明一律否）。"""
    scope = resolve_scope(session_id, actor_agent_id=agent_id)
    return bool(
        scope.identity_ok and scope.agent_id == agent_id and not scope.is_team
        and scope.mode == MODE_NATIVE and scope.session_id == session_id
    )


def _auto_allowed(policy: dict) -> bool:
    return policy["capture_mode"] != CAPTURE_MODE_OFF and bool(policy["auto_distill_pool"])


async def maybe_archive_distill_async(agent_id: str) -> list[dict]:
    """会话归档触发（契约 §2.3）。采集 / 自动提炼关闭、归档提炼未启用、api 不可用或已有一轮在跑 → []。"""
    if not valid_agent_id(agent_id):
        return []
    with _pass_guard() as held:
        if not held:
            return []
        return await _archive_distill_inner(agent_id)


def snapshot_archive_baseline(agent_id: str) -> list[str]:
    """归档提炼从关 → 开的那一刻调用：把**此刻已归档**的本人会话全部打上 ``pre-enable`` 标记。

    归档触发只处理「启用之后新归档」的会话，不默认倒扫历史（历史会话里的回合很可能是在采集关闭 /
    Hindsight 模式下产生的，没有采集证据）。只读会话索引，不读 checkpoint。返回被标记的会话 id。"""
    rows = _own_sessions(agent_id, include_archived=True)
    marked: list[str] = []
    done = _read_done(agent_id)
    for row in rows or []:
        sid = str(row.get("session_id") or "")
        if sid and row.get("archived") and sid not in done:
            _mark_done(agent_id, sid, BASELINE_MARK)
            marked.append(sid)
    return marked


def _has_explicit_fact(turns: list[dict]) -> bool:
    """短会话是否值得提炼：用户消息里有**明确**的偏好 / 约束 / 纠正说法（见 ``_EXPLICIT_FACT``）。

    系统自动归档的会话本就 ≤2 条消息，永远够不到 ``MIN_AUTO_SAMPLES``；没有这道闸门它们只会
    空转，有了它「有明确可提炼事实」的短会话也能产出待审候选（是否真是事实仍由模型 + 审核决定）。"""
    for turn in turns:
        text = str(turn.get("user_text") or "").strip()
        if len(text) >= ARCHIVE_MIN_SHORT_FACT_CHARS and _EXPLICIT_FACT.search(text):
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
    policy = effective_policy(agent_id)
    cfg = _config(agent_id)
    rows = _own_sessions(agent_id, include_archived=True) if _auto_allowed(policy) and (cfg or {}).get("archive_distill") else None
    if not rows:
        return []
    done = _read_done(agent_id)
    out: list[dict] = []
    runs = 0
    candidates = sorted(rows, key=lambda r: -float(r.get("updated") or 0))
    for row in candidates:
        sid = str(row["session_id"])
        if not row.get("archived") or sid in done:
            continue
        if row.get("memory_mode", MODE_NATIVE) != MODE_NATIVE:
            _mark_done(agent_id, sid, DONE_NO_RUN)  # hindsight 不自动双写；off 不采集也不提炼
            out.append({"session_id": sid, "ok": True, "skipped": "mode_not_native", "samples": 0})
            continue
        if _retry_exhausted(f"archive:{sid}") or not _own_personal_native(sid, agent_id):
            continue
        evidence = read_capture_evidence(agent_id, sid)
        if not evidence.get("user_message_id"):
            _mark_done(agent_id, sid, DONE_NO_RUN)   # 没有采集证据：不读 checkpoint、不倒扫
            out.append({"session_id": sid, "ok": True, "skipped": "no_capture_evidence", "samples": 0})
            continue
        all_turns = await _session_turns(sid, agent_id, limit=MAX_HISTORY_TURNS_PER_SESSION)
        turns = proven_turns(evidence, all_turns)
        if not turns:
            _mark_done(agent_id, sid, DONE_NO_RUN)   # 被证明的消息已不在历史里（已压缩 / 已删）
            out.append({"session_id": sid, "ok": True, "skipped": "evidence_not_in_history", "samples": 0})
            continue
        short = len(turns) < MIN_AUTO_SAMPLES
        if short and not _has_explicit_fact(turns):
            _mark_done(agent_id, sid, DONE_NO_RUN)   # 检查过、无需提炼：不再每个 tick 重读 checkpoint
            out.append({"session_id": sid, "ok": True, "skipped": "too_few_turns", "samples": len(turns)})
            continue
        if runs >= MAX_ARCHIVE_RUNS_PER_PASS:
            continue  # 留给下一轮（资源上限）
        runs += 1
        result = await _propose(
            agent_id, trigger=TRIGGER_ARCHIVE, turns=turns, key=_attempt_key(f"archive:{sid}"),
            kinds=[str(k) for k in ((cfg or {}).get("auto_kinds") or []) if k] or None,
        )
        _settle_key(f"archive:{sid}", result)
        if result.get("ok"):
            run_id = result.get("run_id")
            if _finished(result):
                _mark_done(agent_id, sid, run_id)   # 含 reused：补上被重启打断的标记
                if emit:
                    await _notify_proposals(agent_id, result, session_id=sid)
            out.append({"session_id": sid, "ok": True, "run_id": run_id, "samples": result.get("samples"),
                        "skipped": result.get("skipped", ""), "reused": bool(result.get("reused")),
                        "proposals": len(result.get("proposals") or []),
                        "proposal_id": _first_proposal_id(result) if result.get("proposals") else None})
        else:
            out.append({"session_id": sid, "ok": False, "error": result.get("error")})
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
            _log.exception("p1_auto_sync_thread_failed")
            box.append(None)

    worker = threading.Thread(target=_target, name="p1-auto-sync", daemon=True)
    worker.start()
    worker.join(wait_s)
    if not box:
        return None
    try:
        loop.call_soon_threadsafe(lambda: loop.create_task(_replay_events(box[0])))
    except RuntimeError:
        pass  # 主 loop 已关：事件只是加速器
    return box[0]


async def _replay_events(result: Any) -> None:
    """线程里跑完的归档提炼：有提案的会话补发 memory.changed（回到主 loop 再碰 socket）。"""
    if not isinstance(result, list):
        return
    for row in result:
        if isinstance(row, dict) and row.get("agent_id") and row.get("proposals"):
            await _notify_changed(row["agent_id"], True, action="propose", session_id=row.get("session_id"),
                                  proposal_id=row.get("proposal_id"))


def maybe_archive_distill(agent_id: str) -> list[dict]:
    """会话归档触发（契约 §2.3 同步签名）。只处理「归档提炼启用后新归档」、原生模式、
    有采集证据的本人个人会话；回合数 ≥ MIN_AUTO_SAMPLES，或短会话含明确可提炼事实。"""
    if not valid_agent_id(agent_id):
        return []
    def _run(*, emit: bool = True) -> Any:
        return _archive_distill_inner(agent_id, emit=emit)

    _run._agent_id = agent_id  # type: ignore[attr-defined]
    rows = _run_sync(_run, wait_s=SYNC_WAIT_S)
    return rows if isinstance(rows, list) else []


# ----------------------------------------------------- entry keepership ----

def _field(fact: Any, key: str) -> Any:
    return fact.get(key) if isinstance(fact, dict) else getattr(fact, key, None)


def sweep_stale_entries(agent_id: str, *, now: float | None = None) -> dict:
    """``archive_after_days`` 条目保管：生效条目超过 N 天未更新 → ``set_fact_state(archived)``
    （由 core 写侧车记录与 ``changes(action="archive")``）。默认 0 = 关。置顶 / legacy / 墓碑不动。"""
    now = time.time() if now is None else float(now)
    cfg = _config(agent_id)
    if cfg is None:
        return {"ok": False, "agent_id": agent_id, "error": "p1_core_unavailable", "archived": []}
    days = int(cfg.get("archive_after_days") or 0)
    out: dict[str, Any] = {"ok": True, "agent_id": agent_id, "archived": []}
    if days <= 0:
        return out
    cutoff = now - days * 86400
    try:
        facts = _core().list_facts(agent_id)
        pinned_or_legacy = {e.id for e in agent_store(agent_id).entries() if e.pinned or e.legacy}
        for fact in facts:
            fid = str(_field(fact, "id") or "")
            if not fid or fid in pinned_or_legacy or _field(fact, "state") != FACT_STATE_EFFECTIVE:
                continue
            if float(_field(fact, "updated") or 0) >= cutoff:
                continue
            res = _core().set_fact_state(
                agent_id, fid, FACT_STATE_ARCHIVED, request_id=f"{ARCHIVE_TAG}:{fid}",
            )
            if res.get("ok"):
                out["archived"].append(fid)
    except ImportError:
        return {**out, "ok": False, "error": "p1_core_unavailable"}
    except Exception as exc:  # noqa: BLE001
        _log.exception("p1_entry_sweep_failed agent=%s", agent_id)
        return {**out, "ok": False, "error": str(exc) or exc.__class__.__name__}
    return out


def _sweep_entries_once(*, now: float, on_archived: Any = None) -> dict:
    """条目保管巡检的同步实现（每天最多一轮；所有可用 agent）。``on_archived(agent_id, ids)``
    只在有条目被归档时调用（用来推事件）。"""
    global _LAST_ENTRY_SWEEP_AT
    if 0 <= now - _LAST_ENTRY_SWEEP_AT < ENTRY_SWEEP_INTERVAL_S:
        return {"skipped": "throttled"}
    _LAST_ENTRY_SWEEP_AT = now
    from ..agents.registry import list_agents

    archived: list[str] = []
    errors: list[str] = []
    for cfg in list_agents():
        try:
            res = sweep_stale_entries(cfg.id, now=now)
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
        await _notify_changed(agent_id, False, action="archive", entry_id=ids[0])

    loop = asyncio.get_running_loop()

    def _on_archived(agent_id: str, ids: list[str]) -> None:
        loop.call_soon_threadsafe(lambda: loop.create_task(_emit(agent_id, ids)))  # noqa: B023

    return await asyncio.to_thread(_sweep_entries_once, now=now, on_archived=_on_archived)


async def auto_pass(*, now: float | None = None) -> dict:
    """对所有可用 agent 跑一轮：归档提炼 → 空闲提炼 → 条目保管。单个 agent 失败不挡其它。"""
    now = time.time() if now is None else float(now)
    with _pass_guard() as held:
        if not held:
            return {"skipped": "busy"}
        from ..agents.registry import list_agents

        summary: dict[str, Any] = {"ok": True, "at": now, "idle": [], "archive": [], "errors": []}
        for cfg in list_agents():
            try:
                summary["archive"].extend({**r, "agent_id": cfg.id} for r in await _archive_distill_inner(cfg.id))
                idle = await _idle_distill_inner(cfg.id, now=now)
                if idle is not None:
                    summary["idle"].append({"agent_id": cfg.id, **{k: v for k, v in idle.items() if k != "proposals"},
                                            "proposals": len(idle.get("proposals") or [])})
            except Exception as exc:  # noqa: BLE001
                _log.exception("p1_auto_agent_failed agent=%s", cfg.id)
                summary["errors"].append(f"{cfg.id}:{exc}")
                summary["ok"] = False
        summary["entries"] = await _sweep_all_entries(now=now)
        return summary


async def scheduler_tick(*, now: float | None = None) -> dict:
    """调度循环每个 tick 调一次（``scheduler._tick`` 唯一调用点）；内部 60s 节流。"""
    global _LAST_PASS_AT
    now = time.time() if now is None else float(now)
    if 0 <= now - _LAST_PASS_AT < AUTO_PASS_INTERVAL_S:
        return {"skipped": "throttled"}
    _LAST_PASS_AT = now
    return await auto_pass(now=now)


def startup_sweep(*, now: float | None = None) -> dict:
    """启动维护调一次（``maintenance.run_startup_maintenance`` 唯一调用点）：只做不需要模型
    的条目保管；空闲 / 归档提炼留给调度循环（要在事件循环里读 checkpoint、调模型）。
    同步执行，事件循环已在跑时把事件排回主 loop。"""
    now = time.time() if now is None else float(now)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    def _on_archived(agent_id: str, ids: list[str]) -> None:
        if loop is not None:
            try:
                loop.call_soon_threadsafe(  # noqa: B023
                    lambda: loop.create_task(_notify_changed(agent_id, False, action="archive", entry_id=ids[0])))
            except RuntimeError:
                pass

    return _sweep_entries_once(now=now, on_archived=_on_archived)
