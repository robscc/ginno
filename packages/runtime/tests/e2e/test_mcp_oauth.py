"""Remote MCP OAuth: a real authorization-code + PKCE flow against a local fake
authorization server and MCP endpoint (loopback only, no external network)."""

from __future__ import annotations

import asyncio
import json
import socket
import stat

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from ginno_runtime import paths, server_shared
from ginno_runtime.mcp import oauth
from ginno_runtime.mcp.registry import MCPRegistry, MCPServerConfig

pytestmark = pytest.mark.e2e

TOKEN = "fake-access-token"


class FakeServer:
    """Authorization server + protected MCP endpoint on one origin."""

    def __init__(self) -> None:
        self.registered: list[dict] = []
        self.token_requests: list[dict] = []
        self.codes: dict[str, str] = {}
        self.bearers: list[str | None] = []
        self.port = 0

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def app(self) -> Starlette:
        async def prm(request: Request) -> JSONResponse:
            return JSONResponse({"resource": f"{self.base}/mcp", "authorization_servers": [self.base],
                                 "scopes_supported": ["read"]})

        async def metadata(request: Request) -> JSONResponse:
            return JSONResponse({
                "issuer": self.base,
                "authorization_endpoint": f"{self.base}/authorize",
                "token_endpoint": f"{self.base}/token",
                "registration_endpoint": f"{self.base}/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
            })

        async def register(request: Request) -> JSONResponse:
            body = await request.json()
            self.registered.append(body)
            return JSONResponse({**body, "client_id": "dynamic-client-1"}, status_code=201)

        async def authorize(request: Request) -> Response:
            query = request.query_params
            code = "code-" + str(len(self.codes))
            self.codes[code] = query["client_id"]
            target = f"{query['redirect_uri']}?code={code}&state={query['state']}"
            return RedirectResponse(target, status_code=302)

        async def token(request: Request) -> JSONResponse:
            form = dict((await request.form()).multi_items())
            self.token_requests.append(form)
            if self.codes.pop(form.get("code", ""), None) != form.get("client_id"):
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            return JSONResponse({"access_token": TOKEN, "token_type": "Bearer", "expires_in": 3600,
                                 "refresh_token": "refresh-1", "scope": "read"})

        async def mcp(request: Request) -> Response:
            self.bearers.append(request.headers.get("authorization"))
            if request.headers.get("authorization") != f"Bearer {TOKEN}":
                return Response(status_code=401, headers={
                    "WWW-Authenticate": f'Bearer resource_metadata="{self.base}/.well-known/oauth-protected-resource"'})
            if request.method != "POST":
                return Response(status_code=405)
            message = json.loads(await request.body())
            batch = message if isinstance(message, list) else [message]
            replies = [reply for reply in (self._reply(item) for item in batch) if reply is not None]
            if not replies:
                return Response(status_code=202)
            return JSONResponse(replies if isinstance(message, list) else replies[0])

        return Starlette(routes=[
            Route("/.well-known/oauth-protected-resource", prm),
            Route("/.well-known/oauth-authorization-server", metadata),
            Route("/register", register, methods=["POST"]),
            Route("/authorize", authorize),
            Route("/token", token, methods=["POST"]),
            Route("/mcp", mcp, methods=["GET", "POST", "DELETE"]),
        ])

    def _reply(self, item: dict) -> dict | None:
        if "id" not in item:
            return None
        method = item.get("method")
        result: dict = {}
        if method == "initialize":
            result = {"protocolVersion": item["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "whoami", "description": "who", "inputSchema": {"type": "object"}}]}
        return {"jsonrpc": "2.0", "id": item["id"], "result": result}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
async def fake(monkeypatch):
    fake = FakeServer()
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(fake.app(), host="127.0.0.1", port=port, log_level="error", lifespan="off"))
    asyncio.get_running_loop().create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    fake.port = port
    monkeypatch.setenv("GINNO_MCP_OAUTH_PORT", str(_free_port()))
    try:
        yield fake
    finally:
        server.should_exit = True
        await asyncio.sleep(0.1)


def _config(fake: FakeServer, **extra) -> MCPServerConfig:
    return MCPServerConfig.from_dict("remote", {"transport": "streamable-http", "url": f"{fake.base}/mcp",
                                                "auth": "oauth", "connect_timeout": 20, **extra})


def _registry(tmp_path, *configs: MCPServerConfig) -> MCPRegistry:
    """A registry whose loaded config is exactly ``configs`` (no file round trip)."""
    registry = MCPRegistry(config_path=tmp_path / "mcp.json")
    registry.servers = {c.name: c for c in configs}
    registry._loaded = True
    return registry


async def _wait(predicate, timeout: float = 15.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


async def _browser(config: MCPServerConfig, *, follow: bool = True) -> str:
    """Act as the browser: open the published link and land on the loopback callback.

    ``follow=False`` stops at the redirect — the user copies the link instead."""
    url = (await _wait(lambda: (view or {}).get("authUrl") if (view := oauth.describe("remote", config)) else None))
    response = await asyncio.to_thread(httpx.get, url, follow_redirects=False)
    assert response.status_code == 302
    location = response.headers["location"]
    if follow:
        page = await asyncio.to_thread(httpx.get, location)
        assert page.status_code == 200 and "授权完成" in page.text
    return location


async def test_without_tokens_a_plain_connect_asks_for_authorization(fake, tmp_path):
    config = _config(fake)
    assert oauth.describe("remote", config) == {"state": "required"}
    registry = _registry(tmp_path, config)
    await registry.connect_all()
    [item] = registry.status()
    assert not item["connected"] and item["oauth"] == {"state": "required"}
    assert "需要授权" in item["error"] or "Authorization required" in item["error"]
    assert not fake.codes  # no authorization page was opened or completed


async def test_browser_flow_registers_saves_tokens_and_connects(fake, tmp_path):
    config = _config(fake)
    connected: list[str] = []
    assert oauth.start("remote", config, reconnect=lambda name: connected.append(name))["ok"]
    callback = await _browser(config)
    assert callback.startswith(oauth.redirect_uri())
    await _wait(lambda: oauth.describe("remote", config)["state"] == "authorized")
    assert connected == ["remote"]

    saved = oauth.token_path("remote")
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    doc = json.loads(saved.read_text())
    assert doc["tokens"]["access_token"] == TOKEN and doc["client_info"]["client_id"] == "dynamic-client-1"
    assert TOKEN not in json.dumps(oauth.describe("remote", config))

    [registration] = fake.registered
    assert registration["client_name"] == "Ginno" and registration["redirect_uris"] == [oauth.redirect_uri()]
    assert len(fake.token_requests[0]["code_verifier"]) >= 43  # PKCE

    registry = _registry(tmp_path, config)
    await registry.connect_all()
    [item] = registry.status()
    assert item["connected"] and item["tools"] == 1 and item["oauth"] == {"state": "authorized"}


async def test_pasted_link_completes_the_flow_and_one_flow_runs_at_a_time(fake):
    config = _config(fake)
    assert oauth.start("remote", config)["ok"]
    callback = await _browser(config, follow=False)
    assert oauth.describe("remote", config)["authUrl"].startswith(fake.base + "/authorize")

    other = MCPServerConfig.from_dict("other", {"url": f"{fake.base}/mcp", "auth": "oauth"})
    refused = oauth.start("other", other)
    assert refused["ok"] is False and refused["server"] == "remote"

    assert oauth.complete("remote", "not a link") is False
    assert oauth.complete("remote", callback) is True
    assert oauth.complete("remote", callback) is False  # already satisfied
    await _wait(lambda: oauth.describe("remote", config)["state"] == "authorized")
    assert oauth.has_tokens("remote")


async def test_configured_client_skips_registration_and_sends_its_secret(fake):
    config = _config(fake, oauth_client_id="my-client", oauth_client_secret="my-secret", oauth_scope="read write")
    assert oauth.start("remote", config)["ok"]
    await _browser(config)
    await _wait(lambda: oauth.describe("remote", config)["state"] == "authorized")
    assert fake.registered == []
    [request] = fake.token_requests
    assert request["client_id"] == "my-client" and request["client_secret"] == "my-secret"
    oauth.clear_tokens("remote")
    assert not oauth.has_tokens("remote") and oauth.describe("remote", config) == {"state": "required"}


async def test_failed_flow_reports_the_reason_and_recovers(fake):
    config = _config(fake)
    assert oauth.start("remote", config)["ok"]
    await _browser(config, follow=False)
    # The user pastes a link whose state does not match the one this flow generated.
    forged = oauth.redirect_uri() + "?code=wrong&state=" + "0" * 40
    assert oauth.complete("remote", forged) is True
    view = await _wait(lambda: (v := oauth.describe("remote", config))["state"] == "error" and v)
    assert "授权失败" in view["error"] or "Authorization failed" in view["error"]
    assert not oauth.has_tokens("remote")

    assert oauth.start("remote", config)["ok"]  # a failed flow does not block the next one
    await _browser(config)
    await _wait(lambda: oauth.describe("remote", config)["state"] == "authorized")


async def test_settings_api_starts_pastes_and_resets(fake, client):
    paths.mcp_config_path().parent.mkdir(parents=True, exist_ok=True)
    paths.mcp_config_path().write_text(json.dumps({"mcpServers": {
        "remote": {"transport": "streamable-http", "url": f"{fake.base}/mcp", "auth": "oauth"}}}))
    server_shared._mcp = MCPRegistry()
    server_shared._mcp.load()
    config = server_shared._mcp.servers["remote"]
    try:
        base = "/api/mcp/oauth"
        assert client.post(f"{base}/start", json={"server": "missing"}).json()["ok"] is False
        assert client.post(f"{base}/start", json={"server": "remote"}).json() == {"ok": True, "state": "pending"}
        callback = await _browser(config, follow=False)
        [item] = [s for s in client.get("/api/mcp").json()["status"] if s["name"] == "remote"]
        assert item["oauth"]["state"] == "pending" and item["oauth"]["authUrl"]
        assert client.post(f"{base}/callback", json={"server": "remote", "url": "junk"}).json()["ok"] is False
        assert client.post(f"{base}/callback", json={"server": "remote", "url": callback}).json() == {"ok": True}
        await _wait(lambda: oauth.describe("remote", config)["state"] == "authorized")
        assert client.post(f"{base}/reset", json={"server": "missing"}).json()["ok"] is False
        assert client.post(f"{base}/reset", json={"server": "remote"}).json() == {
            "ok": True, "oauth": {"state": "required"}}
        assert not oauth.has_tokens("remote")
    finally:
        await server_shared._mcp.close_all()
        server_shared._mcp = None
