"""Shared primitives for the device-to-device sync service.

Split out of ``session_sync/service.py`` (pure structural move): the wire
constants, the ``SyncError`` type + JSON error helper, the FastAPI factory and
the exception handler, the control-socket path, the shared ``State``, the
lenient JSON body parser, the safe httpx response decoder and the bind-address
guard. Kept in a leaf module so the peer client (``peer.py``), the three apps
(``apps.py``) and ``service.py`` can all import them without a cycle;
``service.py`` re-exports every name, so the historical import surface
(``from ginno_runtime.session_sync.service import SyncError`` etc.) is
unchanged.
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import snapshot as snap
from .identity import Identity, write_trust_bundle
from .store import Store


_log = logging.getLogger("ginno.session_sync")
PROTOCOL = 1
PORT = 18789
PAIR_PORT = PORT + 1
CLOCK_SKEW_S = 120
MAX_BODY = snap.MAX_BYTES + 1024 * 1024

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

def json_loads(text: str | bytes):
    import json

    return json.loads(text)

def _check_bind_ip(ip: str) -> None:
    if ip in ("", "0.0.0.0", "::"):
        raise SyncError(400, "UNSAFE_BIND", "同步监听不允许绑定全部地址")
    if ip.startswith("127.") and os.environ.get("GINNO_SYNC_ALLOW_LOOPBACK") != "1":
        raise SyncError(400, "UNSAFE_BIND", "只有显式设置 GINNO_SYNC_ALLOW_LOOPBACK=1 才能监听环回地址（仅供本机测试）")

def _safe_json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}
