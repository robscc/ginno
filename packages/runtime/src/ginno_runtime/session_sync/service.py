"""同步服务：三个 FastAPI 应用 + 监听器 + 客户端。

- ``build_sync_app``     mTLS 监听（默认只绑 Tailscale 地址）：设备信息、会话列表、
                         快照拉取、收件箱投递。每个请求都验设备签名。
- ``build_pairing_app``  一次性配对入口（仅服务器证书 + 邀请秘密，5 分钟）。
- ``build_control_app``  本机 Unix socket 控制：收件箱处理、导入导出。同 UID 才可连。

监听器与本地 8787 API 完全分离：远端拿不到工具执行、设置、文件等接口。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import logging
import os
import signal
import socket
import ssl
import sys
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import Body, FastAPI, Request
from typing import Annotated
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import authority
from . import snapshot as snap
from .identity import (Identity, body_hash, device_id_of, fingerprint_of, make_invite,
                       parse_invite, signed_text, ssl_pair, tailscale_ipv4, verify_signature,
                       write_trust_bundle)
from .store import Store

_log = logging.getLogger("ginno.session_sync")
PROTOCOL = 1
PORT = 18789
PAIR_PORT = PORT + 1
CLOCK_SKEW_S = 120
MAX_BODY = snap.MAX_BYTES + 1024 * 1024


# Request bodies live at module level: with ``from __future__ import annotations``
# FastAPI resolves the (string) annotation in the module globals — a class
# defined inside a factory function cannot be found and would be parsed as a
# query parameter.
class PairRequest(BaseModel):
    invite_secret: str
    device_id: str
    name: str
    cert_pem: str
    ip: str
    port: int
    ts: str
    sig: str


class ImportRequest(BaseModel):
    payload: dict
    from_device: str = "unknown"
    mode: str = "copy"


class ExportRequest(BaseModel):
    session_id: str
    follow: bool = False  # the receiver updates its earlier copy instead of adding one
    mirror: bool = False  # … and that copy is read-only here (it runs on the sender)
    handoff: bool = False  # … and from now on it RUNS on the receiver (we go read-only)
    files: bool = False  # … and bring the session's uploaded attachments along


class RemoteTurnRequest(BaseModel):
    session_id: str
    prompt: str
    turn_id: str = ""


class AutoSendRequest(BaseModel):
    session_id: str
    to_device_id: str = ""
    to_device: str = ""
    access: str = "follow"
    off: bool = False
    files: bool = False  # also bring the session's uploaded attachments


class AuthorityRequest(BaseModel):
    session_id: str
    writable: bool
    epoch: int = 1
    holder: str = ""
    holder_id: str = ""


# Attachment pushes can take minutes for the allowed 50 MB; this only bounds a
# dead connection (each request is signed, the content is verified).
TURN_TIMEOUT_S = 900.0


class SyncError(Exception):
    def __init__(self, status: int, code: str, detail: str = ""):
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


def _err(status: int, code: str, detail: str = "") -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, "detail": detail}, status_code=status)


def _app() -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=None)

    @app.exception_handler(SyncError)
    async def _sync_error(_request: Request, exc: SyncError):
        return _err(exc.status, exc.code, exc.detail)

    return app


def control_socket_path() -> Path:
    from .. import paths

    candidate = paths.home() / "sync" / "v1" / "control.sock"
    if len(os.fsencode(candidate)) <= 100:
        return candidate
    tag = hashlib.sha256(os.fsencode(paths.home())).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"ginno-sync-{tag}.sock"


class State:
    """Everything the three apps share: identity, peers/inbox store, config."""

    def __init__(self, store: Store | None = None, identity: Identity | None = None,
                 *, slug: str = "default"):
        from .identity import load_identity

        self.identity = identity or load_identity()
        self.store = store or Store()
        self.slug = slug
        self.ip = ""
        self.port = PORT
        self.pair_secret: str | None = None
        self.pair_exp = 0.0
        self.seen: set[str] = set()

    def device_info(self) -> dict:
        return {"name": self.identity.name, "device_id": self.identity.device_id,
                "fingerprint": self.identity.fingerprint, "protocol": PROTOCOL,
                "cert_pem": self.identity.cert_pem.decode("ascii"), "ip": self.ip, "port": self.port}

    def refresh_trust(self) -> Path:
        # OpenSSL refuses to load an EMPTY trust file, which would crash the
        # listener on a fresh install. With no peers yet, trust only our own
        # certificate: nobody else holds its key, so nobody else gets in.
        peers = self.store.peers() or [{"cert_pem": self.identity.cert_pem}]
        return write_trust_bundle(peers)


# --------------------------------------------------------------------------- #
# request authentication: mTLS proves key possession; the per-request signature
# binds the request to one paired device so a peer cannot pose as another
# --------------------------------------------------------------------------- #
async def _authenticate(state: State, request: Request, body: bytes) -> dict:
    device = request.headers.get("x-ginno-device", "")
    ts = request.headers.get("x-ginno-ts", "")
    sig = request.headers.get("x-ginno-sig", "")
    peer = state.store.peer(device) if device else None
    if not peer or not ts.isdigit() or not sig:
        raise SyncError(401, "UNPAIRED", "设备未配对")
    if abs(time.time() - int(ts)) > CLOCK_SKEW_S:
        raise SyncError(401, "STALE_REQUEST", "请求时间与本地相差过大")
    text = signed_text(device, ts, request.method, request.url.path, body_hash(body))
    if not verify_signature(peer["cert_pem"], text, sig):
        raise SyncError(401, "BAD_SIGNATURE", "请求签名无效")
    replay = hashlib.sha256(sig.encode()).hexdigest()
    if replay in state.seen:
        raise SyncError(409, "REPLAYED", "重复的请求")
    state.seen.add(replay)
    if len(state.seen) > 5000:
        state.seen = set(list(state.seen)[-4000:])
    return peer


async def _body(request: Request) -> bytes:
    body = await request.body()
    if len(body) > MAX_BODY:
        raise SyncError(413, "TOO_LARGE", "内容超过大小上限")
    return body


# --------------------------------------------------------------------------- #
# session catalogue (what this device is willing to let peers read)
# --------------------------------------------------------------------------- #
def shareable_sessions(slug: str) -> list[dict]:
    """Normal local chats only: no subagents, channels, delegated or remote-proxy
    sessions — their history lives elsewhere or is not self-contained."""
    from ..session_meta import _session_meta_list

    out = []
    for m in _session_meta_list(slug):
        if m.get("type") not in (None, "main", "quick") or m.get("remote_peer") or m.get("channel"):
            continue
        from .auto import config_of

        conf = config_of(m)
        out.append({"id": m.get("id"), "title": m.get("title") or "", "agent_id": m.get("agent_id"),
                    "updated_at": m.get("updated_at"), "provider": m.get("provider"), "model": m.get("model"),
                    # Who this session is automatically kept in sync with, if anyone.
                    "auto_to": conf.get("to_device") if conf else None,
                    "auto_access": conf.get("access") if conf else None,
                    "auto_files": conf.get("files") is True if conf else None})
    out.sort(key=lambda r: r.get("updated_at") or 0, reverse=True)
    return out


async def _snapshot_for(state: State, sid: str) -> dict:
    from .. import server_shared

    if sid not in {s["id"] for s in shareable_sessions(state.slug)}:
        raise SyncError(404, "NOT_FOUND", "没有这个会话")
    if server_shared.turn_gate_busy(sid):
        raise SyncError(409, "BUSY", "会话正在执行，等这一回合结束后再发送")
    try:
        return await snap.build_snapshot(state.slug, sid, source_device=state.identity.name)
    except snap.SnapshotError as exc:
        raise SyncError(422, "SNAPSHOT_UNAVAILABLE", str(exc)) from exc


def _project_for(manifest: dict) -> str:
    from .. import paths

    slug = str((manifest.get("source") or {}).get("project") or "default")
    return slug if (paths.home() / "projects" / slug).is_dir() else "default"


async def _import(state: State, payload: dict, from_device: str, *, from_device_id: str = "",
                  mode: str | None = None, explicit: bool = True) -> dict:
    try:
        manifest = snap.verify(payload)
    except snap.SnapshotError as exc:
        raise SyncError(422, "BAD_SNAPSHOT", str(exc)) from exc
    mode = mode or ("follow" if payload.get("mode") == "follow" else "copy")
    # A file import names no sender: the snapshot's own source device identifies
    # which earlier copy (if any) a follow should update.
    from_device_id = from_device_id or str((manifest.get("source") or {}).get("device_id") or "")
    # A mirror (read-only copy) is the sender saying "this conversation runs
    # on my side". That is fine for a NEW copy. Turning a copy the user already
    # works in into a read-only one needs the user's own hand: it only happens
    # on an explicit accept, never through auto-accept.
    readonly = payload.get("access") == "readonly"
    exclusive = payload.get("access") == "exclusive"  # handoff: we take over from here
    lineage = str(payload.get("lineage") or "")
    if exclusive and not lineage:
        raise SyncError(422, "BAD_REQUEST", "交接缺少会话谱系标识")
    project = _project_for(manifest)
    if readonly and not explicit and snap.find_copy(
            project, from_device_id, str((manifest.get("source") or {}).get("session") or "")):
        readonly = False
    try:
        result = await snap.import_snapshot(
            project, manifest, from_device=from_device,
            from_device_id=from_device_id, mode=mode, content_id=str(payload.get("content_id") or ""),
            readonly=readonly, lineage=lineage, exclusive=exclusive,
            epoch=int(payload.get("epoch") or 0))
    except snap.SnapshotError as exc:
        raise SyncError(422, "IMPORT_FAILED", str(exc)) from exc
    if lineage:
        # Attachments sent ahead of this import (or with it) now have a home.
        from . import files as files_mod

        manifest_files = payload.get("files") if isinstance(payload.get("files"), dict) else {}
        result["files"] = files_mod.apply_staged(str(result.get("project") or project),
                                                 str(result["session_id"]), lineage,
                                                 manifest_files.get("skipped") or [])
    return result


# --------------------------------------------------------------------------- #
# execution rights (handoff): decorate, reconcile, yield
# --------------------------------------------------------------------------- #
def _own_session(session_id: str) -> tuple[dict, str] | None:
    from ..session_meta import _find_meta

    found = _find_meta(session_id)
    return (found[0], found[1]) if found else None  # (meta, slug), like every other caller below


async def export_payload(state: State, session_id: str, *, follow: bool = False, mirror: bool = False,
                         handoff: bool = False, files: bool = False) -> dict:
    """A snapshot ready to send, carrying how the receiver may treat it and
    this device's authority table (so every exchange also reconciles rights)."""
    from . import authority as auth

    payload = await _snapshot_for(state, session_id)
    if handoff or mirror:
        payload["mode"] = "follow"
    elif follow:
        payload["mode"] = "follow"
    if mirror:
        payload["access"] = "readonly"
    own = _own_session(session_id)
    meta = own[0] if own else {}
    mine = auth.authority_of(meta) or {}
    # Every payload names the conversation, so the receiver can always find
    # its own session of that lineage — including the ORIGINAL one.
    payload["lineage"] = auth.lineage_of(meta) or f"{state.identity.device_id}/{session_id}"
    if handoff:
        lineage = payload["lineage"]
        payload["access"] = "exclusive"
        payload["lineage"] = lineage
        payload["epoch"] = int(mine.get("epoch") or 0) + 1
        # Stamp the lineage on OUR session before the request leaves. Until it
        # is accepted we keep the right (writable, current epoch), but from now
        # on the conversation is findable on this device — so if we crash
        # before recording the handover, the peer's "I hold it now" still
        # reaches us and demotes us instead of leaving two writers.
        # ``synced`` is what we hand over: when the conversation comes back it
        # is appended after exactly this many messages, whatever we went on to
        # say here in the meantime.
        if own:
            auth.set_authority(own[1], session_id, lineage=lineage, writable=True,
                               epoch=int(mine.get("epoch") or 0),
                               synced=len((payload.get("manifest") or {}).get("messages") or []))
    payload["authority"] = auth.authority_entries(state.identity.device_id, state.identity.name)
    if files:
        # Only what the user attached (the session's uploads/), never the
        # session's working directory. Off unless asked for.
        from . import files as files_mod

        payload["files"] = files_mod.build_manifest(own[1] if own else "", session_id)
    return payload


