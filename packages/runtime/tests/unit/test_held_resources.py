"""Resource authority tests. All process, socket and browser handles are doubles."""
import asyncio
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from weakref import WeakValueDictionary

import pytest

from ginno_runtime import held_resources as held
from ginno_runtime.browser import owned_tabs
from ginno_runtime.browser.cdp import CDPConnection
from ginno_runtime.browser.executor import ProfileBackend
from ginno_runtime.browser.relay import RelayError, RelayState
from ginno_runtime.mcp import session as mcp
from ginno_runtime.tasks.registry import TaskRegistry
from ginno_runtime.tools import browser_tools as browser

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated(isolated_home, monkeypatch):
    monkeypatch.setattr(held, "_entries", {})
    monkeypatch.setattr(held, "_history", deque())
    monkeypatch.setattr(owned_tabs, "_tabs", WeakValueDictionary())
    monkeypatch.setattr(mcp, "_scopes", {})


async def test_release_concurrent_duplicate_and_cancellation():
    started = asyncio.Event()
    calls = []

    async def close():
        calls.append(1)
        if len(calls) == 1:
            started.set()
            await asyncio.Event().wait()

    lease = held.Lease("a", "shell", "t", close)
    first = asyncio.create_task(lease.release("release"))
    await started.wait()
    assert (await lease.release("release")).state == "releasing"
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert lease.snapshot().actions == ["retry"]
    row = await lease.release("retry")
    assert row.released_at >= row.failed_at >= row.held_at
    assert await lease.release("retry") == row
    assert len(calls) == 2


async def test_handoff_uses_collector_and_never_signals_another_session(monkeypatch):
    reg = TaskRegistry()
    monkeypatch.setattr(reg, "_emit_event", Mock())
    stops = {}
    for owner in ("a", "b"):
        stops[owner] = Mock()
        reg.adopt_shell({"id": owner, "origin_session": owner, "origin_turn": "earlier",
                         "source": "shell_handoff", "status": "running"}, stops[owner], Mock())
    row, = held.resources("a")
    with pytest.raises(held.Conflict):
        held.resolve("b", row)
    stops["a"].set.side_effect = lambda: reg.finish_shell_handoff("a", "stopped", 0)
    lease = held.resolve("a", row)
    assert (await lease.release("release")).state == "released"
    await lease.release("release")
    stops["a"].set.assert_called_once()
    stops["b"].set.assert_not_called()
    assert held.resources("b")[0].state == "held"
    reg.finish_shell_handoff("b", "finished", 0)
    assert held.resources("b")[0].state == "released"


async def test_spawn_failure_and_retry_same_object(monkeypatch):
    reg = TaskRegistry()
    proc = Mock(pid=123, poll=Mock(return_value=None))
    monkeypatch.setattr(reg, "_popen", lambda t: setattr(t, "proc", proc))
    monkeypatch.setattr(reg, "_read_pipe", lambda task, stream: None)
    monkeypatch.setattr(reg, "_emit_event", Mock())
    rec = reg.spawn(command="fake", title="test", cwd=None, origin_session="a", origin_turn="past")
    row, = held.resources("a")
    task = reg._get(rec["id"])
    stop = Mock(side_effect=PermissionError("private"))
    monkeypatch.setattr(reg, "_signal_stop", stop)
    lease = held.resolve("a", row)
    failed = await lease.release("release")
    assert failed.actions == ["retry"] and "private" not in failed.reason
    stop.side_effect = lambda t: reg._finalize(t, "stopped", 0)
    assert (await lease.release("retry")).state == "released"
    assert stop.call_count == 2 and stop.call_args.args == (task,)


def reply(text):
    return {"content": [{"type": "text", "text": text}]}


@pytest.fixture
def extension(monkeypatch):
    # Scripted transport tests start after authorization. Real gate covered by test_cua_access.
    monkeypatch.setattr(browser, "guarded", lambda frame, args, send: send())
    monkeypatch.setattr(browser, "authorize", AsyncMock())
    relay = RelayState()
    relay.ws = object()
    invoke = AsyncMock(return_value=reply("Created tab tabId=7"))
    monkeypatch.setattr(browser, "relay_state", lambda: relay)
    monkeypatch.setattr(browser, "invoke_tool", invoke)
    return relay, invoke


async def test_existing_foreign_and_taken_over_tabs_never_close(extension):
    _, invoke = extension
    args = {"tabId": 7}
    assert (await browser._dispatch("browser_tabs_close", args, owner="a"))[1].code == "REJECTED"
    await browser._dispatch("browser_tabs_create", {}, owner="a")
    assert (await browser._dispatch("browser_tabs_close", args, owner="b"))[1].code == "REJECTED"
    with pytest.raises(RelayError):
        owned_tabs.handoff("b", "extension:7")
    owned_tabs.handoff("a", "extension:7")
    assert (await browser._dispatch("browser_tabs_close", args, owner="a"))[1].code == "REJECTED"
    assert held.resources("a")[0].state == "protected"
    assert invoke.await_count == 1


