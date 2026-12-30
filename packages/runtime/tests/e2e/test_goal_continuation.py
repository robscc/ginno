"""E2E: goal autonomous continuation loop (goal-design.md §4.3.3).

Drives the REAL driver: set a goal via REST, the server-side driver injects a
continuation turn headlessly, the scripted model works the turn and calls
goal_update to terminate. Verifies completion, blocked, pause-stops-loop, and
the agent-switch auto-pause rule.
"""

from __future__ import annotations

import json
import asyncio
import time

import pytest
from conftest import events_of
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.outputs import ChatGeneration, ChatResult

from ginno_runtime import server
from ginno_runtime.testing.fake_model import script, script_tool_call

pytestmark = pytest.mark.e2e


class RaisingModel(BaseChatModel):
    """A model whose every call fails, to exercise the driver's error mapping."""

    message: str = "boom"

    @property
    def _llm_type(self) -> str:
        return "raising"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise RuntimeError(self.message)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        raise RuntimeError(self.message)
        yield  # pragma: no cover


def test_goal_error_status_mapping():
    assert server._goal_error_status("Error code 429: rate limit exceeded") == "usage_limited"
    assert server._goal_error_status("insufficient_quota") == "usage_limited"
    assert server._goal_error_status("Provider overloaded") == "usage_limited"
    assert server._goal_error_status("ValueError: bad tool arg") == "blocked"
    assert server._goal_error_status("") == "blocked"


def _wait_goal(client, sid, predicate, timeout=15.0, interval=0.1):
    """Poll the goal endpoint until predicate(goal) is true (or timeout)."""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = client.get(f"/api/sessions/{sid}/goal").json().get("goal")
        if predicate(last):
            return last
        time.sleep(interval)
    raise AssertionError(f"goal did not reach state; last={last}")