def authority_of_session(session_id: str) -> dict | None:
    from . import authority as auth

    own = _own_session(session_id)
    return auth.authority_of(own[0]) if own else None


def authority_entries(state: State) -> list[dict]:
    return authority.authority_entries(state.identity.device_id, state.identity.name)


def set_local_authority(session_id: str, *, writable: bool, epoch: int, holder: str = "",
                        holder_id: str = "", my_device_id: str = "") -> dict:
    """Record on THIS device who executes a conversation: when we hand it away
    (writable=False) and when we take it back (reclaim)."""
    from .. import server_shared
    from . import authority as auth

    own = _own_session(session_id)
    if not own:
        raise SyncError(404, "NOT_FOUND", "会话不存在或无法加载")
    meta, slug = own
    mine = auth.authority_of(meta) or {}
    lineage = auth.lineage_of(meta) or f"{my_device_id}/{session_id}"
    # Never backwards in either direction: taking over raises the epoch by one,
    # and yielding records at least the epoch the peer reported — so a replayed,
    # older transfer can neither resurrect our right nor erase a newer one.
    effective = max(int(epoch or 1), int(mine.get("epoch") or 0) + (1 if writable else 0), 1)
    if server_shared.turn_gate_busy(session_id):
        raise SyncError(409, "BUSY", "这个会话正在执行，等这一回合结束后再交接")
    auth.set_authority(slug, session_id, lineage=lineage, writable=writable, epoch=effective,
                       holder=holder, holder_id=holder_id)
    return {"ok": True, "session_id": session_id, "lineage": lineage, "writable": writable,
            "epoch": effective}