async def test_owned_close_carries_dispatch_evidence(extension):
    _, invoke = extension
    await browser._dispatch("browser_tabs_create", {}, owner="a")
    invoke.return_value = reply("Closed tab 7")
    result, receipt = await browser._dispatch("browser_tabs_close", {"tabId": 7}, owner="a")
    assert result == "Closed tab 7" and receipt.code == "DISPATCHED"
    assert invoke.await_count == 2


async def test_close_timeout_is_reported_once_and_isolates_tab(extension):
    _, invoke = extension
    await browser._dispatch("browser_tabs_create", {}, owner="a")
    invoke.side_effect = TimeoutError("private details")
    result, receipt = await browser._dispatch("browser_tabs_close", {"tabId": 7}, owner="a")
    assert receipt.code == "TIMEOUT" and receipt.dispatched is None
    assert "private details" not in result
    assert held.resources("a")[0].state == "quarantined"
    assert (await browser._dispatch("browser_tabs_close", {"tabId": 7}, owner="a"))[1].code == "REJECTED"
    assert invoke.await_count == 2  # One create, one close, no automatic retry.


async def test_tab_quarantine_retry_no_fallback(extension):
    _, invoke = extension
    await browser._dispatch("browser_tabs_create", {}, owner="a")
    row, = held.resources("a")
    invoke.side_effect = [RelayError("not connected"), reply("Closed tab 7")]
    assert (await browser._dispatch("browser_tabs_close", {"tabId": 7}, owner="a"))[1].code == "OUTCOME_UNKNOWN"
    with pytest.raises(RelayError):
        await browser._dispatch("browser_page_text", {"tabId": 7})
    lease = held.resolve("a", row)
    assert (await lease.release("retry")).state == "released"
    assert invoke.await_count == 3


async def test_disconnect_and_reused_id_cannot_retarget(extension):
    relay, invoke = extension
    await browser._dispatch("browser_tabs_create", {}, owner="a")
    old, = held.resources("a")
    relay.ws = object()
    stale = held.resolve("a", old)
    assert stale.snapshot().state == "quarantined" and stale.snapshot().actions == []
    with pytest.raises(held.Conflict):
        await stale.release("retry")
    await browser._dispatch("browser_tabs_create", {}, owner="b")
    assert stale.snapshot().state == "protected"
    assert old.generation != held.resources("b")[0].generation
    assert invoke.await_count == 2


async def test_profile_requires_positive_target_ack():
    profile = ProfileBackend()
    conn = profile.conn = CDPConnection("ws://fake")
    conn.send = AsyncMock(side_effect=[{"success": False}, {"success": True}])
    profile.tabs[4] = SimpleNamespace(target_id="original", session_id="s", conn=conn)
    owned_tabs.created("a", "Created tab tabId=4", profile=profile)
    lease = held.resolve("a", held.resources("a")[0])
    assert (await lease.release("release")).state == "quarantined"
    assert 4 in profile.tabs
    assert (await lease.release("retry")).state == "released"
    assert not profile.tabs
    conn.send.assert_awaited_with("Target.closeTarget", {"targetId": "original"})


async def test_scope_partial_failure_retry_only_failed_and_no_global_close(monkeypatch):
    ok, bad, other, shared = (AsyncMock() for _ in range(4))
    bad.close.side_effect = [RuntimeError("secret"), None]
    monkeypatch.setattr(mcp.shared, "_mcp", SimpleNamespace(all_langchain_tools=lambda: [shared]))
    ref = mcp.ServerRef(name="shared", endpoint_id="a" * 64)
    scope = mcp.SessionMCP([ref], live={"ok": ok, "shared": bad})
    mcp.install_scope("a", scope)
    mcp.install_scope("b", mcp.SessionMCP([ref], live={"shared": other}))
    lease = held.resolve("a", held.resources("a")[0])
    failed = await lease.release("release")
    assert failed.state == "quarantined" and "secret" not in failed.reason
    assert mcp.session_tools("a") == [shared]
    with pytest.raises(mcp.SessionMCPError, match="scope_release_failed"):
        await scope.ensure()
    assert (await lease.release("retry")).state == "released"
    await lease.release("retry")
    assert bad.close.await_count == 2
    ok.close.assert_awaited_once()
    other.close.assert_not_awaited()
    shared.close.assert_not_awaited()
    assert held.resources("b")[0].state == "held"


