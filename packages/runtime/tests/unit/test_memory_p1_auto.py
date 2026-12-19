"""记忆 P1 自动触发回归（auto 组，docs/memory-p1/contract.md §2.3）。

全部用合成数据：agent / 会话登记 / 池样本都在 isolated_home 里现造；尚未合并的
core（``p1_core``）与 api（``p1_history``）按契约用假实现替换（``p1_auto._core`` /
``p1_auto._history``），不碰真实用户数据、不调真实模型。时钟一律走 ``now=`` 注入。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from dataclasses import replace
from pathlib import Path

import pytest

from ginno_runtime import paths
from ginno_runtime.agents import registry as agents_reg
from ginno_runtime.knowledge.config import load_knowledge_config
from ginno_runtime.memory import p1_auto, pool
from ginno_runtime.memory.p1_contract import DEFAULT_P1_CONFIG
from ginno_runtime.memory.scope import resolve_scope
from ginno_runtime.server_shared import _RUNNING_TURNS, _SESSIONS

pytestmark = pytest.mark.unit

A = "dev"
OTHER = "zeta"   # ensure_seeded 不种这个名字


def _ensure_agent(agent_id: str) -> None:
    if agents_reg.get_agent(agent_id) is None:
        agents_reg.create_agent({"id": agent_id, "name": agent_id.title()})
T0 = 1_800_000_000.0  # 固定基准时刻；所有会话活动时间由它推算
MIN = 60.0


# ---------------------------------------------------------------- fakes ----

class FakeCore:
    """契约 §2.1 里 auto 会用到的子集：配置、提炼、条目状态。"""

    def __init__(self) -> None:
        self.config: dict = dict(DEFAULT_P1_CONFIG)
        self.calls: list[dict] = []
        self.runs: dict[str, dict] = {}
        self.force: dict | None = None
        self.running = False
        self.facts: dict[str, list[dict]] = {}
        self.state_calls: list[tuple] = []

    def get_p1_config(self, agent_id: str) -> dict:
        return copy.deepcopy(self.config)

    def propose_facts(self, agent_id: str, *, trigger: str, turns: list[dict], idempotency_key: str,
                      kinds: list[str] | None = None, request_id: str | None = None) -> dict:
        self.calls.append({"agent_id": agent_id, "trigger": trigger, "turns": copy.deepcopy(turns),
                           "key": idempotency_key, "kinds": kinds})
        if idempotency_key in self.runs:
            return {**self.runs[idempotency_key], "reused": True}
        if self.force is not None:
            result = {**self.force, "reused": False}
        else:
            result = {"ok": True, "run_id": f"r{len(self.runs) + 1}", "proposals": [{"id": f"p{len(self.runs) + 1}"}],
                      "samples": len(turns), "skipped": "", "reused": False}
        if result.get("ok"):
            self.runs[idempotency_key] = result
        return result

    def is_distill_running(self, agent_id: str) -> bool:
        return self.running

    def list_facts(self, agent_id: str) -> list[dict]:
        return copy.deepcopy(self.facts.get(agent_id, []))

    def set_fact_state(self, agent_id: str, entry_id: str, state: str, **kw) -> dict:
        self.state_calls.append((agent_id, entry_id, state, kw))
        for fact in self.facts.setdefault(agent_id, []):
            if fact["id"] == entry_id:
                fact["state"] = state
        return {"ok": True}


class FakeHistory:
    """契约 §2.2 的 own_sessions / session_turns；行里多带 agent_id 便于按 agent 过滤。"""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.turns: dict[str, list[dict]] = {}
        self.turn_calls: list[tuple[str, int]] = []
        self.own_calls = 0

    def own_sessions(self, agent_id: str, *, project_slug: str | None = None, include_archived: bool = True,
                     limit: int = 200) -> list[dict]:
        self.own_calls += 1
        out = [dict(r) for r in self.rows if r["agent_id"] == agent_id and (include_archived or not r.get("archived"))]
        return sorted(out, key=lambda r: -float(r.get("updated") or 0))[:limit]

    async def session_turns(self, session_id: str, agent_id: str, *, limit: int = 200) -> list[dict]:
        self.turn_calls.append((session_id, limit))
        return copy.deepcopy(self.turns.get(session_id, []))


class Env:
    def __init__(self, monkeypatch) -> None:
        self.core = FakeCore()
        self.history = FakeHistory()
        self.events: list[dict] = []
        monkeypatch.setattr(p1_auto, "_core", lambda: self.core)
        monkeypatch.setattr(p1_auto, "_history", lambda: self.history)
        p1_auto._reset_schedule_state()

        async def _notify(agent_id, draft, **extra):
            self.events.append({"agent_id": agent_id, "draft": draft, **extra})

        monkeypatch.setattr(p1_auto, "_notify_changed", _notify)
        agents_reg.ensure_seeded()
        _ensure_agent(A)

    def session(self, sid: str, *, agent_id: str = A, updated: float = T0, archived: bool = False,
                memory_mode: str = "native", **extra) -> dict:
        _SESSIONS[sid] = {"agent_id": agent_id, "type": "main", "memory_mode": memory_mode, **extra}
        row = {"session_id": sid, "agent_id": agent_id, "title": sid, "project_slug": "default", "updated": updated,
               "turns": 3, "archived": archived, "memory_mode": memory_mode}
        self.history.rows = [r for r in self.history.rows if r["session_id"] != sid] + [row]
        return row

    def sample(self, sid: str, text: str, *, at: float, agent_id: str = A) -> str:
        before = {e["id"] for e in pool.read_pool(agent_id)}
        assert pool.append_to_pool(sid, agent_id, text, target="agent")
        new = [e for e in pool.read_pool(agent_id) if e["id"] not in before]
        assert len(new) == 1
        entry = new[0]
        _rewrite_sample(entry, timestamp=at)
        return entry["id"]


def _rewrite_sample(entry: dict, **patch) -> None:
    """池样本是「一文件一样本」；直接改写该文件（测试里用来把时间钉到固定时钟）。"""
    for path in pool._pool_dir(entry["agent_id"]).glob("*.jsonl"):
        data = json.loads(path.read_text(encoding="utf-8").strip())
        if data.get("id") == entry["id"]:
            path.write_text(json.dumps({**data, **patch}, ensure_ascii=False) + "\n", encoding="utf-8")
            return
    raise AssertionError("sample file not found")


def _turn(sid: str, user: str, assistant: str, *, at: float, n: int = 1, user_id: str | None = None) -> dict:
    return {"turn_id": f"{sid}-u{n}", "user_message_id": user_id if user_id is not None else f"{sid}-u{n}",
            "user_text": user, "assistant_text": assistant, "at": at}


def _write_knowledge(**patch) -> None:
    base = {"capture": True, "auto_summarize": True, "pool_flush_threshold": 30, **patch}
    paths.settings_path().parent.mkdir(parents=True, exist_ok=True)
    paths.settings_path().write_text(json.dumps({"knowledge": base}), encoding="utf-8")


def _set_policy(agent_id: str, capture: str, write_target: str = "review") -> None:
    agents_reg.update_agent(agent_id, {"memory_policy": {"capture": capture, "write_target": write_target}})


@pytest.fixture
def env(monkeypatch) -> Env:
    _write_knowledge()
    return Env(monkeypatch)


# ------------------------------------------------------- effective policy ----

def test_effective_policy_matrix(env: Env) -> None:
    base = {"read_private": True, "read_global": True, "capture": "auto", "write_target": "review",
            "team_private": False, "hindsight_write": False}
    out = p1_auto.effective_policy(A)
    assert out["capture_mode"] == "review" and out["blocker"] == "" and out["agent_found"] is True
    assert out["policy"] == base and out["global_capture"] is True and out["auto_distill_pool"] is True
    assert out["pool_threshold"] == 30 and out["hindsight_write"] is False
    assert out["reason_key"] == "memory.capture.mode.review" and out["blocker_key"] == ""

    _set_policy(A, "off")
    out = p1_auto.effective_policy(A)
    assert (out["capture_mode"], out["blocker"]) == ("off", "policy_capture_off")
    assert out["blocker_key"] == "memory.capture.blocker.policy_capture_off" and "已关闭采集" in out["reason"]

    _set_policy(A, "auto-save", "agent")
    assert p1_auto.effective_policy(A)["capture_mode"] == "auto-save"

    _set_policy(A, "auto-save", "review")
    out = p1_auto.effective_policy(A)
    assert (out["capture_mode"], out["blocker"]) == ("review", "write_target_review")

    # 全局总闸在策略之后压低：连「策略已关」都被归因到总闸（契约：再被全局开关压低）
    _write_knowledge(capture=False)
    out = p1_auto.effective_policy(A)
    assert (out["capture_mode"], out["blocker"]) == ("off", "global_capture_off")
    _set_policy(A, "auto-save", "agent")
    assert (p1_auto.effective_policy(A)["capture_mode"], p1_auto.effective_policy(A)["blocker"]) == (
        "off", "global_capture_off")

    _write_knowledge()
    _ensure_agent(OTHER)
    agents_reg.archive_agent(A, new_default_id=OTHER)
    out = p1_auto.effective_policy(A)
    assert (out["capture_mode"], out["blocker"]) == ("off", "agent_archived")

    out = p1_auto.effective_policy("ghost")
    assert out["capture_mode"] == "off" and out["blocker"] == "" and out["agent_found"] is False


def test_effective_policy_shape_snapshot(env: Env) -> None:
    """对外形状快照：面板 / core 的 fact_status 依赖这些键。"""
    assert sorted(p1_auto.effective_policy(A)) == [
        "agent_found", "auto_distill_pool", "blocker", "blocker_key", "capture_mode", "global_capture",
        "hindsight_write", "policy", "pool_threshold", "reason", "reason_key",
    ]
    assert sorted(p1_auto.idle_state(A)) == [
        "auto_off", "blocked", "capture_mode", "due", "due_at", "enabled", "last_activity_at", "minutes",
    ]
    assert set(p1_auto.idle_state(A)) - {"unavailable"} == set(p1_auto.idle_state(A))


def test_effective_policy_unreadable_settings_means_off(env: Env, monkeypatch) -> None:
    def _boom(*_a, **_k):
        raise RuntimeError("settings broken")

    monkeypatch.setattr("ginno_runtime.knowledge.config.load_knowledge_config", _boom)
    out = p1_auto.effective_policy(A)
    assert out["capture_mode"] == "off" and out["global_capture"] is False and out["auto_distill_pool"] is False


# ------------------------------------------------------------------ idle ----

def _idle_ready(env: Env, *, minutes: int = 30) -> float:
    env.core.config.update({"idle_distill": True, "idle_minutes": minutes})
    env.session("s-idle", updated=T0)
    for n in range(3):
        env.sample("s-idle", f"answer number {n} from the assistant", at=T0 + 10 + n)
    return T0 + minutes * MIN


def test_idle_state_blocked_priority(env: Env) -> None:
    now = T0 + 10 * 365 * 86400
    # 1 disabled：默认关
    assert p1_auto.idle_state(A, now=now)["blocked"] == "disabled"
    env.core.config["idle_distill"] = True
    # 2 无活动 not_due
    st = p1_auto.idle_state(A, now=now)
    assert st["blocked"] == "not_due" and st["last_activity_at"] is None and st["due_at"] is None
    # 3 running：有进行中回合时不 due，即使早已过点
    env.session("s-run", updated=T0)
    _RUNNING_TURNS["s-run"] = "turn-1"
    st = p1_auto.idle_state(A, now=now)
    assert st["blocked"] == "running" and st["due"] is False
    _RUNNING_TURNS.clear()
    # 4 未到点 not_due
    st = p1_auto.idle_state(A, now=T0 + 29 * MIN)
    assert st["blocked"] == "not_due" and st["due_at"] == T0 + 30 * MIN
    # 5 到点但池太小
    st = p1_auto.idle_state(A, now=T0 + 30 * MIN)
    assert st["blocked"] == "pool_too_small"
    env.sample("s-run", "a captured assistant answer text", at=T0)
    st = p1_auto.idle_state(A, now=T0 + 30 * MIN)
    assert st["blocked"] == "pool_too_small" and st["due"] is False
    # 6 distill_in_progress
    for n in range(2):
        env.sample("s-run", f"another assistant answer {n} long enough", at=T0)
    env.core.running = True
    assert p1_auto.idle_state(A, now=T0 + 30 * MIN)["blocked"] == "distill_in_progress"
    # 7 due
    env.core.running = False
    st = p1_auto.idle_state(A, now=T0 + 30 * MIN)
    assert st["blocked"] == "" and st["due"] is True and st["enabled"] is True and st["minutes"] == 30
    # 已归档会话的活动也算（同一口径）
    env.session("s-old", updated=T0 + 5 * MIN, archived=True)
    assert p1_auto.idle_state(A, now=T0 + 30 * MIN)["due"] is False
    assert p1_auto.idle_state(A, now=T0 + 35 * MIN)["due"] is True


def test_idle_respects_capture_and_resource_switches(env: Env) -> None:
    now = _idle_ready(env)
    assert p1_auto.idle_state(A, now=now)["due"] is True
    _set_policy(A, "off")
    st = p1_auto.idle_state(A, now=now)
    assert st["due"] is False and st["blocked"] == "disabled" and st["auto_off"] is True
    assert asyncio.run(p1_auto.maybe_idle_distill(A, now=now)) is None and env.core.calls == []
    _set_policy(A, "auto")
    _write_knowledge(auto_summarize=False)
    st = p1_auto.idle_state(A, now=now)
    assert st["due"] is False and st["auto_off"] is True and env.core.calls == []


def test_idle_distill_pairs_real_turns_then_settles_pool(env: Env, monkeypatch) -> None:
    now = _idle_ready(env)
    env.session("s-pair", updated=T0)
    env.history.turns["s-pair"] = [
        _turn("s-pair", "请以后都用中文回复", "好的，之后我都用中文回答你的问题", at=T0 + 60, n=1),
        _turn("s-pair", "测试脚本放哪", "统一放在 tests/unit 目录下面", at=T0 + 120, n=2),
    ]
    paired_1 = env.sample("s-pair", "好的，之后我都用中文回答你的问题", at=T0 + 90)
    paired_2 = env.sample("s-pair", "统一放在 tests/unit 目录下面", at=T0 + 150)
    orphan = env.sample("s-idle", "an older answer without a resolvable user turn", at=T0 + 11)
    assert len(pool.read_pool(A)) == 6

    async def _go():
        return await p1_auto.maybe_idle_distill(A, now=now)

    result = asyncio.run(_go())
    assert result["ok"] is True and result["reused"] is False and result["samples"] == 6
    assert len(env.core.calls) == 1
    call = env.core.calls[0]
    assert call["trigger"] == "idle" and call["key"] == f"idle:{A}:{int(T0 + 30 * MIN)}"
    assert call["kinds"] == list(DEFAULT_P1_CONFIG["auto_kinds"])
    by_id = {t["pool_ids"][0]: t for t in call["turns"]}
    assert len(call["turns"]) == 6 and {paired_1, paired_2, orphan} <= set(by_id)
    assert by_id[paired_1] == {
        "turn_id": "s-pair-u1", "user_message_id": "s-pair-u1", "user_text": "请以后都用中文回复",
        "assistant_text": "好的，之后我都用中文回答你的问题", "at": T0 + 60, "session_id": "s-pair",
        "pool_ids": [paired_1],
    }
    assert by_id[paired_2]["user_text"] == "测试脚本放哪" and by_id[paired_2]["turn_id"] == "s-pair-u2"
    assert by_id[orphan]["turn_id"] == f"pool:{orphan}" and by_id[orphan]["user_text"] == ""
    assert by_id[orphan]["user_message_id"] is None and by_id[orphan]["session_id"] == "s-idle"
    # 真实完成的运行结算：带去的样本全部出池，事件 action=propose / draft=True
    assert pool.read_pool(A) == []
    assert env.events == [{"agent_id": A, "draft": True, "action": "propose", "proposal_id": "p1", "session_id": None}]
    # 重复触发：池已空 → pool_too_small，零模型调用
    assert asyncio.run(p1_auto.maybe_idle_distill(A, now=now + MIN)) is None
    assert len(env.core.calls) == 1
    # 永不直写：即使策略是 auto-save × agent
    _set_policy(A, "auto-save", "agent")
    assert agent_store_entries(A) == []


def agent_store_entries(agent_id: str):
    from ginno_runtime.memory.store import agent_store

    return [e.id for e in agent_store(agent_id).entries()]


def test_idle_pairing_matches_text_and_time_not_position(env: Env) -> None:
    t = _turn("s", "问题", "  Answer   With\nMixed Case  and spacing here ", at=T0, n=3)
    sample = {"id": "x1", "session_id": "s", "timestamp": T0 + 20,
              "content": "answer with mixed case and spacing here"}
    assert p1_auto._match_turn(sample, [t], set()) is t
    assert p1_auto._match_turn(sample, [t], {"s-u3"}) is None            # 一个回合只配一条样本
    assert p1_auto._match_turn({**sample, "timestamp": T0 + 7 * 3600}, [t], set()) is None  # 超出时间窗
    assert p1_auto._match_turn({**sample, "content": "完全无关的另一段回答内容"}, [t], set()) is None
    assert p1_auto._match_turn({**sample, "content": "short"}, [t], set()) is None  # 过短不判互含
    assert p1_auto._match_turn(sample, [{**t, "user_message_id": None}], set()) is None  # 回源不到的回合不配对
    long_a = "x" * 60 + " 甲"
    hit = p1_auto._match_turn({**sample, "content": long_a}, [{**t, "assistant_text": "x" * 60 + " 乙"}], set())
    assert hit is not None and hit["turn_id"] == "s-u3"       # 互含失败 → 前 40 字一致也算同一回合
    # 多个候选：取样本时间之前最近的一个
    earlier = _turn("s", "q0", "answer with mixed case and spacing here", at=T0 - 100, n=1)
    assert p1_auto._match_turn(sample, [earlier, t], set()) is t
    assert p1_auto._match_turn({**sample, "timestamp": T0 - 50}, [earlier, t], set()) is earlier


def test_idle_retryable_skip_keeps_pool_and_silent(env: Env) -> None:
    now = _idle_ready(env)
    before = {e["id"] for e in pool.read_pool(A)}
    env.core.force = {"ok": True, "run_id": "rX", "proposals": [], "samples": 6, "skipped": "model_unavailable"}
    result = asyncio.run(p1_auto.maybe_idle_distill(A, now=now))
    assert result["skipped"] == "model_unavailable"
    assert {e["id"] for e in pool.read_pool(A)} == before and env.events == []
    # core 会把 skipped 的运行记进 runs：同一幂等键只会 reused，所以重试换 #retry1
    env.core.force = None
    result = asyncio.run(p1_auto.maybe_idle_distill(A, now=now))
    assert result["ok"] is True and result["reused"] is False and pool.read_pool(A) == []
    base = f"idle:{A}:{int(T0 + 30 * MIN)}"
    assert [c["key"] for c in env.core.calls] == [base, f"{base}#retry1"]
    # 有提案才发事件（失败的 rX 运行与复用都不发）
    assert env.events == [{"agent_id": A, "draft": True, "action": "propose", "proposal_id": "p2", "session_id": None}]


def test_idle_retryable_skip_has_upper_bound(env: Env) -> None:
    """模型一直不可用：每次换 #retry<n>，到 MAX_RETRIES 后停手（不再每分钟打模型）。"""
    now = _idle_ready(env)
    env.core.force = {"ok": True, "run_id": "rX", "proposals": [], "samples": 3, "skipped": "model_unavailable"}
    for _ in range(p1_auto.MAX_RETRIES + 5):
        asyncio.run(p1_auto.maybe_idle_distill(A, now=now))
    assert len(env.core.calls) == p1_auto.MAX_RETRIES          # 首次 + 19 次重试 = 20 次尝试后停手
    assert env.core.calls[-1]["key"].endswith(f"#retry{p1_auto.MAX_RETRIES - 1}")
    assert len(pool.read_pool(A)) == 3


