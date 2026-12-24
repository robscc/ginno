"""E2E: context governance over the real WS flow — history compaction
(E3/E4) and tool-output truncation (E2)."""

from __future__ import annotations

import pytest
from conftest import events_of, script, script_tool_call

from ginno_runtime import jsonx as json
from ginno_runtime import paths
from ginno_runtime.truncation import TRUNCATION_MARKER_EN
from ginno_runtime.world_state import REINJECT_MSG_PREFIX, SUMMARY_MSG_PREFIX

pytestmark = pytest.mark.e2e


def _settings_context(home, **overrides):
    sp = home / "settings.json"
    s = json.loads(sp.read_text()) if sp.exists() else {}
    s.setdefault("context", {}).update(overrides)
    sp.write_text(json.dumps(s))


def _all_history(client, sid):
    return client.get(f"/api/sessions/{sid}/history").json().get("messages", [])


# --------------------------------------------------------------------------- #
# E3/E4 — compaction
# --------------------------------------------------------------------------- #
def test_compaction_fires_and_history_stays_usable(create_session, ws_conv, client, isolated_home):
    _settings_context(
        isolated_home,
        compaction_enabled=True,
        compact_threshold_tokens=30,  # tiny → fires on the 3rd turn
        compact_keep_turns=1,
    )
    sid = create_session(
        [
            script(text="第一轮回答。" * 5),
            script(text="第二轮回答。" * 5),
            script(text="这是对话摘要：用户问了两轮。"),  # summarizer call
            script(text="第三轮回答。"),
        ],
        agent_id="dev",
    )

    with ws_conv(sid) as conv:
        conv.invoke("第一个问题")
        conv.recv_until("message.end", "error")
        conv.invoke("第二个问题")
        conv.recv_until("message.end", "error")
        conv.invoke("第三个问题")
        events = conv.recv_until("message.end", "error")

    compacted = events_of(events, "context.compacted")
    assert len(compacted) == 1, "compaction should announce itself on turn 3"
    assert compacted[0]["compacted_messages"] >= 2
    activity, = compacted[0]["activity"]
    assert activity["id"] == f"compaction:{compacted[0]['turn_id']}"
    assert activity["kind"] == "compaction" and activity["count"] == compacted[0]["compacted_messages"]
    assert activity["at"] > 0
    for params in ({}, {"turns": 10}):
        assert activity in client.get(f"/api/sessions/{sid}/history", params=params).json()["context_activity"]

    entries = _all_history(client, sid)
    texts = json.dumps(entries, ensure_ascii=False)
    # summary + world re-injection are system context rows in the transcript
    assert "Earlier conversation compacted into a summary" in texts
    assert "Current world state re-injected" in texts
    assert "这是对话摘要" in texts
    # the summarized-away first question is gone; the kept tail remains
    assert "第一个问题" not in texts
    assert "第三个问题" in texts
    # E4: re-injection still carries the world facts — the raw checkpoint keeps
    # the full body; the history endpoint collapses it to a one-line UI row.
    from ginno_runtime.checkpointer import FileCheckpointer
    tup = FileCheckpointer(project_slug="default").get_tuple(
        {"configurable": {"thread_id": sid}}
    )
    raw_texts = json.dumps(
        (tup.checkpoint["channel_values"]["messages"]), ensure_ascii=False, default=str
    )
    assert REINJECT_MSG_PREFIX in raw_texts
    assert "<environment>" in raw_texts


def test_compaction_disabled_does_nothing(create_session, ws_conv, client, isolated_home):
    _settings_context(isolated_home, compaction_enabled=False, compact_threshold_tokens=1)
    sid = create_session(
        [script(text="a1"), script(text="a2")], agent_id="dev"
    )
    with ws_conv(sid) as conv:
        conv.invoke("q1")
        conv.recv_until("message.end", "error")
        conv.invoke("q2")
        events = conv.recv_until("message.end", "error")
    assert events_of(events, "context.compacted") == []
    assert SUMMARY_MSG_PREFIX not in json.dumps(_all_history(client, sid), ensure_ascii=False)


def test_mid_turn_summary_stays_out_of_the_live_reply(create_session, ws_conv, client, isolated_home):
    _settings_context(
        isolated_home, compaction_enabled=False, compact_threshold_tokens=10, world_state=False,
    )
    sid = create_session([
        *(script(text=f"Prior reply {i}.") for i in range(7)),
        script(tool_calls=[script_tool_call("read_file", {"path": "note.txt"})]),
        script(text="INTERNAL-SUMMARY-SENTINEL"),
        script(text="Final answer after compression."),
    ])
    (paths.session_files_dir("default", sid) / "note.txt").write_text("Example file", encoding="utf-8")
    with ws_conv(sid) as conv:
        for index in range(7):
            conv.invoke(f"Prior question {index}")
            conv.recv_until("message.end", "error")
        conv.invoke("Read the note")
        events = conv.recv_until("message.end", "error")

    assert not events_of(events, "error")
    assert [frame["stage"] for frame in events_of(events, "context.compacting")] == ["summarizing", "done"]
    assert "".join(ev["content"] for ev in events_of(events, "token.delta")) == "Final answer after compression."
    assert "INTERNAL-SUMMARY-SENTINEL" not in json.dumps(_all_history(client, sid))


