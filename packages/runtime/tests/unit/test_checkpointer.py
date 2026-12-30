"""Unit tests for the file-based LangGraph checkpointer (put / get_tuple round-trip)."""

from __future__ import annotations

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.types import Interrupt

from ginno_runtime import jsonx as json
from ginno_runtime.checkpointer import FileCheckpointer, load_entries

pytestmark = pytest.mark.unit


def _cfg(thread_id="s1", checkpoint_id=None):
    c = {"configurable": {"thread_id": thread_id}}
    if checkpoint_id:
        c["configurable"]["checkpoint_id"] = checkpoint_id
    return c


def test_get_tuple_empty_returns_none(isolated_home):
    cp = FileCheckpointer(project_slug="p")
    assert cp.get_tuple(_cfg()) is None


def test_put_then_get_roundtrip(isolated_home):
    cp = FileCheckpointer(project_slug="p")
    checkpoint = empty_checkpoint()
    cp.put(_cfg(), checkpoint, {"source": "input", "step": 0, "writes": {}}, {})
    tup = cp.get_tuple(_cfg())
    assert tup is not None
    assert tup.checkpoint["id"] == checkpoint["id"]
    assert tup.metadata["source"] == "input"


def test_get_latest_when_no_checkpoint_id(isolated_home):
    cp = FileCheckpointer(project_slug="p")
    first = empty_checkpoint()
    second = empty_checkpoint()
    cp.put(_cfg(), first, {"source": "input", "step": 0, "writes": {}}, {})
    cp.put(_cfg(), second, {"source": "loop", "step": 1, "writes": {}}, {})
    assert cp.get_tuple(_cfg()).checkpoint["id"] == second["id"]


def test_get_specific_checkpoint_id(isolated_home):
    cp = FileCheckpointer(project_slug="p")
    first = empty_checkpoint()
    second = empty_checkpoint()
    cp.put(_cfg(), first, {"source": "input", "step": 0, "writes": {}}, {})
    cp.put(_cfg(), second, {"source": "loop", "step": 1, "writes": {}}, {})
    tup = cp.get_tuple(_cfg(checkpoint_id=first["id"]))
    assert tup.checkpoint["id"] == first["id"]


def test_atomic_write_leaves_no_tmp(isolated_home):
    cp = FileCheckpointer(project_slug="p")
    cp.put(_cfg(), empty_checkpoint(), {"source": "input", "step": 0, "writes": {}}, {})
    sessions_dir = isolated_home / "projects" / "p" / "sessions"
    assert list(sessions_dir.glob("*.tmp")) == []
    assert (sessions_dir / "s1.jsonl").is_file()


def test_sessions_are_isolated_per_thread(isolated_home):
    cp = FileCheckpointer(project_slug="p")
    a = empty_checkpoint()
    b = empty_checkpoint()
    cp.put(_cfg("A"), a, {"source": "input", "step": 0, "writes": {}}, {})
    cp.put(_cfg("B"), b, {"source": "input", "step": 0, "writes": {}}, {})
    assert cp.get_tuple(_cfg("A")).checkpoint["id"] == a["id"]
    assert cp.get_tuple(_cfg("B")).checkpoint["id"] == b["id"]


def test_noop_writes_and_list(isolated_home):
    cp = FileCheckpointer(project_slug="p")
    assert cp.put_writes(_cfg(), [], "task") is None
    assert list(cp.list(_cfg())) == []


async def test_async_put_and_get(isolated_home):
    cp = FileCheckpointer(project_slug="p")
    checkpoint = empty_checkpoint()
    await cp.aput(_cfg(), checkpoint, {"source": "input", "step": 0, "writes": {}}, {})
    tup = await cp.aget_tuple(_cfg())
    assert tup.checkpoint["id"] == checkpoint["id"]
    # alist yields the history newest-first (design B P2: rerun_from walks it)
    tups = [t async for t in cp.alist(_cfg())]
    assert len(tups) == 1 and tups[0].checkpoint["id"] == checkpoint["id"]


