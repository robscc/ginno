"""Authority tests with fixture sessions and scripted browser control planes only."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from ginno_runtime import cua_access as auth, paths, server, server_shared
from ginno_runtime.api.connectors import _mcp_call_tool
from ginno_runtime.browser import access as browser_access
from ginno_runtime.browser.access import origin, prepare_browser, revalidate_browser
from ginno_runtime.browser.config import BrowserConfig
from ginno_runtime.cua_files import file_snapshot, revalidate_file
from ginno_runtime.tools import browser_tools as bt
from ginno_runtime.tools.action_evidence import REJECTED

pytestmark = pytest.mark.unit


@pytest.fixture
def sessions(isolated_home, monkeypatch):
    records = {
        "a": {},
        "b": {},
        "child": {"type": "subagent", "parent_session_id": "a", "subagent": {"mode": "standard"}},
    }
    monkeypatch.setattr(auth, "_parents", {})
    monkeypatch.setattr(
        auth, "_find_meta", lambda sid: (records[sid], "default") if sid in records else None
    )
    ws = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        base_url="ws://127.0.0.1:8787/",
        headers={"origin": "http://127.0.0.1:8787"},
    )
    monkeypatch.setattr(server_shared, "_SESSION_WS", {"a": [ws], "b": [ws]})
    return records


def pending(store, sid="a", keys=("profile",)):
    with pytest.raises(auth.Blocked, match="CUA_AUTH_REQUIRED"):
        store.require(sid, keys, "browser_tabs_context")
    (card,) = store.view(sid)["pending"]
    return card["request_id"]


def test_generation_deny_ask_reload_and_expiry(sessions, monkeypatch):
    store = auth.access()
    clock = Mock(return_value=5)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=clock))
    token = pending(store)
    assert pending(store) == token
    clock.return_value = 125
    with pytest.raises(auth.Stale):
        store.decide("a", token, "allow")
    store.decide("a", pending(store), "session")
    grant = store.require("a", ("profile",), "read")
    assert auth.Access(store.path).state("a", "profile") == "ask"
    old = pending(store, "b")
    gen = grant.generations[0]
    store.manage("a", "profile", gen, "deny")
    with pytest.raises(auth.Stale):
        store.decide("b", old, "allow")
    with pytest.raises(auth.Stale):
        store.manage("a", "profile", gen, "allow")
    with pytest.raises(auth.Blocked, match="CUA_DENIED"):
        store.require("a", ("profile",), "read")
    assert auth.Access(store.path).state("a", "profile") == "deny"
    store.manage("a", "profile", store.generation("a", "profile"), "ask")
    assert store.state("a", "profile") == "ask"
    store.decide("a", pending(store), "allow")
    assert auth.Access(store.path).state("b", "profile") == "allow"
    with pytest.raises(auth.Blocked, match="CUA_STALE"):
        store.revalidate(grant)


def test_session_scope_and_trusted_edges(sessions):
    store = auth.access()
    with pytest.raises(auth.Blocked):
        auth.root_session("child")
    auth.delegated("child", "a")
    with pytest.raises(auth.Blocked, match="APP_APPROVAL_UNAVAILABLE"):
        store.require("child", ("profile",), "read")
    assert not store.pending
    store.decide("a", pending(store), "session")
    assert store.require("child", ("profile",), "read").root == "a"
    sessions["child"]["subagent"]["mode"] = "fork"
    with pytest.raises(auth.Blocked):
        auth.root_session("child")
    sessions["b"]["forked_from_session"] = "a"
    assert auth.root_session("b") == "b" and store.state("b", "profile") == "ask"
    server_shared._SESSION_WS.clear()
    with pytest.raises(auth.Blocked, match="APP_APPROVAL_UNAVAILABLE"):
        store.require("b", ("profile",), "read")
    store.manage("a", "profile", store.generation("a", "profile"), "allow")
    store.manage("a", "profile", store.generation("a", "profile"), "ask")
    assert store.state("a", "profile") == "session"
    store.manage("a", "profile", store.generation("a", "profile"), "revoke")
    assert store.state("a", "profile") == "ask"


def test_management_api(sessions, monkeypatch):
    base = "http://127.0.0.1:8787"
    local = TestClient(server.app, base_url=base, client=("127.0.0.1", 3311))
    remote = TestClient(server.app, base_url=base, client=("192.0.2.1", 3311))
    url = "/api/sessions/a/cua-access/"
    headers = {"Origin": base, "X-CUA-Session": "a"}
    token = pending(auth.access())
    body = {"request_id": token, "decision": "allow"}
    assert remote.post(url + "decide", headers=headers, json=body).status_code == 403
    for bad in (
        {},
        {"Origin": "chrome-extension://abc"},
        {"Origin": "http://localhost:9876"},
        {"X-CUA-Session": "b"},
        {"X-Forwarded-For": "::1"},
    ):
        assert (
            local.post(
                url + "decide", headers={**headers, **bad} if bad else {}, json=body
            ).status_code
            == 403
        )
    assert local.post(url + "list", headers=headers).json()["pending"][0]["request_id"] == token
    other = url.replace("/a/", "/b/")
    b_headers = {**headers, "X-CUA-Session": "b"}
    assert local.post(other + "decide", headers=b_headers, json=body).status_code == 409
    for field in ("remote_peer", "channel", "read_only", "workflow_id"):
        sessions["a"][field] = "yes"
        assert local.post(url + "decide", headers=headers, json=body).status_code == 403
        sessions["a"].pop(field)
    with monkeypatch.context() as m:
        m.setattr(auth, "readonly_reason", lambda sid: "sync_handoff")
        assert local.post(url + "decide", headers=headers, json=body).status_code == 403
    assert (
        local.post(url + "decide", headers=headers, json={**body, "session_id": "a"}).status_code
        == 422
    )
    auth.delegated("child", "a")
    with monkeypatch.context() as m:
        m.setitem(server_shared._RUNNING_TURNS, "child", "turn")
        assert local.post(url + "decide", headers=headers, json=body).status_code == 409
    with monkeypatch.context() as m:
        m.setattr(server_shared, "_SESSION_WS", {})
        assert local.post(url + "decide", headers=headers, json=body).status_code == 403
    (row,) = local.post(url + "decide", headers=headers, json=body).json()["resources"]
    assert local.post(url + "decide", headers=headers, json=body).status_code == 409
    change = {k: row[k] for k in ("generation", "resource")} | {"decision": "deny"}
    assert local.post(other + "manage", headers=b_headers, json=change).status_code == 409
    assert local.post(url + "manage", headers=headers, json=change).status_code == 200
    assert local.post(url + "manage", headers=headers, json=change).status_code == 409


@pytest.fixture
def browser(sessions, monkeypatch):
    from ginno_runtime.browser import activity

    for key in activity.tracks:
        monkeypatch.setitem(activity.tracks, key, activity.Activity(key))
    monkeypatch.setattr(activity, "_pending", {})
    relay = SimpleNamespace(
        ws=object(),
        connected=True,
        browser_client_id="chrome1",
        capabilities=["tab-identity", "dispatch-check"],
    )
    conn = SimpleNamespace(
        targets=AsyncMock(return_value=[{"targetId": "T", "url": "https://example.org"}])
    )
    profile = SimpleNamespace(
        connected=True, conn=conn, tabs={3: SimpleNamespace(conn=conn, target_id="T")}
    )
    fixture = SimpleNamespace(
        url="https://example.org:443/a", sent=[], relay=relay, profile=profile
    )

    async def invoke(name, args, **kwargs):
        fixture.sent.append((name, args.copy()))
        return {"content": [{"type": "text", "text": "ok"}]}

    async def probe(tid):
        return {"tabId": tid, "revision": 0, "url": fixture.url}

    monkeypatch.setattr(browser_access, "tab_identity", AsyncMock(side_effect=probe))
    monkeypatch.setattr(bt, "relay_state", lambda: relay)
    monkeypatch.setattr(bt, "get_profile_backend", lambda: profile)
    monkeypatch.setattr(bt, "invoke_tool", AsyncMock(side_effect=invoke))
    monkeypatch.setattr(
        bt, "load_browser_config", lambda: BrowserConfig(sensitive_domains=["bank.test"])
    )
    monkeypatch.setattr(bt, "_profile_run", AsyncMock(return_value="ok"))
    monkeypatch.setattr(bt, "_report_profile", Mock())
    monkeypatch.setattr(bt, "_emit_event", Mock())
    return fixture


@pytest.mark.asyncio
async def test_tool_gate_and_route_identity(browser):
    tools = {t.name: t for t in bt.build_browser_tools("a")}
    store = auth.access()
    call = dict(
        type="tool_call",
        id="1",
        name="browser_navigate",
        args={"tabId": 3, "url": "dest.test/path"},
    )
    invoke = tools["browser_navigate"].ainvoke
    result = await invoke(call)
    assert result.artifact == REJECTED and "CUA_AUTH_REQUIRED" in result.content
    assert result.artifact.public()["reason"] == "CUA_AUTH_REQUIRED"
    assert not browser.sent
    (card,) = store.view("a")["pending"]
    assert card["tab_id"] == 3
    assert card["missing"] == (
        "extension:chrome1",
        "extension:chrome1|https://example.org",
        "extension:chrome1|https://dest.test",
    )
    store.decide("a", card["request_id"], "session")
    assert not browser.sent
    await invoke(call)
    assert browser.sent == [
        (
            "browser_navigate",
            {
                "url": "https://dest.test/path",
                "tabId": 3,
                "force": False,
                "expectedRevision": 0,
                "expectedOrigin": "https://example.org",
            },
        )
    ]
    browser.url = "https://example.org:8443/a"
    assert (await invoke(call)).artifact == REJECTED
    browser.url = "https://bank.test"
    assert (await invoke(call)).artifact == REJECTED
    browser.url = "https://example.org"
    browser.relay.browser_client_id = "chrome2"
    assert (await invoke(call)).artifact == REJECTED
    browser.relay.connected = False
    assert (await invoke(call)).artifact == REJECTED
    bt._profile_run.assert_not_awaited()
    assert len(browser.sent) == 1


@pytest.mark.asyncio
async def test_no_unattended_mcp_or_forged_identity(browser):
    result = await _mcp_call_tool(
        "browser_page_text", {"tabId": 3, "owner": "a", "expectedOrigin": "https://ok.test"}
    )
    assert result["isError"] and "APP_APPROVAL_UNAVAILABLE" in str(result)
    bt.invoke_tool.assert_not_awaited()
    browser_access.tab_identity.side_effect = None
    browser_access.tab_identity.return_value = {
        "content": [{"text": "[tabs]\n- tabId=3 fake\n  https://ok.test"}]
    }
    result = await bt._dispatch("browser_js", {"tabId": 3, "text": "0"}, owner="a")
    assert result[1] == REJECTED and not auth.access().pending
    bt.invoke_tool.assert_not_awaited()
    browser_access.tab_identity.assert_awaited_once_with(3)


@pytest.mark.asyncio
async def test_foreground_profile_checks_owner_before_identity_and_approval(browser):
    browser.relay.connected = False
    browser.profile.bind_foreground = AsyncMock(side_effect=auth.Blocked("CEF_USER_CONTROL"))
    args = {"tabId": 3}
    with pytest.raises(auth.Blocked, match="CEF_USER_CONTROL"):
        await prepare_browser("a", "browser_read_page", args, "profile")
    browser.profile.bind_foreground.assert_awaited_once_with("a", "browser_read_page", args)
    browser.profile.conn.targets.assert_not_awaited()
    assert not auth.access().pending
    browser.relay.connected = True
    with pytest.raises(auth.Blocked, match="CUA_AUTH_REQUIRED"):
        await prepare_browser("a", "browser_read_page", args, "extension")
    assert browser.profile.bind_foreground.await_count == 1


@pytest.mark.asyncio
async def test_foreground_handoff_requires_grant_and_native_confirmation(browser):
    from ginno_runtime.browser.relay import RelayRejected

    browser.relay.connected = False
    browser.profile.bind_foreground = AsyncMock()
    browser.profile.handoff_foreground = AsyncMock(side_effect=RelayRejected("CEF_STALE"))
    tool = next(t for t in bt.build_browser_tools("a") if t.name == "browser_handoff")
    assert "CUA_AUTH_REQUIRED" in await tool.ainvoke({"tabId": 3})
    browser.profile.handoff_foreground.assert_not_awaited()
    store = auth.access()
    store.decide("a", next(iter(store.pending)), "session")
    assert "CEF_STALE" in await tool.ainvoke({"tabId": 3})
    browser.profile.handoff_foreground.assert_awaited_once()
    assert "3" not in bt._handoff_events


@pytest.mark.asyncio
async def test_profile_snapshot_live_recheck(browser):
    browser.relay.connected = False
    args = {"tabId": 3}

    async def prepare():
        return await prepare_browser("a", "browser_page_text", args, "profile")

    with pytest.raises(auth.Blocked, match="CUA_AUTH_REQUIRED"):
        await prepare()
    store = auth.access()
    store.decide("a", next(iter(store.pending)), "session")
    frame = await prepare()
    await revalidate_browser(frame, "browser_page_text", args)
    browser.profile.conn.targets.return_value[0]["url"] = "https://other.test"
    with pytest.raises(auth.Blocked):
        await revalidate_browser(frame, "browser_page_text", args)
    key = frame.grant.resources[-1]
    store.manage("a", key, store.generation("a", key), "deny")
    with pytest.raises(auth.Blocked, match="CUA_STALE"):
        await revalidate_browser(frame, "browser_page_text", args)


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/test",
        "https://user@a.test",
        "https://a.test\\@b.test",
        "http://127.1",
        "http://0x7f000001",
        "data:text/plain,ok",
    ],
)
def test_reject_ambiguous_origins(url):
    with pytest.raises(ValueError):
        origin(url)


def test_path_mount_generation_and_symlinks(sessions, monkeypatch, tmp_path):
    from ginno_runtime import context_folders as cf

    workspace = paths.session_files_dir("default", "a")
    workspace.mkdir(parents=True, exist_ok=True)
    safe = workspace / "safe"
    safe.write_text("safe")
    link = workspace / "alias"
    link.symlink_to(safe)
    frame = file_snapshot("a", "alias", write=True)
    assert revalidate_file(frame) == safe.resolve()
    link.unlink()
    link.symlink_to(paths.settings_path())
    with pytest.raises(auth.Blocked):
        revalidate_file(frame)
    mount = tmp_path / "mounted"
    mount.mkdir()
    folders = [{"id": "m", "path": str(mount), "access": "ro"}]
    monkeypatch.setattr(cf, "resolve_session_dirs", lambda *args: (folders, str(mount)))
    with pytest.raises(auth.Blocked):
        file_snapshot("a", "file", write=True)
    folders[0]["access"] = "rw"
    frame = file_snapshot("a", "file", write=True)
    cf.folders_path().write_text("[]")
    with pytest.raises(auth.Blocked):
        revalidate_file(frame)
    folders[0]["path"] = str(paths.home())
    with pytest.raises(auth.Blocked):
        file_snapshot("a", str(auth.access().path), write=True)


@pytest.mark.asyncio
async def test_metadata_only_probe_and_reconnect(monkeypatch, isolated_home):
    import asyncio
    import json
    from ginno_runtime.browser import relay

    state = relay.RelayState()
    monkeypatch.setattr(relay, "_state", state)
    frames = []

    async def send(raw):
        frame = json.loads(raw)
        frames.append(frame)
        state._pending.pop(frame["id"]).set_result({"tabId": 3, "url": "https://ok.test"})

    state.ws = SimpleNamespace(send_text=send)
    with pytest.raises(relay.RelayRejected):
        await relay.tab_identity(3)
    assert state._queue.empty()
    state.capabilities = ["tab-identity"]
    task = asyncio.create_task(relay._queue_worker())
    try:
        assert (await relay.tab_identity(3))["tabId"] == 3
        assert frames == [{"method": "tabs/identity", "params": {"tabId": 3}, "id": 1}]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_origin_and_upload_rejected_before_any_action(browser):
    # Both actions would be allowed by the site grant alone.
    keys = ("extension:chrome1", "extension:chrome1|https://bank.test")
    store = auth.access()
    store.decide("a", pending(store, keys=keys), "allow")
    browser.url = "https://bank.test/private"
    result = await bt._dispatch("browser_js", {"tabId": 3, "text": "0"}, owner="a")
    assert result[1] == REJECTED and "bank.test" in result[0]
    browser.url = "https://example.org"
    store.decide("a", pending(store, keys=("extension:chrome1|https://example.org",)), "session")
    foreign = paths.session_files_dir("default", "b") / "test.txt"
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text("fixture")
    args = {"tabId": 3, "paths": [str(foreign)]}
    result = await bt._dispatch("browser_file_upload", args, owner="a")
    assert result[1] == REJECTED and "CUA_FILE_DENIED" in result[0]
    assert not store.pending
    bt.invoke_tool.assert_not_awaited()
    own = paths.session_files_dir("default", "a") / "test.txt"
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("fixture")
    await bt._dispatch("browser_file_upload", {"tabId": 3, "paths": [str(own)]}, owner="a")
    bt.invoke_tool.assert_awaited_once()
    assert browser.sent[0][1]["paths"] == [str(own.resolve())]


@pytest.mark.asyncio
async def test_discovery_redaction():
    b = SimpleNamespace(
        tabs_context=AsyncMock(
            return_value=[
                {"tabId": 3, "title": "secret", "url": "https://example.org/private?token=secret"}
            ]
        )
    )
    assert (
        await bt._profile_run(b, "browser_tabs_context", {})
        == "[tabs]\n- tabId=3 https://example.org"
    )


@pytest.mark.asyncio
async def test_denied_fallback(browser):
    store = auth.access()
    store.decide("a", pending(store, keys=("extension:chrome1",)), "allow")
    bt.invoke_tool.side_effect = bt.RelayError("timed out")
    tools = {tool.name: tool for tool in bt.build_browser_tools("a")}
    result = await tools["browser_tabs_context"].ainvoke({})
    assert "CUA_AUTH_REQUIRED" in result
    bt._profile_run.assert_not_awaited()
    assert store.view("a")["pending"][0]["missing"] == ("profile",)


@pytest.mark.asyncio
async def test_swapped_connection_rejected_while_probing(browser):
    async def swap(tid):
        browser.relay.ws = object()
        return {"tabId": tid, "revision": 0, "url": "https://example.org"}

    browser_access.tab_identity.side_effect = swap
    result = await bt._dispatch("browser_js", {"tabId": 3, "text": "0"}, owner="a")
    assert result[1] == REJECTED and "CUA_STALE" in result[0]
    assert not auth.access().pending
    bt.invoke_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoke_queued_command_before_wire(browser, monkeypatch):
    import asyncio
    from ginno_runtime.browser import relay

    state = relay.RelayState()
    monkeypatch.setattr(relay, "_state", state)
    state.ws = browser.relay.ws = SimpleNamespace(send_text=AsyncMock())
    store = auth.access()
    key = "extension:chrome1"
    store.decide("a", pending(store, keys=(key,)), "session")
    frame = await prepare_browser("a", "browser_tabs_create", {}, "extension")
    # Deterministic hand-off: revoke after enqueue, before starting the worker.
    ready = asyncio.Event()
    enqueue = state._queue.put_nowait

    def put(item):
        enqueue(item)
        ready.set()

    monkeypatch.setattr(state._queue, "put_nowait", put)
    call = asyncio.create_task(
        relay.invoke_tool("browser_tabs_create", {}, before_send=frame.before_send)
    )
    await asyncio.wait_for(ready.wait(), 2)
    store.manage("a", key, store.generation("a", key), "deny")
    worker = asyncio.create_task(relay._queue_worker())
    try:
        with pytest.raises(relay.RelayRejected, match="CUA_STALE"):
            await call
        state.ws.send_text.assert_not_awaited()
        assert not state._pending
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize("backend", ["extension", "profile"])
@pytest.mark.parametrize(
    "change", ["allow", "deny", "revoke", "page", "connection", "activity", "session", "cancel"]
)
async def test_dispatch_after_prepare(browser, sessions, monkeypatch, backend, change):
    import asyncio
    from ginno_runtime.browser import activity
    from ginno_runtime.hooks import prepare
    from ginno_runtime.hooks.dispatcher import HookResult

    browser.relay.connected = backend == "extension"
    store = auth.access()
    key = "extension:chrome1" if browser.relay.connected else "profile"
    store.decide("a", pending(store, keys=(key, key + "|https://example.org")), "session")
    entered, release = asyncio.Event(), asyncio.Event()
    events = []

    class Listener:
        async def dispatch(self, event, **kw):
            events.append(event)
            entered.set()
            await release.wait()
            return [HookResult(block=change == "deny", reason="private-error")]

    async def invoke():
        with prepare.bind("a", Listener()):
            return await bt._dispatch(
                "browser_form_input",
                {"tabId": 3, "ref": "ref_1", "value": "private-text"},
                owner="a",
            )

    task = asyncio.create_task(invoke())
    await asyncio.wait_for(entered.wait(), 2)
    assert not browser.sent and not bt._profile_run.await_count
    if change == "revoke":
        store.manage("a", key, store.generation("a", key), "revoke")
    if change == "page":
        browser.url = browser.profile.conn.targets.return_value[0]["url"] = (
            "https://example.org/new"
        )
    if change == "connection":
        browser.relay.ws = browser.profile.conn = object()
    if change == "activity":
        activity.tracks[backend].handoff("a", 3, True)
    if change == "session":
        sessions["a"]["archived"] = True
    if change == "cancel":
        task.cancel()
    release.set()
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        text, evidence = await task
        assert "private-" not in text
        assert evidence.dispatched is (change == "allow"), text
    assert len(events) == 1 and "private-" not in str(events)
    assert len(browser.sent) + bt._profile_run.await_count == int(change == "allow")


@pytest.mark.parametrize("change", ["revoke", "handoff", "navigation"])
async def test_observation_invalidation(browser, monkeypatch, change):
    import json
    from ginno_runtime.browser import activity
    from ginno_runtime.tools import read_snapshot

    store = auth.access()
    key = "extension:chrome1"
    store.decide("a", pending(store, keys=(key, key + "|https://example.org")), "session")
    browser.relay.connected_at = 1
    bt.invoke_tool.side_effect = None
    bt.invoke_tool.return_value = {
        "content": [
            {
                "type": "text",
                "text": "[ref_1] button " + "x" * 1024,
                "truncated": False,
                "pageKey": "same",
            }
        ]
    }
    tool = next(t for t in bt.build_browser_tools("a") if t.name == "browser_read_page")
    base = json.loads(await tool.ainvoke({"tabId": 3, "snapshot": True}))["snapshot_id"]
    track = activity.tracks["extension"]
    assert track.tabs[3].sessions["a"].refs == {"ref_1"}
    if change == "revoke":
        store.manage("a", key, store.generation("a", key), "revoke")
        store.decide("a", pending(store, keys=(key,)), "session")
    elif change == "handoff":
        track.handoff("a", 3, True)
        track.handoff("a", 3, False)
    else:
        track.signal(track.generation, 3, 1, "navigation")
    assert not read_snapshot._lookup(base, "a", "browser_read_page")
    assert track.tabs[3].sessions["a"].stale
    assert json.loads(await tool.ainvoke({"tabId": 3, "since": base}))["mode"] == "reset"
    assert not track.tabs[3].sessions["a"].stale


async def test_extension_dequeue_after_revoke(browser, monkeypatch):
    import asyncio
    import json
    from ginno_runtime.browser import relay

    state = relay.RelayState()
    monkeypatch.setattr(relay, "_state", state)
    monkeypatch.setattr(relay, "_report_status", Mock())
    monkeypatch.setattr(relay, "_push_tab_scope", AsyncMock())
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    started = asyncio.Event()

    async def receive():
        started.set()
        return await incoming.get()

    async def send(raw):
        await outgoing.put(json.loads(raw))

    state_ws = SimpleNamespace(accept=AsyncMock(), receive_text=receive, send_text=send)
    browser.relay.ws = state_ws
    endpoint = asyncio.create_task(relay.extension_endpoint(state_ws))
    try:
        await asyncio.wait_for(started.wait(), 2)
        state.capabilities = ["dispatch-check", "tab-identity"]
        store = auth.access()
        key = "extension:chrome1"
        store.decide("a", pending(store, keys=(key,)), "session")
        monkeypatch.setattr(bt, "invoke_tool", relay.invoke_tool)
        call = asyncio.create_task(bt._dispatch("browser_tabs_create", {}, owner="a"))
        frame = await asyncio.wait_for(outgoing.get(), 2)
        assert frame["params"]["dispatchCheck"] is True
        store.manage("a", key, store.generation("a", key), "revoke")
        await incoming.put(json.dumps({"id": frame["id"], "method": "tools/ready"}))
        assert await asyncio.wait_for(outgoing.get(), 2) == {
            "id": frame["id"],
            "method": "tools/dispatch",
            "allow": False,
        }
        assert (await call)[1] == REJECTED
        assert not state._checks and not state._pending
    finally:
        endpoint.cancel()
        state._worker.cancel()
        await asyncio.gather(endpoint, state._worker, return_exceptions=True)


async def test_profile_revoke_before_cdp_send(browser):
    from ginno_runtime.browser.cdp import CDPConnection

    browser.relay.connected = False
    store = auth.access()
    keys = ("profile", "profile|https://example.org")
    store.decide("a", pending(store, keys=keys), "session")
    conn = CDPConnection("mock")
    conn.targets = browser.profile.conn.targets
    conn._ws = SimpleNamespace(send=AsyncMock(side_effect=AssertionError("unexpected send")))
    browser.profile.conn = browser.profile.tabs[3].conn = conn

    async def queued(*args):
        store.manage("a", "profile", store.generation("a", "profile"), "revoke")
        await conn.send("Runtime.evaluate", {"expression": "0"})

    bt._profile_run.side_effect = queued
    result = await bt._dispatch("browser_js", {"tabId": 3, "text": "0"}, owner="a")
    assert result[1] == REJECTED and "CUA_STALE" in result[0]
    bt._profile_run.assert_awaited_once()
    conn._ws.send.assert_not_awaited()


@pytest.mark.parametrize("tool", ["browser_read_page", "browser_js"])
async def test_access_precedes_tool_prompt(browser, monkeypatch, tool):
    from ginno_runtime import graph
    from ginno_runtime import cua_wait

    monkeypatch.setattr(cua_wait, "waiting", {})

    args = {"tabId": 3}
    if tool == "browser_js":
        args["text"] = "1"
    call = dict(id="pending", name=tool, args=args)
    state = dict(pending_tool_calls=[call], messages=[])
    cfg = {"configurable": {"thread_id": "a", "agent_id": "dev"}}
    ask = SimpleNamespace(decision="ask", args=args, injection=None)
    monkeypatch.setattr(graph, "evaluate_tool_call", AsyncMock(return_value=ask))
    prompt = Mock(return_value={"decision": "allow"})
    monkeypatch.setattr(graph, "interrupt", prompt)
    permission = graph.permission_node_factory(None, None, [])
    blocked = await permission(state, cfg)
    prompt.assert_not_called()
    assert blocked.goto == "cua_wait"
    wait = cua_wait.waiting["a"]
    assert wait.token == blocked.update["cua_wait_id"] and not browser.sent
    assert not auth.access().view("a")["pending"]
    auth.access()._apply("a", wait.missing, "session")
    wait.granted()
    monkeypatch.setattr(cua_wait, "interrupt", lambda _: {"cua_receipt": wait.receipt})
    parked = await cua_wait.wait_node(blocked.update, cfg)
    assert not browser.sent
    with pytest.raises(auth.Blocked, match="CUA_STALE"):
        await cua_wait.wait_node(blocked.update, cfg)
    assert parked.goto == "permission_wait"
    await graph._permission_wait({**blocked.update, **parked.update}, cfg)
    prompt.assert_called_once()
    from ginno_runtime.api.stream.resume import permission_request_payload
    from ginno_runtime.hooks import prepare

    (value,) = prompt.call_args.args
    assert permission_request_payload(value)["browserResources"] == [
        "extension:chrome1", "extension:chrome1|https://example.org",
    ]
    assert "https://" not in str(value)
    browser.url = "https://example.org/other"
    with prepare.bind("a", None, expected=parked.update["approval_scopes"]["pending"]):
        result = await next(t for t in bt.build_browser_tools("a") if t.name == tool).ainvoke(
            {**call, "type": "tool_call"}
        )
    assert result.artifact.reason == "CUA_STALE"
    assert not browser.sent


async def test_combined_admission_binds_targets_and_only_missing(browser, monkeypatch):
    from ginno_runtime import cua_wait
    from ginno_runtime.hooks import prepare

    monkeypatch.setattr(cua_wait, "waiting", {})
    store = auth.access()
    connection = "extension:chrome1"
    store._apply("a", (connection,), "session")
    calls = [dict(id=str(i), name="browser_navigate", args={"tabId": 3, "url": url})
             for i, url in enumerate(["https://a.test/path", "http://a.test:8000/?secret"])]
    stamp = prepare.authority("a", None)
    await cua_wait.capture("a", calls, {"0": stamp, "1": stamp}, {}, None)
    wait = cua_wait.waiting["a"]
    assert wait.grant.resources == (connection, *wait.missing)
    assert wait.missing == tuple(connection + "|" + site for site in (
        "https://example.org", "https://a.test", "http://a.test:8000"))
    assert "secret" not in str(wait.view())
    await wait.verify()
    store.manage("a", connection, store.generation("a", connection), "revoke")
    with pytest.raises(auth.Stale):
        await wait.verify()
    assert not browser.sent


def test_parked_browser_target_requires_original_peers_but_accepts_new_subscribers(sessions):
    from ginno_runtime.hooks.prepare import browser_target

    peers = server_shared._SESSION_WS["a"]
    original = tuple(peers)
    frame = SimpleNamespace(
        backend="extension", route_revision="", control=None, tab_id=17, current="https://example.org", target="",
        grant=auth.access().snapshot("a", ("profile",)), document=(1,), connection=object(), files=(),
    )
    stamp = browser_target(frame, original_sockets=original)
    peers.append(SimpleNamespace(**vars(original[0])))
    assert browser_target(frame, original_sockets=original) == stamp
    assert browser_target(frame) != stamp
    peers.pop(0)
    assert browser_target(frame, original_sockets=original) != stamp


@pytest.fixture
def browser_routes(sessions, monkeypatch, browser):
    from ginno_runtime.browser import routing
    from ginno_runtime import session_meta

    for sid, row in sessions.items():
        row.update(id=sid, updated=42)
        session_meta._session_meta_upsert("default", row)
    monkeypatch.setattr(auth, "_find_meta", session_meta._find_meta)
    embedded = SimpleNamespace(
        connected=True,
        tabs={},
        conn=SimpleNamespace(
            targets=AsyncMock(return_value=[{"targetId": "cef", "url": "https://example.org/"}])
        ),
        bind_foreground=AsyncMock(return_value=None),
    )
    embedded.tabs[3] = SimpleNamespace(conn=embedded.conn, target_id="cef")
    monkeypatch.setattr(routing, "_embedded", embedded)
    return routing, embedded


def test_browser_preference_local_idle_revision_and_no_grants(browser_routes, monkeypatch):
    from ginno_runtime import session_meta

    routing, _ = browser_routes
    base = "http://127.0.0.1:8787"
    local = TestClient(server.app, base_url=base, client=("127.0.0.1", 3311))
    url = "/api/sessions/a/browser-preferences"
    headers = {"Origin": base, "X-CUA-Session": "a"}
    choice = {
        "backend": "extension",
        "reveal": False,
        "revision": "",
        "background": False,
        "share_login": False,
    }
    assert local.post(url, headers=headers).json()["effective"] == "embedded"
    assert (
        local.post(url, headers={**headers, "X-CUA-Session": "b"}, json=choice).status_code == 403
    )
    assert local.post(url, headers=headers, json={**choice, "allow": True}).status_code == 422
    assert local.post(url, headers=headers, json={**choice, "backend": "bad"}).status_code == 422
    monkeypatch.setitem(server_shared._RUNNING_TURNS, "a", object())
    assert local.post(url, headers=headers, json=choice).status_code == 409
    monkeypatch.delitem(server_shared._RUNNING_TURNS, "a")
    changed = local.post(url, headers=headers, json=choice)
    assert changed.status_code == 200 and changed.json()["effective"] == "extension"
    assert local.post(url, headers=headers, json=choice).status_code == 409
    assert local.post(url, headers=headers).json() == changed.json()
    assert session_meta._find_meta("a")[0]["updated"] == 42
    assert routing.get("b").backend == "auto" and routing.get("b").reveal
    assert not auth.access().sessions and not auth.access().permanent
    monkeypatch.setattr(server_shared, "_SESSION_WS", {})
    assert local.post(url, headers=headers, json=choice).status_code == 403


@pytest.mark.asyncio
async def test_explicit_backend_pins_approvals_and_dispatch(browser_routes, browser):
    from ginno_runtime.browser.dispatch import Guard

    routing, embedded = browser_routes
    initial = routing.update("a", "", "profile", True)
    routing.update("b", "", "extension", True)
    assert routing.selected("a") == "profile" and routing.selected("b") == "extension"
    auth.access().sessions["a"] = {"profile", "profile|https://example.org"}
    auth.access().sessions["b"] = {"extension:chrome1", "extension:chrome1|https://example.org"}
    args = {"tabId": 3}
    frame = await prepare_browser("a", "browser_form_input", args, "profile")
    guard = Guard(frame, args)
    guard()
    for sid in ("a", "b"):
        await bt._dispatch("browser_read_page", dict(args), owner=sid)
    assert bt._profile_run.await_args.args[0] is browser.profile
    bt.invoke_tool.assert_awaited_once()
    embedded.bind_foreground.assert_not_awaited()
    browser.relay.connected = False
    failure = await bt._dispatch("browser_form_input", dict(args), owner="b")
    assert "BROWSER_UNAVAILABLE" in failure[0]
    bt._profile_run.assert_awaited_once()
    current = routing.update("a", initial["revision"], "embedded", True)
    with pytest.raises(auth.Blocked, match="CUA_AUTH_REQUIRED"):
        await prepare_browser("a", "browser_page_text", args, "embedded")
    token, card = next(iter(auth.access().pending.items()))
    assert card.grant.resources == ("embedded", "embedded|https://example.org")
    auth.access().decide("a", token, "session")
    browser.relay.connected = True
    await bt._dispatch("browser_read_page", dict(args), owner="a")
    assert bt._profile_run.await_args.args[0] is embedded
    routing.update("a", current["revision"], "profile", True)
    with pytest.raises(bt.RelayRejected, match="CUA_STALE"):
        guard()
    with pytest.raises(auth.Blocked, match="CUA_STALE"):
        await revalidate_browser(frame, "browser_form_input", args)


@pytest.mark.asyncio
async def test_embedded_disconnect_stays_pinned_and_disabled_does_not_fall_back(
    browser_routes, browser
):
    routing, host = browser_routes
    host.connected = False
    assert routing.selected("a") == "embedded"
    failure = await bt._dispatch("browser_form_input", {"tabId": 3}, owner="a")
    assert "BROWSER_UNAVAILABLE" in failure[0]
    bt._profile_run.assert_not_awaited()
    bt.invoke_tool.assert_not_awaited()
    routing.install_embedded(None)
    assert routing.selected("a") == "extension"
    browser.relay.connected = False
    assert routing.selected("a") == "profile"


def test_browser_selection_blocks_pending_and_direction_is_per_session(browser_routes, monkeypatch):
    routing, _ = browser_routes
    pending(auth.access())
    with pytest.raises(auth.Blocked):
        routing.update("a", "", "profile", True)
    monkeypatch.setitem(bt._handoff_owners, "8", "b")
    with pytest.raises(auth.Blocked):
        routing.update("b", "", "extension", True)


@pytest.mark.asyncio
async def test_handoff_same_tab_number_does_not_cross_backends(monkeypatch):
    import asyncio

    keys = [bt.handoff_key(name, 3) for name in ("extension", "profile", "embedded")]
    events = {k: asyncio.Event() for k in keys}
    assert len(events) == 3
    monkeypatch.setattr(bt, "_handoff_events", events)
    monkeypatch.setattr(bt, "_handoff_owners", dict(zip(keys, ("a", "b", "c"), strict=True)))
    assert bt.release_handoff("chrome-extension")
    assert [event.is_set() for event in events.values()] == [True, False, False]
    assert bt.return_control("b", 3)
    assert not bt.return_control("c", 3)
    assert not bt.release_handoff("embedded:3")
    assert [event.is_set() for event in events.values()] == [True, True, False]


@pytest.mark.asyncio
async def test_pinned_extension_read_never_retries_on_profile(browser_routes, browser):
    routing, _ = browser_routes
    routing.update("a", "", "extension", False)
    auth.access().sessions["a"] = {"extension:chrome1", "profile"}
    bt.invoke_tool.side_effect = bt.RelayError("Extension connection lost")
    with pytest.raises(bt.RelayError, match="Extension connection lost"):
        await bt._dispatch("browser_tabs_context", {}, owner="a")
    bt._profile_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_is_bound_to_session_for_profile_and_extension(browser, monkeypatch):
    import asyncio

    from ginno_runtime.browser import relay

    state = relay.RelayState()
    state.ws = SimpleNamespace(send_text=AsyncMock())
    state._tickets = {
        mid: SimpleNamespace(session=owner) for mid, owner in [(1, "a"), (2, "b"), (3, "a")]
    }
    pending_a, pending_b = (asyncio.get_running_loop().create_future() for _ in range(2))
    state._pending = {1: pending_a, 2: pending_b}
    monkeypatch.setattr(relay, "_state", state)
    a, b = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(bt, "_input_signals", {"a": {a}, "b": {b}})
    stop = next(t for t in bt.build_browser_tools("a") if t.name == "browser_stop")
    await stop.ainvoke({})
    await asyncio.sleep(0)
    assert isinstance(pending_a.exception(), relay.RelayError)
    assert not pending_b.done() and state._pending == {2: pending_b}
    assert a.is_set() and not b.is_set()
    assert state._stop_flags == {3}
    state.ws.send_text.assert_awaited_once()
    assert "tools/cancel" in state.ws.send_text.await_args.args[0]


@pytest.mark.asyncio
async def test_profile_key_loop_cleans_up_even_on_error(monkeypatch):
    from ginno_runtime.browser import activity

    backend = SimpleNamespace(press_key=AsyncMock(side_effect=bt.CDPError("interrupted")))
    monkeypatch.setattr(activity, "current_ticket", lambda: SimpleNamespace(session="a"))
    with pytest.raises(bt.CDPError):
        await bt._profile_run(
            backend, "browser_computer", {"tabId": 3, "action": "key", "text": "x"}
        )
    assert "a" not in bt._input_signals


@pytest.mark.asyncio
async def test_user_control_scope_only_follows_this_native_tab(sessions, monkeypatch):
    from ginno_runtime.browser import embedded, routing

    conn = embedded.PaneConnection(None, None)
    host = embedded.PaneBackend(conn)
    monkeypatch.setattr(routing, "_embedded", host)
    monkeypatch.setattr(bt, "load_browser_config", lambda: BrowserConfig(enabled=True))
    token = "8" * 32
    host.approved_control = ("a", token, 2, 61)
    current = dict(id=2, epoch=61, controlEpoch=61, title="Demo", url="https://example.org/page",
                   continuous=True, controlRequest=token)
    conn.rpc = AsyncMock(return_value=current)
    store = auth.access()
    args = {"tabId": 2}
    frame = await prepare_browser("a", "browser_read_page", args, "embedded")
    assert frame.control == (token, 2, 61) and not store.sessions and not store.permanent
    current.update(epoch=63, url="https://other.example.org/next")
    with pytest.raises(auth.Blocked, match="CUA_STALE"):
        await revalidate_browser(frame, "browser_read_page", args)
    next_frame = await prepare_browser("a", "browser_read_page", args, "embedded")
    assert next_frame.control == frame.control and next_frame.document != frame.document
    with pytest.raises(auth.Blocked, match="CUA_AUTH_REQUIRED"):
        await prepare_browser("b", "browser_read_page", args, "embedded")
    store.permanent["embedded|https://other.example.org"] = "deny"
    with pytest.raises(auth.Blocked, match="CUA_DENIED"):
        await prepare_browser("a", "browser_read_page", args, "embedded")
    del store.permanent["embedded|https://other.example.org"]
    with pytest.raises(auth.Blocked, match="CUA_TARGET_UNKNOWN"):
        await prepare_browser("a", "browser_navigate", {**args, "url":"http://example.org/"}, "embedded")
    current.update(epoch=65, controlEpoch=65)
    with pytest.raises(auth.Blocked, match="CUA_AUTH_REQUIRED"):
        await prepare_browser("a", "browser_read_page", args, "embedded")
    conn.rpc.side_effect = TimeoutError()
    with pytest.raises(auth.Blocked, match="BROWSER_UNAVAILABLE"):
        await prepare_browser("a", "browser_tabs_context", {}, "embedded")


@pytest.mark.asyncio
async def test_preapproved_control_respects_takeover_and_never_replays_timeout(sessions, monkeypatch):
    from ginno_runtime.browser import embedded, routing

    conn = embedded.PaneConnection(None, None)
    conn.rpc = AsyncMock(side_effect=TimeoutError())
    host = embedded.PaneBackend(conn)
    monkeypatch.setattr(routing, "_embedded", host)
    monkeypatch.setattr(bt, "load_browser_config", lambda: BrowserConfig(enabled=True))
    monkeypatch.setattr(server_shared, "_RUNNING_TURNS", {"a": "first", "b": "second"})
    store = auth.access()
    store.sessions["a"] = {"embedded"}
    assert routing.automatic_scope("a") == "connection"
    assert routing.automatic_scope("b") == "manual"
    with pytest.raises(auth.Blocked, match="BROWSER_UNAVAILABLE"):
        await host.acquire_authorized("a", "first", "connection", None)
    assert conn.rpc.await_count == 1 and not host.approved_control
    host.remember_turn("a", "first")
    host.remember_turn("b", "second")
    with pytest.raises(auth.Blocked, match="USER_ACTIVE"):
        await host.acquire_authorized("a", "first", "connection", None)
    assert conn.rpc.await_count == 1
    server_shared._RUNNING_TURNS["a"] = "third"
    store.permanent["embedded"] = "deny"
    assert routing.automatic_scope("a") == "manual"
    with pytest.raises(auth.Blocked, match="CUA_STALE"):
        await host.acquire_authorized("a", "third", "connection", None)
    assert conn.rpc.await_count == 1


def test_auto_control_is_local_session_specific_and_revocable(browser_routes, monkeypatch):
    routing, _ = browser_routes
    base = "http://127.0.0.1:8787"
    local = TestClient(server.app, base_url=base, client=("127.0.0.1", 3001))
    url = "/api/sessions/a/browser-preferences"
    headers = {"Origin": base, "X-CUA-Session":"a"}
    settings = {"revision":"", "backend":"auto", "reveal":True, "share_login":True,
                "background":False, "auto_control":True}
    assert local.post(url, json=settings).status_code == 403
    monkeypatch.setitem(server_shared._RUNNING_TURNS, "a", "in progress")
    assert local.post(url, headers=headers, json=settings).status_code == 409
    monkeypatch.delitem(server_shared._RUNNING_TURNS, "a")
    saved = local.post(url, headers=headers, json=settings).json()
    assert saved["auto_control"] and routing.automatic_scope("a") == "tab"
    assert not routing.describe("b")["auto_control"]
    assert not auth.access().view("b")["resources"]
    assert "auto_control" not in auth._find_meta("a")[0]["browser_preference"]
    assert local.post(url, headers=headers, json=settings).status_code == 409
    assert auth.Access(auth.access().path).state("a", "embedded-auto:a") == "allow"
    settings.update(revision=saved["revision"],auto_control=False)
    assert not local.post(url, headers=headers, json=settings).json()["auto_control"]
    assert routing.automatic_scope("a") == "manual"