def test_mid_turn_compaction_drops_context_ring_in_same_turn(
    create_session, ws_conv, client, isolated_home
):
    """turn 中压缩后，同 turn 的 usage 帧必须立即报压缩后的新水位。

    回归（2026-12-23，会话 7978b…）：``ctx._turn_ctx_tokens`` 用
    ``max(旧, 新)`` 做 turn 级平滑，压缩后上下文从 425k 掉到 26k 仍沿用
    压缩前的 425k 锁存（圆环卡 71% 直到 turn 结束）。修复：compact_check
    节点写出压缩更新时清掉锁存，下一条 usage 帧取压后真值。
    """
    _settings_context(
        isolated_home,
        compaction_enabled=False,
        compact_threshold_tokens=10_000,
        compact_mid_headroom_tokens=0,
        compact_mid_trigger_margin_tokens=0,
        compact_mid_tail_messages=4,
        world_state=False,
    )
    high = {"input_tokens": 40_000, "output_tokens": 10, "total_tokens": 40_010}
    low = {"input_tokens": 2_000, "output_tokens": 20, "total_tokens": 2_020}
    sid = create_session(
        [
            *(script(text=f"Prior reply {i}.") for i in range(6)),
            script(tool_calls=[script_tool_call("read_file", {"path": "note.txt"})], usage=high),
            script(text="INTERNAL-SUMMARY-SENTINEL"),
            script(text="Final answer after compression.", usage=low),
        ],
        agent_id="dev",
    )
    (paths.session_files_dir("default", sid) / "note.txt").write_text("Example file", encoding="utf-8")
    with ws_conv(sid) as conv:
        for index in range(6):
            conv.invoke(f"Prior question {index}")
            conv.recv_until("message.end", "error")
        conv.invoke("Read the note")
        events = conv.recv_until("message.end", "error")

    assert [frame["stage"] for frame in events_of(events, "context.compacting")] == ["summarizing", "done"]
    contexts = [e["context"]["tokens"] for e in events_of(events, "usage") if e.get("context")]
    assert contexts == [40_000, 2_000], contexts
    # done 帧之后 baseline 已落盘：GET /usage 读到压后水位，而非压缩前 40k
    assert client.get(f"/api/sessions/{sid}/usage").json()["context"]["tokens"] < 40_000


# --------------------------------------------------------------------------- #
# E2 — tool output truncation in history
# --------------------------------------------------------------------------- #
def test_big_tool_output_truncated_in_history(create_session, ws_conv, client, isolated_home):
    _settings_context(isolated_home, tool_output_max_chars=2000)
    sid = create_session(
        [
            script(
                tool_calls=[
                    # F1: file tools resolve relative paths against the per-session
                    # files dir (the bound workspace); no absolute/workspace arg.
                    script_tool_call("read_file", {"path": "big.txt"}),
                ]
            ),
            script(text="读完了。"),
        ],
        agent_id="dev",
    )
    # Seed the file in the session's files dir AFTER create (sid known) but
    # BEFORE the turn runs; the home-dir path guard only permits this dir.
    (paths.session_files_dir("default", sid) / "big.txt").write_text(
        "HEAD-MARK\n" + "x" * 8000 + "\nTAIL-MARK\n", encoding="utf-8"
    )
    with ws_conv(sid) as conv:
        conv.invoke("读一下这个文件")
        events = conv.recv_until("message.end", "error")
    assert events_of(events, "message.end")

    texts = json.dumps(_all_history(client, sid), ensure_ascii=False)
    assert TRUNCATION_MARKER_EN in texts
    assert "HEAD-MARK" in texts  # head kept
    assert "TAIL-MARK" in texts  # tail kept
    assert "x" * 4000 not in texts  # middle dropped


def test_small_tool_output_untouched(create_session, ws_conv, client, isolated_home):
    sid = create_session(
        [
            script(tool_calls=[script_tool_call("read_file", {"path": "small.txt"})]),
            script(text="ok"),
        ],
        agent_id="dev",
    )
    (paths.session_files_dir("default", sid) / "small.txt").write_text(
        "just a line", encoding="utf-8"
    )
    with ws_conv(sid) as conv:
        conv.invoke("read it")
        conv.recv_until("message.end", "error")
    texts = json.dumps(_all_history(client, sid), ensure_ascii=False)
    assert "just a line" in texts
    assert TRUNCATION_MARKER_EN not in texts


# --------------------------------------------------------------------------- #
# tool.args — "see WHAT a tool is doing": the tool bubble surfaces the call's
# args (e.g. the bash command) while it runs, and history replay carries it.
# --------------------------------------------------------------------------- #
def test_tool_args_event_surfaces_command(create_session, ws_conv, client, isolated_home):
    sid = create_session(
        [
            script(tool_calls=[script_tool_call("read_file", {"path": "hello.txt"})]),
            script(text="ok"),
        ],
        agent_id="dev",
    )
    (paths.session_files_dir("default", sid) / "hello.txt").write_text("hi", encoding="utf-8")
    with ws_conv(sid) as conv:
        conv.invoke("read it")
        events = conv.recv_until("message.end", "error")

    args_events = events_of(events, "tool.args")
    assert len(args_events) == 1
    assert args_events[0]["preview"] == "hello.txt"

    # history replay carries the preview on the tool block too
    tools = [
        b
        for m in _all_history(client, sid)
        for b in m.get("blocks", [])
        if b.get("kind") == "tool"
    ]
    assert tools and tools[0].get("argsPreview") == "hello.txt"
