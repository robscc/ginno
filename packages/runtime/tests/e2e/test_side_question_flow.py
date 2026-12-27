"""E2E: 运行中侧问 over the WebSocket（docs/design/side-question-design.md）。

钉住的契约：

* 侧问从主回合开始时刻的会话快照分叉，只读作答，事件走独立的 ``btw.*``；
* 主回合的事件流 / 模型请求 / history / checkpoint / 工具调用次数与不发起侧问
  时一致（对照跑同一段剧本）；
* 侧问内容不进入任何一次主回合的模型请求（录制模型请求断言）；
* 写类工具在侧问里被直接拒绝（不弹审批），只读工具可用；
* 同会话同时只允许一个侧问；空闲 / 停车时也可侧问（快照取当时已提交历史）；
  取消语义明确；
* 用量 ``source="btw"``、``turn_id=<btw_id>``，不并入主回合。

断言读的是假模型实际收到的请求与落盘产物，而不是某个事件有没有出现。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from conftest import events_of

from ginno_runtime import jsonx as json
from ginno_runtime import server_shared, usage_store
from ginno_runtime.api.stream import side_question
from ginno_runtime.checkpointer import checkpoint_path
from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call, script_when

pytestmark = pytest.mark.e2e

SIDE_MARK = "BTWQ"
SIDE_ANSWER = "SIDE-ANSWER-42"
MAIN_MARK = "MAINJOB"
_NOISE = ("keepalive", "llm.request", "llm.response", "usage", "pong")


class RecordingModel(ScriptedChatModel):
    """Records every prompt it was called with (main turn and side question)."""

    seen: list = []

    def _next(self, messages=None):
        self.seen = [*self.seen, list(messages or [])]
        return super()._next(messages)


class GatedSideModel(RecordingModel):
    """Side-question calls block on ``gate`` so a second frame can arrive
    while the first side question is still in flight."""

    gate: Any = None

    def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        async def _gen():
            text = " ".join(
                str(getattr(m, "content", "")) for m in messages if getattr(m, "type", "") == "human"
            )
            if SIDE_MARK in text:
                await self.gate.wait()
            async for chunk in super(GatedSideModel, self)._astream(messages, stop, run_manager, **kwargs):
                yield chunk

        return _gen()


def _texts(call) -> str:
    return "\n".join(str(getattr(m, "content", "")) for m in call)


def _side_calls(model):
    return [c for c in model.seen if SIDE_MARK in _texts(c)]


def _main_calls(model):
    return [c for c in model.seen if SIDE_MARK not in _texts(c)]


def _btw(conv, text: str, btw_id: str) -> None:
    conv.send({"type": "btw", "btw_id": btw_id, "message": text})


@pytest.fixture
def bypass_on(isolated_home):
    sp = isolated_home / "settings.json"
    s = json.loads(sp.read_text())
    s["bypass_permissions"] = True
    sp.write_text(json.dumps(s))


def _model(side_turns: list, cls=RecordingModel) -> RecordingModel:
    model = cls(
        scripts=[
            script_when(MAIN_MARK, tool_calls=[script_tool_call("bash", {"command": "sleep 0.8; echo MARK"})]),
            *[script_when(SIDE_MARK, **t) for t in side_turns],
            # main: the turn's final answer, then one more for a follow-up turn
            script_when(MAIN_MARK, text="main done", usage={"input_tokens": 500, "output_tokens": 50, "total_tokens": 550}),
            script_when(MAIN_MARK, text="main done again"),
        ]
    )
    if isinstance(model, GatedSideModel):
        model.gate = asyncio.Event()
    return model


# --------------------------------------------------------------------------- #
# 1+2: the main turn is untouched and never sees the side question
# --------------------------------------------------------------------------- #
def _main_trace(client, create_session, ws_conv, bypass_on, *, with_btw: bool):
    """Run the same scripted main turn, with or without a side question, and
    return (main event names, model, history, bash tool.start count)."""
    model = _model([{"text": SIDE_ANSWER}])
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} please work")
        rest = conv.recv_until("tool.start", "error")
        if with_btw:
            _btw(conv, f"{SIDE_MARK} what is 6x7?", "btw-1")
        rest += conv.recv_until("message.end", "error")
    main_events = [e for e in rest if not e["event"].startswith("btw") and e["event"] not in _NOISE]
    history = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    bash_calls = sum(
        1 for e in rest if e["event"] == "tool.start" and e.get("name") == "bash"
    )
    return main_events, model, history, bash_calls, sid


def test_side_question_leaves_the_main_turn_identical(client, create_session, ws_conv, bypass_on):
    base = _main_trace(client, create_session, ws_conv, bypass_on, with_btw=False)
    with_btw = _main_trace(client, create_session, ws_conv, bypass_on, with_btw=True)
    # ids / timestamps / message ids differ per run: compare event ORDER plus
    # the tool identity (name + args) of every tool call frame.
    def _shape(e):
        if e["event"] == "tool.start":
            return (e["event"], e.get("name"), json.dumps(e.get("args"), sort_keys=True, default=str))
        return (e["event"],)

    strip = lambda evs: [_shape(e) for e in evs]  # noqa: E731
    assert not events_of(with_btw[0], "error"), with_btw[0]
    # (1) event order + per-event shape of the main turn: identical with and without a side question
    assert strip(with_btw[0]) == strip(base[0])
    # (1) main tool call count unchanged
    assert with_btw[3] == base[3] == 1
    # (1) main model request count unchanged
    assert len(_main_calls(with_btw[1])) == len(_main_calls(base[1])) == 2

    model = with_btw[1]
    # the side question did reach a model request, exactly once
    assert len(_side_calls(model)) == 1
    side_call = _side_calls(model)[0]
    # (2) fork point: the side request saw the committed history BEFORE the main
    # turn — not the main turn's request, not its tool output.
    assert SIDE_MARK in _texts(side_call)
    assert MAIN_MARK not in _texts(side_call) and "MARK\n" not in _texts(side_call)
    assert all(m.type != "system" or SIDE_MARK not in str(m.content) for m in side_call)


def test_side_question_never_enters_main_requests_history_or_checkpoint(
    client, create_session, ws_conv, bypass_on
):
    model = _model([{"text": SIDE_ANSWER}])
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} please work")
        conv.recv_until("tool.start", "error")
        _btw(conv, f"{SIDE_MARK} what is 6x7?", "btw-1")
        rest = conv.recv_until("message.end", "error")
        assert not events_of(rest, "error"), rest
        # (2) a LATER main turn must not see the side question either
        before = len(model.seen)
        conv.invoke(f"{MAIN_MARK} and now continue")
        rest2 = conv.recv_until("message.end", "error")
        assert not events_of(rest2, "error"), rest2

    main_calls = _main_calls(model)
    assert len(model.seen) > before, "the follow-up turn must have reached the model"
    # every main-turn request of the whole session: no side question, no side answer
    for call in main_calls:
        assert SIDE_MARK not in _texts(call)
        assert SIDE_ANSWER not in _texts(call)

    msgs = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    assert [m for m in msgs if m["role"] == "user" and SIDE_MARK in json.dumps(m)] == []
    assert SIDE_ANSWER not in json.dumps(msgs, ensure_ascii=False)
    assert sum(1 for m in msgs if m["role"] == "user") == 2

    raw = checkpoint_path("default", sid)
    assert raw.exists()
    persisted = "".join(p.read_text("utf-8") for p in raw.parent.glob(f"{sid}*") if p.is_file())
    assert SIDE_MARK not in persisted
    assert SIDE_ANSWER not in persisted
    # nothing left registered: the side question is not a turn
    assert side_question.active_btw(sid) is None
    assert sid not in server_shared._RUNNING_TURNS


# --------------------------------------------------------------------------- #
# 3: read-only
# --------------------------------------------------------------------------- #
def test_side_question_runs_read_tools_and_blocks_write_tools(
    client, create_session, ws_conv, bypass_on, isolated_home
):
    workspace = isolated_home / "ws"
    workspace.mkdir(exist_ok=True)
    model = _model([
        {"tool_calls": [script_tool_call("write_file", {"path": str(workspace / "x.txt"), "content": "nope"}, "c-write"),
                        script_tool_call("bash", {"command": "echo nope"}, "c-bash"),
                        script_tool_call("read_file", {"path": "haystack.txt"}, "c-read")]},
        {"text": "found the needle"},
    ])
    sid = create_session(model, agent_id="dev", workspace=str(workspace))
    # The session's own working directory (where relative tool paths resolve).
    session_dir = Path(server_shared._SESSIONS[sid]["workspace"])
    (session_dir / "haystack.txt").write_text("nothing here\nhas NEEDLE inside\n")
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} please work")
        conv.recv_until("tool.start", "error")
        _btw(conv, f"{SIDE_MARK} find the needle and write x.txt", "btw-ro")
        rest = conv.recv_until("message.end", "error")
        assert not events_of(rest, "error"), rest
    tools = {e["name"]: e["status"] for e in events_of(rest, "btw.tool")}
    assert tools == {"write_file": "blocked", "bash": "blocked", "read_file": "done"}, tools
    # no approval prompt was ever raised for the side question
    assert not [e for e in rest if e["event"] == "permission.request"], rest
    assert not (session_dir / "x.txt").exists() and not (workspace / "x.txt").exists()
    # the model's follow-up request saw the refusals AND the read result
    side = _side_calls(model)
    assert len(side) == 2
    assert "[blocked:write_file]" in _texts(side[1]) and "[blocked:bash]" in _texts(side[1])
    assert "has NEEDLE inside" in _texts(side[1])
    assert "found the needle" in json.dumps(events_of(rest, "btw.delta"), ensure_ascii=False)
    # the read tool never leaked into the main turn's transcript
    hist = json.dumps(client.get(f"/api/sessions/{sid}/history").json()["messages"], ensure_ascii=False)
    assert "has NEEDLE inside" not in hist


# --------------------------------------------------------------------------- #
# 4+5+6: concurrency, idle, cancel
# --------------------------------------------------------------------------- #
def test_side_question_setup_failure_releases_badge_and_reports_error(
    client, create_session, ws_conv, bypass_on, monkeypatch,
):
    def fail_setup(session):
        raise RuntimeError("read tools unavailable")

    monkeypatch.setattr(side_question, "build_read_tools", fail_setup)
    sid = create_session(_model([{"text": SIDE_ANSWER}]), agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} please work")
        conv.recv_until("tool.start", "error")
        _btw(conv, SIDE_MARK, "btw-setup")
        end = conv.recv_until("btw.end")[-1]
        assert end["status"] == "error" and end["i18n_key"] == "stream.btw_failed"
        assert side_question.active_btw(sid) is None
        assert client.get("/api/badge").json()["running"] == 1
        assert conv.recv_until("message.end", "error")[-1]["event"] == "message.end"


def test_second_side_question_is_rejected_while_one_is_running(
    client, create_session, ws_conv, bypass_on
):
    model = _model([{"text": "slow"}], cls=GatedSideModel)
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} please work")
        conv.recv_until("tool.start", "error")
        _btw(conv, f"{SIDE_MARK} first", "btw-a")
        assert [e["btw_id"] for e in events_of(conv.recv_until("btw.start"), "btw.start")] == ["btw-a"]
        _btw(conv, f"{SIDE_MARK} second", "btw-b")
        rej = conv.recv_until("btw.end")
        assert rej[-1]["btw_id"] == "btw-b" and rej[-1]["status"] == "rejected"
        assert rej[-1]["i18n_key"] == "stream.btw_busy"
        model.gate.set()
        rest = conv.recv_until("message.end", "error")
    ends = [(e["btw_id"], e["status"]) for e in events_of(rest, "btw.end")]
    assert ("btw-a", "completed") in ends and ("btw-b", "completed") not in ends
    assert len(_side_calls(model)) == 1, "the rejected side question never reached the model"


def test_side_question_is_available_while_idle(client, create_session, ws_conv):
    """入口常驻：主回合空闲时也能侧问，答案不写回主会话。"""
    model = _model([{"text": SIDE_ANSWER}])
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        _btw(conv, f"{SIDE_MARK} anyone?", "btw-idle")
        ev = conv.recv_until("btw.end")[-1]
    assert ev["status"] == "completed", ev
    assert len(_side_calls(model)) == 1
    history = client.get(f"/api/sessions/{sid}/history").json()
    blob = json.dumps(history, ensure_ascii=False)
    assert SIDE_ANSWER not in blob and SIDE_MARK not in blob
    with ws_conv(sid) as conv:
        _btw(conv, "   ", "btw-empty")
        assert conv.recv_until("btw.end")[-1]["i18n_key"] == "stream.btw_empty"


def test_cancelling_a_side_question_stops_only_the_side_question(
    client, create_session, ws_conv, bypass_on
):
    model = _model([{"text": "never"}, {"text": "never"}], cls=GatedSideModel)
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} please work")
        conv.recv_until("tool.start", "error")
        _btw(conv, f"{SIDE_MARK} first", "btw-cancel")
        conv.recv_until("btw.start")
        assert client.get("/api/badge").json()["running"] == 2
        conv.send({"type": "btw.cancel", "btw_id": "btw-cancel"})
        end = conv.recv_until("btw.end")[-1]
        assert (end["btw_id"], end["status"], end["i18n_key"]) == (
            "btw-cancel", "stopped", "stream.btw_stopped"), end
        assert side_question.active_btw(sid) is None
        assert client.get("/api/badge").json()["running"] == 1
        # the main turn runs to completion, untouched
        rest = conv.recv_until("message.end", "error")
    assert not events_of(rest, "error"), rest
    assert any(e["event"] == "message.end" for e in rest)
    assert "main done" in json.dumps(events_of(rest, "token.delta"), ensure_ascii=False)
    assert [e["btw_id"] for e in events_of(rest, "btw.end")] == []
    # 主回合已结束（空闲）→ 入口常驻：新侧问照常受理
    with ws_conv(sid) as conv:
        _btw(conv, f"{SIDE_MARK} again", "btw-after")
        assert conv.recv_until("btw.start")[-1]["btw_id"] == "btw-after"
        conv.send({"type": "btw.cancel", "btw_id": "btw-after"})
        assert conv.recv_until("btw.end")[-1]["status"] == "stopped"


def test_stopping_the_main_turn_cancels_the_side_question(
    client, create_session, ws_conv, bypass_on
):
    model = _model([{"text": "never"}, {"text": "never"}], cls=GatedSideModel)
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} please work")
        conv.recv_until("tool.start", "error")
        _btw(conv, f"{SIDE_MARK} first", "btw-ms")
        conv.recv_until("btw.start")
        conv.send({"type": "stop"})
        evs = conv.recv_until("turn.stopped", "message.end", "error")
        # btw.end and the main turn's terminal frames are independent tasks:
        # either order is valid, so wait for whichever is still missing.
        for _ in range(20):
            if events_of(evs, "btw.end"):
                break
            evs.append(conv.recv())
    ends = [(e["btw_id"], e["status"], e.get("i18n_key")) for e in events_of(evs, "btw.end")]
    assert ("btw-ms", "stopped", "stream.btw_main_stopped") in ends, evs
    assert not events_of(evs, "error"), evs
    assert side_question.active_btw(sid) is None


# --------------------------------------------------------------------------- #
# 7: usage attribution
# --------------------------------------------------------------------------- #
def test_side_question_usage_is_tagged_btw_not_the_main_turn(
    client, create_session, ws_conv, bypass_on
):
    model = _model([{"text": SIDE_ANSWER, "usage": {"input_tokens": 111, "output_tokens": 22,
                                                    "total_tokens": 133}}])
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} please work")
        first = conv.recv_until("tool.start", "error")
        main_turn = next(e["turn_id"] for e in first if e["event"] == "turn.start")
        _btw(conv, f"{SIDE_MARK} q", "btw-usage")
        rest = conv.recv_until("message.end", "error")
    end = events_of(rest, "btw.end")[-1]
    assert end["usage"]["input_tokens"] == 111
    rows = usage_store.query_requests(session_id=sid, page=1, page_size=50)["rows"]
    btw_rows = [r for r in rows if r.get("source") == "btw"]
    assert [r["turn_id"] for r in btw_rows] == ["btw-usage"]
    assert btw_rows[0]["input_tokens"] == 111
    # the main turn's own group carries no side-question row
    main_group = [r for r in rows if r.get("turn_id") == main_turn]
    assert main_group and all(r["source"] != "btw" for r in main_group)
    assert usage_store.session_totals(sid) is not None


# --------------------------------------------------------------------------- #
# 8: out-of-scope session kinds + gate unit checks
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "session",
    [
        {"type": "channel", "channel": "wecom"},
        {"type": "subagent"},
        {"type": "delegation"},
        {"remote_peer": "node-b"},
    ],
)
def test_gate_rejects_out_of_scope_sessions(session):
    assert side_question.gate(session, "s1") == "stream.btw_unavailable"


def test_gate_availability(isolated_home, monkeypatch):
    """入口常驻：空闲 / 等待确认都可侧问；压缩中、并发侧问才拒绝。"""
    sid = "s-gate"
    try:
        assert side_question.gate({}, sid) is None  # 空闲
        server_shared._RUNNING_TURNS[sid] = "t1"
        assert side_question.gate({}, sid) is None  # 运行中
        server_shared._PENDING_RESUME.add(sid)
        assert side_question.gate({}, sid) is None  # 续跑中
        server_shared._PENDING_RESUME.discard(sid)
        run = side_question.BtwRun("b", sid, "q", "t1")
        side_question._ACTIVE[sid] = run
        assert side_question.gate({}, sid) == "stream.btw_busy"
        side_question._ACTIVE.pop(sid)
        server_shared._COMPACTING[sid] = {"stage": "summarizing"}
        assert side_question.gate({}, sid) == "stream.busy_compacting"
        server_shared._COMPACTING.pop(sid, None)
        assert side_question.gate({"agent_readonly": "archived"}, sid) == "stream.btw_unavailable"
    finally:
        server_shared._RUNNING_TURNS.pop(sid, None)
        server_shared._PENDING_RESUME.discard(sid)
        server_shared._COMPACTING.pop(sid, None)
        side_question._ACTIVE.pop(sid, None)


def test_fake_model_routed_entries_are_order_independent(isolated_home):
    """Test-infra seam these tests rely on: routed script entries are consumed
    by the side whose request carries the needle, not by call order."""
    m = RecordingModel(scripts=[
        script_when("A", text="ans-a"),
        script_when("B", text="ans-b"),
        script_when("A", text="ans-a2"),
    ])
    from langchain_core.messages import HumanMessage

    first = m.invoke([HumanMessage(content="B only")])
    assert first.content == "ans-b"
    assert m.invoke([HumanMessage(content="A here")]).content == "ans-a"
    assert m.invoke([HumanMessage(content="A again")]).content == "ans-a2"
    assert m.invoke([HumanMessage(content="A third")]).content == ""


def test_btw_completes_when_routed_script_is_missing(create_session, ws_conv, bypass_on):
    """Sanity for the routed seam over the real WS: a side question whose
    script is absent still terminates (never hangs the card)."""
    model = RecordingModel(scripts=[
        script_when(MAIN_MARK, tool_calls=[script_tool_call("bash", {"command": "sleep 0.8"})]),
        script_when(MAIN_MARK, text="done"),
    ])
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} go")
        conv.recv_until("tool.start", "error")
        _btw(conv, f"{SIDE_MARK} q", "btw-x")
        rest = conv.recv_until("message.end", "error")
    assert [(e["btw_id"], e["status"]) for e in events_of(rest, "btw.end")] == [("btw-x", "completed")]


# --------------------------------------------------------------------------- #
# 9: coexistence with steering
# --------------------------------------------------------------------------- #
def test_side_question_and_steering_do_not_interfere(
    client, create_session, ws_conv, bypass_on
):
    """Running-turn input has two channels and they must stay disjoint.

    A normal message typed while the turn runs is a STEER: it is injected into
    the main turn's context. A side question is the opposite: answered on a
    fork, never injected. While a side question is in flight a steer must still
    be accepted and absorbed by the main turn, and neither side's text may leak
    into the other's model requests or into the other's queue.
    """
    model = _model([{"text": SIDE_ANSWER}], cls=GatedSideModel)
    sid = create_session(model, agent_id="dev")
    steer_text = "STEERTEXT please also run lint"
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} please work")
        first = conv.recv_until("tool.start", "error")
        assert not events_of(first, "error"), first
        _btw(conv, f"{SIDE_MARK} quick one", "btw-s")
        assert events_of(conv.recv_until("btw.start"), "btw.start")
        conv.send({"type": "steer", "steer_id": "s-1", "message": steer_text})
        assert [e["steer_id"] for e in events_of(conv.recv_until("steer.accepted", "error"), "steer.accepted")] == ["s-1"]
        model.gate.set()
        rest = conv.recv_until("message.end", "error")
    assert not events_of(rest, "error"), rest
    assert [e["steer_id"] for e in events_of(rest, "steer.absorbed")] == ["s-1"]
    # the steer reached the MAIN turn's next model request, not the side question
    assert any(steer_text in _texts(c) for c in _main_calls(model))
    assert all(steer_text not in _texts(c) and "<ginno_steer>" not in _texts(c) for c in _side_calls(model))
    # the side question never entered the steer stash / the main turn's requests
    assert server_shared.steer_drain(sid) == []
    assert all(SIDE_MARK not in _texts(c) for c in _main_calls(model))
    # ...and it did not become a queued next turn: nothing ran after message.end
    assert len(_side_calls(model)) == 1
    msgs = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    assert SIDE_MARK not in json.dumps(msgs, ensure_ascii=False)
    assert steer_text in json.dumps(msgs, ensure_ascii=False)


def test_side_question_frame_is_never_parked_for_a_later_turn(create_session, ws_conv, bypass_on):
    """Unlike a steer (which may be parked for the next turn), a side question
    asked while idle answers on its own and leaves nothing for the next turn."""
    model = _model([{"text": SIDE_ANSWER}])
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        _btw(conv, f"{SIDE_MARK} while idle", "btw-p")
        assert conv.recv_until("btw.end")[-1]["status"] == "completed"
        conv.invoke(f"{MAIN_MARK} start now")
        rest = conv.recv_until("message.end", "error")
    assert not events_of(rest, "error"), rest
    assert not events_of(rest, "btw.start"), rest
    # 侧问独立完成：主回合的模型请求里没有侧问内容，steer 队列也没被塞东西。
    assert _main_calls(model)
    assert all(SIDE_MARK not in _texts(c) and SIDE_ANSWER not in _texts(c) for c in _main_calls(model))
    assert server_shared.steer_drain(sid) == []


def test_side_question_answers_after_every_tool_call_is_blocked(client, create_session, ws_conv, bypass_on):
    """All calls refused (nothing allowed left): the refusals go back to the
    model, which then answers in plain text — the card must not end empty."""
    model = _model([
        {"tool_calls": [script_tool_call("write_file", {"path": "x.txt", "content": "nope"}, "c-w"),
                        script_tool_call("bash", {"command": "echo nope"}, "c-b")]},
        {"text": "I can't modify files from a side question."},
    ])
    sid = create_session(model, agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke(f"{MAIN_MARK} please work")
        conv.recv_until("tool.start", "error")
        _btw(conv, f"{SIDE_MARK} write x.txt for me", "btw-allblocked")
        rest = conv.recv_until("message.end", "error")
    end = events_of(rest, "btw.end")[-1]
    assert (end["btw_id"], end["status"]) == ("btw-allblocked", "completed"), rest
    assert "can't modify files" in json.dumps(events_of(rest, "btw.delta"), ensure_ascii=False)
    assert len(_side_calls(model)) == 2
    assert "[blocked:write_file]" in _texts(_side_calls(model)[1])
