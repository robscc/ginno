"""无人值守回合的活性登记（2026-12-12 日志体检第 1 项）。

现象：后台任务唤醒 / 目标续跑 / 定时任务启动的回合还在跑，满 20 分钟就被读路径
当作泄漏清除（``running_turn_stale_healed``）。侧栏回到空闲，用户的补充被当成
新回合、被「已有回合正在运行」拒绝；目标续跑的「上一轮还在跑吗」判断同时失真。
一周日志里 13 次。

根因：这些入口只写 ``_RUNNING_TURNS``，不登记任务；``running_turn_alive`` 只认
``_TURN_TASKS``（WS 入口）/ 等待应答 / ``_WAKE_TURN_TASKS``（调度器唤醒回合）。

修复：引擎登记点（``stages/run.py`` 的 ``_setup_identity``，所有真实回合的必经
之路）把执行该回合的任务写进 ``_EXEC_TURN_TASKS[(session_id, ui_turn_id)]``，
收尾随注册一起清除；读路径把它当第四个活性信号。

覆盖：
- 三个入口经引擎启动的回合：心跳超过 ``RUNNING_TURN_STALE_S`` 后读路径仍判活，
  不产生 ``running_turn_stale_healed``，登记不被摘除；
- 回合结束后登记清除，不再保活；
- 第四信号边界：已完成的任务不保活（并顺手清掉），旧任务不保护后继回合的
  泄漏登记。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import pytest

from ginno_runtime import scheduler, server, server_shared as shared
from ginno_runtime.api.sessions import goal as goal_mod
from ginno_runtime.tasks import inject
from ginno_runtime.testing.fake_model import ScriptedChatModel, script

pytestmark = pytest.mark.unit

_SESSION_POLL_S = 10.0


class _GatedModel(ScriptedChatModel):
    """回合在第一次模型调用处停住，直到测试放行——确定性的「长回合」。"""

    gate: Any = None
    entered: Any = None

    async def _hold(self) -> None:
        if self.gate is not None:
            self.entered.set()
            await self.gate.wait()

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        await self._hold()
        return await super()._agenerate(messages, stop, run_manager, **kwargs)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        await self._hold()
        async for chunk in super()._astream(messages, stop, run_manager, **kwargs):
            yield chunk


def _gated() -> _GatedModel:
    return _GatedModel(
        scripts=[script(text="长任务收尾")],
        gate=asyncio.Event(),
        entered=asyncio.Event(),
    )


async def _wait_until(pred, *, watch: asyncio.Task | None = None):
    deadline = time.monotonic() + _SESSION_POLL_S
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        if watch is not None and watch.done():
            # 入口提前结束：抛出它自己的异常/返回值，别闷等到超时。
            watch.result()
            raise AssertionError("回合入口在进入引擎前就结束了")
        await asyncio.sleep(0.01)
    raise AssertionError("回合未在预期时间内进入引擎")


async def _probe(task: asyncio.Task, sid: str, model: _GatedModel):
    """等回合真的跑到模型调用，再把心跳回拨到 stale 窗口之外，走读路径。

    返回 ``(turn_id, alive, listed)``：/api/running 同款读路径（via=report）
    的判定与快照。调用方负责放行并等回合收尾。
    """
    tid = await _wait_until(lambda: shared._RUNNING_TURNS.get(sid), watch=task)
    await model.entered.wait()
    # 登记的就是执行这个回合的任务本身（入口在自己的任务里内联 await）
    assert shared._EXEC_TURN_TASKS.get((sid, tid)) is task
    shared._RUNNING_TURNS_AT[sid] = time.time() - shared.RUNNING_TURN_STALE_S - 5
    alive = shared.running_turn_alive(sid, via="report")
    listed = shared.live_running_turns(via="report").get(sid)
    return tid, alive, listed


async def _settle(task: asyncio.Task, model: _GatedModel) -> None:
    """放行并等回合收尾——无论断言结果如何都不留悬挂任务。"""
    model.gate.set()
    await task


async def _hold_and_probe(entry, sid: str, model: _GatedModel):
    task = asyncio.create_task(entry())
    try:
        return await _probe(task, sid, model)
    finally:
        await _settle(task, model)


def _assert_settled(sid: str, tid: str) -> None:
    """回合结束后：登记清除，读路径不再把它算作运行中。"""
    assert (sid, tid) not in shared._EXEC_TURN_TASKS
    assert sid not in shared._RUNNING_TURNS
    assert shared.running_turn_alive(sid) is False
    assert shared.live_running_turns().get(sid) is None


def _assert_no_heal(caplog) -> None:
    healed = [r for r in caplog.records if "running_turn_stale_healed" in r.getMessage()]
    assert healed == [], [r.getMessage() for r in healed]


# --------------------------------------------------------------------------- #
# 入口 1：后台任务完成后的唤醒回合（tasks/inject._run_wake_turn）
# --------------------------------------------------------------------------- #


def test_task_wake_turn_stays_alive_past_the_stale_window(client, create_session, caplog):
    """2026-12-08 23:26 真机：SOPFlow 开发区的唤醒回合跑了 20 分钟后被清除，
    随后新回合的事件被归进旧气泡。"""
    model = _gated()
    sid = create_session(model, agent_id="dev")
    payload = {"task": "t_long", "kind": "finished", "title": "长任务"}

    async def entry():
        await inject._run_wake_turn(sid, "[task finished] 长任务", {"ginno_task_event": payload})

    with caplog.at_level(logging.WARNING, logger="ginno.turn"):
        tid, alive, listed = asyncio.run(_hold_and_probe(entry, sid, model))

    assert alive is True
    assert listed == tid
    _assert_no_heal(caplog)
    _assert_settled(sid, tid)


# --------------------------------------------------------------------------- #
# 入口 2：目标续跑回合（api/sessions/goal._run_goal_turn）
# --------------------------------------------------------------------------- #


def test_goal_continuation_turn_stays_alive_past_the_stale_window(client, create_session, caplog):
    """2026-12-10 01:55 真机：目标推进回合 01:35 起、02:02 才完成，20 分钟处
    被清除——``_goal_interrupted`` 随即把会话当成空闲。"""
    model = _gated()
    sid = create_session(model, agent_id="dev")
    session = server._SESSIONS[sid]
    goal = {"objective": "把长任务做完", "turns_used": 0, "time_used_seconds": 0}
    tid = "goal-turn-long"

    async def entry():
        await goal_mod._run_goal_turn(session, goal, tid)

    with caplog.at_level(logging.WARNING, logger="ginno.turn"):
        _, alive, listed = asyncio.run(_hold_and_probe(entry, sid, model))

    assert alive is True
    assert listed == tid
    _assert_no_heal(caplog)
    _assert_settled(sid, tid)


# --------------------------------------------------------------------------- #
# 入口 3：定时任务回合（scheduler._run_prompt_target，自建影子会话）
# --------------------------------------------------------------------------- #


def test_schedule_turn_stays_alive_past_the_stale_window(client, create_session, caplog):
    """近三周定时任务有 3 次运行超过 20 分钟（最长 59 分钟），此前都会在
    20 分钟处掉出「运行中」。"""
    model = _gated()
    create_session(model, agent_id="dev")  # build_model → 闸门模型（影子会话同款）
    now = time.time()
    task = {
        "id": "st-long",
        "name": "长任务",
        "target": {
            "type": "prompt",
            "prompt": "跑一个长任务",
            "agent_id": "dev",
            "project_slug": "default",
        },
    }
    row = {
        "run_id": "sr-long",
        "task_id": "st-long",
        "task_name": "长任务",
        "target_type": "prompt",
        "status": "running",
        "scheduled_at": now,
        "started_at": now,
    }

    async def entry():
        await scheduler._run_prompt_target(task, row)

    async def scenario():
        task = asyncio.create_task(entry())
        try:
            await _wait_until(lambda: row.get("session_id"), watch=task)
            return row["session_id"], await _probe(task, row["session_id"], model)
        finally:
            await _settle(task, model)

    with caplog.at_level(logging.WARNING, logger="ginno.turn"):
        _, (tid, alive, listed) = asyncio.run(scenario())

    sid = row["session_id"]
    assert alive is True
    assert listed == tid
    _assert_no_heal(caplog)
    _assert_settled(sid, tid)


# --------------------------------------------------------------------------- #
# 第四信号边界（纯注册表，无需引擎）
# --------------------------------------------------------------------------- #


def test_finished_exec_task_does_not_keep_a_registration_alive():
    """已完成的任务不是活性证据：判死、顺手清表、照常 heal。"""
    sid, tid = "s-exec-done", "t-exec"

    async def _finished():
        return None

    async def _scenario():
        done_task = asyncio.create_task(_finished())
        await asyncio.sleep(0)
        assert done_task.done()
        shared._EXEC_TURN_TASKS[(sid, tid)] = done_task
        shared._RUNNING_TURNS[sid] = tid
        shared._RUNNING_TURNS_AT[sid] = time.time() - shared.RUNNING_TURN_STALE_S - 1
        try:
            assert shared.running_turn_alive(sid) is False
            assert (sid, tid) not in shared._EXEC_TURN_TASKS  # 已完成：清掉
            assert sid not in shared._RUNNING_TURNS
        finally:
            shared._EXEC_TURN_TASKS.pop((sid, tid), None)
            shared._RUNNING_TURNS.pop(sid, None)
            shared._RUNNING_TURNS_AT.pop(sid, None)

    asyncio.run(_scenario())


def test_old_exec_task_does_not_protect_a_successor_registration():
    """旧回合的任务还活着，也不能让后继回合的泄漏登记一直「运行中」。"""
    sid = "s-exec-old"

    async def _scenario():
        release = asyncio.Event()
        old = asyncio.create_task(release.wait())
        try:
            shared._EXEC_TURN_TASKS[(sid, "t-old")] = old
            shared._RUNNING_TURNS[sid] = "t-leaked"
            shared._RUNNING_TURNS_AT[sid] = time.time() - shared.RUNNING_TURN_STALE_S - 1
            assert shared.running_turn_alive(sid) is False
            assert sid not in shared._RUNNING_TURNS
        finally:
            shared._EXEC_TURN_TASKS.pop((sid, "t-old"), None)
            shared._RUNNING_TURNS.pop(sid, None)
            shared._RUNNING_TURNS_AT.pop(sid, None)
            release.set()
            await old

    asyncio.run(_scenario())


def test_live_exec_task_keeps_only_its_own_turn_busy():
    """活任务只保活登记的回合 id；登记一摘，会话立刻空闲（与 wake 表同语义）。"""
    sid, tid = "s-exec-live", "t-live"

    async def _scenario():
        release = asyncio.Event()
        live = asyncio.create_task(release.wait())
        try:
            shared._EXEC_TURN_TASKS[(sid, tid)] = live
            shared._RUNNING_TURNS[sid] = tid
            shared._RUNNING_TURNS_AT[sid] = time.time() - shared.RUNNING_TURN_STALE_S * 4
            assert shared.running_turn_alive(sid) is True
            assert sid in shared._RUNNING_TURNS  # 不误 heal
            shared._RUNNING_TURNS.pop(sid)
            assert shared.running_turn_alive(sid) is False
        finally:
            shared._EXEC_TURN_TASKS.pop((sid, tid), None)
            shared._RUNNING_TURNS.pop(sid, None)
            shared._RUNNING_TURNS_AT.pop(sid, None)
            release.set()
            await live

    asyncio.run(_scenario())
