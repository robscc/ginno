"""Write-path hot caches in FileCheckpointer must be invisible.

Every test drives the real write API and then compares what the caches say
against a fresh fold of the log, so an equivalence bug shows up as a data
mismatch rather than as a timing guess.
"""

from __future__ import annotations

import json

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.types import Interrupt
from langchain_core.messages import AIMessage, HumanMessage

from ginno_runtime import checkpointer as ck
from ginno_runtime.checkpointer import FileCheckpointer, _file_sig, load_entries

pytestmark = pytest.mark.unit

SLUG, SID = "p", "hot"


@pytest.fixture(autouse=True)
def _cold():
    FileCheckpointer._HOT.clear()
    FileCheckpointer._PARENT.clear()
    yield
    FileCheckpointer._HOT.clear()
    FileCheckpointer._PARENT.clear()


def _cfg(checkpoint_id=None, sid=SID):
    c = {"configurable": {"thread_id": sid}}
    if checkpoint_id:
        c["configurable"]["checkpoint_id"] = checkpoint_id
    return c


def _checkpoint(messages, n=0):
    cp = empty_checkpoint()
    cp["channel_values"] = {"messages": list(messages), "n": n}
    return cp


def _log(isolated_home):
    return isolated_home / "projects" / SLUG / "sessions" / f"{SID}.jsonl"


def _disk(isolated_home):
    """Ground truth: what a reader with a cold cache folds from the log."""
    FileCheckpointer._HOT.clear()
    FileCheckpointer._PARENT.clear()
    record = FileCheckpointer(project_slug=SLUG)._read_hot(SID)
    return record


def _hot():
    return FileCheckpointer._HOT[(SLUG, SID)][1]


def _entries_same(a, b) -> bool:
    # JSON round-trip: the cached record holds parsed objects for its own
    # events and parsed JSON for everything read from disk.
    return json.loads(json.dumps(a, default=str)) == json.loads(json.dumps(b, default=str))


def _assert_cache_matches_disk(isolated_home):
    """The cached hot record must equal what a cold reader folds from the log."""
    cached_sig, cached = FileCheckpointer._HOT[(SLUG, SID)]
    disk = _disk(isolated_home)  # clears both caches, then folds from disk
    assert _entries_same(cached["checkpoints"], disk["checkpoints"])
    assert (cached.get("_early_writes") or None) == (disk.get("_early_writes") or None)
    assert cached_sig == _file_sig(_log(isolated_home))
    whole = load_entries(_log(isolated_home))
    assert _entries_same(whole[-len(disk["checkpoints"]):], disk["checkpoints"])
    assert cached_sig == _file_sig(_log(isolated_home))  # nothing wrote in between


def _grow(history, text):
    return history + [HumanMessage(content=text, id=f"m{len(history)}")]


