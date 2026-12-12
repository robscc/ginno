"""Remote continue (session sync), holder side and the event list it returns.

The two-device conversation itself is in tests/e2e/test_session_sync.py; here
the pieces are driven in one process so the edge cases are reachable."""

from __future__ import annotations

import asyncio
import json

import pytest

from ginno_runtime.session_sync import authority, remote, service
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.unit


def _mark(slug, sid, *, writable, epoch=1, lineage=None, synced=2):
    authority.set_authority(slug, sid, lineage=lineage or f"holder/{sid}", writable=writable, epoch=epoch,
                            holder_id="" if writable else "other", synced=synced)


def _run(state, **body):
    return asyncio.run(remote.run_turn_for_peer(state, body))


def test_holder_runs_turn_and_returns_events(client, create_session, ws_conv, patch_build_model, capsys):
    from conftest import as_fake_model

    # The graph keeps the model it was built with, so script every later
    # answer up front (auxiliary calls such as title generation consume some).
    sid = create_session([script(text="第一句")] + [script(text="在持有方执行的回答")] * 12)
    with ws_conv(sid) as conv:
        conv.invoke("先说一句")
        conv.recv_until("message.end", "error")
    capsys.readouterr()
    _mark("default", sid, writable=True)

    before = asyncio.run(remote.run_turn_for_peer(service.State(), {
        "lineage": f"holder/{sid}", "prompt": "从对面发来的话", "turn_id": "tid-1"}))
    assert before["ok"] is True and before["outcome"] == "completed"
    assert before["session_id"] == sid and before["turn_id"] == "tid-1" and before["interrupted"] == []
    names = [e["event"] for e in before["events"]]
    assert names[0] == "turn.start" and names[-1] in ("message.end", "done", "turn.end")
    assert "message.end" in names and "turn.stopped" not in names
    assert all(e["frame_session"] == sid for e in before["events"])  # the holder's own id, as its page saw it
    assert "在持有方执行的回答" in before["text"]

    # The turn really landed in the holder's history, once.
    from ginno_runtime.checkpointer import FileCheckpointer

    async def texts():
        tup = await FileCheckpointer("default").aget_tuple({"configurable": {"thread_id": sid}})
        return [str(m.content) for m in (tup.checkpoint.get("channel_values") or {}).get("messages") or []]
    got = asyncio.run(texts())
    assert got[-2] == "从对面发来的话" and got[-1] == "在持有方执行的回答"
    assert got.count("从对面发来的话") == 1


def test_the_holder_refuses_what_it_does_not_hold(client, create_session, ws_conv, capsys):
    sid = create_session([script(text="x")])
    with ws_conv(sid) as conv:
        conv.invoke("hi")
        conv.recv_until("message.end", "error")
    capsys.readouterr()
    state = service.State()

    with pytest.raises(service.SyncError) as missing:
        _run(state, lineage="nope/none", prompt="hi")
    assert missing.value.code == "NOT_FOUND"
    with pytest.raises(service.SyncError) as bad:
        _run(state, lineage=f"holder/{sid}", prompt="   ")
    assert bad.value.code == "BAD_REQUEST"

    # We yielded this conversation: running it here is exactly the bug to prevent.
    _mark("default", sid, writable=False)
    with pytest.raises(service.SyncError) as yielded:
        _run(state, lineage=f"holder/{sid}", prompt="帮我跑一下")
    assert yielded.value.code == "NOT_HOLDER" and yielded.value.status == 423


def test_a_huge_turn_is_trimmed_but_keeps_every_non_token_event():
    events = [{"event": "turn.start", "n": 0}]
    events += [{"event": "token.delta", "text": "字", "n": i} for i in range(1, 2001)]
    events += [{"event": "tool.start", "n": 2001}, {"event": "message.end", "n": 2002}]
    kept = remote._trim(events)
    kinds = [e["event"] for e in kept]
    assert kept[0]["event"] == "turn.start" and kept[-1]["event"] == "message.end"
    assert "tool.start" in kinds and kinds.count("token.delta") == 300  # the bubble opens and closes on time
    assert remote._trim(events[:50]) == events[:50]  # small turns are untouched

    # Byte cap: deltas go until it fits, everything else stays.
    fat = [{"event": "token.delta", "text": "x" * 5000, "n": i} for i in range(3000)]
    fat = [{"event": "turn.start"}] + fat + [{"event": "message.end", "text": "y" * 10}]
    small = remote._trim(fat)
    assert small[0]["event"] == "turn.start" and small[-1]["event"] == "message.end"
    assert sum(len(json.dumps(e)) for e in small) <= remote.MAX_BYTES


def test_the_initiator_side_needs_a_handoff_and_a_known_holder(client, seeded_session, capsys):
    slug, sid = seeded_session
    state = service.State()
    with pytest.raises(service.SyncError) as plain:
        remote.continue_on_holder(state, sid, "hi")
    assert plain.value.code == "NOT_HANDED_OFF"
    _mark(slug, sid, writable=False)
    with pytest.raises(service.SyncError) as unknown:
        remote.continue_on_holder(state, sid, "hi")
    assert unknown.value.code == "HOLDER_UNKNOWN"
