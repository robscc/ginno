"""``/api/sync`` — 跨设备会话同步在桌面 sidecar 内的入口。

本地 8787 上的这些接口只服务本机界面与 CLI；对远端暴露的仍是 ``session_sync``
自己的 mTLS 监听（两者完全分开：远端拿不到这里的任何东西）。

监听器就跑在这个进程里（用户在设置里打开后），所以数据目录始终只有 sidecar
一个写者——命令行 ``ginno sync`` 检测到控制接口存在时会自动改为调用它。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel

from .. import paths
from ..session_sync import auto, files as sync_files, service
from ..session_sync.identity import tailscale_ipv4
from ..session_sync.service import PORT, SyncError
from ..session_meta import _find_meta, _session_meta_list

_log = logging.getLogger("ginno.session_sync")
router = APIRouter(prefix="/api/sync", tags=["sync"])

_listener: dict[str, Any] = {"task": None, "stop": None, "state": None, "error": ""}
_pairing: dict[str, Any] = {"task": None, "code": "", "result": None, "error": "", "started": 0.0}


def _state() -> service.State:
    running = _listener.get("state")
    return running if running is not None else service.State()


def _project_slugs() -> list[str]:
    root = paths.home() / "projects"
    try:
        return sorted(p.name for p in root.iterdir() if p.is_dir())
    except OSError:
        return ["default"]


def locate_session(session_id: str) -> tuple[str, dict] | None:
    """(slug, meta) of a shareable local session, in any project."""
    found = _find_meta(session_id)
    if not found:
        return None
    meta, slug = found
    if meta.get("type") not in (None, "main", "quick") or meta.get("remote_peer") or meta.get("channel"):
        return None
    return slug, meta


def all_shareable_sessions() -> list[dict]:
    out = []
    for slug in _project_slugs():
        for row in service.shareable_sessions(slug):
            out.append({**row, "project": slug})
    out.sort(key=lambda r: r.get("updated_at") or 0, reverse=True)
    return out


async def _snapshot_anywhere(session_id: str) -> dict:
    located = locate_session(session_id)
    if not located:
        raise SyncError(404, "NOT_FOUND", "没有这个会话，或它不能被共享")
    state = _state()
    state.slug = located[0]
    return await service._snapshot_for(state, session_id)


def _public_peer(p: dict) -> dict:
    return {k: v for k, v in p.items() if k != "cert_pem"}


async def start_listener() -> dict:
    """Start the mTLS listener inside this process (idempotent)."""
    if _listener["task"] and not _listener["task"].done():
        return {"ok": True, "already": True}
    ip = await asyncio.to_thread(tailscale_ipv4)
    if not ip:
        raise SyncError(400, "NO_TAILSCALE", "没有找到 Tailscale 地址：确认 Tailscale 已登录")
    state = service.State()
    stop = asyncio.Event()

    async def run() -> None:
        try:
            await service.Listener(state, ip, PORT).run(stop)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — keep the failure for the status call
            _listener["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            _listener["task"] = None
            _listener["state"] = None

    _listener.update({"error": "", "stop": stop})
    _listener["task"] = asyncio.create_task(run())
    for _ in range(100):  # the control socket is the "it is up" signal
        # Off the loop: the listener answers on THIS loop, so a blocking
        # request made on it would wait for itself.
        if _listener["task"] is None or await asyncio.to_thread(service.control, "GET", "/control/status"):
            break
        await asyncio.sleep(0.05)
    if _listener["task"] is None:
        raise SyncError(500, "LISTENER_FAILED", _listener["error"] or "监听启动失败")
    _listener["state"] = state
    return {"ok": True, "ip": ip, "port": PORT}


def stop_listener() -> dict:
    task, stop = _listener.get("task"), _listener.get("stop")
    if task and not task.done() and stop is not None:
        stop.set()
    return {"ok": True}


async def _wait_stopped() -> None:
    task = _listener.get("task")
    if task:
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001 — best effort
            task.cancel()


# --------------------------------------------------------------------------- #
@router.get("/status")
async def status() -> dict:
    running = _listener.get("state") is not None
    state = _listener.get("state") or service.State()
    offers = state.store.offers()
    return {
        "ok": True,
        # Which data dir this runtime owns — a CLI only routes its local
        # operations here when it manages the SAME home (never another copy's).
        "home_tag": service.home_tag(),
        "device": {k: v for k, v in state.device_info().items() if k != "cert_pem"},
        "listening": running, "ip": state.ip if running else None, "port": state.port if running else None,
        # Status must stay cheap and subprocess-free: the CLI polls it for
        # control-plane detection and the panel polls it every 2s while pairing.
        # The Tailscale probe lives in GET /address instead; while listening we
        # already know the bound address without probing anything.
        "tailscale_ip": state.ip if running else None,
        "auto_start": bool(state.store.get("auto_start", False)),
        "auto_accept": bool(state.store.get("auto_accept", False)),
        "peers": [_public_peer(p) for p in state.store.peers()],
        "inbox": {"pending": sum(1 for o in offers if o["state"] == "pending"), "total": len(offers)},
        "pairing": _pair_status(),
        "error": _listener.get("error") or None,
    }


@router.get("/address")
def address() -> dict:
    """Probe this device's Tailscale IPv4 on demand (sync handler → worker thread).

    Deliberately separate from /status so that status never spawns a
    subprocess or waits on Tailnet state.
    """
    return {"ok": True, "tailscale_ip": tailscale_ipv4()}


@router.get("/sessions")
async def sessions() -> dict:
    return {"ok": True, "sessions": all_shareable_sessions()}


@router.get("/inbox")
async def inbox() -> dict:
    return {"ok": True, "offers": _state().store.offers()}


@router.post("/inbox/{offer_id}/accept")
async def accept(offer_id: str) -> dict:
    try:
        return await service.accept_offer(_state(), offer_id)
    except SyncError as exc:
        raise HTTPException(exc.status, {"ok": False, "error": exc.code, "detail": exc.detail}) from exc


@router.post("/inbox/{offer_id}/reject")
async def reject(offer_id: str) -> dict:
    if not _state().store.offer(offer_id):
        raise HTTPException(404, {"ok": False, "error": "NOT_FOUND", "detail": "没有这条投递"})
    row = _state().store.set_offer_state(offer_id, "rejected")
    return {"ok": True, "state": (row or {}).get("state", "rejected")}


class SendRequest(BaseModel):
    session_id: str
    to: str  # peer name or device id
    follow: bool = False
    mirror: bool = False  # like follow, but the receiver's copy is read-only
    handoff: bool = False  # … and from now on the RECEIVER executes it (we go read-only)
    # … and keep doing this after every turn, until switched off. Not with a
    # handoff: we go read-only, so there is no "our next turn" to sync.
    auto: bool = False
    files: bool = False  # bring the session's uploaded attachments along


class PullRequest(BaseModel):
    peer: str
    session_id: str


class TargetRequest(BaseModel):
    device_id: str


class FlagRequest(BaseModel):
    enabled: bool


class JoinRequest(BaseModel):
    code: str


def _peer(store, name: str) -> dict:
    peer = None
    try:
        peer = store.peer_by_name(name)
    except LookupError as exc:
        raise SyncError(400, "AMBIGUOUS_PEER", str(exc)) from exc
    if not peer:
        matches = [p for p in store.peers() if p["device_id"].startswith(name)]
        peer = matches[0] if len(matches) == 1 else None
    if not peer:
        raise SyncError(404, "UNKNOWN_PEER", f"没有配对过「{name}」这台设备")
    return peer


def _client(peer: dict, state: service.State) -> service.PeerClient:
    return service.PeerClient(peer, state.identity)


@router.post("/send")
async def send(req: Annotated[SendRequest, Body()]) -> dict:
    state = _state()
    peer = _peer(state.store, req.to)
    if req.auto and req.handoff:
        # Refused before anything is built or sent.
        raise SyncError(422, "BAD_REQUEST", "交接之后这台设备不再执行这段对话，没有「每回合自动同步」可设")
    located = locate_session(req.session_id)
    if not located:
        raise SyncError(404, "NOT_FOUND", "没有这个会话，或它不能被共享")
    state.slug = located[0]
    # One builder for every kind of send: plain copy, follow, mirror, handoff.
    payload = await service.export_payload(
        state, req.session_id, follow=req.follow, mirror=req.mirror, handoff=req.handoff, files=req.files)
    client = _client(peer, state)
    try:
        sent = client.send_offer(payload)
    finally:
        client.close()
    rights = service.after_send(
        state, req.session_id, peer, sent,
        auto=("mirror" if req.mirror else "follow") if req.auto else "")
    if req.files:
        # Attachments go after the offer, on their own channel. A file that
        # fails never fails the send itself.
        files_client = service.PeerClient(peer, state.identity, timeout=service.TURN_TIMEOUT_S)
        try:
            rights["files"] = await asyncio.to_thread(sync_files.deliver, files_client, state, payload)
        except SyncError as exc:
            rights["files"] = {"pushed": 0, "failed": [{"path": "*", "reason": exc.code}]}
        finally:
            files_client.close()
        rights["files"]["skipped"] = (payload.get("files") or {}).get("skipped") or []
    return {"ok": True, "peer": _public_peer(peer), **sent, **rights}


@router.post("/pull")
async def pull(req: Annotated[PullRequest, Body()]) -> dict:
    state = _state()
    peer = _peer(state.store, req.peer)
    client = _client(peer, state)
    try:
        payload = await asyncio.to_thread(client.pull_snapshot, req.session_id)
    finally:
        client.close()
    return {"ok": True, "peer": _public_peer(peer),
            "result": await service._import(state, payload, peer["name"], from_device_id=peer["device_id"])}


@router.post("/listener")
async def listener(req: Annotated[FlagRequest, Body()]) -> dict:
    state = _state()
    state.store.set("auto_start", req.enabled)
    if req.enabled:
        try:
            return await start_listener()
        except SyncError as exc:
            state.store.set("auto_start", False)
            raise HTTPException(exc.status, {"ok": False, "error": exc.code, "detail": exc.detail}) from exc
    stop_listener()
    await _wait_stopped()
    return {"ok": True}


@router.post("/auto-accept")
async def auto_accept(req: Annotated[FlagRequest, Body()]) -> dict:
    _state().store.set("auto_accept", req.enabled)
    return {"ok": True, "auto_accept": req.enabled}


class ExportRequest(BaseModel):
    session_id: str
    follow: bool = False
    mirror: bool = False
    handoff: bool = False
    files: bool = False


class AutoSendRequest(service.AutoSendRequest):
    pass


@router.post("/auto-send")
async def auto_send(req: Annotated[AutoSendRequest, Body()]) -> dict:
    """After every turn, send this session's new messages to one device."""
    try:
        if req.off:
            return {"ok": True, "session_id": req.session_id, "auto": False,
                    "removed": auto.clear_auto(req.session_id)}
        if not req.to_device_id:
            raise SyncError(422, "BAD_REQUEST", "缺少目标设备")
        peer = _peer(_state().store, req.to_device_id)
        if not auto.set_auto(req.session_id, to_device_id=peer["device_id"], to_device=peer["name"],
                             access=req.access, files=req.files):
            raise SyncError(404, "NOT_FOUND", "会话不存在或无法加载")
    except SyncError as exc:
        raise HTTPException(exc.status, {"ok": False, "error": exc.code, "detail": exc.detail}) from exc
    return {"ok": True, "session_id": req.session_id, "auto": True, "to": peer["name"], "files": req.files}


