"""Exercise the staged turn lifecycle with the real graph and snapshot store."""

from __future__ import annotations

import asyncio
import json
from threading import Event
from uuid import uuid4

import pytest
from langchain_core.messages import HumanMessage
from langgraph.graph import END, START, MessagesState, StateGraph

from ginno_runtime import lastwords, paths, server_shared, subagent_scheduler as subagents
from ginno_runtime.api.stream import engine
from ginno_runtime.api.stream.stages import dispatch_stream_graph
from ginno_runtime.api.stream.stages import run as stream_run
from ginno_runtime.api.stream.turn import _run_stream
from ginno_runtime.session_meta import _find_meta, _session_meta_patch
from ginno_runtime.testing.fake_model import script, script_tool_call

pytestmark = pytest.mark.e2e


def _complete_turn(client, sid, prompt):
    session = server_shared._SESSIONS[sid]
    tid = uuid4().hex
    config = {"configurable": {
        "thread_id": sid, "project_slug": "default", "agent_id": session["agent_id"],
        "turn_id": tid, "user_text": prompt,
    }}
    # Wait for the exit stack as well as the answer. message.end precedes cleanup.
    client.portal.call(_run_stream, None, session["graph"], config, prompt, session)
    return tid


@pytest.mark.parametrize("checkpoint", ["start", "complete"])
def test_staged_turn_snapshot_lifecycle(client, create_session, isolated_home, monkeypatch, checkpoint):
    # TestClient reuses the Python process after the previous lifespan shuts down.
    monkeypatch.setattr(lastwords, "_SHUTTING_DOWN", False)
    settings_path = isolated_home / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["devswap"] = {"lastwords": {"mode": "auto", "min_effort": {"tool_calls": 1}}}
    settings_path.write_text(json.dumps(settings))
    reply = "Read the fixture."
    sid = create_session([
        script(tool_calls=[script_tool_call("read_file", {"path": "fixture.txt"})]),
        script(text=reply),
    ], title="Snapshot lifecycle fixture")
    (paths.session_files_dir("default", sid) / "fixture.txt").write_text("fixture")
    snapshot = lastwords._path(sid)
    writes = []
    write = lastwords._write_atomic

    def record(path, data):
        write(path, data)
        if path == snapshot:
            writes.append(json.loads(path.read_text()))

    # Observe the real writes and allow the first tool boundary to persist in
    # the same short test turn, independently of the production throttle.
    monkeypatch.setattr(lastwords, "_write_atomic", record)
    monkeypatch.setattr(lastwords, "TOOL_WRITE_MIN_INTERVAL_S", 0)
    assert not snapshot.exists()
    prompt = "Read fixture.txt"
    tid = _complete_turn(client, sid, prompt)
    history = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    assert any(block.get("text") == reply for row in history for block in row["blocks"])
    assert writes.pop()["terminal"] == "completed"
    assert writes and all(snap["reason"] == "running" and snap["turn_id"] == tid for snap in writes)
    assert writes[0]["user_request_head"] == prompt
    assert writes[-1]["user_request_head"] == prompt
    assert writes[-1]["running_tools"] == ["read_file"]
    if checkpoint == "start":
        assert [snap["effort"]["tool_calls"] for snap in writes] == [0, 1]
    else:
        assert lastwords._worth_restoring(writes[-1])
        assert not snapshot.exists(), "a completed turn left a running snapshot on disk"
        assert lastwords.consume_lastwords() == []


