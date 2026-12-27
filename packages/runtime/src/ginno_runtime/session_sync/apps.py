"""The three sync FastAPI apps + session export/import + authority plumbing.

Split out of ``session_sync/service.py`` (pure structural move — no behavior
change): request authentication, the shareable-session catalogue, snapshot
import/export, handoff authority bookkeeping and the mTLS / pairing / local
control-socket apps. ``service.py`` re-exports every name here.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from typing import Annotated

from fastapi import Body, FastAPI, Request
from pydantic import BaseModel

from . import authority
from . import snapshot as snap
from .identity import (
    body_hash,
    device_id_of,
    signed_text,
    verify_signature,
)
from .peer import PeerClient
from .protocol import (
    CLOCK_SKEW_S,
    MAX_BODY,
    SyncError,
    State,
    _app,
    _log,
    json_loads,
)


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