def test_idle_restart_reuses_run_and_settles(env: Env) -> None:
    """重启后同一空闲窗口：propose_facts 命中已有运行（reused），不再有新的模型运行，
    并把被打断的结算补上（清池）。"""
    now = _idle_ready(env)
    key = f"idle:{A}:{int(T0 + 30 * MIN)}"
    env.core.runs[key] = {"ok": True, "run_id": "r-before-restart", "proposals": [{"id": "p-old"}], "samples": 6,
                          "skipped": ""}
    p1_auto._reset_schedule_state()  # 模拟进程重启：进程内状态归零
    result = asyncio.run(p1_auto.maybe_idle_distill(A, now=now + 5))
    assert result["reused"] is True and result["run_id"] == "r-before-restart"
    assert len(env.core.runs) == 1 and len(env.core.calls) == 1 and pool.read_pool(A) == []
    assert env.events == [{"agent_id": A, "draft": True, "action": "propose", "proposal_id": "p-old", "session_id": None}]


def test_idle_concurrent_triggers_run_once(env: Env) -> None:
    now = _idle_ready(env)
    gate = asyncio.Event()
    real = p1_auto._propose
    seen: list[int] = []

    async def _slow(agent_id, *, trigger, turns, key, kinds):
        seen.append(1)
        await gate.wait()
        return await real(agent_id, trigger=trigger, turns=turns, key=key, kinds=kinds)

    p1_auto._propose = _slow  # type: ignore[assignment]
    try:

        async def _go():
            first = asyncio.create_task(p1_auto.maybe_idle_distill(A, now=now))
            await asyncio.sleep(0.01)
            second = await p1_auto.maybe_idle_distill(A, now=now)
            gate.set()
            return await first, second

        first, second = asyncio.run(_go())
    finally:
        p1_auto._propose = real  # type: ignore[assignment]
    assert first is not None and second is None and len(seen) == 1 and len(env.core.calls) == 1