def test_completed_turn_notifies_linked_assigner_without_holding_turn(
    client, create_session, ws_conv, monkeypatch,
):
    """收尾提醒扇出不得拖住回合清理。接收方用无订阅登记的派活方
    (in_links 戳):有订阅登记的 incoming 自 2026-12-04 起不再收
    linked.done(改走 worker.progress / 终态回传,见 test_session_links)。"""
    subscriber = create_session([], title="Assigner")
    sid = create_session([script(text="Finished the linked turn.")], title="Linked turn")
    _session_meta_patch("default", sid, {"in_links": [{"id": subscriber, "rel": "assigned-by", "ts": 1}]})

    observed = []
    release_subscriber = asyncio.Event()
    subscriber_entered = Event()
    subscriber_sent = Event()
    push = engine._push_session_event

    async def record(target, event, payload, turn_id=None):
        if event == "linked.done":
            subscriber_entered.set()
            await release_subscriber.wait()
            observed.append((target, payload, turn_id))
            subscriber_sent.set()
        await push(target, event, payload, turn_id)

    cleanup_entered = Event()
    release_cleanup = asyncio.Event()
    release = stream_run._release_turn_registration

    async def delay_cleanup(ctx):
        await release(ctx)
        cleanup_entered.set()
        await release_cleanup.wait()

    monkeypatch.setattr(engine, "_push_session_event", record)
    monkeypatch.setattr(stream_run, "_release_turn_registration", delay_cleanup)
    tid = uuid4().hex
    with ws_conv(sid) as conv:
        try:
            conv.send({"type": "invoke", "message": "Finish the linked turn", "turn_id": tid})
            assert conv.recv_until("message.end", "error")[-1]["event"] == "message.end"
            assert subscriber_entered.wait(5)
            assert cleanup_entered.wait(5), "subscriber fanout blocked turn cleanup"
            assert sid not in server_shared._RUNNING_TURNS
            assert [row["id"] for row in client.get("/api/running").json()["sessions"]] == [sid]
            # A probe round-trip gives an incorrectly early activity frame a
            # chance to arrive while the cleanup and subscriber gates are held.
            conv.send({"type": "ping"})
            during_cleanup = conv.recv_until("pong", "session.activity.changed")
            assert during_cleanup[-1]["event"] == "pong"

            client.portal.call(release_cleanup.set)
            finished = conv.recv_until("session.activity.changed", "error")[-1]
            assert finished == {"event": "session.activity.changed", "frame_session": sid}
            assert client.get("/api/running").json()["sessions"] == []
            assert not subscriber_sent.is_set()
        finally:
            client.portal.call(release_cleanup.set)
            client.portal.call(release_subscriber.set)
    assert subscriber_sent.wait(5)
    assert observed == [(subscriber, {
        "session_id": sid, "text": "Finished the linked turn.",
        "origin": "interactive", "worker_status": "working",
    }, tid)]


def test_opening_snapshot_uses_current_request_before_first_checkpoint(client, create_session, monkeypatch):
    monkeypatch.setattr(lastwords, "_SHUTTING_DOWN", False)
    sid = create_session([script(text="Previous response"), script(text="Current response")])
    _complete_turn(client, sid, "Previous request")
    writes = []
    original = lastwords._write_atomic

    def record(path, data):
        original(path, data)
        if path == lastwords._path(sid):
            writes.append(dict(data))

    monkeypatch.setattr(lastwords, "_write_atomic", record)
    tid = _complete_turn(client, sid, "Current request")
    assert writes[0]["turn_id"] == tid
    assert writes[0]["user_request_head"] == "Current request"
    assert writes[0]["last_agent_message"] == ""
    assert not lastwords._path(sid).exists()


async def test_unexpected_cancel_keeps_snapshot_but_stop_is_terminal(monkeypatch):
    monkeypatch.setattr(lastwords, "_SHUTTING_DOWN", False)
    entered = asyncio.Event()

    async def agent(_state):
        entered.set()
        await asyncio.Future()

    builder = StateGraph(MessagesState)
    builder.add_node("agent", agent)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    graph = builder.compile()
    sid = "cancel-fixture"
    first, second = uuid4().hex, uuid4().hex
    config = {"configurable": {"thread_id": sid, "project_slug": "default", "turn_id": first}}
    state = {"messages": [HumanMessage(content="Current request", id=first)]}
    run = asyncio.create_task(dispatch_stream_graph(graph, config, state))
    await asyncio.wait_for(entered.wait(), 3)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert json.loads(lastwords._path(sid).read_text())["turn_id"] == first

    entered.clear()
    config["configurable"]["turn_id"] = second
    state["messages"] = [HumanMessage(content="Stop request", id=second)]
    run = asyncio.create_task(dispatch_stream_graph(graph, config, state))
    await asyncio.wait_for(entered.wait(), 3)
    server_shared._TURN_STOP[sid].set()
    assert await asyncio.wait_for(run, 3) == "stopped"
    assert not lastwords._path(sid).exists()


def _subagent_session(create_session, parent, status, model, *, depth=0):
    sid = create_session(model, title="Interrupted subagent")
    _session_meta_patch("default", sid, {
        "type": "subagent", "parent_session_id": parent, "depth": depth,
        "subagent": {"status": status, "goal": "Finish the probe", "depth": depth, "titled": True},
    })
    server_shared._SESSIONS[sid]["type"] = "subagent"
    return sid