def after_send(state: State, session_id: str, peer: dict, response: dict,
               yield_right=None, auto: str = "", client=None, payload: dict | None = None) -> dict:
    """What a send means for OUR rights. Fold the peer's authority table in;
    if the peer accepted a handoff, we yield the conversation right now.

    ``yield_right(epoch)`` records the yield; by default it is written here, a
    CLI that found a running listener passes a function that writes through the
    listener instead (it owns the data dir)."""
    from . import authority as auth

    out = {"handed_off": False, "demoted": [], "auto": False}
    if client is not None and payload is not None and response.get("state") in ("accepted", "pending"):
        # Attachments travel on their own channel after the offer. Staged on
        # the receiver if its session does not exist yet (a pending offer).
        from . import files as files_mod

        try:
            out["files"] = files_mod.deliver(client, state, payload)
        except SyncError as exc:  # never fails the send it belongs to
            out["files"] = {"pushed": 0, "failed": [{"path": "*", "reason": exc.code}]}
    if auto and response.get("state") in ("accepted", "pending"):
        # Remember it in the process that owns the data: the caller's writer
        # when there is one, else here.
        from . import auto as auto_mod

        done = auto_mod.set_auto(session_id, to_device_id=str(peer.get("device_id") or ""),
                                 to_device=str(peer.get("name") or ""), access=auto)
        out["auto"] = bool(done)
    out["demoted"] = auth.reconcile(response.get("authority"), state.identity.device_id)
    result = response.get("result") or {}
    hand = result.get("handoff") if response.get("state") == "accepted" else None
    if hand and hand.get("writable"):
        own = _own_session(session_id)
        mine = auth.authority_of(own[0]) if own else {}
        epoch = max(int(hand.get("epoch") or 1), int(mine.get("epoch") or 0) + 1)
        if yield_right is not None:
            yield_right(epoch)
        else:
            auth.set_authority(
                own[1], session_id, lineage=str(hand.get("lineage") or ""), writable=False, epoch=epoch,
                holder=str(peer.get("name") or ""), holder_id=str(peer.get("device_id") or ""))
        out.update({"handed_off": True, "holder": str(peer.get("name") or ""), "epoch": epoch})
    return out