def test_idle_unavailable_deps_degrade_to_zero_writes(env: Env, monkeypatch) -> None:
    now = _idle_ready(env)

    def _missing_core():
        raise ImportError("p1_core not merged")

    def _missing_history():
        raise ImportError("p1_history not merged")

    monkeypatch.setattr(p1_auto, "_core", _missing_core)
    st = p1_auto.idle_state(A, now=now)
    assert st["blocked"] == "disabled" and st["unavailable"] == "p1_core" and st["enabled"] is False
    assert asyncio.run(p1_auto.maybe_idle_distill(A, now=now)) is None
    monkeypatch.setattr(p1_auto, "_core", lambda: env.core)
    monkeypatch.setattr(p1_auto, "_history", _missing_history)
    st = p1_auto.idle_state(A, now=now)
    assert st["blocked"] == "disabled" and st["unavailable"] == "p1_history"
    assert asyncio.run(p1_auto.maybe_idle_distill(A, now=now)) is None
    assert env.core.calls == [] and len(pool.read_pool(A)) == 3


def test_idle_auto_save_policy_still_only_proposes(env: Env) -> None:
    now = _idle_ready(env)
    _set_policy(A, "auto-save", "agent")
    result = asyncio.run(p1_auto.maybe_idle_distill(A, now=now))
    assert result["ok"] is True and len(env.core.calls) == 1
    assert env.core.state_calls == [] and agent_store_entries(A) == []


