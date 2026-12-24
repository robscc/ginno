"""E2E: the subagent P1 loop against the REAL server machinery.

Covers the seam the unit tests deliberately fake: scheduler spawn → a REAL
child turn through ``_run_stream`` (own checkpoint, own graph) → the completion
gate finalizes ``done`` → the result is injected into the idle parent as a NEW
turn whose entry HumanMessage carries the ``ginno_subagent_result`` tag, with
``subagent.spawned`` / ``subagent.status`` frames reaching the parent socket
(contracts 2/3/6).
"""

from __future__ import annotations

import asyncio
import time

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import subagent_scheduler as sched
from ginno_runtime.testing.fake_model import (
    ScriptedChatModel,
    script,
    script_raise,
)

pytestmark = pytest.mark.e2e


def test_spawn_to_result_injection_full_loop(client, create_session, monkeypatch):
    # Script 1 = the child's final report (short → no compression call);
    # script 2 = the parent's reply to the injected result (the wake turn).
    model = ScriptedChatModel(
        scripts=[
            script(text="证据：测试输出。结论：任务完成。"),
            script(text="子代理结论：任务完成。"),
        ]
    )
    monkeypatch.setattr("ginno_runtime.api.sessions.build_model", lambda *a, **k: model)
    monkeypatch.setattr(sched, "_SPAWN_LOCK", asyncio.Lock())  # fresh loop binding
    parent = create_session(model, agent_id="dev")

    with client.websocket_connect(f"/api/ws/sessions/{parent}") as ws:
        res = client.portal.call(
            sched.create_subagent, parent, "独立小任务", "只读", "有结论", "agent", "implementer"
        )
        assert res["ok"] and res["depth"] == 0
        child = res["session_id"]

        # Drain the parent socket until the wake turn finishes (or errors —
        # an error must also end the wait, or a failure hangs the test).
        events = []
        while True:
            ev = ws.receive_json()
            events.append(ev)
            if ev.get("event") in ("message.end", "error"):
                break
        names = [e.get("event") for e in events]
        assert not events_of_local(events, "error"), events
        # contract 2: spawned + terminal status reach the parent's sockets
        assert "subagent.spawned" in names
        statuses = [e for e in events if e.get("event") == "subagent.status"]
        assert statuses and statuses[-1]["session_id"] == child
        assert statuses[-1]["status"] == "done"
        assert statuses[-1]["parent_session_id"] == parent
        # the injection opened a REAL new turn on the idle parent (§5.5)
        assert "turn.start" in names

    # child meta finalized (contract 1: status + result_summary backfilled)
    child_meta = client.get(f"/api/sessions/{child}").json()
    assert child_meta["type"] == "subagent"
    assert child_meta["parent_session_id"] == parent
    assert child_meta["depth"] == 0
    assert child_meta["subagent"]["status"] == "done"
    assert child_meta["subagent"]["result_summary"].startswith("证据")
    assert child_meta["subagent"]["goal"] == "独立小任务"

    # contract 3: the parent transcript carries the structured injection
    # (kind="subagent_result" block; the legacy "ginno_subagent_result
    # session=" text prefix was folded into the block)
    hist = client.get(f"/api/sessions/{parent}/history").json()["messages"]
    result_blocks = [
        b
        for m in hist
        for b in (m.get("blocks") or [])
        if isinstance(b, dict) and b.get("kind") == "subagent_result"
    ]
    assert result_blocks and result_blocks[0]["sessionId"] == child
    blob = json.dumps(hist, ensure_ascii=False)
    assert "独立小任务" in blob
    # ...and the parent's scripted reply landed after it (the wake turn ran)
    assert "子代理结论" in blob


def events_of_local(events: list[dict], name: str) -> list[dict]:
    return [e for e in events if e.get("event") == name]