def push_authority(state: State, peer: dict) -> None:
    """Tell a peer our authority table (best effort): after a handoff accept
    the side that yielded may not have heard yet."""
    from . import authority as auth

    client = PeerClient(peer, state.identity, timeout=20.0)
    try:
        client.push_authority(auth.authority_entries(state.identity.device_id, state.identity.name))
    except SyncError:
        pass  # offline: it reconciles on the next exchange
    finally:
        client.close()


# --------------------------------------------------------------------------- #
# apps
# --------------------------------------------------------------------------- #
def build_sync_app(state: State) -> FastAPI:
    app = _app()

    @app.get("/sync/v1/device")
    async def device(request: Request):
        await _authenticate(state, request, await _body(request))
        info = state.device_info()
        info.pop("cert_pem")
        return {"ok": True, "device": info}

    @app.get("/sync/v1/sessions")
    async def sessions(request: Request):
        await _authenticate(state, request, await _body(request))
        return {"ok": True, "sessions": shareable_sessions(state.slug)}

    @app.get("/sync/v1/sessions/{sid}/snapshot")
    async def snapshot(sid: str, request: Request):
        await _authenticate(state, request, await _body(request))
        return {"ok": True, "payload": await _snapshot_for(state, sid)}

    @app.post("/sync/v1/authority")
    async def sync_authority(request: Request):
        body = await _body(request)
        await _authenticate(state, request, body)
        try:
            data = json_loads(body)
        except ValueError:
            data = {}
        return {"ok": True, "demoted": authority.reconcile((data or {}).get("authority_entries")
                                                           if "authority_entries" in (data or {})
                                                           else (data or {}).get("entries"),
                                                           state.identity.device_id),
                "authority": authority_entries(state)}


    @app.post("/sync/v1/files")
    async def put_file(request: Request):
        """One attachment of a conversation, verified and staged; applied at
        once if this device already holds the conversation."""
        body = await _body(request)
        await _authenticate(state, request, body)
        try:
            data = json_loads(body)
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            raise SyncError(422, "BAD_FILE", "请求不合法")
        from . import files as files_mod

        return files_mod.stage(str(data.get("lineage") or ""), str(data.get("path") or ""),
                               data.get("size"), str(data.get("sha256") or ""), data.get("data") or "")

    @app.post("/sync/v1/turns")
    async def run_turn(request: Request):
        """Run one turn here for a paired device that handed the conversation
        to us. Text only; whether we hold the right is checked on OUR side."""
        body = await _body(request)
        await _authenticate(state, request, body)
        try:
            data = json_loads(body)
        except ValueError:
            data = {}
        from . import remote

        return await remote.run_turn_for_peer(state, data if isinstance(data, dict) else {})

    @app.post("/sync/v1/offers")
    async def offer(request: Request):
        body = await _body(request)
        peer = await _authenticate(state, request, body)
        try:
            data = json_loads(body)
            payload = data.get("payload") if isinstance(data, dict) else None
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise SyncError(422, "BAD_REQUEST", "缺少快照")
        try:
            manifest = snap.verify(payload)
        except snap.SnapshotError as exc:
            raise SyncError(422, "BAD_SNAPSHOT", str(exc)) from exc
        # One offer per (sender, content, KIND of send): a retried send never
        # creates twins. The kind matters: the same content sent again as a
        # mirror or a handoff is a different delivery, not a retry. Keying on
        # content alone returned the EARLIER offer's receipt — e.g. a plain
        # follow answered with a stale "handoff accepted" and the sender
        # yielded a conversation nobody had taken.
        content = payload.get("content_id") or payload["checksum"]  # older senders: checksum
        kind = (f"{payload.get('mode') or 'copy'}:{payload.get('access') or ''}:{payload.get('epoch') or 0}"
                f":{int(bool(payload.get('files')))}")
        offer_id = hashlib.sha256(f"{peer['device_id']}:{content}:{kind}".encode()).hexdigest()[:24]
        # Every exchange doubles as an authority check (see authority.py): if
        # both sides believe they may write one conversation, the lower epoch
        # yields here and now.
        demoted = authority.reconcile((data if isinstance(data, dict) else {}).get("authority"),
                                      state.identity.device_id)
        row = state.store.put_offer(
            offer_id=offer_id, from_device=peer["device_id"], from_name=peer["name"],
            title=str(manifest["session"].get("title") or "同步的会话"), payload=payload)
        if row["state"] == "pending" and state.store.get("auto_accept", False):
            try:
                result = await _import(state, payload, peer["name"], from_device_id=peer["device_id"],
                                       explicit=False)
                row = state.store.set_offer_state(offer_id, "accepted", result) or row
                if (result or {}).get("handoff"):
                    asyncio.create_task(_notify_yielded(state, peer["device_id"]))
            except SyncError as exc:
                row = state.store.set_offer_state(offer_id, "rejected", {"error": exc.code, "detail": exc.detail}) or row
        return {"ok": True, "offer_id": offer_id, "state": row["state"], "demoted": demoted,
                "authority": authority_entries(state),
                "result": json_loads(row["result"]) if row["result"] else None}

    return app