def _wait_until(predicate, timeout=10.0, interval=0.02, what: str = "condition", tick=None):
    """Poll ``predicate`` until true — the wait is tied to the event, not a span.

    ``tick`` (optional) advances the server's event loop once per poll: without
    it a coroutine that became runnable AFTER our last request would never be
    scheduled while we poll, and the wait could only end in a timeout.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if tick is not None:
            tick()
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture(autouse=True)
def fast_grace(monkeypatch):
    # Shrink the inter-turn grace so continuation runs immediately in tests.
    monkeypatch.setattr("ginno_runtime.api.sessions.GOAL_GRACE_S", 0.0)


def test_continuation_completes_goal(create_session, client):
    # Continuation turn 1: model marks the goal complete; turn 2: final text.
    model = [
        script(tool_calls=[script_tool_call("goal_update", {"status": "complete"})]),
        script(text="Goal achieved — report written."),
    ]
    sid = create_session(model)
    client.put(f"/api/sessions/{sid}/goal", json={"objective": "Write the report"})

    # Lifecycle finish (2026-11-16): a complete goal auto-archives AFTER the
    # driver's final accounting — the active record disappears, and the
    # archived record in goals-history.jsonl carries the terminating turn's
    # usage (design §4.3.4 counts the turn that marks complete).
    _wait_goal(client, sid, lambda g: g is None)
    from ginno_runtime import paths

    hp = paths.project_goals_path("default").with_name("goals-history.jsonl")
    assert hp.exists(), "complete goal must be archived to history"
    rec = json.loads(hp.read_text().strip().splitlines()[-1])
    assert rec["status"] == "complete"
    assert rec["turns_used"] >= 1
    assert rec["time_used_seconds"] >= 0

    # The continuation turn landed in history as a short context row + reply.
    hist = client.get(f"/api/sessions/{sid}/history").json()
    ctx_rows = [
        b["text"]
        for m in hist.get("messages", [])
        if m.get("role") == "assistant"
        for b in m.get("blocks", [])
        if b.get("kind") == "context"
    ]
    # context rows ride system messages; also check assistant text survived
    texts = " ".join(
        b.get("text", "")
        for m in hist.get("messages", [])
        for b in m.get("blocks", [])
        if b.get("kind") == "text"
    )
    assert "Goal achieved" in texts


def test_erroring_turn_stops_driver_usage_limited(
    create_session, client, monkeypatch
):
    # A provider rate-limit failure must stop the loop as usage_limited, not
    # error-loop (P2-11). graph.py 退避新机制（rate_limited_backoff，30s 起
    # 指数重试）会把「立即失败」拖过本测试的窗口——把退避压扁，专测
    # 429 → usage_limited 的映射本身。
    from ginno_runtime import graph as graph_mod

    monkeypatch.setattr(graph_mod, "_RATE_LIMIT_WAIT_S", 0.01)
    monkeypatch.setattr(graph_mod, "_STREAM_STALL_WAIT_S", 0.01)
    sid = create_session(RaisingModel(message="Error 429: rate limit exceeded"))
    client.put(f"/api/sessions/{sid}/goal", json={"objective": "will fail"})
    goal = _wait_goal(
        client, sid, lambda g: g and g["status"] == "usage_limited", timeout=15
    )
    assert goal["status"] == "usage_limited"


def test_erroring_turn_stops_driver_blocked(create_session, client):
    # A non-rate-limit failure maps to blocked and stops the loop.
    sid = create_session(RaisingModel(message="ValueError: bad state"))
    client.put(f"/api/sessions/{sid}/goal", json={"objective": "will fail"})
    goal = _wait_goal(client, sid, lambda g: g and g["status"] == "blocked", timeout=15)
    assert goal["status"] == "blocked"


def test_continuation_blocked_stops_loop(create_session, client):
    reason = "Todoist is disconnected. Reconnect it in connection settings."
    model = [
        script(tool_calls=[script_tool_call("goal_update", {"status": "blocked", "reason": reason})]),
        script(text="Waiting for the user to reconnect Todoist."),
    ]
    sid = create_session(model)
    client.put(f"/api/sessions/{sid}/goal", json={"objective": "Sync Todoist"})

    goal = _wait_goal(
        client,
        sid,
        # 同上：等 blocked 与 turns_used 记账齐备（写序窗口里 blocked+0 会让
        # 「不再增加」的对比基线错位 → 慢机上 1 != 0 的假阳性）。
        lambda g: g and g["status"] == "blocked" and g["turns_used"] >= 1,
    )
    assert goal["blocked_reason"] == reason
    assert any(
        block.get("text") == "Waiting for the user to reconnect Todoist."
        for message in client.get(f"/api/sessions/{sid}/history").json()["messages"]
        for block in message.get("blocks", [])
    )
    turns_at_blocked = goal["turns_used"]
    # The loop must stop: no further turns accrue once blocked.
    time.sleep(0.6)
    again = client.get(f"/api/sessions/{sid}/goal").json()["goal"]
    assert again["status"] == "blocked"
    assert again["turns_used"] == turns_at_blocked


def test_pause_stops_continuation(create_session, client, monkeypatch):
    # Give the pause a grace window to land before the first turn fires.
    monkeypatch.setattr("ginno_runtime.api.sessions.GOAL_GRACE_S", 2.0)
    # Model that would keep the loop alive if it ran; pause must prevent it.
    model = [script(text="still working…")] * 5
    sid = create_session(model)
    client.put(f"/api/sessions/{sid}/goal", json={"objective": "Long task"})
    from ginno_runtime import server_shared

    # The driver must be UP before we pause, otherwise "it is gone" is vacuously
    # true (never registered) and the test would prove nothing.
    _tick = lambda: client.portal.call(asyncio.sleep, 0)  # noqa: E731 — schedule runnable server coroutines
    _wait_until(lambda: server_shared._GOAL_DRIVERS.get(sid) is not None, timeout=10,
                what="goal driver to start", tick=_tick)
    # Pause within the grace window → driver stops before running a turn.
    client.put(f"/api/sessions/{sid}/goal", json={"status": "paused"})

    goal = client.get(f"/api/sessions/{sid}/goal").json()["goal"]
    assert goal["status"] == "paused"
    # The event to wait for is the driver winding down, not a wall-clock span:
    # inside the grace window it re-reads the goal every 0.5s and returns as
    # soon as the status is no longer active. A driver that lingers (leaks)
    # after a pause must fail here — the old 2.6s sleep could not see that.
    def _driver_gone() -> bool:
        task = server_shared._GOAL_DRIVERS.get(sid)
        return task is None or task.done()

    _wait_until(_driver_gone, timeout=10, what="goal driver to leave after pause", tick=_tick)
    again = client.get(f"/api/sessions/{sid}/goal").json()["goal"]
    assert again["status"] == "paused"
    assert again["turns_used"] == 0


def test_agent_switch_auto_pauses_goal(create_session, client, monkeypatch):
    # Keep the driver from racing ahead while we flip the agent.
    monkeypatch.setattr("ginno_runtime.api.sessions.GOAL_GRACE_S", 2.0)
    model = [script(text="working")] * 5
    sid = create_session(model, agent_id="dev")  # goal snapshots agent_id=dev
    client.put(f"/api/sessions/{sid}/goal", json={"objective": "Dev task"})
    # P03-02：个人会话不能换绑——旧客户端的 PATCH 被 409 拒绝，目标随之保持
    # 不变（身份没换，自然不该暂停）。
    r = client.patch(f"/api/sessions/{sid}", json={"agent_id": "writer"})
    assert r.status_code == 409
    goal = client.get(f"/api/sessions/{sid}/goal").json()["goal"]
    assert goal["status"] == "active" and goal["agent_id"] == "dev"


def test_goal_slash_command(ws_conv, create_session, client, monkeypatch):
    monkeypatch.setattr("ginno_runtime.api.sessions.GOAL_GRACE_S", 60.0)  # no auto-run during this test
    sid = create_session([script(text="ok")])

    with ws_conv(sid) as conv:
        # bare /goal with no goal set → usage notice
        conv.invoke("/goal")
        evs = conv.recv_until("message.end")
        notices = events_of(evs, "notice")
        assert notices and "Goal usage" in notices[0]["message"]

        # /goal <objective> → sets the goal
        conv.invoke("/goal 调研并写出报告")
        evs = conv.recv_until("message.end")
        assert "Goal set" in events_of(evs, "notice")[0]["message"]
        goal = client.get(f"/api/sessions/{sid}/goal").json()["goal"]
        assert goal["objective"] == "调研并写出报告" and goal["status"] == "active"

        # /goal pause → paused
        conv.invoke("/goal pause")
        conv.recv_until("message.end")
        assert client.get(f"/api/sessions/{sid}/goal").json()["goal"]["status"] == "paused"

        # /goal resume → active again
        conv.invoke("/goal resume")
        conv.recv_until("message.end")
        assert client.get(f"/api/sessions/{sid}/goal").json()["goal"]["status"] == "active"

        # /goal (bare) now shows the summary
        conv.invoke("/goal")
        evs = conv.recv_until("message.end")
        assert "Current goal" in events_of(evs, "notice")[0]["message"]

        # /goal clear → removed
        conv.invoke("/goal clear")
        conv.recv_until("message.end")
        assert client.get(f"/api/sessions/{sid}/goal").json()["goal"] is None


def test_goal_context_row_in_history(create_session, client):
    model = [
        script(tool_calls=[script_tool_call("goal_update", {"status": "complete"})]),
        script(text="done"),
    ]
    sid = create_session(model)
    client.put(f"/api/sessions/{sid}/goal", json={"objective": "Render check"})
    # Lifecycle finish: complete goal auto-archives after the goal turn —
    # waiting for the active record to disappear means the turn has landed.
    _wait_goal(client, sid, lambda g: g is None)

    hist = client.get(f"/api/sessions/{sid}/history").json()
    ctx_texts = [
        b.get("text", "")
        for m in hist.get("messages", [])
        if m.get("role") == "system"
        for b in m.get("blocks", [])
        if b.get("kind") == "context"
    ]
    # The continuation message renders as a SHORT context row, not the full prompt
    rows = [t for t in ctx_texts if "Goal progress" in t]
    assert rows, f"no goal context row in {ctx_texts}"
    progress = next(m for m in hist["messages"] if m["role"] == "system"
                    and any("Goal progress" in b.get("text", "") for b in m["blocks"]))
    reply = next(m for m in hist["messages"] if m["role"] == "assistant")
    assert progress["id"] and reply.get("turnId") == progress["id"]
    assert "<ginno_goal" not in " ".join(rows)  # model scaffolding hidden
