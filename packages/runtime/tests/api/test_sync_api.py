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


def test_status_identifies_the_home_and_is_not_listening_by_default(client, isolated_home, monkeypatch):
    from ginno_runtime.api import sync as api

    # /status must never spawn the tailscale probe (CLI control detection and
    # pairing polling both hit it); a failing probe proves it is not called.
    def no_probe(*a, **k):
        raise AssertionError("/api/sync/status must not probe Tailscale")

    monkeypatch.setattr(api, "tailscale_ipv4", no_probe)
    body = client.get("/api/sync/status").json()
    assert body["ok"] and body["listening"] is False and body["ip"] is None
    assert body["home_tag"] == service.home_tag() and body["tailscale_ip"] is None
    assert body["device"]["name"] and "cert_pem" not in body["device"]
    assert body["peers"] == [] and body["inbox"] == {"pending": 0, "total": 0}
    assert body["auto_start"] is False and body["auto_accept"] is False
    assert client.get("/api/sync/inbox").json()["offers"] == []


def test_address_endpoint_probes_tailscale_on_demand(client, isolated_home, tailnet, monkeypatch):
    from ginno_runtime.api import sync as api

    assert client.get("/api/sync/address").json() == {"ok": True, "tailscale_ip": IP}
    monkeypatch.setattr(api, "tailscale_ipv4", lambda *a, **k: None)
    assert client.get("/api/sync/address").json() == {"ok": True, "tailscale_ip": None}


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
        assert status["tailscale_ip"] == "127.0.0.1"  # known from the listener, no probe needed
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


# --------------------------------------------------------------------------- #
# execution rights: handoff record, guard, reconcile
# --------------------------------------------------------------------------- #
def test_a_handed_off_session_is_read_only_here_and_names_its_holder(client, seeded_session, ws_conv, capsys):
    slug, sid = seeded_session
    before = _texts(slug, sid)

    # Refuse while a turn is running: rights never move under a live turn.
    r = client.post("/api/sync/authority", json={"session_id": sid, "writable": False, "epoch": 7})
    assert r.status_code == 200 and r.json()["epoch"] == 7 and r.json()["writable"] is False
    got = client.get(f"/api/sessions/{sid}").json()
    assert got["sync_readonly"] is True and not got.get("sync_readonly_holder")  # no holder named yet
    r = client.post("/api/sync/authority", json={"session_id": sid, "writable": False, "epoch": 2,
                                                 "holder": "linux-box", "holder_id": "d1"})
    # Yielding never goes backwards: the epoch stays at 7, the holder is named.
    assert r.json()["epoch"] == 7
    assert client.get(f"/api/sessions/{sid}").json()["sync_readonly_holder"] == "linux-box"

    with ws_conv(sid) as conv:
        conv.invoke("这里还想说话")
        events = conv.recv_until("message.end", "error")
    notices = [e for e in events if e.get("event") == "notice"]
    # Typing here now means "run it over there". The holder on record is not a
    # paired device in this test, so the attempt stops with the reason — and
    # tells the user how to take the conversation back.
    assert notices and notices[0]["kind"] == "error" and notices[0]["i18n_key"] == "stream.sync_remote_failed"
    assert "linux-box" in client.get(f"/api/sessions/{sid}").json()["sync_readonly_holder"]
    assert "ginno sync reclaim" in notices[0]["message"]
    assert events[-1]["event"] == "message.end"
    assert _texts(slug, sid) == before

    # Taking it back raises the epoch and lifts the lock.
    r = client.post("/api/sync/authority", json={"session_id": sid, "writable": True, "epoch": 1})
    assert r.json()["epoch"] == 8 and r.json()["writable"] is True
    assert "sync_readonly" not in client.get(f"/api/sessions/{sid}").json()
    assert client.post("/api/sync/authority", json={"session_id": "nope", "writable": True}).status_code == 404