def build_pairing_app(state: State) -> FastAPI:
    app = _app()

    @app.get("/sync/v1/device")
    async def device():
        # Public on purpose: the joiner checks the fingerprint against the invite
        # BEFORE it sends the secret over this same connection.
        return {"ok": True, "device": state.device_info()}

    @app.post("/sync/v1/pair")
    async def pair(req: Annotated[PairRequest, Body()]):
        if not state.pair_secret or time.time() > state.pair_exp:
            raise SyncError(403, "INVITE_EXPIRED", "邀请已过期，请让对方重新生成")
        if not hmac.compare_digest(req.invite_secret, state.pair_secret):
            raise SyncError(403, "BAD_SECRET", "邀请码不匹配")
        if not req.ts.isdigit() or abs(time.time() - int(req.ts)) > CLOCK_SKEW_S:
            raise SyncError(401, "STALE_REQUEST", "请求时间与本地相差过大")
        try:
            if device_id_of(req.cert_pem.encode()) != req.device_id:
                raise ValueError("id mismatch")
        except Exception as exc:  # noqa: BLE001
            raise SyncError(400, "BAD_CERT", "设备证书无效") from exc
        if req.device_id == state.identity.device_id:
            raise SyncError(400, "SELF_PAIR", "不能与自己配对")
        text = f"pair\n{state.pair_secret}\n{req.device_id}\n{req.ts}".encode()
        if not verify_signature(req.cert_pem.encode(), text, req.sig):
            raise SyncError(401, "BAD_SIGNATURE", "配对签名无效")
        state.store.upsert_peer(device_id=req.device_id, name=req.name, cert_pem=req.cert_pem,
                                ip=req.ip, port=int(req.port))
        state.refresh_trust()
        state.pair_secret = None  # single use
        _log.info("session_sync_paired peer=%s name=%s", req.device_id[:12], req.name)
        return {"ok": True, "device": state.device_info()}

    return app


async def accept_offer(state: State, offer_id: str) -> dict:
    """Import one delivered snapshot as a NEW local session. Idempotent: an
    offer is imported at most once however many times it is accepted."""
    row = state.store.offer(offer_id)
    if not row:
        raise SyncError(404, "NOT_FOUND", "没有这条投递")
    if row["state"] != "pending":
        return {"ok": True, "state": row["state"],
                "result": json_loads(row["result"]) if row["result"] else None}
    try:
        result = await _import(state, json_loads(row["payload"]), row["from_name"],
                               from_device_id=row["from_device"])
    except SyncError as exc:
        state.store.set_offer_state(offer_id, "rejected", {"error": exc.code, "detail": exc.detail})
        raise
    row = state.store.set_offer_state(offer_id, "accepted", result)
    if (result or {}).get("handoff"):
        await _notify_yielded(state, row["from_device"])
    return {"ok": True, "state": row["state"], "result": result}


async def _notify_yielded(state: State, device_id: str) -> None:
    """We just took a conversation over: let the device that gave it up know,
    so it stops writing without waiting for the next exchange."""
    peer = None
    try:
        peer = state.store.peer(device_id)
    except Exception:  # noqa: BLE001 — notification is best effort
        peer = None
    if peer:
        await asyncio.to_thread(push_authority, state, peer)