def _write_recoverable_child_snapshot(sid, reason):
    old_turn = uuid4().hex
    snap = lastwords.snapshot_from_messages(sid, "default", [
        HumanMessage(id=old_turn, content="Finish the probe"),
    ], reason=reason)
    snap.update(turn_id=old_turn, registered_turn_id=old_turn,
                effort={"tool_calls": 3, "started_at": snap["ts"] - 150, "turn_id": old_turn})
    lastwords._write_atomic(lastwords._path(sid), snap)


async def _wait_for_child_report(parent, child):
    async with asyncio.timeout(5):
        while True:
            messages = lastwords._load_thread_messages("default", parent)
            reports = [message for message in messages if child in str(
                message.additional_kwargs.get("ginno_subagent_result", ""),
            ).split(",")]
            if reports:
                return reports
            await asyncio.sleep(0.01)


def _enable_auto_recovery(isolated_home, monkeypatch):
    monkeypatch.setattr(lastwords, "_SHUTTING_DOWN", False)
    path = isolated_home / "settings.json"
    settings = json.loads(path.read_text())
    settings["devswap"] = {"lastwords": {"mode": "auto"}}
    path.write_text(json.dumps(settings))


@pytest.mark.parametrize(("reason", "nested"), [("signal", False), ("running", False), ("running", True)])
def test_subagent_recovery_settles_and_reports_to_parent(
    client, create_session, isolated_home, monkeypatch, reason, nested,
):
    _enable_auto_recovery(isolated_home, monkeypatch)
    received = []
    original_inject = subagents._inject_result

    async def record(parent, text, child):
        received.append((parent, child))
        await original_inject(parent, text, child)

    monkeypatch.setattr(subagents, "_inject_result", record)
    report = "Recovered subagent report."
    root = create_session([script(text="Root received the report.")], title="Original parent")
    parent = (_subagent_session(create_session, root, "waiting", [script(text="Merged child report.")])
              if nested else root)
    child = _subagent_session(create_session, parent, "running", [script(text=report)], depth=int(nested))
    server_shared._SESSIONS.pop(child)
    _write_recoverable_child_snapshot(child, reason)

    assert client.portal.call(subagents.reconcile_orphan_subagents) == 1 + int(nested)
    assert _find_meta(child)[0]["subagent"]["status"] == "stopped"
    assert client.portal.call(lastwords.recover_lastwords) == 1
    assert _find_meta(child)[0]["subagent"]["status"] == "done"
    receipts = [r for r in lastwords.list_receipts() if r["session_id"] == child]
    assert [r["status"] for r in receipts] == ["completed"]
    messages = client.portal.call(_wait_for_child_report, parent, child)
    assert len(messages) == 1 and report in messages[0].content

    expected = [(parent, child)]
    if nested:
        messages = client.portal.call(_wait_for_child_report, root, parent)
        assert len(messages) == 1 and "Merged child report." in messages[0].content
        assert _find_meta(parent)[0]["subagent"]["status"] == "done"
        expected.append((root, parent))
    assert client.portal.call(lastwords.recover_lastwords) == 0
    assert received == expected


@pytest.mark.parametrize("before_boot", [True, False])
def test_recovery_does_not_restart_explicitly_stopped_subagent(
    client, create_session, isolated_home, monkeypatch, before_boot,
):
    _enable_auto_recovery(isolated_home, monkeypatch)
    parent = create_session([], title="Original parent")
    child = _subagent_session(create_session, parent, "stopped" if before_boot else "running", [])
    _write_recoverable_child_snapshot(child, "signal")
    assert client.portal.call(subagents.reconcile_orphan_subagents) == int(not before_boot)
    if not before_boot:
        client.portal.call(subagents.stop_subagent_tree, child)

    assert client.portal.call(lastwords.recover_lastwords) == 0
    assert _find_meta(child)[0]["subagent"]["status"] == "stopped"
    assert not lastwords._load_thread_messages("default", child)
    assert not lastwords._load_thread_messages("default", parent)


