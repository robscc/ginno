"""记忆 P1 自动触发（auto 组，docs/memory-p1/contract.md §2.3）。

四件事，全部**只产待审提案**、绝不接受提案、绝不直写条目：

* ``effective_policy`` —— 面板「实际采集模式」的唯一推导（策略 × 全局开关 × 归档）。
* ``idle_state`` / ``maybe_idle_distill`` —— 可配置的空闲自动提炼：本人名下个人会话
  距最近一次活动满 ``idle_minutes`` 且无进行中回合时，把私有池样本交给 ``propose_facts``。
* ``maybe_archive_distill`` —— 会话归档后的一次性提炼，``p1/archived-done.json`` 打标记。
* ``sweep_stale_entries`` —— ``archive_after_days`` 条目保管（与归档触发无关）。
* ``queue_auto_turn`` / ``drain_auto_turns`` / ``recover_auto_turns`` —— **全自动回合循环**：
  ``capture=auto-save`` × ``write_target=agent`` 的本人个人原生会话，每个采集成功的回合
  都由 finalize 入队，后台线程短延迟合批后调 ``p1_core.automate_turns``（``trigger=automatic``）。
  不等 30 条、不等归档、不等用户点击，单回合也提炼；失败保留样本、限流退避、重启后由
  ``auto_pass`` 从私有池补偿。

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
* 样本数 < ``MIN_AUTO_SAMPLES`` 不调模型（全自动回合循环除外：它按回合逐条核验，单回合也提炼）。
* **自动写入只有一条路**：``_automatic_allowed``（有效模式 = auto-save × 全局采集 × 全局自动提炼）
  且 core 提供 ``automate_turns``，且每一回合都有「采集那一刻就是全自动」的证明
  （池样本 ``capture_proof.policy == "auto-save"`` / 证据行 ``auto_ids``）。core 没有约定接口时
  一切照旧只产待审提案——先审模式的语义不变。

实现按职责拆在同目录的两个子模块里，本模块保留对外命名空间（公共入口 + 测试可 patch 的名字 +
进程内状态）：

* ``p1_auto_idle`` —— ``idle_state`` / ``maybe_idle_distill``、池样本与回合的可信配对、
  ``memory.changed`` 通知；
* ``p1_auto_archive`` —— ``maybe_archive_distill`` / ``maybe_archive_distill_async``、
  归档基线、``sweep_stale_entries`` 条目保管；
* 本模块 —— 依赖惰性取用、``effective_policy``、提炼调用（``_distill`` / ``_propose``）、
  **全自动回合循环**（队列 / 定时器 / 后台线程）、调度入口（``auto_pass`` / ``scheduler_tick`` /
  ``startup_sweep``）。

子模块里凡是被测试 monkeypatch 的名字与进程内状态都经 ``_pa``（即本模块）取用，patch 语义不变。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
import time
from contextlib import contextmanager
from typing import Any

from .p1_contract import (
    BLOCK_AGENT_ARCHIVED,
    BLOCK_GLOBAL_OFF,
    BLOCK_NONE,
    BLOCK_POLICY_OFF,
    BLOCK_GLOBAL_AUTO_OFF,
    BLOCK_WRITE_TARGET_REVIEW,
    CAPTURE_MODE_AUTO_SAVE,
    CAPTURE_MODE_OFF,
    CAPTURE_MODE_REVIEW,
    DEFAULT_P1_CONFIG,
    MAX_HISTORY_TURNS_PER_SESSION,  # noqa: F401 — 对外常量（测试与调用方引用）
)
from .pool import clear_pool, read_pool
from .scope import MODE_NATIVE, resolve_scope
from .store import MemoryStoreError, valid_agent_id

_log = logging.getLogger("ginno.memory.p1_auto")

AUTO_PASS_INTERVAL_S = 60.0        # 调度 tick 30s 一次；自动提炼每 60s 最多巡检一轮
ENTRY_SWEEP_INTERVAL_S = 86400.0   # 条目保管每天最多一轮
MAX_ARCHIVE_RUNS_PER_PASS = 3      # 每轮每 agent 最多对 3 个归档会话调模型（资源上限）
MAX_IDLE_SAMPLES = 200             # 空闲提炼一次最多带最近 200 条池样本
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
# 全自动回合循环（与核心组的约定：p1_core.automate_turns(agent_id, *, turns, trigger, idempotency_key, kinds)）
TRIGGER_AUTOMATIC = "automatic"   # 契约里 trigger 的新值；core 未合并前只在这里出现
AUTO_TURN_DELAY_S = 8.0           # 回合结束 → 后台提炼的短延迟（合批窗口；不阻塞回合与 scheduler）
AUTO_RETRY_BASE_S = 30.0          # 可重试失败 / 限流后的首次退避，之后指数增长
AUTO_RETRY_MAX_S = 600.0
MAX_AUTO_RETRIES = 8              # 同一批最多尝试 8 次，然后停手（样本留在池里，重启 / 闲置路径兜底）
MAX_AUTO_TURNS = 50               # 单批最多回合数（超出的下一批）
DISTILL_TIMEOUT_S = 300.0          # 单次提炼（含模型调用）的等待上限
SYNC_WAIT_S = 600.0                # 同步包装等待异步完成的上限
ARCHIVE_TAG = "auto-archive"       # 条目保管写 changes 的 request_id 前缀

# 提炼未真正消费样本的跳过原因：池 / 归档标记都不动，下轮重试
_RETRY_SKIPPED = ("model_unavailable", "distill_in_progress")
# 自动写入此刻不被许可（策略 / 全局开关 / 会话在采集之后变了）：core 没调模型也没写任何东西。
# 既不算完成（不清池、不打归档标记），也不重试（不是瞬时故障）——样本留在池里交给先审那条腿。
_DENIED = "auto_save_denied"

_PASS_GUARD = threading.Lock()
_LAST_PASS_AT = 0.0        # 最近一轮自动巡检（进程内；重启归零 → 启动后首个 tick 即巡检）
_LAST_ENTRY_SWEEP_AT = 0.0  # 最近一轮条目保管（同上）


# 可重试跳过（模型不可用 / 已有提炼在跑）的重试次数：{幂等键: 已重试次数}。
# core 会把 skipped 的运行也记进 runs.json，同一幂等键再来只会 reused——不改键就永远
# 重试不了，所以第 n 次重试用 ``<key>#retry<n>``；进程内状态，重启后从原键重新开始。
_RETRIES: dict[str, int] = {}

# 全自动回合循环的进程内状态（都在 _AUTO_LOCK 内读写）。
_AUTO_LOCK = threading.Lock()
_AUTO_GUARD = threading.Lock()      # 同一时刻只有一个后台线程在提炼
_AUTO_QUEUE: dict[str, dict] = {}   # key → {agent_id, session_id, user_message_id, next_at}
_AUTO_INFLIGHT: dict[str, dict] = {}  # 正在被后台线程处理的回合 key → ref（空闲 / 归档路径据此让路）
_AUTO_GIVEN_UP: set[str] = set()    # 重试到顶的回合：本进程不再排队（样本仍在池里）
_AUTO_NOTIFIED: set[str] = set()    # 已发过 auto_saved 的批（避免重复通知）
_AUTO_TIMER: threading.Timer | None = None
_AUTO_LOOP: Any = None              # 入队时的事件循环：后台线程跑完后把事件排回它
MAX_RETRIES = 20   # 同一空闲窗口 / 同一归档会话最多尝试 20 次（首次 + 19 次重试），然后停手等下一次活动 / 人工处理；重试计数只在进程内


def _reset_schedule_state() -> None:
    """清掉进程内节流与重试状态（测试用；生产不调用）。"""
    global _LAST_PASS_AT, _LAST_ENTRY_SWEEP_AT, _AUTO_TIMER, _AUTO_LOOP
    _LAST_PASS_AT = 0.0
    _AUTO_LOOP = None
    _LAST_ENTRY_SWEEP_AT = 0.0
    _RETRIES.clear()
    with _AUTO_LOCK:
        timer, _AUTO_TIMER = _AUTO_TIMER, None
        _AUTO_QUEUE.clear()
        _AUTO_INFLIGHT.clear()
        _AUTO_GIVEN_UP.clear()
        _AUTO_NOTIFIED.clear()
    if timer is not None:
        timer.cancel()


def _attempt_key(base: str) -> str:
    n = _RETRIES.get(base, 0)
    return base if n == 0 else f"{base}#retry{n}"


def _settle_key(base: str, result: dict) -> None:
    """运行可结算 → 忘掉重试；可重试跳过 → 记一次重试（``_retry_exhausted`` 到顶后入口直接返回）。"""
    if _finished(result):
        _RETRIES.pop(base, None)
    elif result.get("ok") and result.get("skipped") != _DENIED:   # 不被许可不是故障：不计数、不退避重试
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


def _automates() -> bool:
    """core 是否提供了约定的全自动接口 ``automate_turns``（未合并 / 不可用 → False，一切照旧只产提案）。"""
    try:
        return callable(getattr(_core(), "automate_turns", None))
    except ImportError:
        return False
    except Exception:  # noqa: BLE001
        return False


def _automatic_allowed(policy: dict) -> bool:
    """自动写入的唯一闸：有效采集模式 = auto-save（策略 auto-save × write_target=agent × 未归档）、
    全局采集开着、全局自动提炼开着。先审 / 仅显式 / off 一律 False。"""
    return (policy["capture_mode"] == CAPTURE_MODE_AUTO_SAVE
            and bool(policy["auto_distill_pool"]) and bool(policy["global_capture"]))


def _automatic_now(agent_id: str) -> bool:
    """此刻该 agent 是否走自动写入（策略闸 × core 接口可用）。每次提炼前重新求值，不信缓存。"""
    return _automates() and _automatic_allowed(effective_policy(agent_id))


def _auto_proof(sample: dict) -> bool:
    """池样本的证明是否写明「采集那一刻就是全自动」。

    四项缺一不可，且都必须是**肯定值**：``policy == auto-save``、``write_target == agent``、
    ``global``（全局采集）与 ``auto_summarize``（全局自动提炼）都开着、会话是原生模式。
    *只凭 ``policy=auto-save`` 不算*（capture=auto-save × write_target=review 的先审历史也是这个值）；
    升级前没有 ``write_target`` / ``auto_summarize`` 字段的旧样本同样不算——它们不因后来切到全自动而被倒灌，
    只走先审那条腿产待审提案。"""
    proof = sample.get("capture_proof")
    if not isinstance(proof, dict):
        return False
    return (
        str(proof.get("policy") or "") == CAPTURE_MODE_AUTO_SAVE
        and str(proof.get("write_target") or "") == "agent"
        and proof.get("global") is True
        and proof.get("auto_summarize") is True
        and str(proof.get("mode") or "") == MODE_NATIVE
    )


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
    BLOCK_GLOBAL_AUTO_OFF: "全局自动提炼已关闭，自动保存降为先审",
    BLOCK_AGENT_ARCHIVED: "智能体已归档",
}


def effective_policy(agent_id: str) -> dict:
    """面板「实际采集模式」的唯一推导（契约 §2.3）。

    ``capture`` 策略先定模式，再被全局 ``KnowledgeConfig.capture`` / ``auto_summarize`` 与智能体归档依次压低；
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
    elif capture_mode == CAPTURE_MODE_AUTO_SAVE and not auto_distill_pool:
        # 全局自动提炼关着：没有后台提炼，自动保存无从发生 → 降为先审（不算关；开关开着时如实显示被降级）
        capture_mode, blocker = CAPTURE_MODE_REVIEW, BLOCK_GLOBAL_AUTO_OFF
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


