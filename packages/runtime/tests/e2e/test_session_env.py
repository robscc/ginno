"""Session environment from HTTP creation and resume through the real bash child."""

import io
import json
import os
import zipfile

import pytest
from conftest import WSConversation, script, script_tool_call
from pydantic import PrivateAttr

from ginno_runtime import paths, server_shared as shared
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