@pytest.mark.parametrize("managed_wake", [False, True], ids=["spawn", "wake"])
def test_shutdown_cancellation_keeps_subagent_snapshot_eligible(
    client, create_session, isolated_home, monkeypatch, managed_wake,
):
    from ginno_runtime.api import stream

    _enable_auto_recovery(isolated_home, monkeypatch)
    parent = create_session([], title="Original parent")
    child = _subagent_session(create_session, parent, "running", [])
    _write_recoverable_child_snapshot(child, "signal")
    reports = []

    async def record(*args):
        reports.append(args)

    monkeypatch.setattr(subagents, "_inject_result", record)

    async def cancel_during_turn():
        entered = asyncio.Event()

        async def hang(*args, **kwargs):
            entered.set()
            await asyncio.Future()

        monkeypatch.setattr(stream, "_run_stream", hang)
        if managed_wake:
            coro = subagents._run_managed_turn_locked(child, "Finish the probe", None, asyncio.Event())
        else:
            coro = subagents._run_managed_turn(child, "Finish the probe", None)
        task = asyncio.create_task(coro)
        await asyncio.wait_for(entered.wait(), 3)
        lastwords.mark_shutdown()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    client.portal.call(cancel_during_turn)
    assert reports == []
    assert _find_meta(child)[0]["subagent"]["status"] == "running"
    assert [snap["session_id"] for snap in lastwords.consume_lastwords()] == [child]


@pytest.mark.parametrize("outcome", ["failed", "stopped"])
def test_subagent_recovery_terminal_outcome(client, create_session, isolated_home, monkeypatch, outcome):
    from ginno_runtime.api import stream

    _enable_auto_recovery(isolated_home, monkeypatch)
    parent = create_session([script(text="Parent received the failure.")], title="Original parent")
    child = _subagent_session(create_session, parent, "running", [])
    _write_recoverable_child_snapshot(child, "signal")
    run_stream = stream._run_stream

    async def finish_early(ws, graph, config, text, session, *args, **kwargs):
        if session["session_id"] == child:
            assert _find_meta(child)[0]["subagent"]["status"] == "running"
            return outcome
        return await run_stream(ws, graph, config, text, session, *args, **kwargs)

    monkeypatch.setattr(stream, "_run_stream", finish_early)
    assert client.portal.call(subagents.reconcile_orphan_subagents) == 1
    assert client.portal.call(lastwords.recover_lastwords) == 0
    assert _find_meta(child)[0]["subagent"]["status"] == outcome
    receipts = [r for r in lastwords.list_receipts() if r["session_id"] == child]
    assert [r["status"] for r in receipts] == [outcome]
    if outcome == "failed":
        reports = client.portal.call(_wait_for_child_report, parent, child)
        assert len(reports) == 1
        assert "Status: failed" in reports[0].content or "状态：失败" in reports[0].content
    else:
        assert not lastwords._load_thread_messages("default", parent)


@pytest.mark.parametrize("decision", ["answer", "stop"])
@pytest.mark.parametrize("subagent", [False, True], ids=["main", "subagent"])
def test_startup_recovery_respects_existing_question(
    client, create_session, ws_conv, isolated_home, monkeypatch, decision, subagent,
):
    monkeypatch.setattr(lastwords, "_SHUTTING_DOWN", False)
    ask = script_tool_call("ask_user", {"question": "Choose a fixture", "options": ["A", "B"]}, "ask-lw")
    model = [script(tool_calls=[ask]), script(text="Original answer completed")]
    parent = create_session([script(text="Parent received the answer.")], title="Parent") if subagent else None
    sid = _subagent_session(create_session, parent, "running", model) if subagent else create_session(model)
    settings_path = isolated_home / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["devswap"] = {"lastwords": {"mode": "auto", "min_effort": {"tool_calls": 1}}}
    settings_path.write_text(json.dumps(settings))
    graph = server_shared._SESSIONS[sid]["graph"]
    config = {"configurable": {"thread_id": sid}}

    with ws_conv(sid) as conv:
        conv.invoke("Ask the question")
        question = conv.recv_until("user.question", "error")[-1]
    assert question["event"] == "user.question"

    # Startup recovery skips sessions whose previous turn still owns its lock.
    async def finish_parking():
        async with server_shared._turn_lock(sid):
            assert graph.checkpointer.get_pending_interrupt(config)

    client.portal.call(finish_parking)
    snap = json.loads(lastwords._path(sid).read_text())
    snap["reason"] = "dev-swap"
    snap["effort"]["tool_calls"] = 1
    lastwords._write_atomic(lastwords._path(sid), snap)
    if subagent:
        assert client.portal.call(subagents.reconcile_orphan_subagents) == 1
    assert client.portal.call(lastwords.recover_lastwords) == 0
    assert lastwords.list_pending() == []
    assert lastwords.list_receipts()[0]["status"] == "awaiting_input"
    assert graph.checkpointer.get_pending_interrupt(config)[0].value["qid"] == question["qid"]
    with ws_conv(sid) as conv:
        reemitted = conv.recv_until("user.question", "error")[-1]
        assert reemitted["qid"] == question["qid"]
        if decision == "answer":
            conv.respond_answer("A", option_index=0)
            frames = conv.recv_until("runtime.lastwords_restored", "error")
            assert frames[-1]["status"] == "completed"
        else:
            conv.send({"type": "stop"})
            frames = conv.recv_until("turn.stopped", "error")
            assert frames[-1]["event"] == "turn.stopped"
            assert lastwords.list_receipts()[0]["status"] == "stopped"
            assert not lastwords._path(sid).exists()
    if decision == "answer":
        assert graph.checkpointer.get_pending_interrupt(config) is None
    assert client.portal.call(lastwords.recover_lastwords) == 0
    assert lastwords.list_pending() == []
    if subagent and decision == "answer":
        reports = client.portal.call(_wait_for_child_report, parent, sid)
        assert len(reports) == 1 and "Original answer completed" in reports[0].content
        assert _find_meta(sid)[0]["subagent"]["status"] == "done"
    elif subagent:
        assert _find_meta(sid)[0]["subagent"]["status"] == "stopped"
        assert not lastwords._load_thread_messages("default", parent)


