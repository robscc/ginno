"""Native Code Mode through the real settings, session, and websocket entrypoints."""

import asyncio
import json
from threading import Event

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from ginno_runtime import paths, server_shared, settings_store
from ginno_runtime.api.sessions import _base
from ginno_runtime.checkpointer import CODE_MODE_TURN_KEY, FileCheckpointer, checkpoint_code_mode
from ginno_runtime.code_mode import runner, store
from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call
from ginno_runtime.tools import builtin, shell_tool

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
    turn_id = "code-mode-resume-fixture"
    with ws_conv(session_id) as conv:
        conv.send({"type": "invoke", "message": "Write the failures and verify the number of lines.", "turn_id": turn_id})
        gate = wait_for(conv, events, "permission.request")["permission.request"]
        assert gate["tool"] == "write_file" and gate["parentToolCallId"] == _PARENT
        assert gate["turn_id"] == turn_id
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
        assert shell_gate["turn_id"] == turn_id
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
        assert final["message.end"]["turn_id"] == turn_id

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
    command = (
        'printf "%s" "$MULTICA_TASK_ID" | tee .env-probe; '
        'printf "%s" "$MULTICA_TASK_SLOT" >&2'
    )
    code = f'tool("bash", {{"command": {json.dumps(command)}, "timeout": 5}})'
    patch_build_model(ScriptedChatModel(scripts=[
        script(tool_calls=[script_tool_call("repl", {"code": code}, _PARENT)]),
        script(text="Checked the shell environment."),
        script(tool_calls=[script_tool_call("repl", {"code": code}, "new-task-bash")]),
        script(text="Checked the next task's shell environment."),
    ]))
    response = client.post("/api/sessions", json={
        "project_slug": "default", "workspace": "", "agent_id": "dev", "env_passthrough": private,
    })
    assert response.is_success, response.text
    session_id = response.json()["id"]
    updated_env = {**private, "MULTICA_TASK_ID": "fixture-private-next-task"}
    updated = client.post(f"/api/sessions/{session_id}/env/verify", json={"env_passthrough": updated_env})
    assert updated.json() == {"ok": True, "updated": ["MULTICA_TASK_ID"]}
    events = []
    with ws_conv(session_id) as conv:
        conv.invoke("Check whether the environment reaches the native tool.")
        wait_for(conv, events, "message.end")
    [child] = [event for event in events if event["event"] == "repl.inner.end"]
    probe = paths.session_files_dir("default", session_id) / ".env-probe"
    assert probe.read_text() == updated_env["MULTICA_TASK_ID"]
    probe.unlink()
    assert child["stdoutPreview"] == child["stderrPreview"] == "[redacted]"
    private_values = set(private.values()) | set(updated_env.values())
    assert all(value not in json.dumps(events) for value in private_values)

    next_env = {**private, "MULTICA_TASK_ID": "fixture-third-task"}
    assert client.post(f"/api/sessions/{session_id}/env/verify", json={"env_passthrough": next_env}).is_success
    next_events = []
    with ws_conv(session_id) as conv:
        conv.invoke("Run a native shell for the next Multica task.")
        wait_for(conv, next_events, "message.end")
    [child] = [event for event in next_events if event["event"] == "repl.inner.end"]
    assert probe.read_text() == next_env["MULTICA_TASK_ID"]
    assert child["stdoutPreview"] == child["stderrPreview"] == "[redacted]"
    endpoint = f"/api/sessions/{session_id}/code-mode/runs/{child['runId']}"
    trace = client.get(endpoint)
    assert trace.is_success
    result = json.loads(trace.json()["result"])
    assert result["stdout"] == result["stderr"] == "[redacted]"
    assert all(value not in trace.text for value in private_values)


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
    collect = shell_tool.collect_foreground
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

    monkeypatch.setattr(shell_tool, "collect_foreground", record)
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


def _parked_write_session(client, create_session, *, partially_done=False):
    settings_store.update(lambda s: {
        **s, "bypass_permissions": False,
        "permissions": {"allow": ["repl(*)"], "ask": ["write_file(*)"]},
    })
    assert client.patch("/api/settings/experiments/code-mode", json={"enabled": True, "ifRevision": 0}).is_success
    calls = [script_tool_call("repl", {"code": "40 + 2"}, "first")] if partially_done else []
    calls.append(script_tool_call("repl", {"code": 'tool("write_file", {"path":"pending.txt","content":"fixture"})'}, "parked"))
    return create_session([script(tool_calls=calls), script(text="Finished.")])


def _pending(sid):
    return FileCheckpointer("default").get_pending_interrupt({"configurable": {"thread_id": sid}})


def _tool_history(client, sid):
    history = client.get(f"/api/sessions/{sid}/history").json()
    return [b for m in history["messages"] for b in m["blocks"] if b["kind"] == "tool"]


