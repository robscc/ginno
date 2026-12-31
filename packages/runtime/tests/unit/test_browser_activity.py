"""Browser activity regressions. No browser process, network, system input or real sleeps."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect
from langchain_core.messages import AIMessage

from ginno_runtime import graph
from ginno_runtime.browser import activity, profile_activity, relay
from ginno_runtime.browser.cdp import CDPConnection, CDPError, TabSession
from ginno_runtime.browser.config import BrowserConfig
from ginno_runtime.browser.executor import ProfileBackend
from ginno_runtime.connectors.events import connector_events
from ginno_runtime.tools import browser_tools as bt

pytestmark = pytest.mark.unit


class Clock:
    now = 0.0

    async def sleep(self, delay):
        self.now += delay
        if self.tick:
            self.tick()

    tick = None


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(bt, "guarded", lambda frame, args, send: send())
    monkeypatch.setattr(bt, "authorize", AsyncMock(return_value=SimpleNamespace(before_send=None)))
    clock = Clock()
    for backend in activity.tracks:
        monkeypatch.setitem(
            activity.tracks, backend, activity.Activity(backend, lambda: clock.now, clock.sleep)
        )
    monkeypatch.setattr(activity, "_pending", {})
    monkeypatch.setattr(bt, "load_browser_config", lambda: BrowserConfig(sensitive_domains=[]))
    return clock


def observe(track, sid="a", tid=1):
    ticket = track.watch(sid, tid)
    track.finish(ticket, "browser_read_page", {}, "[ref_1] button", False)
    return ticket


async def test_request_once_per_session_and_recent_boundary(clock):
    track = activity.tracks["extension"]
    observe(track, "expired")
    clock.now = 0.01
    observe(track)
    observe(track, "b")
    observe(track, "elsewhere", 2)
    clock.now += 30
    for kind in ("hidden", "blur", "focus", "visible"):
        track.signal(0, 1, 9, kind)
    clock.now += 90
    assert not activity.take("expired") and not activity.take("elsewhere")
    history = []
    bound = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="ok")))
    for sid in ("a", "a", "b"):
        await graph._ainvoke_rate_limited(bound, history, timing_key=sid)
    calls = [c.args[0] for c in bound.ainvoke.await_args_list]
    assert [len(rows) for rows in calls] == [1, 0, 1]
    assert "windowId=9 tabId=1" in calls[0][0].content and history == []
    assert activity.take("b") is None


@pytest.mark.parametrize(("level", "quiet", "limit"), [(2, 1, 4), (3, 0.5, 2)])
async def test_window_contention_bounded(clock, level, quiet, limit):
    track = activity.tracks["extension"]
    ticket = observe(track)
    track.signal(0, 1, 9, "watch")
    observe(track, "b", 2)
    clock.tick = lambda: track.signal(0, 2, 9, "keyboard")
    clock.tick()
    with pytest.raises(relay.RelayRejected, match="USER_ACTIVE"):
        await track.avoid(ticket, {}, level)
    assert clock.now == limit
    clock.tick = None
    await track.avoid(ticket, {}, level)
    assert clock.now == limit + quiet


async def test_stale_recheck_and_independent_observations(clock):
    track = activity.tracks["profile"]
    before = observe(track)
    with pytest.raises(relay.RelayRejected, match="WINDOW_CHANGED"):
        activity.recheck(before, "browser_computer", {"tabId": 2})
    track.signal(0, 1, 7, "blur")
    old = track.watch("a", 1)
    track.signal(0, 1, 7, "focus")
    track.finish(old, "browser_read_page", {}, "[ref_1] button", False)
    ticket = track.watch("a", 1)
    with pytest.raises(relay.RelayRejected, match="STALE_SNAPSHOT"):
        activity.recheck(ticket, "browser_form_input", {"ref": "ref_1"})
    track.finish(ticket, "browser_read_page", {}, "[ref_2] button", False)
    activity.recheck(ticket, "browser_form_input", {"ref": "ref_2"})
    for args in ({"ref": "ref_1"}, {"coordinate": [1, 2]}, {"triggerRef": "ref_1"}):
        with pytest.raises(relay.RelayRejected, match="STALE_SNAPSHOT"):
            activity.recheck(ticket, "browser_computer", args)
    track.finish(
        ticket, "browser_computer", {"action": "screenshot"}, [{"type": "image_url"}], False
    )
    activity.recheck(ticket, "browser_computer", {"coordinate": [1, 2]})
    with pytest.raises(relay.RelayRejected, match="STALE_SNAPSHOT"):
        activity.recheck(before, "browser_form_input", {"ref": "ref_2"})
    track.reconnect()
    with pytest.raises(relay.RelayRejected, match="WINDOW_CHANGED"):
        activity.recheck(ticket, "browser_form_input", {})
    observe(track)
    activity.take("a")
    track.signal(0, 1, 7, "hidden")
    assert activity.take("a") is None


async def test_tools_cross_session_and_unknown_no_replay(clock, monkeypatch):
    monkeypatch.setattr(bt, "relay_state", lambda: SimpleNamespace(connected=True, ws=object()))
    invoke = AsyncMock(return_value={"content": [{"type": "text", "text": "[ref_1] button"}]})
    monkeypatch.setattr(bt, "invoke_tool", invoke)
    for sid in ("a", "b"):
        tools = {t.name: t for t in bt.build_browser_tools(sid)}
        await tools["browser_read_page"].ainvoke({"tabId": 1})
    await tools["browser_form_input"].ainvoke({"tabId": 1, "ref": "ref_1", "value": "x"})
    assert activity.take("b") is None
    assert "other_session" in activity.take("a")
    invoke.side_effect = relay.RelayTimeout("lost")
    args = {"tabId": 1, "action": "left_click", "coordinate": [1, 2]}
    assert "lost" in await tools["browser_computer"].ainvoke(args)
    assert "STALE_SNAPSHOT" in await tools["browser_computer"].ainvoke(args)
    assert invoke.await_count == 4


async def test_handoff_requires_return_then_new_observation(clock, monkeypatch):
    monkeypatch.setattr(bt, "relay_state", lambda: SimpleNamespace(connected=True, ws=object()))
    tools = {t.name: t for t in bt.build_browser_tools("a")}
    states = []
    started = asyncio.Event()

    def listener(name, data):
        if name == "browser_activity":
            states.append(data)
            started.set()

    bus = connector_events()
    bus.subscribe(listener)
    try:
        track = activity.tracks["extension"]
        observe(track)
        task = asyncio.create_task(tools["browser_handoff"].ainvoke({"tabId": 1}))
        await asyncio.wait_for(started.wait(), 2)
        assert not bt.return_control("b", 1)
        assert "USER_ACTIVE" in await tools["browser_resize_window"].ainvoke(
            {"tabId": 1, "width": 800, "height": 600}
        )
        assert bt.return_control("a", 1)
        await task
        assert "STALE_SNAPSHOT" in await tools["browser_resize_window"].ainvoke(
            {"tabId": 1, "width": 800, "height": 600}
        )
        observe(track)
        assert [row["kind"] for row in states] == ["takeover", "returned", "observed"]
        assert [row["requiresObservation"] for row in states] == [True, True, False]
    finally:
        bus.unsubscribe(listener)


async def test_relay_real_endpoint(clock, monkeypatch):
    state = relay.RelayState()
    monkeypatch.setattr(relay, "_state", state)
    monkeypatch.setattr(relay, "_report_status", lambda **kw: None)
    monkeypatch.setattr(relay, "_push_tab_scope", AsyncMock())
    track = activity.tracks["extension"]

    notices = []

    async def frames():
        observe(track)
        yield json.dumps(
            {
                "method": "browserActivity",
                "params": {"kind": "keyboard", "tabId": 1, "windowId": 5, "text": "secret"},
            }
        )
        notices.extend([activity.take("a"), activity.take("a")])
        raise WebSocketDisconnect()

    stream = frames()
    ws = SimpleNamespace(accept=AsyncMock(), receive_text=stream.__anext__)
    try:
        await relay.extension_endpoint(ws)
        assert len(notices) == 2 and notices[1] is None
        assert "keyboard" in notices[0] and "secret" not in notices[0]
        assert track.tabs[1].sessions["a"].stale
    finally:
        state._worker.cancel()


async def test_profile_binding_and_own_echo(clock):
    track = activity.tracks["profile"]
    conn = CDPConnection("mock")
    tab = TabSession(conn, "target", "session")
    backend = ProfileBackend(BrowserConfig())
    backend.conn = conn
    backend._generation = 0
    backend.tabs[1] = tab
    backend._tab_by_session["session"] = 1
    conn.send = AsyncMock(
        side_effect=[
            {"windowId": 8},
            {},
            {},
            {"frameTree": {"frame": {"id": "f"}}},
            {"executionContextId": 2},
            {},
        ]
    )
    await profile_activity.install(tab, 1, 0)
    assert conn.send.await_args_list[1].args[1]["executionContextName"] == profile_activity.WORLD
    observe(track)

    def emit(kind):
        backend._on_event(
            conn,
            "session",
            "Runtime.bindingCalled",
            {"name": profile_activity.BINDING, "payload": kind},
        )

    conn.send = AsyncMock(side_effect=lambda *a, **kw: emit("keyboard"))
    await tab.cmd("Input.dispatchKeyEvent", {"type": "keyDown"})
    assert activity.take("a") is None
    for kind in ("keyboard", "pointer", "blur", "hidden", "visible", "focus"):
        emit(kind)
        assert kind in activity.take("a")
    conn.send = AsyncMock(side_effect=CDPError("lost"))
    with pytest.raises(CDPError):
        await backend.scroll(1, "down", 1)
    assert conn.send.await_count == 1


@pytest.mark.parametrize("changed", [False, True])
async def test_expired_or_replaced_handoff_cannot_resume(clock, monkeypatch, changed):
    track = activity.tracks["extension"]
    observe(track)
    monkeypatch.setattr(bt, "relay_state", lambda: SimpleNamespace(connected=True, ws=object()))

    async def wait(coro, timeout):
        coro.close()
        assert timeout == 300
        if changed:
            track.reconnect()
            return
        raise TimeoutError

    tool = next(t for t in bt.build_browser_tools("a") if t.name == "browser_handoff")
    monkeypatch.setattr(bt, "asyncio", SimpleNamespace(Event=asyncio.Event, wait_for=wait))
    result = await tool.ainvoke({"tabId": 1})
    assert ("WINDOW_CHANGED" if changed else "[error]") in result
    assert not bt.return_control("a", 1)
    ticket = observe(track)
    with pytest.raises(relay.RelayRejected, match="USER_ACTIVE"):
        activity.recheck(ticket, "browser_form_input", {"ref": "ref_1"})


async def test_queue_veto_after_handoff(clock, monkeypatch):
    state = relay.RelayState()
    state.ws = SimpleNamespace(send_text=AsyncMock())
    monkeypatch.setattr(relay, "_state", state)
    track = activity.tracks["extension"]
    entered = asyncio.Event()
    args = {"tabId": 1}

    async def dispatch():
        entered.set()
        return await relay.invoke_tool("browser_navigate", args)

    attempt = asyncio.create_task(
        activity.run("extension", "a", "browser_navigate", args, True, dispatch)
    )
    await entered.wait()
    assert state._queue.qsize() == 1
    track.handoff("a", 1, True)
    worker = asyncio.create_task(relay._queue_worker())
    try:
        with pytest.raises(relay.RelayRejected, match="USER_ACTIVE"):
            await asyncio.wait_for(attempt, 2)
        state.ws.send_text.assert_not_awaited()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_profile_interrupt_after_first_command(clock):
    track = activity.tracks["profile"]
    conn = CDPConnection("mock")
    tab = TabSession(conn, "target", "session")
    conn.send = AsyncMock()

    async def dispatch():
        await tab.cmd("Input.dispatchMouseEvent", {"type": "mouseMoved"})
        track.signal(0, 1, 3, "keyboard")
        await tab.cmd("Input.dispatchMouseEvent", {"type": "mousePressed"})

    with pytest.raises(relay.RelayError, match="USER_ACTIVE"):
        await activity.run(
            "profile", "a", "browser_computer", {"tabId": 1, "action": "left_click"}, True, dispatch
        )
    assert conn.send.await_count == 1
    assert track.tabs[1].sessions["a"].stale
    assert not track.tabs[1].busy


async def test_no_signal_no_inferred_idle_or_wait(clock):
    track = activity.tracks["profile"]
    ticket = track.watch("a", 1)
    await track.avoid(ticket, {}, 2)
    assert clock.now == 0 and track.tabs[1].window is None
    assert activity.take("a") is None
    conn = CDPConnection("mock")
    conn.send = AsyncMock(return_value={"targetId": "test"})
    await conn.new_target()
    conn.send.assert_awaited_once_with(
        "Target.createTarget", {"url": "about:blank", "background": True}
    )


async def test_navigate_does_not_need_a_fresh_snapshot_after_page_load(clock):
    track = activity.tracks["extension"]
    observe(track)
    send = AsyncMock(return_value="Navigated to page")
    args = {"tabId": 1, "url": "https://example.com/"}
    await activity.run("extension", "a", "browser_navigate", args, True, send)
    # 页面加载完成发出的 navigation 事件让旧快照失效（ref/坐标动作必须重读），
    # 但不该拦住下一次整页导航本身。
    track.invalidate(1, "navigation")
    await activity.run("extension", "a", "browser_navigate", args, True, send)
    assert send.await_count == 2
    with pytest.raises(relay.RelayRejected, match="STALE_SNAPSHOT"):
        await activity.run(
            "extension", "a", "browser_form_input",
            {"tabId": 1, "ref": "ref_1", "value": "x"}, True, send,
        )


async def test_equal_tab_ids_cannot_retarget_between_backends(clock):
    observe(activity.tracks["extension"])
    send = AsyncMock(return_value="[ref_2] button")
    args = {"tabId": 1}
    with pytest.raises(relay.RelayRejected, match="STALE_SNAPSHOT"):
        await activity.run("profile", "a", "browser_navigate", args, True, send)
    send.assert_not_awaited()
    await activity.run("profile", "a", "browser_read_page", args, False, send)
    await activity.run("profile", "a", "browser_navigate", args, True, send)
    with pytest.raises(relay.RelayRejected, match="STALE_SNAPSHOT"):
        await activity.run("extension", "a", "browser_navigate", args, True, send)
    assert send.await_count == 2


async def test_interrupted_key_still_releases(clock, monkeypatch):
    track = activity.tracks["profile"]
    conn = CDPConnection("mock")
    tab = TabSession(conn, "target", "session")
    backend = ProfileBackend(BrowserConfig())
    monkeypatch.setattr(backend, "_tab", AsyncMock(return_value=tab))
    sent = []

    async def command(method, params, **kwargs):
        sent.append(params["type"])
        if len(sent) == 1:
            track.signal(0, 1, 2, "takeover")

    conn.send = command
    with pytest.raises(relay.RelayError, match="USER_ACTIVE"):
        await activity.run(
            "profile",
            "a",
            "browser_computer",
            {"tabId": 1, "action": "type"},
            True,
            lambda: backend.type_text(1, "xy"),
        )
    assert sent == ["keyDown", "keyUp"]
