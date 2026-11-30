"""Code Mode transport tests with a real checkpoint and a local ledger."""

from datetime import datetime, timezone
import time
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
import pytest

from ginno_runtime import server_shared as shared
from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.code_mode import store
from ginno_runtime.state import AgentState
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.api
_TARGET = ("runId", "parentToolCallId", "innerCallId", "approvalId")


def _seed_gate(session_id, run_id, outer_id, gate_id):
    args = {"path": "report.txt"}
    ledger = store.Ledger("default", session_id, run_id)
    ledger.open_run(f"ai-{run_id}", outer_id, "fixture-turn", "1 + 1", "1 + 1", "scope", timeout_s=120)
    with ledger.mutate() as (db, run):
        digest = store.args_hash(args)
        db.execute("""INSERT INTO cm_step
            (run_id,sequence,name,status,request_hash,effective_hash,args,args_preview,details)
            VALUES (?,1,'write_file','waiting_approval',?,?,?,? ,?)""",
                   (run_id, digest, digest, store.encode(args), "report.txt",
                    store.encode({"outputPreview": "sk-abcdefghijklmnopqrstuvwx", "env": "private",
                                  "diff": {"text": "+ report", "heap": "private"}})))
        db.execute("""INSERT INTO cm_approval(approval_id,run_id,sequence,generation,args_hash,expires_at)
            VALUES (?,?,1,?,?,?)""",
                   (gate_id, run_id, run["generation"], digest, time.time() + 60))
        ledger.update(db, phase="waiting_approval", inner_count=1, suspended=b"private heap")
        return store.approval_payload(run, ledger.step(db, 1), {"approval_id": gate_id})


def _event(conv, name):
    return next(event for event in conv.recv_until(name, "error") if event["event"] == name)


def _respond(conv, gate, decision="allow", **override):
    conv.send({"type": "permission_response", "decision": decision,
               **{key: gate[key] for key in _TARGET}, **override})
    return _event(conv, "permission.ack")["accepted"]


def test_ws_targets_real_interrupt_on_reconnect_and_duplicate(create_session, ws_conv):
    sid = create_session([script(text="unused")])
    first = _seed_gate(sid, "run1", "parent1", "approval1")
    # Different run, so its approval gates are independent of the previous run.
    other_sid = create_session([script(text="unused")])
    other = _seed_gate(other_sid, "outside", "parent1", "outside-gate")
    executed = []
    ordinary = {"kind": "permission_request", "tool": "write_file", "args": {"path": "regular.txt"}}

    def first_node(state):
        value = interrupt(first)
        executed.append(("first", value))
        ledger = store.Ledger("default", sid, first["runId"])
        with ledger.mutate() as (db, _):
            ledger.finish(db, "2", "success")
        return {"messages": []}

    def ordinary_node(state):
        executed.append(("ordinary", interrupt(ordinary)))
        return {"messages": []}

    def prepare_next(state):
        _seed_gate(sid, "run2", "parent2", "approval2")
        return {"messages": []}

    second = {**first, "runId": "run2", "parentToolCallId": "parent2",
              "innerCallId": "run2/1", "approvalId": "approval2"}

    def second_node(state):
        executed.append(("second", interrupt(second)))
        return {"messages": [AIMessage(content="finished", id="cm-finished")]}

    graph = StateGraph(AgentState)
    for name, node in [("first", first_node), ("ordinary", ordinary_node),
                       ("prepare_next", prepare_next), ("second", second_node)]:
        graph.add_node(name, node)
    for left, right in [(START, "first"), ("first", "ordinary"), ("ordinary", "prepare_next"),
                        ("prepare_next", "second"), ("second", END)]:
        graph.add_edge(left, right)
    shared._SESSIONS[sid]["graph"] = graph.compile(checkpointer=FileCheckpointer("default"))

    with ws_conv(sid) as conv:
        conv.invoke("run two scripts with a normal tool in between")
        prompt = _event(conv, "permission.request")
        assert {key: prompt[key] for key in _TARGET} == {key: first[key] for key in _TARGET}

    # A fresh socket can reconstruct the checkpoint after volatile flags are lost.
    shared._PENDING_RESUME.discard(sid)
    shared._PENDING_KIND.pop(sid, None)
    with ws_conv(sid) as conv:
        prompt = _event(conv, "permission.request")
        assert {key: prompt[key] for key in _TARGET} == {key: first[key] for key in _TARGET}
        conv.respond_permission("allow")  # Legacy clients cannot answer this checkpoint.
        assert not _respond(conv, other)
        assert not _respond(conv, first, innerCallId="wrong-step")
        assert executed == []
        # The ACK and the next prompt can race on the socket. Collect both.
        conv.send({"type": "permission_response", "decision": "allow", **{k: first[k] for k in _TARGET}})
        received = {}
        while {"permission.ack", "permission.request"} - received.keys():
            event = conv.recv()
            assert event["event"] != "error", event
            received[event["event"]] = event
        assert received["permission.ack"]["accepted"] is True
        assert received["permission.request"]["args"] == ordinary["args"]
        assert all(k not in received["permission.request"] for k in _TARGET)
        assert _respond(conv, first)  # Same decision acknowledged without resuming the ordinary gate.
        assert not _respond(conv, first, decision="deny")
        assert [name for name, _ in executed] == ["first"]
        conv.respond_permission("allow")
        assert _event(conv, "permission.request")["approvalId"] == second["approvalId"]
        assert _respond(conv, first)
        assert [name for name, _ in executed] == ["first", "ordinary"]
        conv.send({"type": "permission_response", "decision": "deny", **{k: second[k] for k in _TARGET}})
        events = {}
        while {"permission.ack", "message.end"} - events.keys():
            event = conv.recv()
            assert event["event"] != "error", event
            events[event["event"]] = event
        assert events["permission.ack"]["accepted"] is True
        assert _respond(conv, second, decision="deny")

    assert executed == [
        ("first", {"decision": "allow", **{k: first[k] for k in _TARGET}}),
        ("ordinary", {"decision": "allow"}),
        ("second", {"decision": "deny", **{k: second[k] for k in _TARGET}}),
    ]