@pytest.mark.timeout(20)
def test_stop_partially_completed_batch_drops_only_unanswered_calls(client, create_session, ws_conv):
    sid = _parked_write_session(client, create_session, partially_done=True)
    with ws_conv(sid) as conv:
        conv.invoke("Run two cells.")
        gate = wait_for(conv, [], "permission.request")["permission.request"]
        conv.send({"type": "stop"})
        wait_for(conv, [], "turn.stopped")
    assert not _pending(sid)
    assert [(b["id"], b["pending"], b["content"]) for b in _tool_history(client, sid)] == [
        ("first", False, "42"), ("parked", False, "(interrupted)"),
    ]
    assert json.loads(store.run_details("default", sid, gate["runId"])["error"])["error"] == "cancelled"
    assert not (paths.session_files_dir("default", sid) / "pending.txt").exists()


@pytest.mark.timeout(20)
@pytest.mark.parametrize("action", ["deadline", "reconnect", "allow", "deny"])
def test_expired_approval_settles_checkpoint_without_running_tool(client, create_session, ws_conv, monkeypatch, action):
    # Fire the production event-loop callback explicitly after advancing its durable deadline.
    callbacks = []
    schedule = asyncio.BaseEventLoop.call_later

    def record_timer(loop, delay, callback, *args, **kwargs):
        if delay > 3600 and getattr(callback, "__module__", None) == "ginno_runtime.api.stream.resume":
            callbacks.append(callback)
        return schedule(loop, delay, callback, *args, **kwargs)

    monkeypatch.setattr(asyncio.BaseEventLoop, "call_later", record_timer)
    sid = _parked_write_session(client, create_session)
    with ws_conv(sid) as conv:
        conv.invoke("Wait for approval.")
        gate = wait_for(conv, [], "permission.request")["permission.request"]
        with store.connection("default", write=True) as db:
            db.execute("UPDATE cm_approval SET expires_at = 0 WHERE approval_id = ?", (gate["approvalId"],))
        if action == "deadline":
            [expire] = callbacks
            client.portal.call(expire)
            frames = conv.recv_until("message.end", "permission.request", "error")
            assert frames[-1]["event"] == "message.end"
        elif action != "reconnect":
            send_decision(conv, gate, action)
            frames = conv.recv_until("permission.ack", "message.end")
            if not any(f["event"] == "message.end" for f in frames):
                assert store.run_details("default", sid, gate["runId"])["status"] == "error"
                frames.extend(conv.recv_until("message.end"))
            if not any(f["event"] == "permission.ack" for f in frames):
                frames.extend(conv.recv_until("permission.ack"))
            assert not next(f for f in frames if f["event"] == "permission.ack")["accepted"]
    if action == "reconnect":
        with ws_conv(sid) as conv:
            frames = conv.recv_until("message.end", "permission.request", "error")
            assert frames[-1]["event"] == "message.end"
    assert [f["id"] for f in frames if f["event"] == "tool.end"] == ["parked"]
    assert not _pending(sid)
    [block] = _tool_history(client, sid)
    assert block["failed"] and json.loads(block["content"])["error"] == "approval_expired"
    assert not (paths.session_files_dir("default", sid) / "pending.txt").exists()