async def _distill(agent_id: str, *, trigger: str, turns: list[dict], key: str, kinds: list[str] | None,
                  automatic: bool) -> dict:
    """按**此刻**的许可选路：``automatic`` 且 core 有约定接口 → ``automate_turns``（返回
    DistillResult + ``saved_ids`` / ``pending_ids``）；否则一律 ``propose_facts`` 只产待审提案。"""
    if automatic and _automates():
        def _run_auto() -> dict:
            return dict(_core().automate_turns(
                agent_id, trigger=trigger, turns=turns, idempotency_key=key, kinds=kinds))

        return await _run_core(_run_auto, agent_id, trigger)
    return await _propose(agent_id, trigger=trigger, turns=turns, key=key, kinds=kinds)


async def _propose(agent_id: str, *, trigger: str, turns: list[dict], key: str, kinds: list[str] | None) -> dict:
    """同步 propose_facts 放到线程里跑并限时；core 不可用 / 崩溃 → ok=False。"""
    def _run() -> dict:
        return dict(_core().propose_facts(agent_id, trigger=trigger, turns=turns, idempotency_key=key, kinds=kinds))

    return await _run_core(_run, agent_id, trigger)


async def _run_core(fn: Any, agent_id: str, trigger: str) -> dict:
    """同步 core 调用放到线程里跑并限时；core 不可用 / 超时 / 崩溃 → ok=False（自动路径绝不抛）。"""
    def _run() -> dict:
        return dict(fn())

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
    归档键按会话），上次运行在结算前崩溃 / 被重启打断时，这次把结算补上。
    ``auto_save_denied`` 不算完成：core 零写入，样本必须原样保留。"""
    return bool(result.get("ok")) and result.get("skipped") not in _RETRY_SKIPPED and result.get("skipped") != _DENIED



# ------------------------------------------------ fully automatic loop ----

_AUTO_RESULTS: list[dict] = []      # 最近几批后台提炼的结果摘要（drain_auto_turns / 测试读取；有界）


def _auto_turn_key(agent_id: str, session_id: str, user_message_id: str) -> str:
    return f"automatic:{agent_id}:{session_id}:{user_message_id}"


def _auto_batch_key(agent_id: str, refs: list[dict]) -> str:
    """批的幂等键由**回合集合**决定：同一批样本重试 / 重启补偿都落在同一键上（core 复用上次运行，
    不会重复调模型）；样本集合变了才是新的一批。"""
    digest = hashlib.sha1(",".join(sorted(f"{r['session_id']}:{r['user_message_id']}" for r in refs)).encode())
    return f"automatic-batch:{agent_id}:{digest.hexdigest()[:16]}"


def auto_turn_pending(agent_id: str) -> bool:
    """该 agent 是否有回合在后台循环里排队或正在提炼。"""
    with _AUTO_LOCK:
        return (any(r["agent_id"] == agent_id for r in _AUTO_QUEUE.values())
                or any(r["agent_id"] == agent_id for r in _AUTO_INFLIGHT.values()))


def auto_turn_busy(agent_id: str) -> set[str]:
    """正在被后台循环处理的 ``"<session_id>:<user_message_id>"``（其它路径据此让路，不重复送模型）。"""
    with _AUTO_LOCK:
        return {f"{r['session_id']}:{r['user_message_id']}"
                for r in _AUTO_INFLIGHT.values() if r["agent_id"] == agent_id}


def queue_auto_turn(agent_id: str, session_id: str, user_message_id: str) -> bool:
    """回合结束时入队（O(1)，不调模型）。同一回合（稳定 ID = 用户行 id）重复入队幂等。
    没有定时器在跑就武装一个 ``AUTO_TURN_DELAY_S`` 的后台定时器，到点合批提炼。"""
    global _AUTO_LOOP
    if not valid_agent_id(agent_id) or not session_id or not user_message_id:
        return False
    key = _auto_turn_key(agent_id, session_id, user_message_id)
    try:
        # 只认主线程上跑着的事件循环（socket 推送只能在它上面做）；同步调用 / 别的线程里的私有循环 → None，
        # 后台线程跑完后在自己的私有循环里发。结果照样落盘，不受影响。
        _AUTO_LOOP = asyncio.get_running_loop() if threading.current_thread() is threading.main_thread() else None
    except RuntimeError:
        _AUTO_LOOP = None  # 没有事件循环（同步调用）：事件发不出去，结果照样落盘
    with _AUTO_LOCK:
        if key in _AUTO_GIVEN_UP:
            return False
        if key not in _AUTO_INFLIGHT and key not in _AUTO_QUEUE:
            # 幂等：同 key 已在队列 → 不覆盖。覆盖会把 drain / 定时器刚置 0 的 next_at 重置回
            # AUTO_TURN_DELAY_S，拆散正在合的批（并发入队与 drain 竞态时模型被调两次）。
            _AUTO_QUEUE[key] = {"key": key, "agent_id": agent_id, "session_id": session_id,
                                "user_message_id": user_message_id,
                                "next_at": time.time() + AUTO_TURN_DELAY_S}   # 短延迟 = 合批窗口
        _arm_timer_locked()
    return True


def _arm_timer_locked(*, delay: float | None = None) -> None:
    """（持锁）没有定时器、没人在跑、队列里有回合 → 武装后台定时器；已有人在工作就交给它收尾时再武装。"""
    global _AUTO_TIMER
    if _AUTO_TIMER is not None or _AUTO_GUARD.locked() or not _AUTO_QUEUE:
        return
    wait = max(min(r["next_at"] for r in _AUTO_QUEUE.values()) - time.time(), 0.0)
    timer = threading.Timer(wait if delay is None else delay, _auto_worker)
    timer.name = "p1-auto-turns"
    timer.daemon = True
    _AUTO_TIMER = timer
    timer.start()


def _auto_retry_delay(batch: str) -> float:
    n = _RETRIES.get(batch, 0)
    return min(AUTO_RETRY_BASE_S * (2 ** max(n - 1, 0)), AUTO_RETRY_MAX_S)


def _auto_worker() -> None:
    global _AUTO_TIMER
    with _AUTO_LOCK:
        _AUTO_TIMER = None
    if not _AUTO_GUARD.acquire(blocking=False):
        with _AUTO_LOCK:
            _arm_timer_locked()   # 另一个后台线程正在跑：等它收尾 / 下个定时器再处理
        return
    try:
        while True:
            with _AUTO_LOCK:
                now = time.time()
                ready = [k for k, r in _AUTO_QUEUE.items() if r["next_at"] <= now][:MAX_AUTO_TURNS]
                if not ready:
                    if _AUTO_QUEUE:   # 都在退避中：到最早的那个点再来
                        _arm_timer_locked()
                    return
                batch: dict[str, list[dict]] = {}
                for k in ready:
                    ref = _AUTO_QUEUE.pop(k)
                    _AUTO_INFLIGHT[k] = ref
                    batch.setdefault(ref["agent_id"], []).append(ref)
                loop = _AUTO_LOOP
            for agent_id, refs in batch.items():
                try:
                    events = asyncio.run(_auto_turns_inner(agent_id, refs, emit=False))
                except Exception:  # noqa: BLE001 — 后台循环绝不抛；样本保留等重试
                    _log.exception("p1_auto_turn_failed agent=%s", agent_id)
                    events = []
                    _settle_auto_batch(agent_id, refs, refs, "", {"ok": False, "error": "crash"})
                _replay(loop, events)
    finally:
        _AUTO_GUARD.release()
        with _AUTO_LOCK:
            _arm_timer_locked()


def _replay(loop: Any, events: list[Any]) -> None:
    """后台线程里攒下的通知排回主事件循环（socket 只能在主 loop 上推）；入队时没有主 loop
    （同步调用方）就在本线程的私有循环里直接发。主 loop 已关 → 放弃（事件只是加速器）。"""
    if not events:
        return

    async def _all() -> None:
        for fn in events:
            await fn()

    if loop is None or loop.is_closed():
        asyncio.run(_all())   # 入队时没有主 loop，或主 loop 已经关掉（测试 / 重启）：本线程私有循环里直接发
        return
    try:
        loop.call_soon_threadsafe(lambda: loop.create_task(_all()))
    except RuntimeError:
        pass  # 主 loop 已关：事件只是加速器


def drain_auto_turns(*, wait_s: float = SYNC_WAIT_S) -> list[dict]:
    """立刻（不等短延迟、不等退避）同步跑一轮后台循环并返回各批的结果摘要；测试与同步调用方用。
    另一个线程正在跑时最多等 ``wait_s`` 秒。

    返回时保证：调用前已在跑的那一轮**已经结束**，且本轮已把此刻队列里的回合处理完。
    不能只 join 自己起的 worker：它拿不到 ``_AUTO_GUARD`` 会立刻退出，而正在跑的那个还没完——
    调用方（CLI 退出前 flush、测试断言）会误以为已经排空。"""
    global _AUTO_TIMER
    with _AUTO_LOCK:
        timer, _AUTO_TIMER = _AUTO_TIMER, None
        for ref in _AUTO_QUEUE.values():
            ref["next_at"] = 0.0
    if timer is not None:
        timer.cancel()
    if not _AUTO_GUARD.acquire(timeout=wait_s):
        return list(_AUTO_RESULTS)   # 等不到（上一轮卡死）：如实返回，不假装排空
    _AUTO_GUARD.release()
    worker = threading.Thread(target=_auto_worker, name="p1-auto-turns-sync", daemon=True)
    worker.start()
    worker.join(wait_s)
    return list(_AUTO_RESULTS)


async def _auto_turns_inner(agent_id: str, refs: list[dict], *, emit: bool = True) -> list[Any]:
    """一批回合的后台提炼（在独立线程的私有事件循环里跑）。逐条核验**最新**许可：

    * 策略闸：此刻仍是全自动（``_automatic_now``）且该会话 ``resolve_scope`` 仍是本人个人原生全自动会话；
    * 证明闸：池样本还在、配对证据齐全、且 ``capture_proof.policy == auto-save``（先审期间采集的不倒灌）；
    * 许可闸（core 写入前复核）：``auto_save_denied`` → 零写入、样本不清、不重试，回合退出循环；
    * 任一不成立 → 这条回合退出循环（样本留在池里交给原有路径，绝不自动写入）。
    成功（含 ``nothing_extracted``）→ 只清这一批真正消费的池样本；``model_unavailable`` /
    ``distill_in_progress`` / 失败 → 样本保留、指数退避重试，到顶后停手。
    """
    automatic = _automatic_now(agent_id)
    index: dict[tuple[str, str], dict] = {}
    for sample in read_pool(agent_id):
        umid = str(sample.get("user_message_id") or "")
        if umid:
            index[(str(sample.get("session_id") or ""), umid)] = sample
    turns: list[dict] = []
    kept: list[dict] = []
    scopes_ok: dict[str, bool] = {}
    for ref in refs:
        sample = index.get((ref["session_id"], ref["user_message_id"]))
        pair = _proven_pair(sample or {})
        if not automatic or sample is None or pair is None or not _auto_proof(sample):
            continue
        if ref["session_id"] not in scopes_ok:
            scopes_ok[ref["session_id"]] = _own_personal_native(ref["session_id"], agent_id, auto_save=True)
        if not scopes_ok[ref["session_id"]]:
            continue
        kept.append(ref)
        turns.append({**pair, "session_id": ref["session_id"], "user_message_id": ref["user_message_id"],
                      "turn_id": ref["user_message_id"], "pool_ids": [str(sample.get("id") or "")]})
    batch = _auto_batch_key(agent_id, kept) if kept else ""
    result: dict = {"ok": True, "agent_id": agent_id, "turns": len(turns),
                    "skipped": "not_automatic" if not turns else ""}
    events: list[Any] = []
    if turns:
        kinds = [str(k) for k in ((_config(agent_id) or {}).get("auto_kinds") or []) if k] or None
        result = await _distill(agent_id, trigger=TRIGGER_AUTOMATIC, turns=turns, key=_attempt_key(batch),
                                kinds=kinds, automatic=True)
        _settle_key(batch, result)
        if _finished(result):
            # 只清这一批真正带去、且被运行消费的样本；没有证明 / 不再许可的样本原样留在池里
            clear_pool(agent_id=agent_id, entry_ids={i for turn in turns for i in turn["pool_ids"] if i})
            if emit:
                await _notify_auto_saved(agent_id, result, batch=batch)
            else:
                events.append(lambda: _notify_auto_saved(agent_id, result, batch=batch))
        elif result.get("skipped") == _DENIED:
            result = {**result, "turns": len(turns)}   # 零写入：不清池、不重试（_settle_auto_batch 让回合出队）
            _log.info("p1_auto_turn_denied agent=%s batch=%s", agent_id, batch)
        else:
            if not result.get("ok"):
                _RETRIES[batch] = _RETRIES.get(batch, 0) + 1   # ok=False 的失败 _settle_key 不计数
            result = {**result, "turns": len(turns)}
            _log.info("p1_auto_turn_retry agent=%s batch=%s error=%s skipped=%s",
                      agent_id, batch, result.get("error"), result.get("skipped"))
    _settle_auto_batch(agent_id, refs, kept, batch, result)
    _AUTO_RESULTS.append({k: v for k, v in result.items() if k not in ("proposals", "saved_ids", "pending_ids")})
    del _AUTO_RESULTS[:-50]
    return events


def _settle_auto_batch(agent_id: str, refs: list[dict], kept: list[dict], batch: str, result: dict) -> None:
    """跑完一批后更新队列：完成的 / 不再许可的回合出队；可重试失败保留并按退避排下一次。
    ``auto_save_denied``（core 写入前复核许可不过、零写入）按「不再许可」处理：出队、不重试、不清池。"""
    with _AUTO_LOCK:
        for ref in refs:
            _AUTO_INFLIGHT.pop(ref["key"], None)
            if ref not in kept or _finished(result) or result.get("skipped") == _DENIED:
                continue  # 已清算，或不再许可：样本留在池里交给原有路径
            if _RETRIES.get(batch, 0) >= MAX_AUTO_RETRIES:
                _AUTO_GIVEN_UP.add(ref["key"])
                _log.info("p1_auto_turn_gave_up agent=%s session=%s", agent_id, ref["session_id"])
                continue
            _AUTO_QUEUE[ref["key"]] = {**ref, "next_at": time.time() + _auto_retry_delay(batch)}


def recover_auto_turns(agent_id: str) -> int:
    """重启补偿（``auto_pass`` 每个 tick 调）：全自动 agent 的私有池里还留着「采集时即全自动」
    证明的样本 = 上次进程没来得及清算的回合（进程内队列随重启丢失）。按同一稳定 ID 重新入队，
    不读 checkpoint、不调模型。此刻不是全自动的 agent 不补偿。返回入队条数。"""
    if not _automatic_now(agent_id):
        return 0
    n = 0
    for sample in read_pool(agent_id):
        if not _auto_proof(sample) or _proven_pair(sample) is None:
            continue
        if queue_auto_turn(agent_id, str(sample.get("session_id") or ""), str(sample.get("user_message_id") or "")):
            n += 1
    if n:
        _log.info("p1_auto_turns_recovered agent=%s count=%d", agent_id, n)
    return n


# --------------------------------------------------------------- archive ----


def _own_personal_native(session_id: str, agent_id: str, *, auto_save: bool = False) -> bool:
    """复核这个会话确实是该 agent 的本人个人原生会话（不只信列表；团队 / 他人 / 身份不明一律否）。
    ``auto_save=True`` 再要求此刻的会话 scope 就是全自动（capture=auto-save × write_target=agent）。"""
    scope = resolve_scope(session_id, actor_agent_id=agent_id)
    return bool(
        scope.identity_ok and scope.agent_id == agent_id and not scope.is_team
        and scope.mode == MODE_NATIVE and scope.session_id == session_id
        and (scope.auto_save if auto_save else True)
    )


def _auto_allowed(policy: dict) -> bool:
    return (policy["capture_mode"] != CAPTURE_MODE_OFF and bool(policy["auto_distill_pool"])
            and policy["policy"].get("capture") in {"auto", "auto-save"})


# --------------------------------------------------------------------------- #
# 子模块：实现按职责拆到 p1_auto_idle.py / p1_auto_archive.py，这里保留对外命名空间
# （公共入口 + 测试可 patch 的名字 + 进程内状态）
# --------------------------------------------------------------------------- #

from .p1_auto_idle import (  # noqa: E402,F401
    _first_proposal_id,
    _idle_distill_inner,
    _native_draft_pending,
    _notify_auto_saved,
    _notify_changed,
    _notify_proposals,
    _pool_turns,
    _proven_pair,
    idle_state,
    maybe_idle_distill,
)
from .p1_auto_archive import (  # noqa: E402,F401
    _archive_distill_inner,
    _done_path,
    _field,
    _has_explicit_fact,
    _mark_done,
    _read_done,
    _replay_events,
    _run_sync,
    _sweep_all_entries,
    _sweep_entries_once,
    maybe_archive_distill,
    maybe_archive_distill_async,
    snapshot_archive_baseline,
    sweep_stale_entries,
)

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
                summary["recovered"] = int(summary.get("recovered", 0)) + await asyncio.to_thread(
                    recover_auto_turns, cfg.id)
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
