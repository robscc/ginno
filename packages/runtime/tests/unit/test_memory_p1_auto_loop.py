"""记忆全自动回合循环回归（``capture.queue_auto_turn`` → ``p1_auto`` 后台合批 → ``p1_core.automate_turns``）。

全部用合成数据：agent / 会话登记 / 池样本都在 autouse ``isolated_home`` 给出的临时 ``GINNO_HOME`` 里现造；
core 按与核心组的约定用假实现替换（``p1_auto._core()`` 返回带 ``automate_turns`` 的 ``AutoCore``），
不碰真实用户数据、不调真实模型、不起真实后台定时器（一律 ``drain_auto_turns`` 同步跑）。
"""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from pathlib import Path

import pytest

from ginno_runtime.memory import capture, p1_auto, pool
from ginno_runtime.memory.p1_contract import DEFAULT_P1_CONFIG
from ginno_runtime.memory.scope import resolve_scope

from test_memory_p1_auto import (  # type: ignore[import-not-found]
    A,
    MIN,
    OTHER,
    T0,
    Env,
    FakeCore,
    _archived,
    _turn,
    _write_knowledge,
)

import test_memory_p1_auto as base  # noqa: E402 — 复用同一套 isolated env fixture

env = base.env  # noqa: F811 — pytest 按属性名登记 fixture

pytestmark = pytest.mark.unit

AUTO_PROOF = {"policy": "auto-save", "write_target": "agent", "global": True, "auto_summarize": True, "mode": "native", "at": T0}
RETRYABLE = ("model_unavailable", "distill_in_progress")


class AutoCore(FakeCore):
    """核心组约定接口 ``automate_turns`` 的假实现：返回 DistillResult + saved_ids / pending_ids，
    同一幂等键复用上次运行（和真实 core 一样）。"""

    def __init__(self) -> None:
        super().__init__()
        self.auto_calls: list[dict] = []
        self.auto_runs: dict[str, dict] = {}
        self.auto_force: dict | None = None

    def automate_turns(self, agent_id: str, *, turns: list[dict], trigger: str, idempotency_key: str,
                       kinds: list[str] | None = None) -> dict:
        self.auto_calls.append({"agent_id": agent_id, "trigger": trigger, "turns": copy.deepcopy(turns),
                                "key": idempotency_key, "kinds": kinds})
        if idempotency_key in self.auto_runs:
            return {**self.auto_runs[idempotency_key], "reused": True}
        if self.auto_force is not None:
            result = {**self.auto_force, "reused": False, "samples": len(turns)}
        else:
            result = {"ok": True, "run_id": f"ar{len(self.auto_runs) + 1}", "proposals": [], "samples": len(turns),
                      "skipped": "", "reused": False, "saved_ids": [f"e{len(self.auto_runs) + 1}"], "pending_ids": []}
        if result.get("ok") and result.get("skipped") not in RETRYABLE:
            self.auto_runs[idempotency_key] = result
        return result


@pytest.fixture
def auto_env(request, monkeypatch) -> Env:
    """在既有 ``test_memory_p1_auto.env``（按 ``request`` 取，避免与导入名重名）之上：换成带
    ``automate_turns`` 的 core，agent 设为全自动。"""
    env = request.getfixturevalue("env")
    env.core = AutoCore()
    monkeypatch.setattr(p1_auto, "_core", lambda: env.core)
    p1_auto._reset_schedule_state()
    p1_auto._AUTO_RESULTS.clear()
    _set_auto_policy(A)
    return env


def _set_auto_policy(agent_id: str) -> None:
    from ginno_runtime.agents import registry as agents_reg

    agents_reg.update_agent(agent_id, {"memory_policy": {"capture": "auto-save", "write_target": "agent"}})


