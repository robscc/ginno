"""WebSocket E2E: ask_user -> interrupt -> user.question -> user_answer -> resume.

The 2026-09-17 incident this closes: "导入 skill" was ambiguous (Ginno's
~/.ginno/skills vs. the repo's .claude/skills), the model had no way to ask,
guessed Ginno, and burned ~80 model calls before the user corrected it in
prose. Here the model parks the turn on an interrupt() and the WS layer
surfaces it as user.question until a user_answer resumes it.

The card is a TRANSCRIPT block (unlike the permission prompt, which is a
client-side ref), so the two properties that matter most are:
* the event carries the tool_call id, which is what lets a reconnect re-emit
  merge into the block the client already rebuilt from history;
* the question survives in history afterwards.
"""

from __future__ import annotations

import pytest
from conftest import event_names, events_of, script, script_tool_call

from ginno_runtime import jsonx as json
from ginno_runtime import server_shared

pytestmark = pytest.mark.e2e


def _ask_call(call_id: str = "call_ask_1") -> dict:
    return script_tool_call(
        "ask_user",
        {
            "question": "「导入 skill」装到哪？",
            "options": ["Ginno 全局", "本仓库 .claude/skills"],
            "header": "选择安装位置",
        },
        call_id,
    )


def _result_of(events: list[dict]) -> dict:
    ends = events_of(events, "tool.end")
    assert ends, "no tool.end for ask_user"
    return json.loads(ends[-1]["content"])


# --------------------------------------------------------------------------- #
# happy path
# --------------------------------------------------------------------------- #
def test_question_parks_then_resumes_with_the_chosen_option(create_session, ws_conv):
    model = [script(tool_calls=[_ask_call()]), script(text="装到仓库的 .claude/skills 了。")]
    sid = create_session(model)

    with ws_conv(sid) as conv:
        conv.invoke("导入 ponytail skill")
        first = conv.recv_until("user.question", "message.end", "error")
        names = event_names(first)
        # the turn parks — no message.end until the user answers
        assert "user.question" in names
        assert "message.end" not in names

        q = events_of(first, "user.question")[0]
        assert q["id"] == "call_ask_1"  # the tool_call id: the client's merge key
        assert q["question"] == "「导入 skill」装到哪？"
        assert q["options"] == ["Ginno 全局", "本仓库 .claude/skills"]
        assert q["header"] == "选择安装位置"
        assert q["allow_free_text"] is True

        conv.respond_answer("本仓库 .claude/skills", option_index=1)
        rest = conv.recv_until("message.end", "error")
        assert not events_of(rest, "error")
        # A history refresh can race the resumed stream. Its assistant row
        # belongs to the original human turn, even across execution IDs.
        assert q["turn_id"] == events_of(first, "turn.start")[0]["turn_id"]
        assert events_of(rest, "message.end")[0]["turn_id"] == q["turn_id"]

    out = _result_of(rest)
    assert out["ok"] is True and out["skipped"] is False
    assert out["source"] == "option" and out["option_index"] == 1
    assert out["answer"] == "本仓库 .claude/skills"




def test_fork_while_model_streams(client, create_session, ws_conv, monkeypatch):
    import asyncio
    import threading

    from ginno_runtime.checkpointer import FileCheckpointer
    from ginno_runtime.testing.fake_model import ScriptedChatModel

    started = threading.Event()
    release = threading.Event()
    stream = ScriptedChatModel._astream

    async def held(self, *args, **kwargs):
        started.set()
        await asyncio.to_thread(release.wait, 15)
        async for chunk in stream(self, *args, **kwargs):
            yield chunk

    monkeypatch.setattr(ScriptedChatModel, "_astream", held)
    sid = create_session([script(text="complete")])
    with ws_conv(sid) as conv:
        conv.invoke("still running")
        try:
            assert started.wait(8)
            assert server_shared.turn_gate_busy(sid)
            result = client.post(f"/api/sessions/{sid}/fork").json()
            assert result["ok"] and result["copied"] == 0, result
            assert server_shared.turn_gate_busy(sid)
        finally:
            release.set()
        assert "message.end" in event_names(conv.recv_until("message.end", "error"))
    assert len(FileCheckpointer("default").fork_messages(result["new_id"])) == 1