def test_resources_http_authority_generation_and_retry(monkeypatch):
    from fastapi.testclient import TestClient

    from ginno_runtime import server
    from ginno_runtime.api.sessions import resources as api

    monkeypatch.setattr(api, "_find_meta", lambda sid: ({}, "default") if sid in {"a", "b"} else None)
    local = TestClient(server.app, client=("127.0.0.1", 51000))
    remote = TestClient(server.app, client=("192.0.2.1", 51000))
    url = "/api/sessions/a/resources"
    close = AsyncMock(side_effect=[RuntimeError("private"), None])
    lease = held.Lease("a", "shell", "t", close)
    assert remote.get(url).status_code == 403
    assert local.get(url, headers={"Origin": "https://example.org"}).status_code == 403
    assert local.get(url, headers={"Origin": "chrome-extension://abc"}).status_code == 403
    assert local.get("/api/sessions/unknown/resources").status_code == 404
    assert local.get("/api/sessions/b/resources").json() == []
    row, = local.get(url).json()
    assert row["session_id"] == "a" and row["actions"] == ["release"]
    body = {key: row[key] for key in ("kind", "resource_id", "generation")}
    body["action"] = "release"
    release = url + "/release"
    assert local.post("/api/sessions/b/resources/release", json=body).status_code == 409
    assert local.post(release, json={**body, "generation": "0" * 32}).status_code == 409
    assert local.post(release, json={**body, "session_id": "b"}).status_code == 422
    monkeypatch.setattr(api, "readonly_reason", lambda sid: "sync_readonly")
    assert local.post(release, json=body).status_code == 403
    monkeypatch.setattr(api, "readonly_reason", lambda sid: None)
    close.assert_not_awaited()
    failed = local.post(release, json=body).json()
    assert failed["state"] == "quarantined" and failed["actions"] == ["retry"]
    assert local.post(release, json=body).status_code == 409
    body["action"] = "retry"
    assert local.post(release, json=body).json()["state"] == "released"
    new = held.Lease("a", "shell", "t", AsyncMock())
    assert local.post(release, json=body).json()["generation"] == lease.row.generation
    assert new.snapshot().state == "held" and close.await_count == 2


async def test_mcp_disconnected_and_replaced_scope():
    old, new = AsyncMock(), AsyncMock()
    old.connected = False
    new.connected = True
    ref = mcp.ServerRef(name="shared", endpoint_id="a" * 64)
    mcp.install_scope("a", mcp.SessionMCP([ref], live={"shared": old}))
    row, = held.resources("a")
    assert row.state == "quarantined" and row.actions == ["retry"]
    prev = mcp.install_scope("a", mcp.SessionMCP([ref], live={"shared": new}))
    await prev.close()
    assert (await held.resolve("a", row).release("retry")).state == "released"
    assert held.resources("a")[1].state == "held"
    old.close.assert_awaited_once()
    new.close.assert_not_awaited()


def test_shell_tool_rejects_foreign_and_isolated_tasks(monkeypatch, tmp_path):
    from ginno_runtime.tools import tasks

    reg = TaskRegistry()
    monkeypatch.setattr(tasks, "get_registry", lambda: reg)
    stop = Mock()
    reg.adopt_shell({"id": "t", "origin_session": "a", "source": "shell_handoff", "status": "running"},
                    stop, Mock())
    for owner in ("b", "a"):
        if owner == "a":
            reg._get("t").lease.fail()
        tools = tasks.build_task_tools(workspace=str(tmp_path), session_id=owner)
        for tool in tools[-2:]:
            assert tool.invoke({"task_id": "t"}).startswith("[error]")
    stop.set.assert_not_called()
    assert reg.try_get("t")


async def test_interrupted_collector_does_not_confirm_exit(monkeypatch):
    reg = TaskRegistry()
    monkeypatch.setattr(reg, "_emit_event", Mock())
    stop = Mock()
    reg.adopt_shell({"id": "t", "origin_session": "a", "source": "shell_handoff", "status": "running"},
                    stop, Mock())
    stop.set.side_effect = lambda: reg.finish_shell_handoff("t", "interrupted", None)
    lease = held.resolve("a", held.resources("a")[0])
    row = await lease.release("release")
    assert row.state == "quarantined" and row.actions == [] and row.released_at is None
    with pytest.raises(held.Conflict):
        await lease.release("retry")
    stop.set.assert_called_once()


async def test_chat_return_is_session_and_tab_bound(monkeypatch):
    from ginno_runtime.api.messages_ui import _tool_args_preview

    events = {"1": asyncio.Event(), "2": asyncio.Event()}
    monkeypatch.setattr(browser, "_handoff_events", events)
    monkeypatch.setattr(browser, "_handoff_owners", {"1": "a", "2": "b"})
    assert _tool_args_preview("browser_handoff", {"tabId": 1, "note": "tabId=2"}) == "tabId=1"
    assert not browser.return_control("a", 2)
    assert not browser.return_control("a", None)
    assert browser.return_control("a", 1)
    assert events["1"].is_set() and not events["2"].is_set()