def _turn_done(auto_env: Env, sid: str, n: int, *, user: str = "请以后回答都用中文", proof: dict | None = AUTO_PROOF,
               policy_capture: str = "auto-save") -> dict:
    """模拟 finalize 的回合结束采集：按**当时**的策略解析 scope → ``capture.capture_turn`` →
    ``capture.queue_auto_turn``。返回写入的池样本。"""
    from ginno_runtime.agents import registry as agents_reg

    agents_reg.update_agent(A, {"memory_policy": {"capture": policy_capture,
                                                  "write_target": "agent" if policy_capture == "auto-save" else "review"}})
    scope = resolve_scope(sid, actor_agent_id=A)
    assert capture.capture_turn(scope, sid, f"好的，以后都用中文回答 {n}", turn_id=f"{sid}-u{n}",
                                user_message_id=f"{sid}-u{n}", user_text=user)
    capture.queue_auto_turn(scope, sid, f"{sid}-u{n}")
    agents_reg.update_agent(A, {"memory_policy": {"capture": "auto-save", "write_target": "agent"}})
    samples = [s for s in pool.read_pool(A) if s.get("user_message_id") == f"{sid}-u{n}"]
    assert len(samples) == 1
    return samples[0]


def _fast_forward(auto_env: Env) -> None:
    """把退避中的回合拉到「现在到点」（不 sleep）。"""
    with p1_auto._AUTO_LOCK:
        for ref in p1_auto._AUTO_QUEUE.values():
            ref["next_at"] = 0.0


# ------------------------------------------------------------- 单回合 ----

def test_single_turn_is_distilled_without_threshold(auto_env: Env) -> None:
    """单回合也提炼：不等 30 条阈值、不等归档、不等用户点击；成功后只清这一条样本。"""
    sid = "s-one"
    auto_env.session(sid)
    sample = _turn_done(auto_env, sid, 0)
    assert len(pool.read_pool(A)) == 1 < 30
    assert p1_auto.auto_turn_pending(A) is True and auto_env.core.auto_calls == []   # 入队不调模型
    out = p1_auto.drain_auto_turns()
    assert len(auto_env.core.auto_calls) == 1 and len(auto_env.core.calls) == 0       # 不走 propose
    call = auto_env.core.auto_calls[0]
    assert call["agent_id"] == A and call["trigger"] == "automatic"
    assert len(call["turns"]) == 1
    turn = call["turns"][0]
    assert turn["user_message_id"] == turn["turn_id"] == f"{sid}-u0"
    assert turn["user_text"] == "请以后回答都用中文" and "以后都用中文" in turn["assistant_text"]
    assert call["key"] == p1_auto._auto_batch_key(A, [sample and {"session_id": sid, "user_message_id": f"{sid}-u0"}])
    assert out[-1]["ok"] is True and out[-1]["skipped"] == ""
    assert pool.read_pool(A) == []                                                   # 只清真正消费的样本
    assert p1_auto.auto_turn_pending(A) is False
    # 同一批再 drain：队列已空，不再打模型
    assert p1_auto.drain_auto_turns()[-1] is out[-1] and len(auto_env.core.auto_calls) == 1


def test_auto_saved_event_has_no_body_and_is_sent_once(auto_env: Env) -> None:
    """成功后发一条 ``memory.changed action=auto_saved``：agent_id / entry_id / saved_count / pending_count /
    run_id，**不带正文**；同一批不重复通知（即使重启补偿后 core 复用上次运行）。"""
    sid = "s-evt"
    auto_env.session(sid)
    _turn_done(auto_env, sid, 0)
    p1_auto.drain_auto_turns()
    assert auto_env.events == [{"agent_id": A, "draft": False, "action": "auto_saved", "entry_id": "e1",
                                "saved_count": 1, "pending_count": 0, "run_id": "ar1"}]
    dumped = json.dumps(auto_env.events, ensure_ascii=False)
    assert "中文" not in dumped and "text" not in dumped and "content" not in dumped
    # 同一批（同一幂等键）在事件循环里再跑一次：core 复用上次运行，不再发第二条 auto_saved
    refs = [{"key": "k", "agent_id": A, "session_id": sid, "user_message_id": f"{sid}-u0"}]
    auto_env.core.auto_runs.clear()
    pool.append_to_pool(sid, A, "回答", target="agent", user_message_id=f"{sid}-u0", user_text="问题",
                        capture_proof=AUTO_PROOF)
    asyncio.run(p1_auto._auto_turns_inner(A, refs))
    assert len(auto_env.events) == 1 and pool.read_pool(A) == []


