"""E2E: turn 级耗时+token（turn 右下角小字）全链路。

engine 收尾把 elapsed/tokens 追加到 session 的 turns.jsonl（按 bubble 内
最后一条 AIMessage 的 message_id 对齐），history 投影据此给 assistant
bubble 附 kind="turn_meta" block——reload 后仍在。message.end 的 payload
同时带 meta（前端 live 值定格；本测试在 WS 帧上断言）。
"""

from __future__ import annotations

import json

import pytest
from ginno_runtime import paths
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.e2e


def test_turn_meta_jsonl_projection_and_end_payload(client, create_session, ws_conv):
    sid = create_session([script(text="done and dusted", usage={"input_tokens": 120, "output_tokens": 35, "total_tokens": 155})])
    with ws_conv(sid) as conv:
        conv.invoke("do it")
        events = conv.recv_until("message.end", "error")

    # 1) message.end payload 带权威 meta（前端 live 定格源）
    end = [e for e in events if e.get("event") == "message.end"]
    assert end, "no message.end frame"
    meta = end[0].get("meta") or {}
    assert isinstance(meta.get("elapsed_s"), (int, float))
    assert meta.get("input_tokens") == 120 and meta.get("output_tokens") == 35
    assert meta.get("message_id"), "message_id is the projection alignment key"

    # 2) turns.jsonl 落盘（持久化源），字段与 payload 一致
    tf = paths.session_files_dir("default", sid) / "turns.jsonl"
    assert tf.exists(), "turns.jsonl not written"
    rec = json.loads(tf.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["message_id"] == meta["message_id"]
    assert rec["elapsed_s"] == meta["elapsed_s"]
    assert rec["input_tokens"] == 120

    # 3) history 投影：assistant bubble 尾部带 turn_meta block
    hist = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    blocks = [
        b for m in hist for b in (m.get("blocks") or []) if isinstance(b, dict) and b.get("kind") == "turn_meta"
    ]
    assert blocks, "no turn_meta block in history projection"
    assert blocks[0]["elapsedS"] == rec["elapsed_s"]
    assert blocks[0]["inputTokens"] == 120 and blocks[0]["outputTokens"] == 35


def test_turn_meta_absent_for_old_sessions(client, create_session, ws_conv, isolated_home):
    """没有 turns.jsonl 的会话（老数据/工具轮）投影不带 turn_meta——静默降级：
    消息照常投影（human + ai 正文完整），只是气泡上没有耗时/token 小字。"""
    sid = create_session([script(text="hi")], agent_id="dev")
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")

    def _blocks(hist):
        return [
            b
            for m in hist
            for b in (m.get("blocks") or [])
            if isinstance(b, dict)
        ]

    # 对照面：turn 跑过后 turns.jsonl 存在，此时投影确实带 turn_meta（下面删掉
    # 文件后的「没有」才说明是投影按文件缺席降级，而不是这个会话本来就不带）
    tf = paths.session_files_dir("default", sid) / "turns.jsonl"
    assert tf.is_file(), "turns.jsonl not written for a fresh turn"
    hist = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    assert [b["kind"] for b in _blocks(hist) if b["kind"] == "turn_meta"] == ["turn_meta"]

    # 模拟老会话：没有任何 turns.jsonl
    tf.unlink()
    hist = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    assert [(m["role"], [b.get("text") for b in m.get("blocks") or []]) for m in hist] == [
        ("user", ["hello"]), ("assistant", ["hi"]),
    ], hist
    assert [b["kind"] for b in _blocks(hist)] == ["text", "text"], hist


def test_context_ring_monotonic_within_turn(client, create_session, ws_conv):
    """ContextRing 分子 turn 级平滑：多步 turn 内 usage 事件的 context.tokens
    单调不减（步间 max），首个 usage 定基线——修复「占比 10%↔60% 锯齿」
    （engine.py _turn_ctx_tokens）。"""
    from ginno_runtime.testing.fake_model import script, script_tool_call
    from conftest import event_names

    sid = create_session(
        [
            script(
                tool_calls=[script_tool_call("read_file", {"path": "/tmp/ctx-flat-absent.txt"})],
                usage={"input_tokens": 120, "output_tokens": 20, "total_tokens": 140},
            ),
            script(text="done", usage={"input_tokens": 200, "output_tokens": 15, "total_tokens": 215}),
        ]
    )
    with ws_conv(sid) as conv:
        conv.invoke("two-step please")
        events = conv.recv_until("message.end", "error")

    ctx_tokens = [e["context"]["tokens"] for e in events if e.get("event") == "usage" and "context" in e]
    errs = [e for e in events if e.get("event") == "error"]
    assert len(ctx_tokens) >= 2, f"usage={len(ctx_tokens)} err={errs[:1]!r} evs={event_names(events)}"
    assert ctx_tokens == sorted(ctx_tokens), f"context tokens not monotonic: {ctx_tokens}"
    assert ctx_tokens[-1] > 0, "final context must be positive"


def test_turn_meta_context_is_not_the_cumulative_input(client, create_session, ws_conv):
    """保留末次上下文与全回合累计用量，回放时可区分缓存读取和写入。"""
    from ginno_runtime.testing.fake_model import script, script_tool_call

    calls = [
        {"input_tokens": 211_593, "output_tokens": 1_304, "total_tokens": 212_897,
         "input_token_details": {"cache_read": 131_072, "cache_creation": 500}},
        {"input_tokens": 214_070, "output_tokens": 274, "total_tokens": 214_344,
         "input_token_details": {"cache_read": 211_584}, "output_token_details": {"reasoning": 55}},
        {"input_tokens": 215_951, "output_tokens": 695, "total_tokens": 216_646,
         "input_token_details": {"cache_read": 214_528}, "output_token_details": {"reasoning": 694}},
    ]
    sid = create_session(
        [
            script(tool_calls=[script_tool_call("glob_files", {"pattern": "zzz-none-*.zzz"}, "c1")], usage=calls[0]),
            script(tool_calls=[script_tool_call("glob_files", {"pattern": "zzz-none-*.zzz"}, "c2")], usage=calls[1]),
            script(text="done", usage=calls[2]),
        ]
    )
    with ws_conv(sid) as conv:
        conv.invoke("three calls please")
        events = conv.recv_until("message.end", "error")
    assert not [e for e in events if e.get("event") == "error"]

    meta = [e for e in events if e.get("event") == "message.end"][0]["meta"]
    assert meta["input_tokens"] == sum(c["input_tokens"] for c in calls)  # 累计输入不变
    assert meta["context_tokens"] == 215_951  # 末次调用的输入
    assert meta["calls"] == 3
    assert meta["cache_read_tokens"] == 131_072 + 211_584 + 214_528
    assert meta["reasoning_tokens"] == 55 + 694

    rec = json.loads((paths.session_files_dir("default", sid) / "turns.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    for key in ("context_tokens", "calls", "cache_read_tokens", "reasoning_tokens"):
        assert rec[key] == meta[key]

    (blocks,) = [
        b
        for m in client.get(f"/api/sessions/{sid}/history").json()["messages"]
        for b in (m.get("blocks") or [])
        if isinstance(b, dict) and b.get("kind") == "turn_meta"
    ]
    assert blocks["contextTokens"] == 215_951 and blocks["inputTokens"] == meta["input_tokens"]
    assert blocks["cacheCreationTokens"] == meta["cache_creation_tokens"] == 500
    assert blocks["calls"] == 3 and blocks["cacheReadTokens"] == meta["cache_read_tokens"]
    assert blocks["reasoningTokens"] == meta["reasoning_tokens"]


def test_turn_meta_single_call_context_equals_input(client, create_session, ws_conv):
    sid = create_session([script(text="one shot", usage={"input_tokens": 120, "output_tokens": 35, "total_tokens": 155})])
    with ws_conv(sid) as conv:
        conv.invoke("go")
        conv.recv_until("message.end", "error")
    meta = json.loads((paths.session_files_dir("default", sid) / "turns.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert meta["context_tokens"] == 120 and meta["input_tokens"] == 120 and meta["calls"] == 1


def test_turn_meta_old_record_without_context_projects_without_context(client, create_session, ws_conv):
    """本次改动之前写的 turns.jsonl 只有累计输入：投影不伪造上下文大小
    （contextTokens 缺席，前端按「只有累计值」显示）。"""
    sid = create_session([script(text="ok", usage={"input_tokens": 300, "output_tokens": 10, "total_tokens": 310})])
    with ws_conv(sid) as conv:
        conv.invoke("go")
        conv.recv_until("message.end", "error")
    tf = paths.session_files_dir("default", sid) / "turns.jsonl"
    rec = json.loads(tf.read_text(encoding="utf-8").splitlines()[-1])
    old = {k: v for k, v in rec.items() if k not in ("context_tokens", "calls", "cache_read_tokens", "reasoning_tokens")}
    tf.write_text(json.dumps(old) + "\n", encoding="utf-8")
    (block,) = [
        b
        for m in client.get(f"/api/sessions/{sid}/history").json()["messages"]
        for b in (m.get("blocks") or [])
        if isinstance(b, dict) and b.get("kind") == "turn_meta"
    ]
    assert block["inputTokens"] == 300
    assert "contextTokens" not in block and "calls" not in block, block