def test_retry_of_abandoned_failed_subagent_stays_failed(
    client, create_session, monkeypatch
):
    """A checkpoint retry of an ABANDONED failed subagent turn runs under a
    DERIVED exec turn id, but the failure is persisted under the original
    client-facing id (``last_error.turn_id`` = ``_ui_turn_id``). The settle
    gate must key on the ui id: passing the derived id misses the record, and
    a permanently failed retry settles "done" — a phantom summary is injected
    into the parent while the UI shows the error card."""
    boom = ValueError("permanent provider failure")
    model = ScriptedChatModel(scripts=[script_raise(boom)] * 8)
    monkeypatch.setattr("ginno_runtime.api.sessions.build_model", lambda *a, **k: model)
    monkeypatch.setattr(sched, "_SPAWN_LOCK", asyncio.Lock())  # fresh loop binding
    parent = create_session(model, agent_id="dev")

    with client.websocket_connect(f"/api/ws/sessions/{parent}") as ws:
        res = client.portal.call(
            sched.create_subagent, parent, "会失败的任务", "", "", "agent", "implementer"
        )
        assert res["ok"]
        child = res["session_id"]
        # The first (headless) child turn fails permanently: the parent's socket
        # sees the failed finalize (§5.7 failure reporting).
        while True:
            ev = ws.receive_json()
            if ev.get("event") == "subagent.status":
                break
        assert ev["session_id"] == child and ev["status"] == "failed"

    from ginno_runtime.checkpointer import ABANDONED_TURNS
    from ginno_runtime.session_meta import _find_meta

    # Read the meta from disk (the gate's own source of truth): the HTTP GET
    # round-trips the in-memory entry INCLUDING the model object, whose
    # scripted raise-markers are not JSON-serializable.
    found = _find_meta(child)
    assert found
    ui_turn_id = ((found[0].get("last_error") or {}).get("turn_id")) or ""
    assert ui_turn_id
    # What the stall-watchdog / stop path leaves behind: the original id is
    # abandoned, so the retry handler derives "…--r<hex>" for checkpoint writes.
    ABANDONED_TURNS.add(ui_turn_id)

    with client.websocket_connect(f"/api/ws/sessions/{child}") as cws:
        cws.send_json({"type": "retry_from_checkpoint", "turn_id": ui_turn_id})
        while True:
            ev = cws.receive_json()
            if ev.get("event") in ("error", "message.end"):
                break
        assert ev.get("event") == "error"  # the retry failed too

        # The settle gate runs as a background task — poll for it to land.
        deadline = time.time() + 10.0
        status = ""
        while time.time() < deadline:
            f2 = _find_meta(child)
            status = ((f2[0].get("subagent") or {}).get("status")) if f2 else ""
            if status in ("done", "failed", "stopped"):
                break
            time.sleep(0.1)
        # Pre-fix this read "done": the gate was handed the derived exec id,
        # missed last_error (keyed on the ui id) and treated the failed retry
        # as a success.
        assert status == "failed", status


