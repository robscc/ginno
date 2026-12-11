"""OAuth 2.1 authorization for remote MCP servers (experimental).

A remote server declared with ``"auth": "oauth"`` authenticates through the
MCP Python SDK's ``OAuthClientProvider``: on a 401 it discovers the
authorization server, registers the client (dynamic registration, or a
pre-registered ``oauth_client_id``), runs the authorization-code + PKCE flow,
stores tokens and refreshes them.

The SDK ships the protocol but no browser or callback handling, so this module
provides both:

* ``FileTokenStorage`` — tokens and client information per server, under
  ``~/.ginno/mcp/oauth/<server>.json`` (mode 0600).
* ``start_flow`` — the interactive flow the settings page starts. The
  authorization URL is published for the frontend to open; the result arrives
  either on the loopback callback server or through a pasted redirect URL.
* Non-interactive connects (startup, reconnect, probe) never open a browser:
  when authorization is missing or expired they fail with a clear message and
  the settings page shows an "authorize" action.

Only one interactive flow runs at a time: the redirect URI uses a fixed
loopback port, which many authorization servers require to match the
registered value.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from mcp.client.auth import OAuthClientProvider
from mcp.client.auth.oauth2 import TokenStorage
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

from .. import paths
from ..lang import t

log = logging.getLogger(__name__)

AUTH_OAUTH = "oauth"
FLOW_TIMEOUT_S = 300.0
# A pasted value longer than this is not a redirect URL or a code.
PASTE_MAX_CHARS = 4096


class OAuthAuthorizationRequired(RuntimeError):
    """Authorization is missing or expired and cannot be requested here."""


def redirect_port() -> int:
    try:
        return int(os.environ.get("GINNO_MCP_OAUTH_PORT") or 53682)
    except ValueError:
        return 53682


def redirect_uri() -> str:
    return f"http://localhost:{redirect_port()}/callback"


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "server"


def token_path(name: str) -> Path:
    return paths.mcp_config_path().parent / "oauth" / f"{_slug(name)}.json"


def has_tokens(name: str) -> bool:
    try:
        return bool(json.loads(token_path(name).read_text()).get("tokens"))
    except (OSError, ValueError):
        return False


class FileTokenStorage(TokenStorage):
    """``TokenStorage`` backed by one JSON file per server (0600, atomic write)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._doc: dict[str, Any] | None = None

    def seed(self, client_info: OAuthClientInformationFull) -> None:
        """Use a configured client, keeping any stored tokens."""
        self._doc = {"tokens": self._load().get("tokens"), "client_info": client_info.model_dump(mode="json")}

    def _load(self) -> dict[str, Any]:
        if self._doc is None:
            try:
                loaded = json.loads(self.path.read_text())
                self._doc = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                self._doc = {}
        return self._doc

    def _save(self) -> None:
        doc = self._load()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=2))
        tmp.chmod(0o600)
        tmp.replace(self.path)

    async def get_tokens(self) -> OAuthToken | None:
        raw = self._load().get("tokens")
        return OAuthToken.model_validate(raw) if isinstance(raw, dict) else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self._load()["tokens"] = tokens.model_dump(mode="json")
        self._save()

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        raw = self._load().get("client_info")
        return OAuthClientInformationFull.model_validate(raw) if isinstance(raw, dict) else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self._load()["client_info"] = client_info.model_dump(mode="json")
        self._save()

    def clear(self) -> None:
        self._doc = {}
        try:
            self.path.unlink()
        except OSError:
            pass


def clear_tokens(name: str) -> None:
    FileTokenStorage(token_path(name)).clear()
    _outcomes.pop(name, None)


def _client_metadata() -> OAuthClientMetadata:
    return OAuthClientMetadata(
        client_name="Ginno",
        redirect_uris=[redirect_uri()],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        # PKCE is always sent; this is the method for servers that also issue a secret.
        token_endpoint_auth_method="client_secret_post",
    )


def _preregistered(cfg: Any) -> OAuthClientInformationFull | None:
    if not cfg.oauth_client_id:
        return None
    secret = cfg.oauth_client_secret or None
    return OAuthClientInformationFull(
        client_id=cfg.oauth_client_id,
        client_secret=secret,
        redirect_uris=[redirect_uri()],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="client_secret_post" if secret else "none",
        client_name="Ginno",
    )


class _Flow:
    """One interactive authorization: published URL, loopback listener, resolved callback."""

    def __init__(self, server: str) -> None:
        self.server = server
        self.active = False
        self.auth_url: str | None = None
        self.future: asyncio.Future[tuple[str, str | None]] = asyncio.get_running_loop().create_future()
        self.listener: asyncio.AbstractServer | None = None

    async def publish(self, url: str) -> None:
        self.auth_url = url
        if self.listener is None:
            # Loopback only: the callback carries the authorization code.
            self.listener = await asyncio.start_server(self._handle, "127.0.0.1", redirect_port())

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
        except (asyncio.LimitOverrunError, asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
            head = b""
        parts = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
        target = parts[1] if len(parts) >= 2 else ""
        ok = urlparse(target).path == "/callback" and self.resolve(target)
        body = (
            "<html><head><meta charset='utf-8'><title>Ginno</title></head>"
            "<body style='font-family:system-ui;padding:40px;color:#1a1a1a'>"
            + ("授权完成，可以关闭此页返回 Ginno。" if ok else "链接无效或授权已超时，请回到 Ginno 重试。")
            + "</body></html>"
        ).encode("utf-8")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body
        )
        try:
            await writer.drain()
        except OSError:
            pass
        writer.close()

    def resolve(self, value: str) -> bool:
        """Accept a redirect URL or a bare code; True when it satisfied this flow.

        The SDK compares the returned state with the one it generated, so a
        pasted value can never complete a different flow."""
        if self.future.done():
            return False
        query = parse_qs(urlparse(value).query) if "://" in value or "?" in value else {}
        code = query.get("code", [None])[0]
        state = (query.get("state") or [None])[0]
        if not code and "://" not in value and "?" not in value:
            # A bare authorization code: opaque, no whitespace, not a sentence.
            stripped = value.strip()
            code = stripped if 8 <= len(stripped) <= 512 and not any(ch.isspace() for ch in stripped) else None
        if not code or "error" in query:
            return False
        self.future.set_result((code, state))
        return True

    async def close(self) -> None:
        if self.listener is not None:
            self.listener.close()
            self.listener = None


