"""Session writes and interrupted turns through the real API and chat graph."""

import asyncio

import pytest

from ginno_runtime import providers, server_shared
from ginno_runtime.model_history import model_origin
from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call

pytestmark = pytest.mark.e2e
MODEL = "codex/gpt-6.2-astra"
GATEWAY = "http://127.0.0.1:1/v1"


@pytest.fixture
def binding():
    cfg = {
        "enabled": True, "protocol": "openai-responses", "api_key": "test-key",
        "base_url": GATEWAY, "models": [MODEL], "default_model": MODEL,
    }
    providers.save_configs([
        {**cfg, "id": "tagged", "model_tags": {MODEL: {"tag": "codex", "max_effort": "ultra"}}},
        {**cfg, "id": "plain"},
    ], "tagged")
    return {"project_slug": "default", "provider": "tagged", "model": MODEL, "workspace": ""}


def _set_tier(client, sid, tier, provider="tagged"):
    return client.patch(f"/api/sessions/{sid}", json={
        "service_tier": tier, "expected_provider": provider, "expected_model": MODEL,
    })


def test_tier_writes_require_the_current_eligible_binding(client, binding, patch_build_model):
    from ginno_runtime.api import sessions

    patch_build_model(ScriptedChatModel())
    catalogue = client.get("/api/providers").json()["providers"]
    assert catalogue["tagged"]["model_service_tiers"] == {MODEL: ["follow", "default", "priority", "ultrafast"]}
    assert "model_service_tiers" not in catalogue["plain"]
    for overrides in ({"provider": "plain"}, {"type": "subagent"}, {"remote_peer": "remote"}):
        result = client.post("/api/sessions", json={**binding, **overrides, "service_tier": "priority"})
        assert result.status_code == 422
        assert result.json()["code"] == "service_tier_not_supported"
    original = client.post("/api/sessions", json={**binding, "service_tier": "priority", "thinking_effort": "ultra"}).json()
    sid = original["id"]
    assert original["service_tier"] == "priority"
    model = server_shared._SESSIONS[sid]["model"]
    updated = _set_tier(client, sid, "ultrafast").json()["session"]
    assert updated["service_tier"] == "ultrafast" and updated["thinking_effort"] == "ultra"
    assert updated["updated"] == original["updated"]
    assert server_shared._SESSIONS[sid]["model"] is model
    server_shared._SESSIONS.pop(sid)
    assert sessions._ensure_session(sid)["service_tier"] == "ultrafast"
    assert client.patch(f"/api/sessions/{sid}", json={"thinking_effort": "high"}).json()["session"]["service_tier"] == "ultrafast"
    switched = client.patch(f"/api/sessions/{sid}", json={"provider": "plain"}).json()["session"]
    assert switched["service_tier"] == "follow"
    stale = _set_tier(client, sid, "priority")
    assert stale.status_code == 409 and stale.json()["code"] == "session_model_changed"
    denied = _set_tier(client, sid, "priority", provider="plain")
    assert denied.status_code == 422 and denied.json()["code"] == "service_tier_not_supported"
    assert client.get(f"/api/sessions/{sid}").json()["service_tier"] == "follow"


def test_service_tier_survives_an_interrupt_and_next_turn_uses_new_tier(client, binding, patch_build_model, ws_conv):
    seen = []

    class RecordingModel(ScriptedChatModel):
        service_tier_provider: str = "tagged"
        model_name: str = MODEL
        history_origin: str = model_origin("tagged", MODEL, GATEWAY, "openai-responses", "codex")

        async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
            seen.append(kwargs.get("service_tier"))
            async for chunk in super()._astream(messages, stop, run_manager, **kwargs):
                yield chunk

    ask = script_tool_call("ask_user", {"question": "Pick a value", "options": ["A", "B"]}, "speed-question")
    patch_build_model(RecordingModel(scripts=[script(tool_calls=[ask]), script(text="Done with approval"), script(text="New turn")]))
    sid = client.post("/api/sessions", json={**binding, "service_tier": "priority"}).json()["id"]

    async def wait_for_segment():
        if task := server_shared._TURN_TASKS.get(sid):
            await asyncio.wait_for(asyncio.shield(task), timeout=5)

    with ws_conv(sid) as conv:
        conv.invoke("Ask for a choice")
        events = conv.recv_until("user.question", "error")
        assert events[-1]["event"] == "user.question"
        client.portal.call(wait_for_segment)
        assert seen == ["priority"]
        response = _set_tier(client, sid, "ultrafast")
        assert response.json()["session"]["service_tier"] == "ultrafast"
        event = conv.recv_until("session.model_changed")[-1]
        assert event["effective"] == "next_turn" and event["service_tier"] == "ultrafast"
        conv.respond_answer("A", option_index=0)
        conv.recv_until("message.end")
        client.portal.call(wait_for_segment)
        assert seen == ["priority", "priority"]
        conv.invoke("New message")
        conv.recv_until("message.end")
        assert seen == ["priority", "priority", "ultrafast"]
