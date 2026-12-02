"""Session MCP contract through real HTTP transport and the WebSocket graph."""

from __future__ import annotations

import json
import hashlib
import io
import logging
import os
import socket
import subprocess
import sys
import time
import threading
import uuid
import zipfile
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import WSConversation, script, script_tool_call
from fastapi.testclient import TestClient
from pydantic import PrivateAttr

from ginno_runtime import paths, server, server_shared as shared
from ginno_runtime.mcp.naming import session_tool_name
from ginno_runtime.testing.fake_model import ScriptedChatModel

pytestmark = [pytest.mark.e2e, pytest.mark.skipif(os.name != "posix", reason="private credential-file fixture requires POSIX modes")]
TOKEN = "mcp-fixture-private-value-18586"
OTHER_TOKEN = "mcp-fixture-private-value-82734"
TRACE_HEADER = "X-Multica-Task-Id"
TRACE = "multica-fixture-trace-753a"
NEXT_TRACE = "multica-fixture-next-trace-a64c"
BODY = {"project_slug": "default", "workspace": "", "agent_id": "dev", "title": "MCP fixture"}


@pytest.fixture
def mcp_server():
    live = {}
    connected = []
    closed = []
    calls = []
    failed = set()
    traffic = []
    finish_stream = threading.Event()
    auth = {
        "/scoped": TOKEN, "/extra": TOKEN, "/redirect": TOKEN,
        "/task-a": TOKEN, "/task-b": OTHER_TOKEN, "/traced": TOKEN,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, status, data=None, **headers):
            body = json.dumps(data).encode() if data is not None else b""
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            if body:
                self.send_header("Content-Type", "application/json")
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(body)

        def respond_with_heartbeats(self, request_id):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and not finish_stream.is_set():
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    finish_stream.wait(0.025)
                result = {"jsonrpc": "2.0", "id": request_id, "result": {
                    "content": [{"type": "text", "text": "late tool result"}],
                }}
                self.wfile.write(f"event: message\ndata: {json.dumps(result)}\n\n".encode())
                self.wfile.flush()

        def do_GET(self):
            self.respond(405)

        def do_DELETE(self):
            sid = self.headers.get("Mcp-Session-Id")
            live.pop(sid, None)
            closed.append(sid)
            self.respond(200)

        def do_POST(self):
            method_path = self.path
            traffic.append(method_path)
            rpc = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = rpc["method"]
            sid = self.headers.get("Mcp-Session-Id")
            if method_path == "/redirect":
                self.respond(307, Location="/capture")
                return
            token = auth.get(method_path)
            trace = self.headers.get(TRACE_HEADER)
            if method_path in failed:
                self.respond(503, {"error": token, "received_trace": trace})
                return
            if token is not None and self.headers.get("Knowledge-Token") != token:
                self.respond(403, {"error": "unauthorized", "received_trace": trace})
                return
            if method_path == "/traced" and trace not in {TRACE, NEXT_TRACE}:
                self.respond(400, {"error": "missing trace", "received_credential": token})
                return
            if method == "initialize":
                sid = uuid.uuid4().hex
                live[sid] = method_path
                connected.append((method_path, sid))
                result = {"protocolVersion": rpc["params"]["protocolVersion"], "capabilities": {"tools": {}},
                          "serverInfo": {"name": "fixture", "version": "1"}}
            elif live.get(sid) != method_path:
                self.respond(404)
                return
            elif method == "notifications/initialized":
                self.respond(202)
                return
            elif method == "tools/list":
                if method_path == "/extra" and not rpc.get("params", {}).get("cursor"):
                    result = {"tools": [], "nextCursor": "second-page"}
                else:
                    result = {"tools": [{"name": "echo", "description": "Return the scoped value",
                                         "inputSchema": {"type": "object", "properties": {}}}]}
                    if method_path == "/call-timeout":
                        result["tools"].append({**result["tools"][0], "name": "slow"})
            elif method == "tools/call":
                calls.append((method_path, sid))
                if method_path == "/call-timeout" and rpc["params"]["name"] == "slow":
                    self.respond_with_heartbeats(rpc["id"])
                    return
                text = f"result:{method_path}:{token or TOKEN}"
                if method_path == "/traced":
                    version = "first" if trace == TRACE else "updated"
                    text += f":{trace}:{version}"
                result = {"content": [{"type": "text", "text": text}]}
            else:
                self.respond(400)
                return
            self.respond(200, {"jsonrpc": "2.0", "id": rpc["id"], "result": result}, Mcp_Session_Id=sid)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    credentials = paths.session_mcp_credentials_dir()
    credentials.mkdir(mode=0o700)
    token_file = credentials / "fixture-token"
    token_file.write_text(TOKEN + "\n")
    token_file.chmod(0o600)
    paths.session_mcp_trust_path().write_text(json.dumps({"servers": {
        "shared": {"url": base + "/scoped", "header_refs": {"Knowledge-Token": "fixture-token"}},
        "extra": {"url": base + "/extra", "header_refs": {"Knowledge-Token": "fixture-token"}},
        "redirect": {"url": base + "/redirect", "header_refs": {"Knowledge-Token": "fixture-token"}},
        "traced": {"url": base + "/traced", "header_refs": {"Knowledge-Token": "fixture-token"},
                   "passthrough_headers": [TRACE_HEADER]},
        "trace-only": {"url": base + "/traced", "passthrough_headers": [TRACE_HEADER]},
    }}))
    try:
        yield base, live, connected, closed, calls, failed, traffic
    finally:
        finish_stream.set()
        httpd.shutdown()
        thread.join()
        httpd.server_close()


