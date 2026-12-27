"""Sync peer client: pinned TLS contexts, ``PeerClient``, invite + join.

Split out of ``session_sync/service.py`` (pure structural move — no behavior
change). Outbound only: it talks to a peer's mTLS listener. ``service.py``
re-exports every name here.
"""

from __future__ import annotations

import ssl
import time

import httpx

from .identity import (
    Identity,
    body_hash,
    fingerprint_of,
    make_invite,
    parse_invite,
    signed_text,
    ssl_pair,
    write_trust_bundle,
)
from .protocol import (
    PAIR_PORT,
    PORT,
    State,
    SyncError,
    _check_bind_ip,
    _safe_json,
)
from .store import Store


def _pinned_context(cert_pem: str | bytes) -> ssl.SSLContext:
    """Trust exactly one certificate (the pinned peer); no hostname check
    because the peer is addressed by IP and pins by fingerprint."""
    ctx = ssl.create_default_context(cadata=cert_pem if isinstance(cert_pem, str) else cert_pem.decode())
    ctx.check_hostname = False
    return ctx


def _client_context(identity: "Identity", peer_cert_pem: str | bytes) -> ssl.SSLContext:
    """One context for both directions of trust: verify the peer against the
    certificate we pinned for it, and present our own certificate."""
    ctx = _pinned_context(peer_cert_pem)
    certfile, keyfile = ssl_pair(identity)
    ctx.load_cert_chain(certfile, keyfile)
    return ctx


class PeerClient:
    def __init__(self, peer: dict, identity: Identity, timeout: float = 120.0):
        self.identity, self.peer = identity, peer
        self._client = httpx.Client(
            base_url=f"https://{peer['ip']}:{int(peer['port'])}",
            verify=_client_context(identity, peer["cert_pem"]),
            trust_env=False, timeout=timeout, follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        import json as _json

        body = _json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
        ts = str(int(time.time()))
        sig = self.identity.sign(signed_text(self.identity.device_id, ts, method, path, body_hash(body)))
        headers = {"content-type": "application/json", "x-ginno-device": self.identity.device_id,
                   "x-ginno-ts": ts, "x-ginno-sig": sig, "connection": "close"}
        for attempt in range(40):
            try:
                resp = self._client.request(method, path, content=body, headers=headers)
                break
            except httpx.TransportError:
                # The peer reloads its trust anchors right after a pairing: a
                # refused or dropped connection in that window is transient.
                if attempt == 39:
                    raise SyncError(502, "PEER_UNREACHABLE", "对方设备没有响应，确认它在运行 ginno sync serve")
                time.sleep(0.25)
        else:  # pragma: no cover
            raise SyncError(502, "PEER_UNREACHABLE", "对方设备没有响应")
        data = _safe_json(resp)
        if resp.status_code >= 400:
            raise SyncError(resp.status_code, str((data or {}).get("error") or "REMOTE_ERROR"),
                            str((data or {}).get("detail") or ""))
        return data

    def pull_snapshot(self, session_id: str) -> dict:
        return self.call("GET", f"/sync/v1/sessions/{session_id}/snapshot")["payload"]

    def send_offer(self, payload: dict) -> dict:
        return self.call("POST", "/sync/v1/offers", {"payload": payload})

    def push_authority(self, entries: list) -> dict:
        return self.call("POST", "/sync/v1/authority", {"entries": entries})

    def put_file(self, body: dict) -> dict:
        """One attachment (already base64); see session_sync/files.py."""
        return self.call("POST", "/sync/v1/files", body)

    def run_turn(self, lineage: str, prompt: str, turn_id: str = "") -> dict:
        """Ask the holder of a conversation to run one turn on its copy."""
        return self.call("POST", "/sync/v1/turns",
                         {"lineage": lineage, "prompt": prompt, "turn_id": turn_id})

def join(invite_text: str, *, my_ip: str, my_port: int = PORT, identity: Identity | None = None,
         store: Store | None = None, timeout: float = 20.0) -> dict:
    """Join a device using an invite: verify its certificate fingerprint first,
    then prove our own key with the invite secret, then trust each other."""
    from .identity import load_identity

    identity = identity or load_identity()
    store = store or Store()
    try:
        invite = parse_invite(invite_text)
    except ValueError as exc:
        raise SyncError(400, "BAD_INVITE", str(exc)) from exc
    if invite["device_id"] == identity.device_id:
        raise SyncError(400, "SELF_PAIR", "这是本机自己的邀请")
    # Step 1 (untrusted channel): fetch the cert and compare with the invite.
    probe = ssl.create_default_context()
    probe.check_hostname, probe.verify_mode = False, ssl.CERT_NONE
    base = f"https://{invite['ip']}:{int(invite['port'])}"
    try:
        with httpx.Client(base_url=base, verify=probe, trust_env=False, timeout=timeout) as c:
            resp = c.get("/sync/v1/device")
    except httpx.HTTPError as exc:  # refused / dropped / timed out: one clear message
        raise SyncError(502, "PEER_UNREACHABLE", "对方设备没有响应，确认它正在等待配对") from exc
    info = _safe_json(resp).get("device")
    if resp.status_code != 200 or not isinstance(info, dict):
        raise SyncError(502, "PEER_UNREACHABLE", "对方设备没有响应，确认它正在等待配对")
    if fingerprint_of(info["cert_pem"].encode()) != invite["fingerprint"]:
        raise SyncError(502, "FINGERPRINT_MISMATCH", "对方证书与邀请不一致，已中止")
    # Step 2 (pinned channel): send the secret + our key proof.
    ts = str(int(time.time()))
    sig = identity.sign(f"pair\n{invite['secret']}\n{identity.device_id}\n{ts}".encode())
    with httpx.Client(base_url=base, verify=_client_context(identity, info["cert_pem"]),
                      trust_env=False, timeout=timeout) as c:
        resp = c.post("/sync/v1/pair", json={
            "invite_secret": invite["secret"], "device_id": identity.device_id, "name": identity.name,
            "cert_pem": identity.cert_pem.decode("ascii"), "ip": my_ip, "port": int(my_port),
            "ts": ts, "sig": sig,
        })
    data = _safe_json(resp)
    if resp.status_code != 200 or not data.get("ok"):
        raise SyncError(resp.status_code or 502, str(data.get("error") or "PAIR_FAILED"),
                        str(data.get("detail") or ""))
    theirs = data["device"]
    store.upsert_peer(device_id=theirs["device_id"], name=theirs["name"], cert_pem=theirs["cert_pem"],
                      ip=invite["ip"], port=int(invite.get("main_port") or int(invite["port"]) - 1))
    write_trust_bundle(store.peers())
    return store.peer(theirs["device_id"])

def create_invite(state: State, ip: str, *, port: int = PAIR_PORT, ttl_s: int = 300,
                  main_port: int | None = None) -> tuple[str, dict]:
    _check_bind_ip(ip)
    return make_invite(state.identity, ip, port, ttl_s=ttl_s, main_port=main_port)
