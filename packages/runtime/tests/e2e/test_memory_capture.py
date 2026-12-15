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
    """After a turn with text output, the pool should have the captured text."""
    sid = create_session([script(text="the assistant reply text")])
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")

    # pool should have 1 entry (the captured assistant text)
    mem = client.get("/api/memory").json()
    assert mem["ok"] is True
    assert mem["pool_count"] >= 1


def test_capture_disabled_skips_pool(client, create_session, ws_conv):
    """`capture: false` (revived dead config) stops pool capture entirely."""
    _set_knowledge(capture=False)
    sid = create_session([script(text="should not be captured")])
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        conv.recv_until("message.end", "error")

    mem = client.get("/api/memory").json()
    assert mem["pool_count"] == 0


def test_auto_distill_at_threshold_produces_draft(client, create_session, ws_conv, monkeypatch):
    """A5b: pool reaching pool_flush_threshold auto-distills a DRAFT in the
    background — never a silent MEMORY.md overwrite. The draft awaits review."""
    _set_knowledge(auto_summarize=True, pool_flush_threshold=1)

    from ginno_runtime.testing.fake_model import ScriptedChatModel

    fake = ScriptedChatModel(scripts=[script(text="## 草稿\n- 自动起草的内容")])
    monkeypatch.setattr(
        "ginno_runtime.memory.summarize.build_model", lambda *a, **k: fake
    )

    sid = create_session([script(text="turn one content")])
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        events = conv.recv_until("message.end", "error")

    # the turn completed with a capture
    assert client.get("/api/memory").json()["pool_count"] >= 1

    # the background auto-distill lands the draft in the queue (poll — spawn_bg
    # task). Drafts moved from the single-slot memory/draft.md into
    # memory/drafts/ (docs/dream-mode-design.md §5).
    from ginno_runtime.memory import has_draft, list_drafts

    deadline = time.time() + 10
    while time.time() < deadline:
        if has_draft():
            break
        time.sleep(0.1)
    assert has_draft(), "auto-draft never appeared"
    assert list_drafts()[0]["trigger"] == "auto"

    # gate held: MEMORY.md untouched, pool kept until review
    mem = client.get("/api/memory").json()
    assert mem["draft_pending"] is True
    assert "自动起草的内容" not in mem["content"]
    assert mem["pool_count"] >= 1
    # the pending draft carries the auto trigger for the review UI
    d = client.get("/api/memory/draft").json()
    assert d["trigger"] == "auto"
    assert "自动起草的内容" in (d["draft"] or "")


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