def test_pending_only_result_keeps_propose_event(auto_env: Env, monkeypatch) -> None:
    """只有待审（saved_ids 空、pending_ids 非空）→ 沿用 propose；无保存又无待审 → 不打扰。"""
    sid = "s-pend"
    auto_env.session(sid)
    _turn_done(auto_env, sid, 0)
    auto_env.core.auto_force = {"ok": True, "run_id": "ar", "proposals": [{"id": "pp1"}], "saved_ids": [],
                                "pending_ids": ["pp1"], "skipped": ""}
    p1_auto.drain_auto_turns()
    assert auto_env.events == [{"agent_id": A, "draft": True, "action": "propose", "proposal_id": "pp1",
                                "session_id": None}]
    auto_env.events.clear()
    _turn_done(auto_env, sid, 1)
    auto_env.core.auto_force = {"ok": True, "run_id": "ar2", "proposals": [], "saved_ids": [], "pending_ids": [],
                                "skipped": "nothing_extracted"}
    p1_auto.drain_auto_turns()
    assert auto_env.events == [] and pool.read_pool(A) == []   # nothing_extracted = 正常完成，样本清算


# --------------------------------------------------------------- 合批 ----

def test_short_delay_batches_turns_and_is_idempotent(auto_env: Env) -> None:
    """短延迟内多个回合合成一批、只调一次模型；同一回合（稳定 ID）重复入队幂等。"""
    sid = "s-batch"
    auto_env.session(sid)
    for n in range(4):
        _turn_done(auto_env, sid, n)
    assert capture.queue_auto_turn(resolve_scope(sid, actor_agent_id=A), sid, f"{sid}-u1") is True
    assert capture.queue_auto_turn(resolve_scope(sid, actor_agent_id=A), sid, f"{sid}-u1") is True
    with p1_auto._AUTO_LOCK:
        assert len(p1_auto._AUTO_QUEUE) == 4
    p1_auto.drain_auto_turns()
    assert len(auto_env.core.auto_calls) == 1
    assert [t["turn_id"] for t in auto_env.core.auto_calls[0]["turns"]] == [f"{sid}-u{n}" for n in range(4)]
    assert pool.read_pool(A) == []
    # 定时器确实被武装过（短延迟后台合批），drain 只是把它换成同步执行
    _turn_done(auto_env, sid, 9)
    assert p1_auto._AUTO_TIMER is not None and p1_auto._AUTO_TIMER.daemon
    p1_auto.drain_auto_turns()
    assert len(auto_env.core.auto_calls) == 2


def test_requeue_does_not_reset_drained_batch(auto_env: Env) -> None:
    """回归（2026-12-21 CI 四连红）：``queue_auto_turn`` 对**已在队列**的 key 必须幂等。

    修复前它无条件覆盖 ``next_at``：drain 刚把一批置 0，并发的重复入队（同回合 finalize 重试、
    同步副本）又把它们重置回 ``AUTO_TURN_DELAY_S`` → 正在合的批被拆开 → 模型被调两次。"""
    sid = "s-requeue"
    auto_env.session(sid)
    for n in range(3):
        _turn_done(auto_env, sid, n)
    with p1_auto._AUTO_LOCK:
        for ref in p1_auto._AUTO_QUEUE.values():
            ref["next_at"] = 0.0            # drain 的第一步
        keys = sorted(p1_auto._AUTO_QUEUE)
    assert len(keys) == 3
    scope = resolve_scope(sid, actor_agent_id=A)
    for n in range(3):                       # 并发重复入队同一批（修复前会重置 next_at）
        assert capture.queue_auto_turn(scope, sid, f"{sid}-u{n}") is True
    with p1_auto._AUTO_LOCK:
        assert [p1_auto._AUTO_QUEUE[k]["next_at"] for k in keys] == [0.0, 0.0, 0.0]