# --------------------------------------------------------------- archive ----

def _archived(env: Env, sid: str, *, turns: int = 3, memory_mode: str = "native", agent_id: str = A,
              updated: float = T0) -> None:
    env.session(sid, updated=updated, archived=True, memory_mode=memory_mode, agent_id=agent_id)
    env.history.turns[sid] = [_turn(sid, f"q{n}", f"a{n} " + "x" * 20, at=T0 + n, n=n) for n in range(turns)]


def test_archive_distills_once_and_marks_done(env: Env) -> None:
    _archived(env, "s-a")
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert out == [{"session_id": "s-a", "ok": True, "run_id": "r1", "samples": 3, "skipped": "", "reused": False,
                    "proposals": 1, "proposal_id": "p1"}]
    call = env.core.calls[0]
    assert call["trigger"] == "archive" and call["key"] == "archive:s-a"
    assert [t["turn_id"] for t in call["turns"]] == ["s-a-u0", "s-a-u1", "s-a-u2"]
    assert env.history.turn_calls[-1] == ("s-a", p1_auto.MAX_HISTORY_TURNS_PER_SESSION)
    assert json.loads(p1_auto._done_path(A).read_text(encoding="utf-8")) == {"s-a": "r1"}
    assert env.events == [{"agent_id": A, "draft": True, "action": "propose", "proposal_id": "p1", "session_id": "s-a"}]
    # 重复触发：标记已存在 → 不读 checkpoint、不调模型、不发事件
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == []
    assert len(env.core.calls) == 1 and len(env.history.turn_calls) == 1 and len(env.events) == 1
    # 被取消归档的会话不在扫描范围
    env.session("s-b", updated=T0, archived=False)
    env.history.turns["s-b"] = [_turn("s-b", "q", "a" + "y" * 20, at=T0)] * 3
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == []
    assert len(env.core.calls) == 1