def test_history_header_revision_and_detail_session_isolation(client, create_session):
    sid = create_session([script(text="unused")])
    other = create_session([script(text="unused")])
    first = _seed_gate(sid, "private-run", "parent1", "gate1")
    cp = FileCheckpointer("default")
    messages = [
        HumanMessage(id="user", content="run a script"),
        AIMessage(id="ai-private-run", content="", tool_calls=[
            {"id": "parent1", "name": "repl", "args": {"code": "SECRET CODE"}},
            {"id": "same-name", "name": "repl", "args": {"query": "ordinary external tool"}},
        ]),
        ToolMessage(id="result", name="repl", tool_call_id="parent1", content="2",
                    additional_kwargs={"ginno_code_mode": {"runId": first["runId"], "revision": 1}}),
        ToolMessage(id="external", name="repl", tool_call_id="same-name", content="normal result"),
        AIMessage(id="answer", content="done"),
    ]
    cp.put({"configurable": {"thread_id": sid}}, {
        "v": 4, "id": str(uuid4()), "ts": datetime.now(timezone.utc).isoformat(),
        "channel_values": {"messages": messages}, "channel_versions": {"messages": 1},
        "versions_seen": {}, "updated_channels": ["messages"],
    }, {"source": "loop", "step": 1, "parents": {}}, {"messages": 1})

    url = f"/api/sessions/{sid}/history"
    for suffix in ("", "?turns=8", "?index=true"):
        response = client.get(url + suffix).json()
        blocks = [b for row in response["messages"] for b in row["blocks"] if b["kind"] == "tool"]
        assert [(b["id"], b.get("executionMode")) for b in blocks] == [
            ("parent1", "code_mode"), ("same-name", None),
        ]
        assert blocks[0]["codeMode"] == {"runId": "private-run", "innerCount": 1,
                                         "revision": 2, "detailAvailable": True}
        assert "SECRET CODE" not in str(response)
        assert "innerCalls" not in str(response)

    previous = client.get(url + "?index=true").json()["revision"]
    with store.Ledger("default", sid, first["runId"]).mutate() as (db, _):
        store.Ledger("default", sid, first["runId"]).update(db, status="waiting_approval")
    assert client.get(url + f"?index=true&revision={previous}").json()["revision"] != previous

    detail_url = f"/api/sessions/{sid}/code-mode/runs/private-run"
    detail = client.get(detail_url).json()
    assert detail["code"] == "1 + 1"
    assert detail["parentToolCallId"] == "parent1"
    assert detail["innerCalls"] == [{"innerCallId": "private-run/1", "sequence": 1, "name": "write_file",
                                      "status": "waiting_approval", "argsPreview": "report.txt",
                                      "outputPreview": "[REDACTED]", "diff": {"text": "+ report"}}]
    for suffix in (f"{other}/code-mode/runs/private-run", f"{sid}/code-mode/runs/missing",
                   "missing/code-mode/runs/private-run"):
        assert client.get(f"/api/sessions/{suffix}").status_code == 404
    assert client.delete(f"/api/sessions/{sid}").status_code == 200
    assert store.run_details("default", sid, first["runId"]) is None
    assert client.get(detail_url).status_code == 404


