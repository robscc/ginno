"""同步服务的进程内测试：鉴权、路由、配对、监听器生命周期。

联调（test_session_sync.py）在子进程里跑真实的两个监听，覆盖率采不到，也慢。
这里在同一进程里用 ASGI 直连应用测路由与鉴权，再用环回上的真实 TLS 测配对
与监听器重载——这两样没法用 ASGI 替身（握手、信任列表重载都是真 socket 行为）。
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time

import httpx
import pytest

from ginno_runtime.session_sync import service
from ginno_runtime.session_sync.identity import (
    body_hash, load_identity, signed_text, write_trust_bundle,
)
from ginno_runtime.session_sync.service import PORT, SyncError
from ginno_runtime.session_sync.snapshot import canonical
from ginno_runtime.session_sync.store import Store

pytestmark = pytest.mark.unit


def asgi_request(app, method: str, path: str = "/sync/v1/device", *, content: bytes = b"",
                 json_body=None, headers=None) -> httpx.Response:
    """Call a sync app in-process. This httpx ships only an ASYNC ASGI
    transport, so each call runs its own event loop."""
    body = json.dumps(json_body).encode() if json_body is not None else content
    if body and not any(k.lower() == "content-type" for k in (headers or {})):
        headers = {"content-type": "application/json", **(headers or {})}

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await c.request(method, path, content=body, headers=headers or {})

    return asyncio.run(go())


def _payload(**over):
    manifest = {
        "format": "ginno-session-v1", "sync_id": "sync-x",
        "source": {"device": "A", "session": "s", "project": "default", "exported_at": 1, "revision": 1},
        "session": {"title": "会话", "agent_id": None, "thinking_effort": None},
        "model": {"provider": "p", "model": "m"}, "origin_model": {"provider": "p", "model": "m"},
        "messages": [{"type": "human", "id": "syn-1", "content": [{"type": "text", "text": "hi"}]}],
        "turns": [], "dropped": {"media": 0, "other": 0},
    }
    manifest.update(over)
    return {"manifest": manifest, "checksum": "sha256:" + __import__("hashlib").sha256(canonical(manifest)).hexdigest(),
            "content_id": "sha256:fixed"}


class World:
    """Two devices (A = listener, B = paired peer) and an unpaired stranger."""

    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GINNO_SYNC_ALLOW_LOOPBACK", "1")
        self.port = service.free_port()  # where A's sync listener will run
        self.tmp = tmp_path
        monkeypatch.setenv("GINNO_HOME", str(tmp_path / "a"))
        self.a = service.State()
        monkeypatch.setenv("GINNO_HOME", str(tmp_path / "b"))
        self.b = service.State()
        self.b.store.upsert_peer(device_id=self.a.identity.device_id, name="A",  # B's view OF A
                                 cert_pem=self.a.identity.cert_pem.decode(), ip="127.0.0.1", port=self.port)
        monkeypatch.setenv("GINNO_HOME", str(tmp_path / "stranger"))
        self.stranger = service.State()
        monkeypatch.setenv("GINNO_HOME", str(tmp_path / "a"))
        self.a.store.upsert_peer(device_id=self.b.identity.device_id, name="B",
                                 cert_pem=self.b.identity.cert_pem.decode(), ip="127.0.0.1", port=PORT)
        self.a.refresh_trust()

    def signed(self, state, method="GET", path="/sync/v1/device", body=b"", ts=None, signer=None) -> dict:
        signer = signer or state.identity
        ts = ts or str(int(time.time()))
        return {"content-type": "application/json", "x-ginno-device": state.identity.device_id, "x-ginno-ts": ts,
                "x-ginno-sig": signer.sign(signed_text(state.identity.device_id, ts, method, path, body_hash(body)))}

    def call(self, method, path="/sync/v1/device", state=None, json_body=None, headers=None, **header_kw):
        state = state or self.b
        body = json.dumps(json_body).encode() if json_body is not None else b""
        headers = headers or self.signed(state, method, path, body, **header_kw)
        return asgi_request(service.build_sync_app(self.a), method, path, content=body, headers=headers)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


class TestRequestAuth:
    def test_unpaired_device_is_refused(self, world):
        assert world.call("GET", state=world.stranger).status_code == 401
        r = world.call("GET", "/sync/v1/sessions", state=world.stranger)
        assert error(r) == "UNPAIRED", r.text

    def test_stale_timestamp_bad_signature_and_replay(self, world):
        stale = str(int(time.time()) - service.CLOCK_SKEW_S - 5)
        assert error(world.call("GET", ts=stale)) == "STALE_REQUEST"
        assert error(world.call("GET", signer=world.stranger.identity)) == "BAD_SIGNATURE"
        now = str(int(time.time()))
        ok = world.call("GET", ts=now)
        assert ok.status_code == 200 and ok.json()["device"]["name"] == world.a.identity.name
        assert "cert_pem" not in ok.json()["device"]
        # A CAPTURED request sent again byte-for-byte is a replay. (ECDSA signs
        # with a random nonce, so the holder re-signing makes a new, valid request.)
        captured = world.signed(world.b, "GET", "/sync/v1/device", b"", ts=now)
        assert world.call("GET", headers=dict(captured)).status_code == 200  # its first, legitimate use
        assert world.call("GET", headers=dict(captured)).status_code == 409  # and again: a replay
        assert world.call("GET", headers=dict(captured)).json()["error"] == "REPLAYED"
        assert world.call("GET", ts=str(int(now) + 1)).status_code == 200  # a fresh request is fine

    def test_missing_headers(self, world):
        app = service.build_sync_app(world.a)
        r = asgi_request(app, "GET", "/sync/v1/device")
        assert r.status_code == 401 and error(r) == "UNPAIRED"


class TestRoutes:
    def test_sessions_lists_only_plain_local_chats(self, world):
        from ginno_runtime.session_meta import _session_meta_upsert

        for sid, extra in (("plain", {}), ("quick", {"type": "quick"}), ("sub", {"type": "subagent"}),
                           ("chan", {"type": "channel", "channel": "wecom"}), ("remote", {"remote_peer": "x"})):
            _session_meta_upsert("default", {"id": sid, "title": sid, "project_slug": "default", **extra})
        ids = [s["id"] for s in world.call("GET", "/sync/v1/sessions").json()["sessions"]]
        assert sorted(ids) == ["plain", "quick"]

    def test_snapshot_route_gates_on_shareable_and_busy(self, world, monkeypatch):
        from ginno_runtime import server_shared

        r = world.call("GET", "/sync/v1/sessions/nope/snapshot")
        assert r.status_code == 404 and r.json()["error"] == "NOT_FOUND"
        from ginno_runtime.session_meta import _session_meta_upsert

        _session_meta_upsert("default", {"id": "busy", "title": "b", "project_slug": "default"})
        monkeypatch.setattr(server_shared, "turn_gate_busy", lambda sid: True)
        r = world.call("GET", "/sync/v1/sessions/busy/snapshot")
        assert r.status_code == 409 and r.json()["error"] == "BUSY"
        monkeypatch.setattr(server_shared, "turn_gate_busy", lambda sid: False)
        r = world.call("GET", "/sync/v1/sessions/busy/snapshot")  # exists but has no messages yet
        assert r.status_code == 422 and r.json()["error"] == "SNAPSHOT_UNAVAILABLE"

    def test_offers_validate_before_storing_and_are_idempotent(self, world):
        r = world.call("POST", "/sync/v1/offers", json_body={})
        assert r.status_code == 422 and r.json()["error"] == "BAD_REQUEST"
        bad = _payload()
        bad["manifest"]["session"]["title"] = "篡改"
        r = world.call("POST", "/sync/v1/offers", json_body={"payload": bad})
        assert r.status_code == 422 and r.json()["error"] == "BAD_SNAPSHOT"
        assert world.a.store.offers() == []

        first = world.call("POST", "/sync/v1/offers", json_body={"payload": _payload()}).json()
        assert first["ok"] and first["state"] == "pending" and first["result"] is None
        again = world.call("POST", "/sync/v1/offers", json_body={"payload": _payload()}).json()
        assert again["offer_id"] == first["offer_id"]  # same content from the same sender
        assert len(world.a.store.offers()) == 1
        assert world.a.store.offers()[0]["from_name"] == "B"

    def test_oversized_body_is_refused(self, world):
        big = {"payload": _payload(), "pad": "x" * (service.MAX_BODY + 10)}
        r = world.call("POST", "/sync/v1/offers", json_body=big)
        assert r.status_code == 413 and r.json()["error"] == "TOO_LARGE"


def error(response: httpx.Response) -> str:
    """The error code, or the raw response when it is not an error document."""
    data = response.json()
    return data.get("error") or f"HTTP {response.status_code} {response.text[:200]}"


class TestPairingApp:
    def _pair(self, world, signer=None, **over):
        signer = signer or world.b.identity
        ts = str(int(time.time()))
        req = {"invite_secret": world.a.pair_secret or "none", "device_id": world.b.identity.device_id, "name": "B",
               "cert_pem": world.b.identity.cert_pem.decode(), "ip": "127.0.0.1", "port": PORT,
               "ts": over.get("ts", ts),
               "sig": signer.sign(f"pair\n{world.a.pair_secret}\n{over.get('device_id', world.b.identity.device_id)}\n{over.get('ts', ts)}".encode())}
        req.update(over)
        app = service.build_pairing_app(world.a)
        return asgi_request(app, "POST", "/sync/v1/pair", json_body=req)

    def _arm(self, world, ttl=300):
        _, invite = service.create_invite(world.a, "127.0.0.1", main_port=PORT, ttl_s=ttl)
        world.a.pair_secret, world.a.pair_exp = invite["secret"], float(invite["exp"])
        world.a.store.remove_peer(world.b.identity.device_id)  # start unpaired
        return invite

    def test_secret_signature_and_single_use(self, world):
        self._arm(world)
        app = service.build_pairing_app(world.a)
        device = asgi_request(app, "GET", "/sync/v1/device").json()["device"]
        assert device["cert_pem"].startswith("-----BEGIN CERTIFICATE-----")  # what the joiner pins
        assert error(self._pair(world, invite_secret="wrong")) == "BAD_SECRET"
        assert error(self._pair(world, sig="not-a-signature")) == "BAD_SIGNATURE"
        assert error(self._pair(world, device_id="someone-else")) == "BAD_CERT"
        # Own certificate + own key: a device pairing with itself.
        assert error(self._pair(world, signer=world.a.identity, device_id=world.a.identity.device_id,
                                cert_pem=world.a.identity.cert_pem.decode())) == "SELF_PAIR"
        assert world.a.store.peer(world.b.identity.device_id) is None  # nothing stored on failure
        ok = self._pair(world)
        assert ok.status_code == 200 and ok.json()["device"]["device_id"] == world.a.identity.device_id
        assert world.a.store.peer(world.b.identity.device_id)["name"] == "B"
        assert world.a.pair_secret is None
        assert error(self._pair(world)) == "INVITE_EXPIRED"  # consumed: not twice

    def test_expired_or_absent_invite(self, world):
        assert error(self._pair(world)) == "INVITE_EXPIRED"
        self._arm(world, ttl=-1)
        assert error(self._pair(world)) == "INVITE_EXPIRED"


class TestRealSockets:
    """Listener + pairing on loopback with real TLS (the ASGI tests cannot see
    handshakes or the trust-anchor reload)."""

    def _thread(self, coro_factory):
        out = {}

        def run():
            try:
                out["result"] = asyncio.run(coro_factory())
            except BaseException as exc:  # noqa: BLE001 - surfaced to the test
                out["error"] = exc

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t, out

    def test_listener_control_socket_trust_reload_and_stop(self, world, monkeypatch):
        stop = asyncio.Event()
        thread, out = self._thread(lambda: service.Listener(world.a, "127.0.0.1", world.port).run(stop))
        deadline = time.time() + 15
        status = None
        while time.time() < deadline and status is None:
            status = service.control("GET", "/control/status")
            time.sleep(0.1)
        assert status and status["ip"] == "127.0.0.1" and status["port"] == world.port
        assert status["inbox"] == {"pending": 0, "total": 0}
        sock = service.control_socket_path()
        assert (sock.stat().st_mode & 0o777) == 0o600  # same user only

        # A peer paired elsewhere rewrites the trust file: the listener reloads
        # and keeps serving instead of dying or ignoring the new peer.
        sock_stat_before = sock.stat().st_ino
        world.a.store.upsert_peer(device_id=world.stranger.identity.device_id, name="S",
                                  cert_pem=world.stranger.identity.cert_pem.decode(), ip="127.0.0.1", port=PORT)
        world.a.refresh_trust()
        time.sleep(1.5)
        assert service.control("GET", "/control/status")["peers"][1]["name"] == "S"
        assert sock.stat().st_ino == sock_stat_before  # control socket untouched by the reload

        # The paired peer B can now use the real mTLS listener end to end.
        peer = world.b.store.peers()[0]  # B's record OF A: where a B client connects
        client = service.PeerClient(peer, world.b.identity)
        try:
            assert client.call("GET", "/sync/v1/device")["device"]["name"] == world.a.identity.name
            offered = client.send_offer(_payload())
            assert offered["state"] == "pending"
            assert service.control("POST", f"/control/inbox/{offered['offer_id']}/reject")["ok"]
            assert service.control("POST", f"/control/inbox/{offered['offer_id']}/accept")["state"] == "rejected"
            assert service.control("GET", "/control/inbox")["offers"][0]["state"] == "rejected"
            with pytest.raises(SyncError, match="NOT_FOUND"):
                service.control("GET", "/control/inbox/does-not-exist")
        finally:
            client.close()
        assert service.control("POST", "/control/auto-accept", {"enabled": True})["auto_accept"] is True
        assert service.control("GET", "/control/status")["auto_accept"] is True
        assert service.control("POST", "/control/unpair", {"device_id": world.b.identity.device_id})["ok"] is True

        stop.set()
        thread.join(timeout=15)
        assert "error" not in out, out.get("error")
        assert not sock.exists()
        assert service.control("GET", "/control/status") is None  # no listener: callers fall back to inline

    def test_binding_hands_over_a_live_socket_and_a_taken_port_is_a_clear_error(self):
        listen = service.bind_listener("127.0.0.1", 0)
        try:
            host, port = listen.getsockname()
            assert host == "127.0.0.1" and port > 0
            with socket.create_connection(("127.0.0.1", port), timeout=2):  # it is already listening
                pass
            with pytest.raises(SyncError, match="PORT_IN_USE"):
                service.bind_listener("127.0.0.1", port)  # nobody has to "find" it: it is simply taken
        finally:
            listen.close()
        # An address this machine does not own is reported the same clear way
        # (every bind failure is PORT_IN_USE with the OS reason in the detail).
        with pytest.raises(SyncError, match="PORT_IN_USE"):
            service.bind_listener("203.0.113.250", 0)

    def test_unsafe_bind_is_refused_before_any_socket(self, world, monkeypatch):
        for ip in ("0.0.0.0", "::", ""):
            with pytest.raises(SyncError, match="UNSAFE_BIND"):
                service.Listener(world.a, ip)
        monkeypatch.delenv("GINNO_SYNC_ALLOW_LOOPBACK")
        with pytest.raises(SyncError, match="UNSAFE_BIND"):
            service.Listener(world.a, "127.0.0.1")

    def test_join_pins_the_certificate_and_pairs_both_ways(self, world, monkeypatch):
        monkeypatch.setenv("GINNO_HOME", str(world.tmp / "a"))  # so control/paths resolve to A
        world.a.store.remove_peer(world.b.identity.device_id)
        world.b.store.remove_peer(world.a.identity.device_id)
        pair_port = service.free_port()
        code, invite = service.create_invite(world.a, "127.0.0.1", port=pair_port, main_port=world.port, ttl_s=120)
        announced = []
        thread, out = self._thread(lambda: service.serve_pairing(
            world.a, "127.0.0.1", pair_port, invite, timeout_s=60, on_listening=lambda: announced.append(1)))

        deadline = time.time() + 15
        while not announced and time.time() < deadline:  # the code is only shared once A listens
            time.sleep(0.05)
        assert announced, out.get("error")
        # A wrong fingerprint in the invite is caught BEFORE the secret is sent.
        tampered = dict(invite, fingerprint="0" * 64)
        bad_code = _encode(tampered)
        with pytest.raises(SyncError, match="FINGERPRINT_MISMATCH"):
            service.join(bad_code, my_ip="127.0.0.1", identity=world.b.identity, store=world.b.store)
        assert [p["name"] for p in world.a.store.peers()] == [], "the secret never left B"

        peer = service.join(code, my_ip="127.0.0.1", my_port=PORT, identity=world.b.identity, store=world.b.store)
        assert peer["device_id"] == world.a.identity.device_id and peer["port"] == world.port
        assert announced  # the code was shareable only once the port was accepting
        thread.join(timeout=30)
        assert "error" not in out, out.get("error")
        a_side = world.a.store.peer(world.b.identity.device_id)
        assert a_side and a_side["port"] == PORT  # A learned where B listens
        with pytest.raises(SyncError, match="BAD_INVITE"):
            service.join("garbage", my_ip="127.0.0.1", identity=world.b.identity, store=world.b.store)

    def test_self_pair_and_unreachable_peer(self, world):
        _, invite = service.create_invite(world.a, "127.0.0.1", main_port=PORT)
        with pytest.raises(SyncError, match="SELF_PAIR"):
            service.join(_encode(invite), my_ip="127.0.0.1", identity=world.a.identity, store=world.a.store)
        dead = dict(invite, port=service.free_port())  # nobody listens there
        with pytest.raises(SyncError, match="PEER_UNREACHABLE"):
            service.join(_encode(dead), my_ip="127.0.0.1", identity=world.b.identity, store=world.b.store)

    def test_pairing_times_out_when_nobody_comes(self, world):
        port = service.free_port()
        code, invite = service.create_invite(world.a, "127.0.0.1", port=port, main_port=world.port, ttl_s=60)
        t0 = time.time()
        result = asyncio.run(service.serve_pairing(world.a, "127.0.0.1", port, invite, timeout_s=0.5))
        assert result is None and 0.4 < time.time() - t0 < 10
        assert world.a.pair_secret is None


def _encode(invite: dict) -> str:
    import base64

    return base64.urlsafe_b64encode(json.dumps(invite).encode()).decode().rstrip("=")