class RemoteTurnRequest(BaseModel):
    session_id: str
    prompt: str
    turn_id: str = ""


class AuthorityRequest(BaseModel):
    session_id: str
    writable: bool
    epoch: int = 1
    holder: str = ""
    holder_id: str = ""


class ImportRequest(BaseModel):
    payload: dict
    from_device: str = "unknown"
    mode: str = "copy"


@router.post("/export")
async def export(req: Annotated[ExportRequest, Body()]) -> dict:
    located = locate_session(req.session_id)
    if not located:
        raise SyncError(404, "NOT_FOUND", "没有这个会话，或它不能被共享")
    st = _state()
    st.slug = located[0]
    payload = await service.export_payload(st, req.session_id, follow=req.follow, mirror=req.mirror,
                                           handoff=req.handoff, files=req.files)
    return {"ok": True, "payload": payload}


@router.post("/import")
async def do_import(req: Annotated[ImportRequest, Body()]) -> dict:
    try:
        return {"ok": True, "result": await service._import(
            # None lets the payload's own "follow" marker decide.
            _state(), req.payload, req.from_device, mode=None if req.mode == "copy" else req.mode)}
    except SyncError as exc:
        raise HTTPException(exc.status, {"ok": False, "error": exc.code, "detail": exc.detail}) from exc