def test_archive_skips_hindsight_off_other_agent_and_short(env: Env) -> None:
    _archived(env, "s-h", memory_mode="hindsight")     # Hindsight 项目模式：不自动双写
    _archived(env, "s-o", memory_mode="off")           # 会话关闭记忆
    _archived(env, "s-x", agent_id=OTHER)            # 绑定到别的 agent：身份不一致
    _archived(env, "s-short", turns=2)                 # 回合数不足
    _archived(env, "s-ok")
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert [(r["session_id"], r.get("skipped")) for r in out] == [("s-short", "too_few_turns"), ("s-ok", "")]
    assert [c["key"] for c in env.core.calls] == ["archive:s-ok"]
    assert env.history.turn_calls == [("s-short", 200), ("s-ok", 200)]
    assert json.loads(p1_auto._done_path(A).read_text(encoding="utf-8")) == {"s-short": None, "s-ok": "r1"}
    # 短会话已打「检查过」标记：下一轮不再重读 checkpoint
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == []
    assert len(env.history.turn_calls) == 2


def test_archive_skips_team_session_even_if_listed(env: Env, monkeypatch) -> None:
    _archived(env, "s-team")
    real = resolve_scope

    def _team(sid, *a, **kw):
        return replace(real(sid, *a, **kw), team_id="team-1")

    monkeypatch.setattr(p1_auto, "resolve_scope", _team)
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == []
    assert env.core.calls == [] and env.history.turn_calls == []
    assert not p1_auto._done_path(A).exists()


