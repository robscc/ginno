"""Session environment from HTTP creation and resume through the real bash child."""

import asyncio
import io
import json
import os
import zipfile

import pytest
from conftest import WSConversation, script, script_tool_call
from pydantic import PrivateAttr

from ginno_runtime import paths, server_shared as shared
from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.session_env import ALLOWED_KEYS
from ginno_runtime.session_meta import _IDX_CACHE
from ginno_runtime.testing.fake_model import ScriptedChatModel

pytestmark = pytest.mark.e2e
TASK = "fixture-task-$literal-105e9"
NEXT_TASK = "fixture-next-task-a37c"
OTHER_TASK = "fixture-other-task-9281"
SLOT = "fixture-slot-6de2"
WORKSPACE = "fixture-workspace-645c"
ENV = {"MULTICA_TASK_ID": TASK, "MULTICA_TASK_SLOT": SLOT, "MULTICA_WORKSPACE_ID": WORKSPACE}
NEXT_ENV = {**ENV, "MULTICA_TASK_ID": NEXT_TASK}
OTHER_ENV = {"MULTICA_TASK_ID": OTHER_TASK}
PRIVATE_VALUES = {*ENV.values(), NEXT_TASK, OTHER_TASK}
BODY = {"project_slug": "default", "workspace": "", "agent_id": "dev", "title": "Multica environment fixture"}


class RecordingModel(ScriptedChatModel):
    _inputs: list[str] = PrivateAttr(default_factory=list)
    _shell_schema: list[dict] = PrivateAttr(default_factory=list)

    def _next(self, messages=None):
        self._inputs.extend(str(m.content) for m in (messages or []))
        return super()._next(messages)

    def bind_tools(self, tools, **kwargs):
        self._shell_schema.extend(t.get_input_schema().model_json_schema() for t in tools if t.name == "bash")
        return self


def test_session_env_bash_isolation_and_rebuild(client, patch_build_model, monkeypatch, caplog):
    for name in ALLOWED_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SHELL", "/bin/sh")
    settings = json.loads(paths.settings_path().read_text())
    settings["bypass_permissions"] = True
    paths.settings_path().write_text(json.dumps(settings))
    settings_before = paths.settings_path().read_bytes()
    command = (
        'echo "$MULTICA_TASK_ID" | tee .task-probe; '
        'printf "%s\\n" "$MULTICA_TASK_SLOT" "$MULTICA_WORKSPACE_ID" >&2'
    )
    scripts = [
        step for _ in range(7)
        for step in (script(tool_calls=[script_tool_call("bash", {"command": command})]), script("done"))
    ]
    model = patch_build_model(RecordingModel(scripts=scripts))
    scoped = client.post("/api/sessions", json={**BODY, "env_passthrough": ENV}).json()
    legacy = client.post("/api/sessions", json=BODY).json()
    scoped_id, legacy_id = scoped["id"], legacy["id"]
    url = f"/api/sessions/{scoped_id}"
    assert scoped["env_passthrough_keys"] == sorted(ENV)
    assert "env_passthrough_keys" not in legacy
    assert all(value not in json.dumps([scoped, legacy]) for value in PRIVATE_VALUES)
    assert shared._SESSIONS[scoped_id].get("env_passthrough") is None
    assert TASK in paths.session_index_path("default").read_text()

    def run_bash(sid, expected):
        with WSConversation(client, sid) as conv:
            conv.invoke("Check the fixture in the shell")
            events = conv.recv_until("message.end", "permission.request", "error")
            assert events[-1]["event"] == "message.end"
            events += conv.recv_until("session.activity.changed")
        result, = [event for event in events if event["event"] == "tool.end"]
        assert "[exit 0]" in str(result)
        assert not any(value in json.dumps(events) for value in PRIVATE_VALUES)
        assert ("[redacted]" in str(result)) == bool(expected)
        # Observe the original echo inside the child, before the tool redacts it.
        probe = paths.session_files_dir("default", sid) / ".task-probe"
        assert probe.read_text() == expected + "\n"
        probe.unlink()

    run_bash(scoped_id, TASK)
    graph = shared._SESSIONS[scoped_id]["graph"]
    response = client.post(f"{url}/env/verify", json={"env_passthrough": NEXT_ENV})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "updated": ["MULTICA_TASK_ID"]}
    assert shared._SESSIONS[scoped_id]["graph"] is graph
    run_bash(scoped_id, NEXT_TASK)

    run_bash(legacy_id, "")
    response = client.post(f"/api/sessions/{legacy_id}/env/verify", json={"env_passthrough": OTHER_ENV})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "updated": ["MULTICA_TASK_ID"]}
    assert client.get(f"/api/sessions/{legacy_id}").json()["env_passthrough_keys"] == ["MULTICA_TASK_ID"]
    run_bash(legacy_id, OTHER_TASK)

    assert client.put(f"{url}/context", json={"folder_ids": []}).json()["ok"]
    run_bash(scoped_id, NEXT_TASK)  # context updates also rebind the shell
    assert client.put(f"{url}/mcp", json={"mcp_servers": []}).status_code == 200
    run_bash(scoped_id, NEXT_TASK)  # rebind after MCP replacement

    def evict_runtime_state():
        shared._SESSIONS.pop(scoped_id)
        _IDX_CACHE.clear()

    client.portal.call(evict_runtime_state)
    assert client.get(url).json()["env_passthrough_keys"] == sorted(ENV)
    assert client.post(f"{url}/env/verify", json={"env_passthrough": NEXT_ENV}).json() == {"ok": True, "updated": []}
    run_bash(scoped_id, NEXT_TASK)  # same disk-to-graph path as a runtime restart

    pages = [client.get(path) for path in (
        url, f"{url}/history", f"/api/sessions/{legacy_id}", f"/api/sessions/{legacy_id}/history",
        "/api/sessions", "/api/sessions/page", "/api/sessions/search?q=Multica",
    )]
    pages.append(client.patch(url, json={"title": "Fixture renamed"}))
    pages.append(client.put(f"{url}/tags", json={"labels": ["test"]}))
    assert all(page.status_code == 200 for page in pages)
    assert all(value not in page.text for value in PRIVATE_VALUES for page in pages)
    archive_response = client.post("/api/export/project", json={"project_slug": "default"})
    assert archive_response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive_response.content)) as archive:
        index = archive.read("default/sessions/_index.json").decode()
        assert scoped_id in index and all(value not in index for value in PRIVATE_VALUES)
    assert model._shell_schema and all(set(schema["properties"]) == {"command", "timeout"} for schema in model._shell_schema)
    assert all(value not in json.dumps(model._inputs) and value not in caplog.text for value in PRIVATE_VALUES)
    for log in (paths.home() / "logs").glob("*.log"):
        assert all(value.encode() not in log.read_bytes() for value in PRIVATE_VALUES)
    assert all(key not in os.environ for key in ALLOWED_KEYS)
    assert paths.settings_path().read_bytes() == settings_before