@pytest.mark.parametrize("prior", [False, True])
def test_fork_during_question_excludes_unfinished_turn(client, create_session, ws_conv, prior, monkeypatch):
    from ginno_runtime import checkpointer as ck

    monkeypatch.setattr(ck, "_TAIL_WINDOW_MIN_B", 256)
    sid = create_session([script(tool_calls=[_ask_call()]), script(text="original finished")])
    if prior:
        from langchain_core.messages import AIMessage, HumanMessage

        graph = server_shared._SESSIONS[sid]["graph"]
        client.portal.call(graph.aupdate_state, {"configurable": {"thread_id": sid}}, {"messages": [
            HumanMessage(content="old question"), AIMessage(content="old answer"),
        ]}, "agent")
    with ws_conv(sid) as conv:
        conv.invoke("unfinished question")
        assert "user.question" in event_names(conv.recv_until("user.question", "message.end", "error"))
        result = client.post(f"/api/sessions/{sid}/fork").json()
        assert result["ok"], result
        assert result["copied"] == (2 if prior else 0)
        child = result["new_id"]
        assert client.post(f"/api/sessions/{sid}/fork").json()["new_id"] == child
        conv.respond_answer("Ginno 全局", option_index=0)
        assert "message.end" in event_names(conv.recv_until("message.end", "error"))
    copied = ck.FileCheckpointer("default").fork_messages(child)
    assert [m.content for m in copied[1:]] == (["old question", "old answer"] if prior else [])


def test_free_text_answer(create_session, ws_conv):
    model = [script(tool_calls=[_ask_call()]), script(text="ok")]
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        conv.recv_until("user.question")
        conv.respond_answer("/tmp/elsewhere", option_index=None)
        rest = conv.recv_until("message.end", "error")
    out = _result_of(rest)
    assert out["source"] == "free_text" and out["answer"] == "/tmp/elsewhere"


def test_skip_lets_the_model_proceed(create_session, ws_conv):
    model = [script(tool_calls=[_ask_call()]), script(text="好，我按默认装全局，并说明这个假定。")]
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        conv.recv_until("user.question")
        conv.respond_answer(skip=True)
        rest = conv.recv_until("message.end", "error")
    out = _result_of(rest)
    assert out["skipped"] is True and out["source"] == "skipped"


def test_ask_user_bypasses_the_permission_policy(create_session, ws_conv):
    """ask_user carries its OWN interrupt; a policy "ask" ahead of it would
    make the user answer two prompts for one question. The conftest client
    runs with bypass OFF, so a permission.request here would be a regression."""
    model = [script(tool_calls=[_ask_call()]), script(text="ok")]
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        first = conv.recv_until("user.question", "message.end", "error")
        assert "permission.request" not in event_names(first)
        conv.respond_answer(skip=True)
        rest = conv.recv_until("message.end", "error")
    assert "permission.request" not in event_names(rest)


# --------------------------------------------------------------------------- #
# steer 落在 parked 问题上 → 直接当作自由文本答案
# (2026-10-22 卡死修复:旧行为入队等 resume,resume 又只能由回答触发,
#  两边互相等,session 永久卡死)
# --------------------------------------------------------------------------- #
def test_steer_at_a_parked_question_answers_it(create_session, ws_conv):
    """纯文本 steer 命中 parked ask_user:当答案恢复 turn,不入 steer 队列。

    客户端收到 steer.answered(据此收走队列条目,不渲染注入带);模型按
    free_text 来源收到答案,与卡片自由文本回答同一条 ask_user 回执通道。
    """
    model = [script(tool_calls=[_ask_call()]), script(text="明白，按独立 Harness 走。")]
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("讨论 SOP 载体")
        conv.recv_until("user.question", "message.end", "error")

        conv.send({"type": "steer", "steer_id": "m-ans", "message": "独立 Harness"})
        acked = conv.recv_until("steer.answered", "error")
        assert "steer.answered" in event_names(acked), acked
        assert events_of(acked, "steer.answered")[0]["steer_id"] == "m-ans"

        rest = conv.recv_until("message.end", "error")
        assert not events_of(rest, "error"), rest
        # 不入队:全程不允许出现 steer.accepted / steer.absorbed
        assert "steer.accepted" not in event_names(acked) + event_names(rest)
        assert "steer.absorbed" not in event_names(rest)
    out = _result_of(rest)
    assert out["source"] == "free_text" and out["answer"] == "独立 Harness"