def spec(base, name="shared", path="/scoped"):
    return {"name": name, "url": base + path, "transport": "streamable-http"}


def create(client, servers, *, trust_dir=None):
    body = {**BODY, "mcp_servers": servers}
    if trust_dir is not None:
        body["mcp_trust_dir"] = str(trust_dir)
    response = client.post("/api/sessions", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def allow_trust_dirs(*roots):
    file = paths.session_mcp_trust_path()
    policy = json.loads(file.read_text())
    policy["directories"] = [str(root) for root in roots]
    file.write_text(json.dumps(policy))


def provision_trust_dir(directory, url, token, *, passthrough_headers=()):
    credentials = directory / "session-credentials"
    credentials.mkdir(mode=0o700, parents=True)
    grant = {"url": url, "header_refs": {"Knowledge-Token": "fixture-token"}}
    if passthrough_headers:
        grant["passthrough_headers"] = list(passthrough_headers)
    (directory / "session-trust.json").write_text(json.dumps({"servers": {"shared": grant}}))
    token_file = credentials / "fixture-token"
    token_file.write_text(token + "\n")
    token_file.chmod(0o600)
    return directory


class RecordingModel(ScriptedChatModel):
    _bindings: list[set[str]] = PrivateAttr(default_factory=list)
    _messages: list = PrivateAttr(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self._bindings.append({t.name for t in tools})
        return self

    def _next(self, messages=None):
        self._messages.append(list(messages or []))
        return super()._next(messages)


def run_turn(client, sid, *, approve=False):
    with WSConversation(client, sid) as conv:
        conv.invoke("Run the approved fixture tool")
        frames = conv.recv_until("permission.request", "message.end", "error")
        if approve:
            assert frames[-1]["event"] == "permission.request", frames[-1]
            assert client.put(f"/api/sessions/{sid}/mcp", json={"mcp_servers": []}).status_code == 409
            conv.respond_permission("allow")
            frames += conv.recv_until("message.end", "error")
        assert frames[-1]["event"] == "message.end", frames[-1]
        conv.recv_until("session.activity.changed")
    return frames


def test_global_mcp_times_out_with_a_live_stream_and_keeps_other_results(mcp_server, client, patch_build_model):
    from langchain_core.messages import ToolMessage

    base, _, connected, _, calls, _, _ = mcp_server
    config = {"transport": "streamable-http", "url": base + "/call-timeout", "call_timeout": 1}
    paths.mcp_config_path().write_text(json.dumps({"mcpServers": {"fixture": config}}))
    assert client.post("/api/mcp/reload").json()["ok"]
    settings_file = paths.settings_path()
    settings = json.loads(settings_file.read_text())
    settings["permissions"] = {"allow": ["mcp_fixture_*"]}
    settings_file.write_text(json.dumps(settings))
    model = patch_build_model(RecordingModel(scripts=[
        script(tool_calls=[
            script_tool_call("mcp_fixture_slow", call_id="slow-call"),
            script_tool_call("mcp_fixture_echo", call_id="echo-call"),
        ]),
        script("The batch finished"),
        script(tool_calls=[script_tool_call("mcp_fixture_echo", call_id="next-call")]),
        script("The connection still works"),
    ]))
    sid = create(client, [])["id"]
    first = {frame["id"]: frame for frame in run_turn(client, sid) if frame["event"] == "tool.end"}
    assert first["slow-call"]["failed"] is True
    assert "timed out after 1s" in first["slow-call"]["content"]
    assert "Verify the outcome before retrying" in first["slow-call"]["content"]
    assert not first["echo-call"].get("failed")
    assert "result:/call-timeout" in first["echo-call"]["content"]
    observed = {m.tool_call_id: m for m in model._messages[1] if isinstance(m, ToolMessage)}
    assert observed["slow-call"].status == "error"
    assert observed["echo-call"].status == "success"

    next_call = [frame for frame in run_turn(client, sid) if frame["event"] == "tool.end"]
    assert len(next_call) == 1 and not next_call[0].get("failed")
    assert len(connected) == 1 and calls == connected * 3


def test_scoped_http_tools_permission_isolation_replace_and_delete(mcp_server, client, patch_build_model, caplog):
    base, live, connected, closed, calls, failed, _ = mcp_server
    caplog.set_level(logging.DEBUG, logger="mcp.client.streamable_http")
    caplog.set_level(logging.DEBUG, logger="httpx")
    model = patch_build_model(RecordingModel())
    global_config = json.dumps({"mcpServers": {"shared": spec(base, path="/global")}}).encode()
    paths.mcp_config_path().write_bytes(global_config)
    assert client.post("/api/mcp/reload").json()["ok"]
    a = create(client, [spec(base)])
    b = create(client, [spec(base), spec(base, "extra", "/extra")])
    a_id, b_id = a["id"], b["id"]
    a_tool, = a["mcp"]["servers"][0]["tools"]
    b_only, = b["mcp"]["servers"][1]["tools"]
    assert a["mcp"]["version"] == 1
    assert "trust_dir" not in a["mcp"]
    assert "trust_dir" not in client.get(f"/api/sessions/{a_id}/mcp").json()
    assert [item["name"] for item in client.get("/api/mcp?tools=1").json()["status"]] == ["shared"]
    assert client.get(f"/api/sessions/{a_id}/mcp").json()["servers"][0]["tools"] == [a_tool]
    assert len([sid for path, sid in connected if path == "/scoped"]) == 2
    assert len(live) == 4
    model.scripts = [step for _ in range(3) for step in (script(tool_calls=[script_tool_call(a_tool)]), script("finished"))]
    for sid in (a_id, a_id, b_id):
        before = len(calls)
        frames = run_turn(client, sid, approve=True)
        assert len(calls) == before + 1 and calls[-1][0] == "/scoped"
        assert any("result:/scoped:[redacted]" in str(frame) for frame in frames)
        assert TOKEN not in json.dumps(frames)
    assert calls[0] == calls[1] and calls[0] != calls[2]
    assert "mcp_shared_echo" in model._bindings[0] and a_tool in model._bindings[0]
    assert b_only not in model._bindings[0] and b_only in model._bindings[-1]
    assert TOKEN not in str(model._messages)

    policy = client.put(f"/api/sessions/{a_id}/tool_policy", json={
        "mode": "custom", "mcp_tools_disabled": {"shared": [a_tool]},
    })
    assert policy.json()["ok"]
    model.scripts += [script("Scoped tool hidden by policy")]
    run_turn(client, a_id)
    assert a_tool not in model._bindings[-1] and "mcp_shared_echo" in model._bindings[-1]
    assert client.put(f"/api/sessions/{a_id}/tool_policy", json={"mode": "all"}).json()["ok"]

    # Failed replace leaves an existing live toolset and its approved binding intact.
    failed.add("/extra")
    bad = client.put(f"/api/sessions/{a_id}/mcp", json={"mcp_servers": [spec(base, "extra", "/extra")]})
    assert bad.status_code == 502 and bad.json()["issues"][0]["server"] == "extra"
    assert client.get(f"/api/sessions/{a_id}/mcp").json()["servers"][0]["tools"] == [a_tool]
    assert client.put(f"/api/sessions/{a_id}/mcp", json={"mcp_servers": []}).json()["servers"] == []
    assert calls[0][1] in closed and calls[2][1] in live
    model.scripts += [script("Cleared")]
    run_turn(client, a_id)
    assert a_tool not in model._bindings[-1] and "mcp_shared_echo" in model._bindings[-1]
    assert client.delete(f"/api/sessions/{b_id}").json()["removed"]
    assert client.get(f"/api/sessions/{b_id}/mcp").status_code == 404
    assert set(live.values()) == {"/global"}
    assert paths.mcp_config_path().read_bytes() == global_config
    assert TOKEN not in caplog.text
    assert TOKEN not in bad.text
    assert TOKEN not in json.dumps([a, b, client.get(f"/api/sessions/{a_id}").json()])
    for log in (paths.home() / "logs").glob("*.log"):
        assert TOKEN.encode() not in log.read_bytes()
    for file in paths.project_sessions_dir("default").rglob("*"):
        if file.is_file():
            assert TOKEN.encode() not in file.read_bytes(), file.name


def test_scope_recovers_after_disconnect_and_runtime_lifespan_restart(mcp_server, patch_build_model):
    base, live, connected, closed, calls, failed, _ = mcp_server
    model = patch_build_model(RecordingModel())
    with TestClient(server.app) as client:
        # Use explicit permissions to exercise the same graph without a parked fixture.
        settings = json.loads(paths.settings_path().read_text())
        settings["bypass_permissions"] = False
        settings["permissions"] = {"allow": ["session_mcp_*"], "ask": [], "deny": []}
        paths.settings_path().write_text(json.dumps(settings))
        created = create(client, [spec(base)])
        sid = created["id"]
        tool, = created["mcp"]["servers"][0]["tools"]
        model.scripts = [step for _ in range(4) for step in (script(tool_calls=[script_tool_call(tool)]), script("done"))]
        run_turn(client, sid)
        # Expired server session: SDK reports failure on call; the next turn opens a fresh connection.
        live.pop(calls[0][1])
        run_turn(client, sid)
        run_turn(client, sid)
        assert len(calls) == 2 and calls[0][1] != calls[1][1]
    assert not live and connected[-1][1] in closed

    shared._SESSIONS.clear()  # process-local graphs are gone; same persisted home
    with TestClient(server.app) as client:
        assert client.get(f"/api/sessions/{sid}/mcp").json()["servers"][0]["state"] == "pending"
        failed.add("/scoped")
        with WSConversation(client, sid) as conv:
            conv.invoke("A turn cannot silently run without its MCP")
            error = conv.recv_until("error", "message.end")[-1]
            assert error["code"] == "connection_failed" and error["issues"][0]["server"] == "shared"
            conv.recv_until("session.activity.changed")
        failed.clear()
        run_turn(client, sid)
        assert len(calls) == 3 and calls[-1][1] != calls[-2][1]
        assert tool in model._bindings[-1]
        assert client.delete(f"/api/sessions/{sid}").json()["removed"]
        assert calls[-1][1] in closed


def test_session_mcp_rejects_secrets_stdio_untrusted_and_redirect(mcp_server, client, patch_build_model):
    base, live, connected, closed, _, failed, traffic = mcp_server
    patch_build_model(RecordingModel())
    request = client.get("/openapi.json").json()["paths"]["/api/sessions"]["post"]
    assert request["x-ginno-session-mcp"] == 1
    assert request["x-ginno-session-mcp-trust-dir"] == 1
    assert request["x-ginno-session-mcp-request-headers"] == 1
    for config, status, code in (
        ([{"name": "local", "transport": "stdio", "command": TOKEN}], 422, "unsupported_transport"),
        ([{**spec(base), "headers": {"Authorization": TOKEN}}], 422, "invalid_field"),
        ([spec(base, path=f"/scoped?token={TOKEN}")], 422, "invalid_field"),
        ([spec(base)] * 9, 422, "invalid_field"),
        ([spec(base)] * 2, 422, "duplicate_name"),
        ([spec(base, path="/capture")], 403, "endpoint_not_trusted"),
    ):
        result = client.post("/api/sessions", json={**BODY, "mcp_servers": config})
        assert result.status_code == status and TOKEN not in result.text
        assert code in [issue["code"] for issue in result.json()["issues"]]
    credential = paths.session_mcp_credentials_dir() / "fixture-token"
    credential.chmod(0o644)
    bad_credential = client.post("/api/sessions", json={**BODY, "mcp_servers": [spec(base)]})
    assert bad_credential.status_code == 502
    assert bad_credential.json()["issues"][0]["code"] == "local_credentials_or_grant_invalid"
    assert TOKEN not in bad_credential.text
    credential.chmod(0o600)
    assert connected == [] and traffic == []
    redirect = client.post("/api/sessions", json={**BODY, "mcp_servers": [spec(base, "redirect", "/redirect")]})
    assert redirect.status_code == 502 and redirect.json()["issues"][0]["server"] == "redirect"
    assert "/capture" not in traffic
    failed.add("/extra")
    rejected = client.post("/api/sessions", json={**BODY, "mcp_servers": [spec(base), spec(base, "extra", "/extra")]})
    assert rejected.status_code == 502 and rejected.json()["issues"][0]["server"] == "extra"
    assert connected[-1][1] in closed and not live
    assert client.get("/api/sessions").json() == []


def test_trust_dirs_isolate_authenticated_tools_and_remain_bound(mcp_server, isolated_home, client, patch_build_model):
    base, _, _, _, calls, _, traffic = mcp_server
    model = patch_build_model(RecordingModel())
    root = isolated_home / "mcp-overrides"
    a_dir = provision_trust_dir(root / "a", base + "/task-a", TOKEN)
    b_dir = provision_trust_dir(root / "b", base + "/task-b", OTHER_TOKEN)
    a_spec, b_spec = spec(base, path="/task-a"), spec(base, path="/task-b")
    global_config = paths.mcp_config_path().read_bytes()

    operation = client.post("/api/sessions", json={**BODY, "mcp_servers": [a_spec], "mcp_trust_dir": str(a_dir)})
    assert operation.status_code == 422 and operation.json()["code"] == "trust_dir_not_allowed"
    assert client.get("/api/sessions").json() == [] and traffic == []
    allow_trust_dirs(root)
    global_policy = paths.session_mcp_trust_path().read_bytes()

    operation = client.post("/api/sessions", json={**BODY, "mcp_trust_dir": str(a_dir)})
    assert operation.status_code == 422
    assert operation.json()["issues"] == [{"field": "mcp_trust_dir", "code": "requires_mcp_servers"}]
    assert client.get("/api/sessions").json() == [] and traffic == []

    operation = client.post("/api/sessions", json={**BODY, "mcp_servers": [b_spec], "mcp_trust_dir": str(a_dir)})
    assert operation.status_code == 403 and operation.json()["code"] == "endpoint_not_trusted"
    assert client.get("/api/sessions").json() == [] and traffic == []

    a, b = create(client, [a_spec], trust_dir=a_dir), create(client, [b_spec], trust_dir=b_dir)
    a_tool, = a["mcp"]["servers"][0]["tools"]
    b_tool, = b["mcp"]["servers"][0]["tools"]
    assert a_tool != b_tool
    for session, directory in [(a, a_dir), (b, b_dir)]:
        assert session["mcp"]["servers"][0]["state"] == "connected"
        assert session["mcp"]["trust_dir"] == str(directory.resolve())
        assert client.get(f"/api/sessions/{session['id']}").json()["mcp_trust_dir"] == str(directory.resolve())
    assert client.get("/api/mcp?tools=1").json()["status"] == []
    assert paths.mcp_config_path().read_bytes() == global_config
    assert paths.session_mcp_trust_path().read_bytes() == global_policy

    a_path = f"/api/sessions/{a['id']}/mcp"
    matched = client.get(a_path, params={"mcp_trust_dir": str(a_dir.parent / "b" / ".." / "a")})
    assert matched.status_code == 200 and matched.json()["trust_dir"] == str(a_dir.resolve())
    mismatch = client.get(a_path, params={"mcp_trust_dir": str(b_dir)})
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "trust_dir_mismatch"
    for supplied in (str(b_dir), None):
        mismatch = client.put(a_path, json={"mcp_servers": [b_spec], "mcp_trust_dir": supplied})
        assert mismatch.status_code == 422 and mismatch.json()["code"] == "trust_dir_mismatch"

    model.scripts = [script(tool_calls=[script_tool_call(a_tool)]), script("a done"),
                     script(tool_calls=[script_tool_call(b_tool)]), script("b done")]
    for session, tool, other_tool, endpoint in [(a, a_tool, b_tool, "/task-a"), (b, b_tool, a_tool, "/task-b")]:
        frames = run_turn(client, session["id"], approve=True)
        assert calls[-1][0] == endpoint
        assert f"result:{endpoint}:[redacted]" in json.dumps(frames)
        assert tool in model._bindings[-1] and other_tool not in model._bindings[-1]
        assert all(token not in json.dumps([session, frames]) for token in (TOKEN, OTHER_TOKEN))
    assert len(calls) == 2

    cleared = client.put(a_path, json={"mcp_servers": []})
    assert cleared.status_code == 200 and cleared.json()["servers"] == []
    assert cleared.json()["trust_dir"] == str(a_dir.resolve())
    assert client.get(a_path).json() == cleared.json()
    restored = client.put(a_path, json={"mcp_servers": [a_spec], "mcp_trust_dir": str(a_dir)})
    assert restored.status_code == 200 and restored.json()["servers"][0]["tools"] == [a_tool]

    allow_trust_dirs(b_dir)
    with WSConversation(client, a["id"]) as conv:
        conv.invoke("The trust root for this session was removed")
        error = conv.recv_until("error", "message.end")[-1]
        assert error["code"] == "trust_dir_not_allowed"
        conv.recv_until("session.activity.changed")
    assert client.get(a_path).json()["servers"][0]["state"] == "disconnected"
    assert len(calls) == 2


def test_request_headers_require_both_headers_and_hide_values(mcp_server, client, patch_build_model, caplog):
    base, _, connected, closed, calls, failed, traffic = mcp_server
    model = patch_build_model(RecordingModel())
    for logger in ("mcp.client.streamable_http", "httpx", "httpcore.http11"):
        caplog.set_level(logging.DEBUG, logger=logger)

    traced = spec(base, "traced", "/traced")
    with_trace = {**traced, "request_headers": {TRACE_HEADER: TRACE}}
    for missing in (traced, {**with_trace, "name": "trace-only"}):
        reply = client.post("/api/sessions", json={**BODY, "mcp_servers": [missing]})
        assert reply.status_code == 502 and reply.json()["code"] == "connection_failed"
        assert reply.json()["issues"] == [{
            "index": 0, "server": missing["name"], "code": "initialize_or_list_tools_failed",
        }]
        assert all(value not in reply.text for value in (TOKEN, TRACE))
    assert client.get("/api/sessions").json() == [] and connected == []
    assert traffic == ["/traced", "/traced"]

    created = create(client, [with_trace])
    sid = created["id"]
    path = f"/api/sessions/{sid}"
    status = created["mcp"]["servers"][0]
    tool, = status["tools"]
    assert status["state"] == "connected"
    assert status["request_header_names"] == [TRACE_HEADER.lower()]
    assert TRACE not in json.dumps(created)
    assert client.get(f"{path}/mcp").json()["servers"][0]["request_header_names"] == [TRACE_HEADER.lower()]
    assert TRACE in paths.session_index_path("default").read_text()
    responses = [client.get(url) for url in (path, "/api/sessions", "/api/sessions/page", "/api/sessions/search?q=MCP")]
    responses += [client.patch(path, json={"title": "MCP fixture edited"}), client.put(f"{path}/tags", json={"labels": ["mcp"]})]
    assert all(response.status_code == 200 and TRACE not in response.text for response in responses)
    export = client.post("/api/export/project", json={"project_slug": "default"})
    assert export.status_code == 200
    with zipfile.ZipFile(io.BytesIO(export.content)) as archive:
        index = archive.read("default/sessions/_index.json")
        assert sid.encode() in index and TRACE.encode() not in index
    assert TRACE in paths.session_index_path("default").read_text()

    traffic_before = list(traffic)
    for method, request_path, body in (("POST", "/api/sessions", BODY), ("PUT", f"{path}/mcp", {})):
        for config, code, field in (
            ({"transport": TRACE + "\nrejected"}, "invalid_configuration", "request_headers"),
            ({"X-Undeclared": TRACE}, "header_not_allowed", "request_headers.x-undeclared"),
        ):
            reply = client.request(method, request_path, json={**body, "mcp_servers": [
                {**traced, "request_headers": config},
            ]})
            assert reply.status_code == 422 and reply.json()["code"] == code
            assert reply.json()["issues"][0]["field"] == field and TRACE not in reply.text
    assert traffic == traffic_before

    model.scripts = [step for _ in range(2) for step in (script(tool_calls=[script_tool_call(tool)]), script("done"))]
    frames = run_turn(client, sid, approve=True)
    assert "result:/traced:[redacted]:[redacted]:first" in json.dumps(frames)
    assert tool in model._bindings[-1]
    failed.add("/traced")
    unavailable = client.put(f"{path}/mcp", json={"mcp_servers": [with_trace]})
    assert unavailable.status_code == 502 and unavailable.json()["code"] == "connection_failed"
    assert unavailable.json()["issues"][0]["code"] == "initialize_or_list_tools_failed"
    assert TRACE not in unavailable.text
    assert calls[-1][1] not in closed
    failed.clear()

    replacement = {**traced, "request_headers": {TRACE_HEADER.lower(): f" {NEXT_TRACE} "}}
    swapped = client.put(f"{path}/mcp", json={"mcp_servers": [replacement]})
    assert swapped.status_code == 200 and NEXT_TRACE not in swapped.text
    assert calls[-1][1] in closed
    frames = run_turn(client, sid, approve=True)
    assert "result:/traced:[redacted]:[redacted]:updated" in json.dumps(frames)
    assert calls[-1][1] != calls[0][1]
    saved = paths.session_index_path("default").read_text()
    assert NEXT_TRACE in saved and TRACE not in saved and TOKEN not in saved

    trust_file = paths.session_mcp_trust_path()
    policy = json.loads(trust_file.read_text())
    policy["servers"]["traced"].pop("passthrough_headers")
    trust_file.write_text(json.dumps(policy))
    with WSConversation(client, sid) as conv:
        conv.invoke("The operator removed the trace header grant")
        error = conv.recv_until("error", "message.end")[-1]
        assert error["code"] == "header_not_allowed"
        assert error["issues"][0]["field"] == "request_headers.x-multica-task-id"
        conv.recv_until("session.activity.changed")
    assert client.get(f"{path}/mcp").json()["servers"][0]["error"] == "header_not_allowed"
    assert calls[-1][1] in closed
    assert not any(value in json.dumps(error) or value in caplog.text or value in str(model._messages)
                   for value in (TOKEN, TRACE, NEXT_TRACE))
    for log in (paths.home() / "logs").glob("*.log"):
        assert not any(value.encode() in log.read_bytes() for value in (TOKEN, TRACE, NEXT_TRACE))
    cleared = client.put(f"{path}/mcp", json={"mcp_servers": []})
    assert cleared.status_code == 200 and cleared.json()["servers"] == []
    assert NEXT_TRACE not in paths.session_index_path("default").read_text()


@pytest.mark.parametrize("configuration", ["global", "override", "override-with-headers"])
def test_scoped_mcp_survives_real_runtime_process_restart(mcp_server, isolated_home, configuration):
    import httpx
    from websockets.sync.client import connect

    base, live, _, closed, calls, *_ = mcp_server
    with_headers = configuration == "override-with-headers"
    endpoint = "/traced" if with_headers else "/task-b" if configuration == "override" else "/scoped"
    trust_dir = None
    requested = spec(base, path=endpoint)
    if configuration != "global":
        trust_dir = provision_trust_dir(
            isolated_home / "mcp-overrides" / "task", base + endpoint,
            TOKEN if with_headers else OTHER_TOKEN,
            passthrough_headers=[TRACE_HEADER] if with_headers else (),
        )
        allow_trust_dirs(trust_dir.parent)
    if with_headers:
        requested["request_headers"] = {TRACE_HEADER: TRACE}
    tool = session_tool_name("shared", hashlib.sha256((base + endpoint).encode()).hexdigest(), "echo")
    scripts = [{"tool_calls": [{"name": tool}]}, {"content": "fixture done"}]
    settings = {"language": "en", "default_provider": "custom", "bypass_permissions": False,
                "permissions": {"allow": [tool]}, "knowledge": {"enabled": False},
                "providers": {"custom": {"enabled": True, "base_url": "http://127.0.0.1:1", "model": "fake"}}}
    paths.settings_path().write_text(json.dumps(settings))
    sid = None
    for boot in (1, 2):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        env = dict(os.environ, GINNO_FAKE_LLM="1", GINNO_FAKE_LLM_SCRIPTS=json.dumps(scripts),
                   GINNO_RUNTIME_PORT=str(port))
        log = isolated_home / f"runtime-{boot}.log"
        with log.open("wb") as output:
            proc = subprocess.Popen([sys.executable, "-c", "from ginno_runtime.server import main; main()"],
                                    env=env, stdout=output, stderr=output)
            try:
                with httpx.Client(base_url=origin, timeout=12, trust_env=False) as client:
                    until = time.monotonic() + 45
                    while time.monotonic() < until and proc.poll() is None:
                        try:
                            if client.get("/api/health", timeout=0.5).is_success:
                                break
                        except httpx.RequestError:
                            pass
                        time.sleep(0.1)
                    else:
                        pytest.fail(log.read_text()[-3000:])
                    if sid is None:
                        created = create(client, [requested], trust_dir=trust_dir)
                        assert TRACE not in json.dumps(created)
                        sid = created["id"]
                    else:
                        status = client.get(f"/api/sessions/{sid}/mcp").json()
                        assert status["servers"][0]["state"] == "pending"
                        assert status.get("trust_dir") == (str(trust_dir.resolve()) if trust_dir else None)
                        assert status["servers"][0].get("request_header_names") == ([TRACE_HEADER.lower()] if with_headers else None)
                        assert TRACE not in json.dumps(status)
                        assert client.get(f"/api/sessions/{sid}/history").json()["messages"]
                    with connect(f"ws://127.0.0.1:{port}/api/ws/sessions/{sid}", open_timeout=5) as ws:
                        ws.send(json.dumps({"type": "invoke", "message": f"Process boot {boot}"}))
                        frames = []
                        while not frames or frames[-1]["event"] not in {"message.end", "error", "permission.request"}:
                            frames.append(json.loads(ws.recv(timeout=15)))
                        assert frames[-1]["event"] == "message.end", frames[-1]
                        assert f"result:{endpoint}:[redacted]" in json.dumps(frames)
                        assert all(value not in json.dumps(frames) for value in (TOKEN, OTHER_TOKEN, TRACE))
                    assert client.get(f"/api/sessions/{sid}/mcp").json()["servers"][0]["tools"] == [tool]
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
        assert not live
        assert all(value not in log.read_text() for value in (TOKEN, OTHER_TOKEN, TRACE))
    assert len(calls) == 2 and calls[0][1] != calls[1][1]
    assert all(sid in closed for _, sid in calls)