@pytest.mark.timeout(35)
@pytest.mark.parametrize("stop_before_dispatch", [False, True], ids=["resume", "stop-before-dispatch"])
def test_reconnect_reconciles_committed_approval(client, create_session, ws_conv, monkeypatch, stop_before_dispatch):
    from ginno_runtime import paths, settings_store
    from ginno_runtime.code_mode import runner
    from ginno_runtime.testing.fake_model import script_tool_call
    from ginno_runtime.tools import builtin

    if not runner.executor_available():
        pytest.skip("Code Mode requires the pinned Monty client and worker")
    settings_store.update(lambda settings: {
        **settings, "bypass_permissions": False,
        "permissions": {"allow": ["repl(*)"], "ask": ["write_file(*)"]},
    })
    assert client.patch("/api/settings/experiments/code-mode", json={
        "enabled": True, "ifRevision": 0,
    }).status_code == 200
    sid = create_session([
        script(tool_calls=[script_tool_call("repl", {
            "code": 'tool("write_file", {"path": "recovered.txt", "content": "recovered"})["bytes_written"]',
        }, "recover-parent")]),
        script(text="finished"),
    ])
    output = paths.session_files_dir("default", sid) / "recovered.txt"
    writes = []
    atomic_write = builtin._atomic_write_text

    def count_write(path, text):
        if path == output:
            writes.append(text)
        atomic_write(path, text)

    monkeypatch.setattr(builtin, "_atomic_write_text", count_write)
    with ws_conv(sid) as conv:
        conv.invoke("Write the recovery fixture")
        gate = _event(conv, "permission.request")
        assert gate["parentToolCallId"] == "recover-parent"
        assert gate["tool"] == "write_file"

    async def wait_for_parked_turn():
        task = shared._TURN_TASKS.get(sid)
        if task is not None:
            await task

    client.portal.call(wait_for_parked_turn)
    # Reproduce a crash after the durable decision but before spawning a task.
    answer = {"decision": "allow", **{key: gate[key] for key in _TARGET}}
    assert store.accept_approval("default", sid, answer)
    assert not output.exists()
    shared._SESSIONS.pop(sid)
    shared._PENDING_RESUME.discard(sid)
    shared._PENDING_KIND.pop(sid, None)
    assert sid not in shared._TURN_TASKS

    if stop_before_dispatch:
        from ginno_runtime.api.stream import resume

        spawn_resume = resume._spawn_resume_task

        def stop_after_scheduling(session_id, value, config):
            spawn_resume(session_id, value, config)
            # Stop sees a queued resume task and sets the cooperative event.
            shared._TURN_STOP[session_id].set()

        monkeypatch.setattr(resume, "_spawn_resume_task", stop_after_scheduling)
        with ws_conv(sid) as conv:
            _event(conv, "turn.stopped")
            assert store.run_details("default", sid, gate["runId"])["status"] == "error"
            assert not FileCheckpointer("default").get_pending_interrupt({"configurable": {"thread_id": sid}})
        assert writes == []
        assert not output.exists()
        return

    with ws_conv(sid) as conv, ws_conv(sid) as second_connection:
        events = conv.recv_until("message.end", "error")
        assert events[-1]["event"] == "message.end", events
        assert not any(e["event"] == "permission.request" for e in events)
        assert [e["id"] for e in events if e["event"] == "tool.end"] == ["recover-parent"]
        assert sum(e["event"] == "code.changed" for e in events) == 1
        assert _respond(second_connection, gate)
    assert writes == ["recovered"]
    assert output.read_text(encoding="utf-8") == "recovered"


async def test_reconnect_after_scheduling_does_not_wait_for_the_running_turn(monkeypatch):
    from ginno_runtime.api.stream import resume

    target = dict(zip(_TARGET, ("running", "parent", "running/1", "accepted"), strict=True))
    key = ("default", "active-session", *target.values())
    monkeypatch.setitem(resume._approval_receipts, key, "allow")
    monkeypatch.setattr(resume, "_turn_lock", lambda _: pytest.fail("resume already owns the turn"))
    assert await resume.recover_code_mode_approval(
        {"project_slug": "default"}, {"configurable": {"thread_id": "active-session"}}, target,
    )
