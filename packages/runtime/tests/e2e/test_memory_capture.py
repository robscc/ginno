"""E2E: memory capture after a turn + refinery gates (capture flag, auto-draft)."""

from __future__ import annotations

import time

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.e2e


def _set_knowledge(**overrides) -> None:
    sp = paths.settings_path()
    settings = json.loads(sp.read_text()) if sp.exists() else {}
    settings["knowledge"] = {**(settings.get("knowledge") or {}), **overrides}
    sp.write_text(json.dumps(settings))


def test_capture_after_turn(client, create_session, ws_conv):
    """After a turn with text output the bound agent's PRIVATE pool holds the
    captured text — the global pool stays empty (P06: 私有采集零泄漏到全局)."""
    from ginno_runtime.memory import pool_count, read_pool

    sid = create_session([script(text="the assistant reply text")])
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")

    assert [e["content"] for e in read_pool("dev")] == ["the assistant reply text"]
    assert read_pool("dev")[0]["session_id"] == sid and read_pool("dev")[0]["scope"] == "agent"
    assert pool_count() == 0  # 全局池零写入
    assert client.get("/api/memory").json()["pool_count"] == 0
    # 私有池计数走私有接口
    assert client.get("/api/agents/dev/memories").json()["pool_entries"] == 1


def test_capture_disabled_skips_pool(client, create_session, ws_conv):
    """`capture: false` (revived dead config) stops pool capture entirely."""
    _set_knowledge(capture=False)
    sid = create_session([script(text="should not be captured")])
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")

    mem = client.get("/api/memory").json()
    assert mem["pool_count"] == 0


def test_auto_distill_at_threshold_produces_private_draft(client, create_session, ws_conv, monkeypatch):
    """A5b（P06 分区版）：绑定智能体的私有池到阈值 → 只在**该智能体**的待审区生成
    DRAFT，绝不进全局草稿队列、绝不静默写入任何 MEMORY.md。"""
    import ginno_runtime.memory.agent_drafts as agent_drafts

    monkeypatch.setattr(agent_drafts, "MIN_DRAFT_SAMPLES", 1)  # 默认至少 3 条样本才起草原型
    _set_knowledge(auto_summarize=True, pool_flush_threshold=1)
    sid = create_session([script(text="turn one content")])
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")

    from ginno_runtime.memory import has_draft, read_pool
    from ginno_runtime.memory.agent_drafts import list_agent_drafts

    deadline = time.time() + 10
    while time.time() < deadline and not list_agent_drafts("dev", status="pending"):
        time.sleep(0.1)
    pending = list_agent_drafts("dev", status="pending")
    assert pending, "private auto-draft never appeared"
    assert pending[0]["source"] == "distill" and "turn one content" in pending[0]["text"]
    assert has_draft() is False  # 全局草稿队列零写入
    assert not paths.agent_memory_index_path("dev").exists() or "turn one content" not in paths.agent_memory_index_path("dev").read_text(encoding="utf-8")
    assert [e["content"] for e in read_pool("dev")] == ["turn one content"]  # 池保留到人工接受


def test_legacy_unbound_turn_still_feeds_global_pool(client, create_session, ws_conv, monkeypatch):
    """旧数据路径：无 registry 身份（会话 agent 不存在）→ 沿用全局池。"""
    sid = create_session([script(text="legacy global turn")], agent_id="ghost-agent")
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")
    assert client.get("/api/memory").json()["pool_count"] == 1


def test_agent_can_propose_and_user_can_approve_removing_last_memory(
    client, create_session, ws_conv,
):
    from ginno_runtime import paths, settings_store
    from ginno_runtime.memory.recall import memory_blocks
    from ginno_runtime.testing.fake_model import script, script_tool_call

    settings_store.update(lambda settings: {**settings, "bypass_permissions": False})
    memory = paths.memory_index_path()
    original = "Prefers Jasmine tea."
    memory.write_text(original, encoding="utf-8")
    block = memory_blocks(original, "global", memory)[0]
    sid = create_session([
        script(tool_calls=[script_tool_call("memory_forget", {"memory_id": block.entry.relative_path})]),
        script(text="移除草稿已提交审核。"),
    ])
    with ws_conv(sid) as conv:
        conv.invoke("请忘记我之前偏爱茉莉花茶。")
        prompt = conv.recv_until("permission.request", "message.end", "error")[-1]
        assert prompt["event"] == "permission.request" and prompt["tool"] == "memory_forget"
        assert client.get("/api/memory/draft").json()["draft"] is None
        conv.respond_permission("allow")
        assert conv.recv_until("message.end", "error")[-1]["event"] == "message.end"

    pending = client.get("/api/memory/draft").json()
    assert pending["operation"] == "forget" and pending["draft"] == ""
    detail = client.get(f"/api/memory/drafts/{pending['id']}")
    assert detail.status_code == 200 and detail.json()["draft"] == ""
    assert memory.read_text(encoding="utf-8") == original
    assert client.post(f"/api/memory/drafts/{pending['id']}/apply", json={}).json()["ok"]
    assert memory.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("mode", ["off", "hindsight"])
def test_non_native_turn_does_not_feed_local_memory(client, create_session, ws_conv, mode, monkeypatch):
    from ginno_runtime.memory import hindsight

    async def unexpected(*args):
        pytest.fail("ordinary messages must not trigger remote memory calls")

    monkeypatch.setattr(hindsight, "call", unexpected)
    sid = create_session([script(text="synthetic reply")])
    assert client.patch(f"/api/sessions/{sid}", json={"memory_mode": mode}).json()["ok"]
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        frames = conv.recv_until("message.end", "error")
    assert frames[-1]["event"] == "message.end"
    assert client.get("/api/memory").json()["pool_count"] == 0
