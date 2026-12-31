"""The desktop bridge is private to one sidecar lifetime, never to the web UI."""

import asyncio
import json
import os
import socket

import pytest

from ginno_runtime.browser import embedded, routing
from ginno_runtime.browser.cdp import CDPError

pytestmark = [pytest.mark.unit, pytest.mark.skipif(os.name != "posix", reason="desktop socketpair")]


@pytest.mark.asyncio
async def test_non_desktop_unchanged(monkeypatch):
    monkeypatch.delenv("GINNO_EMBEDDED_CHANNEL", raising=False)
    monkeypatch.setattr(routing, "_embedded", None)
    async with embedded.desktop_browser():
        assert not routing.embedded_ready()
        assert routing.Preference().resolve(True) == "extension"


@pytest.mark.asyncio
async def test_channel_handshake_routing_stale_replies_and_close(monkeypatch):
    monkeypatch.setattr(routing, "_embedded", None)
    monkeypatch.setenv("GINNO_EMBEDDED_CHANNEL", "stdin-v1")
    monkeypatch.setattr(routing, "get", lambda _: routing.Preference())
    shell, child = socket.socketpair()
    shell.setblocking(False)
    adopt = embedded._take_channel
    fd = child.detach()
    monkeypatch.setattr(embedded, "_take_channel", lambda _: adopt(fd))
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(4), embedded.desktop_browser():
            assert os.read(fd, 1) == b""
            assert "GINNO_EMBEDDED_CHANNEL" not in os.environ
            assert routing.selected("session") == "embedded"
            backend = routing.cdp_backend("embedded")
            transport = backend.conn.writer.get_extra_info("socket")
            assert not os.get_inheritable(transport.fileno())
            task = asyncio.create_task(backend.conn.rpc("session"))
            request = json.loads(await loop.sock_recv(shell, 4096))
            assert request["sid"] == "session" and not request["background"]
            for mid in (request["id"] - 1, request["id"]):
                data = json.dumps({"id": mid, "ok": True, "result": {"value": mid}})
                await loop.sock_sendall(shell, (data + "\n").encode())
            assert (await task)["value"] == request["id"]
            assert not backend.pending
        assert not routing.embedded_ready()
        assert await asyncio.wait_for(loop.sock_recv(shell, 1), 2) == b""
    finally:
        shell.close()
        os.close(fd)


@pytest.mark.asyncio
async def test_reject_invalid_inherited_channel_without_fallback(monkeypatch):
    monkeypatch.setattr(routing, "_embedded", None)
    monkeypatch.setenv("GINNO_EMBEDDED_CHANNEL", "stdin-v1")

    def invalid(_):
        raise OSError("not a socket")

    monkeypatch.setattr(embedded, "_take_channel", invalid)
    async with embedded.desktop_browser():
        assert not routing.embedded_ready()
        assert routing.Preference().resolve(True) == "embedded"
    assert routing.Preference().resolve(True) == "extension"


