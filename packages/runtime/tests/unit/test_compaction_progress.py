"""Compaction phases, stop cleanup, and the persisted microcompact marker."""

from __future__ import annotations

import asyncio
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ginno_runtime.compaction import maybe_compact_history
from ginno_runtime.running_work import running_work_report

pytestmark = pytest.mark.unit


def _make_parts(isolated_home, thread: str, threshold: int = 10):
    from ginno_runtime.graph import build_graph
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    settings = {"context": {"compact_threshold_tokens": threshold, "compact_keep_turns": 1}}
    (isolated_home / "settings.json").write_text(json.dumps(settings))
    model = ScriptedChatModel(scripts=[script(text="r0"), script(text="r1"), script(text="s")])
    graph = build_graph(model=model, project_slug="default", workspace="/tmp/ws")
    config = {"configurable": {"thread_id": thread, "project_slug": "default"}}
    session = {"graph": graph, "model": model, "project_slug": "default", "session_id": thread}
    return session, config, model


async def _setup(isolated_home, thread: str, threshold: int = 10):
    session, config, model = _make_parts(isolated_home, thread, threshold)
    for q in ("q1", "q2"):
        await session["graph"].ainvoke(
            {"messages": [HumanMessage(content=q)], "project_slug": "default"},
            config,
        )
    return session, config, model


@pytest.mark.asyncio
async def test_registry_reports_summary_and_write_phases(isolated_home, monkeypatch):
    from ginno_runtime import compaction_stats, server_shared

    session, config, model = await _setup(isolated_home, "comp-phases")
    sid = session["session_id"]
    compaction_stats.record(10, 2)
    compaction_stats.record(14, 2)
    published = []
    snapshots = []
    sent_chars = []
    assert sid not in running_work_report()["compacting"]

    async def push(session_id, event, payload, turn_id):
        assert session_id == sid and event == "context.compacting"
        published.append(payload)
        snapshots.append(running_work_report())

    monkeypatch.setattr(server_shared, "_push_session_event", push)
    generate = model._agenerate
    write = session["graph"].aupdate_state

    async def summary(messages, *args, **kwargs):
        assert server_shared._COMPACTING[sid]["stage"] == "summarizing"
        sent_chars.append(sum(len(message.content) for message in messages))
        return await generate(messages, *args, **kwargs)

    async def update(*args, **kwargs):
        assert server_shared._COMPACTING[sid]["stage"] == "writing"
        return await write(*args, **kwargs)

    monkeypatch.setattr(model, "_agenerate", summary)
    monkeypatch.setattr(session["graph"], "aupdate_state", update)
    assert await maybe_compact_history(session, config) is not None
    assert [frame["stage"] for frame in published] == ["summarizing", "writing", "done"]
    assert len({frame["started_at"] for frame in published}) == 1
    assert published[0]["started_at"] > 0
    assert {frame["estimated_summary_s"] for frame in published} == {12.0}
    assert len({frame["summary_started_at"] for frame in published}) == 1
    sample = json.loads((isolated_home / "compaction_history.jsonl").read_text().splitlines()[-1])
    assert sample["input_chars"] == sent_chars[0]
    assert sample["total_s"] >= sample["d"] > 0
    assert [sid in report["compacting"] for report in snapshots] == [True, True, False]
    for report in snapshots:
        assert all(session["id"] != sid for session in report["sessions"])
        assert report["count"] == len(report["sessions"]) + len(report["tasks"])
    assert sid not in server_shared._COMPACTING


@pytest.mark.asyncio
async def test_compacting_registry_cleared_on_abort(isolated_home, monkeypatch):
    """P5：abort 路径也必须清 _COMPACTING（finally 兜底），不留脏注册。"""
    session, config, model = await _setup(isolated_home, "comp-hb-abort")

    from ginno_runtime.server_shared import _COMPACTING

    summary_started = asyncio.Event()
    stop = asyncio.Event()

    async def hung_agenerate(*args, **kwargs):
        summary_started.set()
        await asyncio.Future()

    monkeypatch.setattr(model, "_agenerate", hung_agenerate)

    task = asyncio.create_task(maybe_compact_history(session, config, abort_event=stop))
    try:
        await asyncio.wait_for(summary_started.wait(), timeout=5)
        assert _COMPACTING[session["session_id"]]["stage"] == "summarizing"
    finally:
        stop.set()
        stats = await asyncio.wait_for(task, timeout=5)

    assert stats is None, "abort must return None (no rewrite)"
    assert session["session_id"] not in _COMPACTING, "registry cleared on abort path"
    assert session["session_id"] not in running_work_report()["compacting"]
    sample = json.loads((isolated_home / "compaction_history.jsonl").read_text())
    assert sample["completed"] is False and sample["total_s"] > 0 and sample["input_chars"] > 0


def test_history_replay_moves_microcompact_marker_out_of_transcript():
    from ginno_runtime import context_activity
    from ginno_runtime.api.messages_ui import _messages_to_ui
    from ginno_runtime.microcompact import CLEARED_TOOL_OUTPUT

    msgs = [
        HumanMessage(content="q1", id="m1"),
        AIMessage(content="", tool_calls=[{"name": "bash", "args": {}, "id": "c1", "type": "tool_call"}], id="m2"),
        ToolMessage(content=CLEARED_TOOL_OUTPUT, tool_call_id="c1", name="bash", id="m3"),
        AIMessage(content="done", id="m4"),
    ]
    assert [row["role"] for row in _messages_to_ui(msgs, "dev")] == ["user", "assistant"]
    first, = context_activity.history("default", "fixture", msgs)
    assert first == {"id": first["id"], "kind": "tool_cleanup", "count": 1, "historical": True}
    rewritten = [*msgs[:2], msgs[2].model_copy(update={"id": "rewritten"}), msgs[3]]
    assert context_activity.history("default", "fixture", rewritten) == [first]
    other_clear = [*msgs[:2], msgs[2].model_copy(update={"tool_call_id": "c2"}), msgs[3]]
    assert context_activity.history("default", "fixture", other_clear)[0]["id"] != first["id"]
    assert context_activity.history("default", "fixture", [msgs[0], msgs[3]]) == []


def test_activity_keeps_legacy_mixed_summary_and_bounds_the_ledger():
    from ginno_runtime import context_activity as activity
    from ginno_runtime.api.messages_ui import _messages_to_ui
    from ginno_runtime.world_state import UPDATE_MSG_PREFIX

    saved = HumanMessage(id="older", content=(f"{UPDATE_MSG_PREFIX}\n- {activity.FOLDER_RULES[1][1]}\n"
        f"- {activity.GLOBAL_MEMORY[0]} Persona memory also changed.\n- Skills updated."))
    rows = _messages_to_ui([saved], "dev")
    assert rows[0]["blocks"] == [{"kind": "context", "text": "- Persona memory also changed.\n- Skills updated."}]
    assert {row["kind"] for row in activity.history("default", "activity-test", [saved])} == {"folder_rules", "memory"}
    batch = [{"id": f"world:{i}:memory", "kind": "memory"} for i in range(54)]
    stamped = activity.record("default", "activity-test", batch)
    assert activity.record("default", "activity-test", batch[-1:]) == stamped[-1:]
    assert activity.history("default", "activity-test", [saved]) == stamped[-50:]
    assert activity.history("default", "other-session", []) == []
    activity.clear("default", "activity-test")
    assert activity.history("default", "activity-test", []) == []
