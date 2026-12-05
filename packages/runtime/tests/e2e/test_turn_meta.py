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