# --------------------------------------------------------------------------- #
# E5 — delta (incremental) checkpoints
# --------------------------------------------------------------------------- #
from langchain_core.messages import HumanMessage  # noqa: E402

from ginno_runtime import paths  # noqa: E402


def _checkpoint_with_messages(parent_config, msgs):
    cp = empty_checkpoint()
    cp["channel_values"] = {"messages": list(msgs), "workspace": "/tmp/ws"}
    if parent_config:
        cp["parent_config"] = parent_config
    return cp


def test_delta_mode_stores_append_and_reconstructs(isolated_home):
    settings = {"context": {"checkpoint_mode": "delta"}}
    (isolated_home / "settings.json").write_text(json.dumps(settings))
    cp = FileCheckpointer(project_slug="p")

    m1 = HumanMessage(content="one", id="m1")
    m2 = HumanMessage(content="two", id="m2")
    m3 = HumanMessage(content="three", id="m3")

    c1 = _checkpoint_with_messages(None, [m1])
    r1 = cp.put(_cfg(), c1, {"source": "input", "step": 0, "writes": {}}, {})
    c2 = _checkpoint_with_messages(r1, [m1, m2])
    r2 = cp.put(_cfg(), c2, {"source": "loop", "step": 1, "writes": {}}, {})
    c3 = _checkpoint_with_messages(r2, [m1, m2, m3])
    cp.put(_cfg(), c3, {"source": "loop", "step": 2, "writes": {}}, {})

    # reconstruction of the latest equals the full history
    tup = cp.get_tuple(_cfg())
    msgs = tup.checkpoint["channel_values"]["messages"]
    assert [m.id for m in msgs] == ["m1", "m2", "m3"]
    assert tup.checkpoint["channel_values"]["workspace"] == "/tmp/ws"

    # intermediate checkpoint reconstructs correctly too (time-travel)
    tup2 = cp.get_tuple(_cfg(checkpoint_id=r2["configurable"]["checkpoint_id"]))
    assert [m.id for m in tup2.checkpoint["channel_values"]["messages"]] == ["m1", "m2"]

    # and the file actually stores deltas, not three full copies
    raw = load_entries(isolated_home / "projects" / "p" / "sessions" / "s1.jsonl")
    modes = [c.get("mode") for c in raw]
    assert modes == ["full", "delta", "delta"]


def test_delta_falls_back_to_full_on_rewrite(isolated_home):
    """Compaction replaces history → ids no longer extend the parent → full."""
    settings = {"context": {"checkpoint_mode": "delta"}}
    (isolated_home / "settings.json").write_text(json.dumps(settings))
    cp = FileCheckpointer(project_slug="p")

    m1 = HumanMessage(content="one", id="m1")
    m2 = HumanMessage(content="two", id="m2")
    c1 = _checkpoint_with_messages(None, [m1, m2])
    r1 = cp.put(_cfg(), c1, {"source": "input", "step": 0, "writes": {}}, {})

    rewritten = HumanMessage(content="summary", id="s-new")
    c2 = _checkpoint_with_messages(r1, [rewritten])
    cp.put(_cfg(), c2, {"source": "loop", "step": 1, "writes": {}}, {})

    raw = load_entries(isolated_home / "projects" / "p" / "sessions" / "s1.jsonl")
    assert [c.get("mode") for c in raw] == ["full", "full"]
    msgs = cp.get_tuple(_cfg()).checkpoint["channel_values"]["messages"]
    assert [m.id for m in msgs] == ["s-new"]