def build_control_app(state: State) -> FastAPI:
    app = _app()

    @app.get("/control/status")
    async def status():
        offers = state.store.offers()
        return {"ok": True, "device": {k: v for k, v in state.device_info().items() if k != "cert_pem"},
                "ip": state.ip, "port": state.port, "peers": state.store.peers(),
                "inbox": {"pending": sum(1 for o in offers if o["state"] == "pending"), "total": len(offers)},
                "auto_accept": state.store.get("auto_accept", False)}

    @app.get("/control/inbox")
    async def inbox():
        return {"ok": True, "offers": state.store.offers()}

    @app.get("/control/inbox/{offer_id}")
    async def inbox_one(offer_id: str):
        row = state.store.offer(offer_id)
        if not row:
            raise SyncError(404, "NOT_FOUND", "没有这条投递")
        return {"ok": True, "offer": row}

    @app.post("/control/inbox/{offer_id}/accept")
    async def accept(offer_id: str):
        return await accept_offer(state, offer_id)

    @app.post("/control/inbox/{offer_id}/reject")
    async def reject(offer_id: str):
        if not state.store.offer(offer_id):
            raise SyncError(404, "NOT_FOUND", "没有这条投递")
        row = state.store.set_offer_state(offer_id, "rejected")
        return {"ok": True, "state": (row or {}).get("state", "rejected")}

    @app.post("/control/import")
    async def do_import(req: Annotated[ImportRequest, Body()]):
        return {"ok": True, "result": await _import(state, req.payload, req.from_device, mode=req.mode)}

    @app.post("/control/export")
    async def do_export(req: Annotated[ExportRequest, Body()]):
        payload = await export_payload(state, req.session_id, follow=req.follow, mirror=req.mirror,
                                      handoff=req.handoff, files=req.files)
        return {"ok": True, "payload": payload}

    @app.post("/control/remote-turn")
    async def remote_turn(req: Annotated[RemoteTurnRequest, Body()]):
        """`ginno sync run` when a listener owns this data dir: it runs the
        turn (the CLI must not become a second writer)."""
        from . import remote

        reply = await asyncio.to_thread(remote.continue_on_holder, state, req.session_id, req.prompt,
                                        turn_id=req.turn_id)
        reply.pop("events", None)
        return {"ok": bool(reply.get("ok")), **reply}

    @app.post("/control/auto-send")
    async def auto_send(req: Annotated[AutoSendRequest, Body()]):
        """Turn automatic after-turn sync for a session on or off."""
        from . import auto

        if req.off:
            return {"ok": True, "session_id": req.session_id, "auto": False, "removed": auto.clear_auto(req.session_id)}
        if not req.to_device_id:
            raise SyncError(422, "BAD_REQUEST", "缺少目标设备")
        done = auto.set_auto(req.session_id, to_device_id=req.to_device_id, to_device=req.to_device,
                             access=req.access, files=req.files)
        if not done:
            raise SyncError(404, "NOT_FOUND", "会话不存在或无法加载")
        return {"ok": True, "session_id": req.session_id, "auto": True, "to": req.to_device, "files": req.files}

    @app.post("/control/authority")
    async def authority(req: Annotated[AuthorityRequest, Body()]):
        return set_local_authority(req.session_id, writable=req.writable, epoch=req.epoch,
                                   holder=req.holder, holder_id=req.holder_id,
                                   my_device_id=state.identity.device_id)

    @app.post("/control/auto-accept")
    async def auto_accept(request: Request):
        data = json_loads(await request.body())
        state.store.set("auto_accept", bool(data.get("enabled")))
        return {"ok": True, "auto_accept": bool(data.get("enabled"))}

    @app.post("/control/unpair")
    async def unpair(request: Request):
        data = json_loads(await request.body())
        removed = state.store.remove_peer(str(data.get("device_id") or ""))
        state.refresh_trust()
        return {"ok": bool(removed)}

    return app


def json_loads(text: str | bytes):
    import json

    return json.loads(text)


async def run_sync_node(ip: str | None = None, port: int = PORT) -> int:
    """``ginno node --sync-only``: run the listener in THIS process until
    SIGTERM/SIGINT. Returns a process exit code."""
    ip = ip or os.environ.get("GINNO_SYNC_BIND_IP") or tailscale_ipv4()
    if not ip:
        print("ginno sync: 没有找到 Tailscale 地址（确认已登录，或设置 GINNO_SYNC_BIND_IP）", file=sys.stderr)
        return 2
    try:
        listener = Listener(State(), ip, int(os.environ.get("GINNO_SYNC_PORT") or port))
    except SyncError as exc:
        print(f"ginno sync: {exc.code} {exc.detail}".strip(), file=sys.stderr)
        return 2
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    print(f"ginno sync: 监听 {ip}:{listener.port}", flush=True)
    await listener.run(stop)
    return 0


# --------------------------------------------------------------------------- #
# listener
# --------------------------------------------------------------------------- #
def _check_bind_ip(ip: str) -> None:
    if ip in ("", "0.0.0.0", "::"):
        raise SyncError(400, "UNSAFE_BIND", "同步监听不允许绑定全部地址")
    if ip.startswith("127.") and os.environ.get("GINNO_SYNC_ALLOW_LOOPBACK") != "1":
        raise SyncError(400, "UNSAFE_BIND", "只有显式设置 GINNO_SYNC_ALLOW_LOOPBACK=1 才能监听环回地址（仅供本机测试）")


