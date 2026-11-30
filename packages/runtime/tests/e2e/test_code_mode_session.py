"""Native Code Mode through the real settings, session, and websocket entrypoints."""

import json
from threading import Event

import pytest
from langchain_core.messages import ToolMessage

from ginno_runtime import paths, server_shared, settings_store
from ginno_runtime.api.sessions import _base
from ginno_runtime.code_mode import runner
from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call
from ginno_runtime.tools import builtin

pytestmark = pytest.mark.e2e

_PARENT = "cm-session-call"
_TARGET_FIELDS = ("runId", "parentToolCallId", "innerCallId", "approvalId")
_SOURCE = """\
text = tool("read_file", {"path": "input.txt"})
lines = [line for line in text.splitlines() if line.startswith("FAIL ")]
written = tool("write_file", {"path": "summary.txt", "content": "\\n".join(lines) + "\\n"})
checked = tool("bash", {"command": "printf 'check\\\\n' >> checks.txt && wc -l < summary.txt", "timeout": 5})
{"path": written["path"], "bytes": written["bytes_written"], "verified": checked["exit_code"] == 0 and int(checked["stdout"].strip()) == len(lines)}
"""


def send_decision(conversation, gate, decision="allow"):
    conversation.send({
        "type": "permission_response",
        "decision": decision,
        **{field: gate[field] for field in _TARGET_FIELDS},
    })


def wait_for(conversation, events, *names):
    requested = set(names)
    seen = {}
    while seen.keys() != requested:
        event = conversation.recv()
        events.append(event)
        name = event["event"]
        assert name != "error", event
        if name in requested:
            seen[name] = event
    return seen


@pytest.mark.timeout(45)
def test_write_then_bash_reconnect_and_history(client, create_session, ws_conv, monkeypatch):
    if not runner.executor_available():
        pytest.skip("Code Mode requires the packaged Monty worker or development wheel")

    settings_store.update(lambda settings: {
        **settings,
        "bypass_permissions": False,
        "permissions": {"ask": ["write_file(*)", "bash(*)"], "allow": ["repl(*)", "read_file(*)"]},
    })
    toggle = client.patch("/api/settings/experiments/code-mode", json={"enabled": True, "ifRevision": 0})
    assert toggle.status_code == 200 and toggle.json()["enabled"] is True
    session_id = create_session([
        script(tool_calls=[script_tool_call("repl", {"code": _SOURCE}, _PARENT)]),
        script(text="Wrote and verified the summary."),
    ])
    workspace = paths.session_files_dir("default", session_id)
    (workspace / "input.txt").write_text("PASS raw-only-line\nFAIL 甲\nFAIL 乙\n", encoding="utf-8")
    summary = workspace / "summary.txt"
    checks = workspace / "checks.txt"
    writes = []
    atomic_write_text = builtin._atomic_write_text

    def count_write(path, content):
        if path.resolve() == summary.resolve():
            writes.append(path)
        atomic_write_text(path, content)

    monkeypatch.setattr(builtin, "_atomic_write_text", count_write)
    events = []
    with ws_conv(session_id) as conv:
        conv.invoke("Write the failures and verify the number of lines.")
        gate = wait_for(conv, events, "permission.request")["permission.request"]
        assert gate["tool"] == "write_file" and gate["parentToolCallId"] == _PARENT
        assert not summary.exists() and not checks.exists()

    # Exercise the actual restoration path, including fresh graph construction.
    server_shared._SESSIONS.pop(session_id)
    server_shared._PENDING_RESUME.discard(session_id)
    server_shared._PENDING_KIND.pop(session_id, None)
    with ws_conv(session_id) as conv:
        restored = wait_for(conv, events, "permission.request")["permission.request"]
        assert {field: restored[field] for field in _TARGET_FIELDS} == {
            field: gate[field] for field in _TARGET_FIELDS
        }
        send_decision(conv, restored)
        first = wait_for(conv, events, "permission.ack", "permission.request")
        assert first["permission.ack"]["accepted"] is True
        shell_gate = first["permission.request"]
        assert shell_gate["tool"] == "bash" and shell_gate["runId"] == gate["runId"]
        assert shell_gate["innerCallId"] != gate["innerCallId"] and len(writes) == 1
        assert summary.read_text(encoding="utf-8") == "FAIL 甲\nFAIL 乙\n"
        assert not checks.exists()
        send_decision(conv, restored)
        repeated = wait_for(conv, events, "permission.ack")["permission.ack"]
        assert repeated["accepted"] is True and repeated["approvalId"] == restored["approvalId"]
        send_decision(conv, restored, "deny")
        assert wait_for(conv, events, "permission.ack")["permission.ack"]["accepted"] is False
        assert not checks.exists()
        send_decision(conv, shell_gate)
        final = wait_for(conv, events, "permission.ack", "message.end")
        assert final["permission.ack"]["accepted"] is True

    assert checks.read_text(encoding="utf-8").splitlines() == ["check"]
    assert len(writes) == 1
    assert [event["id"] for event in events if event["event"] == "tool.end"] == [_PARENT]
    assert {event["name"] for event in events if event["event"] == "repl.inner.end"} == {
        "read_file", "write_file", "bash",
    }
    session = _base._ensure_session(session_id)
    checkpoint = session["graph"].get_state({"configurable": {"thread_id": session_id}})
    [result] = [msg for msg in checkpoint.values["messages"] if isinstance(msg, ToolMessage)]
    assert result.tool_call_id == _PARENT
    assert json.loads(result.content) == {
        "path": "summary.txt", "bytes": len(summary.read_bytes()), "verified": True,
    }
    history = client.get(f"/api/sessions/{session_id}/history").json()
    [tool] = [block for message in history["messages"] for block in message["blocks"] if block["kind"] == "tool"]
    assert tool["id"] == _PARENT and tool["executionMode"] == "code_mode"
    assert tool["codeMode"]["innerCount"] == 3
    trace = client.get(f"/api/sessions/{session_id}/code-mode/runs/{gate['runId']}")
    assert trace.status_code == 200
    payload = trace.json()
    assert payload["code"] == _SOURCE
    assert [item["name"] for item in payload["innerCalls"]] == ["read_file", "write_file", "bash"]
    assert "+FAIL 甲" in payload["innerCalls"][1]["diff"]["text"]
    assert json.loads(payload["result"]) == json.loads(result.content)


