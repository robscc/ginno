import pytest

from ginno_runtime import providers, server_shared
from ginno_runtime.api import sessions

MODEL = "codex/gpt-6.3-astra"
OTHER = "gpt-6.3-astra"


@pytest.fixture
def binding(client):
    cfg = dict(
        enabled=True,
        protocol="openai-responses",
        api_key="dummy",
        base_url="https://gateway.invalid/v1",
        models=[MODEL, OTHER, "gpt-6.2-astra"],
        default_model=MODEL,
        model_tags={m: {"tag": "codex"} for m in (MODEL, OTHER, "gpt-6.2-astra")},
    )
    providers.save_configs(
        [
            {**cfg, "id": "one"},
            {**cfg, "id": "two"},
            {**cfg, "id": "plain", "model_tags": {}},
            {**cfg, "id": "compat", "protocol": "openai-compatible"},
        ],
        "one",
    )
    return dict(project_slug="default", workspace="", provider="one", model=MODEL)


def test_catalogue_and_validation(client, binding):
    result = client.get("/api/providers").json()["providers"]
    assert result["one"]["model_reasoning_modes"] == {
        m: ["standard", "persistent"] for m in (MODEL, OTHER)
    }
    for name in ("plain", "compat"):
        assert "model_reasoning_modes" not in result[name]
    assert "model_reasoning_modes" not in providers.normalize_config(result["one"])
    for overrides in (
        {"provider": "plain"},
        {"provider": "compat"},
        {"model": "gpt-6.2-astra"},
        {"type": "subagent"},
        {"provider": "missing"},
        {"thinking_effort": "high"},
        {"reasoning_mode": "unknown"},
    ):
        res = client.post(
            "/api/sessions", json={**binding, "reasoning_mode": "persistent", **overrides}
        )
        assert res.status_code == 422, res.text
    assert client.post("/api/sessions", json=binding).json()["reasoning_mode"] == "standard"


@pytest.mark.parametrize(
    "switch",
    [
        {"model": OTHER},
        {"provider": "two"},
        {"thinking_effort": "max"},
        {"reasoning_mode": "standard"},
    ],
)
def test_mode_switch(client, binding, switch):
    data = client.post(
        "/api/sessions",
        json={**binding, "reasoning_mode": "persistent", "service_tier": "priority"},
    ).json()
    sid = data["id"]
    url = f"/api/sessions/{sid}"
    assert data["thinking_effort"] == "auto" and data["reasoning_mode"] == "persistent"
    server_shared._SESSIONS.pop(sid)
    assert sessions._ensure_session(sid)["reasoning_mode"] == "persistent"
    for overrides in (
        {"thinking_effort": "max"},
        {"provider": "plain"},
        {"model": "gpt-6.2-astra"},
    ):
        assert (
            client.patch(url, json={"reasoning_mode": "persistent", **overrides}).status_code == 422
        )
    assert client.get(url).json()["reasoning_mode"] == "persistent"
    assert (
        client.patch(url, json={"thinking_effort": "auto"}).json()["session"]["reasoning_mode"]
        == "persistent"
    )
    updated = client.patch(url, json=switch).json()["session"]
    assert updated["reasoning_mode"] == "standard"
    assert updated["thinking_effort"] == switch.get("thinking_effort", "auto")
    again = client.patch(url, json={"reasoning_mode": "persistent"}).json()["session"]
    assert again["thinking_effort"] == "auto" and again["reasoning_mode"] == "persistent"
    assert again["service_tier"] == updated["service_tier"]
    assert server_shared._SESSIONS[sid]["reasoning_mode"] == "persistent"


def test_sync_and_config_refresh(client, binding):
    from langchain_core.messages import HumanMessage, AIMessage
    from ginno_runtime.session_sync.snapshot import build_snapshot, import_snapshot
    from ginno_runtime.api.config import _refresh_session_metas

    data = client.post("/api/sessions", json={**binding, "reasoning_mode": "persistent"}).json()
    sid = data["id"]
    url = f"/api/sessions/{sid}"
    assert (
        client.patch(
            url, json={"expected_provider": "two", "reasoning_mode": "standard"}
        ).status_code
        == 409
    )

    async def copy():
        await server_shared._SESSIONS[sid]["graph"].aupdate_state(
            {"configurable": {"thread_id": sid, "project_slug": "default"}},
            {"messages": [HumanMessage("hi"), AIMessage("ok")]},
            as_node="agent",
        )
        snapshot = await build_snapshot("default", sid, source_device="source")
        manifest = snapshot["manifest"]
        assert manifest["session"]["reasoning_mode"] == "persistent"
        imported = await import_snapshot("default", manifest, from_device="source")
        assert imported["session_id"] != sid
        assert server_shared._SESSIONS[imported["session_id"]]["reasoning_mode"] == "persistent"
        manifest["origin_model"] = {"provider": "two", "model": MODEL}
        changed = await import_snapshot("default", manifest, from_device="source")
        assert server_shared._SESSIONS[changed["session_id"]]["reasoning_mode"] == "standard"

    client.portal.call(copy)
    prev = providers.load_providers()
    assert _refresh_session_metas(prev)[sid]["reasoning_mode"] == "persistent"
    prev["one"]["base_url"] = "https://old.invalid/v1"
    assert _refresh_session_metas(prev)[sid]["reasoning_mode"] == "standard"
    server_shared._SESSIONS.pop(sid)
    assert client.get(url).json()["reasoning_mode"] == "standard"


def test_model_change_events_keep_speed_and_mode_independent(client, binding, monkeypatch):
    events = []

    async def capture(sid, name, data):
        events.append((sid, name, data))

    monkeypatch.setattr(server_shared, "_push_session_event", capture)
    sid = client.post("/api/sessions", json={**binding, "thinking_effort": "max"}).json()["id"]
    url = f"/api/sessions/{sid}"
    assert client.patch(url, json={"reasoning_mode": "persistent"}).json()["ok"]
    speed = client.patch(
        url, json={"expected_provider": "one", "expected_model": MODEL, "service_tier": "priority"}
    ).json()["session"]
    assert speed["reasoning_mode"] == "persistent" and speed["thinking_effort"] == "auto"
    assert client.patch(url, json={"thinking_effort": "high"}).json()["ok"]
    changed = [
        data for target, name, data in events if target == sid and name == "session.model_changed"
    ]
    assert [(d["reasoning_mode"], d["service_tier"], d["effective"]) for d in changed] == [
        ("persistent", "follow", "next_step"),
        ("persistent", "priority", "next_turn"),
        ("standard", "priority", "next_step"),
    ]
    assert changed[0]["thinking_effort"] == "auto" and changed[2]["thinking_effort"] == "high"