def _server(app, **kwargs) -> uvicorn.Server:
    # A reload must not hang on a peer's idle keep-alive connection: without a
    # graceful-shutdown timeout the listener stops accepting new connections
    # for as long as the old ones stay open.
    config = uvicorn.Config(app, log_level="warning", access_log=False, lifespan="off",
                            timeout_graceful_shutdown=1, **kwargs)
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    return server


def _tls_server(app, state: State, ip: str, port: int, bundle: Path, *, mutual: bool = True) -> uvicorn.Server:
    """mutual=False only for the pairing listener: the joiner is by definition
    not trusted yet, and authenticates with the one-time invite secret."""
    certfile, keyfile = ssl_pair(state.identity)
    extra = ({"ssl_cert_reqs": ssl.CERT_REQUIRED, "ssl_ca_certs": str(bundle)} if mutual else {})
    return _server(app, host=ip, port=port, ssl_certfile=certfile, ssl_keyfile=keyfile, **extra)


def free_port() -> int:
    """A TCP port the OS reports free right now (asked by the kernel, not
    ``sync port + 1`` — neighbours get handed consecutive ports)."""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def bind_listener(ip: str, port: int) -> socket.socket:
    """Bind and listen RIGHT NOW, and hand the bound socket to the server.

    "Find a free port, then bind it" is a race: on Linux the ephemeral range
    overlaps what ``free_port()`` hands out, so an unrelated outgoing
    connection can take the port in between and the server dies at startup
    with uvicorn's STARTUP_FAILURE. Binding first removes the gap, and a port
    that really is taken becomes a clear error instead of a traceback."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((ip, int(port)))
        sock.listen(128)
    except OSError as exc:
        sock.close()
        raise SyncError(400, "PORT_IN_USE",
                        f"端口 {port} 已被占用（{exc.strerror or exc}）") from exc
    sock.setblocking(False)
    return sock


async def _wait_port(ip: str, port: int, timeout_s: float = 10.0) -> bool:
    """True once something accepts on ip:port (used before we tell the other
    side where to connect)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            _, writer = await asyncio.open_connection(ip, port)
            writer.close()
            await writer.wait_closed()
            return True
        except OSError:
            await asyncio.sleep(0.1)
    return False


async def _wait_socket(path: Path) -> None:
    for _ in range(200):
        if path.exists():
            os.chmod(path, 0o600)
            return
        await asyncio.sleep(0.05)


class Listener:
    """Runs the mTLS listener + the local control socket until ``stop`` is set.

    The trust bundle is re-read whenever a pairing changes it, so a newly paired
    device is accepted without restarting the process.
    """

    def __init__(self, state: State, ip: str, port: int = PORT):
        _check_bind_ip(ip)
        self.state, self.ip, self.port = state, ip, port
        state.ip, state.port = ip, port

    async def run(self, stop: asyncio.Event) -> None:
        # Fail fast on a taken port, before anything else is started.
        listen = bind_listener(self.ip, self.port)
        sock = control_socket_path()
        if sock.exists():
            sock.unlink()
        control = _server(build_control_app(self.state), uds=str(sock))
        control_task = asyncio.create_task(control.serve())
        await _wait_socket(sock)
        sync_task = None
        try:
            while not stop.is_set():
                bundle = self.state.refresh_trust()
                stamp = bundle.stat().st_mtime_ns
                server = _tls_server(build_sync_app(self.state), self.state, self.ip, self.port, bundle)
                # uvicorn closes a socket it was handed when that server stops,
                # so every (re)start binds a fresh one.
                sync_task = asyncio.create_task(server.serve(sockets=[listen]))
                while not stop.is_set():
                    await asyncio.sleep(0.5)
                    try:
                        if bundle.stat().st_mtime_ns != stamp:
                            break  # peers changed: reload trust anchors
                    except OSError:
                        break
                server.should_exit = True
                await sync_task
                if not stop.is_set():
                    listen = bind_listener(self.ip, self.port)
            control.should_exit = True
            await control_task
        finally:
            if sync_task and not sync_task.done():
                sync_task.cancel()
            if sock.exists():
                try:
                    sock.unlink()
                except OSError:
                    pass