@pytest.mark.parametrize("snapshot", ["absent", "expired", "short", "corrupt"])
def test_spawn_task_survives_without_usable_wal(
    client, create_session, isolated_home, monkeypatch, snapshot,
):
    _enable_auto_recovery(isolated_home, monkeypatch)
    root = create_session([script(text="ack")], title="Root")
    # Simulate process loss between accepting the dispatch and scheduling its first turn.
    async def never_started(*args):
        pass

    monkeypatch.setattr(subagents, "_run_managed_turn", never_started)
    goal = "A" * 600 + " end of full goal"
    spawned = client.portal.call(
        subagents.create_subagent, root, goal, "read only", "check the id", "agent", "implementer"
    )
    assert spawned["ok"], spawned
    child = spawned["session_id"]
    server_shared._TURN_STOP.pop(child, None)
    path = lastwords._path(child)
    if snapshot == "corrupt":
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("{")
    elif snapshot != "absent":
        _write_recoverable_child_snapshot(child, "running")
        snap = json.loads(path.read_text())
        if snapshot == "expired":
            snap["ts"] -= 86400
        else:
            snap["effort"].update(tool_calls=0, started_at=snap["ts"])
        lastwords._write_atomic(path, snap)
    client.portal.call(subagents.reconcile_orphan_subagents)
    from ginno_runtime.plans.watcher import _child_state

    assert client.portal.call(_child_state, child)[0] == "running"
    assert client.portal.call(lastwords.recover_lastwords) == 1
    assert _find_meta(child)[0]["subagent"]["status"] == "done"
    messages = lastwords._load_thread_messages("default", child)
    prompt = next(m.content for m in messages if m.type == "human")
    assert all(part in prompt for part in (goal, "read only", "check the id"))
    assert len(client.portal.call(_wait_for_child_report, root, child)) == 1
    client.portal.call(subagents.reconcile_orphan_subagents)
    assert client.portal.call(lastwords.recover_lastwords) == 0



@pytest.fixture
def explicit_tree_recovery(monkeypatch):
    # This test creates snapshots after TestClient starts. The lifespan's delayed
    # scan must not consume a partial tree before the explicit recovery below.
    from ginno_runtime import startup_tasks

    async def skip_delayed_scan():
        pass

    monkeypatch.setattr(startup_tasks, "_lastwords_recover_task", skip_delayed_scan)


