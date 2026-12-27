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
import os
import re
import signal
import socket
import ssl
import sys
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import Request

from .identity import ssl_pair, tailscale_ipv4
from .store import Store  # noqa: F401  (re-export of the historical namespace)

from .apps import (  # noqa: F401  (re-export of the historical namespace)
    TURN_TIMEOUT_S,
    AuthorityRequest,
    AutoSendRequest,
    ExportRequest,
    ImportRequest,
    PairRequest,
    RemoteTurnRequest,
    _authenticate,
    _body,
    _import,
    _notify_yielded,
    _own_session,
    _project_for,
    _snapshot_for,
    accept_offer,
    after_send,
    authority_entries,
    authority_of_session,
    build_control_app,
    build_pairing_app,
    build_sync_app,
    export_payload,
    push_authority,
    set_local_authority,
    shareable_sessions,
)
from .peer import (  # noqa: F401  (re-export of the historical namespace)
    PeerClient,
    _client_context,
    _pinned_context,
    create_invite,
    join,
)
from .protocol import (  # noqa: F401  (re-export of the historical namespace)
    CLOCK_SKEW_S,
    MAX_BODY,
    PAIR_PORT,
    PORT,
    PROTOCOL,
    State,
    SyncError,
    _app,
    _check_bind_ip,
    _err,
    _safe_json,
    _log,
    control_socket_path,
    json_loads,
)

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