def test_parent_socket_receives_no_child_turn_frames(client, create_session, monkeypatch):
    """Leak guard (2026-10-01 report): while a child's turn streams, the
    PARENT's socket must receive only subagent.* frames — never the child's
    token/thinking/tool frames. Any turn-stream frame on the parent socket
    before the parent's own wake turn started would render the child's
    reasoning inside the parent's bubble."""
    model = ScriptedChatModel(
        scripts=[
            script(text="子报告：完成。"),
            script(text="父回复：已收到。"),
        ]
    )
    monkeypatch.setattr("ginno_runtime.api.sessions.build_model", lambda *a, **k: model)
    monkeypatch.setattr(sched, "_SPAWN_LOCK", asyncio.Lock())
    parent = create_session(model, agent_id="dev")

    with client.websocket_connect(f"/api/ws/sessions/{parent}") as ws:
        res = client.portal.call(
            sched.create_subagent, parent, "独立小任务", "", "", "agent", "implementer"
        )
        assert res["ok"]

        events = []
        while True:
            ev = ws.receive_json()
            events.append(ev)
            if ev.get("event") in ("message.end", "error"):
                break

    stream_events = ("token.delta", "thinking.delta", "tool.start", "tool.args", "tool.end")
    first_turn_start = next(
        (i for i, e in enumerate(events) if e.get("event") == "turn.start"), None
    )
    assert first_turn_start is not None, "the parent wake turn never started"
    # 对照面：父 socket 在唤醒 turn 之前确实收到了子代理这一轮的进度帧
    # （spawned + 终态 done）——子轮真的流式跑过，且父 socket 是活的；
    # 否则「无泄漏」只是对一个没收到任何帧的 socket 空转。
    pre = events[:first_turn_start]
    assert [e.get("event") for e in pre if e.get("event") == "subagent.spawned"] == [
        "subagent.spawned"
    ], [e.get("event") for e in pre]
    assert all(e["session_id"] == res["session_id"] for e in pre if e.get("event") == "subagent.spawned")
    statuses = [e for e in pre if e.get("event") == "subagent.status"]
    assert statuses, [e.get("event") for e in pre]
    assert statuses[-1]["status"] == "done"
    assert statuses[-1]["session_id"] == res["session_id"]
    assert statuses[-1]["parent_session_id"] == parent
    # 子会话自己拿到了这一轮的完整输出（没有靠「子轮没跑」来通过）
    child_hist = client.get(f"/api/sessions/{res['session_id']}/history").json()["messages"]
    assert any(
        m["role"] == "assistant"
        and [b.get("text") for b in m.get("blocks") or [] if b.get("kind") == "text"] == ["子报告：完成。"]
        for m in child_hist
    ), child_hist
    # 唤醒 turn 自己的流式帧（父 turn_id）照常到达——守卫没有误伤父轮
    parent_stream = [
        e for e in events[first_turn_start:] if e.get("event") in stream_events
    ]
    assert parent_stream and all(
        e.get("turn_id") == events[first_turn_start].get("turn_id") for e in parent_stream
    ), parent_stream[:3]
    leaked = [
        e
        for e in pre
        if e.get("event") in stream_events
    ]
    assert not leaked, f"child turn frames leaked into the parent socket: {leaked[:3]}"