def test_requeued_queued_steer_does_not_hijack_parked_answer(
    create_session, ws_conv, monkeypatch
):
    """2026-12-27 实录：排队中的 steer 在回答 parked ask_user 前被客户端
    requeueSteersOnResume 原样重发。旧行为把它当自由文本答案恢复并消费掉
    守卫，真正的 user_answer 随后因 no_pending_resume 被丢弃（排队注入
    顶替了用户答案，且恢复后还被再吸收一次）。

    修复后：已在队条里的 steer 重发只幂等 ack（steer.accepted，不转答案、
    不吞问题），user_answer 正常恢复，排队 steer 仍作为运行中注入被吸收。
    """
    import asyncio
    import threading

    from ginno_runtime.testing.fake_model import ScriptedChatModel

    model = ScriptedChatModel(
        scripts=[script(tool_calls=[_ask_call()]), script(text="收到，按真实答案继续。")]
    )
    started = threading.Event()
    release = threading.Event()
    orig = ScriptedChatModel._astream
    calls = {"n": 0}

    async def held(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            started.set()
            await asyncio.to_thread(release.wait, 15)
        async for chunk in orig(self, *args, **kwargs):
            yield chunk

    monkeypatch.setattr(ScriptedChatModel, "_astream", held)
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        assert started.wait(8)
        # 模型还在流式返回 ask_user 工具调用时，用户先发了一条运行中注入
        conv.send({"type": "steer", "steer_id": "m-q1", "message": "顺带把 README 也更新"})
        queued = conv.recv_until("steer.accepted", "error")
        assert "steer.accepted" in event_names(queued)
        release.set()
        parked = conv.recv_until("user.question", "message.end", "error")
        assert "user.question" in event_names(parked)
        assert "message.end" not in event_names(parked)

        # 回答前客户端重发排队 steer（answerQuestion → requeueSteersOnResume）
        conv.send({"type": "steer", "steer_id": "m-q1", "message": "顺带把 README 也更新"})
        acked = conv.recv_until("steer.accepted", "steer.answered", "error")
        assert "steer.answered" not in event_names(acked), acked
        assert "steer.accepted" in event_names(acked), acked
        # 紧接着发真正的答案
        conv.respond_answer("真正的答案", option_index=None)
        rest = conv.recv_until("message.end", "error")
        assert not events_of(rest, "error"), rest

    out = _result_of(rest)
    assert out["source"] == "free_text" and out["answer"] == "真正的答案"
    # 排队注入没有被吞也没有被丢：恢复后的 turn 仍把它作为 steer 吸收
    assert any(
        e.get("steer_id") == "m-q1" for e in events_of(rest, "steer.absorbed")
    ), rest


def test_steer_as_answer_resend_is_idempotent(create_session, ws_conv):
    """断线重发的同 steer_id 只补发 ack:绝不二次吞答案、不落入 steer 队列。"""
    model = [script(tool_calls=[_ask_call()]), script(text="ok")]
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        conv.recv_until("user.question", "message.end", "error")

        conv.send({"type": "steer", "steer_id": "m-dup", "message": "装到仓库"})
        first = conv.recv_until("steer.answered", "error")
        assert "steer.answered" in event_names(first)

        # 立刻重发(resume 任务此刻多半在跑):必须走去重 ack,而不是
        # steer.accepted 入队,也不是第二次 resume。
        conv.send({"type": "steer", "steer_id": "m-dup", "message": "装到仓库"})
        rest = conv.recv_until("message.end", "error")
        names = event_names(rest)
        assert "steer.accepted" not in names, names
        assert "error" not in names
    # ask_user 只结算一次
    ends = events_of(rest, "tool.end")
    assert len(ends) == 1
    out = json.loads(ends[-1]["content"])
    assert out["source"] == "free_text" and out["answer"] == "装到仓库"


# --------------------------------------------------------------------------- #
# the question survives the client
# --------------------------------------------------------------------------- #
def _question_blocks(client, sid: str) -> list[dict]:
    hist = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    return [
        b
        for m in hist
        for b in (m.get("blocks") or [])
        if isinstance(b, dict) and b.get("kind") == "question"
    ]


def _wait_question_blocks(
    client, sid: str, timeout: float = 10.0, status: str | None = None
) -> list[dict]:
    """history 由 checkpoint 落盘后重建——慢机器（CI 2 核）上查询可能跑在
    checkpoint 落盘之前，轮询到出现（或超时返回空，交给断言给可读信息）。
    status 给定时轮询到出现该状态的 question（answered 落盘同样有竞态）。"""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        blocks = _question_blocks(client, sid)
        if blocks and (status is None or any(b.get("status") == status for b in blocks)):
            return blocks
        time.sleep(0.2)
    return _question_blocks(client, sid)


def test_parked_question_is_already_in_history(client, create_session, ws_conv):
    """THE property that makes the card survive a reload: while the turn is
    parked there is no ToolMessage yet, so replay reconstructs the question
    from the AIMessage's tool_call alone — with no side store. A client that
    reloads fetches history first and sees the card still pending."""
    model = [script(tool_calls=[_ask_call()]), script(text="done")]
    sid = create_session(model)

    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        conv.recv_until("user.question")

        parked = _wait_question_blocks(client, sid, status="pending")
        assert parked, "a parked question must be reconstructible from history"
        assert parked[0]["id"] == "call_ask_1"
        assert parked[0]["status"] == "pending"
        assert parked[0]["options"] == ["Ginno 全局", "本仓库 .claude/skills"]

        conv.respond_answer("Ginno 全局", option_index=0)
        conv.recv_until("message.end", "error")

    done = _wait_question_blocks(client, sid, status="answered")
    assert done[0]["status"] == "answered"
    assert done[0]["answer"] == "Ginno 全局"
    assert done[0]["optionIndex"] == 0


def test_answering_works_from_a_new_socket(client, create_session, ws_conv):
    """A reloaded client answers over a fresh socket. The resume guards are
    in-memory, so they are still armed from the parking turn."""
    model = [script(tool_calls=[_ask_call()]), script(text="done")]
    sid = create_session(model)
    with ws_conv(sid) as conv1:
        conv1.invoke("导入 skill")
        conv1.recv_until("user.question")
        with ws_conv(sid) as conv2:
            conv2.respond_answer("本仓库 .claude/skills", option_index=1)
            rest = conv2.recv_until("message.end", "error")
            assert not events_of(rest, "error")
    out = _result_of(rest)
    assert out["source"] == "option" and out["option_index"] == 1


def test_parked_interrupt_is_readable_from_the_checkpoint(client, create_session, ws_conv):
    """The reconnect re-emit in api/stream.py reads the pending interrupt out of
    the checkpoint (graph.aget_state().tasks[].interrupts). That only works when
    the checkpointer surfaces pending_writes — the `__interrupt__` write IS
    persisted either way, but with the old chat default it was hidden and
    langgraph rebuilt no interrupts, making the re-emit dead code for chat.

    This is the unit-level half of the fix; the WS half is the test below.
    """
    model = [script(tool_calls=[_ask_call()]), script(text="done")]
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        conv.recv_until("user.question")
        # The suspension checkpoint is flushed only when the turn's stream
        # generator finishes draining (see the _turn_lock comment in
        # api/stream.py), and the event above is emitted DURING that drain — so
        # poll rather than sleep a fixed amount.
        assert _await_pending_kinds(sid) == ["user_question"]


def test_reconnect_reemits_the_parked_question(client, create_session, ws_conv):
    """End to end: a client that connects while the turn is parked is told about
    the pending question — that is what re-arms _PENDING_RESUME after a runtime
    restart (the in-memory guard is gone, the checkpoint is not)."""
    model = [script(tool_calls=[_ask_call()]), script(text="done")]
    sid = create_session(model)
    with ws_conv(sid) as conv1:
        conv1.invoke("导入 skill")
        conv1.recv_until("user.question")
        assert _await_pending_kinds(sid) == ["user_question"]

        # A reconnect (or a restarted runtime): the fresh socket's open-handler
        # replays the interrupt from the checkpoint.
        with ws_conv(sid) as conv2:
            again = conv2.recv_until("user.question", "error")
            assert not events_of(again, "error")
            q = events_of(again, "user.question")[0]
            # Same tool_call id → the client merges instead of duplicating.
            assert q["id"] == "call_ask_1"
            assert q["options"] == ["Ginno 全局", "本仓库 .claude/skills"]

            conv2.respond_answer("Ginno 全局", option_index=0)
            rest = conv2.recv_until("message.end", "error")
            assert not events_of(rest, "error")
    assert _result_of(rest)["option_index"] == 0


def _await_pending_kinds(sid: str, timeout: float = 10.0) -> list[str]:
    """Poll the checkpoint for the parked interrupt kinds (bounded)."""
    import time as _t

    deadline = _t.time() + timeout
    kinds: list[str] = []
    while _t.time() < deadline:
        kinds = _pending_interrupt_kinds(sid)
        if kinds:
            return kinds
        _t.sleep(0.1)
    return kinds


def _pending_interrupt_kinds(sid: str) -> list[str]:
    """What the reconnect path finds: the parked interrupt kinds.

    Read through the checkpointer helper the server itself uses. NOT via
    graph.aget_state().tasks[].interrupts — that comes back empty for an
    interrupt raised inside the tools node (see get_pending_interrupt).
    """
    sess = server_shared._SESSIONS[sid]
    cfg = {"configurable": {"thread_id": sid, "project_slug": "default"}}
    pending = sess["graph"].checkpointer.get_pending_interrupt(cfg)
    return [
        (getattr(i, "value", None) or {}).get("kind")
        for i in pending or []
    ]


# --------------------------------------------------------------------------- #
# stale / duplicate answers
# --------------------------------------------------------------------------- #
def test_second_user_answer_is_ignored(client, create_session, ws_conv):
    """Two tabs both see the question; a late second answer must not
    double-resume the graph."""
    model = [script(tool_calls=[_ask_call()]), script(text="done")]
    sid = create_session(model)
    with ws_conv(sid) as conv1, ws_conv(sid) as conv2:
        conv1.invoke("导入 skill")
        conv1.recv_until("user.question")
        conv2.recv_until("user.question")

        conv1.respond_answer("Ginno 全局", option_index=0)
        assert conv1.recv_until("message.end", "error")[-1]["event"] == "message.end"

        conv2.respond_answer("本仓库 .claude/skills", option_index=1)
        conv2.send({"type": "ping"})
        evs = conv2.recv_until("pong", "error")
        assert not events_of(evs, "error")
        assert evs[-1]["event"] == "pong"


def test_permission_response_cannot_resume_a_question(client, create_session, ws_conv):
    """The two interrupts owe DIFFERENT resume payload shapes. A stale
    permission_response while a question is parked must be refused — and must
    leave the question answerable (the guard peeks, it does not pop)."""
    model = [script(tool_calls=[_ask_call()]), script(text="done")]
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        conv.recv_until("user.question")
        conv.respond_permission("allow")
        conv.respond_answer(skip=True)
        rest = conv.recv_until("message.end", "error")
        assert not events_of(rest, "error")
    assert _result_of(rest)["skipped"] is True


def test_stop_while_parked_heals_the_turn(client, create_session, ws_conv):
    model = [script(tool_calls=[_ask_call()]), script(text="unreachable")]
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        conv.recv_until("user.question")
        conv.send({"type": "stop"})
        evs = conv.recv_until("turn.stopped", "error")
        assert "turn.stopped" in event_names(evs)

    # The dangling tool call is healed to "(interrupted)" → the history shows a
    # skipped question rather than one that waits forever.
    parked = _wait_question_blocks(client, sid, status="pending")
    assert parked and parked[0]["status"] == "skipped"


def test_resume_guards_are_armed_and_consumed(create_session, ws_conv):
    """_PENDING_RESUME is armed exactly once per parked turn, and the answer
    consumes it (that is what makes a duplicate from a second tab a no-op)."""
    model = [script(tool_calls=[_ask_call()]), script(text="done")]
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        conv.recv_until("user.question")
        assert sid in server_shared._PENDING_RESUME
        assert server_shared._PENDING_KIND.get(sid) == "user_question"
        conv.respond_answer(skip=True)
        conv.recv_until("message.end", "error")
    assert sid not in server_shared._PENDING_RESUME
    assert sid not in server_shared._PENDING_KIND


def test_interrupt_helper_is_quiet_once_resumed(create_session, ws_conv):
    """Liveness rule: a RESOLVED interrupt must never be replayed. The helper
    walks back to the newest entry with writes — after the resume those are
    ordinary channel writes, so it reports nothing."""
    model = [script(tool_calls=[_ask_call()]), script(text="done")]
    sid = create_session(model)
    with ws_conv(sid) as conv:
        conv.invoke("导入 skill")
        conv.recv_until("user.question")
        assert _await_pending_kinds(sid) == ["user_question"]
        conv.respond_answer(skip=True)
        conv.recv_until("message.end", "error")
    assert _pending_interrupt_kinds(sid) == []