async def serve_pairing(state: State, ip: str, port: int, invite: dict, *, timeout_s: float = 300,
                        on_listening=None) -> dict | None:
    """Temporary pairing listener. Returns the new peer once someone joins, or
    None when the invite expired / nobody came. ``on_listening`` runs once the
    port accepts connections — the invite code must not be shared before that."""
    _check_bind_ip(ip)
    state.ip, state.port = ip, int(invite.get("main_port") or port - 1)
    state.pair_secret, state.pair_exp = invite["secret"], float(invite["exp"])
    done = asyncio.Event()
    start = time.time() - 1

    app = build_pairing_app(state)

    @app.middleware("http")
    async def _on_paired(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        if request.url.path == "/sync/v1/pair" and response.status_code == 200:
            done.set()  # the handler stored the peer; run() returns once the listener stops
        return response
    listen = bind_listener(ip, port)  # before the code is shared with anyone
    server = _tls_server(app, state, ip, port, state.refresh_trust(), mutual=False)
    task = asyncio.create_task(server.serve(sockets=[listen]))
    if on_listening:
        on_listening()
    try:
        await done.wait() if timeout_s <= 0 else await asyncio.wait_for(done.wait(), timeout_s)
    except asyncio.TimeoutError:
        return None
    finally:
        server.should_exit = True
        await task
        state.pair_secret = None
    fresh = [p for p in state.store.peers() if p["paired_at"] >= int(start)]
    return fresh[-1] if fresh else None


# --------------------------------------------------------------------------- #
# client
# --------------------------------------------------------------------------- #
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


def _safe_json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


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


SIDECAR = "http://127.0.0.1:8787"


def sidecar_alive(timeout: float = 1.0) -> bool:
    """Is the desktop app's runtime up on this machine (owning the same data)?"""
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as c:
            return c.get(f"{SIDECAR}/api/health").status_code == 200
    except httpx.HTTPError:
        return False


def home_tag() -> str:
    """Short, non-reversible id of the data dir this process manages."""
    from .. import paths

    return hashlib.sha256(os.fsencode(paths.home())).hexdigest()[:16]


def _sidecar_owns_this_home() -> bool:
    """True only when a desktop runtime is up, speaks /api/sync, AND manages
    the same data dir as this process. Anything else — an older build without
    the endpoint, another Ginno home, a connection error — is a plain "no":
    local operations then run in-process rather than touching a runtime that
    may hold somebody else's data."""
    try:
        with httpx.Client(base_url=SIDECAR, trust_env=False, timeout=1.5) as c:
            resp = c.get("/api/sync/status")
    except httpx.HTTPError:
        return False
    data = _safe_json(resp)
    return resp.status_code == 200 and data.get("home_tag") == home_tag()


def _control_via_sidecar(method: str, path: str, payload: dict | None) -> dict | None:
    """The desktop runtime embeds the sync service: the same local operations
    are served on /api/sync, so the CLI never becomes a second writer."""
    if not _sidecar_owns_this_home():
        return None
    table = {
        ("GET", "/control/status"): ("GET", "/api/sync/status", False),
        ("GET", "/control/inbox"): ("GET", "/api/sync/inbox", False),
        ("POST", "/control/auto-accept"): ("POST", "/api/sync/auto-accept", True),
        ("POST", "/control/unpair"): ("POST", "/api/sync/unpair", True),
        ("POST", "/control/authority"): ("POST", "/api/sync/authority", True),
        ("POST", "/control/remote-turn"): ("POST", "/api/sync/remote-turn", True),
        ("POST", "/control/auto-send"): ("POST", "/api/sync/auto-send", True),
        ("POST", "/control/import"): ("POST", "/api/sync/import", True),
        ("POST", "/control/export"): ("POST", "/api/sync/export", True),
    }
    target = table.get((method, path))
    if target is None:
        m = re.fullmatch(r"/control/inbox/([A-Za-z0-9]+)/(accept|reject)", path)
        if not m:
            return None
        target = ("POST", f"/api/sync/inbox/{m.group(1)}/{m.group(2)}", False)
    verb, route, takes_body = target
    try:
        with httpx.Client(base_url=SIDECAR, trust_env=False, timeout=900.0) as c:
            resp = c.request(verb, route, json=payload if takes_body else None)
    except httpx.HTTPError:
        return None
    if resp.status_code >= 400:
        data = _safe_json(resp)
        detail = data.get("detail") if isinstance(data.get("detail"), dict) else data
        raise SyncError(resp.status_code,
                        str((detail or {}).get("code") or (detail or {}).get("error") or "CONTROL_ERROR"),
                        str((detail or {}).get("detail") or ""))
    data = resp.json()
    if route == "/api/sync/status":
        data["via_sidecar"] = True
    return data


def control(method: str, path: str, payload: dict | None = None, timeout: float = 600.0) -> dict | None:
    """Local operations of the sync service, wherever it runs: the standalone
    listener's control socket, else the desktop runtime's /api/sync. None when
    neither is there (the caller then runs in-process)."""
    sock = control_socket_path()
    if not sock.exists():
        return _control_via_sidecar(method, path, payload)
    try:
        # A Unix socket has no host: any base_url works, the transport ignores it.
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(sock)), base_url="http://ginno-sync",
                          trust_env=False, timeout=timeout) as c:
            resp = c.request(method, path, json=payload)
            data = resp.json()
            if resp.status_code >= 400 and isinstance(data, dict):
                raise SyncError(resp.status_code, str(data.get("error") or "CONTROL_ERROR"),
                                str(data.get("detail") or ""))
            return data
    except httpx.HTTPError:
        return _control_via_sidecar(method, path, payload)