def test_concurrent_child_stream_never_lands_on_parent_socket(
    client, create_session, monkeypatch
):
    """Structural invariant, concurrent shape: while the parent's own turn is
    streaming AND its child streams at the same time, every turn-stream frame
    on the parent's socket must carry a turn_id the parent's own run minted.
    (2026-10-01 report: a child's thinking showed up inside the parent's
    bubble — this pins the runtime half of that contract with real sockets.)
    """
    from ginno_runtime import server_shared

    class _FakeWS:
        def __init__(self):
            self.frames = []

        async def send_text(self, data):
            self.frames.append(json.loads(data))

    # 父子各用一个 ScriptedChatModel：fake 的脚本游标是全局的，共用一个实例时
    # 「谁先调模型」决定谁拿到哪条脚本——并发下父轮会拿到子的台词，断言失真。
    parent_model = ScriptedChatModel(
        scripts=[script(text="父轮的长回复文本。" * 40), script(text="父：已收到。")]
    )
    child_model = ScriptedChatModel(scripts=[script(text="子报告：完成。")])
    routing = {"child": False}
    monkeypatch.setattr(
        "ginno_runtime.api.sessions.build_model",
        lambda *a, **k: child_model if routing["child"] else parent_model,
    )
    monkeypatch.setattr(sched, "_SPAWN_LOCK", asyncio.Lock())
    parent = create_session(parent_model, agent_id="dev")

    sock = _FakeWS()
    server_shared._SESSION_WS[parent] = [sock]

    async def drive():
        from ginno_runtime.api.sessions import _ensure_session
        from ginno_runtime.api.stream import _run_stream

        p_session = _ensure_session(parent)
        p_turn = "turn-parent-concurrent"
        cfg = {
            "configurable": {
                "thread_id": parent,
                "project_slug": p_session["project_slug"],
                "agent_id": "dev",
                "turn_id": p_turn,
            }
        }
        server_shared._RUNNING_TURNS[parent] = p_turn
        try:
            await _run_stream(None, p_session["graph"], cfg, "父轮", p_session, "dev")
        finally:
            server_shared._RUNNING_TURNS.pop(parent, None)
        return p_turn

    async def main():
        p_turn = await drive_impl()
        return p_turn

    async def drive_impl():
        import asyncio as _a

        from ginno_runtime.api.sessions import _ensure_session
        from ginno_runtime.api.stream import _run_stream

        p_session = _ensure_session(parent)
        p_turn = "turn-parent-concurrent"
        cfg = {
            "configurable": {
                "thread_id": parent,
                "project_slug": p_session["project_slug"],
                "agent_id": "dev",
                "turn_id": p_turn,
            }
        }
        server_shared._RUNNING_TURNS[parent] = p_turn
        parent_task = _a.create_task(
            _run_stream(None, p_session["graph"], cfg, "父轮", p_session, "dev")
        )
        # A real child turn streams concurrently with the parent's.
        routing["child"] = True  # 此后新建的会话（只有子会话）拿到子模型
        res = await sched.create_subagent(parent, "并发子任务", agent_type="implementer")
        assert res["ok"]
        res_child.update(res)
        await parent_task
        # let the child's turn (spawned in background) finish too
        await _a.sleep(0.5)
        server_shared._RUNNING_TURNS.pop(parent, None)
        return p_turn

    res_child: dict = {}
    # 子轮起跑时父轮是否仍在 running（runner 懒导入 ``api.stream._run_stream``，
    # 所以在源模块上打 spy 即可被子轮路径取到；spy 只观测，不改行为）
    child_starts_while_parent_running = False

    import ginno_runtime.api.stream as _stream_mod

    _real_run_stream = _stream_mod._run_stream

    def _spy_run_stream(ws, graph, config, *a, **kw):
        nonlocal child_starts_while_parent_running
        if config["configurable"]["thread_id"] != parent:
            child_starts_while_parent_running = (
                server_shared._RUNNING_TURNS.get(parent) == "turn-parent-concurrent"
            )
        return _real_run_stream(ws, graph, config, *a, **kw)

    monkeypatch.setattr(_stream_mod, "_run_stream", _spy_run_stream)
    p_turn = client.portal.call(main)

    stream_events = ("token.delta", "thinking.delta", "tool.start", "tool.args", "tool.end")
    started = {
        f.get("turn_id") for f in sock.frames if f.get("event") == "turn.start"
    }
    started.add(p_turn)  # our hand-driven parent turn announces itself via _ev too
    # 对照面：假 socket 真的收到了父模型的流式帧（否则「无外来帧」是空转），
    # 且文本只能是父脚本里的台词——子报告文本一个字都不能出现在这里。
    # 唤醒轮是否在测试窗口内到达取决于子轮终态与父轮收尾的时序，故不钉其有无。
    all_stream = [f for f in sock.frames if f.get("event") in stream_events]
    assert all_stream, "the fake parent socket captured no stream frames at all"
    long_reply = "父轮的长回复文本。" * 40
    joined = "".join(
        f.get("content", "") for f in all_stream if f.get("event") == "token.delta"
    )
    assert joined in (long_reply, "父：已收到。", long_reply + "父：已收到。"), (
        f"non-parent text on the parent socket: {joined[:80]!r}"
    )
    foreign = [
        f
        for f in sock.frames
        if f.get("event") in stream_events
        and (f.get("turn_id") is None or f.get("turn_id") not in started)
    ]
    assert not foreign, f"foreign-turn frames on the parent socket: {foreign[:3]}"