def test_drain_waits_for_the_round_already_running(auto_env: Env, monkeypatch) -> None:
    """回归（2026-12-21 CI 四连红）：``drain_auto_turns`` 返回时，调用前已在跑的那一轮必须已结束。

    修复前它只 join 自己起的 worker；那个 worker 拿不到 ``_AUTO_GUARD`` 会立刻退出，而真正在跑的
    那一轮还没完——CLI 退出前 flush / 测试断言会误以为已排空（``auto_calls == 0``、池未清）。"""
    sid = "s-drain-wait"
    auto_env.session(sid)
    _turn_done(auto_env, sid, 0)
    started, release = threading.Event(), threading.Event()
    real = auto_env.core.automate_turns

    def slow(*a, **k):
        started.set()
        assert release.wait(10), "test never released the in-flight round"
        return real(*a, **k)

    monkeypatch.setattr(auto_env.core, "automate_turns", slow)
    bg = threading.Thread(target=p1_auto.drain_auto_turns, name="round-in-flight", daemon=True)
    bg.start()
    assert started.wait(10), "background round never reached the model"
    # 后台那轮正拿着 GUARD 在模型里；此刻 drain 必须等它，而不是立刻返回
    threading.Timer(0.3, release.set).start()
    t0 = time.monotonic()
    p1_auto.drain_auto_turns(wait_s=10)
    waited = time.monotonic() - t0
    assert waited >= 0.25, "drain returned before the in-flight round finished"
    assert len(auto_env.core.auto_calls) == 1 and pool.read_pool(A) == []
    bg.join(10)
    assert not bg.is_alive()


