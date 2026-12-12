"""桌面内置的同步接口（/api/sync）：本机界面与命令行共用的入口。

远端能碰到的只有 session_sync 自己的 mTLS 监听；这里全部是本机 8787。
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from ginno_runtime import server
from ginno_runtime.session_sync import service

pytestmark = pytest.mark.api

IP = "100.64.0.5"


@pytest.fixture
def tailnet(monkeypatch):
    from ginno_runtime.api import sync as api

    monkeypatch.setattr(api, "tailscale_ipv4", lambda *a, **k: IP)
    monkeypatch.setattr(api, "locate_session", api.locate_session)  # keep real lookup


def test_status_identifies_the_home_and_is_not_listening_by_default(client, isolated_home, tailnet):
    body = client.get("/api/sync/status").json()
    assert body["ok"] and body["listening"] is False and body["ip"] is None
    assert body["home_tag"] == service.home_tag() and body["tailscale_ip"] == IP
    assert body["device"]["name"] and "cert_pem" not in body["device"]
    assert body["peers"] == [] and body["inbox"] == {"pending": 0, "total": 0}
    assert body["auto_start"] is False and body["auto_accept"] is False
    assert client.get("/api/sync/inbox").json()["offers"] == []


def test_export_import_and_follow_across_any_project(client, seeded_session, capsys, tailnet):
    """The desktop finds a session wherever it lives (not just 'default'),
    exports it, imports a copy, and a later follow updates that copy."""
    from ginno_runtime.checkpointer import FileCheckpointer

    slug, sid = seeded_session
    assert slug != "default"  # proves project lookup, not a hard-coded slug
    rows = client.get("/api/sync/sessions").json()["sessions"]
    assert [r["id"] for r in rows] == [sid] and rows[0]["project"] == slug

    payload = client.post("/api/sync/export", json={"session_id": sid}).json()["payload"]
    assert payload["manifest"]["messages"]
    assert client.post("/api/sync/export", json={"session_id": "nope"}).status_code == 404

    first = client.post("/api/sync/import", json={"payload": payload}).json()["result"]
    copy = first["session_id"]
    assert first["updated"] is False and copy != sid

    async def texts(session_id):
        tup = await FileCheckpointer(slug).aget_tuple({"configurable": {"thread_id": session_id}})
        return [str(m.content) for m in (tup.checkpoint.get("channel_values") or {}).get("messages") or []]

    assert "API-MARKER-77" in "".join(asyncio.run(texts(copy)))
    follow = client.post("/api/sync/export", json={"session_id": sid, "follow": True}).json()["payload"]
    assert follow["mode"] == "follow"
    # Nothing new yet: the follow is a no-op on the same copy (not a second one).
    again = client.post("/api/sync/import", json={"payload": follow}).json()["result"]
    assert again["session_id"] == copy and again["updated"] is True and again["messages"] == 0
    assert len(client.get("/api/sync/sessions").json()["sessions"]) == 2

    bad = dict(payload)
    bad["checksum"] = "sha256:" + "0" * 64
    r = client.post("/api/sync/import", json={"payload": bad})
    assert r.status_code == 422 and r.json()["error"] == "BAD_SNAPSHOT"


def test_send_and_pull_need_a_paired_peer_and_inbox_errors_are_structured(client, isolated_home, tailnet):
    for route, body in (("/api/sync/send", {"session_id": "x", "to": "nobody"}),
                        ("/api/sync/pull", {"peer": "nobody", "session_id": "x"})):
        r = client.post(route, json=body)
        assert r.status_code == 404 and r.json()["error"] == "UNKNOWN_PEER", r.text
    r = client.post("/api/sync/inbox/ffff/accept")
    assert r.status_code == 404 and r.json()["error"] == "NOT_FOUND"
    assert client.post("/api/sync/inbox/ffff/reject").status_code == 404
    assert client.post("/api/sync/auto-accept", json={"enabled": True}).json()["auto_accept"] is True
    assert client.get("/api/sync/status").json()["auto_accept"] is True
    assert client.post("/api/sync/unpair", json={"device_id": "nope"}).json() == {"ok": True, "removed": False}


def test_listener_and_pairing_need_tailscale_and_the_loop_is_not_blocked(client, isolated_home, monkeypatch):
    from ginno_runtime.api import sync as api

    monkeypatch.setattr(api, "tailscale_ipv4", lambda *a, **k: None)
    for route, body in (("/api/sync/listener", {"enabled": True}), ("/api/sync/pair/invite", None)):
        r = client.post(route, json=body) if body is not None else client.post(route)
        assert r.status_code == 400 and r.json()["error"] == "NO_TAILSCALE", r.text
    # The failed start must not leave "start on launch" set.
    assert client.get("/api/sync/status").json()["auto_start"] is False


def test_listener_runs_inside_the_runtime_and_the_cli_reaches_it(client, isolated_home, monkeypatch):
    from ginno_runtime.api import sync as api

    monkeypatch.setattr(api, "tailscale_ipv4", lambda *a, **k: "127.0.0.1")
    monkeypatch.setenv("GINNO_SYNC_ALLOW_LOOPBACK", "1")
    monkeypatch.setattr(api, "PORT", service.free_port())
    monkeypatch.setattr(service, "sidecar_alive", lambda timeout=1.0: False)
    monkeypatch.setattr(service, "_sidecar_owns_this_home", lambda: False)
    try:
        started = client.post("/api/sync/listener", json={"enabled": True}).json()
        assert started["ok"] and started["ip"] == "127.0.0.1", started
        status = client.get("/api/sync/status").json()
        assert status["listening"] is True and status["auto_start"] is True
        assert status["error"] is None
        # A plain CLI in another thread talks to it through the control socket.
        via_cli = service.control("GET", "/control/status")
        assert via_cli and via_cli["ip"] == "127.0.0.1" and via_cli["port"] == status["port"]
        assert service.control("POST", "/control/auto-accept", {"enabled": True})["auto_accept"] is True
        again = client.post("/api/sync/listener", json={"enabled": True}).json()
        assert again.get("already") is True
    finally:
        client.post("/api/sync/listener", json={"enabled": False})
    assert client.get("/api/sync/status").json()["listening"] is False
    assert client.get("/api/sync/status").json()["auto_start"] is False


def test_cli_never_routes_to_a_runtime_that_owns_another_home(client, isolated_home, monkeypatch):
    """The real desktop app may be running on a developer machine. The CLI
    fallback must refuse it unless it reports the SAME data dir."""
    calls = []

    class Fake:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            calls.append(url)

            class R:
                status_code = 200

                def json(self_inner):
                    return {"home_tag": "somebody-elses-home"}

            return R()

    monkeypatch.setattr(service.httpx, "Client", Fake)
    monkeypatch.setattr(service, "control_socket_path", lambda: isolated_home / "no.sock")
    assert service.control("GET", "/control/status") is None
    assert calls == ["/api/sync/status"]

    calls.clear()

    class Gone(Fake):
        def get(self_inner, url):
            raise service.httpx.ConnectError("refused")

    monkeypatch.setattr(service.httpx, "Client", Gone)
    assert service.control("POST", "/control/inbox/x/accept") is None


def test_autostart_follows_the_saved_flag(isolated_home, monkeypatch):
    started = []

    async def fake_start():
        started.append(1)
        return {"ok": True}

    monkeypatch.setattr(server._sync_api, "start_listener", fake_start)

    async def go():
        server._sync_autostart()
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert started == []  # off by default: nothing listens until the user turns it on

    service.Store().set("auto_start", True)
    asyncio.run(go())
    assert started == [1]


def test_pairing_from_the_panel_returns_the_code_at_once_and_completes(client, isolated_home, monkeypatch):
    """The panel's flow: POST invite → code right away → the other side joins
    → the next status shows it under paired devices. The invite handler must
    not block the loop it starts the pairing listener on (it used to)."""
    import time as _time

    from ginno_runtime.api import sync as api
    from ginno_runtime.session_sync.identity import load_identity
    from ginno_runtime.session_sync.store import Store

    monkeypatch.setattr(api, "tailscale_ipv4", lambda *a, **k: "127.0.0.1")
    monkeypatch.setenv("GINNO_SYNC_ALLOW_LOOPBACK", "1")
    monkeypatch.setattr(api, "PORT", service.free_port())
    monkeypatch.setattr(service, "sidecar_alive", lambda timeout=1.0: False)
    monkeypatch.setattr(service, "_sidecar_owns_this_home", lambda: False)

    t0 = _time.time()
    r = client.post("/api/sync/pair/invite")
    assert _time.time() - t0 < 5, "the invite call must return as soon as the code exists"
    pairing = r.json()["pairing"]
    assert r.status_code == 200 and pairing["active"] and len(pairing["code"]) > 80
    assert 0 < pairing["expires_in_s"] <= 300
    again = client.post("/api/sync/pair/invite").json()["pairing"]
    assert again["code"] == pairing["code"]  # one pending invite, not two

    other_home = isolated_home.parent / (isolated_home.name + "-other")
    other_home.mkdir()
    monkeypatch.setenv("GINNO_HOME", str(other_home))
    other = load_identity()
    other_store = Store()
    service.join(pairing["code"], my_ip="127.0.0.1", identity=other, store=other_store)
    monkeypatch.setenv("GINNO_HOME", str(isolated_home))

    deadline = _time.time() + 10
    names = []
    while _time.time() < deadline:
        status = client.get("/api/sync/status").json()
        names = [p["name"] for p in status["peers"]]
        if names:
            break
    assert names == [other.name]
    deadline = _time.time() + 10  # the pairing task winds down right after the join
    while _time.time() < deadline and client.get("/api/sync/status").json()["pairing"]["active"]:
        time.sleep(0.05)
    final = client.get("/api/sync/status").json()
    assert final["pairing"]["active"] is False and final["pairing"]["code"] == ""
    assert final["pairing"]["error"] is None
    assert final["pairing"]["result"]["name"] == other.name
    assert "cert_pem" not in final["pairing"]["result"]  # never hand the peer's certificate to the page
    assert "cert_pem" not in client.get("/api/sync/status").json()["peers"][0]


# --------------------------------------------------------------------------- #
# read-only mirrors: enforced on the server, at the choke points
# --------------------------------------------------------------------------- #
def _texts(slug: str, session_id: str) -> list[str]:
    from ginno_runtime.checkpointer import FileCheckpointer

    async def go():
        tup = await FileCheckpointer(slug).aget_tuple({"configurable": {"thread_id": session_id}})
        return [str(m.content) for m in (tup.checkpoint.get("channel_values") or {}).get("messages") or []]

    return asyncio.run(go())


def _dump(events: list[dict]) -> str:
    return json.dumps(events, ensure_ascii=False)


def test_readonly_mirror_refuses_turns_and_history_rewrites_but_forks_are_editable(
        client, seeded_session, ws_conv, patch_build_model, capsys):
    from conftest import as_fake_model

    from ginno_runtime.testing.fake_model import script

    slug, sid = seeded_session
    payload = client.post("/api/sync/export", json={"session_id": sid, "mirror": True}).json()["payload"]
    assert payload["mode"] == "follow" and payload["access"] == "readonly"
    mirror = client.post("/api/sync/import", json={"payload": payload}).json()["result"]
    mid = mirror["session_id"]
    assert mirror["readonly"] is True
    assert client.get(f"/api/sessions/{mid}").json()["sync_readonly"] is True
    assert "sync_readonly" not in client.get(f"/api/sessions/{sid}").json()  # the source is untouched
    before = _texts(slug, mid)

    # A turn from the UI: refused with a visible reason, and the composer is
    # unlocked again (message.end follows the notice).
    with ws_conv(mid) as conv:
        conv.invoke("我想在镜像上继续")
        events = conv.recv_until("message.end", "error")
    notices = [e for e in events if e.get("event") == "notice"]
    assert notices and "sync_readonly_rejected" in _dump(notices), _dump(events)[:600]
    assert any("/fork" in str((n.get("data") or n).get("message", "")) for n in notices)
    assert events[-1]["event"] == "message.end"
    assert _texts(slug, mid) == before

    # History-rewriting commands are refused through the same real path.
    for command in ("/compact", "/clear"):
        with ws_conv(mid) as conv:
            conv.invoke(command)
            # /compact answers in two steps ("started", then the outcome); keep
            # reading until the outcome names the reason.
            events = []
            for _ in range(40):
                events.append(conv.recv())
                if "只读副本" in _dump(events) or "read-only copy" in _dump(events):
                    break
        assert "只读副本" in _dump(events) or "read-only copy" in _dump(events), (command, _dump(events)[:600])
        assert not any(e.get("event") == "context.compacted" for e in events), command  # nothing ran
        assert _texts(slug, mid) == before, command

    # Working on it = fork: a new session with no sync marker, where a turn runs.
    fork = client.post(f"/api/sessions/{mid}/fork").json()
    fid = fork["new_id"]
    assert "sync_readonly" not in client.get(f"/api/sessions/{fid}").json()
    fork_before = _texts(slug, fid)  # the fork carries the mirror's history…
    # …and here a turn really runs: one user line and one assistant reply land.
    # (Several scripted replies: auxiliary calls such as title generation may
    # consume some of them first.)
    patch_build_model(as_fake_model([script(text="分叉之后可以继续")] * 8))
    with ws_conv(fid) as conv:
        conv.invoke("接着做")
        events = conv.recv_until("message.end", "error")
        assert not [e for e in events if e.get("event") == "notice" and "sync_readonly" in _dump([e])]
    after = _texts(slug, fid)
    assert len(after) >= len(fork_before) + 2 and "接着做" in after[len(fork_before)]
    assert _texts(slug, mid) == before  # the mirror itself never changed


def test_readonly_is_never_forced_onto_a_copy_the_receiver_already_uses(client, seeded_session, capsys):
    """The rule behind the flag: a mirror is fine for a NEW copy; demoting an
    existing copy needs the receiver's own accept. Auto-accept (explicit=False)
    imports the new messages and leaves the copy editable."""
    slug, sid = seeded_session
    plain = client.post("/api/sync/export", json={"session_id": sid}).json()["payload"]
    copy = client.post("/api/sync/import", json={"payload": plain}).json()["result"]
    assert copy["readonly"] is False

    state = service.State()
    mirror = client.post("/api/sync/export", json={"session_id": sid, "mirror": True}).json()["payload"]
    silent = asyncio.run(service._import(state, mirror, "peer", explicit=False))
    assert silent["session_id"] == copy["session_id"] and silent["readonly"] is False
    by_hand = asyncio.run(service._import(state, mirror, "peer", explicit=True))
    assert by_hand["session_id"] == copy["session_id"] and by_hand["readonly"] is True
    assert client.get(f"/api/sessions/{copy['session_id']}").json()["sync_readonly"] is True

    # A brand-new copy under auto-accept IS a mirror from the start.
    other = client.post(f"/api/sessions/{sid}/fork").json()["new_id"]
    mirror2 = client.post("/api/sync/export", json={"session_id": other, "mirror": True}).json()["payload"]
    fresh = asyncio.run(service._import(state, mirror2, "peer", explicit=False))
    assert fresh["session_id"] not in (copy["session_id"], other) and fresh["readonly"] is True


def test_authority_lookup_is_a_pure_index_read(client, isolated_home):
    from ginno_runtime.session_meta import _session_meta_upsert
    from ginno_runtime.session_sync import authority

    assert authority.readonly_reason("") is None
    assert authority.readonly_reason("no-such-session") is None
    for sid, imp in (("plain", None), ("ro", {"readonly": True, "source_session": "x"}),
                     ("off", {"readonly": False}), ("junk", {"readonly": "no"})):
        _session_meta_upsert("default", {"id": sid, "title": sid, "project_slug": "default",
                                         **({"sync_import": imp} if imp else {})})
    assert authority.readonly_reason("ro") == "sync_readonly"
    for sid in ("plain", "off", "junk"):
        assert authority.readonly_reason(sid) is None
    assert authority.is_readonly_meta(None) is False and authority.is_readonly_meta({"sync_import": "x"}) is False
    assert "/fork" in authority.READONLY_EN and "/fork" in authority.READONLY_ZH