@pytest.mark.asyncio
async def test_refuse_unrelated_or_raw_browser_commands():
    conn = embedded.PaneConnection(None, None)
    sel = embedded.Selection("a", 1, 4, "https://example.org")
    conn.bound.set(sel)
    with pytest.raises(CDPError):
        await conn.send("Page.getFrameTree", session_id="cef:1:3")
    with pytest.raises(CDPError):
        await conn.send("Browser.getVersion", session_id=sel.identity)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("example.org", "https://example.org/"),
        ("https://Example.ORG:443?x=1#part", "https://example.org/?x=1#part"),
        ("https://example.org:9443/a%20b/?x=#", "https://example.org:9443/a%20b/?x=#"),
    ],
)
async def test_navigation_acknowledges_only_the_canonical_target(address, expected):
    from unittest.mock import AsyncMock

    conn = embedded.PaneConnection(None, None)
    conn.bound.set(embedded.Selection("a", 9, 17, "about:blank"))
    conn.rpc = AsyncMock(return_value=True)
    backend = embedded.PaneBackend(conn)
    tab = AsyncMock()
    tab.cmd.return_value = {}
    backend.tabs[9] = tab
    result = await embedded.browser_tools._profile_run(
        backend, "browser_navigate", {"tabId": 9, "url": address}
    )
    tab.cmd.assert_awaited_once_with("Page.navigate", {"url": expected})
    conn.rpc.assert_awaited_once_with("a", tid=9, epoch=17, confirm=expected)
    assert expected in result and "Control returned" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "login",
        "different-receipt",
        "different-wait",
        "revoked",
        "reconnected",
        "cancel",
        "connection-only",
    ],
)
async def test_login_return_is_bound_to_the_pending_handoff(monkeypatch, scenario):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    owner = "local"
    sel = embedded.Selection(owner, 7, 22, "https://login.example.org/", ("a" * 32, 7, 20))
    conn = embedded.PaneConnection(None, None)
    conn.bound.set(sel)
    backend = embedded.PaneBackend(conn)
    if scenario != "connection-only":
        backend.approved_control = (owner, *sel.control)
    monkeypatch.setattr(routing, "_embedded", backend)
    monkeypatch.setattr(routing, "get", lambda sid: routing.Preference())
    monkeypatch.setattr(routing, "selected", lambda sid: "embedded")
    monkeypatch.setattr(
        embedded.browser_tools, "load_browser_config", lambda: SimpleNamespace(enabled=True)
    )
    grants = SimpleNamespace(
        snapshot=lambda *args: SimpleNamespace(resources=("embedded",)),
        state=lambda *args: "deny" if scenario == "revoked" else "ask",
    )
    monkeypatch.setattr(embedded, "access", lambda: grants)
    key = "embedded:7"
    event = asyncio.Event()
    monkeypatch.setattr(embedded.browser_tools, "_handoff_events", {key: event})
    monkeypatch.setattr(embedded.browser_tools, "_handoff_owners", {key: owner})
    replies = []
    receipt = None
    discard = []
    asked = asyncio.Event()

    async def respond(sid, **kw):
        nonlocal receipt
        assert sid == owner and "acquire" not in kw
        if kw.get("method") == "handoff":
            receipt = kw["resumeId"]
            assert receipt != sel.control[0] and kw["controlEpoch"] == sel.control[2]
            return {}
        if "discardReturn" in kw:
            discard.append(kw["discardReturn"])
            return {}
        asked.set()
        if scenario == "cancel":
            await asyncio.Future()
        if scenario == "different-wait":
            embedded.browser_tools._handoff_events[key] = asyncio.Event()
        if scenario == "reconnected":
            monkeypatch.setattr(
                routing, "_embedded", embedded.PaneBackend(embedded.PaneConnection(None, None))
            )
        replies.append(kw)
        return dict(
            id=7,
            agent=True,
            continuous=True,
            controlEpoch=30,
            epoch=33,
            loading=len(replies) == 1,
            controlRequest=receipt if scenario != "different-receipt" else "b" * 32,
            url="https://docs.example.org/home",
            title="Signed in",
        )

    conn.rpc = AsyncMock(side_effect=respond)
    wait = await backend.handoff_foreground()
    task = asyncio.create_task(wait(event))
    await asyncio.wait_for(asked.wait(), 2)
    assert not event.is_set()
    if scenario == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        ok = await asyncio.wait_for(task, 2)
        assert ok == (scenario in ("login", "connection-only"))
    assert not backend.pending
    if scenario in ("login", "connection-only"):
        assert event.is_set() and len(replies) == 2 and not discard
        rebound = await backend.bind_foreground(owner, "browser_tabs_context", {})
        assert rebound.identity != sel.identity and rebound.control == (receipt, 7, 30)
        assert backend.has_control(owner, rebound) == (scenario == "login")
        assert not backend.has_control(owner, sel)
    else:
        assert not event.is_set() and discard == [receipt]
        assert backend.approved_control != (owner, receipt, 7, 30)