def test_concurrent_queues_and_drains_call_model_once(auto_env: Env) -> None:
    sid = "s-conc"
    auto_env.session(sid)
    samples = [_turn_done(auto_env, sid, n) for n in range(3)]
    del samples
    barrier = threading.Barrier(6)

    def _queue(n: int) -> None:
        barrier.wait()
        capture.queue_auto_turn(resolve_scope(sid, actor_agent_id=A), sid, f"{sid}-u{n % 3}")

    def _drain() -> None:
        barrier.wait()
        p1_auto.drain_auto_turns()

    threads = [threading.Thread(target=_queue, args=(n,)) for n in range(4)] + \
        [threading.Thread(target=_drain) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    p1_auto.drain_auto_turns()
    assert not any(t.is_alive() for t in threads)
    assert len(auto_env.core.auto_calls) == 1 and len(auto_env.core.auto_calls[0]["turns"]) == 3
    assert pool.read_pool(A) == [] and p1_auto._AUTO_INFLIGHT == {}


def test_inflight_turn_is_left_alone_by_idle_path(auto_env: Env, monkeypatch) -> None:
    """后台循环正在处理的样本，空闲路径不重复送模型；排队 / 处理中时 idle_state 报 distill_in_progress。"""
    sid = "s-idle"
    auto_env.core.config.update({"idle_distill": True, "idle_minutes": 30})
    auto_env.session(sid, updated=T0)
    for n in range(3):
        _turn_done(auto_env, sid, n)
    now = T0 + 30 * MIN
    assert p1_auto.idle_state(A, now=now)["blocked"] == "distill_in_progress"
    assert p1_auto.auto_turn_busy(A) == set()        # 还没开跑：只是排队
    gate = threading.Event()

    def _slow(agent_id, *, turns, trigger, idempotency_key, kinds=None):  # noqa: ANN001
        gate.wait(10)
        return AutoCore.automate_turns(auto_env.core, agent_id, turns=turns, trigger=trigger,
                                       idempotency_key=idempotency_key, kinds=kinds)

    monkeypatch.setattr(auto_env.core, "automate_turns", _slow)
    worker = threading.Thread(target=p1_auto.drain_auto_turns, daemon=True)
    worker.start()
    for _ in range(200):
        if p1_auto.auto_turn_busy(A):
            break
        threading.Event().wait(0.01)
    assert p1_auto.auto_turn_busy(A) == {f"{sid}:s-idle-u{n}" for n in range(3)}
    busy = p1_auto.auto_turn_busy(A)
    turns = p1_auto._pool_turns(A, pool.read_pool(A))
    assert turns == [] or not any(f"{t['session_id']}:{t['user_message_id']}" in busy for t in turns)
    gate.set()
    worker.join(30)
    assert not worker.is_alive()
    assert len(auto_env.core.auto_calls) == 1 and len(auto_env.core.calls) == 0


# ------------------------------------------------------- 失败 / 重试 ----

@pytest.mark.parametrize("skipped", RETRYABLE)
def test_retryable_skip_keeps_samples_and_backs_off(auto_env: Env, skipped: str) -> None:
    """模型不可用 / 已有提炼在跑：样本保留、不打通知、退避期内不重复打模型，到点后换 ``#retry<n>`` 重试。"""
    sid = "s-retry"
    auto_env.session(sid)
    _turn_done(auto_env, sid, 0)
    auto_env.core.auto_force = {"ok": True, "run_id": "", "proposals": [], "saved_ids": [], "pending_ids": [],
                                "skipped": skipped}
    p1_auto.drain_auto_turns()
    assert len(auto_env.core.auto_calls) == 1 and len(pool.read_pool(A)) == 1
    assert p1_auto.auto_turn_pending(A) is True
    import time as _time

    with p1_auto._AUTO_LOCK:
        ref = next(iter(p1_auto._AUTO_QUEUE.values()))
        assert ref["next_at"] - _time.time() >= p1_auto.AUTO_RETRY_BASE_S - 5
    p1_auto._auto_worker()                             # 真实的后台工作函数：退避期内不调模型
    assert len(auto_env.core.auto_calls) == 1
    auto_env.core.auto_force = None
    _fast_forward(auto_env)
    p1_auto._auto_worker()
    assert len(auto_env.core.auto_calls) == 2
    assert auto_env.core.auto_calls[1]["key"].endswith("#retry1")
    assert auto_env.core.auto_calls[0]["key"].split("#")[0] == auto_env.core.auto_calls[1]["key"].split("#")[0]
    assert pool.read_pool(A) == [] and p1_auto.auto_turn_pending(A) is False


def test_crash_and_error_keep_samples_and_give_up_after_bound(auto_env: Env, monkeypatch) -> None:
    """ok=False（超时 / 崩溃 / 限流）同样保留样本、指数退避；到 MAX_AUTO_RETRIES 停手（样本仍在池里，
    重启补偿 / 闲置路径兜底）。"""
    sid = "s-giveup"
    auto_env.session(sid)
    _turn_done(auto_env, sid, 0)
    auto_env.core.auto_force = {"ok": False, "error": "distill_timeout"}
    delays = []
    real = p1_auto._auto_retry_delay
    monkeypatch.setattr(p1_auto, "_auto_retry_delay", lambda b: delays.append(real(b)) or 0.0)
    for _ in range(p1_auto.MAX_AUTO_RETRIES + 3):
        _fast_forward(auto_env)
        p1_auto.drain_auto_turns()
    assert len(auto_env.core.auto_calls) == p1_auto.MAX_AUTO_RETRIES
    assert delays == sorted(delays) and delays[0] == p1_auto.AUTO_RETRY_BASE_S and delays[-1] <= p1_auto.AUTO_RETRY_MAX_S
    assert len(pool.read_pool(A)) == 1 and p1_auto.auto_turn_pending(A) is False
    assert capture.queue_auto_turn(resolve_scope(sid, actor_agent_id=A), sid, f"{sid}-u0") is False  # 停手后不再入队


def test_restart_reuses_run_and_settles_pool(auto_env: Env) -> None:
    """重启：进程内队列丢失，池里还留着带全自动证明的样本 → recover 重新入队 → 同一批同一键，
    core 复用上次运行（不再调模型）并补上清算。"""
    sid = "s-restart"
    auto_env.session(sid)
    _turn_done(auto_env, sid, 0)
    p1_auto.drain_auto_turns()
    key = auto_env.core.auto_calls[0]["key"]
    # 模拟「运行成功但清算前进程退出」：样本回到池里、队列清空
    pool.append_to_pool(sid, A, "回答", target="agent", user_message_id=f"{sid}-u0", user_text="问题",
                        capture_proof=AUTO_PROOF)
    p1_auto._reset_schedule_state()
    assert p1_auto.recover_auto_turns(A) == 1 and p1_auto.auto_turn_pending(A) is True
    p1_auto.drain_auto_turns()
    assert len(auto_env.core.auto_calls) == 2 and auto_env.core.auto_calls[1]["key"] == key
    assert pool.read_pool(A) == []
    assert p1_auto.recover_auto_turns(A) == 0


def test_auto_pass_recovers_leftovers_per_agent(auto_env: Env) -> None:
    sid = "s-pass"
    auto_env.session(sid)
    _turn_done(auto_env, sid, 0)
    summary = asyncio.run(p1_auto.auto_pass(now=T0 + 10_000))
    assert summary["recovered"] == 1 and p1_auto.auto_turn_pending(A) is True
    p1_auto.drain_auto_turns()
    assert len(auto_env.core.auto_calls) == 1


# ------------------------------------------------- 切换 / 隔离（不触发） ----

def test_review_captured_turn_is_not_auto_written_after_switch(auto_env: Env) -> None:
    """先审期间采集的回合，切到全自动后不倒灌：后台循环不碰它，样本留在池里。"""
    sid = "s-switch"
    auto_env.session(sid)
    sample = _turn_done(auto_env, sid, 0, proof={"policy": "auto", "global": True, "mode": "native", "at": T0},
                        policy_capture="auto")
    assert sample["capture_proof"]["policy"] == "auto"
    p1_auto.drain_auto_turns()
    assert auto_env.core.auto_calls == [] and len(pool.read_pool(A)) == 1
    assert p1_auto.recover_auto_turns(A) == 0                 # 补偿也只认全自动证明


def test_unproven_and_pre_upgrade_samples_never_auto_written(auto_env: Env) -> None:
    sid = "s-unproven"
    auto_env.session(sid)
    pool.append_to_pool(sid, A, "没有证明的旧样本", target="agent")                       # 升级前：无用户行 id
    pool.append_to_pool(sid, A, "证明缺失的样本", target="agent", user_message_id=f"{sid}-x", user_text="q",
                        capture_proof={})                                                   # capture_proof 为空
    assert p1_auto.recover_auto_turns(A) == 0
    p1_auto.queue_auto_turn(A, sid, f"{sid}-x")
    p1_auto.drain_auto_turns()
    assert auto_env.core.auto_calls == [] and len(pool.read_pool(A)) == 2


@pytest.mark.parametrize("switch", ["policy_off", "write_target_review", "global_capture_off",
                                    "auto_summarize_off", "no_automate_api", "hindsight", "team", "other_agent",
                                    "agent_archived"])
def test_turn_queued_but_no_longer_permitted_is_not_written(auto_env: Env, monkeypatch, switch: str) -> None:
    """入队后、提炼前许可被撤掉（逐条核验**最新**许可）：不调模型、样本留在池里。"""
    sid = "s-gate"
    from ginno_runtime.agents import registry as agents_reg

    auto_env.session(sid)
    _turn_done(auto_env, sid, 0)
    if switch == "policy_off":
        agents_reg.update_agent(A, {"memory_policy": {"capture": "off", "write_target": "agent"}})
    elif switch == "write_target_review":
        agents_reg.update_agent(A, {"memory_policy": {"capture": "auto-save", "write_target": "review"}})
    elif switch == "global_capture_off":
        _write_knowledge(capture=False)
    elif switch == "auto_summarize_off":
        _write_knowledge(auto_summarize=False)
    elif switch == "no_automate_api":
        monkeypatch.setattr(p1_auto, "_core", lambda: FakeCore())      # core 未提供约定接口
    elif switch == "hindsight":
        auto_env.session(sid, memory_mode="hindsight")
    elif switch == "team":
        auto_env.session(sid, type="team")
        monkeypatch.setattr(p1_auto, "_own_personal_native", lambda *a, **k: False)
    elif switch == "other_agent":
        _ensure_other = auto_env.session
        _ensure_other(sid, agent_id=OTHER)
    else:
        agents_reg.update_agent(OTHER, {"memory_policy": {"capture": "auto-save", "write_target": "agent"}})
        auto_env.session(sid, agent_id=OTHER)
        agents_reg.archive_agent(OTHER)
    p1_auto.drain_auto_turns()
    assert auto_env.core.auto_calls == [] and auto_env.core.calls == []
    assert len(pool.read_pool(A)) == 1 and p1_auto.auto_turn_pending(A) is False


def test_capture_queue_only_accepts_fully_automatic_scope(auto_env: Env) -> None:
    """``capture.queue_auto_turn`` 的入口闸：仅显式 / 先审 / 团队 / off / hindsight / 无用户行 id 一律不入队。"""
    sid = "s-entry"
    from ginno_runtime.agents import registry as agents_reg

    auto_env.session(sid)
    umid = f"{sid}-u0"
    for capture_mode, target in (("review", "agent"), ("auto-save", "review"), ("off", "agent")):
        agents_reg.update_agent(A, {"memory_policy": {"capture": capture_mode, "write_target": target}})
        assert capture.queue_auto_turn(resolve_scope(sid, actor_agent_id=A), sid, umid) is False
    agents_reg.update_agent(A, {"memory_policy": {"capture": "auto-save", "write_target": "agent"}})
    assert capture.queue_auto_turn(resolve_scope(sid, actor_agent_id=A), sid, None) is False
    assert capture.queue_auto_turn(resolve_scope(sid, actor_agent_id=A), sid, umid) is True
    with p1_auto._AUTO_LOCK:
        p1_auto._AUTO_QUEUE.clear()
        timer, p1_auto._AUTO_TIMER = p1_auto._AUTO_TIMER, None
    timer.cancel()


def test_finalize_routes_auto_save_turns_to_loop_and_keeps_legacy_fallback() -> None:
    """finalize：全自动回合 → 入队（自动写入只有这一条路，不再走阈值路径，避免重复处理 / 第二套实现）；
    其余策略走阈值路径（只产待审草稿）。finalize 不直接 import p1_auto（契约 §8 单一调用点不变）。"""
    root = Path(__file__).resolve().parents[2] / "src" / "ginno_runtime"
    fin = (root / "api" / "stream" / "stages" / "finalize.py").read_text(encoding="utf-8")
    assert "p1_auto" not in fin
    assert "from ....memory.capture import queue_auto_turn" in fin
    assert "auto_save_private" not in fin and "auto_turn_loop_enabled" not in fin   # 没有第二条自动应用路径
    start = fin.index("if _scope.auto_save and _user_row_id and _mem_cfg.auto_summarize:")
    branch = fin[start:fin.index("instincts import", start)]
    assert "queue_auto_turn(_scope, ctx.session_id, _user_row_id)" in branch
    assert "elif _mem_cfg.auto_summarize and await asyncio.to_thread(maybe_auto_distill_private" in branch
    assert "await" not in branch[:branch.index("elif")]   # 入队是同步 O(1)，不阻塞回合


# ----------------------------------------------- 空闲 / 归档同一规则 ----

def test_idle_uses_automation_for_strict_samples_and_propose_for_review_ones(auto_env: Env) -> None:
    """空闲：全自动证明的回合走自动写入；先审期间采集的回合照旧只产待审提案（各一次调用、各清各的）。"""
    sid = "s-idle2"
    auto_env.core.config.update({"idle_distill": True, "idle_minutes": 30})
    auto_env.session(sid, updated=T0)
    for n in range(3):
        auto_env.sample(sid, f"全自动样本 {n}", at=T0 + n, user_id=f"a{n}", proof=AUTO_PROOF)
    for n in range(3, 6):
        auto_env.sample(sid, f"先审样本 {n}", at=T0 + n, user_id=f"a{n}",
                        proof={"policy": "auto", "global": True, "mode": "native", "at": T0})
    now = T0 + 30 * MIN
    result = asyncio.run(p1_auto.maybe_idle_distill(A, now=now))
    assert [c["trigger"] for c in auto_env.core.auto_calls] == ["idle"]
    assert [t["turn_id"] for t in auto_env.core.auto_calls[0]["turns"]] == ["a0", "a1", "a2"]
    assert [c["trigger"] for c in auto_env.core.calls] == ["idle"]
    assert [t["turn_id"] for t in auto_env.core.calls[0]["turns"]] == ["a3", "a4", "a5"]
    assert auto_env.core.calls[0]["key"].endswith(":review") and result["run_id"] == "ar1"
    assert auto_env.events[0]["action"] == "auto_saved" and auto_env.events[1]["action"] == "propose"
    assert pool.read_pool(A) == []
    # 再跑：池已空，不重复调模型
    assert asyncio.run(p1_auto.maybe_idle_distill(A, now=now)) is None
    assert len(auto_env.core.auto_calls) == 1 and len(auto_env.core.calls) == 1


def test_idle_without_automate_api_still_only_proposes(auto_env: Env, monkeypatch) -> None:
    """core 没有约定接口：全自动策略下空闲仍只产提案（先审语义不变，不自动写入）。"""
    sid = "s-idle3"
    core = FakeCore()
    core.config.update({"idle_distill": True, "idle_minutes": 30})
    monkeypatch.setattr(p1_auto, "_core", lambda: core)
    auto_env.session(sid, updated=T0)
    for n in range(3):
        auto_env.sample(sid, f"全自动样本 {n}", at=T0 + n, user_id=f"a{n}", proof=AUTO_PROOF)
    asyncio.run(p1_auto.maybe_idle_distill(A, now=T0 + 30 * MIN))
    assert len(core.calls) == 1 and core.calls[0]["trigger"] == "idle"
    assert core.calls[0]["key"] == f"idle:{A}:{int(T0 + 30 * MIN)}"
    assert all(e["action"] == "propose" for e in auto_env.events)


def test_archive_splits_by_auto_ids_and_marks_done(auto_env: Env) -> None:
    """归档：证据行 ``auto_ids`` 里的回合走自动写入，其余只产提案；两条腿都完成才打归档标记。"""
    from ginno_runtime.memory.capture import note_capture_evidence

    _archived(auto_env, "s-arc", turns=4, evidence="none")
    auto_env.history.turns["s-arc"][0]["user_text"] = "以后请始终用中文回答"
    for n, row in enumerate(auto_env.history.turns["s-arc"]):
        note_capture_evidence(A, "s-arc", row["user_message_id"], auto=n >= 2)
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert len(out) == 1 and out[0]["ok"] is True and out[0]["auto_saved"] == 1 and out[0]["proposals"] == 1
    assert [t["turn_id"] for t in auto_env.core.auto_calls[0]["turns"]] == ["s-arc-u2", "s-arc-u3"]
    assert auto_env.core.auto_calls[0]["trigger"] == "archive" and auto_env.core.auto_calls[0]["key"] == "archive:s-arc"
    assert [t["turn_id"] for t in auto_env.core.calls[0]["turns"]] == ["s-arc-u0", "s-arc-u1"]
    assert auto_env.core.calls[0]["key"] == "archive:s-arc:review"
    assert json.loads(p1_auto._done_path(A).read_text(encoding="utf-8")) == {"s-arc": "ar1"}
    assert [e["action"] for e in auto_env.events] == ["auto_saved", "propose"]
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == []
    assert len(auto_env.core.auto_calls) == 1 and len(auto_env.core.calls) == 1


def test_archive_without_auto_ids_only_proposes(auto_env: Env) -> None:
    """升级前归档的证据行没有 ``auto_ids``：全自动策略下也只产待审提案，不自动写入。"""
    _archived(auto_env, "s-arc2", turns=3)
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert out[0]["ok"] is True and "auto_saved" not in out[0]
    assert auto_env.core.auto_calls == [] and len(auto_env.core.calls) == 1
    assert auto_env.core.calls[0]["key"] == "archive:s-arc2"


def test_capture_evidence_records_auto_ids_only_for_auto_save(auto_env: Env) -> None:
    from ginno_runtime.memory.capture import note_capture_evidence, read_capture_evidence

    note_capture_evidence(A, "s-ev", "u0")
    note_capture_evidence(A, "s-ev", "u1", auto=True)
    note_capture_evidence(A, "s-ev", "u0")            # 旧 id 再次出现（非全自动）不会被升级
    row = read_capture_evidence(A, "s-ev")
    assert row["user_message_ids"] == ["u0", "u1"] and row["auto_ids"] == ["u1"]
    # 旧版证据行（没有 auto_ids）读出来就是空
    p = p1_auto._done_path(A).parent / "capture-evidence.json"
    p.write_text(json.dumps({"s-old": {"user_message_id": "o0", "user_message_ids": ["o0"], "count": 1}}), "utf-8")
    assert capture._auto_ids(read_capture_evidence(A, "s-old")) == []


def test_default_policy_agent_never_enters_the_loop(auto_env: Env) -> None:
    """默认策略（capture=auto × write_target=review）的 agent：入队被拒、恢复为 0、空闲只产提案。"""
    from ginno_runtime.agents import registry as agents_reg

    sid = "s-default"
    agents_reg.update_agent(A, {"memory_policy": {"capture": "auto", "write_target": "review"}})
    auto_env.session(sid, updated=T0)
    auto_env.sample(sid, "默认策略样本", at=T0, user_id="d0", proof=AUTO_PROOF)
    assert capture.queue_auto_turn(resolve_scope(sid, actor_agent_id=A), sid, "d0") is False
    assert p1_auto.recover_auto_turns(A) == 0
    assert DEFAULT_P1_CONFIG["idle_distill"] is False
    p1_auto.drain_auto_turns()
    assert auto_env.core.auto_calls == []