def test_archive_respects_capture_and_resource_switches(env: Env) -> None:
    _archived(env, "s-a")
    _set_policy(A, "off")
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == [] and env.history.own_calls == 0
    _set_policy(A, "auto")
    _write_knowledge(auto_summarize=False)
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == [] and env.history.own_calls == 0
    _write_knowledge()
    _ensure_agent(OTHER)
    agents_reg.archive_agent(A, new_default_id=OTHER)
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == [] and env.history.own_calls == 0
    assert env.core.calls == []


def test_archive_caps_model_runs_per_pass(env: Env) -> None:
    for n in range(5):
        _archived(env, f"s-{n}", updated=T0 + n)
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert [r["session_id"] for r in out] == ["s-4", "s-3", "s-2"]      # 最近归档的先做，每轮最多 3 个
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert [r["session_id"] for r in out] == ["s-1", "s-0"]
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert out == [] and len(env.core.calls) == 5


def test_archive_retryable_skip_not_marked_and_retried(env: Env) -> None:
    _archived(env, "s-a")
    env.core.force = {"ok": True, "run_id": "rX", "proposals": [], "samples": 3, "skipped": "distill_in_progress"}
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert out[0]["skipped"] == "distill_in_progress" and not p1_auto._done_path(A).exists()
    env.core.force = None
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert out[0]["ok"] is True and json.loads(p1_auto._done_path(A).read_text(encoding="utf-8")) == {"s-a": out[0]["run_id"]}
    assert [c["key"] for c in env.core.calls] == ["archive:s-a", "archive:s-a#retry1"]


def test_archive_restart_reuses_run_and_marks(env: Env) -> None:
    _archived(env, "s-a")
    env.core.runs["archive:s-a"] = {"ok": True, "run_id": "r-old", "proposals": [{"id": "p-old"}], "samples": 3,
                                    "skipped": ""}
    out = asyncio.run(p1_auto.maybe_archive_distill_async(A))
    assert out[0]["reused"] is True and out[0]["run_id"] == "r-old" and out[0]["proposals"] == 1
    assert json.loads(p1_auto._done_path(A).read_text(encoding="utf-8")) == {"s-a": "r-old"}
    assert len(env.core.runs) == 1
    assert env.events == [{"agent_id": A, "draft": True, "action": "propose", "proposal_id": "p-old", "session_id": "s-a"}]


def test_archive_sync_signature(env: Env) -> None:
    _archived(env, "s-a")
    out = p1_auto.maybe_archive_distill(A)                      # 无事件循环：直接 asyncio.run
    assert out[0]["session_id"] == "s-a" and out[0]["run_id"] == "r1" and env.events == []
    _archived(env, "s-b")
    assert [r["session_id"] for r in p1_auto.maybe_archive_distill(A)] == ["s-b"]


async def test_archive_sync_on_loop_thread_uses_worker_and_replays_event(env: Env) -> None:
    """事件循环线程里误调同步签名：另起线程跑（不嵌套 loop），事件排回主 loop 补发。"""
    _archived(env, "s-a")
    out = p1_auto.maybe_archive_distill(A)
    assert [r["session_id"] for r in out] == ["s-a"]
    assert json.loads(p1_auto._done_path(A).read_text(encoding="utf-8")) == {"s-a": "r1"}
    for _ in range(20):
        await asyncio.sleep(0.01)
        if env.events:
            break
    assert env.events == [{"agent_id": A, "draft": True, "action": "propose", "proposal_id": "p1", "session_id": "s-a"}]