# --------------------------------------------------------------------------- #
# hot record == a fresh fold of the log, step by step
# --------------------------------------------------------------------------- #
def test_cached_hot_record_always_equals_a_fresh_fold(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    history: list = []
    parent = None
    cids = []
    for step in range(12):
        history = _grow(history, f"turn {step} " + "x" * (step * 40))
        ref = cp.put(_cfg(parent), _checkpoint(history, step), {"source": "loop", "step": step}, {})
        parent = ref["configurable"]["checkpoint_id"]
        cids.append(parent)
        _assert_cache_matches_disk(isolated_home)
        # A tool-result style write, owned by the checkpoint just committed.
        cp.put_writes(_cfg(parent), [("messages", [HumanMessage(content=f"tool {step}", id=f"t{step}")])], "tools")
        _assert_cache_matches_disk(isolated_home)
        assert [c["mode"] for c in _hot()["checkpoints"][1:]] == ["delta"] * step  # delta mode stayed on


def test_history_rewrite_falls_back_to_full_and_keeps_the_cache_honest(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    history: list = []
    parent = None
    for step in range(5):
        history = _grow(history, f"turn {step}")
        parent = cp.put(_cfg(parent), _checkpoint(history, step), {"source": "loop", "step": step}, {})["configurable"]["checkpoint_id"]
    _assert_cache_matches_disk(isolated_home)
    # Compaction-style rewrite: same length prefix replaced by different content.
    rewritten = [HumanMessage(content="compacted summary", id="summary0")] + history[-1:]
    parent = cp.put(_cfg(parent), _checkpoint(rewritten, 9), {"source": "loop", "step": 9}, {})["configurable"]["checkpoint_id"]
    _assert_cache_matches_disk(isolated_home)
    assert _hot()["checkpoints"][-1]["mode"] == "full"
    # The next append extends the rewritten history → delta again, on a correct base.
    parent = cp.put(_cfg(parent), _checkpoint(rewritten + [HumanMessage(content="after", id="after0")], 10), {"source": "loop", "step": 10}, {})["configurable"]["checkpoint_id"]
    _assert_cache_matches_disk(isolated_home)
    assert _hot()["checkpoints"][-1]["mode"] == "delta"
    assert len(FileCheckpointer(project_slug=SLUG).get_tuple(_cfg()).checkpoint["channel_values"]["messages"]) == 3


def test_same_id_in_place_edit_is_still_detected(isolated_home):
    """The new side is never cached: a re-committed edit under the same message
    id must produce a full snapshot (issue #13), cached parent or not."""
    cp = FileCheckpointer(project_slug=SLUG)
    history = [HumanMessage(content="original args", id="call0")]
    parent = cp.put(_cfg(), _checkpoint(history, 0), {"source": "loop", "step": 0}, {})["configurable"]["checkpoint_id"]
    parent = cp.put(_cfg(parent), _checkpoint(history + [HumanMessage(content="r", id="r0")], 1), {"source": "loop", "step": 1}, {})["configurable"]["checkpoint_id"]
    assert _hot()["checkpoints"][-1]["mode"] == "delta"
    edited = [HumanMessage(content="rewritten args", id="call0"), HumanMessage(content="r", id="r0")]
    cp.put(_cfg(parent), _checkpoint(edited, 2), {"source": "loop", "step": 2}, {})
    assert _hot()["checkpoints"][-1]["mode"] == "full"
    assert FileCheckpointer(project_slug=SLUG).get_tuple(_cfg()).checkpoint["channel_values"]["messages"][0].content == "rewritten args"


def test_early_writes_attach_to_the_checkpoint_that_arrives_later(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG, surface_pending_writes=True)
    history: list = []
    parent = None
    for step in range(3):
        history = _grow(history, f"turn {step}")
        nxt = empty_checkpoint()
        nxt["channel_values"] = {"messages": list(history), "n": step}
        interrupt = Interrupt(value={"kind": "user_question", "qid": f"q{step}"})
        # LangGraph flushes the task's writes before the owning checkpoint.
        cp.put_writes(_cfg(nxt["id"]), [("__interrupt__", [interrupt])], "ask")
        parent = cp.put(parent and _cfg(parent["configurable"]["checkpoint_id"]) or _cfg(), nxt, {"source": "loop", "step": step}, {})
        _assert_cache_matches_disk(isolated_home)
        assert FileCheckpointer(project_slug=SLUG).get_pending_interrupt(_cfg()) == [interrupt]
    # An ordinary write flushes onto the same head, after the interrupt.
    cp.put_writes(parent, [("branch:to:tools", None)], "permission")
    _assert_cache_matches_disk(isolated_home)
    head = _hot()["checkpoints"][-1]
    assert [w["channel"] for w in head["pending_writes"]] == ["__interrupt__", "branch:to:tools"]
    assert [w["task_id"] for w in head["pending_writes"]] == ["ask", "permission"]


def test_writes_without_checkpoint_id_attach_to_the_head(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG, surface_pending_writes=True)
    parent = cp.put(_cfg(), _checkpoint([HumanMessage(content="hi", id="m0")]), {"source": "loop", "step": 0}, {})
    cp.put_writes(_cfg(), [("messages", [HumanMessage(content="anon", id="a0")])], "tools")
    _assert_cache_matches_disk(isolated_home)
    assert _hot()["checkpoints"][-1]["pending_writes"][0]["channel"] == "messages"
    assert parent  # the owning checkpoint id is still the head


def test_old_record_snapshot_is_not_mutated_by_later_writes(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    parent = cp.put(_cfg(), _checkpoint([HumanMessage(content="hi", id="m0")]), {"source": "loop", "step": 0}, {})
    cid = parent["configurable"]["checkpoint_id"]
    snapshot = _hot()
    cp.put_writes(_cfg(cid), [("messages", [HumanMessage(content="w", id="w0")])], "tools")
    assert "pending_writes" not in snapshot["checkpoints"][-1]
    assert _hot()["checkpoints"][-1]["pending_writes"]
    _assert_cache_matches_disk(isolated_home)


# --------------------------------------------------------------------------- #
# invalidation: anything that changes the file behind the caches
# --------------------------------------------------------------------------- #
def test_foreign_append_is_seen_on_the_next_read(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    parent = cp.put(_cfg(), _checkpoint([HumanMessage(content="hi", id="m0")]), {"source": "loop", "step": 0}, {})
    cid = parent["configurable"]["checkpoint_id"]
    cp.put_writes(_cfg(cid), [("messages", [HumanMessage(content="mine", id="w0")])], "tools")
    # Another process (CLI, second runtime) appends a writes event of its own.
    line = json.dumps({"op": "writes", "checkpoint_id": cid, "items": [
        {"task_id": "them", "channel": "messages", "value": {"type": "json", "data": json.dumps(["theirs"])}}]},
        ensure_ascii=False)
    with open(_log(isolated_home), "a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    reader = FileCheckpointer(project_slug=SLUG)
    writes = reader._read_hot(SID)["checkpoints"][-1]["pending_writes"]
    assert [w["task_id"] for w in writes] == ["tools", "them"]
    assert reader._HOT[(SLUG, SID)][0] == _file_sig(_log(isolated_home))


def test_truncate_to_invalidates_hot_and_parent_caches(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    history: list = []
    parent = None
    cids = []
    for step in range(4):
        history = _grow(history, f"turn {step}")
        parent = cp.put(_cfg(parent), _checkpoint(history, step), {"source": "loop", "step": step}, {})["configurable"]["checkpoint_id"]
        cids.append(parent)
    assert FileCheckpointer._PARENT[(SLUG, SID)]["cps"]
    assert cp.truncate_to(SID, cids[1]) is True
    assert (SLUG, SID) not in FileCheckpointer._HOT
    assert (SLUG, SID) not in FileCheckpointer._PARENT
    assert [c["checkpoint_id"] for c in FileCheckpointer(project_slug=SLUG)._read_hot(SID)["checkpoints"]] == cids[:2]
    _assert_cache_matches_disk(isolated_home)
    # The re-run extends the truncated head: delta onto it, as before the rewind.
    rerun = cp.put(_cfg(cids[1]), _checkpoint(history[:2] + [HumanMessage(content="again", id="again0")], 9), {"source": "loop", "step": 9}, {})
    assert _hot()["checkpoints"][-1]["mode"] == "delta"
    assert rerun["configurable"]["checkpoint_id"] not in cids


def test_torn_tail_left_by_a_crash_is_repaired_and_cache_rebuilt(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    parent = cp.put(_cfg(), _checkpoint([HumanMessage(content="hi", id="m0")]), {"source": "loop", "step": 0}, {})
    with open(_log(isolated_home), "a", encoding="utf-8") as fh:
        fh.write('{"op":"writes","checkpoint_id":"' + parent["configurable"]["checkpoint_id"] + '","items":[{"task_id":"x","channel":"messages"')  # no newline, cut mid-line
    cp.put(_cfg(parent["configurable"]["checkpoint_id"]), _checkpoint([HumanMessage(content="hi", id="m0"), HumanMessage(content="next", id="m1")], 1), {"source": "loop", "step": 1}, {})
    FileCheckpointer(project_slug=SLUG)._read_hot(SID)  # the repair dropped the cache: rebuilt on read
    _assert_cache_matches_disk(isolated_home)
    assert all(c["checkpoint_id"] != "x" for c in _hot()["checkpoints"])


def test_cold_read_during_a_foreign_write_is_not_cached_under_a_stale_signature(isolated_home, monkeypatch):
    cp = FileCheckpointer(project_slug=SLUG)
    cp.put(_cfg(), _checkpoint([HumanMessage(content="hi", id="m0")]), {"source": "loop", "step": 0}, {})
    FileCheckpointer._HOT.clear()
    real = ck._file_sig
    calls = {"n": 0}

    def racing(path):
        sig = real(path)
        calls["n"] += 1
        if calls["n"] == 2:  # the re-check after the fold: pretend the file changed
            return ("changed", 0, 0)
        return sig

    monkeypatch.setattr(ck, "_file_sig", racing)
    assert len(cp._read_hot(SID)["checkpoints"]) == 1
    assert (SLUG, SID) not in FileCheckpointer._HOT


def test_deleted_log_makes_the_cache_miss(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    cp.put(_cfg(), _checkpoint([HumanMessage(content="hi", id="m0")]), {"source": "loop", "step": 0}, {})
    _log(isolated_home).unlink()
    assert cp._read_hot(SID)["checkpoints"] == []


# --------------------------------------------------------------------------- #
# parent cache
# --------------------------------------------------------------------------- #
def test_materialized_parent_is_cached_per_checkpoint_id(isolated_home, monkeypatch):
    cp = FileCheckpointer(project_slug=SLUG)
    history: list = []
    parent = None
    cids = []
    for step in range(6):
        history = _grow(history, f"turn {step}")
        parent = cp.put(_cfg(parent), _checkpoint(history, step), {"source": "loop", "step": step}, {})["configurable"]["checkpoint_id"]
        cids.append(parent)
    cache = FileCheckpointer._PARENT[(SLUG, SID)]
    assert len(cache["cps"]) == FileCheckpointer._PARENT_KEEP and len(cache["fps"]) == FileCheckpointer._PARENT_KEEP  # bounded
    # Every cached parent is byte-identical to a fresh reconstruction.
    record = _hot()
    by_id = {c["checkpoint_id"]: c for c in record["checkpoints"]}
    for cid, materialized in cache["cps"].items():
        fresh = cp._reconstruct_checkpoint(record, by_id[cid])
        fresh_msgs = fresh["channel_values"]["messages"]
        assert [m.content for m in materialized["channel_values"]["messages"]] == [m.content for m in fresh_msgs]
        assert [m.id for m in materialized["channel_values"]["messages"]] == [m.id for m in fresh_msgs]
        assert materialized["channel_values"]["n"] == fresh["channel_values"]["n"]  # non-message channel carried
        # The incrementally extended fingerprint equals a from-scratch serialization.
        assert list(cache["fps"][cid]) == cp._msgs_fingerprint(fresh_msgs)
    # Each committed checkpoint is seeded as the next parent's view.
    assert cids[-1] in cache["cps"] and cids[0] not in cache["cps"]
    assert len(cache["cps"][cids[-1]]["channel_values"]["messages"]) == 6

    tail_reads = []
    orig_tail, orig_reconstruct = ck._read_tail, cp._reconstruct_checkpoint
    monkeypatch.setattr(ck, "_read_tail", lambda path, early=None: (tail_reads.append(1), orig_tail(path, early))[1])
    monkeypatch.setattr(cp, "_reconstruct_checkpoint", lambda r, e: (tail_reads.append("reconstruct"), orig_reconstruct(r, e))[1])
    for step in range(6, 10):
        history = _grow(history, f"turn {step}")
        parent = cp.put(_cfg(parent), _checkpoint(history, step), {"source": "loop", "step": step}, {})["configurable"]["checkpoint_id"]
    assert tail_reads == []  # neither the log tail nor a parent chain was re-read
    _assert_cache_matches_disk(isolated_home)


def test_broken_chain_is_not_cached_and_still_degrades_to_full(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    history: list = []
    parent = None
    for step in range(3):
        history = _grow(history, f"turn {step}")
        parent = cp.put(_cfg(parent), _checkpoint(history, step), {"source": "loop", "step": step}, {})["configurable"]["checkpoint_id"]
    # Corrupt the middle entry's base so the chain cannot reach a full anchor.
    lines = _log(isolated_home).read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        event = json.loads(line)
        if event.get("mode") == "delta" and event.get("base") and i == 2:
            event["base"] = "missing-parent"
            lines[i] = json.dumps(event, ensure_ascii=False)
            break
    _log(isolated_home).write_text("\n".join(lines) + "\n", encoding="utf-8")
    parent = cp.put(_cfg(parent), _checkpoint(history + [HumanMessage(content="after", id="after0")], 9), {"source": "loop", "step": 9}, {})["configurable"]["checkpoint_id"]
    entry = _hot()["checkpoints"][-1]
    assert entry["mode"] == "full"  # could not prove pure append → full snapshot
    _assert_cache_matches_disk(isolated_home)


def test_large_history_skips_the_fingerprint_cache_but_stays_correct(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    monkey_budget = 10  # bytes: every realistic fingerprint exceeds it
    original = FileCheckpointer._FP_BUDGET
    FileCheckpointer._FP_BUDGET = monkey_budget
    try:
        history: list = []
        parent = None
        for step in range(3):
            history = _grow(history, f"turn {step}")
            parent = cp.put(_cfg(parent), _checkpoint(history, step), {"source": "loop", "step": step}, {})["configurable"]["checkpoint_id"]
        assert FileCheckpointer._PARENT[(SLUG, SID)]["fps"] == {}
        assert [c["mode"] for c in _hot()["checkpoints"][1:]] == ["delta", "delta"]
        _assert_cache_matches_disk(isolated_home)
    finally:
        FileCheckpointer._FP_BUDGET = original


def test_sessions_are_cached_independently_and_bounded(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    for sid in "abcdefghi":
        cp.put(_cfg(sid=sid), _checkpoint([HumanMessage(content=sid, id="m0")]), {"source": "loop", "step": 0}, {})
    keys = {k[1] for k in FileCheckpointer._HOT}
    assert keys == set("bcdefghi") and FileCheckpointer._HOT_MAX == 8
    assert FileCheckpointer(project_slug=SLUG).get_tuple(_cfg(sid="a")).checkpoint["channel_values"]["messages"][0].content == "a"


def test_ai_message_tool_calls_survive_the_cached_delta_path(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    call = AIMessage(content="", id="call0", tool_calls=[{"name": "read_file", "args": {"path": "a.txt"}, "id": "tc0", "type": "tool_call"}])
    parent = cp.put(_cfg(), _checkpoint([HumanMessage(content="q", id="m0"), call]), {"source": "loop", "step": 0}, {})["configurable"]["checkpoint_id"]
    from langchain_core.messages import ToolMessage

    parent = cp.put(_cfg(parent), _checkpoint([HumanMessage(content="q", id="m0"), call, ToolMessage(content="ok", tool_call_id="tc0", id="tc0")], 1), {"source": "loop", "step": 1}, {})["configurable"]["checkpoint_id"]
    assert _hot()["checkpoints"][-1]["mode"] == "delta"
    messages = FileCheckpointer(project_slug=SLUG).get_tuple(_cfg()).checkpoint["channel_values"]["messages"]
    assert messages[1].tool_calls[0]["args"] == {"path": "a.txt"} and messages[2].content == "ok"


def test_cache_is_shared_across_instances_like_production(isolated_home):
    """sessions.py builds a fresh FileCheckpointer per request: the caches are
    class-level, so a new instance must keep hitting what the last one wrote."""
    history: list = []
    parent = None
    for step in range(6):
        history = _grow(history, f"turn {step}")
        cp = FileCheckpointer(project_slug=SLUG)  # a different instance every step
        parent = cp.put(_cfg(parent), _checkpoint(history, step), {"source": "loop", "step": step}, {})["configurable"]["checkpoint_id"]
        FileCheckpointer(project_slug=SLUG).put_writes(_cfg(parent), [("messages", [HumanMessage(content="w", id=f"w{step}")])], "tools")
    seeded = len(FileCheckpointer._PARENT[(SLUG, SID)]["cps"])
    _assert_cache_matches_disk(isolated_home)
    assert seeded == FileCheckpointer._PARENT_KEEP


def test_seeded_view_after_a_full_snapshot_extends_correctly(isolated_home):
    cp = FileCheckpointer(project_slug=SLUG)
    first = [HumanMessage(content="a", id="a")]
    parent = cp.put(_cfg(), _checkpoint(first), {"source": "loop", "step": 0}, {})["configurable"]["checkpoint_id"]
    cache = FileCheckpointer._PARENT[(SLUG, SID)]
    first_cid = parent
    assert parent in cache["cps"] and len(cache["cps"][parent]["channel_values"]["messages"]) == 1
    second = first + [HumanMessage(content="b", id="b")]
    parent = cp.put(_cfg(parent), _checkpoint(second, 1), {"source": "loop", "step": 1}, {})["configurable"]["checkpoint_id"]
    assert _hot()["checkpoints"][-1]["mode"] == "delta"
    assert [m.content for m in cache["cps"][parent]["channel_values"]["messages"]] == ["a", "b"]
    assert cache["cps"][parent]["channel_values"]["n"] == 1
    # The first checkpoint's fingerprint was derived from disk when it became a parent.
    assert list(cache["fps"][first_cid]) == cp._msgs_fingerprint(first)
    assert list(cache["fps"][parent]) == cp._msgs_fingerprint(second)
    # A submitted list is copied: later mutation of the caller's list cannot leak in.
    second.append(HumanMessage(content="late", id="late"))
    assert [m.content for m in cache["cps"][parent]["channel_values"]["messages"]] == ["a", "b"]