@pytest.mark.timeout(18, method="signal")
def test_multica_turn_env_survives_approval_and_refreshes_without_persisting(client, patch_build_model, monkeypatch, caplog):
    # A new socket can receive the approval card before checkpoint writes finish.
    write_pending = FileCheckpointer.aput_writes

    async def delay_approval(self, config, writes, task_id):
        if any(channel == "__interrupt__" for channel, _ in writes):
            await asyncio.sleep(0.25)
        await write_pending(self, config, writes, task_id)

    monkeypatch.setattr(FileCheckpointer, "aput_writes", delay_approval)
    monkeypatch.setattr(client._transport, "client", ("127.0.0.1", 42000))
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.delenv("MULTICA_TOKEN", raising=False)
    token1, token2 = "mat_fixture_first_token", "mat_fixture_second_token"
    first = {
        "MULTICA_TASK_ID": "fixture-turn-one",
        "MULTICA_TOKEN": token1,
        "MULTICA_CLI_PATH": "/tmp/test-multica",
        "MULTICA_AGENT_NAME": "回归代理",
        "MULTICA_QUICK_CREATE_TASK_ID": "fixture-quick-create",
        "MULTICA_TASK_CONFIG_ROOT": "/tmp/任务一-private",
    }
    second = {
        "MULTICA_TASK_ID": "fixture-turn-two",
        "MULTICA_TOKEN": token2,
        "MULTICA_AUTOPILOT_RUN_ID": "fixture-autopilot",
        "MULTICA_AGENT_NAME": "回归代理",
        "MULTICA_TASK_CONFIG_ROOT": "/tmp/任务二-private",
    }
    keys = (*first, "MULTICA_AUTOPILOT_RUN_ID")
    vars_read = " ".join('"${' + key + '-}"' for key in keys)
    command = f"printf '%s\\n' {vars_read} > .multica-probe; printf '%s' \"$MULTICA_TOKEN\""
    model = patch_build_model(RecordingModel(scripts=[
        step for _ in range(3)
        for step in (script(tool_calls=[script_tool_call("bash", {"command": command})]), script("done"))
    ]))
    sid = client.post("/api/sessions", json=BODY).json()["id"]
    ws_path = f"/api/ws/sessions/{sid}"
    probe = paths.session_files_dir("default", sid) / ".multica-probe"
    screens = []
    for values in (first, second, None):
        with WSConversation(client, sid) as conv:
            conv.send({"type": "invoke", "message": "Read fixture environment", **(
                {"multica_env": values} if values is not None else {}
            )})
            events = conv.recv_until("permission.request", "message.end", "error")
            if events[-1]["event"] == "permission.request":
                # A desktop collaborator can approve the active task without knowing the environment.
                with client.websocket_connect(ws_path, headers={"Origin": "http://127.0.0.1:3000"}) as desktop:
                    while desktop.receive_json().get("event") != "permission.request":
                        pass
                    desktop.send_json({"type": "permission_response", "decision": "allow"})
                    events += conv.recv_until("message.end", "error")
            assert events[-1]["event"] == "message.end", events[-1]
            events += conv.recv_until("session.activity.changed")
            assert probe.read_text().splitlines() == [(values or {}).get(key, "") for key in keys]
            probe.unlink()
            screens.extend(events)
    assert any("[redacted]" in str(event) for event in screens if event["event"] == "tool.end")
    visible = json.dumps(screens + model._inputs) + caplog.text + paths.session_index_path("default").read_text()
    visible += client.get(f"/api/sessions/{sid}/history").text
    assert token1 not in visible and token2 not in visible and first["MULTICA_TASK_CONFIG_ROOT"] not in visible