_flows: dict[str, _Flow] = {}
# Last outcome per server: "authorized" after a successful interactive flow,
# otherwise the reason authorization is missing, rejected or expired.
_outcomes: dict[str, str] = {}
AUTH_OK = "authorized"
_pending: _Flow | None = None


def is_oauth(cfg: Any) -> bool:
    return str(getattr(cfg, "auth", "") or "").strip().lower() == AUTH_OAUTH


def storage_for(server: str, cfg: Any) -> FileTokenStorage:
    storage = FileTokenStorage(token_path(server))
    registered = _preregistered(cfg)
    if registered is not None:
        # A configured client always wins over whatever an earlier registration stored.
        storage.seed(registered)
    return storage


def provider_for(server: str, cfg: Any, *, interactive: _Flow | None = None) -> OAuthClientProvider:
    """Build the SDK auth provider. ``interactive`` is the running flow, if any."""
    storage = storage_for(server, cfg)
    metadata = _client_metadata().model_copy(update={"scope": getattr(cfg, "oauth_scope", "") or None})

    async def redirect(url: str) -> None:
        if interactive is None:
            raise OAuthAuthorizationRequired(server)
        await interactive.publish(url)

    async def callback() -> tuple[str, str | None]:
        assert interactive is not None
        return await interactive.future

    return OAuthClientProvider(
        server_url=cfg.url, client_metadata=metadata, storage=storage,
        redirect_handler=redirect, callback_handler=callback, timeout=FLOW_TIMEOUT_S,
    )


async def _validate(server: str, cfg: Any, flow: _Flow) -> int:
    """One authenticated connection: the SDK completes the flow and stores the tokens."""
    from mcp import ClientSession

    from .registry import _connect_session

    auth = provider_for(server, cfg, interactive=flow)
    async with asyncio.timeout(FLOW_TIMEOUT_S), AsyncExitStack() as stack:
        read, write = await _connect_session(stack, cfg, auth=auth)
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        return len((await session.list_tools()).tools)


async def _run(flow: _Flow, cfg: Any, reconnect: Any) -> None:
    global _pending
    server = flow.server
    _outcomes.pop(server, None)
    try:
        await _validate(server, cfg, flow)
    except Exception as e:  # noqa: BLE001 — the outcome is reported through status
        while isinstance(e, BaseExceptionGroup):
            e = e.exceptions[0]
        detail = str(e) or type(e).__name__
        _outcomes[server] = t(f"Authorization failed: {detail}", f"授权失败：{detail}")
        log.warning("mcp oauth flow failed server=%s: %s", server, detail)
    else:
        _outcomes[server] = AUTH_OK
        if reconnect is not None:
            try:
                await reconnect(server)
            except Exception:  # noqa: BLE001 — tokens are saved; the next poll reconnects
                log.exception("mcp reconnect after authorization failed server=%s", server)
    finally:
        flow.active = False
        await flow.close()
        if _pending is flow:
            _pending = None


def start(server: str, cfg: Any, *, reconnect: Any = None) -> dict[str, Any]:
    """Begin a flow in the background; the authorization URL follows through ``describe``."""
    global _pending
    if _pending is not None:
        return {"ok": False, "error": "another authorization is still waiting", "server": _pending.server}
    flow = _Flow(server)
    flow.active = True
    _flows[server] = flow
    _pending = flow
    asyncio.get_running_loop().create_task(_run(flow, cfg, reconnect))
    return {"ok": True, "state": "pending"}


def complete(server: str, value: Any) -> bool:
    """Paste-back: hand a redirect URL (or a code) to the running flow."""
    flow = _flows.get(server)
    if not isinstance(value, str) or len(value) > PASTE_MAX_CHARS or flow is None or not flow.active:
        return False
    return flow.resolve(value)


def describe(server: str, cfg: Any) -> dict[str, Any] | None:
    """Settings-page view. Never includes tokens."""
    if not is_oauth(cfg):
        return None
    flow = _flows.get(server)
    if flow is not None and flow.active:
        return {"state": "pending", "authUrl": flow.auth_url}
    outcome = _outcomes.get(server)
    if outcome == AUTH_OK:
        return {"state": "authorized"}
    if outcome:
        return {"state": "error", "error": outcome}
    if has_tokens(server):
        return {"state": "authorized"}
    return {"state": "required"}


def connect_error(server: str, cfg: Any) -> str | None:
    """Why a non-interactive connect could not authenticate (settings-page text)."""
    outcome = _outcomes.get(server)
    if outcome and outcome != AUTH_OK:
        return outcome
    if has_tokens(server):
        return t("Authorization expired or rejected: sign in to this MCP server again.",
                 "授权已失效或被拒绝：请重新登录此 MCP 服务器。")
    return t("Authorization required: sign in to this MCP server from Settings → MCP.",
             "需要授权：请在 设置 → MCP 中登录此服务器。")