@router.post("/remote-turn")
async def remote_turn(req: Annotated[RemoteTurnRequest, Body()]) -> dict:
    """Run one turn on the device that holds this conversation (no replay:
    the interactive path replays events itself; this serves the CLI)."""
    from ..session_sync import remote

    try:
        reply = await asyncio.to_thread(remote.continue_on_holder, _state(), req.session_id,
                                        req.prompt, turn_id=req.turn_id)
    except SyncError as exc:
        raise HTTPException(exc.status, {"ok": False, "error": exc.code, "detail": exc.detail}) from exc
    reply.pop("events", None)
    return {"ok": bool(reply.get("ok")), **reply}


@router.post("/authority")
async def authority(req: Annotated[AuthorityRequest, Body()]) -> dict:
    """Record who executes a conversation on this device. Taking it back
    (writable=true) also tells the device that held it, when reachable."""
    try:
        state = _state()
        before = service.authority_of_session(req.session_id) or {}
        data = service.set_local_authority(
            req.session_id, writable=req.writable, epoch=req.epoch, holder=req.holder,
            holder_id=req.holder_id, my_device_id=state.identity.device_id)
    except SyncError as exc:
        raise HTTPException(exc.status, {"ok": False, "error": exc.code, "detail": exc.detail}) from exc
    notified = False
    previous = str(req.holder_id or before.get("holder_id") or "")
    if req.writable and previous:
        peer = state.store.peer(previous)
        if peer:
            await asyncio.to_thread(service.push_authority, state, peer)
            notified = True
    return {**data, "notified": notified}