def test_after_send_folds_the_peers_table_and_yields_on_an_accepted_handoff(client, seeded_session, capsys):
    from ginno_runtime.session_sync import authority

    slug, sid = seeded_session
    state = service.State()
    lineage = f"{state.identity.device_id}/{sid}"
    peer = {"name": "linux-box", "device_id": "d-peer"}

    # Pending: nothing changes for us, whatever the peer's table says.
    service.after_send(state, sid, peer, {"state": "pending", "result": None, "authority": []})
    assert authority.readonly_reason(sid) is None

    # A peer that claims a NEWER epoch than ours demotes us even without a handoff.
    service.set_local_authority(sid, writable=True, epoch=1, my_device_id=state.identity.device_id)
    demoted = service.after_send(state, sid, peer, {
        "state": "pending", "result": None,
        "authority": [{"lineage": lineage, "writable": True, "epoch": 5, "device_id": "d-peer",
                       "device": "linux-box"}]})
    assert [d["lineage"] for d in demoted["demoted"]] == [lineage]
    assert authority.readonly_reason(sid) == "sync_handoff"

    # An accepted handoff is recorded through the writer we were given (the
    # listener owns the data dir when one is running).
    service.set_local_authority(sid, writable=True, epoch=9, my_device_id=state.identity.device_id)
    seen = []
    out = service.after_send(state, sid, peer, {
        "state": "accepted", "authority": [],
        "result": {"session_id": "x", "handoff": {"writable": True, "epoch": 10, "lineage": lineage}}},
        yield_right=seen.append)
    assert out["handed_off"] is True and out["holder"] == "linux-box" and seen == [10]
    assert authority.readonly_reason(sid) is None  # the writer decides, after_send did not touch it

    # Junk in a table is ignored, never a crash.
    assert service.after_send(state, sid, peer, {"state": "rejected", "authority": "garbage"})["demoted"] == []
    assert authority.reconcile([None, 3, {"lineage": lineage, "writable": True, "epoch": "9"},
                                {"writable": True, "epoch": True}], "me") == []


# --------------------------------------------------------------------------- #
# remote continue: typing on the device that handed the conversation off
# --------------------------------------------------------------------------- #
def _mark(slug, sid, *, writable, holder_id=""):
    from ginno_runtime.session_sync import authority

    authority.set_authority(slug, sid, lineage=f"peer/{sid}", writable=writable, epoch=3, holder="linux-box",
                            holder_id=holder_id, synced=2)


def test_typing_on_a_handed_off_session_reaches_the_holder_and_replays_its_events(
        client, seeded_session, ws_conv, monkeypatch, capsys):
    slug, sid = seeded_session
    _mark(slug, sid, writable=False, holder_id="d-peer")
    seen = {}

    def fake_continue(state, session_id, prompt, *, turn_id=""):
        seen.update(state=session_id, prompt=prompt, turn_id=turn_id)
        return {"ok": True, "outcome": "completed", "session_id": "B-SID", "events": [
            {"event": "turn.start", "frame_session": "B-SID", "turn_id": "B-TURN", "agent_id": "dev"},
            {"event": "token.delta", "frame_session": "B-SID", "turn_id": "B-TURN", "text": "对方执行的回答"},
            {"event": "message.end", "frame_session": "B-SID", "turn_id": "B-TURN"},
        ], "interrupted": [], "text": "对方执行的回答", "holder": "linux-box", "synced": "ok"}

    from ginno_runtime.session_sync import remote

    monkeypatch.setattr(remote, "continue_on_holder", fake_continue)

    with ws_conv(sid) as conv:
        conv.invoke("从交出方发一句")
        events = conv.recv_until("message.end", "error")
    assert seen["prompt"] == "从交出方发一句" and seen["turn_id"] == events[0]["turn_id"]
    kinds = [e["event"] for e in events]
    assert kinds[0] == "turn.start" and kinds[-1] == "message.end" and "token.delta" in kinds
    # Every frame is OURS: the page drops frames naming another session.
    assert {e["frame_session"] for e in events} == {sid}
    assert {e["turn_id"] for e in events} == {events[0]["turn_id"]}
    assert not [e for e in events if e["event"] == "notice"], events  # no refusal mixed in


