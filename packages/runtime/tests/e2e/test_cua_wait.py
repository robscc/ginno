"""Real session graph, isolated store and synthetic extension only."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import WSConversation, script, script_tool_call
from fastapi.testclient import TestClient

from ginno_runtime import cua_access, cua_wait, jsonx, server, server_shared
from ginno_runtime.browser import access
from ginno_runtime.tools import browser_tools as bt

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize(
    "scenario",
    [
        "allow",
        "session",
        "deny",
        "expired",
        "switch",
        "disconnect",
        "ask",
        "double",
        "revoke",
        "close",
        "cancel",
        "stop",
        "navigate",
        "busy",
    ],
)
def test_browser_wait(client, create_session, monkeypatch, isolated_home, scenario):
    settings = isolated_home / "settings.json"
    data = jsonx.loads(settings.read_text())
    data.update(
        bypass_permissions=scenario not in ("ask", "revoke"),
        browser={"enabled": True, "fallback_profile_mode": "off"},
        permissions={"allow": ["use_skill"], "ask": ["browser_read_page"], "deny": []},
    )
    settings.write_text(jsonx.dumps(data))
    relay = SimpleNamespace(
        ws=object(),
        connected=True,
        browser_client_id="test",
        capabilities=["tab-identity", "dispatch-check"],
    )
    probe = AsyncMock(
        return_value={"tabId": 3, "revision": 1, "url": "https://example.test:8443/private"}
    )
    invoke = AsyncMock(return_value={"content": [{"type": "text", "text": "ok"}]})
    monkeypatch.setattr(bt, "relay_state", lambda: relay)
    monkeypatch.setattr(bt, "invoke_tool", invoke)
    monkeypatch.setattr(access, "tab_identity", probe)
    monkeypatch.setattr(cua_wait, "waiting", {})
    call = script_tool_call("browser_read_page", {"tabId": 3}, "read")
    if scenario == "navigate":
        call = script_tool_call(
            "browser_navigate", {"tabId": 3, "url": "https://target.test:9001/private"}, "navigate"
        )
    sid = create_session(
        [
            script(tool_calls=[script_tool_call("use_skill", {"name": "browser"}, "skill")]),
            script(tool_calls=[call]),
            script(text="done"),
        ]
    )
    base = "http://127.0.0.1:8787"
    local = TestClient(
        server.app,
        base_url=base,
        client=("127.0.0.1", 3001),
        headers={"Host": "127.0.0.1:8787", "Origin": base, "X-Cua-Session": sid},
    )
    local.portal = client.portal
    url = f"/api/sessions/{sid}/cua-access/"
    with WSConversation(local, sid) as conv:
        conv.invoke("read")
        first = conv.recv_until("permission.request", "error", "message.end")
        assert "cuaWaitId" in first[-1], [
            (e.get("name"), e.get("content")) for e in first if e["event"] == "tool.end"
        ]
        assert not cua_access.family_running(sid) and not invoke.called
        conv.respond_permission("allow")
        conv.send({"type": "turn_state"})
        assert conv.recv_until("turn.state")[-1]["running"]
        assert cua_wait.parked(sid) and not invoke.called
        view = local.post(url + "list").json()
        assert view["wait_id"] == first[-1]["cuaWaitId"]
        (card,) = view["pending"]
        missing = ["extension:test", "extension:test|https://example.test:8443"]
        if scenario == "navigate":
            missing.append("extension:test|https://target.test:9001")
        assert card["missing"] == missing
        assert "private" not in str(view)
        body = {"decision": "session", "request_id": card["request_id"]}

        def decide():
            return local.post(url + "decide", json=body)

        if scenario == "busy":
            with monkeypatch.context() as patch:
                patch.setitem(cua_access._parents, "child", sid)
                for active in ("child", sid):
                    patch.setitem(server_shared._RUNNING_TURNS, active, "busy")
                    assert decide().status_code == 409
                    assert not invoke.called and not cua_access.access().sessions
                    server_shared._RUNNING_TURNS.pop(active)
        if scenario == "close":
            conv.ws.close()
            import time

            for _ in range(100):
                if not cua_wait.parked(sid):
                    break
                time.sleep(0.01)
            assert not cua_wait.parked(sid) and decide().status_code in (403, 409)
            assert not invoke.called
            return
        if scenario == "stop":
            conv.send({"type": "stop"})
            assert conv.recv_until("turn.stopped", "error")[-1]["event"] == "turn.stopped"
            assert decide().status_code == 409 and not invoke.called
            return
        if scenario == "double":
            import asyncio
            from concurrent.futures import ThreadPoolExecutor

            barrier = asyncio.Barrier(2)

            async def simultaneous(tid):
                if not barrier.broken and not cua_access.access().sessions:
                    await asyncio.wait_for(barrier.wait(), 3)
                return probe.return_value

            probe.side_effect = simultaneous
            with ThreadPoolExecutor(2) as executor:
                results = list(executor.map(lambda _: decide().status_code, range(2)))
            assert sorted(results) == [200, 409]
            assert conv.recv_until("message.end", "error")[-1]["event"] == "message.end"
            assert invoke.await_count == 1
            return
        if scenario == "expired":
            cua_wait.waiting[sid].deadline = 0
            assert decide().status_code == 409
            body["decision"] = "recheck"
            new = decide().json()["pending"][0]
            assert new["request_id"] != card["request_id"] and not invoke.called
            body.update(decision="session", request_id=new["request_id"])
        if scenario == "switch":
            probe.return_value["revision"] += 1
        if scenario == "disconnect":
            relay.ws = object()
        if scenario in ("deny", "allow", "cancel"):
            body["decision"] = scenario
        result = decide()
        assert result.status_code == (409 if scenario in ("switch", "disconnect") else 200), (
            result.text
        )
        if scenario in ("deny", "switch", "disconnect", "cancel"):
            assert conv.recv_until("turn.stopped", "error")[-1]["event"] == "turn.stopped"
            assert not invoke.called and not cua_access.access().sessions
            return
        if scenario in ("ask", "revoke"):
            approval = conv.recv_until("permission.request", "error", "message.end")[-1]
            assert approval.get("browserResources") == card["missing"] and not invoke.called, (
                approval
            )
            if scenario == "revoke":
                row = result.json()["resources"][0]
                change = {k: row[k] for k in ("generation", "resource")}
                assert (
                    local.post(url + "manage", json={**change, "decision": "revoke"}).status_code
                    == 200
                )
            conv.respond_permission("allow")
        rest = conv.recv_until("message.end", "error")
        assert rest[-1]["event"] == "message.end", rest
        assert invoke.await_count == (0 if scenario == "revoke" else 1), rest
        assert decide().status_code == 409
        assert not server_shared._PENDING_KIND.get(sid)


@pytest.mark.parametrize(
    "scenario",
    [
        "allow",
        "cancel",
        "forged",
        "wrong-tab",
        "manual",
        "deny",
        "connection",
        "auto",
        "background",
        "existing",
        "legacy-int",
    ],
)
def test_embedded_control_question(client, create_session, monkeypatch, isolated_home, scenario):
    """No browser command or setting can confirm a parked request on its own."""
    from ginno_runtime.browser import embedded, routing
    from ginno_runtime.browser.cdp import CDPError

    settings = isolated_home / "settings.json"
    data = jsonx.loads(settings.read_text())
    data.update(
        bypass_permissions=False,
        browser={"enabled": True, "fallback_profile_mode": "off"},
        permissions={"allow": ["use_skill", "browser_tabs_context"], "ask": [], "deny": []},
    )
    settings.write_text(jsonx.dumps(data))
    sid = create_session(
        [
            script(tool_calls=[script_tool_call("use_skill", {"name": "browser"}, "skill")]),
            script(tool_calls=[script_tool_call("browser_tabs_context", {}, "tabs")]),
            script(text="done"),
        ]
    )
    conn = embedded.PaneConnection(None, None)
    conn.rpc = AsyncMock(side_effect=CDPError("control changed"))
    host = embedded.PaneBackend(conn)
    host.tabs_context = AsyncMock(wraps=host.tabs_context)
    monkeypatch.setattr(routing, "_embedded", host)
    monkeypatch.setattr(cua_wait, "waiting", {})
    base = "http://127.0.0.1:8787"
    local = TestClient(
        server.app,
        base_url=base,
        client=("127.0.0.1", 3001),
        headers={"Host": "127.0.0.1:8787", "Origin": base, "X-Cua-Session": sid},
    )
    local.portal = client.portal
    url = f"/api/sessions/{sid}/cua-access/"
    with WSConversation(local, sid) as conv:
        automatic = scenario in ("auto", "existing", "background")
        if automatic:
            if scenario == "existing":
                cua_access.access().sessions[sid] = {"embedded"}
            else:
                res = local.post(
                    f"/api/sessions/{sid}/browser-preferences",
                    json={
                        "revision": "",
                        "reveal": True,
                        "backend": "auto",
                        "share_login": True,
                        "background": scenario == "background",
                        "auto_control": True,
                    },
                )
                assert res.status_code == 200 and res.json()["auto_control"]
            attempts = []
            tab = {}

            async def peer(key, **kw):
                assert key == sid
                if "acquire" in kw:
                    attempts.append(kw)
                    if len(attempts) == 1:
                        if scenario == "background":
                            return {"state": "loading", "viewGeneration": 37}
                        return "opening"
                    tab.update(
                        id=2,
                        epoch=14,
                        title="Synthetic",
                        url="https://example.org/",
                        continuous=True,
                        controlRequest=kw["acquire"]["request"],
                        controlEpoch=14,
                    )
                    return "acquired"
                if not tab:
                    raise CDPError("no tab yet")
                return tab

            conn.rpc.side_effect = peer
        conv.invoke("Which browser tab?")
        events = conv.recv_until("permission.request", "error", "message.end")
        if automatic:
            assert events[-1]["event"] == "message.end" and not cua_wait.parked(sid), events
            assert host.tabs_context.await_count == 1 and len(attempts) == 2, events
            assert bool(host.approved_control) == (scenario in ("auto", "background"))
            assert all(item["backgroundStart"] == (scenario == "background") for item in attempts)
            if scenario == "background":
                assert attempts[-1]["viewGeneration"] == 37
            assert not local.post(url + "list").json()["pending"]
            return
        assert events[-1].get("cuaWaitId"), [
            (e["event"], e.get("name"), e.get("content")) for e in events
        ]
        view = local.post(url + "list").json()
        (card,) = view["pending"]
        assert card["takeover"] and not card["missing"] and not host.tabs_context.called
        assert not host.approved_control
        rid = card["request_id"]
        body = {"decision": "takeover", "request_id": rid}
        assert local.post(url + "decide", json=dict(body, decision="allow")).status_code == 409
        assert not host.approved_control and cua_wait.parked(sid)
        if scenario == "cancel":
            body["decision"] = "cancel"
        elif scenario == "connection":
            monkeypatch.setattr(
                routing, "_embedded", embedded.PaneBackend(embedded.PaneConnection(None, None))
            )
        if scenario != "forged":
            conn.rpc.side_effect = None
            conn.rpc.return_value = dict(
                id=2,
                epoch=17,
                title="Test",
                url="https://example.org/private",
                # Legacy Objective-C boxed a logical AND as 1, never as JSON true.
                continuous=1 if scenario == "legacy-int" else scenario != "manual",
                controlRequest="e" * 32 if scenario == "wrong-tab" else rid,
                controlEpoch=17,
            )
        if scenario == "deny":
            cua_access.access().permanent["embedded"] = "deny"
        response = local.post(url + "decide", json=body)
        if scenario == "forged":
            # Missing native evidence cannot grant access or silently stop a pending turn.
            assert response.status_code == 200 and cua_wait.parked(sid)
            fresh = response.json()["pending"][0]["request_id"]
            assert fresh != rid and not host.approved_control and not host.tabs_context.called
            assert local.post(url + "decide", json=body).status_code == 409
            assert (
                local.post(
                    url + "decide", json={"decision": "cancel", "request_id": fresh}
                ).status_code
                == 200
            )
            assert conv.recv_until("turn.stopped", "error")[-1]["event"] == "turn.stopped"
            return
        assert response.status_code == (200 if scenario in ("allow", "cancel") else 409), (
            response.text
        )
        if scenario == "allow":
            rest = conv.recv_until("message.end", "error")
            assert rest[-1]["event"] == "message.end", rest
            assert host.tabs_context.await_count == 1, rest
            assert host.approved_control == (sid, rid, 2, 17)
        else:
            assert conv.recv_until("turn.stopped", "error")[-1]["event"] == "turn.stopped"
            assert host.approved_control is None and not host.tabs_context.called
        assert not cua_access.access().sessions
        assert "embedded" not in cua_access.access().permanent or scenario == "deny"
        assert local.post(url + "decide", json=body).status_code == 409