@pytest.mark.asyncio
async def test_watch_digest_e2e_every_content_pushed(isolated_home, ws_conv, create_session):
    """e2e（2026-11-06 用户定规，点名必须覆盖）：watch 的 digest「只要有
    summarize 的内容都要推」——目标连续两轮 settle（间隔秒级，远小于任何
    节流窗）→ 订阅方两条 digest 全部收到，一条不吞。真实 ws 双 turn。"""
    from ginno_runtime.worker_bus import watch as ww
    from ginno_runtime.session_meta import _session_meta_upsert, _session_meta_patch
    from ginno_runtime.checkpointer import FileCheckpointer
    import time as _t

    sub = create_session(
        ScriptedChatModel(scripts=[script("收到A"), script("收到B")]), agent_id="dev"
    )
    tgt = create_session(
        ScriptedChatModel(scripts=[script("第一轮结论：A"), script("第二轮结论：B")]),
        agent_id="dev", title="目标",
    )
    # 订阅方 digest 订阅目标（watch_worker 的落盘形态，last_digest=0）
    _session_meta_patch("default", tgt, {"subscribers": [
        {"session_id": sub, "want": "digest", "since": int(_t.time()), "last_digest": 0}
    ]})
    ww._WATCHED.add(tgt)
    cp = FileCheckpointer("default")

    def last_msgs(sid):
        tup = cp.get_tuple({"configurable": {"thread_id": sid}})
        return (tup.checkpoint.get("channel_values") or {}).get("messages") if tup else []

    # 目标连续两轮真实 turn（秒级间隔）
    with ws_conv(tgt) as conv:
        conv.invoke("跑第一轮")
        conv.recv_until("message.end", "error")
    ww._WATCHED.add(tgt)  # hook 后仍保留（digest 订阅不清快查表）
    with ws_conv(tgt) as conv:
        conv.invoke("跑第二轮")
        conv.recv_until("message.end", "error")

    # 订阅方 checkpoint 应含两条 digest 信封（一条不吞）
    for _ in range(50):
        msgs = last_msgs(sub) or []
        digests = [m for m in msgs
                   if getattr(m, "additional_kwargs", {}).get("ginno_worker_msg", {}).get("kind") == "digest"
                   or "kind=\"digest\"" in str(getattr(m, "content", ""))]
        if len(digests) >= 2:
            break
        await asyncio.sleep(0.2)
    msgs = last_msgs(sub) or []

    def _digest_envelopes(msgs):
        out = []
        for m in msgs:
            wm = getattr(m, "additional_kwargs", {}).get("ginno_worker_msg") or {}
            if wm.get("kind") == "digest":
                out.append((wm, str(getattr(m, "content", ""))))
        return out

    digests = _digest_envelopes(msgs)
    assert len(digests) >= 2, f"digest 短窗口丢弃：只收到 {len(digests)} 条"
    # 每个 settle 恰好投一条：两轮 → 两条，不吞也不重（订阅方按条折回传卡）
    assert len(digests) == 2, f"digest 条数应为 2，实际 {len(digests)}"
    # 按到达顺序各带本轮内容，且只带本轮内容（第二条不是第一条的重复）
    (w0, c0), (w1, c1) = digests
    assert w0["from"] == tgt and w1["from"] == tgt
    assert 'kind="digest"' in c0 and 'kind="digest"' in c1
    assert "第一轮结论：A" in c0 and "第二轮结论：B" not in c0, c0
    assert "第二轮结论：B" in c1 and "第一轮结论：A" not in c1, c1
    # 订阅登记随投递推进（下轮 settle 据此判断节流/新内容）
    from ginno_runtime.session_meta import _find_meta

    sub_entry = next(
        s for s in _find_meta(tgt)[0]["subscribers"] if s["session_id"] == sub
    )
    assert sub_entry["last_digest"] >= int(_t.time()) - 60, sub_entry


