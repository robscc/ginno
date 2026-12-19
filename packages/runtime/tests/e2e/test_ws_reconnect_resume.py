"""E2E: a mid-turn socket drop must not lose the rest of the turn.

Regression suite for the 2026-08-05 incident (turn c1649937): the user asked
to install skills; the turn ran to completion server-side, but the client's
socket died mid-turn and everything after the drop was invisible — turn
events were tied to the ONE socket that sent the invoke, and the frontend
wiped its in-flight stream state on every reconnect ("output stops halfway").

Now:
* turn events broadcast to EVERY live socket of the session, so a reconnect
  resumes the running stream;
* a ``turn_state`` query lets the reconnecting client distinguish "stream
  resumes" from "turn gone — reconcile from history";
* a duplicated permission_response (two tabs saw the broadcast prompt) is
  ignored instead of double-resuming the graph.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from conftest import events_of, script, script_tool_call

from ginno_runtime import paths, server, server_shared

pytestmark = pytest.mark.e2e


@pytest.fixture
def fast_prune(monkeypatch):
    """Shrink the stuck-socket send timeout so an unread socket is pruned
    quickly (production default is 5s; see server_shared._WS_SEND_TIMEOUT_S)."""
    monkeypatch.setattr(server_shared, "_WS_SEND_TIMEOUT_S", 0.5)


# --------------------------------------------------------------------------- #
# broadcast: the turn keeps streaming on a socket opened after the drop
# --------------------------------------------------------------------------- #
def test_midturn_reconnect_keeps_receiving_stream(
    client, create_session, ws_conv, fast_prune, isolated_home
):
    # privileged mode: bash is "ask" in the seeded policy, which would park the
    # turn at a permission prompt instead of running the slow tool
    from ginno_runtime import jsonx as _json

    sp = isolated_home / "settings.json"
    s = _json.loads(sp.read_text())
    s["bypass_permissions"] = True
    sp.write_text(_json.dumps(s))

    model = [
        # a slow tool holds the turn open long enough to abandon + reconnect
        script(
            tool_calls=[script_tool_call("bash", {"command": "sleep 1.5; echo MARK"})],
            usage={"input_tokens": 120, "output_tokens": 35, "total_tokens": 155},
        ),
        # A second slow tool: a tool-call response's usage is counted once its
        # tool batch has run (toolloop emit_usage), so probing during the
        # SECOND tool deterministically sees exactly the first call tallied.
        script(tool_calls=[script_tool_call("bash", {"command": "sleep 1.5; echo MARK"})]),
        script(text="all done"),
    ]
    sid = create_session(model, agent_id="dev")

    with ws_conv(sid) as conv1:
        conv1.invoke("run the slow tool")
        first = conv1.recv_until("tool.start", "error")
        assert [e["event"] for e in first][-1] == "tool.start"
        second = conv1.recv_until("tool.start", "error")
        assert [e["event"] for e in second][-1] == "tool.start"

        # The client abandons this socket mid-turn and reconnects. NOTE: the
        # abandoned socket stays OPEN here — closing the TestClient context
        # tears down the connection's portal, which cancels the turn running
        # inside that handler (a test-infra artifact; under uvicorn a client
        # disconnect never cancels a running turn — incident c1649937 proved
        # the turn completes server-side). The abandoned socket stops reading,
        # so the next broadcast prunes it after the (shrunk) send timeout.
        with ws_conv(sid) as conv2:
            # the server answers the post-reconnect probe: turn still running
            conv2.send({"type": "turn_state"})
            # the rest of the turn arrives on the NEW socket (turn.state,
            # tool.end and message.end may interleave with keepalives)
            rest = conv2.recv_until("message.end", "error")
            assert not events_of(rest, "error")
            states = events_of(rest, "turn.state")
            assert states and states[0]["running"] is True
            # 2026-12-19：中途接入的客户端拿到进行中 turn 的权威计量——计时与
            # 用量不从「接入时刻 / 0」起算（子代理 37 步只显示「1m42s·3次」）。
            meta = states[0]["turn_meta"]
            assert time.time() - 30 < meta["started_at"] <= time.time()
            assert meta["calls"] == 1 and meta["input_tokens"] == 120
            assert meta["output_tokens"] == 35
            tool_ends = events_of(rest, "tool.end")
            assert any("MARK" in e["content"] for e in tool_ends)
            assert rest[-1]["event"] == "message.end"

    # turn fully completed server-side (history intact despite the drop)
    msgs = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    assert any("all done" in str(m.get("blocks")) for m in msgs)


def test_turn_state_false_when_idle(create_session, ws_conv):
    sid = create_session([script(text="hi")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")
        # turn over → probe reports not running (client would reconcile
        # against /history instead of waiting for a dead stream)
        conv.send({"type": "turn_state"})
        state = conv.recv_until("turn.state")[-1]
        assert state["running"] is False
        # not running → no stats payload at all (client keeps its tally)
        assert "turn_meta" not in state


def test_turn_state_true_from_the_moment_invoke_is_accepted(create_session, ws_conv, monkeypatch):
    """A probe landing between "invoke accepted" and "graph started" is running.

    Regression for 2026-09-21 (session 52d54d…): the running entry used to be
    written only once the graph started — ~250ms in (title touch, agent
    resolution, world-state sync, MCP connect). The frontend probes on EVERY
    socket open, and a brand-new session's socket is opened by its own first
    send, so its probe goes out a few ms BEFORE the invoke. An answer of "not
    running" made the client reconcile the just-sent message against a /history
    that had no checkpoint yet, stamping the bubble 「发送失败：连接中断，未送达」
    on a turn that was in fact running and completed normally.

    Real time is stretched by a slow title touch: that call sits exactly in the
    accept→graph window, so the probe below is guaranteed to arrive inside it
    instead of racing the scheduler.
    """
    from ginno_runtime.api import stream

    async def slow_title(*_a, **_kw):
        await asyncio.sleep(0.5)

    monkeypatch.setattr(stream, "_touch_session_title", slow_title)

    sid = create_session([script(text="hi")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        # Same ordering the client produces: probe first, invoke right behind.
        conv.send({"type": "turn_state"})
        state = conv.recv_until("turn.state", "error")[-1]
        assert state["event"] == "turn.state", state
        assert state["running"] is True, state
        # accepted but the engine chokepoint has not registered a ctx yet:
        # running without stats is the documented shape (not an error).
        assert "turn_meta" not in state
        # And the turn still completes normally on that same socket.
        assert events_of(conv.recv_until("message.end", "error"), "message.end")


def test_ping_after_turn_still_answered(create_session, ws_conv):
    sid = create_session([script(text="hi")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")
        conv.send({"type": "ping"})
        assert conv.recv_until("pong")[-1]["event"] == "pong"


# --------------------------------------------------------------------------- #
# duplicated permission responses (broadcast prompt reaches every tab)
# --------------------------------------------------------------------------- #
def test_second_permission_response_is_ignored(client, create_session, ws_conv, fast_prune):
    model = [
        script(tool_calls=[script_tool_call("write_file", {"path": "out.txt", "content": "x"})]),
        script(text="wrote it"),
    ]
    sid = create_session(model, agent_id="dev")  # conftest client: bypass OFF

    with ws_conv(sid) as conv1, ws_conv(sid) as conv2:
        conv1.invoke("write a file")
        # BOTH sockets see the prompt (broadcast to every connected socket)
        p1 = conv1.recv_until("permission.request", "error")
        assert events_of(p1, "permission.request")
        p2 = conv2.recv_until("permission.request", "error")
        assert events_of(p2, "permission.request")

        # first response resumes the turn (conv1 reads it; conv2 is not
        # reading, so it is pruned from the broadcast set — expected)
        conv1.respond_permission("allow")
        end1 = conv1.recv_until("message.end", "error")
        assert not events_of(end1, "error")
        assert end1[-1]["event"] == "message.end"

        # a stale second response (the other tab reacts late) must be
        # ignored — no crash, no error event, socket stays healthy (pong)
        conv2.respond_permission("allow")
        conv2.send({"type": "ping"})
        evs = conv2.recv_until("pong", "error")
        assert not events_of(evs, "error")
        assert evs[-1]["event"] == "pong"

    assert (paths.session_files_dir("default", sid) / "out.txt").read_text() == "x"


# --------------------------------------------------------------------------- #
# parked at an interrupt: the re-emit that un-orphans the turn
# --------------------------------------------------------------------------- #
def _await_parked_permission(sid: str, timeout: float = 10.0) -> list[str]:
    """Poll the checkpoint until the permission interrupt is durable, and report
    the kinds found. Reads through FileCheckpointer.get_pending_interrupt — the
    same route the reconnect handler uses (graph.aget_state() does NOT surface a
    tools-node interrupt; see that helper's docstring)."""
    deadline = time.time() + timeout
    sess = server_shared._SESSIONS[sid]
    cfg = {"configurable": {"thread_id": sid, "project_slug": "default"}}
    while time.time() < deadline:
        pending = sess["graph"].checkpointer.get_pending_interrupt(cfg)
        kinds = [(getattr(i, "value", None) or {}).get("kind") for i in pending or []]
        if kinds:
            return kinds
        time.sleep(0.1)
    return []


def test_reconnect_reemits_a_parked_permission(client, create_session, ws_conv):
    """A client that connects while the turn is parked at a permission prompt is
    shown the prompt again. This is what re-arms _PENDING_RESUME after a runtime
    restart (the in-memory guard dies with the process; the checkpoint does not),
    so the turn can still be answered instead of being orphaned."""
    model = [
        script(tool_calls=[script_tool_call("write_file", {"path": "o.txt", "content": "x"})]),
        script(text="wrote it"),
    ]
    sid = create_session(model, agent_id="dev")  # conftest client: bypass OFF

    with ws_conv(sid) as conv1:
        conv1.invoke("write a file")
        assert events_of(conv1.recv_until("permission.request"), "permission.request")
        assert _await_parked_permission(sid) == ["permission_request"]

        with ws_conv(sid) as conv2:
            again = conv2.recv_until("permission.request", "error")
            assert not events_of(again, "error")
            perm = events_of(again, "permission.request")[0]
            assert perm["tool"] == "write_file"

            conv2.respond_permission("allow")
            rest = conv2.recv_until("message.end", "error")
            assert not events_of(rest, "error")

    assert (paths.session_files_dir("default", sid) / "o.txt").read_text() == "x"


def test_resolved_interrupt_is_not_reemitted(client, create_session, ws_conv):
    """Liveness rule: once the turn resumed, the stale __interrupt__ write must
    never be replayed as a live prompt."""
    model = [
        script(tool_calls=[script_tool_call("write_file", {"path": "o.txt", "content": "x"})]),
        script(text="wrote it"),
    ]
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("write a file")
        conv.recv_until("permission.request")
        conv.respond_permission("allow")
        conv.recv_until("message.end", "error")
    assert _await_parked_permission(sid, timeout=0.5) == []
    # a later reconnect shows nothing pending
    with ws_conv(sid) as conv:
        conv.send({"type": "turn_state"})
        evs = conv.recv_until("turn.state", "permission.request", "error")
        assert not events_of(evs, "permission.request")