def test_delta_file_smaller_than_full(isolated_home):
    """Long appended history: delta file must beat N full snapshots."""
    import copy

    def run(mode: str) -> int:
        (isolated_home / "settings.json").write_text(
            json.dumps({"context": {"checkpoint_mode": mode}})
        )
        slug = f"p-{mode}"
        cp = FileCheckpointer(project_slug=slug)
        msgs: list = []
        parent = None
        for i in range(12):
            msgs = msgs + [HumanMessage(content=f"message {i} " + "x" * 200, id=f"m{i}")]
            c = _checkpoint_with_messages(parent, copy.deepcopy(msgs))
            parent = cp.put(
                _cfg("big"), c, {"source": "loop", "step": i, "writes": {}}, {}
            )
        f = isolated_home / "projects" / slug / "sessions" / "big.jsonl"
        return f.stat().st_size

    full_size = run("full")
    delta_size = run("delta")
    assert delta_size < full_size * 0.5


def test_full_mode_setting(isolated_home):
    (isolated_home / "settings.json").write_text(
        json.dumps({"context": {"checkpoint_mode": "full"}})
    )
    cp = FileCheckpointer(project_slug="p")
    m1 = HumanMessage(content="one", id="m1")
    c1 = _checkpoint_with_messages(None, [m1])
    r1 = cp.put(_cfg(), c1, {"source": "input", "step": 0, "writes": {}}, {})
    c2 = _checkpoint_with_messages(r1, [m1, HumanMessage(content="two", id="m2")])
    cp.put(_cfg(), c2, {"source": "loop", "step": 1, "writes": {}}, {})
    raw = load_entries(isolated_home / "projects" / "p" / "sessions" / "s1.jsonl")
    assert all(c.get("mode") == "full" for c in raw)
    msgs = cp.get_tuple(_cfg()).checkpoint["channel_values"]["messages"]
    assert [m.id for m in msgs] == ["m1", "m2"]