@pytest.mark.parametrize("restore", [False, True], ids=["live", "restored"])
def test_existing_session_adopts_code_mode_only_on_fresh_messages(client, create_session, ws_conv, monkeypatch, restore):
    from ginno_runtime.api.stream import turn
    from ginno_runtime.session_meta import _find_meta, _session_meta_upsert

    assert runner.executor_available()
    settings_store.update(lambda s: {
        **s, "bypass_permissions": False,
        "permissions": {"allow": ["repl(*)", "read_file(*)"], "ask": ["write_file(*)"]},
    })
    code = 'tool("write_file", {"path":"next-turn.txt","content":"42"})\n42'
    sid = create_session([
        script(text="Before toggle."),
        script(tool_calls=[script_tool_call("repl", {"code": code}, "new-repl")]),
        script(text="Approved."),
        script(tool_calls=[script_tool_call("read_file", {"path": "next-turn.txt"}, "plain-read")]),
        script(text="Still the same conversation."),
    ], title="Code Mode transition")
    meta, slug = _find_meta(sid)
    meta.pop("code_mode_enabled")
    _session_meta_upsert(slug, meta)
    server_shared._SESSIONS.pop(sid)
    out = paths.session_files_dir(slug, sid) / "next-turn.txt"
    builds = []
    build = turn.build_graph

    def capture(**kwargs):
        builds.append(kwargs["code_mode_enabled"])
        return build(**kwargs)

    monkeypatch.setattr(turn, "build_graph", capture)
    async def drain():
        if task := server_shared._TURN_TASKS.get(sid):
            await task

    endpoint = "/api/settings/experiments/code-mode"
    events = []
    with ws_conv(sid) as conv:
        conv.invoke("Before enabling.")
        wait_for(conv, events, "message.end")
        client.portal.call(drain)
        assert client.patch(endpoint, json={"enabled": True, "ifRevision": 0}).is_success
        conv.invoke("Enable the local fixture.")
        gate_frame = conv.recv_until("permission.request", "message.end", "error")[-1]
        assert gate_frame["event"] == "permission.request", gate_frame
        gate = gate_frame
        client.portal.call(drain)
        assert gate["tool"] == "write_file" and not out.exists()
        assert builds == [True]
        assert client.patch(endpoint, json={"enabled": False, "ifRevision": 1}).is_success
        conv.invoke("Keep this new message out while approval is pending.")
        busy = wait_for(conv, events, "notice")["notice"]
        assert busy["i18n_key"] == "stream.busy_wait"
        assert builds == [True]

    if restore:
        server_shared._SESSIONS.pop(sid)
        server_shared._PENDING_RESUME.discard(sid)
        server_shared._PENDING_KIND.pop(sid, None)
    with ws_conv(sid) as conv:
        recovered = wait_for(conv, events, "permission.request")["permission.request"]
        assert [recovered[k] for k in _TARGET_FIELDS] == [gate[k] for k in _TARGET_FIELDS]
        send_decision(conv, recovered)
        final = wait_for(conv, events, "permission.ack", "message.end")
        assert final["permission.ack"]["accepted"] is True
        client.portal.call(drain)
        assert out.read_text() == "42" and builds == [True]
        assert client.patch(endpoint, json={"enabled": False, "ifRevision": 2}).is_success
        conv.invoke("Read it after disabling.")
        wait_for(conv, events, "message.end")
        client.portal.call(drain)
    assert builds == [True, False]
    assert not _pending(sid)
    [native, plain] = _tool_history(client, sid)
    assert (native["id"], native["content"], native["executionMode"]) == ("new-repl", "42", "code_mode")
    assert (plain["id"], plain["content"]) == ("plain-read", "42") and "executionMode" not in plain
    history = FileCheckpointer(slug).get_tuple({"configurable": {"thread_id": sid}})
    original = ["Before enabling.", "Enable the local fixture.", "Read it after disabling."]
    messages = history.checkpoint["channel_values"]["messages"]
    assert [m.content for m in messages if isinstance(m, HumanMessage) and m.content in original] == original
    assert all(m.content != "Keep this new message out while approval is pending." for m in messages)


@pytest.mark.parametrize("file_format", ["delta", "full"])
@pytest.mark.parametrize("enabled", [True, False], ids=["enable", "disable"])
def test_retry_after_the_first_input_checkpoint_keeps_selected_code_mode(
    client, create_session, ws_conv, monkeypatch, file_format, enabled,
):
    assert runner.executor_available()
    settings_store.update(lambda s: {
        **s, "context": {**s.get("context", {}), "checkpoint_mode": file_format},
        "permissions": {"allow": ["repl(*)", "read_file(*)"]},
        "code_mode": {"enabled": not enabled, "revision": 0},
    })
    call_name, args = ("repl", {"code": "40 + 2"}) if enabled else ("read_file", {"path": "fixture.txt"})
    sid = create_session([
        script(text="First turn"),
        script(tool_calls=[script_tool_call(call_name, args, "retry-call")]),
        script(text="Retry finished"),
    ], title="Retry fixture")
    (paths.session_files_dir("default", sid) / "fixture.txt").write_text("42", encoding="utf-8")
    cfg = {"configurable": {"thread_id": sid}}
    saver = FileCheckpointer("default")
    put = FileCheckpointer.put
    fault = False
    attempts = []

    def fail_after_input(self, config, checkpoint, metadata, new_versions):
        if fault and config["configurable"]["thread_id"] == sid and metadata["source"] == "loop":
            attempts.append(metadata["step"])
            raise RuntimeError("fixture fault after first input checkpoint")
        return put(self, config, checkpoint, metadata, new_versions)

    monkeypatch.setattr(FileCheckpointer, "put", fail_after_input)

    async def drain():
        if task := server_shared._TURN_TASKS.get(sid):
            await task

    endpoint = "/api/settings/experiments/code-mode"
    with ws_conv(sid) as conv:
        conv.invoke("Before starting.")
        wait_for(conv, [], "message.end")
        client.portal.call(drain)
        assert client.patch(endpoint, json={"enabled": enabled, "ifRevision": 0}).is_success
        fault = True
        conv.send({"type": "invoke", "message": "Calculate after the fault.", "turn_id": "retry-fixture"})
        frame = conv.recv_until("error", "tool.start", "message.end")[-1]
        assert frame["event"] == "error" and attempts
        client.portal.call(drain)
        fault = False
    saved = saver.get_tuple(cfg)
    assert saved.metadata["source"] == "input"
    assert saved.checkpoint["channel_values"][CODE_MODE_TURN_KEY] is (not enabled)
    assert checkpoint_code_mode(saver.get_tuple(saved.config), not enabled) is enabled
    assert client.patch(endpoint, json={"enabled": not enabled, "ifRevision": 1}).is_success
    server_shared._SESSIONS.pop(sid)
    with ws_conv(sid) as conv:
        conv.send({"type": "retry_from_checkpoint", "turn_id": "retry-fixture"})
        finished = wait_for(conv, [], "tool.end", "message.end")["tool.end"]
        assert finished["id"] == "retry-call" and not finished.get("failed")
        client.portal.call(drain)
    [receipt] = _tool_history(client, sid)
    assert (receipt.get("executionMode") == "code_mode") is enabled
    assert receipt["content"] == "42"
    messages = saver.get_tuple(cfg).checkpoint["channel_values"]["messages"]
    assert sum(isinstance(m, HumanMessage) and m.content == "Calculate after the fault." for m in messages) == 1