@pytest.mark.timeout(30)
def test_session_environment_stays_masked_in_code_mode(client, patch_build_model, ws_conv, monkeypatch):
    if not runner.executor_available():
        pytest.skip("Code Mode requires the Monty worker")
    monkeypatch.setenv("SHELL", "/bin/sh")
    settings_store.update(lambda settings: {**settings, "bypass_permissions": True})
    assert client.patch("/api/settings/experiments/code-mode", json={"enabled": True, "ifRevision": 0}).is_success
    private = {"MULTICA_TASK_ID": "fixture-private-task", "MULTICA_TASK_SLOT": "fixture-private-slot"}
    command = 'printf "%s" "$MULTICA_TASK_ID"; printf "%s" "$MULTICA_TASK_SLOT" >&2'
    code = f'tool("bash", {{"command": {json.dumps(command)}, "timeout": 5}})'
    patch_build_model(ScriptedChatModel(scripts=[
        script(tool_calls=[script_tool_call("repl", {"code": code}, _PARENT)]),
        script(text="Checked the shell environment."),
    ]))
    response = client.post("/api/sessions", json={
        "project_slug": "default", "workspace": "", "agent_id": "dev", "env_passthrough": private,
    })
    assert response.is_success, response.text
    session_id = response.json()["id"]
    events = []
    with ws_conv(session_id) as conv:
        conv.invoke("Check whether the environment reaches the native tool.")
        wait_for(conv, events, "message.end")
    [child] = [event for event in events if event["event"] == "repl.inner.end"]
    assert child["stdoutPreview"] == child["stderrPreview"] == "[redacted]"
    assert all(value not in json.dumps(events) for value in private.values())
    endpoint = f"/api/sessions/{session_id}/code-mode/runs/{child['runId']}"
    trace = client.get(endpoint)
    assert trace.is_success
    result = json.loads(trace.json()["result"])
    assert result["stdout"] == result["stderr"] == "[redacted]"
    assert all(value not in trace.text for value in private.values())


@pytest.mark.timeout(30)
def test_stop_reaps_the_active_native_shell_and_skips_later_steps(client, create_session, ws_conv, monkeypatch):
    if not runner.executor_available():
        pytest.skip("Code Mode requires the Monty worker")
    monkeypatch.setenv("SHELL", "/bin/sh")
    settings_store.update(lambda settings: {**settings, "bypass_permissions": True})
    assert client.patch("/api/settings/experiments/code-mode", json={"enabled": True, "ifRevision": 0}).is_success
    source = '\n'.join([
        'tool("bash", {"command": "sleep 20", "timeout": 25})',
        'tool("write_file", {"path": "must-not-run.txt", "content": "late"})',
    ])
    session_id = create_session([script(tool_calls=[script_tool_call("repl", {"code": source}, _PARENT)])])
    collect = builtin.collect_foreground
    spawned = []
    started = Event()
    ended = Event()

    def record(proc, *args):
        spawned.append(proc)
        started.set()
        try:
            return collect(proc, *args)
        finally:
            ended.set()

    monkeypatch.setattr(builtin, "collect_foreground", record)
    events = []
    with ws_conv(session_id) as conv:
        conv.invoke("Start a local command and then write a file.")
        assert started.wait(8)
        conv.send({"type": "stop"})
        wait_for(conv, events, "turn.stopped")
    assert ended.wait(3)
    [proc] = spawned
    assert proc.poll() is not None
    assert not (paths.session_files_dir("default", session_id) / "must-not-run.txt").exists()
    [run] = [event["runId"] for event in events if event["event"] == "repl.inner.start"]
    trace = client.get(f"/api/sessions/{session_id}/code-mode/runs/{run}")
    assert trace.is_success and trace.json()["innerCalls"][0]["name"] == "bash"
    assert trace.json()["innerCount"] == 1