@router.post("/unpair")
async def unpair(req: Annotated[TargetRequest, Body()]) -> dict:
    state = _state()
    removed = state.store.remove_peer(req.device_id)
    state.refresh_trust()
    # Not "ok:false": an unknown device is not a failed request, and ok:false
    # is the runtime's error-document shape (the client would raise on it).
    return {"ok": True, "removed": bool(removed)}


def _pair_status() -> dict:
    task = _pairing.get("task")
    active = bool(task and not task.done())
    return {"active": active, "code": _pairing["code"] if active else "",
            "result": _pairing.get("result"), "error": _pairing.get("error") or None,
            "expires_in_s": max(0, int(300 - (time.time() - _pairing["started"]))) if active else 0}


def _public_pair(result: dict | None) -> dict | None:
    return result and {k: v for k, v in result.items() if k != "cert_pem"}


@router.post("/pair/invite")
async def pair_invite() -> dict:
    """Create an invite and wait for the other side IN THE BACKGROUND: the
    caller polls ``/status`` → ``pairing`` for the code and the outcome."""
    if _pairing["task"] and not _pairing["task"].done():
        return {"ok": True, "pairing": _pair_status()}
    ip = await asyncio.to_thread(tailscale_ipv4)
    if not ip:
        raise HTTPException(400, {"ok": False, "error": "NO_TAILSCALE", "detail": "没有找到 Tailscale 地址：确认 Tailscale 已登录"})
    state = _state()
    pair_port = service.free_port()
    code, invite = service.create_invite(state, ip, port=pair_port, main_port=PORT, ttl_s=300)
    _pairing.update({"code": code, "result": None, "error": "", "started": time.time()})

    async def run() -> None:
        try:
            _pairing["result"] = _public_pair(
                await service.serve_pairing(state, ip, pair_port, invite, timeout_s=300))
        except Exception as exc:  # noqa: BLE001 — reported through /status
            _pairing["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            _pairing["code"] = ""

    _pairing["task"] = asyncio.create_task(run())
    # Must be ASYNC waiting: the pairing listener starts on this very loop, so a
    # blocking wait here would hold the loop and starve the thing it waits for.
    deadline = time.time() + 10
    while not _pairing["task"].done() and time.time() < deadline:
        if await service._wait_port(ip, pair_port, timeout_s=0.2):
            break
    return {"ok": True, "pairing": _pair_status()}


@router.post("/pair/join")
async def pair_join(req: Annotated[JoinRequest, Body()]) -> dict:
    ip = await asyncio.to_thread(tailscale_ipv4)
    if not ip:
        raise HTTPException(400, {"ok": False, "error": "NO_TAILSCALE", "detail": "没有找到 Tailscale 地址：确认 Tailscale 已登录"})
    state = _state()
    try:
        peer = await asyncio.to_thread(service.join, req.code.strip(), my_ip=ip, my_port=PORT,
                                       identity=state.identity, store=state.store)
    except SyncError as exc:
        raise HTTPException(exc.status, {"ok": False, "error": exc.code, "detail": exc.detail}) from exc
    return {"ok": True, "peer": _public_peer(peer)}