def test_archive_unavailable_history_is_noop(env: Env, monkeypatch) -> None:
    _archived(env, "s-a")

    def _missing():
        raise ImportError("p1_history not merged")

    monkeypatch.setattr(p1_auto, "_history", _missing)
    assert asyncio.run(p1_auto.maybe_archive_distill_async(A)) == [] and p1_auto.maybe_archive_distill(A) == []
    assert env.core.calls == [] and not p1_auto._done_path(A).exists()


# ----------------------------------------------------- entry keepership ----

def _fact(fid: str, *, state: str = "effective", updated: float = T0) -> dict:
    return {"id": fid, "state": state, "updated": updated, "reason": ""}


def test_sweep_stale_entries(env: Env) -> None:
    now = T0 + 40 * 86400
    assert p1_auto.sweep_stale_entries(A, now=now) == {"ok": True, "agent_id": A, "archived": []}  # 默认 0 = 关
    env.core.config["archive_after_days"] = 30
    from ginno_runtime.memory.store import agent_store

    agent_store(A).create("a pinned fact that must stay effective", actor="user")
    agent_store(A).create("an ordinary fact that grows old", actor="user")
    pinned_id, plain_id = [e.id for e in sorted(agent_store(A).entries(), key=lambda e: e.created)]
    agent_store(A).update(pinned_id, pinned=True)
    env.core.facts[A] = [_fact("f-old", updated=now - 31 * 86400), _fact("f-new", updated=now - 29 * 86400),
                         _fact("f-done", state="archived", updated=now - 90 * 86400), _fact(pinned_id, updated=1.0),
                         _fact(plain_id, updated=1.0)]
    out = p1_auto.sweep_stale_entries(A, now=now)
    assert out["ok"] is True
    assert sorted(out["archived"]) == sorted(["f-old", plain_id])
    assert [(c[1], c[2], c[3]["request_id"]) for c in env.core.state_calls] == [
        ("f-old", "archived", "auto-archive:f-old"), (plain_id, "archived", f"auto-archive:{plain_id}"),
    ]
    # 幂等：已归档的不再碰
    p1_auto.sweep_stale_entries(A, now=now + 1)
    assert len(env.core.state_calls) == 2


def test_sweep_unavailable_core_reports_not_ok(env: Env, monkeypatch) -> None:
    env.core.config["archive_after_days"] = 30

    def _missing():
        raise ImportError("p1_core not merged")

    monkeypatch.setattr(p1_auto, "_core", _missing)
    out = p1_auto.sweep_stale_entries(A, now=T0)
    assert out["ok"] is False and out["error"] == "p1_core_unavailable" and out["archived"] == []


def test_startup_sweep_runs_daily_and_emits_archive_event(env: Env) -> None:
    env.core.config["archive_after_days"] = 30
    env.core.facts[A] = [_fact("f-old", updated=T0 - 40 * 86400)]
    now = T0 + 10 * 365 * 86400
    out = p1_auto.startup_sweep(now=now)
    assert out == {"ok": True, "archived": ["f-old"], "errors": []}
    on_archived: list = []
    assert p1_auto._sweep_entries_once(now=now + 3600, on_archived=lambda *a: on_archived.append(a)) == {"skipped": "throttled"}
    out = p1_auto._sweep_entries_once(now=now + 86401, on_archived=lambda *a: on_archived.append(a))
    assert out["archived"] == [] and on_archived == []          # f-old 已归档：幂等，不重复
    env.core.facts[A] = [_fact("f-old", state="archived", updated=T0 - 40 * 86400),
                         _fact("f-old2", updated=T0 - 40 * 86400)]
    p1_auto._sweep_entries_once(now=now + 2 * 86401, on_archived=lambda *a: on_archived.append(a))
    assert on_archived == [(A, ["f-old2"])]                     # 只回调这次新归档的


# ---------------------------------------------------------------- wiring ----

async def test_scheduler_tick_is_throttled(env: Env, monkeypatch) -> None:
    runs: list[float] = []

    async def _fake_pass(*, now=None):
        runs.append(now)
        return {"ok": True}

    monkeypatch.setattr(p1_auto, "auto_pass", _fake_pass)
    assert await p1_auto.scheduler_tick(now=1000.0) == {"ok": True}
    assert await p1_auto.scheduler_tick(now=1030.0) == {"skipped": "throttled"}
    assert await p1_auto.scheduler_tick(now=1059.9) == {"skipped": "throttled"}
    assert await p1_auto.scheduler_tick(now=1060.0) == {"ok": True}
    assert runs == [1000.0, 1060.0]
    p1_auto._reset_schedule_state()  # 重启后节流归零：首个 tick 即巡检
    assert await p1_auto.scheduler_tick(now=1061.0) == {"ok": True} and len(runs) == 3