@pytest.mark.usefixtures("explicit_tree_recovery")
def test_recover_entire_task_tree_before_first_child_finishes(
    client, create_session, isolated_home, monkeypatch,
):
    from ginno_runtime.subagent_scheduler import task_recovery as tasks

    _enable_auto_recovery(isolated_home, monkeypatch)
    root = create_session([script(text="root")])
    parent = _subagent_session(create_session, root, "waiting", [script(text="merged")])
    tasks.register(parent, "default", root, "coordinate")
    children = []
    for i in range(3):
        sid = _subagent_session(create_session, parent, "running", [script(text=f"result {i}")], depth=1)
        tasks.register(sid, "default", parent, f"brief {i}")
        children.append(sid)
    _write_recoverable_child_snapshot(children[0], "running")
    _write_recoverable_child_snapshot(parent, "signal")
    seen = []
    original = lastwords._run_lastwords_turn

    async def record(session, snap):
        if not seen:
            assert all(_find_meta(c)[0]["subagent"]["status"] == "running" for c in children)
            assert _find_meta(parent)[0]["subagent"]["status"] == "waiting"
        seen.append(session["session_id"])
        return await original(session, snap)

    monkeypatch.setattr(lastwords, "_run_lastwords_turn", record)
    client.portal.call(subagents.reconcile_orphan_subagents)
    assert not lastwords._path(parent).exists()
    assert client.portal.call(lastwords.recover_lastwords) == 3
    assert sorted(seen) == sorted(children)
    # Flush the coalescing queue explicitly; the normal 10s timer exceeds the test budget.
    async def flush():
        timer = subagents._INJECTION_FLUSH_TASKS.get(parent)
        if timer:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
            await subagents._flush_injections(parent)

    client.portal.call(flush)
    assert len(client.portal.call(_wait_for_child_report, root, parent)) == 1
    for sid in children:
        assert len(client.portal.call(_wait_for_child_report, parent, sid)) == 1
        assert not tasks._path(sid).exists()
    assert _find_meta(parent)[0]["subagent"]["status"] == "done"
    assert client.portal.call(lastwords.recover_lastwords) == 0


@pytest.mark.parametrize("case", ["stop", "cancelled_plan", "off", "remote", "missing_parent"])
def test_task_recovery_refuses_revoked_dispatch(
    client, create_session, isolated_home, monkeypatch, case,
):
    from ginno_runtime.plans import store
    from ginno_runtime.subagent_scheduler import task_recovery as tasks

    _enable_auto_recovery(isolated_home, monkeypatch)
    root = create_session([])
    sid = _subagent_session(create_session, root, "running", [])
    plan = store.create_plan(root, slug="default", title="probe", items=[{"agent_type": "implementer", "goal": "probe"}])
    pid = plan["plan_id"]
    store.mark_running("default", root, pid, "it_1", sid)
    tasks.register(sid, "default", root, "probe", (pid, "it_1"))
    _write_recoverable_child_snapshot(sid, "running")
    if case == "cancelled_plan":
        store.cancel_plan("default", root, pid)
    elif case == "off":
        monkeypatch.setattr(lastwords, "mode", lambda: "off")
    elif case == "remote":
        _session_meta_patch("default", sid, {"remote_peer": "remote"})
    elif case == "missing_parent":
        _session_meta_patch("default", sid, {"parent_session_id": "deleted"})
    client.portal.call(subagents.reconcile_orphan_subagents)
    if case == "stop":
        assert _find_meta(sid)[0]["subagent"]["status"] == "running"
        client.portal.call(subagents.stop_subagent_tree, sid)
    assert client.portal.call(lastwords.recover_lastwords) == 0
    assert _find_meta(sid)[0]["subagent"]["status"] == "stopped"
    assert not lastwords._load_thread_messages("default", sid)


def test_completed_dispatch_only_replays_settlement(client, create_session, isolated_home, monkeypatch):
    from ginno_runtime.subagent_scheduler import task_recovery as tasks

    _enable_auto_recovery(isolated_home, monkeypatch)
    root = create_session([script(text="received")])
    sid = _subagent_session(create_session, root, "running", [script(text="finished work")])
    tasks.register(sid, "default", root, "probe")
    _complete_turn(client, sid, "probe")
    assert json.loads(tasks._path(sid).read_text())["outcome"] == "completed"
    client.portal.call(subagents.reconcile_orphan_subagents)
    assert client.portal.call(lastwords.recover_lastwords) == 1
    reports = client.portal.call(_wait_for_child_report, root, sid)
    assert len(reports) == 1 and "finished work" in reports[0].content
    assert sum(m.type == "human" for m in lastwords._load_thread_messages("default", sid)) == 1



