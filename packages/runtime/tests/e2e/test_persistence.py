"""WebSocket E2E: conversation history persists across a simulated restart.

Sessions survive a runtime restart because the session list lives on disk
(per-slug index) and history is restored by the FileCheckpointer keyed on
thread_id. Clearing server._SESSIONS simulates the process going away.
"""

from __future__ import annotations

import pytest
from conftest import events_of

from ginno_runtime import server
from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.e2e


def _answer_text(events):
    return "".join(e.get("content", "") for e in events_of(events, "token.delta"))


def test_history_persists_across_restart(create_session, ws_conv):
    model = [script(text="first answer"), script(text="second answer")]
    sid = create_session(model, agent_id="dev")

    # turn 1
    with ws_conv(sid) as conv:
        conv.invoke("message one")
        ev1 = conv.recv_until("message.end", "error")
    assert "first answer" in _answer_text(ev1)

    # simulate a process restart: drop in-memory sessions; disk persists
    server._SESSIONS.clear()
    assert sid not in server._SESSIONS

    # turn 2 on the same session id -> graph rebuilt from disk, history restored
    with ws_conv(sid) as conv:
        conv.invoke("message two")
        ev2 = conv.recv_until("message.end", "error")
    assert "second answer" in _answer_text(ev2)

    # the checkpoint now holds both turns: human, ai, human, ai
    tup = FileCheckpointer(project_slug="default").get_tuple({"configurable": {"thread_id": sid}})
    msgs = tup.checkpoint["channel_values"]["messages"]
    assert len(msgs) == 4
    human = [m for m in msgs if getattr(m, "type", None) == "human"]
    assert {m.content for m in human} == {"message one", "message two"}


def test_checkpoint_file_written_per_session(create_session, ws_conv, isolated_home):
    """每个会话各有一份 append-only JSONL 日志（v2 格式；legacy 用 <sid>.json），
    turn 结束后从该文件恢复的 checkpoint 恰好是这一轮的 human+ai 两条消息。"""
    sessions_dir = isolated_home / "projects" / "default" / "sessions"
    sid = create_session([script(text="hi")], agent_id="dev")
    other = create_session([script(text="untouched")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")
    # append-only JSONL log (v2 format; legacy sessions used <sid>.json)
    session_file = sessions_dir / f"{sid}.jsonl"
    assert session_file.is_file()
    assert session_file.read_text().splitlines()[0].startswith('{"op":"header"')

    # 文件内容可被 FileCheckpointer 按 thread_id 还原成这一轮的消息序列
    #（识别「只有 header / 写了别的会话 / AI 回合没落盘」）
    tup = FileCheckpointer(project_slug="default").get_tuple(
        {"configurable": {"thread_id": sid}}
    )
    msgs = tup.checkpoint["channel_values"]["messages"]
    assert [(m.type, m.content) for m in msgs] == [("human", "hello"), ("ai", "hi")]

    # per-session：没跑过 turn 的会话没有日志文件，不会代写进别人的文件
    assert not (sessions_dir / f"{other}.jsonl").exists()
    with ws_conv(other) as conv:
        conv.invoke("isolate me")
        conv.recv_until("message.end", "error")
    other_tup = FileCheckpointer(project_slug="default").get_tuple(
        {"configurable": {"thread_id": other}}
    )
    assert [(m.type, m.content) for m in other_tup.checkpoint["channel_values"]["messages"]] == [
        ("human", "isolate me"), ("ai", "untouched"),
    ]
    # 第二个会话的 turn 没有改动第一个会话的 checkpoint
    msgs_again = FileCheckpointer(project_slug="default").get_tuple(
        {"configurable": {"thread_id": sid}}
    ).checkpoint["channel_values"]["messages"]
    assert [(m.type, m.content) for m in msgs_again] == [("human", "hello"), ("ai", "hi")]