def test_remote_continue_failures_always_end_the_turn_and_never_run_here(client, seeded_session, ws_conv,
                                                                         monkeypatch, capsys):
    from ginno_runtime.session_sync import remote
    from ginno_runtime.session_sync.service import SyncError

    slug, sid = seeded_session
    _mark(slug, sid, writable=False, holder_id="d-peer")
    before = _texts(slug, sid)

    def offline(*a, **k):
        raise SyncError(502, "PEER_UNREACHABLE", "对方设备没有响应")

    monkeypatch.setattr(remote, "continue_on_holder", offline)
    with ws_conv(sid) as conv:
        conv.invoke("对方不在时发一句")
        events = conv.recv_until("message.end", "error")
    notices = [e for e in events if e["event"] == "notice"]
    assert notices and notices[0]["kind"] == "error" and "没有响应" in notices[0]["message"]
    assert events[-1]["event"] == "message.end"  # the composer unlocks
    assert _texts(slug, sid) == before  # nothing ran here

    # A turn waiting for a confirmation over there says so instead of leaving
    # a question card nobody can answer here.
    monkeypatch.setattr(remote, "continue_on_holder", lambda *a, **k: {
        "ok": True, "events": [{"event": "user.question", "frame_session": "B", "turn_id": "T"},
                               {"event": "message.end", "frame_session": "B", "turn_id": "T"}],
        "interrupted": ["user.question"], "text": ""})
    with ws_conv(sid) as conv:
        conv.invoke("会停在确认步骤的一句")
        events = conv.recv_until("message.end", "error")
    assert any(e["event"] == "notice" and "sync_remote_interrupt" in _dump([e]) for e in events)
    assert _texts(slug, sid) == before


def test_attachments_on_a_handed_off_session_are_refused_not_stripped(client, seeded_session, ws_conv, capsys):
    slug, sid = seeded_session
    _mark(slug, sid, writable=False, holder_id="d-peer")
    before = _texts(slug, sid)
    with ws_conv(sid) as conv:
        conv.invoke("带着附件发", images=[{"data": "aGk=", "media_type": "image/png"}])
        events = conv.recv_until("message.end", "error")
    notices = [e for e in events if e["event"] == "notice"]
    assert notices and "sync_remote_attachments_rejected" in _dump(notices)
    assert events[-1]["event"] == "message.end"
    assert _texts(slug, sid) == before



# --------------------------------------------------------------------------- #
# automatic sync after every turn
# --------------------------------------------------------------------------- #
def test_auto_send_switch_is_visible_in_the_session_list_and_really_switches_off(client, seeded_session, capsys):
    slug, sid = seeded_session
    state = service.State()
    state.store.upsert_peer(device_id="d-linux", name="linux-box", cert_pem="-----BEGIN CERT-----",
                            ip="100.64.0.2", port=1)

    on = client.post("/api/sync/auto-send", json={"session_id": sid, "to_device_id": "d-linux", "access": "mirror"})
    assert on.status_code == 200 and on.json() == {"ok": True, "session_id": sid, "auto": True, "to": "linux-box", "files": False}
    row = {s["id"]: s for s in client.get("/api/sync/sessions").json()["sessions"]}[sid]
    assert row["auto_to"] == "linux-box" and row["auto_access"] == "mirror"

    off = client.post("/api/sync/auto-send", json={"session_id": sid, "off": True})
    assert off.json()["removed"] is True
    row = {s["id"]: s for s in client.get("/api/sync/sessions").json()["sessions"]}[sid]
    assert row["auto_to"] is None and row["auto_access"] is None  # not left behind as a stale target
    assert client.post("/api/sync/auto-send", json={"session_id": sid, "off": True}).json()["removed"] is False

    assert client.post("/api/sync/auto-send", json={"session_id": sid}).status_code == 422
    assert client.post("/api/sync/auto-send", json={"session_id": "nope", "to_device_id": "d-linux"}).status_code == 404


def test_auto_cannot_be_combined_with_a_handoff(client, seeded_session, capsys):
    """After a handoff this device no longer runs the conversation, so there is
    no "our next turn" to sync. Refused up front, nothing sent, nothing set."""
    slug, sid = seeded_session
    service.State().store.upsert_peer(device_id="d-linux", name="linux-box", cert_pem="-----BEGIN CERT-----",
                                      ip="100.64.0.2", port=1)
    r = client.post("/api/sync/send", json={"session_id": sid, "to": "linux-box", "handoff": True, "auto": True})
    assert r.status_code == 422 and "自动同步" in r.json()["detail"]
    from ginno_runtime.session_meta import _find_meta
    from ginno_runtime.session_sync import auto

    assert auto.config_of(_find_meta(sid)[0]) is None