def test_multica_turn_env_rejects_browser_and_non_task_token(client, patch_build_model, monkeypatch):
    monkeypatch.setattr(client._transport, "client", ("127.0.0.1", 42000))
    patch_build_model(RecordingModel(scripts=[script("should not run")]))
    sid = client.post("/api/sessions", json=BODY).json()["id"]
    for headers, credential in (({}, "member-fixture-token"), ({"Origin": "http://127.0.0.1:3000"}, "mat_fixture_token")):
        with client.websocket_connect(f"/api/ws/sessions/{sid}", headers=headers) as ws:
            ws.send_json({"type": "invoke", "message": "Rejected fixture", "multica_env": {
                "MULTICA_TASK_ID": "fixture-task", "MULTICA_TOKEN": credential,
            }})
            while (event := ws.receive_json())["event"] != "error":
                pass
            assert event["code"] == "invalid_multica_turn_env"
            assert credential not in json.dumps(event)
            assert ws.receive_json()["event"] == "message.end"
    assert not shared.running_turn_alive(sid)


def test_env_http_validation_and_resume_replacement(client, patch_build_model):
    patch_build_model(ScriptedChatModel(scripts=[script("done")]))
    operation = client.get("/openapi.json").json()["paths"]["/api/sessions"]["post"]
    assert operation["x-ginno-session-env-passthrough"] == 2
    for values, code, field in (
        ({"PATH": TASK}, "env_key_not_allowed", "PATH"),
        ({"MULTICA_EXTRA": TASK}, "env_key_not_allowed", "MULTICA_EXTRA"),
        ({"MULTICA_TASK_ID": TASK + "\n"}, "invalid_configuration", "env_passthrough"),
        ({f"VAR_{i}": TASK for i in range(17)}, "invalid_configuration", "env_passthrough"),
        (None, "invalid_configuration", "env_passthrough"),
    ):
        reply = client.post("/api/sessions", json={**BODY, "env_passthrough": values})
        assert reply.status_code == 422 and reply.json()["code"] == code
        assert reply.json()["issues"][0]["field"] == field
        assert TASK not in reply.text
    assert client.get("/api/sessions").json() == []

    sid = client.post("/api/sessions", json={**BODY, "env_passthrough": ENV}).json()["id"]
    verify = f"/api/sessions/{sid}/env/verify"
    index = paths.session_index_path("default")
    before = index.read_bytes()
    for values, field, issue_code in (
        ({**NEXT_ENV, "LD_PRELOAD": TASK}, "LD_PRELOAD", "env_key_not_allowed"),
        ({**NEXT_ENV, "MULTICA_EXTRA": TASK}, "MULTICA_EXTRA", "env_key_not_allowed"),
        ({**NEXT_ENV, "MULTICA_TASK_ID": TASK + "\n"}, "env_passthrough", "invalid_field"),
        ({**NEXT_ENV, "MULTICA_TASK_ID": "非 ASCII"}, "env_passthrough", "invalid_field"),
        ({**NEXT_ENV, "MULTICA_TASK_ID": TASK.ljust(1025, "x")}, "env_passthrough", "invalid_field"),
        ({f"VAR_{i}": TASK for i in range(17)}, "env_passthrough", "invalid_field"),
        (None, "env_passthrough", "invalid_field"),
    ):
        invalid = client.post(verify, json={"env_passthrough": values})
        assert invalid.status_code == 422 and invalid.json()["code"] == "invalid_configuration"
        assert invalid.json()["issues"] == [{"field": field, "code": issue_code}]
        assert all(value not in invalid.text for value in PRIVATE_VALUES)
        assert index.read_bytes() == before
    unchanged = client.post(verify, json={"env_passthrough": dict(reversed(list(ENV.items())))})
    assert unchanged.json() == {"ok": True, "updated": []}

    workspace = "fixture-workspace-v2-21fd"
    reply = client.post(verify, json={"env_passthrough": {**ENV, "MULTICA_WORKSPACE_ID": workspace}})
    assert reply.status_code == 200
    assert reply.json() == {"ok": True, "updated": ["MULTICA_WORKSPACE_ID"]}
    assert workspace not in reply.text
    cleared = client.post(verify, json={"env_passthrough": {}})
    assert cleared.json() == {"ok": True, "updated": sorted(ENV)}
    assert "env_passthrough_keys" not in client.get(f"/api/sessions/{sid}").json()