async def test_auto_pass_runs_archive_idle_entries_per_agent(env: Env, monkeypatch) -> None:
    now = _idle_ready(env)
    _archived(env, "s-arc", updated=T0 - 100)
    env.core.config["archive_after_days"] = 30
    _ensure_agent(OTHER)
    env.session("o-1", agent_id=OTHER, updated=T0 - 10 * 86400, archived=True)
    env.history.turns["o-1"] = [_turn("o-1", "q", "a" + "z" * 20, at=T0)] * 3
    out = await p1_auto.auto_pass(now=now)
    assert out["ok"] is True and out["errors"] == []
    assert sorted(r["session_id"] for r in out["archive"]) == ["o-1", "s-arc"]
    assert [r["agent_id"] for r in out["idle"]] == [A] and out["idle"][0]["proposals"] == 1
    assert sorted(c["trigger"] for c in env.core.calls) == ["archive", "archive", "idle"]
    assert out["entries"]["ok"] is True
    assert sorted(e["action"] for e in env.events) == ["propose", "propose", "propose"]
    # 第二轮：归档已打标记、池已结算 → 零模型调用
    out = await p1_auto.auto_pass(now=now + 120)
    assert out["archive"] == [] and out["idle"] == [] and out["entries"] == {"skipped": "throttled"}
    assert len(env.core.calls) == 3


async def test_auto_pass_isolates_agent_failure(env: Env, monkeypatch) -> None:
    now = _idle_ready(env)
    _ensure_agent(OTHER)
    inner = p1_auto._archive_distill_inner

    async def _boom(agent_id, *, emit=True):
        if agent_id == OTHER:
            raise RuntimeError("boom")
        return await inner(agent_id, emit=emit)

    monkeypatch.setattr(p1_auto, "_archive_distill_inner", _boom)
    out = await p1_auto.auto_pass(now=now)
    assert out["ok"] is False and len(out["errors"]) == 1 and out["errors"][0].startswith(f"{OTHER}:")
    assert any(r["agent_id"] == A for r in out["idle"])          # 别的 agent 照常跑完


def test_wiring_single_call_points() -> None:
    """契约 §8：scheduler / maintenance 各只加一个调用点。"""
    root = Path(inspect.getfile(p1_auto)).resolve().parents[1]
    sched = (root / "scheduler.py").read_text(encoding="utf-8")
    maint = (root / "maintenance.py").read_text(encoding="utf-8")
    assert sched.count("from .memory.p1_auto import") == 1 and "await scheduler_tick()" in sched
    assert maint.count("from .memory.p1_auto import") == 1 and "startup_sweep()" in maint
    assert "p1_auto" not in (root / "api" / "stream" / "stages" / "finalize.py").read_text(encoding="utf-8")


def test_helpers_do_not_touch_team_or_global_pools(env: Env) -> None:
    """团队 / 全局池零写入：自动路径只读本人私有池。"""
    _idle_ready(env)
    pool.append_to_pool("s-global", None, "a legacy global pool sample text")
    assert len(pool.read_pool(None)) == 1
    asyncio.run(p1_auto.maybe_idle_distill(A, now=T0 + 30 * MIN))
    assert len(pool.read_pool(None)) == 1 and pool.read_pool(A) == []
    assert load_knowledge_config().capture is True


# ----------------------------------------------------------------- events ----

async def test_memory_changed_event_falls_back_until_api_passthrough_lands(monkeypatch) -> None:
    """契约 §5：统一经 api.memory._notify_memory_changed(draft, **extra)。api 组的关键字透传未合并时
    退化为同 payload 的 _push_global_event；合并后走透传。两种情况 payload 形状一致。"""
    from ginno_runtime.api import memory as api_memory
    from ginno_runtime import server_shared

    pushed: list[tuple] = []
    orig = api_memory._notify_memory_changed

    async def _capture_push(event, data):
        pushed.append((event, data))

    async def _capture_notify(draft, **extra):
        pushed.append(("notify", {"draft": draft, **extra}))

    monkeypatch.setattr(server_shared, "_push_global_event", _capture_push)
    monkeypatch.setattr(api_memory, "_notify_memory_changed", _capture_notify)
    await p1_auto._notify_changed(A, True, action="propose", proposal_id="p1")
    assert len(pushed) == 1 and pushed[0][0] == "notify"
    assert pushed[0][1] == {"draft": True, "agent_id": A, "action": "propose", "entry_id": None, "proposal_id": "p1",
                            "session_id": None, "turn_id": None, "request_id": None}

    async def _old_signature(draft: bool) -> None:  # 当前 main：没有 **extra
        pushed.append(("old", draft))

    monkeypatch.setattr(api_memory, "_notify_memory_changed", _old_signature)
    await p1_auto._notify_changed(A, False, action="archive", entry_id="e1")
    assert pushed[1:] == [("memory.changed", {"draft": False, "agent_id": A, "action": "archive", "entry_id": "e1",
                                              "proposal_id": None, "session_id": None, "turn_id": None, "request_id": None})]
    assert inspect.signature(orig).parameters.keys() == {"draft"}  # 守卫：透传落地后本用例的两段断言需对调