def test_lastwords_before_the_first_checkpoint_uses_its_saved_graph_mode(client, create_session):
    from ginno_runtime import lastwords

    assert runner.executor_available()
    settings_store.update(lambda s: {
        **s, "devswap": {"lastwords": {"mode": "auto", "min_effort": {"turn_seconds": 0}}},
        "permissions": {"allow": ["repl(*)"]},
    })
    sid = create_session([
        script(tool_calls=[script_tool_call("repl", {"code": "40 + 2"}, "recovered-repl")]),
        script(text="Recovered."),
    ], title="Lastwords mode fixture")
    prior = HumanMessage(content="Calculate 42.", id="original")
    lastwords.note_turn_start(sid, "original", "default", input_messages=[prior], code_mode=True)
    assert lastwords.write_lastwords("signal", sessions={sid: "original"}, messages_for=lambda *_: []) == 1
    [snap] = [item for item in lastwords.consume_lastwords() if item["session_id"] == sid]
    assert snap[CODE_MODE_TURN_KEY] is True and snap["user_request_head"] == prior.content
    # The original seed and live preference are both false and there is no checkpoint.
    saver = FileCheckpointer("default")
    cfg = {"configurable": {"thread_id": sid}}
    assert saver.get_tuple(cfg) is None
    assert client.portal.call(lastwords.recover_lastwords) == 1
    assert checkpoint_code_mode(saver.get_tuple(cfg), False) is True
    [receipt] = _tool_history(client, sid)
    assert receipt["id"] == "recovered-repl" and receipt["content"] == "42"


def test_fresh_message_retires_batch_whose_approval_was_never_checkpointed(
    client, create_session, ws_conv, monkeypatch,
):
    from langgraph.checkpoint.base import INTERRUPT

    sid = _parked_write_session(client, create_session, partially_done=True)
    write_pending = FileCheckpointer.put_writes
    dropped = []

    def lose_first_interrupt(self, config, writes, task_id):
        if config["configurable"]["thread_id"] == sid and any(key == INTERRUPT for key, _ in writes):
            dropped.append(task_id)
            return
        return write_pending(self, config, writes, task_id)

    monkeypatch.setattr(FileCheckpointer, "put_writes", lose_first_interrupt)
    with ws_conv(sid) as conv:
        conv.invoke("Park the second cell.")
        first = wait_for(conv, [], "tool.end")["tool.end"]
        assert first["id"] == "first"

    async def drain():
        if task := server_shared._TURN_TASKS.get(sid):
            await task

    client.portal.call(drain)
    assert dropped and not _pending(sid)
    with store.connection("default") as db:
        [pending] = db.execute("SELECT run_id FROM cm_run WHERE phase = 'waiting_approval'").fetchall()
    assert client.patch("/api/settings/experiments/code-mode", json={"enabled": False, "ifRevision": 1}).is_success
    with ws_conv(sid) as conv:
        conv.invoke("Start a fresh ordinary turn.")
        wait_for(conv, [], "message.end")
        client.portal.call(drain)
    assert not _pending(sid)
    assert [(b["id"], b["pending"], b["content"]) for b in _tool_history(client, sid)] == [
        ("first", False, "42"), ("parked", False, "(interrupted)"),
    ]
    detail = store.run_details("default", sid, pending["run_id"])
    assert json.loads(detail["error"])["error"] == "cancelled"
    assert not (paths.session_files_dir("default", sid) / "pending.txt").exists()