def test_digest_subscriber_receives_the_failed_turn_instead_of_old_progress(client, ws_conv, create_session):
    from ginno_runtime.worker_bus import watch_worker

    old_reply = "Progress from the preceding turn"
    failure = "ValueError: worker provider rejected this turn <fixture>"
    subscriber = create_session([script("Received progress."), script("Received failure.")], title="Subscriber")
    target = create_session([
        script(old_reply), script_raise(ValueError("worker provider rejected this turn <fixture>")),
    ], title="Watched worker")

    with ws_conv(subscriber) as sub, ws_conv(target) as worker:
        assert client.portal.call(watch_worker, subscriber, target, "digest")["watched"]
        sub.recv_until("worker.waiting")
        worker.invoke("Produce a progress update")
        assert worker.recv_until("message.end", "error")[-1]["event"] == "message.end"
        previous = sub.recv_until("message.end", "error")
        assert any(event["event"] == "worker.progress" for event in previous)

        worker.invoke("Fail the next turn")
        error = worker.recv_until("message.end", "error")[-1]
        assert error["event"] == "error" and error["message"] == failure
        received = sub.recv_until("message.end", "error")
        updates = events_of_local(received, "worker.progress")
        update, = updates
        assert update["status"] == "failed"
        assert update["target"] == target and update["error"] == failure

    history = client.get(f"/api/sessions/{subscriber}/history").json()["messages"]
    cards = [b for row in history for b in row["blocks"] if b["kind"] == "worker_result"]
    assert [card["summary"] for card in cards] == [f"[idle] {old_reply}", failure]
    assert cards[-1]["status"] == "failed" and cards[-1]["msgId"] == update["msg_id"]


@pytest.mark.parametrize("batch", [False, True])
def test_exchange_managed_turn(client, create_session, monkeypatch, isolated_home, batch):
    """Only the provider is scripted. Drive the bound file tools through the compiled graph."""
    import re
    from pathlib import Path

    from ginno_runtime import paths
    from ginno_runtime.plans import store, watcher
    from ginno_runtime.testing.fake_model import script_tool_call
    from ginno_runtime.tools.plan_tools import build_plan_tools
    from ginno_runtime.tools.subagent import build_subagent_tools

    class Writer(ScriptedChatModel):
        def _next(self, messages=None):
            text = next((str(m.content) for m in reversed(messages) if m.type == "human"), "")
            match = re.search(r'"output_dir": "([^"]+)"', text)
            if match and "<ginno_subagent_brief>" in text:
                dest = Path(match[1])
                if messages[-1].type == "human":
                    return script(tool_calls=[script_tool_call("read_file", {
                        "path": str(dest.parent / "inputs" / "source"),
                    })])
                if messages[-1].type == "tool" and messages[-1].name == "read_file":
                    return script(tool_calls=[script_tool_call("write_file", {
                        "path": str(dest / "result"), "content": str(messages[-1].content).strip() + " copied",
                    })])
            return script(text="Finished")

    settings = isolated_home / "settings.json"
    settings.write_text(json.dumps({**json.loads(settings.read_text()), "bypass_permissions": True}))
    monkeypatch.setattr(sched, "_SPAWN_LOCK", asyncio.Lock())
    monkeypatch.setattr(watcher, "_TICK_S", 0.05)
    monkeypatch.setattr("ginno_runtime.world_state.plan_confirm_agent_plans", lambda: False)
    parent = create_session(Writer())
    root = paths.session_files_dir("default", parent)
    (root / "source").write_text("hello")
    spec = dict(goal="copy", agent_type="implementer", input_files=["source"], expected_outputs=[{"path": "result"}])
    if batch:
        tool = build_plan_tools(parent, "default")[0]
        result = client.portal.call(tool.ainvoke, {"title": "copy", "items": [spec]})
        assert "[plan created]" in result, result
    else:
        tool = build_subagent_tools(parent, "default")[0]
        result = client.portal.call(tool.ainvoke, spec)
        assert "session_id=" in result, result
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        rows = store.list_plans("default", parent)[0]["items"] if batch else sched.collect_subagent_rows("default", parent)
        if rows and rows[0]["status"] in store.ITEM_TERMINAL:
            break
        time.sleep(0.05)
    assert rows and rows[0]["status"] == "done", rows
    ref = Path(rows[0]["delivery"]["files"][0]["ref"])
    assert ref.is_relative_to(root) and ref.read_text() == "hello copied"