async def test_delta_engages_in_real_graph_flow(isolated_home):
    """Regression: langgraph >= 1.x stopped embedding ``parent_config`` in the
    checkpoint dict, which silently forced every superstep to a full snapshot.
    Drive the REAL graph (no hand-injected parent_config) and assert deltas are
    stored + reconstruction is correct."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from ginno_runtime.graph import build_graph
    from ginno_runtime.testing.fake_model import ScriptedChatModel, script

    settings = {"context": {"checkpoint_mode": "delta"}}
    (isolated_home / "settings.json").write_text(json.dumps(settings))

    model = ScriptedChatModel(scripts=[script(text=f"r{i}") for i in range(4)])
    graph = build_graph(
        model=model, project_slug="p", workspace="/tmp/ws", mcp_tools=[], all_tools=[]
    )
    cfg = {"configurable": {"thread_id": "real", "project_slug": "p"}}
    for i in range(4):
        await graph.ainvoke({"messages": [HumanMessage(content=f"q{i}")], "project_slug": "p"}, cfg)

    raw = load_entries(isolated_home / "projects" / "p" / "sessions" / "real.jsonl")
    modes = [c.get("mode") for c in raw]
    # First checkpoint is full; subsequent supersteps must be deltas now that
    # the parent falls back to the last stored checkpoint.
    assert modes[0] == "full"
    assert "delta" in modes, f"delta mode never engaged: {modes}"

    # Reconstruction through the delta chain yields the full history.
    msgs = (await graph.aget_state(cfg)).values["messages"]
    humans = [m.content for m in msgs if isinstance(m, HumanMessage)]
    assert humans == ["q0", "q1", "q2", "q3"]
    assert any(isinstance(m, AIMessage) for m in msgs)
    assert not any(isinstance(m, ToolMessage) for m in msgs)


def test_delta_branch_degrades_to_full_not_corrupt(isolated_home):
    """Fallback assumes parent = last stored. On a branch/rewind the true
    parent is older, so the new history does NOT extend the last checkpoint —
    the pure-append check must reject the delta and store full (never link a
    delta onto a base it doesn't extend)."""
    settings = {"context": {"checkpoint_mode": "delta"}}
    (isolated_home / "settings.json").write_text(json.dumps(settings))
    cp = FileCheckpointer(project_slug="p")

    m1 = HumanMessage(content="one", id="m1")
    m2 = HumanMessage(content="two", id="m2")
    m3 = HumanMessage(content="branch", id="m3")

    c1 = _checkpoint_with_messages(None, [m1])
    cp.put(_cfg(), c1, {"source": "input", "step": 0, "writes": {}}, {})
    c2 = _checkpoint_with_messages(None, [m1, m2])  # no parent_config at all
    cp.put(_cfg(), c2, {"source": "loop", "step": 1, "writes": {}}, {})

    # Branch off c1 ([m1, m3]) AFTER c2 was stored — does not extend [m1, m2].
    c3 = _checkpoint_with_messages(None, [m1, m3])
    cp.put(_cfg(), c3, {"source": "loop", "step": 2, "writes": {}}, {})

    raw = load_entries(isolated_home / "projects" / "p" / "sessions" / "s1.jsonl")
    assert [c.get("mode") for c in raw] == ["full", "delta", "full"]
    # Latest reconstructs to the branch, not the abandoned linear path.
    msgs = cp.get_tuple(_cfg()).checkpoint["channel_values"]["messages"]
    assert [m.id for m in msgs] == ["m1", "m3"]


def test_put_writes_stored_without_exposing(isolated_home):
    cp = FileCheckpointer(project_slug="p")
    cp.put(_cfg(), empty_checkpoint(), {"source": "input", "step": 0, "writes": {}}, {})
    cp.put_writes(_cfg(), [("messages", HumanMessage(content="w", id="w1"))], "task-1")
    raw = load_entries(isolated_home / "projects" / "p" / "sessions" / "s1.jsonl")
    # 落盘的是这一条写入本身（归属 checkpoint + task-1 + messages 通道），
    # 而不是任意非空内容——崩溃取证靠的就是这些字段。
    writes = raw[0]["pending_writes"]
    assert [(w["task_id"], w["channel"]) for w in writes] == [("task-1", "messages")]
    # 存的值能原样读回（公开读路径：开启 surface 的实例走同一份日志）。
    surfacing = FileCheckpointer(project_slug="p", surface_pending_writes=True)
    assert surfacing.get_tuple(_cfg()).pending_writes == [
        ("task-1", "messages", HumanMessage(content="w", id="w1"))
    ]
    # behavior parity: 聊天默认实例的 get_tuple 仍不暴露 pending writes
    # （pending_writes=None，见 FileCheckpointer.__init__ 的 resume 语义说明）。
    assert cp.get_tuple(_cfg()).pending_writes is None



def test_interrupt_written_before_own_checkpoint_survives_late_parent_write(isolated_home):
    cp = FileCheckpointer(project_slug="p", surface_pending_writes=True)
    parent = cp.put(_cfg(), empty_checkpoint(), {"source": "loop", "step": 1}, {})
    suspended = empty_checkpoint()
    interrupt = Interrupt(value={"kind": "user_question", "qid": "q-first"})
    cp.put_writes(_cfg(checkpoint_id=suspended["id"]), [("__interrupt__", [interrupt])], "ask")
    cp.put(parent, suspended, {"source": "loop", "step": 2}, {})
    cp.put_writes(parent, [("branch:to:tools", None)], "permission")

    assert cp.get_pending_interrupt(_cfg()) == [interrupt]
    assert cp.get_tuple(_cfg()).pending_writes == [("ask", "__interrupt__", [interrupt])]
    assert cp.get_tuple(parent).pending_writes == [("permission", "branch:to:tools", None)]

# --------------------------------------------------------------------------- #
# v2 — append-only JSONL log (file IO is O_APPEND, never a full rewrite)
# --------------------------------------------------------------------------- #
from ginno_runtime.checkpointer import clone_checkpoint  # noqa: E402


def _log(isolated_home, slug="p", sid="s1"):
    return isolated_home / "projects" / slug / "sessions" / f"{sid}.jsonl"


def _msg(text, mid):
    return HumanMessage(content=text, id=mid)


def test_commits_append_and_never_rewrite(isolated_home):
    """A put must leave every existing byte untouched (append-mode IO)."""
    cp = FileCheckpointer(project_slug="p")
    for i in range(2):
        cp.put(
            _cfg(),
            _checkpoint_with_messages(None, [_msg(f"m{i}", f"m{i}")]),
            {"source": "loop", "step": i, "writes": {}},
            {},
        )
    before = _log(isolated_home).read_bytes()
    cp.put(
        _cfg(),
        _checkpoint_with_messages(None, [_msg("m2", "m2")]),
        {"source": "loop", "step": 2, "writes": {}},
        {},
    )
    after = _log(isolated_home).read_bytes()
    assert after.startswith(before), "commit rewrote the log instead of appending"
    assert after.count(b"\n") == before.count(b"\n") + 1


def test_legacy_document_is_migrated_on_first_write(isolated_home):
    """v1 sessions stay readable; the first commit folds them into the log."""
    sessions = isolated_home / "projects" / "p" / "sessions"
    cp = FileCheckpointer(project_slug="p")
    cp.put(_cfg(), empty_checkpoint(), {"source": "input", "step": 0, "writes": {}}, {})
    entries_before = load_entries(_log(isolated_home))
    _log(isolated_home).unlink()
    (sessions / "s1.json").write_text(
        json.dumps({"session_id": "s1", "checkpoints": entries_before})
    )

    # reads still serve the legacy document
    legacy = cp.get_tuple(_cfg())
    assert legacy is not None
    assert legacy.metadata["step"] == 0 and legacy.metadata["source"] == "input"

    cp.put(_cfg(), empty_checkpoint(), {"source": "loop", "step": 1, "writes": {}}, {})
    assert _log(isolated_home).exists() and not (sessions / "s1.json").exists()
    entries = load_entries(_log(isolated_home))
    assert len(entries) == 2
    # the legacy checkpoint must be folded in verbatim (same bytes, same
    # checkpoint id), and the new head must be parented onto it
    assert entries[0] == entries_before[0]
    assert entries[1]["parent_id"] == entries_before[0]["checkpoint_id"]
    # and a reader reconstructs from the log, not the deleted document
    head = cp.get_tuple(_cfg())
    assert head is not None
    assert head.metadata["step"] == 1 and head.metadata["source"] == "loop"
    assert head.parent_config["configurable"]["checkpoint_id"] == entries_before[0]["checkpoint_id"]


def test_truncate_appends_and_rewinds_head(isolated_home):
    cp = FileCheckpointer(project_slug="p", surface_pending_writes=True)
    ids: list[str] = []
    parent = None
    for i in range(3):
        parent = cp.put(
            _cfg(),
            _checkpoint_with_messages(parent, [_msg(f"m{i}", f"m{i}")]),
            {"source": "loop", "step": i, "writes": {}},
            {},
        )
        ids.append(parent["configurable"]["checkpoint_id"])
    cp.put_writes(
        {"configurable": {"thread_id": "s1", "checkpoint_id": ids[1]}},
        [("messages", _msg("w", "w1"))],
        "task-1",
    )

    before = _log(isolated_home).read_bytes()
    assert cp.truncate_to("s1", ids[1]) is True
    after = _log(isolated_home).read_bytes()
    assert after.startswith(before), "truncate rewrote the log instead of appending"

    entries = load_entries(_log(isolated_home))
    assert [c["checkpoint_id"] for c in entries] == ids[:2]
    assert not entries[1].get("pending_writes"), "head must be re-armed for re-execution"
    # head-is-target is a no-op (parity with the old rewrite)
    assert cp.truncate_to("s1", ids[1]) is False


def test_clone_checkpoint_retags_and_copies(isolated_home):
    cp = FileCheckpointer(project_slug="p")
    cp.put(
        _cfg(),
        _checkpoint_with_messages(None, [_msg("m1", "m1")]),
        {"source": "input", "step": 0, "writes": {}},
        {},
    )
    dst = clone_checkpoint("p", "s1", "fork1")
    assert dst is not None and dst.name == "fork1.jsonl"
    assert [c["checkpoint_id"] for c in load_entries(dst)] == [
        c["checkpoint_id"] for c in load_entries(_log(isolated_home))
    ]
    header = json.loads(dst.read_text().splitlines()[0])
    assert header["op"] == "header" and header["session_id"] == "fork1"
    assert clone_checkpoint("p", "missing", "fork2") is None


def test_torn_tail_is_ignored_and_repaired(isolated_home):
    """A crash between write() and the trailing newline must not corrupt reads,
    and the next commit must not turn the torn line into interior corruption."""
    cp = FileCheckpointer(project_slug="p")
    cp.put(_cfg(), empty_checkpoint(), {"source": "input", "step": 0, "writes": {}}, {})
    log = _log(isolated_home)
    with log.open("a", encoding="utf-8") as fh:
        fh.write('{"op":"cp","checkpoint_id":"torn')  # no newline, incomplete

    assert len(load_entries(log)) == 1  # trailing garbage ignored
    cp.put(_cfg(), empty_checkpoint(), {"source": "loop", "step": 1, "writes": {}}, {})
    assert len(load_entries(log)) == 2  # tail trimmed, not left mid-file
    assert cp.get_tuple(_cfg()) is not None


def test_self_referential_delta_is_rejected_not_hung(isolated_home):
    """A delta whose base is its own id must raise, never spin forever.

    (Crafting it directly: a re-put checkpoint dict reuses its parent's id.)"""
    cp = FileCheckpointer(project_slug="p")
    log = _log(isolated_home)
    log.parent.mkdir(parents=True, exist_ok=True)
    events = [
        {"op": "header", "v": 2, "session_id": "s1"},
        {"op": "cp", "checkpoint_id": "a", "parent_id": None, "mode": "delta",
         "base": "a", "static": {"type": "json", "data": "{}"}, "channels": {}},
    ]
    log.write_text("".join(json.dumps(e) + "\n" for e in events))
    with pytest.raises(ValueError, match="cycle"):
        cp.get_tuple(_cfg())


def test_tail_window_read_matches_full_fold(isolated_home):
    """尾窗读 vs 全量 fold 等价（热路径治理回归，2026-11-08）。

    大量 full/delta/writes 事件下 get_tuple（无 id）与全量读一致；
    窗口首条 cp 之前的残余被丢弃（writes 引用闭合）。"""
    import ginno_runtime.checkpointer as ck

    cp = FileCheckpointer(project_slug="p")
    prev = None
    for step in range(30):
        cfg = {"configurable": {"thread_id": "s1", **({"checkpoint_id": prev} if prev else {})}}
        tup = cp.put(
            cfg, _checkpoint_with_messages(None, [_msg(f"m{step}", f"m{step}")]),
            {"source": "loop", "step": step, "writes": {}}, {})
        prev = tup["configurable"]["checkpoint_id"]
        cp.put_writes({"configurable": {"thread_id": "s1", "checkpoint_id": prev}},
                      [{"x": step}], task_id=f"t{step}")
    path = _log(isolated_home)
    full = ck._read_log(path)
    tail = ck._read_tail(path)
    assert tail, "tail window produced entries"
    assert tail[-1]["checkpoint_id"] == full[-1]["checkpoint_id"]
    t1 = cp.get_tuple({"configurable": {"thread_id": "s1"}})
    assert t1 is not None and t1.checkpoint is not None


def test_tail_window_no_anchor_falls_back(monkeypatch, isolated_home):
    """窗口内无 full 锚（超长 delta 链/窗口首 cp 被切）→ 翻倍仍无 → 回退全量。

    用极小窗口参数逼出翻倍与 fallback 分支（真实 4MB 窗口下需 4MB+ 连续
    delta 链才会走到，等价语义）。"""
    import ginno_runtime.checkpointer as ck

    cp = FileCheckpointer(project_slug="p")
    prev = None
    for step in range(6):  # 日志撑到数 KB，保证翻倍各轮 start>0 不短路
        cfg = {"configurable": {"thread_id": "s1", **({"checkpoint_id": prev} if prev else {})}}
        tup = cp.put(cfg, empty_checkpoint(),
                     {"source": "loop", "step": step, "writes": {}}, {})
        prev = tup["configurable"]["checkpoint_id"]
    path = _log(isolated_home)
    assert path.stat().st_size > 2_048
    calls = {"n": 0}
    real = ck._read_log

    def spy(p, **kwargs):
        calls["n"] += 1
        return real(p, **kwargs)

    monkeypatch.setattr(ck, "_read_log", spy)
    monkeypatch.setattr(ck, "_TAIL_WINDOW_MIN_B", 64)
    monkeypatch.setattr(ck, "_TAIL_WINDOW_MAX_B", 256)
    # 模拟超长 delta 链：窗口内永远无 full 锚（真实场景需 4MB+ 连续 delta）
    monkeypatch.setattr(ck, "_has_full_anchor", lambda e: False)
    out = ck._read_tail(path)
    assert out, "fallback returned entries"
    assert calls["n"] >= 1
    assert [c["checkpoint_id"] for c in out] == [c["checkpoint_id"] for c in real(path)]


def test_head_tuple_cache_hit_and_invalidate(isolated_home):
    """P0 物化缓存：二次读命中（复用编码记录），写入后 stat 变化自动失效。"""
    FileCheckpointer._TUPLE_CACHE.clear()  # 类级缓存跨测试共享，先清场
    cp = FileCheckpointer(project_slug="p")
    cp.put(_cfg(), empty_checkpoint(), {"source": "input", "step": 0, "writes": {}}, {})
    cfg = {"configurable": {"thread_id": "s1"}}
    import asyncio

    t1 = asyncio.run(cp.aget_tuple(cfg))
    assert t1 is not None
    with FileCheckpointer._TUPLE_CACHE_LOCK:
        assert len(FileCheckpointer._TUPLE_CACHE) == 1
    # 命中路径：每次独立解码，避免上次读取方的修改污染后续读取
    t2 = asyncio.run(cp.aget_tuple(cfg))
    assert t2 == t1 and t2 is not t1
    # 写入 → mtime/size 变 → 缓存失效，返回新 tuple
    cfg2 = {"configurable": {"thread_id": "s1", "checkpoint_id": t1.config["configurable"]["checkpoint_id"]}}
    cp.put(cfg2, _checkpoint_with_messages(None, [_msg("n", "n")]),
           {"source": "loop", "step": 1, "writes": {}}, {})
    t3 = asyncio.run(cp.aget_tuple(cfg))
    assert t3 is not t1
    msgs = (t3.checkpoint.get("channel_values") or {}).get("messages") or []
    assert len(msgs) == 1

def test_fork_only_reads_active_chain(isolated_home, monkeypatch):
    from ginno_runtime import checkpointer as ck

    (isolated_home / "settings.json").write_text(json.dumps({"context": {"checkpoint_mode": "delta"}}))
    cp = FileCheckpointer(project_slug="p")
    old = cp.put(_cfg(), _checkpoint_with_messages(None, [_msg("old" * 10000, "old")]), {}, {})
    live = [_msg("[conversation summary] compressed", "summary"), _msg("keep" * 2000, "keep")]
    base = cp.put(old, _checkpoint_with_messages(old, live), {}, {})
    live.append(_msg("[compact] mid-turn summary", "mid"))
    tip = cp.put(base, _checkpoint_with_messages(base, live), {}, {})
    cp.put(tip, _checkpoint_with_messages(tip, [*live, _msg("discard", "discard")]), {}, {})
    assert cp.truncate_to("s1", tip["configurable"]["checkpoint_id"])
    path = _log(isolated_home)
    with path.open("ab") as f:
        f.write(b'{"op":"cp"')
    monkeypatch.setattr(ck, "_TAIL_WINDOW_MIN_B", 127)
    monkeypatch.setattr(ck, "_TAIL_WINDOW_MAX_B", 254)
    monkeypatch.setattr(ck, "_read_log", lambda *_: pytest.fail("read entire log"))
    assert [m.id for m in cp.fork_messages("s1")] == ["summary", "keep", "mid"]


def test_recovery_complete_event_without_newline(isolated_home):
    cp = FileCheckpointer("p")
    first = empty_checkpoint()
    cp.put(_cfg(), first, {}, {})
    log = _log(isolated_home)
    original = log.read_bytes()
    log.write_bytes(original[:-1])
    assert cp.get_tuple(_cfg()).checkpoint["id"] == first["id"]
    cp.put(_cfg(), empty_checkpoint(), {}, {})
    cp._drop_caches("s1")
    assert log.read_bytes().startswith(original)
    assert FileCheckpointer("p").get_tuple(_cfg(checkpoint_id=first["id"])) is not None


def test_recovery_binary_tail_and_unicode_separator(isolated_home):
    cp = FileCheckpointer("p")
    cp.put(_cfg(), empty_checkpoint(), {}, {"messages": "v\u20281"})
    log = _log(isolated_home)
    with log.open("ab") as stream:
        stream.write(b'{"op":"cp","id":"\xe4\xb8')
    assert load_entries(log)[0]["channel_versions"]["messages"] == "v\u20281"
    assert cp.get_tuple(_cfg()) is not None
    cp.put(_cfg(), empty_checkpoint(), {}, {})
    assert len(load_entries(log)) == 2


@pytest.mark.parametrize("operation", ["ftruncate", "replace"])
def test_recovery_failed_repair_or_migration_stops_append(isolated_home, monkeypatch, operation):
    import os

    cp = FileCheckpointer("p")
    cp.put(_cfg(), empty_checkpoint(), {}, {})
    log = _log(isolated_home)
    if operation == "replace":
        source = log.with_suffix(".json")
        source.write_text(json.dumps({"checkpoints": load_entries(log)}))
        log.unlink()
    else:
        source = log
        with log.open("ab") as stream:
            stream.write(b'{"op":')
    original = source.read_bytes()

    def fail(*args):
        raise OSError("injected failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, operation, fail)
        if operation == "ftruncate":
            patch.setattr(os, "truncate", fail)
        with pytest.raises(OSError, match="injected failure"):
            cp.put(_cfg(), empty_checkpoint(), {}, {})
    assert source.read_bytes() == original
    assert not list(log.parent.glob("*.tmp"))
    assert log.exists() == (source == log)
    cp.put(_cfg(), empty_checkpoint(), {}, {})
    assert len(load_entries(log)) == 2


def test_recovery_partial_append_failure(isolated_home, monkeypatch):
    from ginno_runtime import checkpointer

    cp = FileCheckpointer("p")
    first = empty_checkpoint()
    cp.put(_cfg(), first, {}, {})
    log = _log(isolated_home)
    prefix = log.read_bytes()

    class PartialWrite:
        def __init__(self, path, mode, **kwargs):
            self.stream = open(path, mode, **kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def write(self, data):
            self.stream.write(data[:12])
            raise OSError("injected partial write")

    with monkeypatch.context() as patch:
        patch.setattr(checkpointer, "open", PartialWrite, raising=False)
        with pytest.raises(OSError, match="injected partial write"):
            cp.put(_cfg(), empty_checkpoint(), {}, {})
    assert log.read_bytes().startswith(prefix) and log.stat().st_size == len(prefix) + 12
    cp._drop_caches("s1")
    restarted = FileCheckpointer("p")
    assert restarted.get_tuple(_cfg()).checkpoint["id"] == first["id"]
    last = empty_checkpoint()
    restarted.put(_cfg(), last, {}, {})
    assert [e["checkpoint_id"] for e in load_entries(log)] == [first["id"], last["id"]]