def test_interrupted_recovery_stays_pending_even_without_wal(client, create_session, isolated_home, monkeypatch):
    from ginno_runtime.subagent_scheduler import task_recovery as tasks

    _enable_auto_recovery(isolated_home, monkeypatch)
    root = create_session([])
    sid = _subagent_session(create_session, root, "running", [])
    tasks.register(sid, "default", root, "probe")
    client.portal.call(subagents.reconcile_orphan_subagents)
    snap = json.loads(lastwords._path(sid).read_text())
    claim = lastwords._save_receipt(snap, "running", resume_turn_id="lost-attempt")
    lastwords.drop_lastwords(sid)
    client.portal.call(subagents.reconcile_orphan_subagents)
    assert client.portal.call(lastwords.recover_lastwords) == 0
    pending = lastwords.list_pending(now=claim["updated_at"] + 86400)
    assert len(pending) == 1 and pending[0]["uncertain"]
    assert pending[0]["recovery_id"] == claim["recovery_id"]
    result = client.portal.call(lastwords.confirm_dismissal, sid, claim["recovery_id"])
    assert result["had"]
    assert _find_meta(sid)[0]["subagent"]["status"] == "stopped"
    assert not tasks._path(sid).exists()
    client.portal.call(subagents.reconcile_orphan_subagents)
    assert client.portal.call(lastwords.recover_lastwords) == 0


def test_cancelled_plan_cannot_start_queued_recovery(client, create_session, isolated_home, monkeypatch):
    from ginno_runtime.plans import store
    from ginno_runtime.subagent_scheduler import task_recovery as tasks

    _enable_auto_recovery(isolated_home, monkeypatch)
    root = create_session([])
    sid = _subagent_session(create_session, root, "running", [])
    pid = store.create_plan(root, slug="default", title="probe", items=[{"agent_type": "implementer", "goal": "probe"}])["plan_id"]
    store.mark_running("default", root, pid, "it_1", sid)
    tasks.register(sid, "default", root, "probe", (pid, "it_1"))
    client.portal.call(subagents.reconcile_orphan_subagents)
    snap = json.loads(lastwords._path(sid).read_text())
    lastwords._save_receipt(snap, "queued", via="auto")
    store.cancel_plan("default", root, pid)
    assert not client.portal.call(lastwords._run_recovery_job, snap)
    assert _find_meta(sid)[0]["subagent"]["status"] == "stopped"
    assert not lastwords._load_thread_messages("default", sid)



def test_notify_dispatch_needs_explicit_resume(client, create_session, isolated_home, monkeypatch):
    from ginno_runtime.subagent_scheduler import task_recovery as tasks

    monkeypatch.setattr(lastwords, "mode", lambda: "notify")
    root = create_session([script(text="received")])
    sid = _subagent_session(create_session, root, "running", [script(text="confirmed")])
    tasks.register(sid, "default", root, "probe")
    client.portal.call(subagents.reconcile_orphan_subagents)
    assert client.portal.call(lastwords.recover_lastwords) == 0
    pending = lastwords.pending_resume_snapshot(sid)
    assert pending and not pending["uncertain"]
    assert not any(m.type == "ai" for m in lastwords._load_thread_messages("default", sid))
    result = client.portal.call(lastwords.resume_pending, sid, pending["recovery_id"])
    assert result["ok"]
    assert not client.portal.call(lastwords.resume_pending, sid, pending["recovery_id"])["ok"]
    assert len(client.portal.call(_wait_for_child_report, root, sid)) == 1
    assert _find_meta(sid)[0]["subagent"]["status"] == "done"


@pytest.mark.parametrize("parent_status", ["waiting", "running"])
def test_interrupted_parent_collects_settled_children(
    client, create_session, isolated_home, monkeypatch, parent_status,
):
    from ginno_runtime.subagent_scheduler import task_recovery as tasks

    _enable_auto_recovery(isolated_home, monkeypatch)
    root = create_session([script(text="received")])
    parent = _subagent_session(create_session, root, parent_status, [script(text="merged")])
    child = _subagent_session(create_session, parent, "done", [], depth=1)
    sa = _find_meta(child)[0]["subagent"]
    _session_meta_patch("default", child, {"subagent": {**sa, "result_summary": "first child result"}})
    tasks.register(parent, "default", root, "coordinate")
    client.portal.call(subagents.reconcile_orphan_subagents)
    assert client.portal.call(lastwords.recover_lastwords) == 1
    assert len(client.portal.call(_wait_for_child_report, root, parent)) == 1
    messages = lastwords._load_thread_messages("default", parent)
    assert any("first child result" in m.content for m in messages if m.type == "human")
    assert not lastwords._load_thread_messages("default", child)
